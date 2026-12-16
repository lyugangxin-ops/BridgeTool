"""Summary-first aggregation; no MAPDL solves, interpolation or legacy deletion.

Fast incremental master aggregation:
- Normal BridgeTool runs no longer rescan every historical RST.
- A small persistent index tracks one normalized record per RST.
- Only new/changed summary cases are reparsed.
- results_master.xlsx is rebuilt only when something actually changed.
- read_missing=True keeps the old full-scan behavior for an explicit rebuild.

CLI: python -m models.results_aggregator <project-or-output-directory>
Use --read-missing to evaluate RST files without reusable summaries once via DPF.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import re
import tempfile
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable

from .result_paths import analysis_root, directory_metadata, mode_name, train_name

_LOCK = threading.RLock()
PRIORITY = {"Schnellscan": 1, "Standard": 2, "Fein": 3}
_INDEX_VERSION = 2
_INDEX_NAME = ".results_master_index.json"


@dataclass(frozen=True)
class CaseResult:
    train: str
    track: str
    analysis_type: str
    calculation_mode: str
    search_step: str | None
    analysis_workflow: str | None
    speed_kmh: float
    dt_s: float | None
    number_of_result_sets: int | None
    displacement_mode: str
    # Kompatibilitätswert entsprechend dem im Summary ausgewählten Modus.
    maximum_displacement_mm: float | None
    # Für die wissenschaftliche Auswertung explizit beide Größen speichern.
    maximum_displacement_total_mm: float | None
    maximum_displacement_z_mm: float | None
    displacement_z_time_s: float | None
    displacement_z_result_set: int | None
    displacement_z_node_id: int | None
    maximum_acceleration_m_s2: float | None
    maximum_stress_mpa: float | None
    maximum_reaction_force_kN: float | None
    displacement_time_s: float | None
    displacement_result_set: int | None
    displacement_node_id: int | None
    acceleration_time_s: float | None
    acceleration_result_set: int | None
    acceleration_node_id: int | None
    stress_time_s: float | None
    stress_result_set: int | None
    stress_element_id: int | None
    reaction_force_time_s: float | None
    reaction_force_result_set: int | None
    reaction_force_node_id: int | None
    stress_description: str | None
    rst_path: str
    result_json_path: str
    acceleration_source: str = "Quelle unbekannt"
    result_series: str = "Bestand"

    @property
    def key(self) -> tuple:
        # Ein RST enthält TOTAL/X/Y/Z gemeinsam. Der ausgewählte GUI-Modus darf
        # denselben physikalischen Lastfall daher nicht künstlich duplizieren.
        return (self.train, self.track, self.analysis_type, self.speed_kmh)


def _json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_json_atomic(path: Path, payload: dict) -> bool:
    """Persistiert den Index atomar; Fehler dürfen die Analyse nie stoppen."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            suffix=".json",
            dir=path.parent,
            delete=False,
        ) as handle:
            tmp = Path(handle.name)
            json.dump(payload, handle, ensure_ascii=False, indent=2)
        try:
            tmp.replace(path)
            return True
        finally:
            tmp.unlink(missing_ok=True)
    except OSError:
        return False


def _basename(value: str) -> str:
    return str(value).replace("\\", "/").rsplit("/", 1)[-1]


def case_metadata(directory: Path, rst: Path) -> dict:
    meta = directory_metadata(directory)
    stem = rst.stem
    match = re.fullmatch(
        r"(.+?)_(\d+(?:_\d+)?)kmh_(track\d+)(?:_(static|transient))?",
        stem,
        re.I,
    )
    if match:
        train, speed, track, analysis = match.groups()
        meta.update(
            train=train_name(train),
            speed_kmh=float(speed.replace("_", ".")),
            track=track,
        )
        if analysis:
            meta["analysis_type"] = analysis.lower()

    # Match exact APDL basename, never another track's JSON in the same folder.
    apdl_stem = stem.removesuffix("_static").removesuffix("_transient")
    analysis = meta.get(
        "analysis_type",
        "static" if stem.endswith("_static") else "transient",
    )
    generation = _json(directory / f"run_{apdl_stem}_{analysis}.json")
    for key in (
        "train",
        "track",
        "speed_kmh",
        "analysis_type",
        "dt_s",
        "source_model",
        "calculation_mode",
        "calculation_mode_name",
        "search_step",
        "analysis_workflow",
        "saved_results",
        "direct_acceleration_required",
        "selected_results",
        "time_steps",
        "damping_alpha", "damping_beta", "damping_f1_hz",
        "damping_f2_hz", "damping_zeta_percent", "damping_model_hash",
    ):
        if key in generation:
            meta[key] = generation[key]
    meta.setdefault("analysis_type", analysis)

    if "dt_s" not in meta or "time_steps" not in meta:
        apdl = directory / f"run_{apdl_stem}_{analysis}.apdl"
        try:
            # Legacy cleanup may have removed JSON. Read only the APDL header.
            with apdl.open("r", encoding="utf-8", errors="replace") as handle:
                header = handle.read(32768)
            dt = re.search(r"! Zeitschrittweite:\s*([0-9.eE+-]+)\s*s", header)
            count = re.search(r"/COM,BRIDGETOOL_PROGRESS,\d+,(\d+)", header)
            if dt:
                meta.setdefault("dt_s", float(dt[1]))
            if count:
                meta.setdefault("time_steps", int(count[1]))
        except (OSError, ValueError):
            pass
    return meta


def _valid_summary(data: dict, rst: Path) -> bool:
    try:
        return (
            int(data.get("number_of_result_sets", 0)) > 0
            and math.isfinite(float(data["maximum_displacement_mm"]))
            and _basename(data.get("rst_file", rst.name)) == rst.name
        )
    except (TypeError, ValueError, KeyError):
        return False


def find_summary(rst: Path) -> tuple[dict, Path | None]:
    """Only stat the RST; never open its contents when a summary is available."""
    signature = None
    if rst.is_file():
        st = rst.stat()
        signature = {"size": st.st_size, "mtime_ns": st.st_mtime_ns}

    for path in (
        rst.with_name(rst.stem + "_results.json"),
        rst.with_name(rst.stem + ".bridgetool_cache.json"),
    ):
        payload = _json(path)
        summary = payload.get("summary", payload)
        if not isinstance(summary, dict) or not _valid_summary(summary, rst):
            continue

        metadata = payload.get("metadata")
        stored = metadata.get("rst") if isinstance(metadata, dict) else None
        if signature and stored and stored != signature:
            continue
        if signature and not stored and path.stat().st_mtime_ns < signature["mtime_ns"]:
            continue
        return summary, path
    return {}, None


def _number(data: dict, key: str, integer: bool = False):
    value = data.get(key)
    if value is None:
        return None
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"Nicht-endlicher Wert: {key}")
    return int(number) if integer else number


def _displacement_peak(summary: dict, mode: str) -> dict:
    peaks = summary.get("displacement_peaks")
    if isinstance(peaks, dict):
        value = peaks.get(mode.upper())
        if isinstance(value, dict):
            return value
    return {}


def normalize(meta: dict, summary: dict, rst: Path, source: Path) -> CaseResult:
    speed = float(meta["speed_kmh"])
    if not math.isfinite(speed) or speed <= 0:
        raise ValueError("Ungültige Geschwindigkeit")

    total_peak = _displacement_peak(summary, "TOTAL")
    z_peak = _displacement_peak(summary, "Z")

    # Rückwärtskompatibilität für ältere Zusammenfassungen, die nur den
    # jeweils ausgewählten Modus als Maximum gespeichert haben.
    selected_mode = str(summary.get("displacement_mode", "UNKNOWN")).upper()
    selected_max = _number(summary, "maximum_displacement_mm")
    total_mm = (
        _number(total_peak, "maximum_mm")
        if total_peak
        else (selected_max if selected_mode == "TOTAL" else None)
    )
    z_mm = (
        _number(z_peak, "maximum_mm")
        if z_peak
        else (selected_max if selected_mode == "Z" else None)
    )

    data = dict(
        train=train_name(meta["train"]),
        track=str(meta["track"]),
        analysis_type=str(summary.get("analysis_type", meta["analysis_type"])),
        calculation_mode=(
            mode_name(meta["calculation_mode"])
            if meta.get("calculation_mode")
            else "Berechnung"
        ),
        search_step=(
            str(meta.get("search_step")) if meta.get("search_step") else None
        ),
        analysis_workflow=(
            str(meta.get("analysis_workflow"))
            if meta.get("analysis_workflow")
            else None
        ),
        speed_kmh=speed,
        dt_s=_number(meta, "dt_s"),
        number_of_result_sets=_number(summary, "number_of_result_sets", True),
        displacement_mode=selected_mode,
        maximum_displacement_mm=selected_max,
        maximum_displacement_total_mm=total_mm,
        maximum_displacement_z_mm=z_mm,
        displacement_z_time_s=(
            _number(z_peak, "time_s") if z_peak else None
        ),
        displacement_z_result_set=(
            _number(z_peak, "result_set", True) if z_peak else None
        ),
        displacement_z_node_id=(
            _number(z_peak, "node_id", True)
            if z_peak and z_peak.get("node_id") is not None
            else None
        ),
        maximum_acceleration_m_s2=(None if summary.get("acceleration_source") in ("Nicht ausgewählt", "Nicht definiert (statische Analyse)") else _number(summary, "maximum_acceleration_m_s2")),
        maximum_stress_mpa=_number(summary, "maximum_equivalent_stress_mpa"),
        maximum_reaction_force_kN=_number(summary, "maximum_reaction_force_kN"),
        stress_description=summary.get("stress_description"),
        rst_path=str(rst.resolve()),
        result_json_path=str(source.resolve()),
        acceleration_source=str(summary.get("acceleration_source") or "Quelle unbekannt"),
        result_series=next((x.name for x in rst.parents if x.name.startswith(("Rayleigh_", "Ohne_Daempfung", "Statisch"))), "Bestand"),
    )
    for prefix, entity in (
        ("displacement", "node"),
        ("acceleration", "node"),
        ("stress", "element"),
        ("reaction_force", "node"),
    ):
        for suffix in ("time_s", "result_set", f"{entity}_id"):
            key = f"{prefix}_{suffix}"
            data[key] = _number(summary, key, suffix != "time_s")
    return CaseResult(**data)


# ---------------------------------------------------------------------------
# Quellen / inkrementeller Index
# ---------------------------------------------------------------------------

def _sources(root: Path):
    from .result_series import sources_for_root
    yield from sorted(set(sources_for_root(root, require_rst=False)))


def _summary_backed_sources(root: Path) -> list[Path]:
    from .result_series import sources_for_root
    return sorted({p for p in sources_for_root(root, require_rst=False)
                   if p.with_name(p.stem+'_results.json').is_file()
                   or p.with_name(p.stem+'.bridgetool_cache.json').is_file()},key=lambda p:str(p).lower())


def _stat_token(path: Path) -> list[int | bool]:
    try:
        st = path.stat()
        return [True, int(st.st_size), int(st.st_mtime_ns)]
    except OSError:
        return [False, 0, 0]


def _dependency_signature(rst: Path) -> dict:
    """Nur Metadaten prüfen; keine RST-Inhalte lesen."""
    stem = rst.stem
    apdl_stem = stem.removesuffix("_static").removesuffix("_transient")

    # Analyseart möglichst ohne teure Dateiinhalte bestimmen. Beide Varianten
    # werden signiert, damit ein Wechsel in der Generierungsdatei erkannt wird.
    watched = [
        rst,
        rst.with_name(stem + "_results.json"),
        rst.with_name(stem + ".bridgetool_cache.json"),
        rst.with_suffix(".completed.json"),
        rst.parent / f"run_{apdl_stem}_transient.json",
        rst.parent / f"run_{apdl_stem}_static.json",
        rst.parent / f"run_{apdl_stem}_transient.apdl",
        rst.parent / f"run_{apdl_stem}_static.apdl",
    ]
    return {str(path.resolve()): _stat_token(path) for path in watched}


def _load_index(root: Path) -> dict:
    payload = _json(root / _INDEX_NAME)
    if payload.get("version") != _INDEX_VERSION:
        return {
            "version": _INDEX_VERSION,
            "entries": {},
            "csv_dirty": True,
            "governing_dirty": True,
            "xlsx_dirty": True,
        }
    entries = payload.get("entries")
    if not isinstance(entries, dict):
        payload["entries"] = {}
    payload.setdefault("csv_dirty", True)
    payload.setdefault("governing_dirty", True)
    payload.setdefault("xlsx_dirty", True)
    return payload


def _case_from_index(entry: dict) -> CaseResult | None:
    raw = entry.get("case")
    if not isinstance(raw, dict):
        return None
    try:
        return CaseResult(**raw)
    except (TypeError, ValueError):
        return None


def _load_case_from_rst(
    rst: Path,
    *,
    read_missing: bool,
    progress_callback: Callable | None,
    report: Callable[[str], None],
) -> CaseResult | None:
    """Liest genau einen Lastfall. MAPDL wird niemals gestartet."""
    try:
        meta = case_metadata(rst.parent, rst)
        summary, source = find_summary(rst)

        if (
            not summary
            and read_missing
            and rst.is_file()
            and rst.stat().st_size
        ):
            from .result_reader import read_cached_or_from_gui_parameters

            params = dict(meta, output_dir=str(rst.parent))
            if meta.get("source_model"):
                params["bridge_model"] = meta["source_model"]
            report(f"Fehlende Zusammenfassung einmalig mit DPF lesen: {rst}")
            include_stress = str(meta.get("calculation_mode", "")).lower() in {
                "fine",
                "fein",
            }
            result = read_cached_or_from_gui_parameters(
                params,
                rst,
                include_stress=include_stress,
                progress_callback=progress_callback,
            )
            summary, source = result.to_dict(), Path(result.summary_json)

        if not summary or source is None:
            if read_missing:
                report(f"Übersprungen (keine gültige Zusammenfassung): {rst}")
            return None

        expected = meta.get("time_steps")
        marker = _json(rst.with_suffix(".completed.json"))
        expected = marker.get("expected_result_sets") or expected
        if expected and int(summary["number_of_result_sets"]) < int(expected):
            report(f"Übersprungen (unvollständige Ergebnissätze): {rst}")
            return None

        return normalize(meta, summary, rst, source)
    except Exception as exc:
        report(f"Übersprungen: {rst}: {exc}")
        return None


def _collect_cases_incremental(
    root: Path,
    *,
    progress_callback: Callable | None,
    report: Callable[[str], None],
) -> tuple[list[CaseResult], dict, bool, int]:
    """Lädt nur neue/geänderte Summary-Fälle; historische Fälle kommen aus Index."""
    index = _load_index(root)
    entries: dict = index.get("entries", {})
    candidates = _summary_backed_sources(root)
    candidate_keys = {str(path.resolve()) for path in candidates}

    changed = False
    parsed = 0

    # Gelöschte/verschobene Fälle aus dem Index entfernen.
    for old_key in list(entries):
        if old_key not in candidate_keys:
            entries.pop(old_key, None)
            changed = True

    cases: list[CaseResult] = []
    for rst in candidates:
        key = str(rst.resolve())
        signature = _dependency_signature(rst)
        cached = entries.get(key)
        case = None

        if isinstance(cached, dict) and cached.get("signature") == signature:
            case = _case_from_index(cached)

        if case is None:
            parsed += 1
            case = _load_case_from_rst(
                rst,
                read_missing=False,
                progress_callback=progress_callback,
                report=report,
            )
            changed = True
            if case is None:
                entries.pop(key, None)
                continue
            entries[key] = {
                "signature": signature,
                "case": asdict(case),
            }

        cases.append(case)

    if changed:
        index["csv_dirty"] = True
        index["governing_dirty"] = True
        index["xlsx_dirty"] = True

    index["version"] = _INDEX_VERSION
    index["entries"] = entries
    return cases, index, changed, parsed


def _collect_cases_full(
    root: Path,
    *,
    read_missing: bool,
    progress_callback: Callable | None,
    report: Callable[[str], None],
) -> list[CaseResult]:
    """Alter vollständiger Scan für bewussten Rebuild / read_missing=True."""
    all_cases: list[CaseResult] = []
    for rst in _sources(root):
        case = _load_case_from_rst(
            rst,
            read_missing=read_missing,
            progress_callback=progress_callback,
            report=report,
        )
        if case is not None:
            all_cases.append(case)
    return all_cases


# ---------------------------------------------------------------------------
# Master-Ausgabe
# ---------------------------------------------------------------------------

def _atomic_csv_rows(
    path: Path,
    rows: list[dict],
    fieldnames: list[str],
) -> bool:
    """Atomar schreiben; eine in Excel geöffnete CSV darf den Scan nicht stoppen."""
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8-sig",
        newline="",
        suffix=".csv",
        dir=path.parent,
        delete=False,
    ) as f:
        temporary = Path(f.name)
        try:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise

    try:
        for attempt in range(5):
            try:
                temporary.replace(path)
                return True
            except PermissionError:
                if attempt >= 4:
                    return False
                time.sleep(0.25)
        return False
    finally:
        temporary.unlink(missing_ok=True)


def _master_case_rows(cases: list[CaseResult]) -> list[dict]:
    """Analysefreundliche Lastfall-Tabelle für Master CSV/XLSX."""
    rows: list[dict] = []
    for case in cases:
        rows.append(
            {
                "Zugmodell": case.train,
                "Geschwindigkeit [km/h]": case.speed_kmh,
                "Analyseart": (
                    "dynamisch" if case.analysis_type == "transient" else "statisch"
                ),
                "Gleis": case.track,
                "Suchschritt": case.search_step or "",
                "Δt [s]": case.dt_s,
                "Ergebnissätze": case.number_of_result_sets,
                "Uz max [mm]": case.maximum_displacement_z_mm,
                "Uz Node": case.displacement_z_node_id,
                "Uz Set": case.displacement_z_result_set,
                "Uz t [s]": case.displacement_z_time_s,
                "Az max [m/s²]": (
                    case.maximum_acceleration_m_s2
                    if case.analysis_type != "static"
                    else None
                ),
                "Az Node": (
                    case.acceleration_node_id
                    if case.analysis_type != "static"
                    else None
                ),
                "Az Set": (
                    case.acceleration_result_set
                    if case.analysis_type != "static"
                    else None
                ),
                "Az t [s]": (
                    case.acceleration_time_s
                    if case.analysis_type != "static"
                    else None
                ),
                "R max [kN]": case.maximum_reaction_force_kN,
                "R Node": case.reaction_force_node_id,
                "R Set": case.reaction_force_result_set,
                "R t [s]": case.reaction_force_time_s,
                "RST": case.rst_path,
                "Beschleunigungsquelle": case.acceleration_source,
                "Ergebnisserie": case.result_series,
            }
        )
    return rows


def _governing_master_rows(cases: list[CaseResult]) -> list[dict]:
    """Pro Zug/Gleis/Analyseart die tatsächlich berechneten Kontrollfälle."""
    groups: dict[tuple[str, str, str], list[CaseResult]] = {}
    for case in cases:
        groups.setdefault(
            (case.train, case.track, case.analysis_type), []
        ).append(case)

    def valid_peak(group: list[CaseResult], attr: str) -> CaseResult | None:
        available = [c for c in group if getattr(c, attr) is not None]
        if not available:
            return None
        return max(available, key=lambda c: abs(float(getattr(c, attr))))

    output: list[dict] = []
    for (train, track, analysis_type), group in sorted(groups.items()):
        uz = valid_peak(group, "maximum_displacement_z_mm")
        az = (
            None
            if analysis_type == "static"
            else valid_peak(group, "maximum_acceleration_m_s2")
        )
        reaction = valid_peak(group, "maximum_reaction_force_kN")
        output.append(
            {
                "Zugmodell": train,
                "Analyseart": (
                    "dynamisch" if analysis_type == "transient" else "statisch"
                ),
                "Gleis": track,
                "v Uz max [km/h]": uz.speed_kmh if uz else None,
                "Uz max [mm]": uz.maximum_displacement_z_mm if uz else None,
                "Uz Node": uz.displacement_z_node_id if uz else None,
                "Uz Set": uz.displacement_z_result_set if uz else None,
                "Uz t [s]": uz.displacement_z_time_s if uz else None,
                "Uz Schritt": uz.search_step if uz else None,
                "v Az max [km/h]": az.speed_kmh if az else None,
                "Az max [m/s²]": az.maximum_acceleration_m_s2 if az else None,
                "Az Node": az.acceleration_node_id if az else None,
                "Az Set": az.acceleration_result_set if az else None,
                "Az t [s]": az.acceleration_time_s if az else None,
                "Az Schritt": az.search_step if az else None,
                "Beschleunigungsquelle": az.acceleration_source if az else None,
                "Ergebnisserie": (az or uz or reaction).result_series if (az or uz or reaction) else None,
                "v R max [km/h]": reaction.speed_kmh if reaction else None,
                "R max [kN]": (
                    reaction.maximum_reaction_force_kN if reaction else None
                ),
                "R Node": reaction.reaction_force_node_id if reaction else None,
                "R Set": reaction.reaction_force_result_set if reaction else None,
                "R t [s]": reaction.reaction_force_time_s if reaction else None,
                "R Schritt": reaction.search_step if reaction else None,
            }
        )
    return output


def _atomic_csv(path: Path, cases: list[CaseResult]) -> bool:
    rows = _master_case_rows(cases)
    fields = (
        list(rows[0])
        if rows
        else [
            "Zugmodell",
            "Geschwindigkeit [km/h]",
            "Analyseart",
            "Gleis",
            "Suchschritt",
            "Δt [s]",
            "Ergebnissätze",
            "Uz max [mm]",
            "Uz Node",
            "Uz Set",
            "Uz t [s]",
            "Az max [m/s²]",
            "Az Node",
            "Az Set",
            "Az t [s]",
            "R max [kN]",
            "R Node",
            "R Set",
            "R t [s]",
            "RST",
        ]
    )
    return _atomic_csv_rows(path, rows, fields)


def _choose_cases(all_cases: list[CaseResult], root: Path) -> list[CaseResult]:
    chosen: dict[tuple, CaseResult] = {}

    def rank(case: CaseResult):
        path = Path(case.result_json_path)
        # Search stage/profile no longer defines result quality. Prefer the
        # physically finer time discretisation, then current output tree,
        # then the newer summary.
        dt = (
            float(case.dt_s)
            if case.dt_s is not None and case.dt_s > 0
            else float("inf")
        )
        try:
            mtime = path.stat().st_mtime_ns
        except OSError:
            mtime = 0
        try:
            in_root = int(path.is_relative_to(root))
        except ValueError:
            in_root = 0
        return (-dt, in_root, mtime, str(path))

    for case in all_cases:
        previous = chosen.get(case.key)
        if previous is None or rank(case) > rank(previous):
            chosen[case.key] = case

    def order(case: CaseResult):
        match = re.fullmatch(r"HSLM-A(\d+)", case.train)
        return (
            0 if match else 1,
            int(match[1]) if match else 0,
            case.train,
            case.track,
            case.analysis_type,
            case.speed_kmh,
        )

    return sorted(chosen.values(), key=order)


def aggregate_results(
    output_directory: str | Path,
    *,
    read_missing: bool = False,
    export_xlsx: bool = True,
    progress_callback: Callable | None = None,
) -> dict:
    """Aktualisiert Master Results inkrementell.

    Normalfall (read_missing=False):
      * keine globale RST-Suche,
      * nur Summary-gestützte Lastfälle,
      * nur neue/geänderte Fälle werden erneut gelesen,
      * Excel wird nur bei Änderungen bzw. ausstehender Aktualisierung erzeugt.

    read_missing=True:
      * bewusster vollständiger Rebuild wie bisher,
      * fehlende Summary darf einmalig per DPF erzeugt werden.
    """
    root = analysis_root(output_directory)
    messages: list[str] = []

    def report(message: str):
        messages.append(message)
        if progress_callback:
            progress_callback(message, None)

    with _LOCK:
        root.mkdir(parents=True, exist_ok=True)
        index_path = root / _INDEX_NAME

        if read_missing:
            # Expliziter Rebuild bleibt möglich und vollständig.
            all_cases = _collect_cases_full(
                root,
                read_missing=True,
                progress_callback=progress_callback,
                report=report,
            )
            index = {
                "version": _INDEX_VERSION,
                "entries": {},
                "csv_dirty": True,
                "governing_dirty": True,
                "xlsx_dirty": True,
            }
            changed = True
            parsed = len(all_cases)
        else:
            all_cases, index, changed, parsed = _collect_cases_incremental(
                root,
                progress_callback=progress_callback,
                report=report,
            )

        cases = _choose_cases(all_cases, root)
        duplicate_count = len(all_cases) - len(cases)
        rows = [asdict(case) for case in cases]

        csv_path = root / "results_master.csv"
        governing_csv_path = root / "results_master_governing.csv"
        xlsx_target = root / "results_master.xlsx"

        # Fehlende Ausgabedateien erzwingen nur die Ausgabe, nicht das erneute
        # Lesen aller Ergebnisfälle.
        csv_dirty = bool(index.get("csv_dirty", True)) or not csv_path.is_file()
        governing_dirty = bool(index.get("governing_dirty", True)) or not governing_csv_path.is_file()
        xlsx_dirty = bool(index.get("xlsx_dirty", True)) or not xlsx_target.is_file()

        csv_updated = True
        governing_updated = True
        xlsx_path = xlsx_target if xlsx_target.is_file() else None

        if csv_dirty:
            csv_updated = _atomic_csv(csv_path, cases)
            index["csv_dirty"] = not csv_updated
        else:
            index["csv_dirty"] = False

        if governing_dirty:
            governing_rows = _governing_master_rows(cases)
            governing_updated = _atomic_csv_rows(
                governing_csv_path,
                governing_rows,
                (
                    list(governing_rows[0])
                    if governing_rows
                    else [
                        "Zugmodell",
                        "Analyseart",
                        "Gleis",
                        "v Uz max [km/h]",
                        "Uz max [mm]",
                        "Uz Node",
                        "Uz Set",
                        "Uz t [s]",
                        "Uz Schritt",
                        "v Az max [km/h]",
                        "Az max [m/s²]",
                        "Az Node",
                        "Az Set",
                        "Az t [s]",
                        "Az Schritt",
                        "v R max [km/h]",
                        "R max [kN]",
                        "R Node",
                        "R Set",
                        "R t [s]",
                        "R Schritt",
                    ]
                ),
            )
            index["governing_dirty"] = not governing_updated
        else:
            index["governing_dirty"] = False

        if not csv_updated:
            report(
                "results_master.csv ist gesperrt (meist in Excel geöffnet). "
                "Die laufende Analyse wird fortgesetzt; bitte die Datei schließen."
            )

        if export_xlsx and xlsx_dirty:
            try:
                from .exporter import export_master_excel

                exported = export_master_excel(rows, xlsx_target, messages)
                xlsx_path = Path(exported) if exported else None
                index["xlsx_dirty"] = xlsx_path is None
            except Exception as exc:
                index["xlsx_dirty"] = True
                report(f"CSV gespeichert, Excel nicht aktualisiert: {exc}")
        elif export_xlsx:
            index["xlsx_dirty"] = False
        else:
            # CSV darf während einer Serie aktuell sein; Excel wird erst am Ende
            # einmal nachgezogen.
            if changed:
                index["xlsx_dirty"] = True

        _write_json_atomic(index_path, index)

        if changed:
            report(
                f"Master Results inkrementell aktualisiert: {len(cases)} Fälle "
                f"({duplicate_count} Duplikate verworfen; {parsed} Fall/Fälle neu geprüft)."
            )
        elif csv_dirty or governing_dirty or (export_xlsx and xlsx_dirty):
            report(
                f"Master Results-Ausgabedateien aktualisiert: {len(cases)} Fälle; "
                "historische Lastfälle wurden nicht erneut eingelesen."
            )
        else:
            report(
                f"Master Results unverändert: {len(cases)} Fälle – "
                "kein globaler Neuaufbau erforderlich."
            )

        return dict(
            cases=cases,
            csv_path=str(csv_path),
            governing_csv_path=(
                str(governing_csv_path) if governing_csv_path.is_file() else None
            ),
            xlsx_path=(str(xlsx_path) if xlsx_path else None),
            messages=messages,
            incremental=not read_missing,
            parsed_cases=parsed,
            index_path=str(index_path),
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output_directory")
    parser.add_argument("--read-missing", action="store_true")
    parser.add_argument("--no-xlsx", action="store_true")
    args = parser.parse_args()
    aggregate_results(
        args.output_directory,
        read_missing=args.read_missing,
        export_xlsx=not args.no_xlsx,
        progress_callback=lambda message, _: print(message),
    )


if __name__ == "__main__":
    main()
