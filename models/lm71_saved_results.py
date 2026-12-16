"""Read completed LM71 summaries without invoking MAPDL or DPF."""
from __future__ import annotations
import json
from pathlib import Path
from .result_series import project_result_root

HEADERS = (
    ('Knoten', '1. Achse x [m]', 'LM71 stat. [mm]', 'α · Φ · LM71 [mm]', 'HSLM / LM71 skaliert'),
    ('Lastfall', 'Knoten', '1. Achse x [m]', 'LM71 stat. [mm]', 'α · Φ · LM71 [mm]', 'HSLM [mm]', 'HSLM / LM71 skaliert'),
    ('Element:Ende', 'Lokal', 'Extremum', '1. Achse x [m]', 'LM71 stat.', 'α · Φ · LM71', 'HSLM (RST)', 'HSLM / LM71 skaliert'),
)
TABS = ('Absenkung UZ', 'HSLM / LM71 UZ', 'Schnittgrößen V/M')


def _fmt(value, spec='.3f'):
    if value is None:
        return '–'
    try:
        return format(float(value), spec)
    except (ValueError, TypeError, OverflowError):
        return '–'


def _position(value):
    return 'nur Streckenlast' if value is None else _fmt(value)


def result_rows(summary):
    """Use stored values only; ratios are never recomputed or rescaled."""
    uz, compare, vm = [], [], []
    for r in summary.get('results', []):
        uz.append((str(r['node']), _position(r['placement']['first_axle_m']),
            _fmt(r['peak_down_characteristic_mm']), _fmt(r['peak_down_scaled_mm']),
            _fmt(r.get('hslm_to_scaled_lm71'))))
    for r in summary.get('uz_comparisons', []):
        compare.append((str(r['lastfall']), str(r['node']), _position(r['first_axle_m']),
            _fmt(r['lm71_characteristic_mm']), _fmt(r['lm71_scaled_mm']),
            _fmt(r.get('hslm_peak_down_mm')), _fmt(r.get('hslm_to_scaled_lm71'))))
    for r in summary.get('section_results', []):
        y = r.get('hslm')
        name = r.get('hslm_lastfall') or Path(r.get('hslm_rst') or '').stem
        val = _fmt(y, '.4g')
        if y is not None and name:
            val += ' · ' + str(name)
        vm.append((f"{r['element_id']}:{r['end']}", f"{r['component_local']} [{r['unit']}]", str(r['limit']),
            _position(r['first_axle_m']), _fmt(r['lm71_characteristic'], '.4g'),
            _fmt(r['lm71_scaled'], '.4g'), val, _fmt(r.get('hslm_to_scaled_lm71'))))
    return uz, compare, vm


def saved_runs(output):
    """Return valid completed summaries newest first, and unreadable count."""
    if not str(output).strip():
        return [], 0
    root = project_result_root(output) / 'LM71'
    runs, invalid = [], 0
    for p in root.glob('track*/*/lm71_summary.json'):
        try:
            s = json.loads(p.read_text(encoding='utf-8-sig'))
            if not isinstance(s, dict) or s.get('load_model') != 'LM71':
                raise ValueError('not LM71')
            rows = result_rows(s)
            if not any(rows):
                raise ValueError('no results')
            runs.append((p, s, rows, p.stat().st_mtime))
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            invalid += 1
    runs.sort(key=lambda r: (r[3], str(r[0])), reverse=True)
    return runs, invalid


def run_label(path, summary):
    date = path.parent.name
    if len(date) >= 15 and date[:8].isdigit():
        date = f'{date[6:8]}.{date[4:6]}.{date[:4]} {date[9:11]}:{date[11:13]}:{date[13:15]}'
    track = str(summary.get('track', path.parent.parent.name)).replace('track', 'Gleis ')
    model = Path(str(summary.get('model', '')).replace('\\', '/')).name
    return f"{date} · {track} · α={_fmt(summary.get('alpha'), 'g')} · Φ={_fmt(summary.get('phi'), '.5f')}" + (f' · {model}' if model else '')
