"""Read-only copies of saved report data. No MAPDL/DPF or queue mutation."""
from pathlib import Path
import math
from .results_aggregator import find_summary


def _signature(path):
    st = path.stat()
    return st.st_size, st.st_mtime_ns


def saved_curves(case, quantity=None, *, convergence=False):
    curves, notes = [], []
    if convergence:
        from .dt_convergence_archive import read_dt_convergence_series
        data = read_dt_convergence_series(Path(case['convergence_directory']), persist=False)
        source = Path(data['xlsx'])
    else:
        rst = Path(case['rst_file'])
        before = _signature(rst)
        data, source = find_summary(rst)
        if not data or source is None or before != _signature(rst):
            raise ValueError('Keine unveränderte gespeicherte Auswertung vorhanden. Nach der Berechnung erneut öffnen.')
    for key in ('Uz', 'Az'):
        k = key.lower()
        if quantity and quantity.lower() != k:
            continue
        if not convergence and key == 'Az' and str(data.get('analysis_type', case.get('analysis', 'transient'))).lower() == 'static':
            continue
        unit = 'mm' if key == 'Uz' else 'm/s²'
        node = None
        if convergence:
            control = bool(data.get(k + '_control'))
            values = data.get(k + '_control' if control else k, [])
            times = data.get(k + '_control_dt' if control else k + '_dt', [])
            node = data.get(k + '_control_node') if control else None
            label = (f'Node {node}' if node else 'Gespeicherter Kontrollknoten') if control else 'Globale Maxima'
        else:
            node = data.get(k + '_control_node_id')
            if not node:
                continue
            times = data.get('result_times_s', [])
            values = data.get('uz_control_history_mm' if k == 'uz' else 'az_control_history_m_s2', [])
            label = f'Node {node}'
        if not times or not values or len(times) != len(values):
            continue
        if not convergence and len(times) != int(data.get('number_of_result_sets', 0)):
            continue
        pairs = list(zip(map(float, times), map(float, values)))
        if convergence:
            pairs.sort()
        if any(not math.isfinite(x) or not math.isfinite(y) for x,y in pairs) or any(b[0] <= a[0] for a,b in zip(pairs,pairs[1:])):
            continue
        times, values = map(list, zip(*pairs))
        meta = dict(quantity=key, unit=unit, node_id=node, source_file=str(source))
        curves.append(dict(title=f'{key} · Gespeicherte Daten', y_label=f'{key} [{unit}]', x_label='Δt [s]' if convergence else 'Zeit [s]', times=times, values=values, label=label, info_lines=[label], metadata=meta, series_metadata=meta))
        notes.append(f'{key}: {label} · max. |{key}| = {max(map(abs, values)):.6g} {unit}')
    if not convergence:
        notes.append(f'Gespeicherte Ergebnissätze: {data.get("number_of_result_sets", "—")}')
        if data.get('acceleration_source'):
            notes.append(f'Beschleunigungsquelle: {data["acceleration_source"]}')
    return source, curves, notes


def saved_peak_notes(case):
    """Peak-only scans still contain useful scalar results."""
    data, _ = find_summary(Path(case['rst_file']))
    notes = []
    for key, field, node, time, unit in (
        ('Uz', 'maximum_displacement_mm', 'displacement_node_id', 'displacement_time_s', 'mm'),
        ('Az', 'maximum_acceleration_m_s2', 'acceleration_node_id', 'acceleration_time_s', 'm/s²'),
    ):
        value = data.get(field)
        if key == 'Uz':
            peak = (data.get('displacement_peaks') or {}).get('Z') or {}
            if peak:
                value, nid, t = peak.get('maximum_mm'), peak.get('node_id'), peak.get('time_s')
            elif data.get('displacement_mode', 'Z') == 'Z':
                nid, t = data.get(node), data.get(time)
            else:
                continue
        else:
            nid, t = data.get(node), data.get(time)
        if value is not None:
            notes.append(f'max. |{key}| = {float(value):.6g} {unit} · Node {nid} · t = {t} s')
    return notes


def live_read_spec(case, quantity):
    """Require a successful, fresh completion marker and matching summary."""
    import json
    rst = Path(case['rst_file']).resolve()
    marker = rst.with_suffix('.completed.json')
    before = _signature(rst)
    marker_sig = _signature(marker)
    if marker_sig[1] < before[1]:
        raise ValueError('RST wird möglicherweise noch geschrieben (Abschlussmarker veraltet).')
    data = json.loads(marker.read_text(encoding='utf-8'))
    count = int(data.get('actual_result_sets', 0))
    if data.get('return_code') != 0 or count <= 0 or count != int(data.get('expected_result_sets', -1)):
        raise ValueError('Kein vollständig abgeschlossener RST-Lauf.')
    summary, source = find_summary(rst)
    if not summary or source is None or int(summary.get('number_of_result_sets', 0)) != count:
        raise ValueError('Keine zum RST-Abschluss passende Ergebniszusammenfassung.')
    quantity = str(quantity).lower()
    if quantity == 'uz':
        peak = (summary.get('displacement_peaks') or {}).get('Z') or {}
        node = peak.get('node_id') or summary.get('uz_control_node_id')
        if not node and summary.get('displacement_mode') == 'Z':
            node = summary.get('displacement_node_id')
    elif quantity == 'az' and str(summary.get('analysis_type', case.get('analysis', 'transient'))).lower() != 'static':
        node = summary.get('az_control_node_id') or summary.get('acceleration_node_id')
    else:
        raise ValueError('Diese Ergebnisgröße ist für den Lastfall nicht verfügbar.')
    if not node or int(node) <= 0:
        raise ValueError('Kontrollknoten fehlt in der gespeicherten Zusammenfassung.')
    if _signature(rst) != before or _signature(marker) != marker_sig:
        raise ValueError('Lastfall wurde während der Prüfung verändert.')
    return dict(rst=str(rst), signature=list(before), marker=str(marker), marker_signature=list(marker_sig), count=count, node=int(node), quantity=quantity)
