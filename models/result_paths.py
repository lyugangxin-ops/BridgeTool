"""Shared physical case and logical report paths.

output_analysis/HSLM-A1/144kmh_track1/Dynamisch/Ohne_Daempfung/
output_analysis/HSLM-A1/144kmh_track1/Dynamisch/Mit_Daempfung/Rayleigh_<id>/
output_analysis/HSLM-A1/144kmh_track1/Statisch/

Search stage and time step do not change the normal result directory.
Legacy directories remain readable until explicitly integrated.
"""
from __future__ import annotations

import math
import re
from pathlib import Path

# Legacy names are retained because older files and report code still use them.
MODES = {
    "fast": "Schnellscan",
    "schnellscan": "Schnellscan",
    "standard": "Standard",
    "fine": "Fein",
    "fein": "Fein",
}
MODE_CODES = {"Schnellscan": "fast", "Standard": "standard", "Fein": "fine"}
LEGACY = re.compile(
    r"^(?P<train>.+)_v(?P<speed>\d+(?:[._]\d+)?)_"
    r"(?P<track>track\d+)_(?P<analysis>transient|static)_"
    r"(?P<mode>schnellscan|standard|fein|fast|fine)$",
    re.I,
)


def train_name(value: str) -> str:
    name = str(value).strip().upper().replace(" ", "_")
    if re.fullmatch(r"A(?:10|[1-9])|B", name):
        name = "HSLM-" + name
    if not name or re.search(r'[<>:"/\\|?*]', name) or name in {".", ".."}:
        raise ValueError("Ungültiger Zugname")
    return name


def mode_name(value: str) -> str:
    """Legacy helper used by older reports/controllers."""
    try:
        return MODES[str(value).strip().lower()]
    except KeyError as exc:
        raise ValueError(f"Unbekannter Berechnungsmodus: {value}") from exc


# Physical layout is independent of the report/index directory.  _series
# contains only settings and generated reports, never a second copy of RSTs.
SPEED_TRACK = re.compile(r"(?P<speed>\d+(?:[._]\d+)?)_?kmh_(?P<track>track\d+)$", re.I)


def physical_case_info(path: str | Path):
    """Return (project root, train, speed, track, series) for a new case."""
    from .result_series import SERIES_RE
    p = Path(path).resolve()
    for item in (p, *p.parents):
        match = SPEED_TRACK.fullmatch(item.name)
        if not match or item.parent.parent.name.lower() != 'output_analysis':
            continue
        try:
            relative = p.relative_to(item).parts
        except ValueError:
            continue
        if not relative:
            return None
        # Both CaseLayout (flat dynamic branches) and the explicit new
        # Dynamisch level are readable, including protected convergence files.
        if relative[0] == 'Dynamisch':
            relative = relative[1:]
        if not relative:
            continue
        branch = relative[0]
        if branch == 'Statisch' or branch.startswith('Statisch_Archiv'):
            series = 'Ohne_Daempfung' if branch == 'Statisch' else branch
        elif branch.startswith('Ohne_Daempfung') and SERIES_RE.fullmatch(branch):
            series = branch
        elif branch == 'Mit_Daempfung' and len(relative) >= 2 and SERIES_RE.fullmatch(relative[1]):
            series = relative[1]
        else:
            continue
        return item.parent.parent, item.parent.name, float(match['speed'].replace('_','.')), match['track'].lower(), series
    return None


def series_index_root(root: Path, series: str) -> Path:
    return root / '_series' / series


def analysis_root(path: str | Path) -> Path:
    path = Path(path).resolve()
    from .result_series import SERIES_RE
    info = physical_case_info(path)
    if info:
        return series_index_root(info[0], info[4])
    for parent in (path, *path.parents):
        if parent.parent.name == '_series' and parent.parent.parent.name == 'output_analysis':
            return parent
        if parent.name.lower() == 'output_analysis':
            return parent
        if SERIES_RE.fullmatch(parent.name):
            return parent / 'output_analysis'
    if LEGACY.fullmatch(path.name):
        path = path.parent
    return path / 'output_analysis'


def parameter_series(parameters: dict) -> str:
    from .result_series import SERIES_RE
    if str(parameters.get('analysis_type', 'transient')).lower() == 'static':
        return 'Ohne_Daempfung'
    explicit = parameters.get('result_series_id')
    if explicit and SERIES_RE.fullmatch(str(explicit)):
        return str(explicit)
    root = analysis_root(parameters['output_dir'])
    if root.parent.name == '_series' and SERIES_RE.fullmatch(root.name):
        return root.name
    if root.name == 'output_analysis' and SERIES_RE.fullmatch(root.parent.name):
        return root.parent.name
    from .damping import solver_coefficients, damping_series_id
    a, b = solver_coefficients(parameters)
    if a or b:
        return damping_series_id(parameters)
    return 'Ohne_Daempfung'


DT_DIRECTORY = "dt_Konvergenz"


def is_convergence(parameters: dict) -> bool:
    return bool(parameters.get("dt_convergence_mode")) or str(parameters.get("time_step_mode", "")).lower() == "convergence"


def is_convergence_path(path: str | Path) -> bool:
    return any(part.casefold() == DT_DIRECTORY.casefold() for part in Path(path).parts)


def new_case_directory(parameters: dict) -> Path:
    """One physical case per train / speed / track / damping configuration."""
    from .result_series import project_result_root
    speed = float(parameters['speed_kmh'])
    if not math.isfinite(speed) or speed <= 0:
        raise ValueError('Geschwindigkeit muss positiv und endlich sein')
    track = str(parameters.get('track', 'track1')).lower()
    if not re.fullmatch(r'track\d+', track):
        raise ValueError('Ungültiges Gleis')
    root = project_result_root(parameters['output_dir'])
    case = root / train_name(parameters.get('train_code', parameters.get('train',''))) / f'{speed:g}kmh_{track}'
    if str(parameters.get('analysis_type', 'transient')).lower() == 'static':
        if is_convergence(parameters):
            raise ValueError('Δt-Konvergenz ist nur für transiente Lastfälle verfügbar.')
        return case / 'Statisch'
    series = parameter_series(parameters)
    if series.startswith('Statisch'):
        series = 'Ohne_Daempfung'
    dynamic = case / 'Dynamisch'
    directory = dynamic / 'Mit_Daempfung' / series if series.lower().startswith('rayleigh_') else dynamic / series
    return directory / DT_DIRECTORY if is_convergence(parameters) else directory


def _structured_legacy_directories(parameters: dict) -> list[Path]:
    root = analysis_root(parameters["output_dir"])
    train = train_name(parameters.get("train_code", parameters.get("train", "")))
    speed = f"{float(parameters['speed_kmh']):g}_kmh"
    return [
        root / train / mode / speed
        for mode in ("Schnellscan", "Standard", "Fein")
    ]


def legacy_directories(parameters: dict) -> list[Path]:
    """Only historical folders of the requested physical damping series."""
    from .result_series import project_result_root, legacy_series_roots
    root = project_result_root(parameters['output_dir'])
    series = parameter_series(parameters)
    train = train_name(parameters.get('train_code', parameters.get('train', '')))
    speed = f"{float(parameters['speed_kmh']):g}"
    track = parameters.get('track', 'track1')
    analysis = parameters.get('analysis_type', 'transient')
    if parameters.get('dt_convergence_mode') or parameters.get('time_step_mode') == 'convergence':
        # Convergence protection and Excel archive must stay in the same folder.
        return []
    old_roots = [path for path, ident, _ in legacy_series_roots(root) if
                 (ident == series or (series == 'Ohne_Daempfung' and ident == 'legacy') or ident == series+'@extern')]
    candidates = []
    # Previous CaseLayout files remain reusable until the user integrates them.
    if str(analysis).lower() != 'static':
        new = new_case_directory(parameters)
        if new.parent.name == 'Dynamisch':
            candidates.append(new.parent.parent / new.name)
        elif new.parent.name == 'Mit_Daempfung' and new.parent.parent.name == 'Dynamisch':
            candidates.append(new.parent.parent.parent / 'Mit_Daempfung' / new.name)
    for old in old_roots:
        candidates.append(old / train / f'{speed}_kmh')
        candidates.extend(old / train / mode / f'{speed}_kmh' for mode in ('Schnellscan','Standard','Fein'))
        for mode in ('schnellscan','standard','fein','fast','fine'):
            for t in (train, train.removeprefix('HSLM-')):
                name=f"{t}_v{speed.replace('.', '_')}_{track}_{analysis}_{mode}"
                candidates.extend([old.parent / name, old / name])
    original=Path(parameters['output_dir']).resolve()
    if LEGACY.fullmatch(original.name) and series=='Ohne_Daempfung':
        candidates.insert(0,original)
    return list(dict.fromkeys(candidates))


def selected_case_directory(parameters: dict) -> Path:
    """Prefers the new neutral folder, otherwise reuses an existing legacy one."""
    new = new_case_directory(parameters)
    if is_convergence(parameters):
        return new
    expected_name = f"{job_name(parameters, new)}.rst"
    if (new / expected_name).is_file():
        return new

    from .result_series import _case_rank
    candidates = [candidate for candidate in legacy_directories(parameters)
                  if (candidate / f"{job_name(parameters, candidate)}.rst").is_file()]
    return max(candidates,key=lambda d:_case_rank(d/f"{job_name(parameters,d)}.rst")) if candidates else new


def job_name(parameters: dict, directory: Path) -> str:
    train = str(parameters["train"]).upper().replace("HSLM-", "").replace(" ", "_")
    speed = f"{float(parameters['speed_kmh']):g}".replace(".", "_")
    name = f"{train}_{speed}kmh_{parameters['track']}"
    # Static and transient files retain their original job names.
    if (
        "output_analysis" in [p.name.lower() for p in (directory, *directory.parents)]
        and parameters.get("analysis_type", "transient") == "static"
    ):
        name += "_static"
    return name


def directory_metadata(directory: Path) -> dict:
    """Extracts basic metadata from current and historic directory layouts."""
    directory = Path(directory)
    info = physical_case_info(directory)
    if info:
        _, train, speed, track, series = info
        return dict(train=train_name(train), speed_kmh=speed, track=track,
                    **({"analysis_type":"static"} if directory.name.startswith("Statisch") else {}))
    match = LEGACY.fullmatch(directory.name)
    if match:
        d = match.groupdict()
        return dict(
            train=train_name(d["train"]),
            speed_kmh=float(d["speed"].replace("_", ".")),
            track=d["track"],
            analysis_type=d["analysis"].lower(),
            calculation_mode=MODE_CODES[mode_name(d["mode"])],
        )

    # New layout: output_analysis/HSLM-Ax/300_kmh
    if directory.name.endswith("_kmh"):
        try:
            speed = float(directory.name[:-4].replace("_", "."))
        except ValueError:
            return {}

        parent_name = directory.parent.name
        if parent_name.lower() in MODES:
            # Old structured layout.
            try:
                return dict(
                    train=train_name(directory.parent.parent.name),
                    speed_kmh=speed,
                    calculation_mode=MODE_CODES[mode_name(parent_name)],
                )
            except ValueError:
                return {}

        try:
            return dict(
                train=train_name(parent_name),
                speed_kmh=speed,
            )
        except ValueError:
            return {}
    return {}
