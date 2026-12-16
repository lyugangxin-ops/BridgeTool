from __future__ import annotations

import math
import json
import os
import shutil
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path
from statistics import median
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font
import numpy as np


SHEET_NAME = "Δt-Konvergenz"
DEFAULT_FILENAME = "dt_Konvergenz.xlsx"
UZ_PEAK_SHEET_NAME = "Uz-Knotenpeaks"
AZ_PEAK_SHEET_NAME = "Az-Knotenpeaks"
NODE_PEAK_CACHE_DIR = "_dt_convergence_cache"
NODE_PEAK_CACHE_VERSION = 1


class DtHistoryLockedError(PermissionError):
    """Die Δt-Historie existiert, kann aber wegen einer Dateisperre nicht gelesen/geschrieben werden."""


def _load_workbook_readonly_robust(path: Path):
    """Öffnet eine Historie robust auch dann, wenn sie parallel in Excel geöffnet ist.

    Excel sperrt unter Windows vor allem Schreibzugriffe. Direkte openpyxl-Lesezugriffe
    können je nach Freigabemodus trotzdem mit WinError 32 scheitern. In diesem Fall
    wird eine kurzlebige lokale Kopie gelesen. Die Originaldatei wird niemals verändert.
    """
    path = Path(path)
    try:
        return load_workbook(path, read_only=True, data_only=True), None
    except (PermissionError, OSError) as direct_error:
        tmp_path: Path | None = None
        try:
            fd, tmp_name = tempfile.mkstemp(prefix="bridgetool_dt_read_", suffix=".xlsx")
            os.close(fd)
            tmp_path = Path(tmp_name)
            # copyfile öffnet die Quelldatei nur lesend; das funktioniert bei der
            # üblichen Excel-Schreibsperre weiterhin.
            shutil.copyfile(path, tmp_path)
            wb = load_workbook(tmp_path, read_only=True, data_only=True)
            return wb, tmp_path
        except Exception as copy_error:
            if tmp_path is not None:
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
            raise DtHistoryLockedError(
                f"Δt-Konvergenzdatei ist derzeit gesperrt: {path}. "
                "Bitte Excel schließen und erneut versuchen."
            ) from copy_error


def _close_read_workbook(wb, tmp_path: Path | None) -> None:
    try:
        wb.close()
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _finite(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def effective_dt_from_times(times) -> float | None:
    clean = []
    for value in times or ():
        number = _finite(value)
        if number is not None:
            clean.append(number)
    if len(clean) < 2:
        return None
    diffs = [b - a for a, b in zip(clean, clean[1:]) if b - a > 1e-12]
    return float(median(diffs)) if diffs else None


def _disp_peak(summary, mode: str) -> dict[str, Any]:
    raw = (getattr(summary, "displacement_peaks", {}) or {}).get(mode, {}) or {}
    return {
        "value": _finite(raw.get("maximum_mm")),
        "node": raw.get("node_id"),
        "set": raw.get("result_set"),
        "time": _finite(raw.get("time_s")),
    }


def _history_file(case_directory: Path, parameters: dict) -> Path:
    train = str(parameters.get("train", "HSLM")).replace("HSLM-", "")
    speed = _finite(parameters.get("speed_kmh"))
    track = str(parameters.get("track", "track1"))
    if speed is None:
        return case_directory / DEFAULT_FILENAME
    speed_text = f"{speed:g}".replace(".", "p")
    return case_directory / f"{train}_{speed_text}kmh_{track}_dt_Konvergenz.xlsx"



def seed_convergence_archive(directory: Path, parameters: dict) -> bool:
    """Copy an existing same-case history without moving or copying its main RST.

    Old speed/track-specific physical branches are unambiguous. Older mixed
    layouts stay readable but are not automatically merged. A missing retained
    RST is rebuilt by the ordinary convergence protection logic.
    """
    from .result_paths import is_convergence_path, physical_case_info, selected_case_directory
    directory = Path(directory)
    if not is_convergence_path(directory):
        raise ValueError("Δt-Archiv muss in einem eigenen Konvergenzordner liegen.")
    target = _history_file(directory, parameters)
    if target.exists():
        return False
    normal = dict(parameters, dt_convergence_mode=False, time_step_mode="manual")
    for old in dict.fromkeys((directory.parent, selected_case_directory(normal))):
        if physical_case_info(old) != physical_case_info(directory):
            continue
        source = _history_file(old, parameters)
        if not source.is_file():
            continue
        directory.mkdir(parents=True, exist_ok=True)
        old_cache = old / NODE_PEAK_CACHE_DIR
        if old_cache.is_dir():
            shutil.copytree(old_cache, directory / NODE_PEAK_CACHE_DIR, dirs_exist_ok=True)
        temp = target.with_name(target.name + '.import.tmp')
        try:
            shutil.copy2(source, temp)
            os.replace(temp, target)
        finally:
            if temp.exists():
                temp.unlink()
        return True
    return False

def _headers() -> list[str]:
    return [
        "Angefordertes Δt [s]",
        "Effektives Δt [s]",
        "Ergebnissätze",
        "Uz max [mm]",
        "Uz Node",
        "Uz Set",
        "Uz t [s]",
        "USUM max [mm]",
        "USUM Node",
        "USUM Set",
        "USUM t [s]",
        "Az global max [m/s²]",
        "Az global Node",
        "Az global Set",
        "Az global t [s]",
        "R max [kN]",
        "R Node",
        "R Set",
        "R t [s]",
        "RST-Status",
        "Berechnet am",
        # Für die wissenschaftliche Δt-Konvergenz wird Az zusätzlich an einem
        # über die gesamte Reihe FESTEN Kontrollknoten ausgewertet.
        "Az Kontroll max [m/s²]",
        "Az Kontroll Node",
        "Az Kontroll Set",
        "Az Kontroll t [s]",
        "ΔAz Kontroll [%]",
        "Az-Konvergenz",
        "Az-Quelle",
        # Uz besitzt einen vollständig unabhängigen Kontrollknoten.
        "Uz Kontroll max [mm]",
        "Uz Kontroll Node",
        "Uz Kontroll Set",
        "Uz Kontroll t [s]",
        "ΔUz Kontroll [%]",
        "Uz-Konvergenz",
    ]


def _ensure_schema(ws) -> None:
    """Migriert ältere 21-Spalten-Historien verlustfrei auf das neue Schema."""
    headers = _headers()
    for col, value in enumerate(headers, start=1):
        ws.cell(1, col).value = value
        ws.cell(1, col).font = Font(bold=True)
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{ws.cell(1, len(headers)).column_letter}1"


def _convergence_tolerance(parameters: dict | None) -> float:
    """Az-Toleranz (Legacy-Key bleibt absichtlich kompatibel)."""
    value = _finite((parameters or {}).get("dt_convergence_tolerance_percent", 2.0))
    if value is None or value <= 0:
        return 2.0
    return min(50.0, float(value))


def _uz_convergence_tolerance(parameters: dict | None) -> float:
    value = _finite((parameters or {}).get("dt_convergence_uz_tolerance_percent", 1.0))
    if value is None or value <= 0:
        return 1.0
    return min(50.0, float(value))



def _dt_equal(left: Any, right: Any) -> bool:
    try:
        return math.isclose(float(left), float(right), rel_tol=1e-8, abs_tol=1e-12)
    except (TypeError, ValueError):
        return False

def _dt_key(value: float) -> int:
    """Stabiler Integer-Schlüssel für Δt in Pikosekunden."""
    return int(round(float(value) * 1_000_000_000_000.0))


def _cache_directory(case_directory: Path) -> Path:
    directory = Path(case_directory) / NODE_PEAK_CACHE_DIR
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _cache_file(case_directory: Path, requested_dt: float) -> Path:
    return _cache_directory(case_directory) / f"dt_{_dt_key(requested_dt)}.npz"


def _empty_peak_arrays(prefix: str) -> dict[str, np.ndarray]:
    return {
        f"{prefix}_nodes": np.asarray([], dtype=np.int64),
        f"{prefix}_values": np.asarray([], dtype=np.float64),
        f"{prefix}_sets": np.asarray([], dtype=np.int64),
        f"{prefix}_times": np.asarray([], dtype=np.float64),
    }


def _read_peak_cache(case_directory: Path, requested_dt: float) -> dict[str, np.ndarray]:
    path = _cache_file(case_directory, requested_dt)
    payload: dict[str, np.ndarray] = {
        "version": np.asarray([NODE_PEAK_CACHE_VERSION], dtype=np.int64),
        "requested_dt_s": np.asarray([float(requested_dt)], dtype=np.float64),
        **_empty_peak_arrays("uz"),
        **_empty_peak_arrays("az"),
    }
    if not path.is_file():
        return payload
    try:
        with np.load(path, allow_pickle=False) as data:
            for key in payload:
                if key in data:
                    payload[key] = np.asarray(data[key])
    except (OSError, ValueError, EOFError):
        # Beschädigter Cache darf nie die eigentliche Konvergenzhistorie zerstören.
        return payload
    return payload


def _write_peak_cache_payload(
    case_directory: Path,
    requested_dt: float,
    payload: dict[str, np.ndarray],
) -> Path:
    path = _cache_file(case_directory, requested_dt)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex}")
    payload = dict(payload)
    payload["version"] = np.asarray([NODE_PEAK_CACHE_VERSION], dtype=np.int64)
    payload["requested_dt_s"] = np.asarray([float(requested_dt)], dtype=np.float64)
    try:
        with tmp.open("wb") as handle:
            np.savez_compressed(handle, **payload)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    return path


def _normalise_peak_items(items) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    rows: list[tuple[int, float, int, float]] = []
    for item in items or ():
        try:
            node_id, value, result_set, time_s = item
            node_id = int(node_id)
            value = abs(float(value))
            result_set = int(result_set)
            time_s = float(time_s)
        except (TypeError, ValueError, IndexError):
            continue
        if (
            node_id <= 0
            or not math.isfinite(value)
            or not math.isfinite(time_s)
        ):
            continue
        rows.append((node_id, value, result_set, time_s))
    if not rows:
        return (
            np.asarray([], dtype=np.int64),
            np.asarray([], dtype=np.float64),
            np.asarray([], dtype=np.int64),
            np.asarray([], dtype=np.float64),
        )
    rows.sort(key=lambda item: item[0])
    return (
        np.asarray([item[0] for item in rows], dtype=np.int64),
        np.asarray([item[1] for item in rows], dtype=np.float64),
        np.asarray([item[2] for item in rows], dtype=np.int64),
        np.asarray([item[3] for item in rows], dtype=np.float64),
    )


def _write_node_peak_cache(
    case_directory: Path,
    requested_dt: float,
    summary,
) -> tuple[int, int]:
    """Speichert die nodalen Uz/Az-Hüllen außerhalb von Excel.

    Pro Δt entsteht nur eine kleine komprimierte NPZ-Datei. Dadurch bleibt die
    sichtbare Excel-Historie kompakt und ein Neustart muss nicht mehr zehntausende
    versteckte Excel-Zeilen parsen.
    """
    payload = _read_peak_cache(case_directory, requested_dt)
    uz = _normalise_peak_items(getattr(summary, "displacement_node_peaks", ()) or ())
    az = _normalise_peak_items(getattr(summary, "acceleration_node_peaks", ()) or ())
    for prefix, arrays in (("uz", uz), ("az", az)):
        payload[f"{prefix}_nodes"] = arrays[0]
        payload[f"{prefix}_values"] = arrays[1]
        payload[f"{prefix}_sets"] = arrays[2]
        payload[f"{prefix}_times"] = arrays[3]
    _write_peak_cache_payload(case_directory, requested_dt, payload)
    return int(uz[0].size), int(az[0].size)


def _cache_has_kind(case_directory: Path, requested_dt: float, kind: str) -> bool:
    payload = _read_peak_cache(case_directory, requested_dt)
    return int(np.asarray(payload.get(f"{kind}_nodes", ())).size) > 0


def _peak_from_cache(
    case_directory: Path,
    requested_dt: float,
    kind: str,
    node_id: int,
) -> tuple[float, int, float] | None:
    payload = _read_peak_cache(case_directory, requested_dt)
    nodes = np.asarray(payload.get(f"{kind}_nodes", ()), dtype=np.int64)
    if nodes.size == 0:
        return None
    matches = np.flatnonzero(nodes == int(node_id))
    if matches.size == 0:
        return None
    index = int(matches[0])
    try:
        value = abs(float(np.asarray(payload[f"{kind}_values"])[index]))
        result_set = int(np.asarray(payload[f"{kind}_sets"])[index])
        time_s = float(np.asarray(payload[f"{kind}_times"])[index])
    except (IndexError, KeyError, TypeError, ValueError):
        return None
    if not math.isfinite(value) or not math.isfinite(time_s):
        return None
    return value, result_set, time_s


def _merge_migrated_kind(
    case_directory: Path,
    requested_dt: float,
    kind: str,
    rows: list[tuple[int, float, int, float]],
) -> None:
    if not rows:
        return
    payload = _read_peak_cache(case_directory, requested_dt)
    arrays = _normalise_peak_items(rows)
    payload[f"{kind}_nodes"] = arrays[0]
    payload[f"{kind}_values"] = arrays[1]
    payload[f"{kind}_sets"] = arrays[2]
    payload[f"{kind}_times"] = arrays[3]
    _write_peak_cache_payload(case_directory, requested_dt, payload)


def _migrate_peak_sheet_to_cache(
    wb,
    case_directory: Path,
    sheet_name: str,
    kind: str,
    wanted_dts: set[int] | None = None,
) -> set[int]:
    """Migriert ein altes verstecktes Peak-Blatt einmalig linear in NPZ-Caches."""
    found: set[int] = set()
    if sheet_name not in wb.sheetnames:
        return found
    ws = wb[sheet_name]
    # Cache-Existenz genau einmal pro Δt prüfen, niemals pro Node-Zeile.
    existing_keys: set[int] = set()
    for cache_path in _cache_directory(case_directory).glob("dt_*.npz"):
        try:
            key = int(cache_path.stem.split("_", 1)[1])
        except (IndexError, ValueError):
            continue
        if wanted_dts is not None and key not in wanted_dts:
            continue
        try:
            with np.load(cache_path, allow_pickle=False) as data:
                if f"{kind}_nodes" in data and int(np.asarray(data[f"{kind}_nodes"]).size) > 0:
                    existing_keys.add(key)
        except (OSError, ValueError, EOFError):
            continue
    found |= existing_keys

    grouped: dict[int, tuple[float, list[tuple[int, float, int, float]]]] = {}
    for values in ws.iter_rows(min_row=2, values_only=True):
        if not values:
            continue
        dt = _finite(values[0] if len(values) > 0 else None)
        if dt is None or dt <= 0:
            continue
        key = _dt_key(dt)
        if wanted_dts is not None and key not in wanted_dts:
            continue
        try:
            node_id = int(values[1])
            peak = abs(float(values[2]))
            result_set = int(values[3])
            time_s = float(values[4])
        except (IndexError, TypeError, ValueError):
            continue
        if node_id <= 0 or not math.isfinite(peak) or not math.isfinite(time_s):
            continue
        found.add(key)
        if key in existing_keys:
            continue
        grouped.setdefault(key, (float(dt), []))[1].append(
            (node_id, peak, result_set, time_s)
        )
    for _, (dt, rows) in grouped.items():
        try:
            _merge_migrated_kind(case_directory, dt, kind, rows)
        except OSError:
            # Lesbarkeit der Excel-Historie hat Vorrang. Bei schreibgeschütztem
            # Ordner wird nur die Availability aus dem alten Blatt verwendet.
            pass
    return found


def _ensure_peak_caches_from_workbook(
    wb,
    case_directory: Path,
    requested_dts: list[float],
) -> tuple[set[int], set[int]]:
    """Sorgt für Cache-Verfügbarkeit, ohne technische Excel-Blätter erneut zu scannen.

    Sind NPZ-Caches vorhanden, werden die alten 48k+ Excel-Zeilen vollständig
    ignoriert. Nur beim allerersten Lauf nach dem Update erfolgt eine lineare
    Einmalmigration via iter_rows(values_only=True).
    """
    requested_keys = {_dt_key(dt) for dt in requested_dts if dt and dt > 0}
    uz_available = {
        _dt_key(dt) for dt in requested_dts
        if dt and dt > 0 and _cache_has_kind(case_directory, dt, "uz")
    }
    az_available = {
        _dt_key(dt) for dt in requested_dts
        if dt and dt > 0 and _cache_has_kind(case_directory, dt, "az")
    }
    missing_uz = requested_keys - uz_available
    missing_az = requested_keys - az_available
    if missing_uz and UZ_PEAK_SHEET_NAME in wb.sheetnames:
        found = _migrate_peak_sheet_to_cache(
            wb, case_directory, UZ_PEAK_SHEET_NAME, "uz", missing_uz
        )
        uz_available |= found
    if missing_az and AZ_PEAK_SHEET_NAME in wb.sheetnames:
        found = _migrate_peak_sheet_to_cache(
            wb, case_directory, AZ_PEAK_SHEET_NAME, "az", missing_az
        )
        az_available |= found
    # Nach erfolgreicher Migration die tatsächlich existierenden Caches als
    # Quelle der Wahrheit ergänzen.
    uz_available |= {
        _dt_key(dt) for dt in requested_dts
        if dt and dt > 0 and _cache_has_kind(case_directory, dt, "uz")
    }
    az_available |= {
        _dt_key(dt) for dt in requested_dts
        if dt and dt > 0 and _cache_has_kind(case_directory, dt, "az")
    }
    return uz_available, az_available


def _technical_peak_sheets_present(wb) -> bool:
    return UZ_PEAK_SHEET_NAME in wb.sheetnames or AZ_PEAK_SHEET_NAME in wb.sheetnames


def _atomic_save_workbook(wb, path: Path) -> None:
    path = Path(path)
    for stale in path.parent.glob(f"{path.stem}.tmp*.xlsx"):
        try:
            stale.unlink()
        except OSError:
            pass
    tmp = path.with_name(f"{path.stem}.tmp.{os.getpid()}.{uuid.uuid4().hex}.xlsx")
    try:
        wb.save(tmp)
        try:
            wb.close()
        except Exception:
            pass
        last_error: OSError | None = None
        for attempt in range(10):
            try:
                os.replace(tmp, path)
                last_error = None
                break
            except OSError as exc:
                last_error = exc
                time.sleep(0.10 * (attempt + 1))
        if last_error is not None:
            raise RuntimeError(
                f"Δt-Konvergenz-Excel konnte nicht aktualisiert werden: {path}. "
                "Bitte prüfen, ob die Datei gerade in Excel geöffnet ist."
            ) from last_error
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _compact_legacy_peak_sheets(path: Path, case_directory: Path) -> bool:
    """Entfernt alte technische 20k+-Zeilen-Blätter nach sicherer Cache-Migration.

    Diese Funktion wird nur vor einem Schreibvorgang aufgerufen. Die sichtbare
    Δt-Historie und eventuelle andere Nutzerblätter bleiben erhalten; lediglich
    die beiden internen Node-Peak-Blätter werden ausgelagert.
    """
    path = Path(path)
    if not path.is_file():
        return False
    wb, tmp_copy = _load_workbook_readonly_robust(path)
    try:
        if not _technical_peak_sheets_present(wb):
            return False
        requested_dts: list[float] = []
        if SHEET_NAME in wb.sheetnames:
            for values in wb[SHEET_NAME].iter_rows(min_row=2, values_only=True):
                dt = _finite(values[0] if values else None)
                if dt is not None and dt > 0:
                    requested_dts.append(float(dt))
        _ensure_peak_caches_from_workbook(wb, case_directory, requested_dts)

        new_wb = Workbook()
        default_ws = new_wb.active
        if default_ws is not None:
            new_wb.remove(default_ws)
        for source_ws in wb.worksheets:
            if source_ws.title in {UZ_PEAK_SHEET_NAME, AZ_PEAK_SHEET_NAME}:
                continue
            target_ws = new_wb.create_sheet(source_ws.title)
            for values in source_ws.iter_rows(values_only=True):
                target_ws.append(list(values))
            if source_ws.sheet_state != "visible" and len(new_wb.worksheets) > 1:
                target_ws.sheet_state = source_ws.sheet_state
        if SHEET_NAME not in new_wb.sheetnames:
            ws = new_wb.create_sheet(SHEET_NAME, 0)
            ws.append(_headers())
        ws = new_wb[SHEET_NAME]
        _ensure_schema(ws)
        _format_sheet(ws)
    finally:
        _close_read_workbook(wb, tmp_copy)

    _atomic_save_workbook(new_wb, path)
    return True


def _finest_global_control_node(
    ws,
    *,
    node_col: int,
) -> int | None:
    """Wählt den globalen Peak-Knoten des feinsten tatsächlich ausgewerteten Δt.

    Für eine Konvergenzkurve muss der feste Kontrollknoten den maßgebenden
    Ort der feinsten Referenzlösung repräsentieren. Deshalb wird nicht mehr
    der über alle Δt am häufigsten auftretende Knoten verwendet.

    Maßgebend ist zuerst das effektive Δt (Spalte B); fehlt es, wird das
    angeforderte Δt (Spalte A) verwendet. Falls beim feinsten Punkt keine
    gültige Node-ID vorhanden ist, wird der nächstfeinere gültige Punkt
    verwendet.
    """
    candidates: list[tuple[float, float, int, int]] = []
    for row in range(2, ws.max_row + 1):
        requested = _finite(ws.cell(row, 1).value)
        effective = _finite(ws.cell(row, 2).value)
        dt = effective if effective is not None and effective > 0 else requested
        try:
            node_id = int(ws.cell(row, node_col).value)
        except (TypeError, ValueError):
            continue
        if dt is None or dt <= 0 or node_id <= 0:
            continue
        req_rank = requested if requested is not None and requested > 0 else dt
        candidates.append((float(dt), float(req_rank), int(row), int(node_id)))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    return int(candidates[0][3])


def _finest_global_node_from_records(
    records: list[dict[str, Any]],
    *,
    node_key: str,
) -> int | None:
    candidates: list[tuple[float, float, int, int]] = []
    for index, record in enumerate(records):
        effective = _finite(record.get("effective_dt_s"))
        requested = _finite(record.get("requested_dt_s"))
        dt = effective if effective is not None and effective > 0 else requested
        try:
            node_id = int(record.get(node_key))
        except (TypeError, ValueError):
            continue
        if dt is None or dt <= 0 or node_id <= 0:
            continue
        req_rank = requested if requested is not None and requested > 0 else dt
        candidates.append((float(dt), float(req_rank), int(index), int(node_id)))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    return int(candidates[0][3])


def _manual_control_node(parameters: dict | None, key: str) -> int | None:
    raw = (parameters or {}).get(key)
    try:
        node_id = int(raw) if raw not in (None, "", 0, "0") else None
    except (TypeError, ValueError):
        return None
    return node_id if node_id is not None and node_id > 0 else None


def _refresh_record_control_values(
    records: list[dict[str, Any]],
    case_directory: Path,
    parameters: dict | None = None,
) -> tuple[int | None, int | None]:
    """Rekonstruiert feste Uz/Az-Kontrollkurven auch für ältere Historien.

    Dadurch wirkt die neue Regel sofort auf bereits berechnete Δt-Reihen:
    die großen RST-Dateien müssen nicht erneut gerechnet werden, solange die
    kompakten nodalen NPZ-Caches vorhanden sind.
    """
    if not records:
        return None, None

    manual_uz = _manual_control_node(parameters, "dt_convergence_uz_control_node_id")
    manual_az = _manual_control_node(parameters, "dt_convergence_control_node_id")
    uz_node = manual_uz or _finest_global_node_from_records(records, node_key="uz_node")
    az_node = manual_az or _finest_global_node_from_records(records, node_key="az_node")

    def apply_one(
        *,
        kind: str,
        node_id: int | None,
        global_value_key: str,
        global_node_key: str,
        global_set_key: str,
        global_time_key: str,
        control_value_key: str,
        control_node_key: str,
        control_set_key: str,
        control_time_key: str,
    ) -> None:
        if node_id is None:
            return
        for record in records:
            requested = _finite(record.get("requested_dt_s"))
            peak = None
            if requested is not None and requested > 0:
                peak = _peak_from_cache(
                    Path(case_directory), float(requested), kind, int(node_id)
                )

            if peak is None:
                try:
                    global_node = int(record.get(global_node_key))
                except (TypeError, ValueError):
                    global_node = None
                global_value = _finite(record.get(global_value_key))
                if global_node == int(node_id) and global_value is not None:
                    peak = (
                        abs(float(global_value)),
                        record.get(global_set_key),
                        _finite(record.get(global_time_key)),
                    )

            # Legacy-Fallback: Falls ein alter Excel-Kontrollwert bereits exakt
            # zu demselben Knoten gehört, darf er weiterverwendet werden.
            if peak is None:
                try:
                    old_node = int(record.get(control_node_key))
                except (TypeError, ValueError):
                    old_node = None
                old_value = _finite(record.get(control_value_key))
                if old_node == int(node_id) and old_value is not None:
                    peak = (
                        abs(float(old_value)),
                        record.get(control_set_key),
                        _finite(record.get(control_time_key)),
                    )

            record[control_node_key] = int(node_id)
            if peak is None:
                record[control_value_key] = None
                record[control_set_key] = None
                record[control_time_key] = None
            else:
                record[control_value_key] = float(peak[0])
                record[control_set_key] = peak[1]
                record[control_time_key] = peak[2]

    apply_one(
        kind="uz", node_id=uz_node,
        global_value_key="uz_mm", global_node_key="uz_node",
        global_set_key="uz_set", global_time_key="uz_time_s",
        control_value_key="uz_control_mm", control_node_key="uz_control_node",
        control_set_key="uz_control_set", control_time_key="uz_control_time_s",
    )
    apply_one(
        kind="az", node_id=az_node,
        global_value_key="az_m_s2", global_node_key="az_node",
        global_set_key="az_set", global_time_key="az_time_s",
        control_value_key="az_control_m_s2", control_node_key="az_control_node",
        control_set_key="az_control_set", control_time_key="az_control_time_s",
    )

    def convergence(
        value_key: str, change_key: str, status_key: str, tolerance: float
    ) -> None:
        ordered = sorted(
            records,
            key=lambda record: float(
                _finite(record.get("effective_dt_s"))
                or _finite(record.get("requested_dt_s"))
                or float("inf")
            ),
            reverse=True,
        )
        previous: float | None = None
        for record in ordered:
            current = _finite(record.get(value_key))
            if current is None:
                record[change_key] = None
                record[status_key] = "—"
                continue
            if previous is None:
                record[change_key] = None
                record[status_key] = "Referenzstart"
            else:
                denominator = max(abs(float(current)), 1e-12)
                change = abs(float(current) - float(previous)) / denominator * 100.0
                record[change_key] = float(change)
                record[status_key] = (
                    f"Ja (≤ {tolerance:g} %)"
                    if change <= tolerance
                    else f"Nein (> {tolerance:g} %)"
                )
            previous = float(current)

    convergence(
        "uz_control_mm", "uz_control_change_percent",
        "uz_control_convergence", _uz_convergence_tolerance(parameters),
    )
    convergence(
        "az_control_m_s2", "az_control_change_percent",
        "az_control_convergence", _convergence_tolerance(parameters),
    )
    return uz_node, az_node


def _automatic_uz_control_node(case_directory: Path, ws) -> int | None:
    del case_directory
    return _finest_global_control_node(ws, node_col=5)


def _automatic_az_control_node(case_directory: Path, ws) -> int | None:
    del case_directory
    return _finest_global_control_node(ws, node_col=13)


def _persist_refreshed_control_records(
    path: Path,
    records: list[dict[str, Any]],
) -> bool:
    """Schreibt nur geänderte Kontrollspalten einer alten Historie zurück.

    Das ist eine reine Nachbearbeitung aus den kleinen NPZ-Caches; MAPDL wird
    dabei niemals gestartet. Ist die Excel-Datei geöffnet/gesperrt, bleibt die
    Anzeige trotzdem korrekt und das Zurückschreiben wird still übersprungen.
    """
    path = Path(path)
    if not path.is_file() or not records:
        return False
    try:
        wb = load_workbook(path)
    except (PermissionError, OSError):
        return False
    changed = False
    try:
        if SHEET_NAME not in wb.sheetnames:
            return False
        ws = wb[SHEET_NAME]
        _ensure_schema(ws)
        by_key = {
            _dt_key(float(record["requested_dt_s"])): record
            for record in records
            if _finite(record.get("requested_dt_s")) is not None
        }
        columns = {
            22: "az_control_m_s2",
            23: "az_control_node",
            24: "az_control_set",
            25: "az_control_time_s",
            26: "az_control_change_percent",
            27: "az_control_convergence",
            29: "uz_control_mm",
            30: "uz_control_node",
            31: "uz_control_set",
            32: "uz_control_time_s",
            33: "uz_control_change_percent",
            34: "uz_control_convergence",
        }
        for row in range(2, ws.max_row + 1):
            requested = _finite(ws.cell(row, 1).value)
            if requested is None:
                continue
            record = by_key.get(_dt_key(float(requested)))
            if record is None:
                continue
            for col, key in columns.items():
                new_value = record.get(key)
                old_value = ws.cell(row, col).value
                equal = old_value == new_value
                if not equal:
                    old_num = _finite(old_value)
                    new_num = _finite(new_value)
                    if old_num is not None and new_num is not None:
                        equal = math.isclose(old_num, new_num, rel_tol=1e-10, abs_tol=1e-12)
                if not equal:
                    ws.cell(row, col).value = new_value
                    changed = True
        if changed:
            _format_sheet(ws)
            _atomic_save_workbook(wb, path)
        return changed
    except (PermissionError, OSError):
        return False
    finally:
        try:
            wb.close()
        except Exception:
            pass


def _apply_uz_control_selection(
    case_directory: Path,
    ws,
    parameters: dict | None,
) -> int | None:
    """Füllt Uz-Kontrollspalten aus den kleinen NPZ-Caches rückwirkend."""
    manual = (parameters or {}).get("dt_convergence_uz_control_node_id")
    try:
        manual_node = int(manual) if manual not in (None, "", 0, "0") else None
    except (TypeError, ValueError):
        manual_node = None
    control_node = manual_node or _automatic_uz_control_node(case_directory, ws)
    if control_node is None:
        return None

    for row in range(2, ws.max_row + 1):
        dt = _finite(ws.cell(row, 1).value)
        if dt is None or dt <= 0:
            continue
        peak = _peak_from_cache(case_directory, dt, "uz", int(control_node))
        if peak is None:
            try:
                global_node = int(ws.cell(row, 5).value)
            except (TypeError, ValueError):
                global_node = None
            if global_node == int(control_node):
                value = _finite(ws.cell(row, 4).value)
                if value is not None:
                    peak = (abs(float(value)), ws.cell(row, 6).value, _finite(ws.cell(row, 7).value))
            if peak is None and manual_node is not None:
                try:
                    old_node = int(ws.cell(row, 30).value)
                except (TypeError, ValueError):
                    old_node = None
                old_value = _finite(ws.cell(row, 29).value)
                if old_node == int(control_node) and old_value is not None:
                    peak = (abs(float(old_value)), ws.cell(row, 31).value, _finite(ws.cell(row, 32).value))
        ws.cell(row, 30).value = int(control_node)
        if peak is None:
            ws.cell(row, 29).value = None
            ws.cell(row, 31).value = None
            ws.cell(row, 32).value = None
        else:
            ws.cell(row, 29).value = float(peak[0])
            ws.cell(row, 31).value = peak[1]
            ws.cell(row, 32).value = peak[2]
    return int(control_node)


def _apply_az_control_selection(
    case_directory: Path,
    ws,
    parameters: dict | None,
) -> int | None:
    """Füllt Az-Kontrollspalten aus den kleinen NPZ-Caches rückwirkend."""
    manual = (parameters or {}).get("dt_convergence_control_node_id")
    try:
        manual_node = int(manual) if manual not in (None, "", 0, "0") else None
    except (TypeError, ValueError):
        manual_node = None
    control_node = manual_node or _automatic_az_control_node(case_directory, ws)
    if control_node is None:
        return None

    for row in range(2, ws.max_row + 1):
        dt = _finite(ws.cell(row, 1).value)
        if dt is None or dt <= 0:
            continue
        peak = _peak_from_cache(case_directory, dt, "az", int(control_node))
        if peak is None:
            try:
                global_node = int(ws.cell(row, 13).value)
            except (TypeError, ValueError):
                global_node = None
            if global_node == int(control_node):
                value = _finite(ws.cell(row, 12).value)
                if value is not None:
                    peak = (abs(float(value)), ws.cell(row, 14).value, _finite(ws.cell(row, 15).value))
            if peak is None and manual_node is not None:
                try:
                    old_node = int(ws.cell(row, 23).value)
                except (TypeError, ValueError):
                    old_node = None
                old_value = _finite(ws.cell(row, 22).value)
                if old_node == int(control_node) and old_value is not None:
                    peak = (abs(float(old_value)), ws.cell(row, 24).value, _finite(ws.cell(row, 25).value))
        ws.cell(row, 23).value = int(control_node)
        if peak is None:
            ws.cell(row, 22).value = None
            ws.cell(row, 24).value = None
            ws.cell(row, 25).value = None
        else:
            ws.cell(row, 22).value = float(peak[0])
            ws.cell(row, 24).value = peak[1]
            ws.cell(row, 25).value = peak[2]
    return int(control_node)


def _update_control_convergence(ws, tolerance_percent: float) -> None:
    """Berechnet die Änderung von Az am FESTEN Kontrollknoten grob → fein."""
    previous: float | None = None
    for row in range(2, ws.max_row + 1):
        current = _finite(ws.cell(row, 22).value)
        if current is None:
            ws.cell(row, 26).value = None
            ws.cell(row, 27).value = "—"
            continue
        if previous is None:
            ws.cell(row, 26).value = None
            ws.cell(row, 27).value = "Referenzstart"
        else:
            denominator = max(abs(current), 1e-12)
            change = abs(current - previous) / denominator * 100.0
            ws.cell(row, 26).value = float(change)
            ws.cell(row, 27).value = (
                f"Ja (≤ {tolerance_percent:g} %)"
                if change <= tolerance_percent
                else f"Nein (> {tolerance_percent:g} %)"
            )
        previous = current


def _update_uz_control_convergence(ws, tolerance_percent: float) -> None:
    """Berechnet die Änderung von Uz am FESTEN Kontrollknoten grob → fein."""
    previous: float | None = None
    for row in range(2, ws.max_row + 1):
        current = _finite(ws.cell(row, 29).value)
        if current is None:
            ws.cell(row, 33).value = None
            ws.cell(row, 34).value = "—"
            continue
        if previous is None:
            ws.cell(row, 33).value = None
            ws.cell(row, 34).value = "Referenzstart"
        else:
            denominator = max(abs(current), 1e-12)
            change = abs(current - previous) / denominator * 100.0
            ws.cell(row, 33).value = float(change)
            ws.cell(row, 34).value = (
                f"Ja (≤ {tolerance_percent:g} %)"
                if change <= tolerance_percent
                else f"Nein (> {tolerance_percent:g} %)"
            )
        previous = current


def _load_or_create(path: Path):
    if path.is_file():
        try:
            # Für die Schreibphase brauchen wir ein normales Workbook. Ist die
            # Originaldatei in Excel geöffnet, lesen wir sie zunächst robust über
            # eine temporäre Kopie ein. Das spätere Ersetzen der Originaldatei
            # wird dann bewusst mit einer klaren Meldung abbrechen, solange Excel
            # die Datei noch zum Schreiben sperrt.
            try:
                wb = load_workbook(path)
            except (PermissionError, OSError):
                ro_wb, tmp_copy = _load_workbook_readonly_robust(path)
                try:
                    # read_only-Workbook kann nicht gespeichert werden. Inhalte in
                    # ein normales Workbook übertragen.
                    wb = Workbook()
                    if wb.active is not None:
                        wb.remove(wb.active)
                    for source_ws in ro_wb.worksheets:
                        target_ws = wb.create_sheet(source_ws.title)
                        for row in source_ws.iter_rows(values_only=True):
                            target_ws.append(list(row))
                finally:
                    _close_read_workbook(ro_wb, tmp_copy)
            ws = wb[SHEET_NAME] if SHEET_NAME in wb.sheetnames else wb.create_sheet(SHEET_NAME)
            if ws.max_row < 1 or ws.cell(1, 1).value is None:
                ws.append(_headers())
            _ensure_schema(ws)
            return wb, ws
        except DtHistoryLockedError:
            raise
        except Exception as exc:
            # Eine existierende Historie darf bei einem Lesefehler nicht still
            # durch eine neue leere Datei ersetzt werden. Das würde die bereits
            # archivierten Δt-Punkte verlieren.
            raise RuntimeError(
                f"Vorhandene Δt-Konvergenzdatei konnte nicht gelesen werden: {path}"
            ) from exc
    wb = Workbook()
    ws = wb.active
    ws.title = SHEET_NAME
    ws.append(_headers())
    _ensure_schema(ws)
    return wb, ws


def _find_dt_row(ws, requested_dt: float) -> int | None:
    for row in range(2, ws.max_row + 1):
        value = _finite(ws.cell(row, 1).value)
        if value is not None and math.isclose(value, requested_dt, rel_tol=1e-8, abs_tol=1e-12):
            return row
    return None


def _keep_metric(parameters: dict | None) -> str:
    metric = str((parameters or {}).get("dt_convergence_keep_metric", "az")).strip().lower()
    return metric if metric in {"az", "uz"} else "az"


def _update_rst_status(ws, metric: str = "az") -> None:
    """Markiert den Δt-Punkt, dessen vollständige RST behalten werden soll.

    ``metric`` ist bewusst benutzerwählbar:
      * ``az`` -> größtes |Az|
      * ``uz`` -> größtes |Uz|
    Bei praktisch identischem Kennwert wird das feinere effektive Δt bevorzugt.
    """
    metric = str(metric or "az").strip().lower()
    if metric not in {"az", "uz"}:
        metric = "az"
    value_col = 12 if metric == "az" else 4
    label = "|Az|" if metric == "az" else "|Uz|"
    candidates: list[tuple[float, float, int]] = []
    for row in range(2, ws.max_row + 1):
        value = _finite(ws.cell(row, value_col).value)
        effective = _finite(ws.cell(row, 2).value)
        requested = _finite(ws.cell(row, 1).value)
        dt = effective if effective is not None and effective > 0 else requested
        if value is not None and dt is not None and dt > 0:
            candidates.append((abs(value), -dt, row))
    best_row = max(candidates)[2] if candidates else None
    for row in range(2, ws.max_row + 1):
        ws.cell(row, 20).value = (
            f"Ja – gespeicherte RST (max. {label})"
            if row == best_row
            else "Nein – Kennwerte in Excel archiviert"
        )


def _format_sheet(ws) -> None:
    widths = {
        "A": 22, "B": 20, "C": 15,
        "D": 14, "E": 12, "F": 10, "G": 12,
        "H": 16, "I": 12, "J": 10, "K": 12,
        "L": 20, "M": 15, "N": 12, "O": 14,
        "P": 14, "Q": 12, "R": 10, "S": 12,
        "T": 32, "U": 20,
        "V": 21, "W": 17, "X": 15, "Y": 17,
        "Z": 18, "AA": 22, "AB": 34,
        "AC": 20, "AD": 17, "AE": 14, "AF": 16,
        "AG": 18, "AH": 22,
    }
    for col, width in widths.items():
        ws.column_dimensions[col].width = width
    for row in range(2, ws.max_row + 1):
        ws.cell(row, 1).number_format = "0.000000000"
        ws.cell(row, 2).number_format = "0.000000000"
        for col in (4, 7, 8, 11, 12, 15, 16, 19, 22, 25, 29, 32):
            ws.cell(row, col).number_format = "0.000000"
        ws.cell(row, 26).number_format = "0.000"
        ws.cell(row, 33).number_format = "0.000"


def record_dt_convergence_result(
    *,
    case_directory: Path,
    parameters: dict,
    summary,
    requested_dt_s: float,
) -> dict[str, Any]:
    """Speichert nur Kennwerte je Δt in einer Excel-Datei.

    Die große RST wird nicht kopiert. Alle Kennwerte werden dauerhaft in
    Excel archiviert; die Serienlogik im Controller behält physisch nur die
    RST des Δt-Punkts mit dem vom Benutzer gewählten größten |Az|- oder |Uz|-Wert.
    """
    case_directory = Path(case_directory)
    case_directory.mkdir(parents=True, exist_ok=True)
    path = _history_file(case_directory, parameters)
    if path.is_file():
        _compact_legacy_peak_sheets(path, case_directory)
    wb, ws = _load_or_create(path)

    requested_dt = float(requested_dt_s)
    effective_dt = effective_dt_from_times(getattr(summary, "result_times_s", []) or [])
    if effective_dt is None:
        effective_dt = requested_dt

    uz = _disp_peak(summary, "Z")
    usum = _disp_peak(summary, "TOTAL")
    row_values = [
        requested_dt,
        effective_dt,
        int(getattr(summary, "number_of_result_sets", 0) or 0),
        uz["value"], uz["node"], uz["set"], uz["time"],
        usum["value"], usum["node"], usum["set"], usum["time"],
        _finite(getattr(summary, "maximum_acceleration_m_s2", None)),
        getattr(summary, "acceleration_node_id", None),
        getattr(summary, "acceleration_result_set", None),
        _finite(getattr(summary, "acceleration_time_s", None)),
        _finite(getattr(summary, "maximum_reaction_force_kN", None)),
        getattr(summary, "reaction_force_node_id", None),
        getattr(summary, "reaction_force_result_set", None),
        _finite(getattr(summary, "reaction_force_time_s", None)),
        "",
        datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        _finite(getattr(summary, "maximum_acceleration_control_m_s2", None)),
        getattr(summary, "az_control_node_id", None),
        getattr(summary, "az_control_result_set", None),
        _finite(getattr(summary, "az_control_time_s", None)),
        None,
        None,
        str(getattr(summary, "acceleration_source", "") or ""),
        _finite(getattr(summary, "maximum_displacement_control_mm", None)),
        getattr(summary, "uz_control_node_id", None),
        getattr(summary, "uz_control_result_set", None),
        _finite(getattr(summary, "uz_control_time_s", None)),
        None,
        None,
    ]

    row = _find_dt_row(ws, requested_dt)
    if row is None:
        ws.append(row_values)
    else:
        for col, value in enumerate(row_values, start=1):
            ws.cell(row, col).value = value

    # Grob -> fein sortieren; die Kennzeichnung in Spalte T zeigt unabhängig
    # von der Zeilenposition, welcher Punkt die physisch behaltene max.-Az-RST ist.
    data = [list(values) for values in ws.iter_rows(min_row=2, values_only=True)]
    data.sort(key=lambda values: float(values[0]) if _finite(values[0]) is not None else float("inf"), reverse=True)
    if ws.max_row > 1:
        ws.delete_rows(2, ws.max_row - 1)
    for values in data:
        ws.append(values)

    uz_node_peak_count, az_node_peak_count = _write_node_peak_cache(
        case_directory, requested_dt, summary
    )
    selected_uz_control_node = _apply_uz_control_selection(
        case_directory, ws, parameters
    )
    selected_az_control_node = _apply_az_control_selection(
        case_directory, ws, parameters
    )
    _update_rst_status(ws, _keep_metric(parameters))
    _update_control_convergence(ws, _convergence_tolerance(parameters))
    _update_uz_control_convergence(ws, _uz_convergence_tolerance(parameters))
    _format_sheet(ws)

    # Werte des gerade bearbeiteten Δt-Punkts nach der rückwirkenden
    # Kontrollknotenwahl direkt aus dem Workbook übernehmen.
    selected_value = selected_set = selected_time = None
    selected_uz_value = selected_uz_set = selected_uz_time = None
    for selected_row in range(2, ws.max_row + 1):
        if _dt_equal(ws.cell(selected_row, 1).value, requested_dt):
            selected_value = _finite(ws.cell(selected_row, 22).value)
            selected_set = ws.cell(selected_row, 24).value
            selected_time = _finite(ws.cell(selected_row, 25).value)
            selected_uz_value = _finite(ws.cell(selected_row, 29).value)
            selected_uz_set = ws.cell(selected_row, 31).value
            selected_uz_time = _finite(ws.cell(selected_row, 32).value)
            break

    _atomic_save_workbook(wb, path)

    # Den nach dem aktuellen Stand der GESAMTEN Reihe gewählten Knoten und
    # den Wert dieses Δt-Punkts an den Controller zurückgeben.
    return {
        "xlsx": str(path),
        "requested_dt_s": requested_dt,
        "effective_dt_s": effective_dt,
        "uz_control_node_id": selected_uz_control_node,
        "uz_control_mm": selected_uz_value,
        "uz_control_result_set": selected_uz_set,
        "uz_control_time_s": selected_uz_time,
        "uz_node_peak_count": uz_node_peak_count,
        "az_control_node_id": selected_az_control_node,
        "az_control_m_s2": selected_value,
        "az_control_result_set": selected_set,
        "az_control_time_s": selected_time,
        "az_node_peak_count": az_node_peak_count,
    }



def _row_value(values, column: int):
    index = int(column) - 1
    return values[index] if index >= 0 and index < len(values) else None


def read_dt_convergence_records(case_directory: Path, parameters: dict) -> list[dict[str, Any]]:
    """Liest Δt-Punkte schnell und migriert alte Peak-Blätter höchstens einmal.

    Wichtig: read_only-Workbooks werden ausschließlich sequenziell über
    ``iter_rows(values_only=True)`` gelesen. Damit verschwindet der bisherige
    extrem langsame Random-Cell-Zugriff bei 40k–50k Technikzeilen.
    """
    case_directory = Path(case_directory)
    path = _history_file(case_directory, parameters)
    if not path.is_file():
        return []
    wb, tmp_copy = _load_workbook_readonly_robust(path)
    records: list[dict[str, Any]] = []
    should_compact = False
    try:
        if SHEET_NAME not in wb.sheetnames:
            return []
        should_compact = _technical_peak_sheets_present(wb)
        ws = wb[SHEET_NAME]
        main_rows = [
            tuple(values)
            for values in ws.iter_rows(min_row=2, values_only=True)
        ]
        requested_dts = [
            float(dt)
            for values in main_rows
            if (dt := _finite(_row_value(values, 1))) is not None and dt > 0
        ]
        uz_peak_keys, az_peak_keys = _ensure_peak_caches_from_workbook(
            wb, case_directory, requested_dts
        )

        for values in main_rows:
            requested = _finite(_row_value(values, 1))
            effective = _finite(_row_value(values, 2))
            if requested is None or requested <= 0:
                continue
            key = _dt_key(requested)
            records.append({
                "requested_dt_s": requested,
                "effective_dt_s": effective if effective is not None and effective > 0 else requested,
                "result_sets": _row_value(values, 3),
                "uz_mm": _finite(_row_value(values, 4)),
                "uz_node": _row_value(values, 5),
                "uz_set": _row_value(values, 6),
                "uz_time_s": _finite(_row_value(values, 7)),
                "usum_mm": _finite(_row_value(values, 8)),
                "usum_node": _row_value(values, 9),
                "usum_set": _row_value(values, 10),
                "usum_time_s": _finite(_row_value(values, 11)),
                "az_m_s2": _finite(_row_value(values, 12)),
                "az_node": _row_value(values, 13),
                "az_set": _row_value(values, 14),
                "az_time_s": _finite(_row_value(values, 15)),
                "reaction_kN": _finite(_row_value(values, 16)),
                "reaction_node": _row_value(values, 17),
                "reaction_set": _row_value(values, 18),
                "reaction_time_s": _finite(_row_value(values, 19)),
                "rst_status": _row_value(values, 20),
                "az_control_m_s2": _finite(_row_value(values, 22)),
                "az_control_node": _row_value(values, 23),
                "az_control_set": _row_value(values, 24),
                "az_control_time_s": _finite(_row_value(values, 25)),
                "az_control_change_percent": _finite(_row_value(values, 26)),
                "az_control_convergence": _row_value(values, 27),
                "acceleration_source": _row_value(values, 28),
                "uz_control_mm": _finite(_row_value(values, 29)),
                "uz_control_node": _row_value(values, 30),
                "uz_control_set": _row_value(values, 31),
                "uz_control_time_s": _finite(_row_value(values, 32)),
                "uz_control_change_percent": _finite(_row_value(values, 33)),
                "uz_control_convergence": _row_value(values, 34),
                "uz_node_peaks_available": key in uz_peak_keys,
                "az_node_peaks_available": key in az_peak_keys,
                "xlsx": str(path),
            })
    finally:
        _close_read_workbook(wb, tmp_copy)

    # Kontrollkurven immer nach der aktuellen Regel rekonstruieren. Dadurch
    # werden auch ältere Excel-Historien sofort korrekt ausgewertet, ohne die
    # großen RST-Dateien erneut berechnen zu müssen.
    _refresh_record_control_values(records, case_directory, parameters)
    try:
        _persist_refreshed_control_records(path, records)
    except Exception:
        pass

    # Best effort: sobald alle alten Technikdaten sicher in NPZ liegen, wird die
    # Excel-Datei sofort auf die sichtbare ~10-Zeilen-Historie reduziert. Ist sie
    # gerade in Excel geöffnet, bleibt sie unverändert; die Caches sind trotzdem
    # nutzbar und der nächste Neustart bleibt schnell.
    if should_compact and records:
        try:
            _compact_legacy_peak_sheets(path, case_directory)
        except (OSError, RuntimeError, DtHistoryLockedError):
            pass
    return records

def recorded_requested_dts(case_directory: Path, parameters: dict) -> list[float]:
    """Gibt alle bereits erfolgreich in Excel archivierten Soll-Δt zurück."""
    return [
        float(record["requested_dt_s"])
        for record in read_dt_convergence_records(case_directory, parameters)
        if _finite(record.get("requested_dt_s")) is not None
    ]


def requested_dt_is_recorded(
    case_directory: Path,
    parameters: dict,
    requested_dt_s: float,
) -> bool:
    """Prüft tolerant, ob der Soll-Δt bereits in der Excel-Historie steht."""
    target = float(requested_dt_s)
    return any(
        math.isclose(value, target, rel_tol=1e-8, abs_tol=1e-12)
        for value in recorded_requested_dts(case_directory, parameters)
    )

def finest_recorded_dt(case_directory: Path, parameters: dict) -> float | None:
    """Liest den kleinsten effektiven Δt sequenziell aus der kompakten Historie."""
    path = _history_file(Path(case_directory), parameters)
    if not path.is_file():
        return None
    wb, tmp_copy = _load_workbook_readonly_robust(path)
    try:
        if SHEET_NAME not in wb.sheetnames:
            return None
        values_out: list[float] = []
        for values in wb[SHEET_NAME].iter_rows(min_row=2, values_only=True):
            effective = _finite(_row_value(values, 2))
            requested = _finite(_row_value(values, 1))
            dt = effective if effective is not None and effective > 0 else requested
            if dt is not None and dt > 0:
                values_out.append(float(dt))
        return min(values_out) if values_out else None
    finally:
        _close_read_workbook(wb, tmp_copy)

def read_dt_convergence_series(case_directory: Path, parameters: dict | None = None, *, persist: bool = True) -> dict[str, Any]:
    """Liest GUI-Kurven aus der kleinen Haupttabelle, nicht aus Technikblättern."""
    directory = Path(case_directory)
    if not persist:
        # Respect the convergence run's own controls, never the active GUI inputs.
        try:
            settings = json.loads((directory / "dt_view_settings.json").read_text(encoding="utf-8"))
            parameters = {**(parameters or {}), **settings}
        except (OSError, ValueError, TypeError):
            pass
        with tempfile.TemporaryDirectory(prefix="bridgetool_dt_view_") as tmp:
            clone = Path(tmp)
            for source in directory.glob("*dt_Konvergenz.xlsx"):
                shutil.copy2(source, clone / source.name)
            cache = directory / NODE_PEAK_CACHE_DIR
            if cache.is_dir():
                shutil.copytree(cache, clone / NODE_PEAK_CACHE_DIR)
            data = read_dt_convergence_series(clone, parameters)
            data["xlsx"] = str(directory / Path(data["xlsx"]).name)
            return data
    candidates = sorted(
        directory.glob("*_dt_Konvergenz.xlsx"),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    if not candidates:
        default = directory / DEFAULT_FILENAME
        if default.is_file():
            candidates = [default]
    if not candidates:
        raise FileNotFoundError(f"Keine Δt-Konvergenzhistorie in {directory}")

    path = candidates[0]
    wb, tmp_copy = _load_workbook_readonly_robust(path)
    try:
        if SHEET_NAME not in wb.sheetnames:
            raise ValueError(f"Arbeitsblatt '{SHEET_NAME}' fehlt in {path.name}.")
        ws = wb[SHEET_NAME]
        main_rows = [
            tuple(values)
            for values in ws.iter_rows(min_row=2, values_only=True)
        ]
        requested_dts = [
            float(dt)
            for values in main_rows
            if (dt := _finite(_row_value(values, 1))) is not None and dt > 0
        ]
        uz_peak_keys, az_peak_keys = _ensure_peak_caches_from_workbook(
            wb, directory, requested_dts
        )

        uz_points: list[tuple[float, float]] = []
        uz_control_points: list[tuple[float, float]] = []
        az_points: list[tuple[float, float]] = []
        az_control_points: list[tuple[float, float]] = []
        records: list[dict[str, Any]] = []

        for values in main_rows:
            requested = _finite(_row_value(values, 1))
            effective = _finite(_row_value(values, 2))
            dt = effective if effective is not None and effective > 0 else requested
            if dt is None or dt <= 0:
                continue
            key = _dt_key(requested) if requested is not None else None
            uz = _finite(_row_value(values, 4))
            uz_control = _finite(_row_value(values, 29))
            az = _finite(_row_value(values, 12))
            az_control = _finite(_row_value(values, 22))
            if uz is not None:
                uz_points.append((float(dt), uz))
            if uz_control is not None:
                uz_control_points.append((float(dt), uz_control))
            if az is not None:
                az_points.append((float(dt), az))
            if az_control is not None:
                az_control_points.append((float(dt), az_control))

            records.append({
                "requested_dt_s": requested,
                "effective_dt_s": float(dt),
                "result_sets": _row_value(values, 3),
                "uz_mm": uz,
                "uz_node": _row_value(values, 5),
                "uz_set": _row_value(values, 6),
                "uz_time_s": _finite(_row_value(values, 7)),
                "usum_mm": _finite(_row_value(values, 8)),
                "usum_node": _row_value(values, 9),
                "usum_set": _row_value(values, 10),
                "usum_time_s": _finite(_row_value(values, 11)),
                "az_m_s2": az,
                "az_node": _row_value(values, 13),
                "az_set": _row_value(values, 14),
                "az_time_s": _finite(_row_value(values, 15)),
                "reaction_kN": _finite(_row_value(values, 16)),
                "reaction_node": _row_value(values, 17),
                "reaction_set": _row_value(values, 18),
                "reaction_time_s": _finite(_row_value(values, 19)),
                "rst_status": _row_value(values, 20),
                "az_control_m_s2": az_control,
                "az_control_node": _row_value(values, 23),
                "az_control_set": _row_value(values, 24),
                "az_control_time_s": _finite(_row_value(values, 25)),
                "az_control_change_percent": _finite(_row_value(values, 26)),
                "az_control_convergence": _row_value(values, 27),
                "acceleration_source": _row_value(values, 28),
                "uz_control_mm": uz_control,
                "uz_control_node": _row_value(values, 30),
                "uz_control_set": _row_value(values, 31),
                "uz_control_time_s": _finite(_row_value(values, 32)),
                "uz_control_change_percent": _finite(_row_value(values, 33)),
                "uz_control_convergence": _row_value(values, 34),
                "uz_node_peaks_available": key in uz_peak_keys if key is not None else False,
                "az_node_peaks_available": key in az_peak_keys if key is not None else False,
            })
    finally:
        _close_read_workbook(wb, tmp_copy)

    # Alte Excel-Spalten können noch die frühere Häufigkeitsregel enthalten.
    # Für die Anzeige werden Kontrollwerte deshalb aus den NPZ-Caches mit der
    # aktuellen Regel rekonstruiert: globaler Peak-Knoten des feinsten Δt.
    _refresh_record_control_values(records, directory, parameters)
    try:
        _persist_refreshed_control_records(path, records)
    except Exception:
        pass

    uz_control_points = [
        (float(record["effective_dt_s"]), float(record["uz_control_mm"]))
        for record in records
        if _finite(record.get("effective_dt_s")) is not None
        and _finite(record.get("uz_control_mm")) is not None
    ]
    az_control_points = [
        (float(record["effective_dt_s"]), float(record["az_control_m_s2"]))
        for record in records
        if _finite(record.get("effective_dt_s")) is not None
        and _finite(record.get("az_control_m_s2")) is not None
    ]

    uz_points.sort(key=lambda item: item[0])
    uz_control_points.sort(key=lambda item: item[0])
    az_points.sort(key=lambda item: item[0])
    az_control_points.sort(key=lambda item: item[0])
    records.sort(key=lambda item: float(item["effective_dt_s"]))

    def overall_status(field: str) -> bool:
        statuses = [
            str(record.get(field) or "")
            for record in records
            if str(record.get(field) or "").startswith(("Ja", "Nein"))
        ]
        return len(statuses) >= 2 and all(value.startswith("Ja") for value in statuses[:2])

    return {
        "xlsx": str(path),
        "uz_dt": [item[0] for item in uz_points],
        "uz": [item[1] for item in uz_points],
        "uz_control_dt": [item[0] for item in uz_control_points],
        "uz_control": [item[1] for item in uz_control_points],
        "uz_control_node": next(
            (record.get("uz_control_node") for record in records if record.get("uz_control_node") is not None),
            None,
        ),
        "uz_control_converged": overall_status("uz_control_convergence"),
        "az_dt": [item[0] for item in az_points],
        "az": [item[1] for item in az_points],
        "az_control_dt": [item[0] for item in az_control_points],
        "az_control": [item[1] for item in az_control_points],
        "az_control_node": next(
            (record.get("az_control_node") for record in records if record.get("az_control_node") is not None),
            None,
        ),
        "az_control_converged": overall_status("az_control_convergence"),
        "records": records,
        "finest_record": records[0] if records else None,
    }

