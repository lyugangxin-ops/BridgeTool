"""Read fixed FE-node speed curves from existing transient RST files only.
No solver, interpolation, numerical acceleration or modifications to source files.
"""
from __future__ import annotations

import csv
import hashlib
import json
import os
import tempfile
import math
import re
from dataclasses import dataclass, fields
from pathlib import Path

import numpy as np

from . import result_reader as rr
from .acceleration_output import DIRECT_ACCELERATION
from .results_aggregator import find_summary
from .result_series import series_cases


@dataclass(frozen=True)
class SpeedPoint:
    speed_kmh: float
    scope: str
    node_id: int | None
    max_abs: float | None = None
    signed_value: float | None = None
    time_s: float | None = None
    result_set: int | None = None
    x_m: float | None = None
    y_m: float | None = None
    z_m: float | None = None
    max_saved_dt_s: float | None = None
    sets: int | None = None
    source: str = ""
    rst_path: str = ""
    status: str = "OK"


def parse_nodes(text):
    tokens = re.split(r"[,;\s]+", text.strip())
    if not tokens or any(not re.fullmatch(r"[0-9]+", t) or int(t) <= 0 for t in tokens):
        raise ValueError("Positive Node-IDs eingeben, z. B. 1216, 811, 52, 223.")
    nodes = list(dict.fromkeys(int(t) for t in tokens))
    if len(nodes) > 20:
        raise ValueError("Maximal 20 Knoten pro Auswertung.")
    return nodes


def select_cases(series, train, track):
    # Use exactly the same canonical case selection as existing speed curves;
    # do not mix damping series or substitute a convergence/backup RST.
    return sorted((float(v), Path(p)) for (t, v, tr, kind), p in
                  series_cases(series, require_rst=False).items()
                  if (t, tr, kind) == (train, track, 'transient'))


def _finite(value):
    try:
        value = float(value)
        return value if math.isfinite(value) else None
    except (ValueError, TypeError):
        return None


def _int(value):
    try:
        return int(value) if value is not None else None
    except (ValueError, TypeError, OverflowError):
        return None


def _time_grid(times):
    t = np.asarray(times, dtype=float)
    if t.ndim != 1 or len(t) == 0 or not np.isfinite(t).all() or np.any(np.diff(t) <= 0):
        raise ValueError("Ungültiges oder unvollständiges Zeitraster.")
    return t, float(np.max(np.diff(t))) if len(t) > 1 else None


def _global_point(speed, path, quantity, summary, dt=None, sets=None):
    if quantity == 'uz':
        peak = (summary.get('displacement_peaks') or {}).get('Z') or {}
        value = _finite(peak.get('maximum_mm'))
        node, time, result_set = peak.get('node_id'), peak.get('time_s'), peak.get('result_set')
        if value is None and summary.get('displacement_mode') == 'Z':
            value = _finite(summary.get('maximum_displacement_mm'))
            node, time, result_set = (summary.get('displacement_node_id'),
                                      summary.get('displacement_time_s'), summary.get('displacement_result_set'))
        source = 'Summary Uz'
    else:
        # Never combine numerical-derivative/unknown Az with direct RST Az.
        valid = (summary.get('acceleration_source') == DIRECT_ACCELERATION and
                 summary.get('acceleration_policy') == 'direct_all_sets_v2')
        value = _finite(summary.get('maximum_acceleration_m_s2')) if valid else None
        node, time, result_set = (summary.get('acceleration_node_id'),
                                  summary.get('acceleration_time_s'), summary.get('acceleration_result_set'))
        source = 'Summary Az (direkt)'
    if sets is None:
        sets = _int(summary.get('number_of_result_sets'))
    if dt is None:
        try: _, dt = _time_grid(summary.get('result_times_s', []))
        except ValueError: pass
    if value is None:
        return SpeedPoint(speed, 'global', None, max_saved_dt_s=dt, sets=sets, rst_path=str(path),
                          status='Kein passendes globales Maximum im Summary')
    return SpeedPoint(speed, 'global', _int(node), abs(value), None, _finite(time), _int(result_set),
                      max_saved_dt_s=dt, sets=sets, source=source, rst_path=str(path))


class CaseNodeSession:
    """Lazy, single-RST session shared by Uz/Az; cache-only reads open nothing."""
    def __init__(self, path):
        self.path = Path(path)
        self.model = None
        self.signature = None
        self.prepared = None
        self.streams = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        model, self.model = self.model, None
        self.prepared = self.streams = self.signature = None
        if model is not None:
            try:
                release = getattr(model.metadata, 'release_streams', None)
                if callable(release):
                    release()
            except Exception:
                pass

    def read(self, path, nodes, quantity, reference, progress=None):
        if Path(path).resolve() != self.path.resolve():
            raise ValueError('RST-Pfad stimmt nicht mit der Sitzung überein.')
        signature = _signature(self.path)
        if self.model is not None and signature != self.signature:
            self.close()
        if self.model is None:
            if rr.dpf is None:
                raise rr.ResultReaderError('ansys-dpf-core ist nicht installiert.')
            self.model = rr.dpf.Model(str(self.path))
            self.signature = signature
            try:
                self.prepared = _prepare_case_model(self.model)
                try:
                    self.streams = self.model.metadata.streams_provider
                except Exception:
                    self.streams = None
            except Exception:
                self.close()
                raise
        return _read_case_nodes(self.model, nodes, quantity, reference, progress,
                                prepared=self.prepared, streams_provider=self.streams)


def read_case_nodes(path, nodes, quantity, reference, progress=None):
    with CaseNodeSession(path) as session:
        return session.read(path, nodes, quantity, reference, progress)


def _prepare_case_model(model):
    reader = rr.DPFResultReader()
    times, dt = _time_grid(reader._read_times(model))
    support_sets = int(model.metadata.time_freq_support.n_sets)
    if support_sets != len(times):
        raise ValueError('Zeitwerte und Anzahl der Ergebnissätze stimmen nicht überein.')
    field = model.metadata.meshed_region.nodes.coordinates_field
    ids = list(map(int, field.scoping.ids))
    coords = np.asarray(field.data, dtype=float)
    lookup = {node: i for i, node in enumerate(ids)}
    return reader, times, dt, coords, lookup


def _read_case_nodes(model, nodes, quantity, reference, progress=None, *,
                     prepared=None, streams_provider=None):
    """Reuse model, time grid, mesh and streams without mixing result quantities."""
    reader, times, dt, coords, lookup = prepared if prepared is not None else _prepare_case_model(model)
    valid, errors, locations = [], {}, {}
    for node in nodes:
        if node not in lookup:
            errors[node] = 'Node fehlt im FE-Netz'
            continue
        coord = tuple(float(v) for v in coords[lookup[node]])
        if len(coord) != 3 or not all(math.isfinite(v) for v in coord):
            errors[node] = 'Ungültige Koordinaten'
            continue
        if node in reference and not np.allclose(reference[node], coord, rtol=0, atol=1e-6):
            errors[node] = 'Koordinaten weichen vom Referenznetz ab'
            continue
        valid.append(node)
        locations[node] = coord
    values = {}
    if valid:
        kind = 'displacement' if quantity == 'uz' else 'acceleration'
        errors_read = []
        for scalar in (True, False):
            try:
                matrix, actual = reader._read_component_batches(
                    model=model, expected_sets=len(times), component='Z',
                    result_name=kind, scalar_operator=scalar, node_ids=valid,
                    batch_size=min(1024, len(times)), progress_callback=progress, use_streams=True,
                    streams_provider=streams_provider)
                matrix = np.asarray(matrix, dtype=float)
                actual = list(map(int, actual))
                if (matrix.shape != (len(times), len(valid)) or
                    sorted(actual) != sorted(valid) or not np.isfinite(matrix).all()):
                    raise ValueError('Unvollständige Knoten-/Zeitdaten')
                factor = 1000.0 if quantity == 'uz' else 1.0
                values = {n: matrix[:, actual.index(n)] * factor for n in valid}
                break
            except Exception as exc:
                errors_read.append(str(exc))
        if not values:
            errors.update({n: 'Direkte RST-Daten nicht lesbar: ' + ' | '.join(errors_read) for n in valid})
    # Establish a reference only from a successfully read physical node.
    for node in values:
        reference.setdefault(node, locations[node])
    return times, dt, locations, values, errors


# Only exact signed extrema are persisted, not full time histories. The
# cache is per RST and quantity, and reusable for arbitrary node subsets.
_CACHE_VERSION = 1


def _signature(path):
    try:
        st = path.stat()
        marker = path.with_suffix('.completed.json')
        marker_hash = hashlib.sha256(marker.read_bytes()).hexdigest() if marker.is_file() else None
        return [st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino, marker_hash]
    except OSError:
        return None


def _cache_file(path, quantity):
    key = hashlib.sha256(str(path.resolve()).encode()).hexdigest()[:32]
    return path.parent / '_cache' / 'node_speed_scan' / f'{key}_{quantity}.json'


def _encoded(payload):
    return json.dumps(payload, sort_keys=True, allow_nan=False, separators=(',', ':')).encode('utf-8')


def _valid_peak(row):
    if not isinstance(row, dict):
        return False
    try:
        numbers = [row[k] for k in ('signed_value','max_abs','time_s','x_m','y_m','z_m')]
        if not all(type(v) in (float,int) and math.isfinite(v) for v in numbers):
            return False
        sets, index, dt = row['sets'], row['result_set'], row['max_saved_dt_s']
        return (type(sets) is int and type(index) is int and 1 <= index <= sets
                and abs(row['signed_value']) == row['max_abs']
                and ((sets == 1 and dt is None) or (sets > 1 and type(dt) in (float,int) and math.isfinite(dt) and dt > 0)))
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


def _load_cache(path, quantity, signature):
    if signature is None:
        return {}
    try:
        wrapper = json.loads(_cache_file(path, quantity).read_text(encoding='utf-8'))
        payload = wrapper['payload']
        if (wrapper['sha256'] != hashlib.sha256(_encoded(payload)).hexdigest()
                or payload['version'] != _CACHE_VERSION or payload['signature'] != signature
                or payload['rst'] != str(path.resolve()) or payload['quantity'] != quantity):
            return {}
        return {int(n): row for n,row in payload['nodes'].items() if int(n)>0 and _valid_peak(row)}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
        return {}


def _save_cache(path, quantity, signature, rows):
    if signature is None or not rows:
        return
    tmp = None
    try:
        dest = _cache_file(path, quantity)
        payload = dict(version=_CACHE_VERSION, signature=signature, rst=str(path.resolve()), quantity=quantity,
                       nodes={str(n):row for n,row in rows.items()})
        wrapper = dict(payload=payload, sha256=hashlib.sha256(_encoded(payload)).hexdigest())
        dest.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=dest.parent, delete=False) as handle:
            tmp = Path(handle.name)
            json.dump(wrapper, handle, allow_nan=False)
        os.replace(tmp,dest)
    except (OSError, ValueError, TypeError):
        pass  # Optional cache must never prevent plotting.
    finally:
        if tmp is not None:
            try: tmp.unlink(missing_ok=True)
            except OSError: pass


def _peak_row(vals, times, coords, dt):
    vals = np.asarray(vals, dtype=float)
    if vals.shape != (len(times),) or not np.isfinite(vals).all() or not len(vals):
        raise ValueError('Zeitverlauf unvollständig')
    k = int(np.argmax(np.abs(vals)))
    row = dict(max_abs=float(abs(vals[k])), signed_value=float(vals[k]), time_s=float(times[k]),
               result_set=k+1, x_m=float(coords[0]), y_m=float(coords[1]), z_m=float(coords[2]),
               max_saved_dt_s=dt, sets=len(times))
    if not _valid_peak(row):
        raise ValueError('Ungültiges Extremum oder Zeitraster')
    return row


def _coords(row):
    return row['x_m'], row['y_m'], row['z_m']


def scan_cases(cases, nodes, quantity, *, overlay=True, progress=None, cancelled=None,
               read_case=read_case_nodes, summary_reader=find_summary, cache=True, on_case=None, reference=None):
    if quantity not in ('uz', 'az') or (not nodes and not overlay):
        raise ValueError('Uz oder Az und mindestens einen Knoten oder das globale Maximum auswählen.')
    points = []
    if reference is None:
        reference = {}
    for i, (speed, path) in enumerate(cases):
        if cancelled and cancelled():
            break
        path = Path(path)
        if progress: progress(i, len(cases), f'{speed:g} km/h · {path.name}')
        try: summary, _ = summary_reader(path)
        except (OSError, ValueError): summary = {}
        dt, sets, errors, rows = None, None, {}, {}
        if not nodes:
            pass  # Global-only: never open RST or node cache.
        elif not path.is_file():
            errors = {n: 'RST fehlt; fester Knoten nicht auswertbar' for n in nodes}
        else:
            before = _signature(path)
            cached = _load_cache(path,quantity,before) if cache else {}
            rows = {n:cached[n] for n in nodes if n in cached}
            missing = [n for n in nodes if n not in rows]
            if rows and progress:
                progress(i,len(cases),f'{speed:g} km/h · Cache: {len(rows)}/{len(nodes)} Knoten')
            if missing:
                try:
                    def on_read(message, _percent=None):
                        if progress: progress(i, len(cases), f'{speed:g} km/h · {message}')
                    # Do not let an unsuccessful or changed RST establish a reference.
                    times, dt, locations, values, errors = read_case(path, missing, quantity, dict(reference), on_read)
                    times, dt = _time_grid(times)
                    sets = len(times)
                    for n in missing:
                        if n not in values:
                            continue
                        try: rows[n] = _peak_row(values[n], times, locations[n], dt)
                        except (ValueError, KeyError, TypeError, IndexError) as exc: errors[n]=str(exc)
                    # Cache hit and new reads must describe the same saved grid.
                    if any(row['sets'] != sets or row['max_saved_dt_s'] != dt for row in rows.values()):
                        raise ValueError('Cache und RST-Zeitraster stimmen nicht überein.')
                except Exception as exc:
                    # Keep independently verified cache hits; do not save partial reads.
                    rows = {n:cached[n] for n in nodes if n in cached}
                    errors.update({n:str(exc) for n in missing})
                    dt, sets = None, None
            if before is None or _signature(path) != before:
                rows = {}; dt, sets = None, None
                errors = {n:'RST wurde während der Auswertung geändert' for n in nodes}
            elif cache and missing and any(n in rows for n in missing) and not (cancelled and cancelled()):
                _save_cache(path,quantity,before,{**cached, **rows})
            if rows:
                row = next(iter(rows.values()))
                dt, sets = row['max_saved_dt_s'], row['sets']
        local = []
        for node in nodes:
            if node in rows:
                row=rows[node]
                coord=_coords(row)
                if node in reference and not np.allclose(reference[node],coord,rtol=0,atol=1e-6):
                    local.append(SpeedPoint(speed,'node',node,rst_path=str(path),status='Koordinaten weichen vom Referenznetz ab'))
                    continue
                reference.setdefault(node,coord)
                local.append(SpeedPoint(speed,'node',node,source='RST Uz' if quantity=='uz' else DIRECT_ACCELERATION,
                                        rst_path=str(path), **row))
            else:
                local.append(SpeedPoint(speed, 'node', node, rst_path=str(path), status=errors.get(node, 'Keine Daten')))
        points.extend(local)
        if overlay:
            g = _global_point(speed, path, quantity, summary, dt, sets)
            # Refuse inconsistent global summaries rather than draw a false envelope.
            if g.max_abs is not None and (any(p.max_abs is not None and p.max_abs > g.max_abs + max(1e-8, abs(g.max_abs)*1e-6) for p in local)
                    or (sets is not None and _int(summary.get('number_of_result_sets')) != sets)):
                g = SpeedPoint(speed, 'global', g.node_id, rst_path=str(path), status='Globales Summary passt nicht zu RST-Knotenwerten oder Satzanzahl')
            points.append(g)
        if on_case: on_case(points)
        if progress: progress(i+1, len(cases), f'{speed:g} km/h · abgeschlossen')
    return points


def write_csv(path, points, *, train, track, series, quantity):
    columns = [f.name for f in fields(SpeedPoint)]
    with Path(path).open('w', encoding='utf-8-sig', newline='') as handle:
        writer = csv.writer(handle)
        writer.writerow(['train','track','series','quantity','unit', *columns])
        for point in points:
            writer.writerow([train,track,series,quantity.upper(), 'mm' if quantity=='uz' else 'm/s²',
                             *(getattr(point, name) for name in columns)])


def plot_curves(ax, points, nodes, quantity, overlay):
    ax.clear()
    for scope, node in [('global', None)] * int(overlay) + [('node', n) for n in nodes]:
        rows = sorted((p for p in points if p.scope == scope and (scope=='global' or p.node_id==node)), key=lambda p:p.speed_kmh)
        if not rows or not any(p.max_abs is not None for p in rows):
            continue
        ax.plot([p.speed_kmh for p in rows], [np.nan if p.max_abs is None else p.max_abs for p in rows],
                marker='o', markersize=3, linewidth=1.6,
                label='Globales Maximum' if scope=='global' else f'Node {node}',
                **({'color':'#202020','linestyle':'--'} if scope=='global' else {}))
    ax.set_xlabel('Geschwindigkeit [km/h]')
    ax.set_ylabel('max |u_z| [mm]' if quantity=='uz' else 'max |a_z| [m/s²]')
    ax.grid(True, color='#d9d9d9', linewidth=.6)
    ax.set_ylim(bottom=0)
    if ax.lines: ax.legend(loc='best', fontsize=9)
