"""Read-only time step previews; never start MAPDL or create cache files."""
from __future__ import annotations

import hashlib
import math
from pathlib import Path

from .apdl_generator import (
    APDLGeneratorError, resolve_rail_coordinates, build_rails, choose_time_step,
    parse_apdl_keypoints, read_rail_nodes,
)
from .result_series import project_result_root

# The shipped APDL model uses BEAM189, one element per line (LESIZE,ALL,1
# divisions) and straight rail lines. Its middle nodes halve the keypoint
# interval. Restrict this estimate to the verified model contents, not a name.
_SHIPPED_MODEL_SHA256 = 'f4503726bb271888f4246ddec0ecf3e63aaeaef3326f0d608088e50bd734e34a'


def preview_stations(model_text: str, output_text: str, track: str):
    """Return (stations, source, estimated). Match the solver's rail cache."""
    if not model_text.strip():
        return (), 'Kein gültiges Brückenmodell', True
    model = Path(model_text)
    tolerance = 1e-4
    try:
        coords = resolve_rail_coordinates(model, track)
        raw = model.read_bytes()
        identity = hashlib.sha256()
        identity.update(str(model.resolve()).encode('utf-8'))
        identity.update(raw)
        identity.update(repr((coords, tolerance)).encode('utf-8'))
        root = project_result_root(output_text or model.parent)
        cache = (root / '_cache' / 'rail_nodes' / identity.hexdigest()[:24]
                 / f'{model.stem}_{track}_rail_nodes.csv')
        if cache.is_file() and cache.stat().st_mtime >= model.stat().st_mtime:
            try:
                rails = read_rail_nodes(cache, coords, tolerance)
                return rails[0].stations, 'Reale FE-Schienenknoten', False
            except (OSError, ValueError, APDLGeneratorError):
                pass
        stations = build_rails(parse_apdl_keypoints(model), coords)[0].stations
        if hashlib.sha256(raw).hexdigest() == _SHIPPED_MODEL_SHA256:
            stations = tuple(x for a,b in zip(stations, stations[1:])
                             for x in (a, (a+b)/2)) + (stations[-1],)
            return stations, 'APDL-Geometrie (BEAM189-Mittelknoten; Vorschau)', True
        return stations, 'APDL-Keypoints (Vorschau; FE-Netz fehlt)', True
    except (OSError, ValueError, APDLGeneratorError):
        return (), 'Schienenabstand nicht bestimmbar', True


def preview_dt(stations, speed_state, ns, max_dt):
    """Use the production solver function at speed extrema (monotonic in v)."""
    if len(stations) < 2:
        raise ValueError('Keine gültigen Schienenstationen.')
    lo, hi = float(speed_state['start']), float(speed_state['end'])
    if not (math.isfinite(lo) and math.isfinite(hi) and 0 < lo <= hi):
        raise ValueError('Ungültiger Geschwindigkeitsbereich.')
    return (choose_time_step(stations, hi / 3.6, ns, max_dt),
            choose_time_step(stations, lo / 3.6, ns, max_dt))


def format_dt_range(bounds, estimated=False):
    lo, hi = bounds
    def fmt(x):
        return f'{x:.6f}'.replace('.', ',')
    value = fmt(lo) if math.isclose(lo, hi, rel_tol=1e-9, abs_tol=1e-12) else f'{fmt(lo)}–{fmt(hi)}'
    return ('≈ ' if estimated else '') + value + ' s'
