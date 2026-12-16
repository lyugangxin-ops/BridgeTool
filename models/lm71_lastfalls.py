"""Select formal HSLM cases without modifying result archives."""
from dataclasses import dataclass
import math
from pathlib import Path
import re

from .lm71_sections import Section, parse_sections
from .result_paths import DT_DIRECTORY
from .result_series import browser_cases, discover_series
from .results_aggregator import case_metadata, find_summary
from .damping import model_digest

VM_KEYS = ('shear_y', 'shear_z', 'moment_y', 'moment_z')


@dataclass(frozen=True)
class Lastfall:
    rst: Path
    label: str
    track: str
    node: int | None
    sections: tuple[Section, ...]
    missing: tuple[str, ...] = ()
    model_warning: str = ''
    blocked: str = ''


def list_lastfalls(output, model):
    if not output or not Path(output).is_dir() or not model or not Path(model).is_file():
        return []
    model = Path(model).resolve()
    digest = model_digest(model)
    cases = []
    for train, records in browser_cases(discover_series(output)).items():
        if not re.fullmatch(r'A(?:10|[1-9])|B\d*', train, re.I):
            continue
        for record in records:
            rst = Path(record['rst_file']).resolve()
            if record['analysis'] != 'transient' or not rst.is_file() or any(p.casefold() == DT_DIRECTORY.casefold() for p in rst.parts):
                continue
            meta = case_metadata(rst.parent, rst)
            summary, _ = find_summary(rst)
            label = f"HSLM-{train} · {record['speed']:g} km/h · Gleis {record['track'].removeprefix('track')} · {record['damping_label']}"
            blocked = warning = ''
            stored_hash = meta.get('damping_model_hash')
            source = meta.get('source_model')
            if stored_hash and stored_hash != digest:
                blocked = 'Modellprüfsumme weicht ab.'
            elif not stored_hash:
                if source and Path(source).expanduser().resolve() == model:
                    warning = 'Modellpfad stimmt überein; historische Modellprüfsumme fehlt.'
                else:
                    warning = 'Modellidentität nicht eindeutig nachweisbar; bitte bestätigen.'
            if meta.get('track', record['track']) != record['track'] or meta.get('analysis_type') != 'transient':
                blocked = 'Widersprüchliche Lastfall-Metadaten.'
            peak = (summary.get('displacement_peaks') or {}).get('Z') or {}
            try:
                node = int(peak['node_id'])
                if node <= 0 or not math.isfinite(float(peak['maximum_mm'])):
                    raise ValueError()
            except (KeyError, ValueError, TypeError, OverflowError):
                node = None
                blocked = blocked or 'UZ-Ergebnis fehlt. Lastfall zuerst in Ergebnisse lesen.'
            sections = []
            missing = []
            for key in VM_KEYS:
                text = (summary.get('beam_peak_sections') or {}).get(key)
                try:
                    parsed = parse_sections(text) if isinstance(text, str) else ()
                    if len(parsed) != 1:
                        raise ValueError()
                    sections.extend(parsed)
                except ValueError:
                    missing.append(key)
            cases.append(Lastfall(rst, label, record['track'], node, tuple(dict.fromkeys(sections)), tuple(missing), warning, blocked))
    return cases


def selection_values(cases):
    if not cases:
        raise ValueError('Bitte mindestens einen Lastfall auswählen.')
    if any(c.blocked or c.node is None for c in cases):
        raise ValueError('Mindestens ein Lastfall ist nicht auswertbar.')
    tracks = {c.track for c in cases}
    if len(tracks) != 1:
        raise ValueError('Nur Lastfälle desselben Gleises gemeinsam auswählen.')
    nodes = tuple(dict.fromkeys(c.node for c in cases))
    sections = tuple(dict.fromkeys(s for c in cases for s in c.sections))
    if len(nodes) > 16 or len(sections) > 16:
        raise ValueError('Maximal 16 unterschiedliche Kontrollknoten und 16 Balkenschnitte je LM71-Lauf.')
    return cases[0].track, nodes, sections


def compare_uz(cases, results, *, read_history, check_stop=lambda: None):
    """One signed downward peak per selected case, even at shared nodes."""
    lookup = {r['node']: r for r in results}
    rows, warnings = [], []
    for case in cases:
        check_stop()
        base = lookup[case.node]
        down = ratio = None
        try:
            times, values = read_history(case.rst, case.node)
            if not values or len(times) != len(values) or not all(math.isfinite(x) for x in values):
                raise ValueError('UZ-Zeitverlauf unvollständig.')
            down = max(0., max(values)*1000.)
            scaled = base['peak_down_scaled_mm']
            ratio = down/scaled if scaled > 0 else None
        except Exception as exc:
            check_stop()
            warnings.append(f'{case.label}: UZ nicht lesbar: {exc}')
        rows.append(dict(lastfall=case.label, hslm_rst=str(case.rst), node=case.node,
                         first_axle_m=base['placement']['first_axle_m'],
                         lm71_characteristic_mm=base['peak_down_characteristic_mm'],
                         lm71_scaled_mm=base['peak_down_scaled_mm'],
                         hslm_peak_down_mm=down, hslm_to_scaled_lm71=ratio))
    return rows, warnings
