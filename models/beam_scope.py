"""Read-only, geometry-verified local beam section extrema from existing RSTs."""
from __future__ import annotations

import csv
import hashlib
import json
import os
import tempfile
import re
from dataclasses import dataclass, asdict
from pathlib import Path

import numpy as np
from . import result_reader as rr

# Presets are specific to the supplied bridge, not universal section numbers.
MODEL_HASH = 'f30b32aa357b8219c209c9ebf747284bd2b42f1e81c3425d1eeeb186b71e0056'
PRESETS = {
    'main': ('Hauptträger · Obergurte', {4, 5, 6}),
    'cross': ('Querträger', {2}),
    'end': ('Endquerträger', {3}),
    'rails': ('Schienen', {15}),
    'center': ('Mittlere Längsachse · Sektion 18', {18}),
    'coupling': ('Kopplungselemente · Sektion 16', {16}),
    'other': ('Sonstige Balkenelemente', {7, 8, 9, 10, 11, 12, 13, 14}),
}


DEFAULT_SCOPES = ('main', 'cross', 'end', 'rails')
DECK_SCOPES = (*DEFAULT_SCOPES, 'center')
MODE_LABELS = {'combined': 'Gemeinsam', 'groups': 'Nach Bauteilgruppen'}

def scope_counts(lines):
    return {key: sum(sec in sections for sec, _, _ in lines.values())
            for key, (_, sections) in PRESETS.items()}

def scope_label(key):
    return PRESETS[key][0] if key in PRESETS else {'all': 'Gesamtes Tragwerk', 'manual': 'Benutzerdefinierte FE-Elemente'}[key]

def parse_bounds(rows):
    """Blank limits are unbounded; accept German decimal commas."""
    result = []
    for lo, hi in rows:
        pair = tuple(float(v.strip().replace(',', '.')) if v.strip() else None for v in (lo, hi))
        if any(v is not None and not np.isfinite(v) for v in pair):
            raise ValueError('Nur endliche Koordinaten eingeben.')
        if all(v is not None for v in pair) and pair[0] > pair[1]:
            raise ValueError('Minimum darf nicht größer als Maximum sein.')
        result.append(pair)
    if len(result) != 3 or all(v is None for pair in result for v in pair):
        raise ValueError('Mindestens eine XYZ-Grenze eingeben.')
    return tuple(result)


RULE_LABELS = {'all': 'Vollständig im Bereich', 'center': 'Elementmittelpunkt', 'any': 'Mindestens ein Geometrieknoten'}


def in_bounds(coords, bounds, rule='all'):
    if bounds is None:
        return True
    if rule not in RULE_LABELS:
        raise ValueError('Unbekanntes Koordinatenkriterium.')
    a, b = np.asarray(coords, dtype=float)
    # The supported model is straight, one BEAM189 per line. Its geometric
    # midside node is at (I+J)/2; orientation nodes are not physical beam nodes.
    mid = (a+b)/2
    points = [mid] if rule == 'center' else [a, mid, b]
    inside = [all((lo is None or x >= lo-1e-8) and (hi is None or x <= hi+1e-8)
                  for x, (lo, hi) in zip(point, bounds)) for point in points]
    return any(inside) if rule == 'any' else all(inside)


def bounds_text(bounds, rule='all'):
    if bounds is None:
        return ''
    return '; '.join(f'{axis} [{lo if lo is not None else "*"}, {hi if hi is not None else "*"}] m'
                     for axis,(lo,hi) in zip('XYZ',bounds)) + ' · ' + RULE_LABELS[rule]


def preview_keys(lines, scopes, bounds=None, rule='all'):
    """Geometry keys, never inferred FE element IDs."""
    sections = set().union(*(PRESETS[key][1] for key in scopes if key in PRESETS))
    return frozenset(key for key,(sec,a,b) in lines.items()
                     if ('all' in scopes or sec in sections) and in_bounds((a,b),bounds,rule))


def preview_count(lines, scopes, bounds=None, rule='all'):
    return len(preview_keys(lines, scopes, bounds, rule))


def selection_args(state):
    method = state['method']; rule = state['rule']
    if method not in ('groups', 'coords', 'ids'):
        raise ValueError('Unbekannte Auswahlmethode.')
    scopes = tuple(PRESETS) if method == 'coords' else tuple(state['groups']) if method == 'groups' else ()
    manual = parse_ids(state['ids']) if method == 'ids' or (method == 'groups' and state['extra_ids']) else ()
    if manual:
        scopes = (*scopes, 'manual')
    if not scopes:
        raise ValueError('Mindestens einen Auswertebereich auswählen.')
    bounds = parse_bounds(state['limits']) if method == 'coords' else None
    return scopes, manual, bounds, rule


def make_groups(beams, scopes, manual=(), mode='combined', bounds=None, rule='all'):
    if mode not in MODE_LABELS:
        raise ValueError('Unbekannter Auswertungsmodus.')
    scopes = tuple(dict.fromkeys(scopes))
    if not scopes:
        raise ValueError('Mindestens einen Auswertebereich auswählen.')
    groups = {key: select_beams(beams, key, manual) for key in scopes}
    if bounds is not None:
        groups = {key: {i:b for i,b in group.items() if in_bounds(b.coords,bounds,rule)}
                  for key,group in groups.items()}
        groups = {key: group for key,group in groups.items() if group}
        if not groups:
            raise ValueError('Keine Balken im Koordinatenbereich.')
    if mode == 'groups':
        return groups
    union = {i: b for group in groups.values() for i, b in group.items()}
    return {'+'.join(scopes): union}

def _key(a, b):
    return tuple(sorted(tuple(round(float(x), 4) for x in p) for p in (a, b)))


def read_model_lines(path):
    """Explicit supported model format: straight L lines, individual LATT,
    global LESIZE=1, LMESH ALL. Never infer FE numbers from line numbers."""
    text = Path(path).read_text(encoding='utf-8-sig')
    if hashlib.sha256(text.encode()).hexdigest() != MODEL_HASH:
        raise ValueError('Bauteilgruppen sind für das mitgelieferte bruecke_voll.apdl kalibriert. Modell weicht ab; keine automatische Zuordnung.')
    kp, lines, sections = {}, [], {}
    selected = None
    for line in text.splitlines():
        f = [s.strip() for s in line.split('!', 1)[0].split(',')]
        cmd = f[0].upper()
        if cmd == 'K':
            kp[int(f[1])] = tuple(map(float, f[2:5]))
        elif cmd == 'L':
            lines.append((int(f[1]), int(f[2])))
        elif cmd == 'LSEL':
            selected = int(float(f[4])) if f[1].upper() == 'S' and f[4] == f[5] else None
        elif cmd == 'LATT':
            if selected is None or selected in sections:
                raise ValueError('LATT-Zuordnung nicht eindeutig.')
            sections[selected] = int(f[7])
        elif cmd == 'ALLSEL':
            selected = None
    if len(lines) != 1401 or set(sections) != set(range(1, len(lines)+1)):
        raise ValueError('Modelllinien oder Querschnittszuordnung unvollständig.')
    lookup = {}
    for i, (k1, k2) in enumerate(lines, 1):
        a, b = kp[k1], kp[k2]
        k = _key(a, b)
        if k in lookup:
            raise ValueError('Mehrdeutige Modellgeometrie.')
        lookup[k] = (sections[i], a, b)
    return lookup


@dataclass(frozen=True)
class Beam:
    eid: int
    section: int
    nodes: tuple[int, int]
    coords: tuple[tuple[float, ...], tuple[float, ...]]


def match_mesh(mesh, lines):
    field = mesh.nodes.coordinates_field
    node_ids = list(map(int, field.scoping.ids))
    coords = np.asarray(field.data, dtype=float)
    if coords.shape != (len(node_ids), 3) or len(set(node_ids)) != len(node_ids) or not np.isfinite(coords).all():
        raise ValueError('Ungültige RST-Knotenkoordinaten.')
    xyz = dict(zip(node_ids, coords))
    matched, used = {}, set()
    element_ids = list(map(int, mesh.elements.scoping.ids))
    if len(set(element_ids)) != len(element_ids):
        raise ValueError('Doppelte Elementnummern im RST-Netz.')
    for eid in element_ids:
        ids = tuple(map(int, mesh.elements.element_by_id(eid).node_ids))
        if len(ids) == 1:  # MASS21
            continue
        if len(ids) < 2 or ids[0] == ids[1]:
            raise ValueError(f'Element {eid}: ungültige Endknoten.')
        a, b = tuple(xyz[ids[0]]), tuple(xyz[ids[1]])
        k = _key(a, b)
        if k not in lines or k in used:
            raise ValueError(f'Element {eid}: RST-Geometrie nicht eindeutig dem APDL-Modell zugeordnet.')
        sec, p, q = lines[k]
        same = lambda v, w: np.allclose(v, w, atol=1e-5, rtol=0)
        if not ((same(a,p) and same(b,q)) or (same(a,q) and same(b,p))):
            raise ValueError(f'Element {eid}: Koordinaten weichen ab.')
        used.add(k)
        matched[eid] = Beam(eid, sec, ids[:2], (a,b))
    if used != set(lines):
        raise ValueError(f'RST-Netz unvollständig: {len(used)} von {len(lines)} Balken zugeordnet.')
    return matched


def read_preview_keys(path, lines, scopes, manual=(), bounds=None, rule='all'):
    """Resolve manual IDs on the chosen RST, without reading any result fields."""
    if rr.dpf is None:
        raise ValueError('ansys-dpf-core ist nicht installiert.')
    path = Path(path)
    before = path.stat()
    model = rr.dpf.Model(str(path))
    groups = make_groups(match_mesh(model.metadata.meshed_region, lines), scopes, manual,
                         'combined', bounds, rule)
    after = path.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise ValueError('RST wurde während der Netzprüfung verändert.')
    return frozenset(_key(*beam.coords) for group in groups.values() for beam in group.values())


def parse_ids(text):
    tokens = re.split(r'[,;\s]+', text.strip())
    if not tokens or any(not re.fullmatch(r'[1-9][0-9]*', t) for t in tokens):
        raise ValueError('Positive FE-Elementnummern eingeben, z. B. 1, 48, 86.')
    return tuple(sorted(set(map(int, tokens))))


def select_beams(beams, scope, manual=()):
    if scope == 'all':
        result = beams
    elif scope == 'manual':
        if not manual or not set(manual) <= set(beams):
            raise ValueError('Mindestens eine gültige Balken-Element-ID eingeben; keine fehlenden Elemente zulässig.')
        result = {i: beams[i] for i in manual}
    elif scope in PRESETS:
        result = {i:b for i,b in beams.items() if b.section in PRESETS[scope][1]}
    else:
        raise ValueError('Unbekannter Auswertebereich.')
    if not result:
        raise ValueError('Keine Balken im Auswertebereich.')
    return result


@dataclass(frozen=True)
class Peak:
    component: str
    unit: str
    limit: str
    value: float
    element: int
    end: str
    section: int
    node: int
    x_m: float
    y_m: float
    z_m: float
    time_s: float
    result_set: int


def _field_values(field, beams, component, set_id):
    ids = list(map(int, field.scoping.ids))
    data = rr.DPFResultReader._scalar_data(field)
    if (len(data) != len(ids) or len(set(ids)) != len(ids) or set(ids) != set(beams)
            or not np.isfinite(data).all()):
        raise ValueError(f'{component}: unvollständige oder ungültige SMISC-Werte in Satz {set_id}.')
    return ids, data


def _update_values(peaks, ids, data, beams, component, unit, end, time, set_id):
    for limit, idx in [('min', int(np.argmin(data))), ('max', int(np.argmax(data)))]:
        val = float(data[idx]); key = (component, limit)
        old = peaks.get(key)
        if old is not None and not (val < old.value if limit=='min' else val > old.value):
            continue
        beam = beams[ids[idx]]; j = int(end == 'J')
        peaks[key] = Peak(component, unit, limit, val, beam.eid, end, beam.section,
                          beam.nodes[j], *map(float, beam.coords[j]), float(time), int(set_id))


def _update(peaks, field, beams, component, unit, end, time, set_id):
    ids, data = _field_values(field, beams, component, set_id)
    _update_values(peaks, ids, data, beams, component, unit, end, time, set_id)


# Cache only the small signed extrema, never full RST arrays. Version the
# numerical contract, including the first-result-set baseline convention.
_SCOPE_CACHE_VERSION = 1


def _rst_signature(path):
    st = path.stat()
    marker = path.with_suffix('.completed.json')
    # The LM71 caller already checks completion. Include marker contents in
    # the cache identity so a replaced/recomputed job cannot reuse old peaks.
    marker_hash = hashlib.sha256(marker.read_bytes()).hexdigest() if marker.is_file() else None
    return (st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino, marker_hash)


def _cache_path(cache_dir, path, signature, lines, scopes, manual, mode, bounds, rule, subtract_baseline, components):
    if cache_dir is None or signature[-1] is None:
        return None  # no persistent cache for unverified RSTs
    geometry = sorted((key, value) for key, value in lines.items())
    identity = (_SCOPE_CACHE_VERSION, str(path.resolve()), signature, geometry,
                tuple(scopes), tuple(manual), mode, bounds, rule, bool(subtract_baseline), components)
    digest = hashlib.sha256(json.dumps(identity, allow_nan=False, separators=(',', ':')).encode()).hexdigest()
    return Path(cache_dir) / (digest + '.json')


def _load_scope_cache(path, components):
    if path is None:
        return None
    try:
        wrapper = json.loads(path.read_text(encoding='utf-8'))
        payload = wrapper['payload']
        encoded = json.dumps(payload, sort_keys=True, allow_nan=False, separators=(',', ':')).encode()
        if wrapper['key'] != path.stem or wrapper['sha256'] != hashlib.sha256(encoded).hexdigest():
            return None
        result = {key: ([Peak(**p) for p in row[0]], int(row[1]), int(row[2])) for key,row in payload.items()}
        expected = [(c,l) for c in components for l in ('min','max')]
        if not result:
            return None
        for peaks, count, sets in result.values():
            if count < 1 or sets < 2 or [(p.component,p.limit) for p in peaks] != expected:
                return None
            for p in peaks:
                if (p.end not in ('I','J') or p.element < 1 or p.node < 1 or not 1 <= p.result_set <= sets
                    or not np.isfinite([p.value,p.x_m,p.y_m,p.z_m,p.time_s]).all()):
                    return None
        return result
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError):
        return None


def _save_scope_cache(path, result):
    if path is None:
        return
    tmp = None
    try:
        payload = {key: [[asdict(p) for p in row[0]],row[1],row[2]] for key,row in result.items()}
        encoded = json.dumps(payload, sort_keys=True, allow_nan=False, separators=(',', ':')).encode()
        wrapper = dict(key=path.stem, sha256=hashlib.sha256(encoded).hexdigest(), payload=payload)
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as f:
            tmp = Path(f.name)
            json.dump(wrapper,f,allow_nan=False)
        os.replace(tmp,path)
    except (OSError, ValueError, TypeError):
        pass  # Cache is optional; an unwritable disk must not discard valid results.
    finally:
        if tmp is not None:
            try: tmp.unlink(missing_ok=True)
            except OSError: pass


def read_extrema_multi(path, lines, scopes, manual=(), mode='combined', progress=lambda *_:None, cancelled=lambda:False, *, bounds=None, rule='all', subtract_baseline=False, components=('Vz','My'), cache_dir=None):
    """All saved sets, only requested channels; exact signed extrema and I/J ties."""
    components = tuple(dict.fromkeys(components))
    if not components or not set(components) <= {'Vz','My'}:
        raise ValueError('Unbekannte Schnittgröße.')
    # Preserve the historical channel ordering even when requested in reverse.
    components = tuple(c for c in ('Vz','My') if c in components)
    scopes, manual = tuple(scopes), tuple(manual)
    if cancelled():
        raise InterruptedError('Auswertung abgebrochen.')
    path = Path(path)
    before = _rst_signature(path)
    cache = _cache_path(cache_dir,path,before,lines,scopes,manual,mode,bounds,rule,subtract_baseline,components)
    cached = _load_scope_cache(cache,components)
    if cached is not None:
        if before != _rst_signature(path):
            raise ValueError('RST wurde während der Auswertung verändert. Ergebnisse verworfen.')
        if cancelled(): raise InterruptedError('Auswertung abgebrochen.')
        progress(100, 'Schnittgrößen: geprüfter Extremwert-Cache übernommen')
        return cached
    if rr.dpf is None:
        raise ValueError('ansys-dpf-core ist nicht installiert.')
    model = rr.dpf.Model(str(path))
    meta = model.metadata
    try:
        result = _read_scope_channels(model,lines,scopes,manual,mode,progress,cancelled,
                                      bounds,rule,subtract_baseline,components)
    finally:
        release = getattr(meta,'release_streams',None)
        if callable(release):
            try: release()
            except Exception: pass  # Old DPF servers may not implement stream release.
    if before != _rst_signature(path):
        raise ValueError('RST wurde während der Auswertung verändert. Ergebnisse verworfen.')
    if cancelled(): raise InterruptedError('Auswertung abgebrochen.')
    _save_scope_cache(cache,result)
    return result


def _read_scope_channels(model, lines, scopes, manual, mode, progress, cancelled, bounds, rule, subtract_baseline, components):
    meta = model.metadata
    if str(meta.result_info.analysis_type).strip().lower() != 'transient':
        raise ValueError('Transiente HSLM-RST erforderlich.')
    tf = meta.time_freq_support.time_frequencies
    times = np.asarray(tf.data, dtype=float).reshape(-1)
    ids = tuple(map(int, tf.scoping.ids))
    if (len(times)<2 or ids != tuple(range(1, len(times)+1)) or not np.isfinite(times).all()
            or not (np.diff(times)>0).all()):
        raise ValueError('Ungültige Zeit-/Ergebnissatzfolge.')
    groups = make_groups(match_mesh(meta.meshed_region, lines), scopes, manual, mode, bounds, rule)
    beams = {i:b for group in groups.values() for i,b in group.items()}
    channels = [(c,u,e,item) for c,u,items in (
        ('Vz','kN',rr.BEAM_FORCE_ITEMS['shear_z']),
        ('My','kN·m',rr.BEAM_FORCE_ITEMS['moment_y'])) if c in components
        for e,item in zip(('I','J'),items)]
    # Adaptive memory cap; for 706 beams, 708 sets vs the previous 256.
    # Process one fields container at a time; no concurrent disk access.
    batch_size = max(1,min(1024,500000//len(beams)))
    progress(0, f'{len(beams)} Balken · {len(times)} Ergebnissätze · {len(channels)} SMISC-Kanäle · Paket {batch_size}')
    try:
        streams = meta.streams_provider
    except Exception:
        streams = None
    mesh_scope = rr.dpf.Scoping(ids=sorted(beams),location=rr.dpf.locations.elemental)
    def make_op(item, shared):
        op = rr.DPFResultReader._create_smisc_operator(model=model,item_index=item)
        op.inputs.mesh_scoping.connect(mesh_scope)
        if shared:
            op.inputs.streams_container.connect(streams)
        return op
    ops, shared_flags = [], []
    for component,unit,end,item in channels:
        shared = streams is not None
        try:
            op = make_op(item,shared)
        except Exception:
            if not shared: raise
            shared = False; op = make_op(item,False)
        ops.append(op); shared_flags.append(shared)
    # Accumulate separately for I/J, so processing batches across channels
    # does not change the legacy tie break (I before J, earliest set first).
    channel_peaks = [{key:{} for key in groups} for _ in channels]
    baselines = [None]*len(channels)
    baseline_arrays = [None]*len(channels)
    baseline_orders = [None]*len(channels)
    previous_order = None
    expected = set(beams)
    group_indices = {}
    single_group = len(groups)==1
    total = len(ids)*len(channels); done = 0
    for start in range(0,len(ids),batch_size):
        batch = ids[start:start+batch_size]
        time_scope = rr.dpf.Scoping(ids=list(batch),location=rr.dpf.locations.time_freq)
        for ic,(component,unit,end,item) in enumerate(channels):
            if cancelled(): raise InterruptedError('Auswertung abgebrochen.')
            op = ops[ic]
            op.inputs.time_scoping.connect(time_scope)
            try:
                fc = op.outputs.fields_container()
            except Exception:
                if not shared_flags[ic]: raise
                # Some older servers accept the pin but cannot evaluate it.
                # Retry only that batch using the original data-source path.
                op = ops[ic] = make_op(item,False); shared_flags[ic] = False
                op.inputs.time_scoping.connect(time_scope)
                fc = op.outputs.fields_container()
            if len(fc)!=len(batch):
                raise ValueError(f'SMISC {item}: unvollständige Ergebnissätze.')
            for i,sid in enumerate(batch,start):
                if cancelled(): raise InterruptedError('Auswertung abgebrochen.')
                field = fc.get_field_by_time_id(sid)
                order = tuple(map(int,field.scoping.ids))
                data = rr.DPFResultReader._scalar_data(field)
                if len(data)!=len(order) or not np.isfinite(data).all():
                    raise ValueError(f'{component}: unvollständige oder ungültige SMISC-Werte in Satz {sid}.')
                if order != previous_order:
                    if len(order)!=len(expected) or set(order)!=expected:
                        raise ValueError(f'{component}: unvollständige oder ungültige SMISC-Werte in Satz {sid}.')
                    group_indices = {key: np.asarray([j for j,eid in enumerate(order) if eid in group], dtype=int)
                                     for key,group in groups.items()} if not single_group else {}
                    previous_order = order
                if subtract_baseline:
                    if baselines[ic] is None:
                        baselines[ic] = dict(zip(order,data))
                    if baseline_orders[ic] != order:
                        baseline_arrays[ic] = np.asarray([baselines[ic][eid] for eid in order])
                        baseline_orders[ic] = order
                    data = data - baseline_arrays[ic]
                for key,group in groups.items():
                    if single_group:
                        _update_values(channel_peaks[ic][key],order,data,group,component,unit,end,times[i],sid)
                    else:
                        indices = group_indices[key]
                        _update_values(channel_peaks[ic][key],np.asarray(order)[indices],data[indices],group,
                                       component,unit,end,times[i],sid)
            del field, fc
            done += len(batch)
            progress(int(100*done/total), f'{component} · Ende {end} · Satz {batch[-1]}/{len(ids)} · SMISC gesamt {done}/{total}')
    result = {}
    for key,group in groups.items():
        peaks = []
        for component in components:
            for limit in ('min','max'):
                candidates = [p[key][(component,limit)] for p,ch in zip(channel_peaks,channels) if ch[0]==component]
                peaks.append((min if limit=='min' else max)(candidates,key=lambda p:p.value))
        result[key] = (peaks,len(group),len(ids))
    return result


def read_extrema(path, lines, scope, manual=(), progress=lambda *_:None, cancelled=lambda:False):
    return read_extrema_multi(path, lines, (scope,), manual, 'combined', progress, cancelled)[scope]


def result_rows(case, series, path, scope, peaks, count, sets, *, mode='combined', selected_scopes=None, bounds=None, rule='all'):
    rows=[]
    for p in peaks:
        group=[q for q in peaks if q.component==p.component]
        # Deterministic tie handling: the first signed extreme is the governing one.
        governing=max(group,key=lambda q: abs(q.value))
        rows.append(dict(case=case,series=series,rst_path=str(path),scope=scope,
                         selected_elements=count, saved_sets=sets,governing=p is governing,
                         mode=mode, selected_scopes='+'.join(selected_scopes or (scope,)),
                         coordinate_filter=bounds_text(bounds,rule),**asdict(p)))
    return rows


def export_rows(path, rows):
    if not rows:
        raise ValueError('Keine Ergebnisse zum Exportieren.')
    with Path(path).open('w',encoding='utf-8-sig',newline='') as f:
        writer=csv.DictWriter(f,fieldnames=list(rows[0]),delimiter=';')
        writer.writeheader(); writer.writerows(rows)
