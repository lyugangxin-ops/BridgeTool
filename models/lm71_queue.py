"""LM71 queue references with stable task identities and archived/manual inputs."""
import hashlib
import json
import math
from dataclasses import asdict, replace
from pathlib import Path
from .damping import damping_series_id, model_digest
from .lm71 import LM71Request, dynamic_factor, validate
from .lm71_lastfalls import list_lastfalls, selection_values
from .lm71_sections import parse_sections, Section
from .result_series import browser_cases, discover_series
from .result_paths import is_convergence_path
from .results_aggregator import case_metadata, find_summary


def reference_fingerprint(state):
    value = dict(state)
    if value.get('damping') is not None:
        value['damping'] = asdict(value['damping'])
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def reference_ids(state):
    cfg = state.get('lm71', {})
    if cfg.get('source', 'queue') != 'queue':
        return ()
    if 'references' in cfg:
        return tuple(r['id'] for r in cfg['references'])
    return (cfg['reference_id'],) if 'reference_id' in cfg else ()


def valid_order(tasks, order):
    positions = {ident: i for i, ident in enumerate(order)}
    for ident, state in tasks.items():
        if state.get('kind') != 'lm71':
            continue
        cfg = state.get('lm71', {})
        source = cfg.get('source', 'queue')
        if source not in ('queue', 'archive', 'manual'):
            return False
        refs = reference_ids(state)
        if source == 'queue' and (not refs or len(set(refs)) != len(refs)):
            return False
        if any(r not in positions or positions[r] >= positions[ident] or tasks[r].get('kind') != 'cases' for r in refs):
            return False
    return True


def can_run_now(source, selected_ids, states, idle):
    if not idle or source not in ("queue", "archive", "manual"):
        return False
    return source != "queue" or (bool(selected_ids) and all(states.get(i) == "Abgeschlossen" for i in selected_ids))


def parse_nodes(text):
    import re
    tokens = [s for s in re.split(r'[;,\s]+', text.strip()) if s]
    if any(not re.fullmatch(r'[1-9][0-9]*', s) for s in tokens):
        raise ValueError('Kontrollknoten als positive ganze IDs eingeben.')
    nodes = tuple(dict.fromkeys(map(int, tokens)))
    if len(nodes) > 16:
        raise ValueError('Maximal 16 Kontrollknoten.')
    return nodes


def archive_signature(rst):
    from .live_report import live_read_spec
    spec = live_read_spec({'rst_file': rst, 'analysis': 'transient'}, 'uz')
    return {k: spec[k] for k in ('signature', 'marker_signature', 'count')}


def _queue_reference(refcfg, tasks, states, output):
    ident = refcfg['id']; reference = tasks.get(ident)
    if not reference or states.get(ident) != 'Abgeschlossen':
        raise ValueError(f'LM71: Referenzauftrag {ident} noch nicht vollständig abgeschlossen.')
    if reference_fingerprint(reference) != refcfg['fingerprint']:
        raise ValueError('LM71: Referenzauftrag geändert. LM71-Auftrag erneut bearbeiten.')
    damping = reference.get('damping')
    series = damping_series_id({**damping.parameters(), 'damping_model_hash':reference['damping_hash']}) if damping else 'Ohne_Daempfung'
    records = browser_cases(discover_series(output)).get(refcfg['train'].removeprefix('HSLM-'), [])
    matches = {Path(r['rst_file']).resolve() for r in records if r['analysis']=='transient' and r['series_id']==series and r['track']==refcfg['track'] and float(r['speed'])==float(refcfg['speed']) and not is_convergence_path(r['rst_file'])}
    if len(matches) != 1:
        raise ValueError('LM71: Referenz-RST fehlt oder ist nicht eindeutig.')
    rst = next(iter(matches))
    archive_signature(rst)
    # The formal case path may be reused at another dt. Reject mismatched
    # manually specified dt rather than silently compare against a different job.
    profile = reference.get('case', {})
    if profile.get('time_step_mode') == 'manual':
        actual = case_metadata(rst.parent, rst).get('dt_s')
        expected = profile.get('manual_dt_s')
        if actual is None or expected is None or not math.isclose(float(actual), float(expected), rel_tol=1e-5, abs_tol=1e-9):
            raise ValueError('LM71: Zeitschritt der Referenz-RST stimmt nicht mit dem Auftrag überein.')
    return rst


def scoped_case_sections(rst, lines, selection, vm, progress=lambda *_:None, cancelled=lambda:False, *, cache_dir=None):
    from .beam_scope import selection_args, read_extrema_multi
    scopes, manual, bounds, rule = selection_args(selection)
    results = read_extrema_multi(rst, lines, scopes, manual, 'combined', progress, cancelled, bounds=bounds, rule=rule, subtract_baseline=True,
        components=tuple({'v':'Vz','m':'My'}[q] for q in vm), cache_dir=cache_dir)
    peaks = next(iter(results.values()))[0]
    sections = []
    for key in vm:
        component = {'v':'Vz', 'm':'My'}[key]
        peak = max((p for p in peaks if p.component == component), key=lambda p: abs(p.value))
        sections.append(Section(peak.element, peak.end))
    return tuple(dict.fromkeys(sections))


def build_request(state, tasks, states, model, output, executable, processors, *, progress=lambda *_:None, cancelled=lambda:False):
    cfg = state['lm71']; source = cfg.get('source', 'queue')
    model = Path(model).resolve(); output = Path(output).resolve()
    if model_digest(model) != cfg['model_hash']:
        raise ValueError('LM71: Brückenmodell wurde seit der Auftragsanlage geändert.')
    quantities = tuple(cfg.get('quantities', ['uz', 'v', 'm'] if cfg.get('sections') else ['uz']))
    if not quantities or not set(quantities) <= {'uz', 'v', 'm'}:
        raise ValueError('LM71: Ergebnisgrößen auswählen.')
    vm = tuple(k for k in quantities if k != 'uz')
    mode = cfg.get('mode', 'direct')
    if vm and mode != 'direct':
        raise ValueError('Für V/M ist nur die direkte Auswertung verfügbar.')
    cases = (); rsts = ()
    if source == 'manual':
        track = cfg['track']; nodes = parse_nodes(cfg.get('nodes', '')) if 'uz' in quantities else ()
        sections = parse_sections(cfg.get('manual_sections', '')) if vm else ()
        if ('uz' in quantities and not nodes) or (vm and not sections):
            raise ValueError('Kontrollknoten bzw. Balkenschnitte fehlen.')
    else:
        if source == 'queue':
            refs = cfg.get('references') or [dict(id=cfg['reference_id'], fingerprint=cfg['reference_fingerprint'], train=cfg['train'], speed=cfg['speed'], track=cfg['track'])]
            rsts = tuple(_queue_reference(r, tasks, states, output) for r in refs)
        elif source == 'archive':
            rsts = tuple(Path(r['rst']).resolve() for r in cfg['archives'])
            for r, rst in zip(cfg['archives'], rsts):
                if archive_signature(rst) != r['signature']:
                    raise ValueError('LM71: Gespeicherter Referenzlastfall wurde verändert. Erneut auswählen.')
        else:
            raise ValueError('Unbekannte LM71-Referenzart.')
        if not rsts or len(set(rsts)) != len(rsts):
            raise ValueError('LM71: Referenz-RSTs müssen vorhanden und eindeutig sein.')
        available = {c.rst: c for c in list_lastfalls(output, model) if not c.blocked and not c.model_warning}
        if any(r not in available for r in rsts):
            raise ValueError('LM71: Modellidentität bzw. UZ-Kontrollknoten nicht eindeutig nachgewiesen.')
        cases = tuple(available[r] for r in rsts)
        if vm and cfg.get('beam_selection') is not None:
            from .beam_scope import read_model_lines
            lines = read_model_lines(model)
            from .result_series import project_result_root
            cache_dir = project_result_root(output) / '_cache' / 'lm71_scoped_extrema'
            filtered = []
            for i,c in enumerate(cases):
                if cancelled(): raise InterruptedError('LM71-Auswertung abgebrochen.')
                sections = scoped_case_sections(c.rst, lines, cfg['beam_selection'], vm,
                    lambda p,msg: progress(f'{c.label}: {msg}', int(100*(i+p/100)/len(cases))), cancelled, cache_dir=cache_dir)
                filtered.append(replace(c, sections=sections))
            cases = tuple(filtered)
        elif vm:
            keys = tuple(k for q in vm for k in (('shear_y','shear_z') if q == 'v' else ('moment_y','moment_z')))
            filtered = []
            for c in cases:
                summary, _ = find_summary(c.rst)
                sections = []
                for key in keys:
                    parsed = parse_sections((summary.get('beam_peak_sections') or {}).get(key) or '')
                    if len(parsed) != 1:
                        raise ValueError(f'LM71: {key} fehlt in {c.label}. Ergebnisse ergänzen.')
                    sections.extend(parsed)
                filtered.append(replace(c, sections=tuple(dict.fromkeys(sections))))
            cases = tuple(filtered)
        else:
            cases = tuple(replace(c, sections=()) for c in cases)
        track, nodes, sections = selection_values(cases)
        if 'uz' not in quantities:
            nodes = ()
        if not vm:
            sections = ()
    variant = int(cfg['phi_variant']); length = float(cfg['length']) if variant else None
    phi = dynamic_factor(length, variant) if variant else 1.0
    request = LM71Request(model, output, track=track, nodes=nodes, sections=sections, dx_m=float(cfg['dx']), mode=mode, alpha=float(cfg['alpha']), phi=phi, phi_basis=f'Phi{variant}' if variant else 'no_phi', determinant_length_m=length, hslm_rsts=rsts, hslm_cases=cases, executable=Path(executable), processors=processors, compare_displacement='uz' in quantities, vm_components=vm or ('v','m'))
    if vm and source != 'manual' and cfg.get('beam_selection') is not None:
        request = replace(request, beam_selection=cfg['beam_selection'])
    validate(request)
    return request
