"""Governing cases for the hierarchical result browser, without reading RST data."""
from pathlib import Path
import math

from .result_series import browser_choice_labels
from .results_aggregator import find_summary

SPECS = {
    'uz': ('Uz max', 'resultBrowserDotUz', '#D92D20', 'mm'),
    'az': ('Az max', 'resultBrowserDotAz', '#F5B700', 'm/s²'),
    'reaction': ('R max', 'resultBrowserDotReaction', '#2E6BE6', 'kN'),
}


def _magnitude(value):
    try:
        value = abs(float(value))
        return value if math.isfinite(value) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _az_source(summary):
    source = str(summary.get('acceleration_source') or '').strip().lower()
    if 'ableitung' in source or 'deriv' in source or 'gradient' in source:
        return 'Ableitung'
    if 'dpf' in source or 'rst' in source or 'ansys' in source:
        return 'RST'
    if source.startswith('nicht'):
        return None
    return 'Quelle unbekannt'


def governing_groups(cases):
    """Independent maxima for each damping series, regardless of Az source.

    Compare all computed speeds/tracks of this train as in the original browser.
    Only dynamic cases and actually stored physical quantities are eligible.
    Ties are retained, and unavailable values are not interpreted as zero.
    """
    series = {}
    for case in cases:
        if case.get('analysis') != 'transient':
            continue
        root = Path(case['series_root']).resolve()
        series.setdefault(root, []).append(case)
    groups = []
    labels = browser_choice_labels([records[0] for records in series.values()])
    for (root, records), label in zip(series.items(), labels):
        best = {}
        az_sources = set()
        # Browser records carry the stable series ID, not a translated label.
        damped = str(records[0].get("series_id", "")).startswith("Rayleigh_")
        for case in records:
            if not Path(case["rst_file"]).is_file():
                continue
            try:
                summary, _ = find_summary(Path(case['rst_file']))
            except OSError:
                continue
            if not summary:
                continue
            z = (summary.get('displacement_peaks') or {}).get('Z') or {}
            uz = _magnitude(z.get('maximum_mm'))
            if uz is None and str(summary.get('displacement_mode', '')).upper() == 'Z':
                uz = _magnitude(summary.get('maximum_displacement_mm'))
            az = _magnitude(summary.get('maximum_acceleration_m_s2'))
            source = _az_source(summary)
            reaction = _magnitude(summary.get('maximum_reaction_force_kN'))
            for key, subsource, value in (('uz', '', uz), ('az', source, az), ('reaction', '', reaction)):
                if value is None or subsource is None:
                    continue
                if key == 'az':
                    az_sources.add(subsource)
                if key not in best or value > best[key]['value']:
                    best[key] = {'quantity': key, 'sources': {subsource} if subsource else set(), 'value': value, 'cases': [case]}
                elif value == best[key]['value']:
                    best[key]['cases'].append(case)
                    if subsource:
                        best[key]['sources'].add(subsource)
        if best:
            for peak in best.values():
                peak['source'] = ' / '.join(sorted(peak.pop('sources')))
            groups.append({'root': root, 'label': label, 'damped': damped,
                           'mixed_az': len(az_sources) > 1,
                           'peaks': [best[key] for key in SPECS if key in best]})
    return groups


def _description(peak):
    name, _, _, unit = SPECS[peak['quantity']]
    if peak['source']:
        name += f" ({peak['source']})"
    return f"{name}: {peak['value']:.5g} {unit}"


def _matching(groups, cases):
    paths = {Path(c['rst_file']).resolve() for c in cases}
    for group in groups:
        for peak in group['peaks']:
            if any(Path(c['rst_file']).resolve() in paths for c in peak['cases']):
                yield group, peak


def _source_note(group, peak):
    if peak['quantity'] == 'az' and group['mixed_az']:
        return ' · Gemischte Beschleunigungsquellen; nur eingeschränkt vergleichbar.'
    return ''


def peak_dots(groups, cases):
    """One dot per quantity and damping state; tooltip retains exact series/source."""
    entries = {}
    for group, peak in _matching(groups, cases):
        key = (peak['quantity'], group['damped'])
        entries.setdefault(key, []).append(f"{group['label']} — {_description(peak)}{_source_note(group, peak)}")
    return [("\n".join(entries[(key, damped)]), SPECS[key][1] + ('' if damped else 'Hollow'))
            for key in SPECS for damped in (True, False) if (key, damped) in entries]


def peak_summary_html(groups, cases=None):
    """Two-line legend only; case details remain in peak_dots tooltips."""
    if cases is None:
        has_peaks = any(g['peaks'] for g in groups)
    else:
        has_peaks = any(_matching(groups, cases))
    if not has_peaks:
        return ''
    entries = [
        f'<span style="color:{color};">●○</span> {name}'
        for name, _, color, _ in SPECS.values()
    ]
    return ' &nbsp;·&nbsp; '.join(entries) + '<br>● Mit Dämpfung &nbsp;·&nbsp; ○ Ohne Dämpfung'
