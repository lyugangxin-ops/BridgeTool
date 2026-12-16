"""Read-only catalog of existing Grafikstudio result sources."""
from dataclasses import dataclass
from pathlib import Path
from .result_series import discover_series, series_cases, project_result_root
from .grafikstudio import paired_db

@dataclass(frozen=True)
class StudioCase:
    rst: Path
    label: str
    db: Path | None
    modal: bool = False
    model: str = ""
    track: str = ""
    damping: str = ""
    damping_label: str = ""


def matches_case(case, search="", model="", track="", damping=""):
    """Independent filters; the checked state belongs to the source, not the view."""
    haystack = " ".join((case.label, case.damping, case.damping_label,
                         "DB fehlt" if not case.db else "")).casefold()
    return (not model or case.model == model) and (not track or case.track == track) and (
        not damping or damping in (case.damping, case.damping_label)) and all(
        token in haystack for token in search.casefold().split())


def studio_cases(project, modal_dir=None, current=None):
    found = {}
    def add(path, label, modal=False, **metadata):
        path = Path(path).resolve()
        if path in found or not path.is_file():
            return
        try:
            if not path.stat().st_size:
                return
            db = paired_db(path)
        except OSError:
            db = None
        found[path] = StudioCase(path, label, db, modal, **metadata)
    for series in discover_series(project):
        for (train, speed, track, analysis), path in sorted(series_cases(series).items()):
            kind = 'Statisch' if analysis == 'static' else series.label
            damping = ('Statisch' if analysis == 'static' else
                       'Mit Dämpfung' if series.series_id.startswith('Rayleigh_') else
                       'Ohne Dämpfung' if series.series_id.startswith('Ohne_Daempfung') or series.series_id == 'legacy' else 'Unbekannt')
            add(path, f'HSLM-{train} · {speed:g} km/h · {track.replace("track", "Gleis ")} · {kind}',
                model=f'HSLM-{train}', track=track, damping=damping, damping_label=kind)
    root = project_result_root(project)
    for path in sorted((root / 'LM71').glob('track*/*/lm71_*.rst')):
        if path.stem not in {'lm71_scan','lm71_influence'}:
            continue
        add(path, f'LM71 · {path.parent.parent.name.replace("track", "Gleis ")} · {path.parent.name} · {path.stem.removeprefix("lm71_")}',
            model="LM71", track=path.parent.parent.name, damping="Statisch")
    if modal_dir:
        add(Path(modal_dir) / 'modal_analysis.rst', 'Modalanalyse · Eigenformen', True, model='Modalanalyse')
    add(root / 'modal_analysis' / 'modal_analysis.rst', 'Modalanalyse · Eigenformen', True, model='Modalanalyse')
    if current:
        p = Path(current)
        modal = p.stem.lower() == 'modal_analysis'
        add(p, p.stem, modal, model='Modalanalyse' if modal else 'Sonstige',
            damping='' if modal else 'Unbekannt')
    return list(found.values())
