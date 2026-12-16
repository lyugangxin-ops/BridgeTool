from __future__ import annotations

import logging
import math
import os
import re
import json
import csv
import hashlib
import subprocess
import shutil
import threading
import traceback
from datetime import datetime
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QObject, QThread, Signal, Slot
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QFileDialog, QApplication
from message_dialogs import MessageBox as QMessageBox, choose_message

from models.damping import damping_compatible, model_digest
from models.speed_search import finite_value, required_metric
from models.acceleration_output import output_categories, needs_acceleration, NO_ACCELERATION, DIRECT_ACCELERATION
from models.apdl_generator import (
    APDLGenerationResult,
    APDLGeneratorError,
    resolve_rail_coordinates,
    read_rail_nodes,
    generate_from_gui_parameters,
)
from models.mapdl_runner import (
    MAPDLRunResult,
    MAPDLRunnerError,
    MAPDLPauseRequested,
    PAUSE_MESSAGE_PREFIX,
    create_request_from_gui_parameters,
    inspect_existing_result,
    run_from_gui_parameters,
    bridge_tool_mapdl_is_running,
    bridge_tool_analysis_stop_requested,
    clear_bridge_tool_analysis_stop,
    mapdl_resume_available,
    request_bridge_tool_mapdl_stop,
    register_bridge_tool_mapdl_process,
    terminate_bridge_tool_mapdl_processes,
    unregister_bridge_tool_mapdl_process,
)
from models.result_paths import (
    analysis_root, new_case_directory, selected_case_directory, legacy_directories,
    directory_metadata, job_name as case_job_name, mode_name, MODE_CODES,
)
from models.results_aggregator import aggregate_results, case_metadata
from models.result_series import project_result_root
from models.result_paths import physical_case_info, DT_DIRECTORY, is_convergence, is_convergence_path
from models.dt_convergence_archive import (
    DtHistoryLockedError,
    record_dt_convergence_result,
    read_dt_convergence_series,
    read_dt_convergence_records,
    seed_convergence_archive,
)
from models.config import CONFIG
from models.result_reader import (
    ResultReaderError,
    ResultSummary,
    read_cached_or_from_gui_parameters,
    read_node_component_history, read_node_component_history_with_source, read_node_coordinates,
    install_acceleration_prompt, NUMERICAL_ACCELERATION,
)
from models.exporter import (
    ExportError,
    export_excel,
    export_pdf,
    export_hslm_speed_report,
)
from models.animation_exporter import (
    AnimationExportError,
    export_animation as create_animation,
)
from models.modal_analysis import (
    create_modal_apdl,
    read_modal_frequencies,
    read_modal_characteristics,
    launch_mode_shape,
)


def _refresh_master(
    directory,
    progress,
    *,
    read_missing: bool = False,
    export_xlsx: bool = True,
):
    """Aktualisiert die Master-Tabelle ohne unnötige RST-Neuauswertung."""
    try:
        return aggregate_results(
            directory,
            read_missing=read_missing,
            export_xlsx=export_xlsx,
            progress_callback=progress,
        )
    except Exception as exc:
        progress(f"Master Results konnten nicht aktualisiert werden: {exc}", None)
        return None


def _processor_count(parameters: dict | None = None) -> int:
    """Zentrale CPU-Wahl für alle MAPDL-Läufe."""
    value = (parameters or {}).get(
        "mapdl_number_of_processors",
        getattr(CONFIG, "processors", 1),
    )
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return max(1, int(getattr(CONFIG, "processors", 1)))


def _mode_display_name(mode: str) -> str:
    code = MODE_CODES[mode_name(mode)]
    return {
        "fast": "Schnellscan",
        "standard": "Standard",
        "fine": "Fein",
    }[code]


def _parameters_for_profile(parameters: dict, mode: str) -> dict:
    """Löst die frei konfigurierbaren Schnell/Standard/Fein-Parameter auf."""
    resolved = dict(parameters)
    mode = str(mode or resolved.get("calculation_mode", "fine")).strip().lower()
    if mode in {"schnellscan", "fast"}:
        mode = "fast"
    elif mode in {"fein", "fine"}:
        mode = "fine"
    elif mode != "standard":
        mode = "fine"

    profiles = resolved.get("profile_settings")
    profile = profiles.get(mode) if isinstance(profiles, dict) else None
    if isinstance(profile, dict):
        for key in (
            "time_step_mode", "spatial_substeps", "max_dt_s",
            "manual_dt_s", "selected_results",
        ):
            if key in profile:
                value = profile[key]
                resolved[key] = list(value) if key == "selected_results" else value

    resolved["calculation_mode"] = mode
    resolved["calculation_mode_name"] = {
        "fast": "Schnellscan",
        "standard": "Standard",
        "fine": "Fein",
    }[mode]
    return resolved


class ModalAnalysisWorker(QObject):
    progress = Signal(str, object)
    finished = Signal(object)
    failed = Signal(str)

    def __init__(self, parameters: dict) -> None:
        super().__init__()
        self.parameters = dict(parameters)

    @Slot()
    def run(self) -> None:
        job_name = "modal_analysis"
        lock_files: list[Path] = []
        try:
            self.progress.emit("Modal-APDL wird erzeugt …", 10)
            modal_model_hash = model_digest(self.parameters["bridge_model"])
            modal = create_modal_apdl(
                self.parameters["bridge_model"],
                project_result_root(self.parameters["output_dir"]),
                self.parameters.get("modal_modes", 20),
            )
            (modal.output_directory / "modal_model_hash.txt").unlink(missing_ok=True)
            output_file = modal.output_directory / "modal_analysis.out"
            lock_files = [
                modal.output_directory / f"{job_name}.lock",
                # Kompatibilität mit v3.2–v3.5: Dort verwendete MAPDL
                # mangels -j den Standard-Jobnamen "file".
                modal.output_directory / "file.lock",
            ]
            removed_locks: list[str] = []
            for lock_file in lock_files:
                if lock_file.exists():
                    try:
                        lock_file.unlink()
                        removed_locks.append(lock_file.name)
                    except OSError as error:
                        raise RuntimeError(
                            f"Veraltete Lock-Datei konnte nicht entfernt werden: "
                            f"{lock_file}"
                        ) from error

            # Alte CSV-Dateien dürfen nach einem fehlgeschlagenen neuen Lauf
            # keinesfalls als aktuelles Ergebnis eingelesen werden.
            for stale_csv in (
                modal.output_directory / "modal_frequencies.csv",
                modal.output_directory / "modal_characteristics.csv",
            ):
                if stale_csv.exists():
                    stale_csv.unlink()

            if removed_locks:
                self.progress.emit(
                    "Veraltete MAPDL-Sperre wurde automatisch entfernt.", 20
                )
            executable = Path(CONFIG.mapdl_executable)
            if not executable.is_file():
                raise FileNotFoundError(f"MAPDL nicht gefunden: {executable}")
            self.progress.emit("MAPDL berechnet die Eigenformen …", 30)
            command = [
                str(executable), "-b", "-np", str(_processor_count(self.parameters)),
                "-j", job_name,
                "-dir", str(modal.output_directory),
                "-i", str(modal.apdl_file),
                "-o", str(output_file),
            ]
            environment = os.environ.copy()
            # Zusätzliche Absicherung gegen eine von einem abgebrochenen Lauf
            # übrig gebliebene Lock-Datei. Innerhalb von BridgeTool verhindert
            # _modal_thread bereits zwei parallele Modalanalysen.
            environment["ANSYS_LOCK"] = "OFF"
            process = subprocess.Popen(
                command,
                cwd=modal.output_directory,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=environment,
                creationflags=(
                    getattr(subprocess, "CREATE_NO_WINDOW", 0)
                    if os.name == "nt" else 0
                ),
            )
            register_bridge_tool_mapdl_process(
                process,
                executable=executable,
                working_directory=modal.output_directory,
                job_name=job_name,
                source="modal",
            )
            try:
                process.communicate()
            finally:
                unregister_bridge_tool_mapdl_process(process.pid)
            if process.returncode not in (0, 7):
                raise RuntimeError(
                    f"MAPDL Returncode {process.returncode}. Siehe {output_file}"
                )
            csv_file = modal.output_directory / "modal_frequencies.csv"
            rows = read_modal_frequencies(csv_file)
            if not rows:
                raise RuntimeError(
                    f"Keine Eigenfrequenzen gefunden. Siehe {output_file}"
                )
            characteristics_file = (
                modal.output_directory / "modal_characteristics.csv"
            )
            characteristics = read_modal_characteristics(characteristics_file)
            if model_digest(self.parameters["bridge_model"]) != modal_model_hash:
                raise RuntimeError("Brückenmodell während der Modalanalyse geändert; bitte erneut berechnen.")
            (modal.output_directory / "modal_model_hash.txt").write_text(modal_model_hash, encoding="ascii")
            self.progress.emit("Eigenfrequenzen und Modenmerkmale wurden gelesen.", 100)
            self.finished.emit({
                "rows": rows,
                "model_hash": modal_model_hash,
                "characteristics": characteristics,
                "csv_file": str(csv_file),
                "apdl_file": str(modal.apdl_file),
                "output_file": str(output_file),
                "result_directory": str(modal.output_directory),
            })
        except Exception as error:
            self.failed.emit(str(error))
        finally:
            # MAPDL entfernt die Datei normalerweise selbst. Nach Abbruch oder
            # Returncode 1 bleibt sie jedoch gelegentlich zurück.
            for lock_file in lock_files:
                try:
                    if lock_file.exists():
                        lock_file.unlink()
                except OSError:
                    pass


class MAPDLWorker(QObject):
    """Führt die MAPDL-Berechnung in einem Hintergrund-Thread aus."""

    progress = Signal(str, object)
    log = Signal(str)
    finished = Signal(object)
    failed = Signal(str)

    def __init__(
        self,
        parameters: dict,
        generated_apdl: Path,
        expected_result_sets: int | None = None,
    ) -> None:
        super().__init__()
        self.parameters = parameters
        self.generated_apdl = generated_apdl
        self.expected_result_sets = expected_result_sets

    @Slot()
    def run(self) -> None:
        try:
            # Kompatibilität mit älteren mapdl_runner.py-Versionen:
            # Diese suchen den Programmpfad über MAPDL_EXECUTABLE.
            os.environ["MAPDL_EXECUTABLE"] = str(
                CONFIG.mapdl_executable
            )

            try:
                result = run_from_gui_parameters(
                    self.parameters,
                    generated_apdl=self.generated_apdl,
                    number_of_processors=_processor_count(self.parameters),
                    progress_callback=self._forward_progress,
                    log_callback=self._forward_log,
                    expected_result_sets=self.expected_result_sets,
                )
            except TypeError as error:
                if "log_callback" not in str(error):
                    raise

                result = run_from_gui_parameters(
                    self.parameters,
                    generated_apdl=self.generated_apdl,
                    number_of_processors=_processor_count(self.parameters),
                    progress_callback=self._forward_progress,
                    expected_result_sets=self.expected_result_sets,
                )

            self.finished.emit(result)

        except Exception as error:
            self.failed.emit(str(error))

    def _forward_progress(
        self,
        message: str,
        progress: int | None,
    ) -> None:
        self.progress.emit(message, progress)

    def _forward_log(self, message: str) -> None:
        self.log.emit(message)



def _cleanup_single_result_case_directory(
    case_directory: Path,
    *,
    keep_db: bool,
    keep_out: bool,
) -> tuple[list[str], list[str]]:
    """
    Bereinigt genau EINEN bereits erfolgreich gelesenen Lastfallordner.

    Andere Ergebnisordner werden absichtlich nicht durchsucht oder verändert.
    """
    case_directory = Path(case_directory).resolve()
    if "output_analysis" not in [p.name.lower() for p in (case_directory, *case_directory.parents)]:
        return [], []

    disposable_suffixes = {
        ".dsp",
        ".dspsymb",
        ".dspmatk",
        ".dspstack",
        ".dsptri",
        ".dsptriu",
        ".page",
        ".r001",
        ".ldhi",
        ".stat",
        ".mntr",
        ".emat",
        ".esav",
        ".full",
        ".rdb",
        ".inp",
        ".bat",
        ".tmp",
        ".lock",
        ".err",
    }

    if not keep_db:
        disposable_suffixes.add(".db")
    if not keep_out:
        disposable_suffixes.add(".out")

    def is_disposable(candidate: Path) -> bool:
        lower_name = candidate.name.lower()

        if any(
            lower_name.endswith(suffix)
            for suffix in disposable_suffixes
        ):
            return True
        if re.search(r"\.r\d{3}$", lower_name):
            return True
        if (
            lower_name.endswith(".resume.json")
            or lower_name.endswith("_resume.apdl")
            or lower_name.endswith(".abt")
        ):
            return True

        if lower_name == "monitor_history.txt":
            return True

        return False

    deleted: list[str] = []
    failed: list[str] = []

    try:
        candidates = list(case_directory.iterdir())
    except OSError:
        return deleted, [str(case_directory)]

    for candidate in candidates:
        if not candidate.is_file():
            continue
        if not is_disposable(candidate):
            continue

        try:
            candidate.unlink()
            deleted.append(candidate.name)
        except OSError:
            failed.append(candidate.name)

    return deleted, failed


def _cleanup_completed_auto_case_directory(
    case_directory: Path,
    main_rst: Path,
) -> tuple[list[str], list[str]]:
    """Sichere Endbereinigung eines erfolgreich abgeschlossenen Auto-Lastfalls.

    Diese Variante wird ausschließlich NACH Abschluss der gesamten automatischen
    Geschwindigkeitsanalyse verwendet. Der Haupt-RST sowie alle für die
    Nachvollziehbarkeit wichtigen Dateien (.out, .db, .inp, APDL, JSON, CSV)
    bleiben erhalten. Gelöscht werden nur MAPDL-Arbeitsdateien und
    Parallel-/DMP-Teilresultate wie ``*_0.rst`` oder ``*_1.rst``.
    """
    case_directory = Path(case_directory).resolve()
    main_rst = Path(main_rst).resolve()

    # Harte Sicherheitsgrenzen: nur echte BridgeTool-Ergebnisordner und nur,
    # wenn der zugehörige Haupt-RST vorhanden und nicht leer ist.
    if "output_analysis" not in {
        p.name.lower() for p in (case_directory, *case_directory.parents)
    }:
        return [], []
    if main_rst.parent != case_directory:
        return [], [str(main_rst)]
    if not main_rst.is_file() or main_rst.stat().st_size <= 0:
        return [], [str(main_rst)]

    # Hauptdateien bleiben bewusst erhalten. Insbesondere .inp/.out/.db werden
    # im Gegensatz zur alten Einzelbereinigung NICHT gelöscht.
    temporary_suffixes = {
        ".dsp",
        ".dspsymb",
        ".dspmatk",
        ".dspstack",
        ".dsptri",
        ".dsptriu",
        ".page",
        ".r001",
        ".ldhi",
        ".stat",
        ".mntr",
        ".emat",
        ".esav",
        ".full",
        ".rdb",
        ".bat",
        ".tmp",
        ".lock",
        ".err",
    }

    # Dateien mit Prozessnummer (_0, _1, _2, ...) sind nach erfolgreicher
    # Bildung des Haupt-RST nur noch Parallel-/DMP-Artefakte. Die Liste der
    # erlaubten Endungen verhindert, dass versehentlich JSON/APDL/CSV-Dateien
    # mit einer zufälligen Zahl im Namen entfernt werden.
    parallel_suffixes = {
        ".rst",
        ".out",
        ".err",
        ".full",
        ".emat",
        ".esav",
        ".r001",
        ".log",
        ".stat",
        ".mntr",
        ".ldhi",
        ".page",
        ".dsp",
        ".db",
        ".rdb",
    }
    parallel_stem = re.compile(r"_\d+$")

    deleted: list[str] = []
    failed: list[str] = []

    try:
        candidates = list(case_directory.iterdir())
    except OSError:
        return deleted, [str(case_directory)]

    for candidate in candidates:
        if not candidate.is_file():
            continue
        try:
            if candidate.resolve() == main_rst:
                continue
        except OSError:
            pass

        lower_name = candidate.name.lower()
        suffix = candidate.suffix.lower()
        stem = candidate.stem.lower()

        is_parallel_part = (
            bool(parallel_stem.search(stem))
            and suffix in parallel_suffixes
        )
        is_solver_temporary = (
            suffix in temporary_suffixes
            or bool(re.search(r"\.r\d{3}$", lower_name))
            or lower_name.endswith(".resume.json")
            or lower_name.endswith("_resume.apdl")
            or lower_name.endswith(".abt")
        )
        is_monitor_history = lower_name == "monitor_history.txt"

        if not (is_parallel_part or is_solver_temporary or is_monitor_history):
            continue

        try:
            candidate.unlink()
            deleted.append(candidate.name)
        except OSError:
            failed.append(candidate.name)

    return deleted, failed


class AutoSpeedScanWorker(QObject):
    """Automatische 18 -> 6 -> adaptive 1 km/h -> Fein-Analyse."""

    progress = Signal(str, object)
    log = Signal(str)
    finished = Signal(object)
    failed = Signal(str)

    MIN_SPEED = float(getattr(CONFIG, "auto_scan_min_speed_kmh", 144))
    MAX_SPEED = float(getattr(CONFIG, "auto_scan_max_speed_kmh", 360))
    FAST_STEP = int(getattr(CONFIG, "auto_scan_fast_step_kmh", 18))
    STANDARD_STEP = int(getattr(CONFIG, "auto_scan_standard_step_kmh", 6))
    STANDARD_HALF_WIDTH = int(
        getattr(CONFIG, "auto_scan_standard_half_width_kmh", 18)
    )
    ADAPTIVE_STEP = float(getattr(CONFIG, "auto_scan_adaptive_step_kmh", 1))
    FAST_SPEEDS = tuple(
        float(value)
        for value in range(int(MIN_SPEED), int(MAX_SPEED) + 1, FAST_STEP)
    )

    def __init__(self, parameters: dict) -> None:
        super().__init__()
        self.parameters = dict(parameters)

        self.min_speed = float(
            self.parameters.get("speed_start_kmh", self.MIN_SPEED)
        )
        self.max_speed = float(
            self.parameters.get("speed_end_kmh", self.MAX_SPEED)
        )
        if self.max_speed < self.min_speed:
            self.min_speed, self.max_speed = self.max_speed, self.min_speed

        self.fast_step = max(
            0.01,
            float(self.parameters.get("speed_coarse_step_kmh", self.FAST_STEP)),
        )
        self.standard_step = max(
            0.01,
            float(self.parameters.get("speed_standard_step_kmh", self.STANDARD_STEP)),
        )
        self.adaptive_step = max(
            0.01,
            float(self.parameters.get("speed_fine_step_kmh", self.ADAPTIVE_STEP)),
        )
        self.standard_half_width = max(
            self.fast_step,
            3.0 * self.standard_step,
        )
        self.fast_speeds = tuple(
            self._speed_grid(self.min_speed, self.max_speed, self.fast_step)
        )

    @staticmethod
    def _speed_grid(start: float, end: float, step: float) -> list[float]:
        """Erzeugt eine inklusive, numerisch stabile Geschwindigkeitsliste."""
        start = float(start)
        end = float(end)
        step = float(step)
        if step <= 0:
            raise ValueError("Geschwindigkeitsschritt muss positiv sein.")
        if end < start:
            start, end = end, start

        values: list[float] = []
        index = 0
        while True:
            value = start + index * step
            if value > end + 1e-9:
                break
            values.append(round(value, 9))
            index += 1
            if index > 100000:
                raise ValueError("Zu viele Geschwindigkeitsschritte.")

        if not values or values[-1] < end - 1e-9:
            values.append(round(end, 9))
        return list(dict.fromkeys(values))

    @staticmethod
    def _peak_values(summary: ResultSummary) -> tuple[float, float, float]:
        """Vertikale Verschiebung Uz ist die maßgebende Verschiebungsgröße."""
        peaks = getattr(summary, "displacement_peaks", None) or {}
        mode = str(getattr(summary, "displacement_mode", "")).upper()
        selected = finite_value(getattr(summary, "maximum_displacement_mm", None))
        displacement_z = finite_value((peaks.get("Z") or {}).get("maximum_mm"))
        displacement_total = finite_value((peaks.get("TOTAL") or {}).get("maximum_mm"))
        if displacement_z is None and mode == "Z":
            displacement_z = selected
        if displacement_total is None and mode == "TOTAL":
            displacement_total = selected
        if displacement_z is None or displacement_total is None:
            raise ResultReaderError("Uz oder Gesamtverschiebung fehlt in der Ergebniszusammenfassung.")
        acceleration = finite_value(getattr(summary, "maximum_acceleration_m_s2", None))
        # Legacy explicit/static workflows use a numeric compatibility value.
        # Required dynamic acceleration is checked before a row is accepted.
        return abs(displacement_z), abs(displacement_total), abs(acceleration) if acceleration is not None else 0.0

    def _standard_speeds(self, fast_rows: list[dict]) -> list[float]:
        displacement_peak = max(
            fast_rows,
            key=lambda row: row["displacement_z_mm"],
        )["speed_kmh"]
        acceleration_peak = max(
            fast_rows,
            key=lambda row: row["acceleration_m_s2"],
        )["speed_kmh"]

        speeds: set[float] = set()
        for centre in (displacement_peak, acceleration_peak):
            start = max(
                self.min_speed,
                float(centre) - self.standard_half_width,
            )
            end = min(
                self.max_speed,
                float(centre) + self.standard_half_width,
            )
            speeds.update(
                self._speed_grid(start, end, self.standard_step)
            )
        return sorted(speeds)

    def _run_case(
        self,
        speed_kmh: float,
        mode: str,
        case_index: int = 1,
        case_total: int = 1,
        *,
        stage_label: str | None = None,
        peak_only: bool = True,
        settings_override: dict | None = None,
    ) -> dict:
        if bridge_tool_analysis_stop_requested():
            raise MAPDLPauseRequested(
                f"{PAUSE_MESSAGE_PREFIX} Analyse auf Benutzerwunsch pausiert."
            )
        parameters = _parameters_for_profile(self.parameters, mode)
        # Δt-Konvergenz ist eine Serie desselben Lastfalls. Der Profil-Override
        # setzt für jeden Punkt time_step_mode=manual; deshalb darf der
        # Konvergenz-Status dabei nicht verloren gehen.
        series_dt_convergence = bool(
            self.parameters.get("dt_convergence_mode", False)
            or str(self.parameters.get("time_step_mode", "")).strip().lower() == "convergence"
        )
        if isinstance(settings_override, dict):
            for key in (
                "time_step_mode", "spatial_substeps", "max_dt_s",
                "manual_dt_s", "selected_results", "dt_convergence_mode",
                "dt_convergence_keep_metric",
                "dt_convergence_uz_control_node_id",
                "dt_convergence_uz_tolerance_percent",
                "dt_convergence_control_node_id",
                "dt_convergence_tolerance_percent",
            ):
                if key in settings_override:
                    value = settings_override[key]
                    parameters[key] = (
                        list(value) if key == "selected_results" else value
                    )
            if str(parameters.get("time_step_mode", "auto")).lower() == "manual":
                parameters["max_dt_s"] = float(parameters.get("manual_dt_s", 0.001))
            parameters["search_step"] = settings_override.get("name", stage_label)
        adaptive_peak_search_mode = (
            str(self.parameters.get("analysis_scope", "single")).lower() == "range"
            and str(self.parameters.get("speed_scan_mode", "adaptive")).lower()
            == "adaptive"
        )
        if series_dt_convergence:
            parameters["dt_convergence_mode"] = True

        parameters.update({
            "speed_kmh": float(speed_kmh),
            "calculation_mode": mode,
            # Nur die adaptive wissenschaftliche Peak-Suche wird fest auf Uz
            # geführt. Bei expliziten Einzel-/Listen-/Festbereichsfällen bleibt
            # die vom Nutzer gewählte Verschiebungskomponente erhalten.
            "displacement_mode": (
                "Z"
                if adaptive_peak_search_mode
                else str(self.parameters.get("displacement_mode", "TOTAL"))
            ),
            "calculation_mode_name": (
                str(settings_override.get("name"))
                if isinstance(settings_override, dict) and settings_override.get("name")
                else {
                    "fast": "Schnellscan (benutzerdefiniert)",
                    "standard": "Standard (benutzerdefiniert)",
                    "fine": "Fein (benutzerdefiniert)",
                }.get(mode, mode)
            ),
        })

        case_directory = BridgeToolController._selected_case_directory(parameters)
        run_parameters = dict(parameters)
        run_parameters["output_dir"] = str(case_directory)

        default_stage = {
            "fast": "Schnellscan",
            "standard": "Standard",
            "fine": "Fein",
        }.get(mode, mode)
        stage_name = stage_label or default_stage
        self.log.emit(
            f"[{case_index}/{max(1, case_total)}] {stage_name}: {speed_kmh:g} km/h"
        )

        # Erst vorhandene RST prüfen. Dadurch werden bereits berechnete Fälle
        # unabhängig von alten JSON-/APDL-Zeitstempeln zuverlässig wiederverwendet.
        expected_apdl = BridgeToolController._expected_apdl_path(parameters)
        timestep_source_apdls: list[Path] = [expected_apdl]
        existing_request = create_request_from_gui_parameters(
            run_parameters,
            expected_apdl,
            executable=CONFIG.mapdl_executable,
            number_of_processors=_processor_count(parameters),
        )
        existing_status = inspect_existing_result(
            request=existing_request,
            expected_result_sets=None,
            require_fresh_result=False,
        )
        reuse_allowed = (
            existing_status.is_complete
            and BridgeToolController._apdl_settings_compatible(
                expected_apdl,
                parameters,
            )
        )

        # Δt-Konvergenz braucht für jeden Punkt exakt den angeforderten
        # Zeitschritt. Die normale Wiederverwendung darf keinen feineren RST
        # stillschweigend als Ersatz für einen gröberen Konvergenzpunkt nehmen.
        dt_convergence = bool(
            series_dt_convergence
            or parameters.get("dt_convergence_mode", False)
            or str(parameters.get("time_step_mode", "")).strip().lower() == "convergence"
        )
        if reuse_allowed and dt_convergence:
            requested_dt = BridgeToolController._requested_effective_dt(parameters)
            try:
                stored_meta = BridgeToolController._legacy_result_metadata(
                    expected_apdl, parameters
                )
                stored_dt = float(stored_meta.get("dt_s"))
            except (TypeError, ValueError, OSError):
                stored_dt = None
            if (
                requested_dt is not None
                and stored_dt is not None
                and stored_dt > 0
                and not math.isclose(
                    float(stored_dt), float(requested_dt),
                    rel_tol=1e-6, abs_tol=1e-10,
                )
            ):
                reuse_allowed = False
                self.log.emit(
                    "Δt-Konvergenz: vorhandenes Ergebnis besitzt "
                    f"Δt={stored_dt:.9g} s, angefordert sind "
                    f"Δt={requested_dt:.9g} s; dieser Punkt wird neu berechnet."
                )

        if existing_status.is_complete and not reuse_allowed:
            self.log.emit(
                "Vorhandenes Ergebnis passt nicht zur aktuellen "
                "Zeit-/Ergebnisauswahl und wird neu berechnet."
            )

        if not reuse_allowed:
            for legacy in legacy_directories(parameters):
                if legacy == case_directory:
                    continue
                legacy_parameters = dict(parameters, output_dir=str(legacy))
                # Die Soll-Satzanzahl muss aus den Metadaten DES LEGACY-FALLS
                # stammen. Ein APDL-Pfad aus dem neuen Zielordner könnte fehlen
                # und würde die Vollständigkeitsprüfung unnötig schwächen.
                legacy_apdl = legacy / expected_apdl.name
                if not legacy_apdl.is_file():
                    candidates = sorted(legacy.glob("run_*_transient.apdl"))
                    if not candidates:
                        candidates = sorted(legacy.glob("run_*_static.apdl"))
                    if candidates:
                        legacy_apdl = candidates[0]
                timestep_source_apdls.append(legacy_apdl)
                legacy_request = create_request_from_gui_parameters(
                    legacy_parameters,
                    legacy_apdl,
                    executable=CONFIG.mapdl_executable,
                    number_of_processors=_processor_count(parameters),
                )
                legacy_status = inspect_existing_result(
                    request=legacy_request,
                    expected_result_sets=None,
                    require_fresh_result=False,
                )
                legacy_compatible = (
                    legacy_status.is_complete
                    and BridgeToolController._apdl_settings_compatible(
                        legacy_apdl,
                        parameters,
                    )
                )
                if legacy_compatible and dt_convergence:
                    requested_dt = BridgeToolController._requested_effective_dt(parameters)
                    try:
                        legacy_meta = BridgeToolController._legacy_result_metadata(
                            legacy_apdl, parameters
                        )
                        legacy_dt = float(legacy_meta.get("dt_s"))
                    except (TypeError, ValueError, OSError):
                        legacy_dt = None
                    if (
                        requested_dt is not None
                        and legacy_dt is not None
                        and legacy_dt > 0
                        and not math.isclose(
                            float(legacy_dt), float(requested_dt),
                            rel_tol=1e-6, abs_tol=1e-10,
                        )
                    ):
                        legacy_compatible = False

                if legacy_compatible:
                    existing_status = legacy_status
                    reuse_allowed = True
                    run_parameters["output_dir"] = str(legacy)
                    break

        integrity_verified = False
        verified_expected_sets: int | None = None
        verified_actual_sets: int | None = None

        if existing_status.is_complete and reuse_allowed:
            result_file = Path(existing_status.result_file)
            integrity_verified = True
            verified_expected_sets = existing_status.expected_sets
            verified_actual_sets = existing_status.actual_sets
            actual = existing_status.actual_sets
            expected = existing_status.expected_sets
            if actual is not None and expected is not None:
                self.log.emit(
                    f"RST-Vollständigkeitsprüfung: {actual}/{expected} Ergebnissätze ✓; "
                    "MAPDL wird übersprungen."
                )
            else:
                self.log.emit(
                    "RST-Vollständigkeitsprüfung bestanden; MAPDL wird übersprungen."
                )
        else:
            if existing_status.state in (
                "incomplete", "corrupt", "outdated", "unverified"
            ):
                self.log.emit(
                    "Vorhandenes Ergebnis wird nicht wiederverwendet: "
                    f"{existing_status.message}"
                )
                self.log.emit(
                    f"{stage_name} {speed_kmh:g} km/h wird vollständig neu berechnet."
                )

            # Muss wegen fehlender Ergebnisarten o. Ä. neu gerechnet werden,
            # darf eine bereits vorhandene feinere Zeitauflösung nicht verloren
            # gehen. Das verhindert z. B. 1798 Sets -> 1222 Sets nur weil RSOL
            # nachträglich ergänzt werden soll.
            if dt_convergence:
                # Jeder Konvergenzpunkt muss mit seinem eigenen Δt gelöst
                # werden; ein vorhandener feinerer RST darf den Punkt nicht
                # automatisch verfeinern.
                preserved_parameters = dict(parameters)
                existing_fine_dt = None
                requested_dt = BridgeToolController._requested_effective_dt(
                    preserved_parameters
                )
            else:
                preserved_parameters, existing_fine_dt, requested_dt = (
                    BridgeToolController._preserve_existing_finer_timestep(
                        parameters, timestep_source_apdls
                    )
                )
            if existing_fine_dt is not None:
                old_effective = requested_dt
                new_effective = BridgeToolController._requested_effective_dt(
                    preserved_parameters
                )
                if (
                    new_effective is not None
                    and old_effective is not None
                    and new_effective < old_effective * (1.0 - 1e-9)
                ):
                    self.log.emit(
                        "Feinere vorhandene Zeitauflösung wird bei der "
                        f"Neuberechnung beibehalten: Δt={new_effective:.6g} s "
                        f"statt {old_effective:.6g} s."
                    )
                elif old_effective is None:
                    self.log.emit(
                        "Vorhandene Zeitauflösung wird bei der Neuberechnung "
                        f"konservativ beibehalten: Δt≤{existing_fine_dt:.6g} s."
                    )
            parameters = preserved_parameters
            for key in ("time_step_mode", "spatial_substeps", "max_dt_s", "manual_dt_s"):
                if key in parameters:
                    run_parameters[key] = parameters[key]

            case_directory = BridgeToolController._create_case_directory(parameters)
            run_parameters["output_dir"] = str(case_directory)
            generation_parameters = dict(parameters)
            generation_parameters["output_dir"] = str(case_directory)
            generation_parameters.setdefault(
                "mapdl_number_of_processors",
                _processor_count(parameters),
            )
            if not generation_parameters.get("mapdl_executable"):
                generation_parameters["mapdl_executable"] = str(
                    CONFIG.mapdl_executable
                )
            generation = generate_from_gui_parameters(generation_parameters)
            generated_apdl = Path(generation.generated_apdl)
            expected_sets = int(generation.time_steps)

            def case_progress(message: str, progress: int | None) -> None:
                # Der Hauptbalken zeigt während MAPDL immer den tatsächlichen
                # Fortschritt des AKTUELLEN Lastfalls. Der Serienkontext bleibt
                # im Status erhalten, wird aber nicht in den Solver-Prozentwert
                # hineingerechnet.
                local = 0 if progress is None else max(0, min(100, int(progress)))
                self.progress.emit(
                    (
                        f"{stage_name} {speed_kmh:g} km/h "
                        f"· Fall {case_index}/{max(1, case_total)} · {message}"
                    ),
                    local,
                )

            run_result = run_from_gui_parameters(
                run_parameters,
                generated_apdl=generated_apdl,
                number_of_processors=_processor_count(parameters),
                progress_callback=case_progress,
                log_callback=self.log.emit,
                expected_result_sets=expected_sets,
            )
            result_file = Path(run_result.result_file)
            # run_from_gui_parameters liefert nur nach erfolgreicher, strenger
            # inspect_existing_result()-Prüfung zurück. Damit darf dieser Fall
            # später an der sicheren Endbereinigung teilnehmen.
            integrity_verified = True
            verified_expected_sets = expected_sets
            verified_actual_sets = expected_sets

        read_parameters = dict(run_parameters)
        read_parameters["scan_peak_only"] = bool(peak_only)
        read_parameters["require_history_csv"] = not dt_convergence
        read_parameters["scan_include_reaction"] = bool(
            peak_only
            and "reaction" in {
                str(value).strip().lower()
                for value in parameters.get("selected_results", [])
            }
        )
        def result_progress(message: str, progress: int | None) -> None:
            # Bei vollständigen expliziten Lastfällen DPF unabhängig vom
            # Profil sichtbar machen. Welche Ergebnisgruppen gelesen werden,
            # bestimmt selected_results des aktiven Profils.
            local = 0 if progress is None else max(0, min(100, int(progress)))
            overall = int(
                ((case_index - 1) + local / 100.0)
                / max(1, case_total)
                * 100
            )
            self.progress.emit(
                f"{stage_name} {speed_kmh:g} km/h · DPF: {message}",
                overall,
            )

        # Die Ergebnisauswahl des aktiven Profils entscheidet allein, ob
        # RSOL/ESOL/SMISC nachbearbeitet werden. Der Profilname selbst darf
        # keine SMISC-Auswertung erzwingen. Bei peak_only werden wie bisher nur
        # Uz/Az-Peaks gelesen.
        summary = read_cached_or_from_gui_parameters(
            read_parameters,
            rst_file=result_file,
            progress_callback=(result_progress if not peak_only else None),
            include_stress=(not peak_only),
            # Die RST-Datei trägt bei der Δt-Reihe immer denselben Namen und
            # wird von Punkt zu Punkt überschrieben. Deshalb darf hier niemals
            # die Summary des vorherigen Δt-Punkts wiederverwendet werden.
            force_refresh=bool(dt_convergence),
        )

        try:
            self._peak_values(summary)
            if needs_acceleration(read_parameters) and finite_value(summary.maximum_acceleration_m_s2) is None:
                raise ResultReaderError("Az fehlt in der Ergebniszusammenfassung.")
        except ResultReaderError as exc:
            if dt_convergence:
                # The Δt series already forced a fresh read: do not repeat it.
                raise ResultReaderError(f"{stage_name}, {speed_kmh:g} km/h: {exc}") from exc
            self.log.emit(f"{stage_name}, {speed_kmh:g} km/h: {exc} Vorhandene RST wird erneut gelesen (kein MAPDL-Lauf).")
            summary = read_cached_or_from_gui_parameters(
                read_parameters, rst_file=result_file,
                progress_callback=(result_progress if not peak_only else None),
                include_stress=(not peak_only), force_refresh=True,
            )
            try:
                self._peak_values(summary)
                if needs_acceleration(read_parameters) and finite_value(summary.maximum_acceleration_m_s2) is None:
                    raise ResultReaderError("Az fehlt nach erneuter RST-Auswertung.")
            except ResultReaderError as retry_error:
                raise ResultReaderError(f"{stage_name}, {speed_kmh:g} km/h: {retry_error}") from retry_error

        dt_history_xlsx = None
        archived_uz_control_value = None
        archived_uz_control_node = None
        archived_uz_control_set = None
        archived_uz_control_time = None
        archived_control_value = None
        archived_control_node = None
        archived_control_set = None
        archived_control_time = None
        if dt_convergence:
            acceleration_source = str(getattr(summary, "acceleration_source", "") or "")
            if acceleration_source and acceleration_source != "DPF acceleration":
                self.log.emit(
                    "WARNUNG: Az stammt nicht direkt aus der RST, sondern aus: "
                    f"{acceleration_source}. Eine numerische zweite Ableitung kann "
                    "deutlich Δt-empfindlicher sein."
                )
            try:
                requested_raw = parameters.get("manual_dt_s")
                if requested_raw is None and isinstance(settings_override, dict):
                    requested_raw = settings_override.get("manual_dt_s")
                if requested_raw is None:
                    requested_raw = BridgeToolController._requested_effective_dt(parameters)
                requested_dt = float(requested_raw)
                archived = record_dt_convergence_result(
                    case_directory=Path(result_file).parent,
                    parameters=parameters,
                    summary=summary,
                    requested_dt_s=requested_dt,
                )
                dt_history_xlsx = archived.get("xlsx")
                archived_uz_control_value = archived.get("uz_control_mm")
                archived_uz_control_node = archived.get("uz_control_node_id")
                archived_uz_control_set = archived.get("uz_control_result_set")
                archived_uz_control_time = archived.get("uz_control_time_s")
                archived_control_value = archived.get("az_control_m_s2")
                archived_control_node = archived.get("az_control_node_id")
                archived_control_set = archived.get("az_control_result_set")
                archived_control_time = archived.get("az_control_time_s")
                if not dt_history_xlsx or not Path(dt_history_xlsx).is_file():
                    raise RuntimeError("Δt-Konvergenz-Excel wurde nach dem Speichern nicht gefunden.")
                self.log.emit(
                    "Δt-Konvergenz gespeichert: "
                    f"Δt_req={archived['requested_dt_s']:.9g} s · "
                    f"Δt_eff={archived['effective_dt_s']:.9g} s · "
                    f"{dt_history_xlsx}"
                )
            except Exception as exc:
                self.log.emit(
                    f"FEHLER: Δt-Konvergenz-Excel konnte nicht aktualisiert werden: {exc}"
                )
                # Eine Konvergenzserie ohne persistente Historie darf nicht
                # still weiterlaufen, weil sonst die bereits berechneten
                # Δt-Punkte nach Überschreiben der RST verloren wären.
                raise

        # Während der automatischen Serie wird absichtlich NICHT aufgeräumt.
        # OUT/DB/Fehlerdateien bleiben bis zur abschließenden manuellen Reinigung
        # für die Diagnose erhalten.
        displacement_z, displacement_total, acceleration = self._peak_values(summary)
        return {
            "stage": stage_name,
            "search_step_name": stage_name,
            "mode": mode,
            "speed_kmh": float(speed_kmh),
            "displacement_mm": displacement_z,  # Kompatibilitätsalias = Uz
            "displacement_z_mm": displacement_z,
            "displacement_total_mm": displacement_total,
            "displacement_control_mm": (
                abs(float(archived_uz_control_value))
                if dt_convergence and archived_uz_control_value is not None
                else (
                    abs(float(summary.maximum_displacement_control_mm))
                    if getattr(summary, "maximum_displacement_control_mm", None) is not None
                    else None
                )
            ),
            "uz_control_node_id": (
                archived_uz_control_node if dt_convergence and archived_uz_control_node is not None
                else getattr(summary, "uz_control_node_id", None)
            ),
            "uz_control_result_set": (
                archived_uz_control_set if dt_convergence and archived_uz_control_set is not None
                else getattr(summary, "uz_control_result_set", None)
            ),
            "uz_control_time_s": (
                archived_uz_control_time if dt_convergence and archived_uz_control_time is not None
                else getattr(summary, "uz_control_time_s", None)
            ),
            "acceleration_m_s2": acceleration,
            "acceleration_source": summary.acceleration_source,
            "acceleration_control_m_s2": (
                abs(float(archived_control_value))
                if dt_convergence and archived_control_value is not None
                else (
                    abs(float(summary.maximum_acceleration_control_m_s2))
                    if getattr(summary, "maximum_acceleration_control_m_s2", None) is not None
                    else None
                )
            ),
            "az_control_node_id": (
                archived_control_node if dt_convergence and archived_control_node is not None
                else getattr(summary, "az_control_node_id", None)
            ),
            "az_control_result_set": (
                archived_control_set if dt_convergence and archived_control_set is not None
                else getattr(summary, "az_control_result_set", None)
            ),
            "az_control_time_s": (
                archived_control_time if dt_convergence and archived_control_time is not None
                else getattr(summary, "az_control_time_s", None)
            ),
            "reaction_force_kN": (
                abs(reaction_value)
                if (reaction_value := finite_value(getattr(summary, "maximum_reaction_force_kN", None))) is not None
                else None
            ),
            "selected_results": list(parameters.get("selected_results", [])),
            "rst_file": str(result_file),
            "integrity_verified": bool(integrity_verified),
            "expected_result_sets": verified_expected_sets,
            "actual_result_sets": verified_actual_sets,
            "requested_dt_s": (
                float(parameters.get("manual_dt_s")) if dt_convergence else None
            ),
            "dt_history_xlsx": dt_history_xlsx,
        }

    def _forward_master_progress(self, message, progress):
        self.log.emit(message)

    def _adaptive_standard_search(
        self,
        *,
        seed_row: dict,
        metric_key: str,
        metric_label: str,
        standard_cache: dict[float, dict],
    ):
        from models.speed_search import adaptive_peak_search

        def evaluate(speed: float) -> dict:
            key = float(speed)
            if key in standard_cache:
                self.log.emit(
                    f"Standard adaptiv {metric_label}: {key:g} km/h bereits vorhanden."
                )
                return standard_cache[key]
            row = self._run_case(
                key,
                "standard",
                stage_label=f"Standard adaptiv {self.adaptive_step:g} km/h ({metric_label})",
                peak_only=True,
            )
            standard_cache[key] = row
            return row

        self.log.emit(
            f"Adaptive Standard-Suche {metric_label}: Start bei "
            f"{float(seed_row['speed_kmh']):g} km/h, "
            f"Schritt {self.adaptive_step:g} km/h."
        )
        result = adaptive_peak_search(
            seed_row,
            metric_key=metric_key,
            evaluate=evaluate,
            minimum_speed_kmh=self.min_speed,
            maximum_speed_kmh=self.max_speed,
            step_kmh=self.adaptive_step,
        )
        self.log.emit(
            f"Adaptive Standard-Suche {metric_label} abgeschlossen: "
            f"Peak {result.peak_speed_kmh:g} km/h; "
            f"vollständig geprüft/berechnet "
            f"{', '.join(f'{v:g}' for v in result.evaluated_speeds)} km/h."
        )
        return result

    def _full_postprocess_fine_case(
        self,
        row: dict,
        case_index: int,
        case_total: int,
    ) -> ResultSummary:
        """Vollständige DPF-Auswertung erst NACH allen Fein-MAPDL-Läufen.

        Dadurch kann ein langsamer SMISC-/Spannungs-Postprozess niemals den
        nächsten maßgebenden Fein-Lastfall blockieren. Bereits vollständig
        ausgewertete Fälle werden über die vorhandene Summary sofort geladen.
        """
        speed_kmh = float(row["speed_kmh"])
        rst_file = Path(str(row["rst_file"])).resolve()
        parameters = _parameters_for_profile(self.parameters, "fine")
        parameters.update({
            "speed_kmh": speed_kmh,
            "calculation_mode": "fine",
            "calculation_mode_name": "Fein (benutzerdefiniert)",
            "displacement_mode": "Z",
            "output_dir": str(rst_file.parent),
            "scan_peak_only": False,
        })

        self.log.emit(
            f"[{case_index}/{max(1, case_total)}] Vollständige Fein-Auswertung: "
            f"{speed_kmh:g} km/h"
        )

        def progress(message: str, value: int | None) -> None:
            local = 0 if value is None else max(0, min(100, int(value)))
            overall = int(
                ((case_index - 1) + local / 100.0)
                / max(1, case_total)
                * 100
            )
            self.progress.emit(
                f"Fein-Nachbearbeitung {speed_kmh:g} km/h · {message}",
                overall,
            )

        summary = read_cached_or_from_gui_parameters(
            parameters,
            rst_file=rst_file,
            progress_callback=progress,
            include_stress=True,
            force_refresh=False,
        )
        self.log.emit(
            f"Vollständige Fein-Auswertung {speed_kmh:g} km/h abgeschlossen."
        )
        return summary

    def _governing_rows(self, rows: list[dict]) -> dict[str, dict]:
        """Ermittelt die für die nächste Suchstufe maßgebenden Lastfälle.

        Transient: Uz und Az, zusätzlich Reaktionskraft wenn ausgewählt.
        Statisch: Uz und – wenn ausgewählt – Reaktionskraft. Eine statische
        Beschleunigung ist physikalisch nicht definiert und wird nie als
        Suchziel verwendet.
        """
        if not rows:
            raise RuntimeError(
                "Keine Ergebnisse für die Geschwindigkeitsbewertung vorhanden."
            )

        governing: dict[str, dict] = {
            "displacement": max(
                rows,
                key=lambda row: abs(required_metric(row, "displacement_z_mm")),
            )
        }

        analysis_type = str(
            self.parameters.get("analysis_type", "transient")
        ).strip().lower()
        selected = {
            str(value).strip().lower()
            for row in rows
            for value in row.get("selected_results", [])
        }

        if analysis_type != "static":
            governing["acceleration"] = max(
                rows,
                key=lambda row: abs(required_metric(row, "acceleration_m_s2")),
            )

        if "reaction" in selected and any(
            finite_value(row.get("reaction_force_kN")) is not None for row in rows
        ):
            governing["reaction"] = max(
                (row for row in rows if finite_value(row.get("reaction_force_kN")) is not None),
                key=lambda row: abs(required_metric(row, "reaction_force_kN")),
            )

        return governing

    def _run_adaptive_configurable_step(
        self,
        *,
        step_index: int,
        step: dict,
        previous_rows: list[dict],
        latest_by_speed: dict[float, dict],
    ) -> tuple[list[dict], dict, dict]:
        """Adaptive Nachbarsuche für feine Suchschritte (typisch 1 km/h).

        Im Gegensatz zur vollständigen Abtastung des gesamten Suchfensters
        startet jede Zielgröße am maßgebenden Punkt des vorherigen Schritts.
        Links und rechts wird nur so lange weitergerechnet, wie die Antwort
        zunimmt. Der erste Abfall beendet die jeweilige Richtung. Das
        Suchfenster bleibt lediglich die maximale zulässige Grenze.
        """
        from models.speed_search import adaptive_peak_search

        if not previous_rows:
            raise RuntimeError(
                f"{step.get('name', f'Schritt {step_index}')}: "
                "vorheriger Schritt enthält keine Ergebnisse."
            )

        name = str(step.get("name") or f"Schritt {step_index}")
        raw_delta = finite_value(step.get("speed_step_kmh", 1.0))
        if raw_delta is None or raw_delta <= 0:
            raise ValueError(f"{name}: Δv fehlt oder ist ungültig.")
        delta_v = max(0.01, raw_delta)
        raw_width = finite_value(step.get("half_width_kmh", delta_v))
        if raw_width is None or raw_width <= 0:
            raise ValueError(f"{name}: Suchfenster fehlt oder ist ungültig.")
        half_width = max(delta_v, raw_width)
        previous_governing = self._governing_rows(previous_rows)
        cache: dict[float, dict] = {}
        searches: dict[str, object] = {}

        def evaluate(speed: float) -> dict:
            key = round(float(speed), 9)
            if key in cache:
                self.log.emit(f"{name}: {key:g} km/h bereits vorhanden.")
                return cache[key]
            row = self._run_case(
                key,
                "fine",  # compatibility token; step settings are authoritative
                len(cache) + 1,
                1,
                stage_label=f"{name} adaptiv",
                peak_only=True,
                settings_override=step,
            )
            row["search_step_index"] = step_index
            row["search_step_name"] = name
            cache[key] = row
            latest_by_speed[key] = row
            return row

        metrics = (
            ("displacement", "displacement_z_mm", "Uz"),
            ("acceleration", "acceleration_m_s2", "Az"),
            ("reaction", "reaction_force_kN", "R"),
        )

        self.log.emit("")
        self.log.emit(
            f"--- {name}: adaptive Nachbarsuche, Δv={delta_v:g} km/h ---"
        )
        self.log.emit(
            f"Suchfenster: maximal ±{half_width:g} km/h; "
            "pro Richtung Stopp beim ersten Abfall."
        )

        for metric_name, metric_key, label in metrics:
            seed_old = previous_governing.get(metric_name)
            if not isinstance(seed_old, dict):
                continue
            centre = float(seed_old["speed_kmh"])
            seed = evaluate(centre)
            if finite_value(seed.get(metric_key)) is None:
                if metric_name != "reaction":
                    required_metric(seed, metric_key)
                self.log.emit(f"WARNUNG: {label} bei {centre:g} km/h nicht verfügbar; optionale Suche entfällt.")
                continue
            low = max(self.min_speed, centre - half_width)
            high = min(self.max_speed, centre + half_width)
            self.log.emit(
                f"Adaptive {label}-Suche: Start {centre:g} km/h, "
                f"Grenzen {low:g}…{high:g} km/h."
            )
            result = adaptive_peak_search(
                seed,
                metric_key=metric_key,
                evaluate=evaluate,
                minimum_speed_kmh=low,
                maximum_speed_kmh=high,
                step_kmh=delta_v,
                allow_missing=(metric_name == "reaction"),
            )
            if result.missing_speeds_kmh:
                self.log.emit(
                    f"WARNUNG: {label}-Suche unvollständig; fehlende Werte bei "
                    + ", ".join(f"{v:g}" for v in result.missing_speeds_kmh)
                    + " km/h. Peak nur unter vorhandenen Werten; keine Nullwerte eingesetzt."
                )
            searches[metric_name] = result
            self.log.emit(
                f"Adaptive {label}-Suche abgeschlossen: Peak "
                f"{result.peak_speed_kmh:g} km/h; geprüft "
                + ", ".join(f"{v:g}" for v in result.evaluated_speeds)
                + " km/h."
            )

        rows = [cache[key] for key in sorted(cache)]
        if not rows:
            raise RuntimeError(f"{name}: adaptive Suche lieferte keine Ergebnisse.")
        governing = self._governing_rows(rows)
        return rows, governing, searches

    def _run_configurable_search(self, steps: list[dict]) -> None:
        """Runs a user-defined multi-step speed search.

        Each step has its own Δv, search window, time-integration settings and
        OUTRES selection.  Result folders are speed-based and independent of
        the step; later/finer settings therefore upgrade the same Lastfall.
        """
        if not steps:
            raise ValueError("Die Zugmodellanalyse enthält keine Suchschritte.")

        latest_by_speed: dict[float, dict] = {}
        step_results: list[dict] = []
        previous_rows: list[dict] = []

        for step_index, raw_step in enumerate(steps, start=1):
            step = dict(raw_step)
            step["name"] = str(step.get("name") or f"Schritt {step_index}")
            delta_v = max(0.01, float(step.get("speed_step_kmh", 1.0)))

            # Ab Schritt 2 wird wieder die adaptive Nachbarsuche genutzt.
            # Das Suchfenster ist nur die maximale Grenze; es wird NICHT
            # vollständig abgetastet. Dadurch funktionieren sowohl Schritt 2
            # (z. B. 6 km/h) als auch feinere Schritte als lokale Peak-Suche.
            adaptive_step = step_index > 1
            searches: dict[str, object] = {}

            if adaptive_step:
                rows, governing, searches = self._run_adaptive_configurable_step(
                    step_index=step_index,
                    step=step,
                    previous_rows=previous_rows,
                    latest_by_speed=latest_by_speed,
                )
                speeds = [float(row["speed_kmh"]) for row in rows]
            else:
                if step_index == 1:
                    speeds = self._speed_grid(self.min_speed, self.max_speed, delta_v)
                else:
                    if not previous_rows:
                        raise RuntimeError(
                            f"{step['name']}: vorheriger Schritt enthält keine Ergebnisse."
                        )
                    previous_governing = self._governing_rows(previous_rows)
                    centres = {
                        float(row["speed_kmh"])
                        for row in previous_governing.values()
                    }
                    half_width = max(0.01, float(step.get("half_width_kmh", delta_v)))
                    speed_set: set[float] = set()
                    for centre in centres:
                        start_speed = max(self.min_speed, centre - half_width)
                        end_speed = min(self.max_speed, centre + half_width)
                        speed_set.update(
                            self._speed_grid(start_speed, end_speed, delta_v)
                        )
                        speed_set.add(round(centre, 9))
                    speeds = sorted(speed_set)

                self.log.emit("")
                self.log.emit(
                    f"--- {step['name']}: {len(speeds)} Geschwindigkeit(en), "
                    f"Δv={delta_v:g} km/h ---"
                )
                if step_index > 1:
                    self.log.emit(
                        f"Suchfenster: ±{float(step.get('half_width_kmh', delta_v)):g} km/h "
                        "um die maßgebenden Antworten des vorherigen Schritts."
                    )

                rows = []
                for case_index, speed in enumerate(speeds, start=1):
                    row = self._run_case(
                        speed,
                        "fine",  # compatibility token only; explicit step settings decide
                        case_index,
                        len(speeds),
                        stage_label=step["name"],
                        peak_only=True,
                        settings_override=step,
                    )
                    row["search_step_index"] = step_index
                    row["search_step_name"] = step["name"]
                    rows.append(row)
                    latest_by_speed[float(speed)] = row

                governing = self._governing_rows(rows)

            governing_text = " · ".join(
                f"{label} {float(governing[key]['speed_kmh']):g} km/h"
                for key, label in (
                    ("displacement", "Uz-Peak"),
                    ("acceleration", "Az-Peak"),
                    ("reaction", "R-Peak"),
                )
                if key in governing
            )
            self.log.emit(
                f"{step['name']} abgeschlossen: {governing_text}."
            )
            step_results.append({
                "name": step["name"],
                "speed_step_kmh": delta_v,
                "half_width_kmh": step.get("half_width_kmh"),
                "adaptive": adaptive_step,
                "speeds": sorted(float(v) for v in speeds),
                "governing": governing,
                "displacement_peak": governing.get("displacement"),
                "acceleration_peak": governing.get("acceleration"),
                "reaction_peak": governing.get("reaction"),
                "adaptive_searches": searches,
                "settings": step,
            })
            previous_rows = rows

        # Fully postprocess the final governing velocities according to the
        # result selection of the last step. MAPDL is normally skipped here;
        # this only completes DPF/CSV/JSON output.
        final_step = dict(steps[-1])
        final_governing = self._governing_rows(previous_rows)
        final_speeds = sorted({
            float(row["speed_kmh"])
            for row in final_governing.values()
        })
        final_rows: list[dict] = []
        for case_index, speed in enumerate(final_speeds, start=1):
            row = self._run_case(
                speed,
                "fine",
                case_index,
                len(final_speeds),
                stage_label=f"Endauswertung · {final_step.get('name', 'letzter Schritt')}",
                peak_only=False,
                settings_override=final_step,
            )
            row["search_step_index"] = len(steps)
            row["search_step_name"] = str(final_step.get("name", f"Schritt {len(steps)}"))
            final_rows.append(row)
            latest_by_speed[float(speed)] = row

        final_governing = self._governing_rows(final_rows)
        final_displacement_peak = final_governing["displacement"]
        final_acceleration_peak = final_governing.get("acceleration")
        final_reaction_peak = final_governing.get("reaction")
        all_rows = [latest_by_speed[key] for key in sorted(latest_by_speed)]

        master = {}
        if not bool(self.parameters.get("_defer_master_refresh", False)):
            master = _refresh_master(
                self.parameters["output_dir"],
                self._forward_master_progress,
                read_missing=False,
                export_xlsx=True,
            ) or {}

        train = str(self.parameters.get("train", "HSLM-A"))
        speed_report_xlsx = None
        try:
            report_root = analysis_root(self.parameters["output_dir"]) / train
            report_root.mkdir(parents=True, exist_ok=True)
            report_file = report_root / f"{train}_Geschwindigkeitsauswertung.xlsx"
            speed_report_xlsx = str(export_hslm_speed_report(
                train=train,
                rows=all_rows,
                output_file=report_file,
                track=str(self.parameters.get("track", "track1")),
                fine_speeds=final_speeds,
            ))
            self.log.emit(f"Excel-Geschwindigkeitsauswertung gespeichert: {speed_report_xlsx}")
        except Exception as exc:
            self.log.emit(
                "WARNUNG: Excel-Geschwindigkeitsauswertung konnte nicht erzeugt werden: "
                f"{exc}"
            )

        cleanup = self._cleanup_completed_auto_series(all_rows)
        display_row = next(
            (row for row in final_rows if float(row["speed_kmh"]) == float(final_displacement_peak["speed_kmh"])),
            final_rows[0],
        )
        self.finished.emit({
            "train": train,
            "track": self.parameters.get("track"),
            "analysis_workflow": "search",
            "search_steps": step_results,
            "final_speeds": final_speeds,
            "fine_speeds": final_speeds,  # compatibility alias
            "recommended_fine_speed_kmh": final_displacement_peak["speed_kmh"],
            "displacement_peak": final_displacement_peak,
            "acceleration_peak": final_acceleration_peak,
            "reaction_peak": final_reaction_peak,
            "analysis_type": self.parameters.get("analysis_type", "transient"),
            "display_rst": display_row["rst_file"],
            "master_csv": master.get("csv_path"),
            "master_xlsx": master.get("xlsx_path"),
            "speed_report_xlsx": speed_report_xlsx,
            "cleanup": cleanup,
            "rows": all_rows,
            "scan_mode": "configurable",
        })

    def _cleanup_completed_auto_series(self, rows: list[dict]) -> dict:
        """Bereinigt alle in dieser Serie erfolgreich gelesenen Lastfälle.

        Wichtig: Die Methode wird erst ganz am Ende der vollständigen
        Schnellscan -> Standard -> adaptiv 1 km/h -> Fein-Kette aufgerufen.
        Wird BridgeTool vorher abgebrochen oder tritt ein Fehler auf, findet
        keinerlei automatische Bereinigung statt.
        """
        enabled = bool(
            self.parameters.get(
                "auto_cleanup_after_auto_scan",
                getattr(CONFIG, "auto_cleanup_after_auto_scan", True),
            )
        )
        if not enabled:
            self.log.emit(
                "Abschließende Dateibereinigung der automatischen Serie ist deaktiviert."
            )
            return {
                "enabled": False,
                "directories": 0,
                "deleted": 0,
                "failed": 0,
            }

        # Ein Ordner kann durch Schnellscan/Standard-Cache mehrfach in rows
        # auftauchen. Pro Haupt-RST nur einmal bereinigen.
        cases: dict[str, tuple[Path, Path]] = {}
        skipped_unverified = 0
        for row in rows:
            # Parallel-/DMP-Dateien werden nur dann gelöscht, wenn genau dieser
            # Hauptfall zuvor die strenge Satz-/DPF-/Zeit-/Größenprüfung bestanden
            # hat. Ein lediglich vorhandener oder lesbarer RST reicht NICHT.
            if not bool(row.get("integrity_verified", False)):
                skipped_unverified += 1
                continue
            expected_sets = row.get("expected_result_sets")
            actual_sets = row.get("actual_result_sets")
            if (
                expected_sets is None
                or actual_sets is None
                or int(expected_sets) != int(actual_sets)
            ):
                skipped_unverified += 1
                continue

            rst_text = str(row.get("rst_file", "")).strip()
            if not rst_text:
                continue
            rst_file = Path(rst_text).resolve()
            if not rst_file.is_file() or rst_file.stat().st_size <= 0:
                continue
            # *_0.rst / *_1.rst niemals als Haupt-RST akzeptieren.
            if re.search(r"_\d+$", rst_file.stem.lower()):
                continue
            cases[str(rst_file.parent).lower()] = (rst_file.parent, rst_file)

        total_deleted = 0
        total_failed = 0
        cleaned_directories = 0
        failed_names: list[str] = []

        self.log.emit(
            "Automatische Geschwindigkeitsanalyse vollständig abgeschlossen; "
            "sichere Endbereinigung wird gestartet."
        )

        for case_directory, main_rst in cases.values():
            deleted, failed = _cleanup_completed_auto_case_directory(
                case_directory,
                main_rst,
            )
            cleaned_directories += 1
            total_deleted += len(deleted)
            total_failed += len(failed)
            failed_names.extend(failed)

        self.log.emit(
            "Endbereinigung abgeschlossen: "
            f"{total_deleted} temporäre/Parallel-Datei(en) in "
            f"{cleaned_directories} Lastfallordner(n) gelöscht."
        )
        if skipped_unverified:
            self.log.emit(
                f"Sicherheitsprüfung: {skipped_unverified} nicht eindeutig "
                "verifizierte(n) Lastfall/Lastfälle wurden NICHT bereinigt."
            )
        if total_failed:
            self.log.emit(
                "WARNUNG: "
                f"{total_failed} Datei(en) konnten bei der Endbereinigung "
                "nicht gelöscht werden. Die Rechenergebnisse bleiben gültig."
            )

        return {
            "enabled": True,
            "directories": cleaned_directories,
            "deleted": total_deleted,
            "failed": total_failed,
            "failed_files": failed_names,
            "skipped_unverified": skipped_unverified,
        }

    @Slot()
    def run(self) -> None:
        try:
            os.environ["MAPDL_EXECUTABLE"] = str(CONFIG.mapdl_executable)

            search_steps = self.parameters.get("search_steps")
            if (
                str(self.parameters.get("analysis_workflow", "")).lower() == "search"
                and isinstance(search_steps, list)
                and search_steps
            ):
                self._run_configurable_search([dict(step) for step in search_steps])
                return

            # Fester Bereich: jede vom Nutzer definierte Geschwindigkeit wird
            # als vollständiger Fein-Lastfall gerechnet. Anders als bei der
            # adaptiven Suche findet hier keine Peak-Verfeinerung statt.
            if str(self.parameters.get("speed_scan_mode", "adaptive")).lower() == "fixed":
                fixed_step = max(
                    0.01,
                    float(self.parameters.get("speed_step_kmh", self.standard_step)),
                )
                speeds = self._speed_grid(
                    self.min_speed,
                    self.max_speed,
                    fixed_step,
                )
                rows: list[dict] = []
                active_mode = MODE_CODES[
                    mode_name(self.parameters.get("calculation_mode", "fine"))
                ]
                for index, speed in enumerate(speeds, start=1):
                    rows.append(
                        self._run_case(
                            speed,
                            active_mode,
                            index,
                            len(speeds),
                            stage_label=(
                                f"Fester Scan Δv={fixed_step:g} km/h · "
                                f"{_mode_display_name(active_mode)}"
                            ),
                            peak_only=False,
                        )
                    )

                displacement_peak = max(
                    rows, key=lambda row: row["displacement_z_mm"]
                )
                acceleration_peak = max(
                    rows, key=lambda row: row["acceleration_m_s2"]
                )
                master = {}
                if not bool(self.parameters.get("_defer_master_refresh", False)):
                    master = _refresh_master(
                        self.parameters["output_dir"],
                        self._forward_master_progress,
                        read_missing=False,
                        export_xlsx=True,
                    ) or {}

                train_name = str(self.parameters.get("train", "HSLM-A"))
                speed_report_xlsx = None
                try:
                    report_root = (
                        analysis_root(self.parameters["output_dir"]) / train_name
                    )
                    report_root.mkdir(parents=True, exist_ok=True)
                    report_file = (
                        report_root
                        / f"{train_name}_Geschwindigkeitsauswertung.xlsx"
                    )
                    speed_report_xlsx = str(
                        export_hslm_speed_report(
                            train=train_name,
                            rows=rows,
                            output_file=report_file,
                            track=str(self.parameters.get("track", "track1")),
                            fine_speeds=speeds,
                        )
                    )
                    self.log.emit(f"Excel-Geschwindigkeitsauswertung gespeichert: {speed_report_xlsx}")
                except Exception as exc:
                    self.log.emit(
                        "WARNUNG: Excel-Geschwindigkeitsauswertung konnte "
                        f"nicht erzeugt werden: {exc}"
                    )

                cleanup = self._cleanup_completed_auto_series(rows)
                self.finished.emit({
                    "train": self.parameters.get("train"),
                    "track": self.parameters.get("track"),
                    "fast_speeds": [],
                    "standard_speeds": [],
                    "adaptive_standard_speeds": [],
                    "fine_speeds": speeds,
                    "recommended_fine_speed_kmh": displacement_peak["speed_kmh"],
                    "displacement_peak": displacement_peak,
                    "acceleration_peak": acceleration_peak,
                    "fine_rows": rows,
                    "full_fine_postprocessed": len(rows),
                    "display_rst": displacement_peak["rst_file"],
                    "master_csv": master.get("csv_path"),
                    "master_xlsx": master.get("xlsx_path"),
                    "speed_report_xlsx": speed_report_xlsx,
                    "cleanup": cleanup,
                    "rows": rows,
                    "scan_mode": "fixed",
                })
                return

            # 1) Adaptiver Schnellscan
            fast_rows: list[dict] = []
            fast_total = len(self.fast_speeds)
            for index, speed in enumerate(self.fast_speeds, start=1):
                fast_rows.append(self._run_case(
                    speed,
                    "fast",
                    index,
                    fast_total,
                    stage_label=f"Schnellscan {self.fast_step:g} km/h",
                    peak_only=True,
                ))

            # 2) Standard-Grobsuche 6 km/h in den aus Uz/Az abgeleiteten Bereichen
            standard_speeds = self._standard_speeds(fast_rows)
            standard_cache: dict[float, dict] = {}
            standard_total = len(standard_speeds)
            for index, speed in enumerate(standard_speeds, start=1):
                row = self._run_case(
                    speed,
                    "standard",
                    index,
                    standard_total,
                    stage_label=f"Standard {self.standard_step:g} km/h",
                    peak_only=True,
                )
                standard_cache[float(speed)] = row

            standard_coarse_rows = list(standard_cache.values())
            displacement_seed = max(
                standard_coarse_rows,
                key=lambda row: row["displacement_z_mm"],
            )
            acceleration_seed = max(
                standard_coarse_rows,
                key=lambda row: row["acceleration_m_s2"],
            )

            # 3) Gleicher Standard-Modus, aber adaptive 1-km/h-Suche.
            #    Pro Richtung wird beim ersten kleineren Wert sofort gestoppt.
            displacement_search = self._adaptive_standard_search(
                seed_row=displacement_seed,
                metric_key="displacement_z_mm",
                metric_label="Uz",
                standard_cache=standard_cache,
            )
            acceleration_search = self._adaptive_standard_search(
                seed_row=acceleration_seed,
                metric_key="acceleration_m_s2",
                metric_label="Az",
                standard_cache=standard_cache,
            )

            standard_all_rows = list(standard_cache.values())
            displacement_peak = standard_cache[float(displacement_search.peak_speed_kmh)]
            acceleration_peak = standard_cache[float(acceleration_search.peak_speed_kmh)]

            # Master CSV nach der Standard-Suche aktualisieren. Keine XLSX-Pflicht
            # während der laufenden Serie, damit Excel-Dateisperren nicht stören.
            if not bool(self.parameters.get("_defer_master_refresh", False)):
                _refresh_master(
                    self.parameters["output_dir"],
                    self._forward_master_progress,
                    read_missing=False,
                    export_xlsx=False,
                )

            # 4) Fein nur an den endgültig mit Standard ermittelten Geschwindigkeiten.
            # Wichtig: Während der automatischen Serie wird nach jedem Fein-MAPDL-Lauf
            # nur die schnelle Uz/Az-Peakauswertung durchgeführt. Die vollständige
            # SMISC-/Spannungs-/Zeitverlaufs-Auswertung darf den zweiten Fein-Fall
            # nicht blockieren. Nach Abschluss aller Fein-Fälle öffnet der Controller
            # das Uz-Feinergebnis und führt dort die vollständige Auswertung mit
            # sichtbarer DPF-Fortschrittsanzeige durch.
            final_speeds = sorted({
                float(displacement_peak["speed_kmh"]),
                float(acceleration_peak["speed_kmh"]),
            })
            fine_rows: list[dict] = []
            for index, speed in enumerate(final_speeds, start=1):
                fine_rows.append(self._run_case(
                    speed,
                    "fine",
                    index,
                    len(final_speeds),
                    stage_label="Fein – endgültige Geschwindigkeit",
                    peak_only=True,
                ))

            # 5) Erst nachdem ALLE Fein-RST-Dateien vorhanden sind, werden die
            # vollständigen Ergebnisgrößen (Reaktionen, SMISC, Spannungen und
            # Zeitverlauf) ausgewertet. Wird BridgeTool währenddessen beendet,
            # bleiben die RST-Dateien und die schnellen Peak-Summaries erhalten;
            # beim nächsten Start wird genau diese Nachbearbeitung fortgesetzt.
            full_fine_summaries: list[ResultSummary] = []
            for index, row in enumerate(fine_rows, start=1):
                full_fine_summaries.append(
                    self._full_postprocess_fine_case(
                        row,
                        index,
                        len(fine_rows),
                    )
                )

            # Endgültige Master-Dateien. Ein gesperrtes CSV/XLSX wird nur gemeldet;
            # die abgeschlossene Berechnung bleibt erfolgreich.
            master = {}
            if not bool(self.parameters.get("_defer_master_refresh", False)):
                master = _refresh_master(
                    self.parameters["output_dir"],
                    self._forward_master_progress,
                    read_missing=False,
                    export_xlsx=True,
                ) or {}

            # Pro Zugmodell automatisch eine eigene Excel-Auswertung erzeugen.
            # Die Haupttabelle verwendet je Geschwindigkeit die präziseste
            # vorhandene Stufe (Fein > Standard > Schnellscan); die Diagramme
            # zeigen Geschwindigkeit–Uz und Geschwindigkeit–Az.
            all_analysis_rows = fast_rows + standard_all_rows + fine_rows
            train_name = str(self.parameters.get("train", "HSLM-A"))
            speed_report_xlsx = None
            try:
                report_root = analysis_root(self.parameters["output_dir"]) / train_name
                report_root.mkdir(parents=True, exist_ok=True)
                report_file = report_root / f"{train_name}_Geschwindigkeitsauswertung.xlsx"
                speed_report_xlsx = str(export_hslm_speed_report(
                    train=train_name,
                    rows=all_analysis_rows,
                    output_file=report_file,
                    track=str(self.parameters.get("track", "track1")),
                    fine_speeds=final_speeds,
                ))
                self.log.emit(
                    f"Excel-Geschwindigkeitsauswertung gespeichert: {speed_report_xlsx}"
                )
            except Exception as exc:
                # Ein Excel-Problem darf eine erfolgreich abgeschlossene FE-Serie
                # nicht ungültig machen. Die Berechnungsergebnisse bleiben erhalten.
                self.log.emit(
                    f"WARNUNG: Excel-Geschwindigkeitsauswertung für {train_name} "
                    f"konnte nicht erzeugt werden: {exc}"
                )

            # Erst jetzt – nachdem Schnellscan, Standard, adaptive 1-km/h-Suche,
            # Fein und Master-Aktualisierung erfolgreich beendet sind – die
            # MAPDL-Arbeits- und Parallel-Dateien der tatsächlich verwendeten
            # Lastfälle entfernen. Bei einem früheren Fehler wird dieser Block
            # nie erreicht und alle Diagnose-Dateien bleiben erhalten.
            cleanup = self._cleanup_completed_auto_series(all_analysis_rows)

            fine_by_speed = {float(row["speed_kmh"]): row for row in fine_rows}
            display_row = fine_by_speed.get(
                float(displacement_peak["speed_kmh"]),
                displacement_peak,
            )

            result = {
                "train": self.parameters.get("train"),
                "track": self.parameters.get("track"),
                "fast_speeds": list(self.fast_speeds),
                "standard_speeds": standard_speeds,
                "adaptive_standard_speeds": sorted(standard_cache),
                "fine_speeds": final_speeds,
                "recommended_fine_speed_kmh": displacement_peak["speed_kmh"],
                "displacement_seed_peak": displacement_seed,
                "acceleration_seed_peak": acceleration_seed,
                "displacement_peak": displacement_peak,
                "acceleration_peak": acceleration_peak,
                "displacement_search": displacement_search,
                "acceleration_search": acceleration_search,
                "fine_rows": fine_rows,
                "full_fine_postprocessed": len(full_fine_summaries),
                "display_rst": display_row["rst_file"],
                "master_csv": master.get("csv_path"),
                "master_xlsx": master.get("xlsx_path"),
                "speed_report_xlsx": speed_report_xlsx,
                "cleanup": cleanup,
                "rows": all_analysis_rows,
            }
            self.finished.emit(result)
        except Exception as error:
            if not isinstance(error, MAPDLPauseRequested):
                logging.getLogger("BridgeTool.Controller").exception("Serienanalyse: %s", error)
                self.log.emit(traceback.format_exc())
            self.failed.emit(str(error))


class HSLMABatchAnalysisWorker(QObject):
    """Flexible Serienanalyse für frei gewählte Zugmodelle und Geschwindigkeiten.

    Unterstützt Einzelgeschwindigkeiten, explizite Listen, feste Bereiche und
    adaptive Bereiche für beliebige ausgewählte HSLM-Modelle. Alle MAPDL-Läufe
    werden strikt nacheinander ausgeführt; vorhandene vollständige RST-Dateien
    werden weiterhin wiederverwendet.
    """

    progress = Signal(str, object)
    log = Signal(str)
    finished = Signal(object)
    failed = Signal(str)

    def __init__(self, parameters: dict) -> None:
        super().__init__()
        self.parameters = dict(parameters)
        selected = [
            str(value).strip().upper()
            for value in self.parameters.get("selected_trains", [])
            if str(value).strip()
        ]
        self.trains = tuple(
            selected
            or [str(self.parameters.get("train", "HSLM-A1")).strip().upper()]
        )

    @staticmethod
    def _explicit_speeds(parameters: dict) -> list[float]:
        scope = str(parameters.get("analysis_scope", "single")).lower()

        if scope == "list":
            values = [
                float(value)
                for value in parameters.get("speed_values_kmh", [])
            ]
            if not values:
                raise ValueError(
                    "Die explizite Geschwindigkeitsliste ist leer."
                )
            return list(dict.fromkeys(values))

        if scope == "range":
            start = float(parameters.get("speed_start_kmh", 0.0))
            end = float(parameters.get("speed_end_kmh", start))
            step = max(
                0.01,
                float(parameters.get("speed_step_kmh", 1.0)),
            )
            return AutoSpeedScanWorker._speed_grid(start, end, step)

        return [float(parameters["speed_kmh"])]

    @staticmethod
    def _dt_convergence_values(parameters: dict) -> list[float]:
        explicit = parameters.get("dt_convergence_values_s")
        if isinstance(explicit, (list, tuple)) and explicit:
            values = [float(value) for value in explicit if float(value) > 0]
            return sorted(set(round(value, 12) for value in values), reverse=True)

        start = float(parameters.get("dt_convergence_from_s", 0.001))
        end = float(parameters.get("dt_convergence_to_s", 0.0004))
        difference = float(parameters.get("dt_convergence_step_s", 0.0001))
        if start <= 0 or end <= 0 or difference <= 0:
            raise ValueError("Ungültige Δt-Konvergenzparameter.")
        coarse = max(start, end)
        fine = min(start, end)
        tolerance = max(1e-12, difference * 1e-9)
        values: list[float] = []
        current = coarse
        while current >= fine - tolerance and len(values) < 1000:
            values.append(round(current, 12))
            current -= difference
        if not values or abs(values[-1] - fine) > tolerance:
            values.append(round(fine, 12))
        return values

    def _run_explicit_model(
        self,
        model_parameters: dict,
        train_index: int,
        train_total: int,
    ) -> dict:
        train = str(model_parameters["train"])
        speeds = self._explicit_speeds(model_parameters)

        dt_convergence_mode = bool(model_parameters.get("dt_convergence_mode", False)) or (
            str(model_parameters.get("time_step_mode", "")).strip().lower() == "convergence"
        )
        if dt_convergence_mode:
            if len(speeds) != 1:
                raise ValueError("Δt-Konvergenz benötigt genau eine Geschwindigkeit.")
            if str(model_parameters.get("analysis_type", "transient")).lower() != "transient":
                raise ValueError("Δt-Konvergenz ist nur für transiente Lastfälle verfügbar.")

            speed = float(speeds[0])
            dt_values = self._dt_convergence_values(model_parameters)
            if len(dt_values) < 2:
                raise ValueError("Δt-Konvergenz benötigt mindestens zwei Δt-Punkte.")

            keep_metric = str(
                model_parameters.get("dt_convergence_keep_metric", "az")
            ).strip().lower()
            if keep_metric not in {"az", "uz"}:
                keep_metric = "az"
            metric_record_key = "az_m_s2" if keep_metric == "az" else "uz_mm"
            metric_row_key = "acceleration_m_s2" if keep_metric == "az" else "displacement_z_mm"
            metric_label = "|Az|" if keep_metric == "az" else "|Uz|"
            metric_unit = "m/s²" if keep_metric == "az" else "mm"

            # Während der Δt-Konvergenz werden alle Kennwerte dauerhaft in Excel
            # archiviert. Physisch bleibt dagegen nur EINE vollständige Lastfall-
            # dateigruppe erhalten: der Δt-Punkt mit dem vom Benutzer gewählten
            # größten |Az|- oder |Uz|-Wert.
            # Vor jeder Neuberechnung wird die bisher beste RST temporär geschützt.
            probe_parameters = dict(model_parameters)
            probe_parameters["speed_kmh"] = speed
            probe_parameters["dt_convergence_mode"] = True
            probe_case_directory = BridgeToolController._selected_case_directory(
                probe_parameters
            )
            probe_case_directory.mkdir(parents=True, exist_ok=True)
            if seed_convergence_archive(probe_case_directory, probe_parameters):
                self.log.emit(f"[{train}] Vorhandene Δt-Historie und NPZ-Caches kopiert; Originaldateien bleiben unverändert.")
            # Nur die RST der unabhängigen Konvergenzreihe schützen.
            # Der APDL-Metadatensatz enthält den zuletzt tatsächlich verwendeten
            # Δt-Wert dieses Lastfalls.
            try:
                existing_apdl = BridgeToolController._expected_apdl_path(
                    probe_parameters
                )
                existing_meta = BridgeToolController._legacy_result_metadata(
                    existing_apdl, probe_parameters
                )
                existing_rst_dt = float(existing_meta.get("dt_s"))
                if existing_rst_dt <= 0:
                    existing_rst_dt = None
            except (TypeError, ValueError, OSError):
                existing_rst_dt = None

            # Der aktuelle physische RST-Δt wird nur benutzt, um eine vorhandene
            # Lastfalldatei mit dem passenden Excel-Datensatz zu verknüpfen.
            # Ob sie behalten wird, entscheidet ausschließlich das gewählte
            # Konvergenzkriterium (max. |Az| oder max. |Uz|).

            convergence_parameters = dict(model_parameters)
            convergence_parameters["dt_convergence_mode"] = True
            child = AutoSpeedScanWorker(convergence_parameters)
            rows: list[dict] = []

            def forward_progress(message: str, value, *, _train=train) -> None:
                self.progress.emit(
                    f"{_train} · Δt-Konvergenz · {message}",
                    value,
                )

            def forward_log(message: str, *, _train=train) -> None:
                self.log.emit(f"[{_train} Δt-Konvergenz] {message}")

            child.progress.connect(forward_progress)
            child.log.connect(forward_log)
            self.log.emit(
                f"[{train}] Δt-Konvergenz für {speed:g} km/h: "
                + " → ".join(f"{value:.6f} s" for value in dt_values)
            )
            self.log.emit(
                f"[{train}] Die Reihe läuft bewusst grob → fein; alle Δt-Kennwerte "
                "werden in Excel archiviert. RST-Kriterium: "
                f"max. {metric_label}. Im Lastfallordner bleibt danach nur die "
                f"RST des Δt-Punkts mit dem größten {metric_label}-Wert."
            )

            # Bereits in der Excel-Historie archivierte Soll-Δt sind vollständige
            # Konvergenzpunkte. Ihre großen RST-Dateien wurden absichtlich entfernt;
            # sie dürfen deshalb bei einem erneuten Start NICHT noch einmal gerechnet
            # werden.
            archived_before = read_dt_convergence_records(
                probe_case_directory, probe_parameters
            )

            # Uz und Az werden vollständig getrennt behandelt. Im Auto-Modus
            # wird jeweils der globale Peak-Knoten des feinsten effektiven Δt
            # als fester Kontrollknoten verwendet. Optional kann weiterhin eine
            # manuelle FE-Node-ID vorgegeben werden. Die nodalen Hüllen jedes Δt
            # werden kompakt außerhalb von Excel im Δt-Cache archiviert, sodass
            # nach der finalen Knotenauswahl ALLE Δt-Punkte am selben
            # physikalischen Knoten verglichen werden können.
            uz_control_node_id = model_parameters.get("dt_convergence_uz_control_node_id")
            try:
                uz_control_node_id = int(uz_control_node_id) if uz_control_node_id else None
            except (TypeError, ValueError):
                uz_control_node_id = None

            az_control_node_id = model_parameters.get("dt_convergence_control_node_id")
            try:
                az_control_node_id = int(az_control_node_id) if az_control_node_id else None
            except (TypeError, ValueError):
                az_control_node_id = None

            if uz_control_node_id is not None:
                self.log.emit(
                    f"[{train}] Manueller Uz-Kontrollknoten: Node {uz_control_node_id}."
                )
            else:
                self.log.emit(
                    f"[{train}] Uz-Kontrollknoten = Auto: globaler max.-|Uz|-Knoten "
                    "des feinsten Δt-Punkts; derselbe Node wird rückwirkend für alle Δt verwendet."
                )

            if az_control_node_id is not None:
                self.log.emit(
                    f"[{train}] Manueller Az-Kontrollknoten: Node {az_control_node_id}."
                )
            else:
                self.log.emit(
                    f"[{train}] Az-Kontrollknoten = Auto: globaler max.-|Az|-Knoten "
                    "des feinsten Δt-Punkts; derselbe Node wird rückwirkend für alle Δt verwendet."
                )

            def archived_record_for(dt_value: float, records=None):
                source = archived_before if records is None else records
                for record in source:
                    try:
                        recorded = float(record.get("requested_dt_s"))
                    except (TypeError, ValueError):
                        continue
                    if math.isclose(
                        recorded, float(dt_value), rel_tol=1e-8, abs_tol=1e-12
                    ):
                        return record
                return None

            def archived_record_is_complete(record: dict | None) -> bool:
                if not isinstance(record, dict):
                    return False
                if record.get("uz_control_mm") is None or record.get("az_control_m_s2") is None:
                    return False

                if uz_control_node_id is not None:
                    try:
                        if int(record.get("uz_control_node")) != int(uz_control_node_id):
                            return False
                    except (TypeError, ValueError):
                        return False
                elif not bool(record.get("uz_node_peaks_available")):
                    return False

                if az_control_node_id is not None:
                    try:
                        if int(record.get("az_control_node")) != int(az_control_node_id):
                            return False
                    except (TypeError, ValueError):
                        return False
                elif not bool(record.get("az_node_peaks_available")):
                    return False

                return True

            # Für die physisch zu behaltende RST ist nicht das kleinste Δt,
            # sondern das größte gewählte Kriterium maßgebend. Falls Excel bereits
            # einen Bestpunkt kennt, die aktuell vorhandene RST aber nicht zu dessen
            # Δt gehört, wird genau dieser Punkt einmalig neu gerechnet.
            force_rebuild_dt = None
            archived_best_record = None
            if archived_before:
                valid_metric_records = []
                for record in archived_before:
                    try:
                        value = abs(float(record.get(metric_record_key)))
                        eff = float(record.get("effective_dt_s") or record.get("requested_dt_s"))
                        req = float(record.get("requested_dt_s"))
                    except (TypeError, ValueError):
                        continue
                    if math.isfinite(value) and eff > 0 and req > 0:
                        valid_metric_records.append((value, -eff, req, eff, record))
                if valid_metric_records:
                    _, _, archived_best_requested, archived_best_effective, archived_best_record = max(
                        valid_metric_records, key=lambda item: (item[0], item[1])
                    )
                    rst_matches_archived_best = (
                        existing_rst_dt is not None
                        and existing_rst_dt > 0
                        and math.isclose(
                            float(existing_rst_dt), archived_best_effective,
                            rel_tol=1e-6, abs_tol=1e-10,
                        )
                        and BridgeToolController._expected_rst_path(probe_parameters).is_file()
                    )
                    if not rst_matches_archived_best:
                        force_rebuild_dt = float(archived_best_requested)
                        if not any(
                            math.isclose(value, force_rebuild_dt, rel_tol=1e-8, abs_tol=1e-12)
                            for value in dt_values
                        ):
                            dt_values.append(force_rebuild_dt)
                            dt_values.sort(reverse=True)
                        self.log.emit(
                            f"[{train}] Excel enthält als bisher größten {metric_label}-Wert "
                            f"{abs(float(archived_best_record.get(metric_record_key))):.6g} {metric_unit} "
                            f"bei Δt≈{archived_best_effective:.9g} s. Die aktuell "
                            f"vorhandene RST gehört jedoch zu Δt≈"
                            f"{existing_rst_dt if existing_rst_dt is not None else float('nan'):.9g} s. "
                            f"Der max.-{metric_label}-Punkt wird einmalig neu gerechnet, damit die "
                            "physisch gespeicherte RST und die Excel-Historie wieder synchron sind."
                        )

            def is_forced_rebuild(value: float) -> bool:
                return (
                    force_rebuild_dt is not None
                    and math.isclose(
                        float(value), float(force_rebuild_dt),
                        rel_tol=1e-8, abs_tol=1e-12,
                    )
                )

            missing_values = [
                value for value in dt_values
                if not archived_record_is_complete(archived_record_for(value))
                or is_forced_rebuild(value)
            ]
            if archived_before:
                skipped = len(dt_values) - len(missing_values)
                if skipped:
                    self.log.emit(
                        f"[{train}] {skipped}/{len(dt_values)} Δt-Punkt(e) sind bereits "
                        "in der Excel-Historie archiviert und werden ohne MAPDL-Neuberechnung übersprungen."
                    )
            if not missing_values:
                self.log.emit(
                    f"[{train}] Alle angeforderten Δt-Punkte sind bereits vorhanden; "
                    "MAPDL wird für diese Konvergenzreihe nicht gestartet."
                )

            # Die aktuell physisch vorhandene Lastfalldateigruppe kann vor jeder
            # neuen Rechnung als bisheriger max.-Az-Kandidat geschützt werden.
            # Nach der Rechnung wird verglichen: neues Az größer -> neue RST bleibt;
            # andernfalls wird die alte geschützte RST zurückgespielt.
            protected_directory: Path | None = None
            history_xlsx = (
                Path(str(archived_before[0].get("xlsx"))).resolve()
                if archived_before and archived_before[0].get("xlsx")
                else None
            )

            def is_dt_excel_auxiliary(path: Path) -> bool:
                name = path.name.lower()
                return "_dt_konvergenz" in name and path.suffix.lower() == ".xlsx"

            # WICHTIG: transient und statisch liegen in der neuen Ordnerstruktur
            # gemeinsam im Geschwindigkeitsordner. Die Δt-Konvergenz darf deshalb
            # ausschließlich die Dateigruppe des TRANSIENTEN Falls schützen,
            # ersetzen oder löschen. Statische Dateien sind für diesen Workflow
            # strikt schreibgeschützt.
            transient_rst = BridgeToolController._expected_rst_path(probe_parameters)
            transient_stem = transient_rst.stem.lower()
            transient_apdl = BridgeToolController._expected_apdl_path(probe_parameters)
            transient_run_stem = transient_apdl.stem.lower()

            def is_static_owned_file(path: Path) -> bool:
                """Erkennt Dateien des statischen Schwesterfalls am selben Tempo."""
                name = path.name.lower()
                return (
                    "_static" in name
                    or name.startswith(f"run_{transient_stem}_static")
                )

            def is_transient_case_file(path: Path) -> bool:
                """Nur Dateien des aktuellen transienten Lastfalls verwalten.

                Die Funktion ist absichtlich konservativ: Unbekannte Dateien werden
                NICHT angefasst. Damit können insbesondere statische RST/JSON/CSV/
                APDL/OUT/DB-Dateien niemals durch die Δt-Konvergenz verloren gehen.
                """
                if not path.is_file() or is_dt_excel_auxiliary(path):
                    return False
                if is_static_owned_file(path):
                    return False
                name = path.name.lower()
                return (
                    name.startswith(transient_stem)
                    or name.startswith(transient_run_stem)
                )

            static_recovery_directory = probe_case_directory / "_dt_static_recovery"

            def move_without_overwrite(source: Path, target: Path) -> Path:
                """Verschiebt eine Sicherheitskopie ohne bestehende Datei zu ersetzen."""
                if not target.exists():
                    shutil.move(str(source), str(target))
                    return target
                static_recovery_directory.mkdir(parents=True, exist_ok=True)
                candidate = static_recovery_directory / source.name
                counter = 1
                while candidate.exists():
                    candidate = static_recovery_directory / (
                        f"{source.stem}.protected_copy_{counter}{source.suffix}"
                    )
                    counter += 1
                shutil.move(str(source), str(candidate))
                return candidate

            def rescue_nontransient_files(protected: Path) -> int:
                """Rettet Altdateien aus Schutzordnern buggy Vorgängerversionen."""
                if not protected.is_dir():
                    return 0
                rescued = 0
                for saved in list(protected.iterdir()):
                    if not saved.is_file() or is_transient_case_file(saved):
                        continue
                    target = probe_case_directory / saved.name
                    moved_to = move_without_overwrite(saved, target)
                    rescued += 1
                    self.log.emit(
                        f"[{train}] Sicherheitsrettung: Nicht-transiente Datei aus "
                        f"Δt-Schutzordner wiederhergestellt: {moved_to.name}"
                    )
                return rescued

            # Alte TMP-Dateien best-effort entfernen.
            for stale in probe_case_directory.glob("*_dt_Konvergenz.tmp*.xlsx"):
                try:
                    stale.unlink()
                except OSError:
                    pass

            # Legacy-Schutzordner aus älteren Versionen zuerst zurückspielen.
            # Frühere Versionen konnten versehentlich auch *_static-Dateien in
            # diese Ordner verschieben. Diese werden hier zuerst gerettet und
            # niemals gelöscht.
            legacy_protected = probe_case_directory / "_dt_finest_protected"
            best_az_protected = probe_case_directory / "_dt_best_az_protected"
            best_uz_protected = probe_case_directory / "_dt_best_uz_protected"
            for orphan in (legacy_protected, best_az_protected, best_uz_protected):
                if not orphan.is_dir():
                    continue
                self.log.emit(
                    f"[{train}] Verwaister Δt-Schutzordner gefunden; die dort "
                    "gesicherte transiente Lastfalldateigruppe wird zunächst "
                    "wiederhergestellt. Statische Dateien bleiben geschützt."
                )
                rescue_nontransient_files(orphan)
                for current in list(probe_case_directory.iterdir()):
                    if not is_transient_case_file(current):
                        continue
                    try:
                        current.unlink()
                    except OSError:
                        pass
                for saved in list(orphan.iterdir()):
                    if not saved.is_file():
                        continue
                    # Nach rescue_nontransient_files sollten hier nur noch
                    # Dateien des transienten Lastfalls liegen. Unbekannte
                    # Dateien bleiben vorsichtshalber unangetastet.
                    if not is_transient_case_file(saved):
                        continue
                    target = probe_case_directory / saved.name
                    try:
                        if target.exists() and is_transient_case_file(target):
                            target.unlink()
                    except OSError:
                        pass
                    if not target.exists():
                        shutil.move(str(saved), str(target))
                try:
                    orphan.rmdir()
                except OSError:
                    pass

            self.log.emit(
                f"[{train}] Δt-Dateischutz aktiv: Nur transiente Dateien des "
                f"Lastfalls {transient_stem} werden ersetzt; vorhandene "
                "statische Ergebnisse bleiben unangetastet."
            )

            def protect_current_result() -> bool:
                """Schützt nur die aktuelle TRANSIENTE Lastfalldateigruppe."""
                nonlocal protected_directory
                if protected_directory is not None:
                    return True
                rst = BridgeToolController._expected_rst_path(probe_parameters)
                if not rst.is_file():
                    return False
                target_dir = probe_case_directory / (
                    "_dt_best_az_protected" if keep_metric == "az" else "_dt_best_uz_protected"
                )
                if target_dir.exists():
                    # Sicherheitsnetz für Schutzordner, die noch aus einer
                    # fehlerhaften älteren Version stammen könnten.
                    rescue_nontransient_files(target_dir)
                    shutil.rmtree(target_dir, ignore_errors=True)
                target_dir.mkdir(parents=True, exist_ok=False)
                moved = 0
                for current in list(probe_case_directory.iterdir()):
                    if not is_transient_case_file(current):
                        continue
                    if history_xlsx is not None:
                        try:
                            if current.resolve() == history_xlsx:
                                continue
                        except OSError:
                            pass
                    shutil.move(str(current), str(target_dir / current.name))
                    moved += 1
                if moved == 0:
                    try:
                        target_dir.rmdir()
                    except OSError:
                        pass
                    return False
                protected_directory = target_dir
                return True

            def restore_protected_result() -> None:
                nonlocal protected_directory
                if protected_directory is None or not protected_directory.is_dir():
                    return
                # Nur die gerade neu erzeugte TRANSIENTE Lastfalldateigruppe
                # entfernen. Statische und unbekannte Dateien bleiben unangetastet.
                for current in list(probe_case_directory.iterdir()):
                    if not is_transient_case_file(current):
                        continue
                    if history_xlsx is not None:
                        try:
                            if current.resolve() == history_xlsx:
                                continue
                        except OSError:
                            pass
                    try:
                        current.unlink()
                    except OSError:
                        pass
                rescue_nontransient_files(protected_directory)
                for saved in list(protected_directory.iterdir()):
                    if not saved.is_file() or not is_transient_case_file(saved):
                        continue
                    target = probe_case_directory / saved.name
                    try:
                        if target.exists() and is_transient_case_file(target):
                            target.unlink()
                    except OSError:
                        pass
                    if not target.exists():
                        shutil.move(str(saved), str(target))
                try:
                    protected_directory.rmdir()
                except OSError:
                    pass
                protected_directory = None

            def discard_protected_result() -> None:
                nonlocal protected_directory
                if protected_directory is None:
                    return
                # Vor dem Löschen eines alten transienten Kandidaten jedes
                # nicht-transiente Objekt retten. Damit kann selbst ein von
                # einer alten fehlerhaften Version hineingeschobenes static-RST
                # nicht mehr durch shutil.rmtree verloren gehen.
                rescue_nontransient_files(protected_directory)
                shutil.rmtree(protected_directory, ignore_errors=True)
                protected_directory = None

            # Bisherigen physischen Kandidaten mit seiner archivierten Zeile
            # des gewählten Kriteriums verknüpfen, sofern möglich.
            best_value: float | None = None
            best_dt: float | None = existing_rst_dt
            if existing_rst_dt is not None and archived_before:
                matching = []
                for record in archived_before:
                    try:
                        eff = float(record.get("effective_dt_s") or record.get("requested_dt_s"))
                        value = abs(float(record.get(metric_record_key)))
                    except (TypeError, ValueError):
                        continue
                    if (
                        math.isfinite(value)
                        and math.isclose(eff, float(existing_rst_dt), rel_tol=1e-6, abs_tol=1e-10)
                    ):
                        matching.append((value, eff))
                if matching:
                    best_value, best_dt = max(matching, key=lambda item: item[0])

            # Konvergenzphase bewusst leicht halten: nur Uz/Az werden für die
            # Wahl eines ausreichend kleinen Zeitschritts benötigt. RSOL/ESOL/
            # SMISC folgen erst in der späteren finalen Feinberechnung.
            selected_results = ["displacement", "acceleration"]
            try:
                for index, dt_s in enumerate(dt_values, start=1):
                    existing_record = archived_record_for(dt_s)
                    if archived_record_is_complete(existing_record) and not is_forced_rebuild(dt_s):
                        self.log.emit(
                            f"[{train}] Δt-Punkt {index}/{len(dt_values)} · "
                            f"{dt_s:.9g} s bereits in Excel → übersprungen."
                        )
                        continue
                    if existing_record is not None and is_forced_rebuild(dt_s):
                        self.log.emit(
                            f"[{train}] Δt-Punkt {index}/{len(dt_values)} · "
                            f"{dt_s:.9g} s wird trotz Excel-Eintrag neu gerechnet "
                            "(physische RST des gewählten Max.-Kriteriums fehlt/passt nicht)."
                        )

                    # Vor jeder Neuberechnung die bisher physisch gespeicherte
                    # Best-RST des gewählten Kriteriums sichern, weil MAPDL denselben
                    # Lastfallnamen nutzt.
                    had_protected_candidate = protect_current_result()

                    settings = {
                        "name": f"Δt-Konvergenz {index}/{len(dt_values)}",
                        "time_step_mode": "manual",
                        "manual_dt_s": float(dt_s),
                        "max_dt_s": float(dt_s),
                        "spatial_substeps": int(model_parameters.get("spatial_substeps", 4)),
                        "selected_results": selected_results,
                        "dt_convergence_mode": True,
                        "dt_convergence_keep_metric": keep_metric,
                        "dt_convergence_uz_control_node_id": uz_control_node_id,
                        "dt_convergence_uz_tolerance_percent": float(
                            model_parameters.get("dt_convergence_uz_tolerance_percent", 1.0)
                        ),
                        "dt_convergence_control_node_id": az_control_node_id,
                        "dt_convergence_tolerance_percent": float(
                            model_parameters.get("dt_convergence_tolerance_percent", 2.0)
                        ),
                    }
                    row = child._run_case(
                        speed,
                        "fine",
                        index,
                        len(dt_values),
                        stage_label=f"Δt={dt_s:.6f} s",
                        peak_only=True,
                        settings_override=settings,
                    )
                    row["requested_dt_s"] = float(dt_s)
                    history_path = row.get("dt_history_xlsx")
                    if not history_path or not Path(history_path).is_file():
                        raise RuntimeError(
                            "Δt-Konvergenz wurde berechnet, aber die Excel-Historie "
                            f"für Δt={dt_s:.9g} s fehlt. Die Serie wird zum Schutz "
                            "der Ergebnisse abgebrochen."
                        )
                    if history_xlsx is None:
                        history_xlsx = Path(history_path).resolve()
                    self.log.emit(
                        f"[{train}] Δt-Punkt {index}/{len(dt_values)} dauerhaft in Excel archiviert: "
                        f"{history_path}"
                    )

                    try:
                        raw_new_value = float(row.get(metric_row_key))
                        new_value = abs(raw_new_value)
                    except (TypeError, ValueError):
                        new_value = float("nan")
                    try:
                        new_eff_dt = float(
                            row.get("effective_dt_s")
                            or row.get("dt_s")
                            or row.get("requested_dt_s")
                            or dt_s
                        )
                    except (TypeError, ValueError):
                        new_eff_dt = float(dt_s)

                    if not math.isfinite(new_value):
                        # Ohne gültigen Wert des gewählten Kriteriums darf eine
                        # vorhandene gültige RST nicht ersetzt werden. Gab es noch
                        # keinen Kandidaten, bleibt die neue RST nur als Fallback.
                        if had_protected_candidate:
                            restore_protected_result()
                            self.log.emit(
                                f"[{train}] Δt={dt_s:.9g} s liefert kein gültiges {metric_label}; "
                                "die bisher gespeicherte RST bleibt erhalten."
                            )
                        else:
                            best_dt = new_eff_dt
                    elif best_value is None or new_value > best_value:
                        old_text = (
                            f"{best_value:.6g} {metric_unit}"
                            if best_value is not None else "kein Vergleichswert"
                        )
                        discard_protected_result()
                        best_value = new_value
                        best_dt = new_eff_dt
                        self.log.emit(
                            f"[{train}] Neue max.-{metric_label}-RST: Δt≈{new_eff_dt:.9g} s · "
                            f"{metric_label}={new_value:.6g} {metric_unit} > {old_text}. "
                            "Alte RST wird verworfen."
                        )
                    else:
                        if had_protected_candidate:
                            restore_protected_result()
                        self.log.emit(
                            f"[{train}] Δt≈{new_eff_dt:.9g} s · {metric_label}={new_value:.6g} {metric_unit} "
                            f"≤ bisher {best_value:.6g} {metric_unit} → neue RST wird verworfen; "
                            f"die bisherige max.-{metric_label}-RST bleibt erhalten."
                        )

                    rows.append(row)
            except Exception:
                # Bei einem Fehler darf die bisherige Best-Ergebnisdatei
                # niemals durch einen zwischenzeitlich gerechneten Punkt verloren gehen.
                restore_protected_result()
                raise

            records_after = read_dt_convergence_records(
                probe_case_directory, probe_parameters
            )
            if not records_after:
                restore_protected_result()
                raise RuntimeError(
                    "Δt-Konvergenz enthält nach Abschluss keine lesbare Excel-Historie."
                )

            final_uz_nodes = [
                int(record["uz_control_node"])
                for record in records_after
                if record.get("uz_control_node") not in (None, "", 0)
            ]
            if final_uz_nodes:
                final_uz_node = final_uz_nodes[0]
                finest_uz = min(
                    records_after,
                    key=lambda record: float(
                        record.get("effective_dt_s")
                        or record.get("requested_dt_s")
                        or float("inf")
                    ),
                )
                self.log.emit(
                    f"[{train}] Finaler Uz-Kontrollknoten: Node {final_uz_node} · "
                    f"globaler max.-|Uz|-Knoten beim feinsten Δt≈"
                    f"{float(finest_uz.get('effective_dt_s') or finest_uz.get('requested_dt_s')):.9g} s."
                )

            final_az_nodes = [
                int(record["az_control_node"])
                for record in records_after
                if record.get("az_control_node") not in (None, "", 0)
            ]
            if final_az_nodes:
                final_az_node = final_az_nodes[0]
                finest_az = min(
                    records_after,
                    key=lambda record: float(
                        record.get("effective_dt_s")
                        or record.get("requested_dt_s")
                        or float("inf")
                    ),
                )
                self.log.emit(
                    f"[{train}] Finaler Az-Kontrollknoten: Node {final_az_node} · "
                    f"globaler max.-|Az|-Knoten beim feinsten Δt≈"
                    f"{float(finest_az.get('effective_dt_s') or finest_az.get('requested_dt_s')):.9g} s."
                )

            # Nach jedem berechneten Punkt ist der Schutzordner normalerweise
            # bereits aufgelöst. Falls ein Sonderfall ihn noch offen lässt, wird
            # der geschützte Kandidat sicher zurückgespielt.
            if protected_directory is not None:
                restore_protected_result()

            # Harte Sicherheitsprüfung: Die Konvergenz darf nicht ohne die
            # physisch behaltene Best-RST des gewählten Kriteriums enden.
            physical_rst = BridgeToolController._expected_rst_path(probe_parameters)
            if not physical_rst.is_file():
                raise RuntimeError(
                    f"Δt-Konvergenz wurde archiviert, aber keine physische max.-{metric_label}-RST "
                    "ist mehr vorhanden. Zum Schutz vor Datenverlust wird die Serie "
                    f"abgebrochen; der in Excel größte {metric_label}-Punkt muss einmal neu gerechnet werden."
                )

            records_after = read_dt_convergence_records(
                probe_case_directory, probe_parameters
            )
            criterion_records = [
                record for record in records_after
                if record.get(metric_record_key) is not None
            ]
            if criterion_records:
                final_record = max(
                    criterion_records,
                    key=lambda record: (
                        abs(float(record.get(metric_record_key))),
                        -float(record.get("effective_dt_s") or record.get("requested_dt_s") or float("inf")),
                    ),
                )
            else:
                # Fallback nur wenn für das gewählte Kriterium überhaupt kein
                # gültiger Wert archiviert ist.
                final_record = min(
                    records_after,
                    key=lambda record: float(
                        record.get("effective_dt_s") or record.get("requested_dt_s") or float("inf")
                    ),
                )
            current_rst = BridgeToolController._expected_rst_path(probe_parameters)

            def row_from_archive(record: dict) -> dict:
                uz = record.get("uz_mm")
                usum = record.get("usum_mm")
                az = record.get("az_m_s2")
                reaction = record.get("reaction_kN")
                requested = float(record.get("requested_dt_s"))
                return {
                    "stage": "Δt-Konvergenz (Excel)",
                    "search_step_name": "Δt-Konvergenz (Excel)",
                    "mode": "fine",
                    "speed_kmh": float(speed),
                    "displacement_mm": float(uz or 0.0),
                    "displacement_z_mm": float(uz or 0.0),
                    "displacement_total_mm": float(usum if usum is not None else (uz or 0.0)),
                    "displacement_control_mm": (
                        float(record.get("uz_control_mm"))
                        if record.get("uz_control_mm") is not None else None
                    ),
                    "uz_control_node_id": record.get("uz_control_node"),
                    "uz_control_result_set": record.get("uz_control_set"),
                    "uz_control_time_s": record.get("uz_control_time_s"),
                    "acceleration_m_s2": float(az or 0.0),
                    "acceleration_source": record.get("acceleration_source", "Quelle unbekannt"),
                    "acceleration_control_m_s2": (
                        float(record.get("az_control_m_s2"))
                        if record.get("az_control_m_s2") is not None else None
                    ),
                    "az_control_node_id": record.get("az_control_node"),
                    "az_control_result_set": record.get("az_control_set"),
                    "az_control_time_s": record.get("az_control_time_s"),
                    "reaction_force_kN": (float(reaction) if reaction is not None else None),
                    "selected_results": list(selected_results),
                    "rst_file": str(current_rst),
                    "integrity_verified": bool(current_rst.is_file()),
                    "expected_result_sets": record.get("result_sets"),
                    "actual_result_sets": record.get("result_sets"),
                    "requested_dt_s": requested,
                    "dt_history_xlsx": record.get("xlsx"),
                }

            final_row = row_from_archive(final_record)
            requested_rows = []
            for dt_s in dt_values:
                record = archived_record_for(dt_s, records_after)
                if record is not None:
                    requested_rows.append(row_from_archive(record))

            # Für den anschließenden statischen Vergleich verwenden wir exakt
            # den Zeitschritt der physisch behaltenen transienten RST. Dadurch
            # besitzen dynamischer und statischer Schwesterfall dieselbe
            # Lastpositionsdiskretisierung. Die Speicherregel (max. |Uz| bzw.
            # max. |Az|) bestimmt damit zugleich den Vergleichs-Δt.
            static_comparison_dt_s = None
            if best_dt is not None:
                try:
                    candidate_dt = float(best_dt)
                    if math.isfinite(candidate_dt) and candidate_dt > 0:
                        static_comparison_dt_s = candidate_dt
                except (TypeError, ValueError):
                    static_comparison_dt_s = None

            finest_record = min(
                records_after,
                key=lambda record: float(
                    record.get("effective_dt_s")
                    or record.get("requested_dt_s")
                    or float("inf")
                ),
            )
            finest_effective_dt_s = float(
                finest_record.get("effective_dt_s")
                or finest_record.get("requested_dt_s")
            )
            if static_comparison_dt_s is None:
                static_comparison_dt_s = finest_effective_dt_s

            self.log.emit(
                f"[{train}] Vergleichs-Δt für einen optionalen statischen "
                f"Schwesterfall: {static_comparison_dt_s:.9g} s "
                f"(Δt der nach RST-Speicherregel behaltenen transienten RST)."
            )

            (probe_case_directory / "dt_view_settings.json").write_text(json.dumps({
                "dt_convergence_keep_metric": keep_metric,
                "dt_convergence_uz_control_node_id": uz_control_node_id or 0,
                "dt_convergence_control_node_id": az_control_node_id or 0,
                "dt_convergence_uz_tolerance_percent": float(model_parameters.get("dt_convergence_uz_tolerance_percent", 1.0)),
                "dt_convergence_tolerance_percent": float(model_parameters.get("dt_convergence_tolerance_percent", 2.0)),
                "retained_dt_s": static_comparison_dt_s,
            }, indent=2), encoding="utf-8")
            cleanup = child._cleanup_completed_auto_series(rows) if rows else {
                "enabled": False, "directories": 0, "deleted": 0, "failed": 0
            }
            return {
                "train": train,
                "track": model_parameters.get("track"),
                "fast_speeds": [],
                "standard_speeds": [],
                "adaptive_standard_speeds": [],
                "fine_speeds": [speed],
                "recommended_fine_speed_kmh": speed,
                "displacement_peak": final_row,
                "acceleration_peak": final_row,
                "reaction_peak": final_row,
                "fine_rows": requested_rows,
                "full_fine_postprocessed": len(requested_rows),
                "display_rst": final_row["rst_file"],
                "speed_report_xlsx": None,
                "dt_convergence_xlsx": final_row.get("dt_history_xlsx"),
                "cleanup": cleanup,
                "rows": requested_rows,
                "scan_mode": "dt_convergence",
                "dt_values_s": dt_values,
                "retained_transient_dt_s": static_comparison_dt_s,
                "finest_effective_dt_s": finest_effective_dt_s,
                "static_comparison_dt_s": static_comparison_dt_s,
            }

        child = AutoSpeedScanWorker(model_parameters)

        rows: list[dict] = []

        def forward_progress(message: str, value, *, _train=train) -> None:
            local = 0 if value is None else max(0, min(100, int(value)))
            overall = int(
                ((train_index - 1) + local / 100.0)
                / max(1, train_total)
                * 100
            )
            self.progress.emit(
                f"{_train} · {train_index}/{train_total} · {message}",
                overall,
            )

        def forward_log(message: str, *, _train=train) -> None:
            self.log.emit(
                f"[{_train} {train_index}/{train_total}] {message}"
            )

        child.progress.connect(forward_progress)
        child.log.connect(forward_log)

        # Explizite Einzel-/Listen-/Festbereichsfälle verwenden das vom Nutzer
        # aktuell gewählte Rechenprofil. Früher war hier "fine" fest
        # eingetragen; dadurch wurden auch bei Standard/Schnell die Fein-
        # Ergebniseinstellungen (inkl. ESOL/SMISC) verwendet.
        active_mode = "fine"  # neutral compatibility token; direct settings decide
        self.log.emit(
            f"[{train}] Berechnungseinstellungen für ausgewählte Lastfälle übernommen."
        )

        for speed_index, speed in enumerate(speeds, start=1):
            rows.append(
                child._run_case(
                    speed,
                    active_mode,
                    speed_index,
                    len(speeds),
                    stage_label="Ausgewählter Lastfall",
                    peak_only=False,
                )
            )

        displacement_peak = max(
            rows, key=lambda row: row["displacement_z_mm"]
        )
        acceleration_peak = max(
            rows, key=lambda row: row["acceleration_m_s2"]
        )

        speed_report_xlsx = None
        try:
            report_root = (
                analysis_root(model_parameters["output_dir"]) / train
            )
            report_root.mkdir(parents=True, exist_ok=True)
            report_file = (
                report_root / f"{train}_Geschwindigkeitsauswertung.xlsx"
            )
            speed_report_xlsx = str(
                export_hslm_speed_report(
                    train=train,
                    rows=rows,
                    output_file=report_file,
                    track=str(model_parameters.get("track", "track1")),
                    fine_speeds=speeds,
                )
            )
            self.log.emit(
                f"[{train}] Excel-Geschwindigkeitsauswertung gespeichert: "
                f"{speed_report_xlsx}"
            )
        except Exception as exc:
            self.log.emit(
                f"[{train}] WARNUNG: Excel-Geschwindigkeitsauswertung "
                f"konnte nicht erzeugt werden: {exc}"
            )

        cleanup = child._cleanup_completed_auto_series(rows)

        return {
            "train": train,
            "track": model_parameters.get("track"),
            "fast_speeds": [],
            "standard_speeds": [],
            "adaptive_standard_speeds": [],
            "fine_speeds": speeds,
            "recommended_fine_speed_kmh": displacement_peak["speed_kmh"],
            "displacement_peak": displacement_peak,
            "acceleration_peak": acceleration_peak,
            "fine_rows": rows,
            "full_fine_postprocessed": len(rows),
            "display_rst": displacement_peak["rst_file"],
            "speed_report_xlsx": speed_report_xlsx,
            "cleanup": cleanup,
            "rows": rows,
            "scan_mode": "explicit",
        }

    @staticmethod
    def _governing_speeds_from_result(result: dict) -> list[float]:
        """Returns unique transient governing speeds (Uz/Az/R) in stable order."""
        speeds: list[float] = []
        for key in ("displacement_peak", "acceleration_peak", "reaction_peak"):
            peak = result.get(key) or {}
            value = peak.get("speed_kmh") if isinstance(peak, dict) else None
            if value is None:
                continue
            speed = float(value)
            if not any(abs(speed - existing) < 1e-9 for existing in speeds):
                speeds.append(speed)
        return speeds

    def _run_static_governing_cases(
        self,
        base_parameters: dict,
        transient_result: dict,
        phase_index: int,
        phase_total: int,
    ) -> dict | None:
        """Calculates static results only at transient governing velocities.

        The transient Zugmodellanalyse determines the governing velocities.
        Static Wanderlast cases are then added only at those velocities.  This
        avoids a second full static speed search while still providing the
        reference cases required for Schwingbeiwert / transient-vs-static.
        """
        train = str(base_parameters.get("train", "HSLM-A1"))
        speeds = self._governing_speeds_from_result(transient_result)
        if not speeds:
            self.log.emit(
                f"[{train}] Keine maßgebende transiente Geschwindigkeit gefunden; "
                "statische Nachrechnung entfällt."
            )
            return None

        final_step = dict((base_parameters.get("search_steps") or [{}])[-1])
        static_results = [
            value
            for value in final_step.get(
                "selected_results",
                base_parameters.get("selected_results", []),
            )
            if str(value).strip().lower() != "acceleration"
        ]
        # A static reference is only useful if at least one static response is
        # stored.  If the last search step contained only acceleration, retain
        # displacement as the minimum comparison quantity.
        if not static_results:
            static_results = ["displacement"]

        static_settings = dict(final_step)
        static_settings["selected_results"] = list(static_results)

        parameters = dict(base_parameters)
        parameters.update({
            "analysis_type": "static",
            "analysis_name": "Statisch (Wanderlast)",
            "analysis_scope": "list",
            "speed_scan_mode": "fixed",
            "speed_values_kmh": list(speeds),
            "speed_kmh": float(speeds[0]),
            "speed_start_kmh": min(speeds),
            "speed_end_kmh": max(speeds),
            "selected_results": list(static_results),
            "time_step_mode": static_settings.get(
                "time_step_mode", parameters.get("time_step_mode", "auto")
            ),
            "spatial_substeps": int(static_settings.get(
                "spatial_substeps", parameters.get("spatial_substeps", 4)
            )),
            "max_dt_s": float(static_settings.get(
                "max_dt_s", parameters.get("max_dt_s", 0.002)
            )),
            "manual_dt_s": float(static_settings.get(
                "manual_dt_s", parameters.get("manual_dt_s", 0.001)
            )),
        })
        parameters["profile_settings"] = {
            key: {
                "time_step_mode": parameters["time_step_mode"],
                "spatial_substeps": parameters["spatial_substeps"],
                "max_dt_s": parameters["max_dt_s"],
                "manual_dt_s": parameters["manual_dt_s"],
                "selected_results": list(static_results),
            }
            for key in ("fast", "standard", "fine")
        }

        self.log.emit("")
        self.log.emit(
            f"[{train}] Statische Nachrechnung nur für maßgebende transiente "
            "Geschwindigkeit(en): "
            + ", ".join(f"{speed:g} km/h" for speed in speeds)
            + "."
        )

        child = AutoSpeedScanWorker(parameters)
        rows: list[dict] = []

        def forward_progress(message: str, value) -> None:
            local = 0 if value is None else max(0, min(100, int(value)))
            overall = int(
                ((phase_index - 1) + local / 100.0)
                / max(1, phase_total)
                * 100
            )
            self.progress.emit(
                f"{train} · stat. · maßgebend · {message}", overall
            )

        child.progress.connect(forward_progress)
        child.log.connect(
            lambda message: self.log.emit(f"[{train} stat. maßgebend] {message}")
        )

        for case_index, speed in enumerate(speeds, start=1):
            row = child._run_case(
                speed,
                "fine",
                case_index,
                len(speeds),
                stage_label="Statisch · maßgebender Lastfall",
                peak_only=False,
                settings_override=static_settings,
            )
            rows.append(row)

        displacement_peak = max(
            rows,
            key=lambda row: abs(required_metric(row, "displacement_z_mm")),
        )
        reaction_rows = [
            row for row in rows if row.get("reaction_force_kN") is not None
        ]
        reaction_peak = (
            max(
                reaction_rows,
                key=lambda row: abs(required_metric(row, "reaction_force_kN")),
            )
            if reaction_rows
            else None
        )
        cleanup = child._cleanup_completed_auto_series(rows)
        return {
            "train": train,
            "track": parameters.get("track"),
            "analysis_type": "static",
            "analysis_workflow": "governing_static",
            "governing_source": "transient",
            "governing_speeds_kmh": list(speeds),
            "fine_speeds": list(speeds),
            "final_speeds": list(speeds),
            "recommended_fine_speed_kmh": displacement_peak.get("speed_kmh"),
            "displacement_peak": displacement_peak,
            "acceleration_peak": None,
            "reaction_peak": reaction_peak,
            "display_rst": displacement_peak.get("rst_file"),
            "rows": rows,
            "cleanup": cleanup,
            "scan_mode": "governing_static",
        }

    def _run_static_after_dt_convergence(
        self,
        base_parameters: dict,
        transient_result: dict,
        phase_index: int,
        phase_total: int,
    ) -> dict:
        """Rechnet nach einer transienten Δt-Reihe genau EINEN statischen Fall.

        Der statische Wanderlastfall verwendet den Zeitschritt der physisch
        behaltenen transienten RST (gemäß ``RST behalten nach``). Damit stimmen
        die Lastpositionsabstände Δx = v·Δt für die spätere dyn./stat.-Auswertung
        überein. Es wird ausdrücklich KEINE statische Δt-Konvergenz gerechnet.
        """
        train = str(base_parameters.get("train", "HSLM-A1"))
        speed = float(
            transient_result.get(
                "recommended_fine_speed_kmh",
                base_parameters.get("speed_kmh", 0.0),
            )
        )
        comparison_dt = transient_result.get("static_comparison_dt_s")
        try:
            comparison_dt = float(comparison_dt)
        except (TypeError, ValueError):
            comparison_dt = None
        if comparison_dt is None or not math.isfinite(comparison_dt) or comparison_dt <= 0:
            values = [
                float(value)
                for value in transient_result.get("dt_values_s", [])
                if float(value) > 0
            ]
            if not values:
                raise RuntimeError(
                    "Nach der Δt-Konvergenz konnte kein gültiger Vergleichs-Δt "
                    "für die statische Nachrechnung bestimmt werden."
                )
            comparison_dt = min(values)

        static_results = [
            value
            for value in base_parameters.get("selected_results", [])
            if str(value).strip().lower() != "acceleration"
        ]
        if not static_results:
            static_results = ["displacement"]

        static_parameters = dict(base_parameters)
        static_parameters.update({
            "analysis_type": "static",
            "analysis_name": "Statisch (Wanderlast)",
            "analysis_types": ["static"],
            "analysis_scope": "single",
            "speed_scan_mode": "fixed",
            "speed_kmh": speed,
            "speed_values_kmh": [speed],
            "speed_start_kmh": speed,
            "speed_end_kmh": speed,
            "time_step_mode": "manual",
            "manual_dt_s": comparison_dt,
            "max_dt_s": comparison_dt,
            "dt_convergence_mode": False,
            "selected_results": list(static_results),
        })
        static_parameters.pop("dt_convergence_values_s", None)
        static_parameters["profile_settings"] = {
            key: {
                "time_step_mode": "manual",
                "spatial_substeps": int(static_parameters.get("spatial_substeps", 4)),
                "max_dt_s": comparison_dt,
                "manual_dt_s": comparison_dt,
                "selected_results": list(static_results),
            }
            for key in ("fast", "standard", "fine")
        }

        settings = {
            "name": "Statisch · Vergleich nach Δt-Konvergenz",
            "time_step_mode": "manual",
            "manual_dt_s": comparison_dt,
            "max_dt_s": comparison_dt,
            "spatial_substeps": int(static_parameters.get("spatial_substeps", 4)),
            "selected_results": list(static_results),
            "dt_convergence_mode": False,
        }

        self.log.emit("")
        self.log.emit(
            f"[{train}] Transiente Δt-Konvergenz abgeschlossen. "
            f"Statischer Schwesterfall wird genau einmal bei {speed:g} km/h "
            f"mit Δt={comparison_dt:.9g} s gerechnet (Δt der behaltenen "
            "transienten RST)."
        )

        child = AutoSpeedScanWorker(static_parameters)

        def forward_progress(message: str, value) -> None:
            local = 0 if value is None else max(0, min(100, int(value)))
            overall = int(
                ((phase_index - 1) + local / 100.0)
                / max(1, phase_total)
                * 100
            )
            self.progress.emit(
                f"{train} · stat. nach Δt-Konvergenz · {message}", overall
            )

        child.progress.connect(forward_progress)
        child.log.connect(
            lambda message: self.log.emit(
                f"[{train} stat. nach Δt-Konvergenz] {message}"
            )
        )

        row = child._run_case(
            speed,
            "fine",
            1,
            1,
            stage_label="Statisch · Vergleich nach Δt-Konvergenz",
            peak_only=False,
            settings_override=settings,
        )
        cleanup = child._cleanup_completed_auto_series([row])
        return {
            "train": train,
            "track": static_parameters.get("track"),
            "analysis_type": "static",
            "analysis_workflow": "dt_convergence_static_followup",
            "governing_source": "dt_convergence_transient",
            "comparison_speed_kmh": speed,
            "comparison_dt_s": comparison_dt,
            "fine_speeds": [speed],
            "final_speeds": [speed],
            "recommended_fine_speed_kmh": speed,
            "displacement_peak": row,
            "acceleration_peak": None,
            "reaction_peak": row if row.get("reaction_force_kN") is not None else None,
            "display_rst": row.get("rst_file"),
            "rows": [row],
            "cleanup": cleanup,
            "scan_mode": "dt_convergence_static_followup",
        }

    @Slot()
    def run(self) -> None:
        try:
            os.environ["MAPDL_EXECUTABLE"] = str(CONFIG.mapdl_executable)
            results: list[dict] = []
            analysis_types = [
                str(value).strip().lower()
                for value in self.parameters.get(
                    "analysis_types",
                    [self.parameters.get("analysis_type", "transient")],
                )
                if str(value).strip().lower() in {"transient", "static"}
            ]
            analysis_types = list(dict.fromkeys(analysis_types)) or ["transient"]
            workflow = str(self.parameters.get("analysis_workflow", "cases")).lower()
            static_governing_only = workflow == "search" and "static" in analysis_types
            dt_convergence_requested = (
                workflow == "cases"
                and (
                    bool(self.parameters.get("dt_convergence_mode", False))
                    or str(self.parameters.get("time_step_mode", "")).strip().lower() == "convergence"
                )
            )
            # Konvergenz darf weder statische noch dynamische Hauptresultate ändern.
            if dt_convergence_requested:
                if "transient" not in analysis_types:
                    raise ValueError("Δt-Konvergenz benötigt eine transiente Analyse.")
                if "static" in analysis_types:
                    self.log.emit("Δt-Konvergenz: Statisch wird nicht neu berechnet. Hauptresultate bleiben unverändert.")
                analysis_types = ["transient"]
            static_after_dt_convergence = False

            # Zugmodellanalyse: governing velocities are dynamic quantities.
            # Therefore the search itself is always transient. If static is
            # requested, only governing transient velocities are evaluated
            # statically afterwards.
            #
            # Δt-Konvergenz bleibt ausschließlich transient und unabhängig.
            if workflow == "search":
                jobs = [(train, "transient") for train in self.trains]
                phases_per_train = 2 if static_governing_only else 1
                total = len(self.trains) * phases_per_train
            elif static_after_dt_convergence:
                jobs = [(train, "transient") for train in self.trains]
                total = len(self.trains) * 2
            else:
                jobs = [
                    (train, analysis_type)
                    for train in self.trains
                    for analysis_type in analysis_types
                ]
                total = len(jobs)

            scope = str(
                self.parameters.get("analysis_scope", "single")
            ).lower()
            scan_mode = str(
                self.parameters.get("speed_scan_mode", "adaptive")
            ).lower()

            self.log.emit(
                ("Mehrmodell-Zugmodellanalyse gestartet: " if workflow == "search" else "Flexible Serienanalyse gestartet: ")
                + ", ".join(self.trains)
                + " · Analyseart(en): "
                + (
                    "dynamische Suche + statisch nur an maßgebenden Geschwindigkeiten"
                    if workflow == "search" and "static" in analysis_types
                    else ", ".join("dynamisch" if value == "transient" else "statisch" for value in analysis_types)
                )
            )
            if workflow == "search" and len(self.trains) > 1:
                self.log.emit(
                    f"{len(self.trains)} Zugmodelle werden strikt nacheinander mit derselben "
                    "Suchstrategie analysiert; Peaks werden für jedes Modell separat bestimmt."
                )

            if scope == "range":
                self.log.emit(
                    "Geschwindigkeitsbereich: "
                    f"{float(self.parameters.get('speed_start_kmh', 0.0)):g}–"
                    f"{float(self.parameters.get('speed_end_kmh', 0.0)):g} km/h · "
                    f"Modus {scan_mode}."
                )
            elif scope == "list":
                self.log.emit(
                    "Explizite Geschwindigkeiten: "
                    + ", ".join(
                        f"{float(value):g}"
                        for value in self.parameters.get(
                            "speed_values_kmh", []
                        )
                    )
                    + " km/h."
                )
            else:
                self.log.emit(
                    "Einzelgeschwindigkeit: "
                    f"{float(self.parameters.get('speed_kmh', 0.0)):g} km/h."
                )

            for job_index, (train, analysis_type) in enumerate(jobs, start=1):
                if workflow == "search":
                    phase_index = (job_index - 1) * (2 if static_governing_only else 1) + 1
                elif static_after_dt_convergence:
                    phase_index = (job_index - 1) * 2 + 1
                else:
                    phase_index = job_index
                index = phase_index
                model_parameters = dict(self.parameters)
                model_parameters["analysis_type"] = analysis_type
                model_parameters["analysis_name"] = (
                    "Transient (dynamisch)"
                    if analysis_type == "transient"
                    else "Statisch (Wanderlast)"
                )
                # Beschleunigung bleibt in der gemeinsamen GUI-Auswahl möglich,
                # wird für den statischen Teil aber konsequent ignoriert.
                if analysis_type == "static":
                    model_parameters["selected_results"] = [
                        value for value in model_parameters.get("selected_results", [])
                        if str(value).strip().lower() != "acceleration"
                    ]
                    for key, profile in dict(model_parameters.get("profile_settings", {})).items():
                        profile = dict(profile)
                        profile["selected_results"] = [
                            value for value in profile.get("selected_results", [])
                            if str(value).strip().lower() != "acceleration"
                        ]
                        model_parameters.setdefault("profile_settings", {})[key] = profile
                    cleaned_steps = []
                    for raw_step in model_parameters.get("search_steps", []):
                        step = dict(raw_step)
                        step["selected_results"] = [
                            value for value in step.get("selected_results", [])
                            if str(value).strip().lower() != "acceleration"
                        ]
                        cleaned_steps.append(step)
                    model_parameters["search_steps"] = cleaned_steps
                # Das aktive Profil des Benutzers bleibt für explizite
                # Einzel-/Listen-/Festbereichsfälle erhalten. Die adaptive
                # Suche wählt ihre Stufen fast/standard/fine ohnehin intern.
                active_mode = MODE_CODES[
                    mode_name(model_parameters.get("calculation_mode", "fine"))
                ]
                model_parameters.update({
                    "train": train,
                    "calculation_mode": active_mode,
                    "calculation_mode_name": "Einzelfälle",
                    # Serienlauf: globale results_master-Dateien erst EINMAL am
                    # Ende aktualisieren. Das vermeidet pro Zugmodell einen
                    # vollständigen rekursiven Scan des Ergebnisarchivs.
                    "_defer_master_refresh": True,
                })

                self.progress.emit(
                    f"{train} · {'dyn.' if analysis_type == 'transient' else 'stat.'} · {index}/{total} · Analyse wird vorbereitet ...",
                    int((index - 1) / max(1, total) * 100),
                )
                self.log.emit("")
                self.log.emit(
                    f"========== {train} · {'dynamisch' if analysis_type == 'transient' else 'statisch'} · {index}/{total} =========="
                )

                if scope == "range" and scan_mode == "adaptive":
                    child = AutoSpeedScanWorker(model_parameters)
                    child_result: list[dict] = []
                    child_error: list[str] = []

                    def forward_progress(
                        message: str,
                        value,
                        *,
                        _train=train,
                        _index=index,
                    ) -> None:
                        local = 0 if value is None else max(
                            0, min(100, int(value))
                        )
                        overall = int(
                            ((_index - 1) + local / 100.0)
                            / max(1, total)
                            * 100
                        )
                        self.progress.emit(
                            f"{_train} · {'dyn.' if analysis_type == 'transient' else 'stat.'} · {_index}/{total} · {message}",
                            overall,
                        )

                    def forward_log(
                        message: str,
                        *,
                        _train=train,
                        _index=index,
                    ) -> None:
                        self.log.emit(
                            f"[{_train} {'dyn.' if analysis_type == 'transient' else 'stat.'} {_index}/{total}] {message}"
                        )

                    child.progress.connect(forward_progress)
                    child.log.connect(forward_log)
                    child.finished.connect(
                        lambda value, store=child_result:
                        store.append(value)
                    )
                    child.failed.connect(
                        lambda message, store=child_error:
                        store.append(str(message))
                    )

                    # Direkter Aufruf im Batch-Thread: keine parallelen MAPDL-Läufe.
                    child.run()

                    if child_error:
                        raise RuntimeError(
                            f"{train} fehlgeschlagen: {child_error[-1]}"
                        )
                    if not child_result:
                        raise RuntimeError(
                            f"{train} wurde beendet, lieferte aber kein Ergebnis."
                        )
                    result = dict(child_result[-1])
                else:
                    result = self._run_explicit_model(
                        model_parameters,
                        index,
                        total,
                    )

                result["train"] = train
                result["analysis_type"] = analysis_type
                results.append(result)
                self.progress.emit(
                    f"{train} · {'dyn.' if analysis_type == 'transient' else 'stat.'} · {index}/{total} abgeschlossen",
                    int(index / max(1, total) * 100),
                )

                if workflow == "search" and static_governing_only:
                    static_phase_index = index + 1
                    static_result = self._run_static_governing_cases(
                        model_parameters,
                        result,
                        static_phase_index,
                        total,
                    )
                    if static_result is not None:
                        results.append(static_result)
                    self.progress.emit(
                        f"{train} · stat. · maßgebende Lastfälle · {static_phase_index}/{total} abgeschlossen",
                        int(static_phase_index / max(1, total) * 100),
                    )
                elif static_after_dt_convergence and analysis_type == "transient":
                    static_phase_index = index + 1
                    static_result = self._run_static_after_dt_convergence(
                        model_parameters,
                        result,
                        static_phase_index,
                        total,
                    )
                    results.append(static_result)
                    self.progress.emit(
                        f"{train} · stat. nach Δt-Konvergenz · {static_phase_index}/{total} abgeschlossen",
                        int(static_phase_index / max(1, total) * 100),
                    )

            if dt_convergence_requested:
                self.finished.emit({"models": results, "models_completed": len(results),
                    "selected_trains": list(self.trains), "analysis_workflow": "cases",
                    "analysis_types": ["transient"], "convergence_only": True})
                return
            master = _refresh_master(
                self.parameters["output_dir"],
                lambda message, _progress: self.log.emit(message),
                read_missing=False,
                export_xlsx=True,
            ) or {}

            root = analysis_root(self.parameters["output_dir"])
            root.mkdir(parents=True, exist_ok=True)
            summary_file = root / "selected_trains_batch_summary.json"

            serializable_models = []
            for result in results:
                displacement = result.get("displacement_peak") or {}
                acceleration = result.get("acceleration_peak") or {}
                serializable_models.append({
                    "train": result.get("train"),
                    "analysis_type": result.get("analysis_type", "transient"),
                    "uz_peak_speed_kmh": displacement.get("speed_kmh"),
                    "uz_peak_mm": displacement.get(
                        "displacement_z_mm",
                        displacement.get("displacement_mm"),
                    ),
                    "az_peak_speed_kmh": acceleration.get("speed_kmh"),
                    "az_peak_m_s2": acceleration.get("acceleration_m_s2"),
                    "fine_speeds_kmh": [
                        float(v) for v in result.get("fine_speeds", [])
                    ],
                    "governing_speeds_kmh": [
                        float(v) for v in result.get("governing_speeds_kmh", [])
                    ],
                    "speed_report_xlsx": result.get("speed_report_xlsx"),
                    "display_rst": result.get("display_rst"),
                })

            summary_payload = {
                "analysis": "selected_trains",
                "created_at": datetime.now().isoformat(timespec="seconds"),
                "models_completed": len(results),
                "selected_trains": list(self.trains),
                "analysis_types": list(analysis_types),
                "analysis_scope": scope,
                "speed_scan_mode": scan_mode,
                "speed_expression": self.parameters.get("speed_expression"),
                "selected_results": self.parameters.get("selected_results", []),
                "models": serializable_models,
                "master_csv": master.get("csv_path"),
                "master_xlsx": master.get("xlsx_path"),
            }
            summary_file.write_text(
                json.dumps(
                    summary_payload,
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            self.finished.emit({
                "models": results,
                "models_completed": len(results),
                "selected_trains": list(self.trains),
                "analysis_workflow": str(self.parameters.get("analysis_workflow", "cases")).lower(),
                "analysis_types": list(analysis_types),
                "master_csv": master.get("csv_path"),
                "master_xlsx": master.get("xlsx_path"),
                "summary_file": str(summary_file),
            })
        except Exception as error:
            if not isinstance(error, MAPDLPauseRequested):
                logging.getLogger("BridgeTool.Controller").exception("Serienanalyse: %s", error)
                self.log.emit(traceback.format_exc())
            self.failed.emit(str(error))


class ResultReaderWorker(QObject):
    """Liest die RST-Datei in einem Hintergrund-Thread aus."""

    progress = Signal(str, object)
    finished = Signal(object)
    failed = Signal(str)

    def __init__(
        self,
        parameters: dict,
        rst_file: Path,
        *,
        refresh_master_after_read: bool = False,
    ) -> None:
        super().__init__()
        self.parameters = parameters
        self.rst_file = rst_file
        self.refresh_master_after_read = bool(refresh_master_after_read)

    @Slot()
    def run(self) -> None:
        try:
            summary = read_cached_or_from_gui_parameters(
                self.parameters,
                rst_file=self.rst_file,
                progress_callback=self._forward_progress,
                include_stress=True,
                force_refresh=False,
            )
            if self.refresh_master_after_read:
                self._forward_progress(
                    "Master Results werden nach dem neuen Einzelfall aktualisiert ...",
                    98,
                )
                _refresh_master(
                    self.parameters.get("output_dir", self.rst_file.parent),
                    self._forward_progress,
                    read_missing=False,
                )
            self.finished.emit(summary)

        except Exception as error:
            self.failed.emit(str(error))

    def _forward_progress(
        self,
        message: str,
        progress: int | None,
    ) -> None:
        self.progress.emit(message, progress)


class MeshPreviewWorker(QObject):
    finished = Signal(object)
    failed = Signal(str)

    def __init__(self, model, cache, executable):
        super().__init__()
        self.model, self.cache, self.executable = model, cache, executable

    @Slot()
    def run(self):
        try:
            from models.mesh_preview import load_mesh
            self.finished.emit(load_mesh(self.model, self.cache, self.executable))
        except Exception as error:
            self.failed.emit(str(error))


class BridgeToolController(QObject):
    acceleration_decision_requested = Signal(object)

    def _confirm_acceleration(self, path, error):
        if QThread.currentThread() == self.thread():
            from result_series_dialog import confirm_acceleration
            return confirm_acceleration(self.window, path, error)
        request = {"path": path, "error": error, "event": threading.Event(), "approved": False}
        self.acceleration_decision_requested.emit(request)
        while not request["event"].wait(0.2):
            if QApplication.closingDown() or getattr(self, "_acceleration_shutdown", False):
                return False
        return request["approved"]

    @Slot(object)
    def _show_acceleration_decision(self, request):
        try:
            if not getattr(self, "_acceleration_shutdown", False):
                from result_series_dialog import confirm_acceleration
                request["approved"] = confirm_acceleration(self.window, request["path"], request["error"])
        finally:
            request["event"].set()

    """
    Verbindet die Benutzeroberfläche mit den Backend-Modulen.

    Implementiert:
    - Modellprüfung
    - Modalanalyse
    - APDL-Erzeugung
    - MAPDL-Berechnung
    - RST-Ergebnisauswertung
    - Excel-Export
    - PDF-Export
    - Animationsexport
    """

    def __init__(self, window) -> None:
        super().__init__(window)

        self.window = window
        self.logger = logging.getLogger("BridgeTool.Controller")

        # APDLGenerator benötigt MAPDL bereits vor dem eigentlichen Solverlauf,
        # wenn die reale Schienenknotentabelle noch erzeugt werden muss.
        # Deshalb den zentral konfigurierten Pfad für alle Erzeugungswege
        # (Einzelfall, Scan, Serie und manueller APDL-Export) bereitstellen.
        os.environ["MAPDL_EXECUTABLE"] = str(CONFIG.mapdl_executable)

        self.last_apdl_result: Optional[APDLGenerationResult] = None
        self.last_mapdl_result: Optional[MAPDLRunResult] = None
        self.last_result_summary: Optional[ResultSummary] = None
        self._loaded_result_parameters: Optional[dict] = None
        self._last_result_signature: tuple[str, int, int] | None = None
        self._last_rst_file: Optional[Path] = None
        self._last_result_case_key: (
            tuple[str, float, str, str, str] | None
        ) = None
        self._last_apdl_case_key: (
            tuple[str, float, str, str, str] | None
        ) = None
        self._active_case_directory: Optional[Path] = None

        self._mapdl_thread: Optional[QThread] = None
        self._mapdl_worker: Optional[MAPDLWorker] = None
        self._active_mapdl_request = None
        self._active_expected_result_sets: int | None = None
        self._active_run_parameters: dict = {}
        self._auto_scan_thread: Optional[QThread] = None
        self._auto_scan_worker: Optional[QObject] = None
        self._auto_scan_restore_fine_speed: float | None = None
        self._active_auto_scan_parameters: dict = {}

        self._mesh_preview_thread: Optional[QThread] = None
        self._mesh_preview_worker = None
        self._mesh_preview_message = ""
        self._result_thread: Optional[QThread] = None
        self._result_worker: Optional[ResultReaderWorker] = None
        self._lm71_queue_thread = None
        self._lm71_queue_worker = None
        self._modal_thread: Optional[QThread] = None
        self._modal_worker: Optional[ModalAnalysisWorker] = None
        self._modal_result_directory: Optional[Path] = None
        self._grafikstudio_dialog = None
        self._node_scan_dialog = None

        self._acceleration_shutdown = False
        self.acceleration_decision_requested.connect(self._show_acceleration_decision)
        install_acceleration_prompt(self._confirm_acceleration)
        self._connect_signals()
        set_shutdown_handler = getattr(self.window, "set_shutdown_handler", None)
        if callable(set_shutdown_handler):
            set_shutdown_handler(self.shutdown_for_exit)

    def load_model_mesh(self, *, manual=False):
        """Asynchronous, exclusive MAPDL preprocessing; no analysis is queued."""
        model_text = self.window.bridge_model_edit.text().strip()
        model = Path(model_text)
        if not model_text or not model.is_file():
            return
        if self.window._solver_ui_locked() or bridge_tool_mapdl_is_running():
            if manual:
                self.window.set_status("Bitte laufenden Vorgang zuerst beenden.", None)
            elif self._mesh_preview_thread is None:
                self.window.set_mesh_preview_status("APDL-Vorschau · FE-Netz später laden")
            return
        # A modeless studio or node scan can start its own worker. Do not
        # start an automatic solver session while either is open.
        studio = self._grafikstudio_dialog
        scan = self._node_scan_dialog
        if ((studio is not None and not studio._close_pending)
                or (scan is not None and (scan.worker is not None or scan.isVisible()))):
            if manual:
                self.window.set_status("Bitte Grafikstudio/Kontrollknoten zuerst schließen.", None)
            else:
                self.window.set_mesh_preview_status("APDL-Vorschau · FE-Netz später laden")
            return
        if not Path(CONFIG.mapdl_executable).is_file():
            self.window.set_mesh_preview_status("MAPDL nicht verfügbar · APDL-Vorschau")
            if manual:
                self.window.append_log("FE-Knoten: MAPDL nicht verfügbar.")
            return
        base = self.window.output_dir_edit.text().strip() or str(model.resolve().parent)
        cache = project_result_root(base) / "_cache" / "mesh_preview"
        self._mesh_preview_message = ""
        self._mesh_preview_model = model.resolve()
        self._mesh_path_widget_states = [(widget, widget.isEnabled()) for widget in
                                         (self.window.bridge_model_edit, self.window.output_dir_edit)]
        for widget, _ in self._mesh_path_widget_states:
            widget.setEnabled(False)
        thread = QThread(self)
        worker = MeshPreviewWorker(model.resolve(), cache, CONFIG.mapdl_executable)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.finished.connect(self._mesh_preview_finished)
        worker.failed.connect(self._mesh_preview_failed)
        worker.finished.connect(thread.quit)
        worker.failed.connect(thread.quit)
        thread.finished.connect(worker.deleteLater)
        thread.finished.connect(self._clear_mesh_preview_thread)
        thread.finished.connect(thread.deleteLater)
        self._mesh_preview_thread, self._mesh_preview_worker = thread, worker
        self.window.set_busy(True)
        self.window.set_mesh_preview_status("FE-Knoten werden mit MAPDL ermittelt …")
        self.window.set_status("FE-Netz wird eingelesen (ohne Lösungsberechnung) …", None)
        thread.start()

    @Slot(object)
    def _mesh_preview_finished(self, result):
        from models.mesh_preview import source_sha
        try:
            current = Path(self.window.bridge_model_edit.text().strip()).resolve()
            if current != result.model or source_sha(current) != result.source_sha:
                self._mesh_preview_message = "FE-Netz verworfen: Modell wurde geändert."
                return
            self.window.set_real_fe_nodes(result.nodes, source="MAPDL")
            self._mesh_preview_message = f"{len(result.nodes)} echte FE-Knoten geladen" + (" (Cache)" if result.cached else " (MAPDL)")
        except (OSError, ValueError) as error:
            self._mesh_preview_message = f"FE-Netzprüfung: {error}"

    @Slot(str)
    def _mesh_preview_failed(self, error):
        self._mesh_preview_message = "FE-Netzprüfung nicht verfügbar · APDL-Vorschau"
        self.window.set_mesh_preview_status(self._mesh_preview_message)
        self.window.append_log(f"FE-Knoten: {error}")

    @Slot()
    def _clear_mesh_preview_thread(self):
        self._mesh_preview_thread = self._mesh_preview_worker = None
        self.window.set_busy(False)
        for widget, enabled in self._mesh_path_widget_states:
            widget.setEnabled(enabled)
        message = self._mesh_preview_message or "FE-Netzprüfung beendet."
        if Path(self.window.bridge_model_edit.text().strip()).resolve() != self._mesh_preview_model:
            self.window._inspect_current_model()

        self.window.append_log(message)
        self.window.set_status(message, 0)

    def _mesh_preview_busy(self):
        if self._mesh_preview_thread is None:
            return False
        self.window.set_status("FE-Netz wird eingelesen. Bitte kurz warten.", None)
        return True

    def _queued_analysis_outcome(self, outcome: str) -> None:
        notify = getattr(self.window, "_queued_analysis_outcome", None)
        if callable(notify):
            notify(outcome)

    def _grafikstudio_busy(self) -> bool:
        dialog = getattr(self, "_grafikstudio_dialog", None)
        if dialog is None or (dialog.worker is None and dialog._close_pending):
            return False
        self.window.set_status("Grafikstudio ist geöffnet (ggf. ausgeblendet) oder beendet eine Hintergrundaufgabe. Bitte vor einem neuen Solver-Vorgang über Schließen beenden.", 0)
        return True

    def _grafikstudio_stopped(self) -> None:
        self.window.set_status("Grafikstudio geschlossen – Hintergrundaufgabe beendet.", 0)

    def start_queued_lm71(self, state, tasks, states):
        from models.mesh_variant import validate_variant_context
        validate_variant_context(Path(self.window.bridge_model_edit.text().strip()), Path(self.window.output_dir_edit.text().strip()))
        from models.lm71_queue import build_request
        from lm71_dialog import LM71Worker
        if self._grafikstudio_busy() or bridge_tool_mapdl_is_running() or any(t is not None for t in (self._lm71_queue_thread, self._mapdl_thread, self._auto_scan_thread, self._modal_thread, self._result_thread)):
            raise ValueError("Ein anderer Solver-Vorgang läuft noch.")
        import copy
        args = (copy.deepcopy(state), copy.deepcopy(tasks), dict(states), self.window.bridge_model_edit.text().strip(), self.window.output_dir_edit.text().strip(), CONFIG.mapdl_executable, _processor_count())
        clear_bridge_tool_analysis_stop()
        thread = QThread(self)
        if state['lm71'].get('beam_selection') is not None and state['lm71'].get('source') != 'manual':
            worker = LM71Worker(None, prepare=lambda progress,cancelled: build_request(*args,progress=progress,cancelled=cancelled))
        else:
            worker = LM71Worker(build_request(*args))
        worker.moveToThread(thread)
        self._lm71_queue_thread, self._lm71_queue_worker = thread, worker
        thread.started.connect(worker.run)
        worker.progress.connect(self._queued_lm71_progress)
        worker.succeeded.connect(self._queued_lm71_success)
        worker.failed.connect(self._queued_lm71_failed)
        worker.done.connect(thread.quit)
        thread.finished.connect(worker.deleteLater)
        thread.finished.connect(self._queued_lm71_finished)
        self.window.set_busy(True); self.window.set_analysis_running(True)
        thread.start()

    @Slot(str, int)
    def _queued_lm71_progress(self, message, percent):
        self.window.append_log(message); self.window.set_status(message, percent)

    @Slot(dict)
    def _queued_lm71_success(self, summary):
        self.window.append_log("LM71 abgeschlossen: " + str(Path(summary["directory"]) / (summary.get("excel_file") or "lm71_summary.json")))
        if summary.get("uz_warnings") or summary.get("section_warnings") or summary.get("excel_warning"):
            self.window.append_log("LM71: Warnungen – " + str(summary.get("uz_warnings", [])) + " " + str(summary.get("section_warnings", [])) + " " + str(summary.get("excel_warning", "")))
        self._queued_analysis_outcome("Abgeschlossen")

    @Slot(str)
    def _queued_lm71_failed(self, error):
        self.window.append_log("LM71: " + error)
        self._queued_analysis_outcome("Gestoppt" if self.window._queue_stop else "Fehler")

    @Slot()
    def _queued_lm71_finished(self):
        thread = self._lm71_queue_thread
        self._lm71_queue_thread = self._lm71_queue_worker = None
        if thread is not None: thread.deleteLater()
        clear_bridge_tool_analysis_stop()
        self.window.set_busy(False); self.window.set_analysis_running(False)

    def open_lm71(self) -> None:
        if self._mesh_preview_busy():
            return
        if self._grafikstudio_busy():
            return
        threads = (self._mapdl_thread, self._auto_scan_thread, self._modal_thread, self._result_thread, self._lm71_queue_thread)
        if bridge_tool_mapdl_is_running() or any(t is not None and t.isRunning() for t in threads):
            QMessageBox.information(self.window, "LM71", "Bitte den laufenden BridgeTool-Vorgang zuerst beenden.")
            return
        from lm71_dialog import LM71Dialog
        if not self.window._ensure_track_confirmation():
            return

        model = self.window.bridge_model_edit.text().strip()
        track = str(self.window.track_combo.currentData() or "track1")
        default_nodes = (662, 2134) if Path(model).name.lower() == "bruecke_voll.apdl" and track == "track1" else ()
        dialog = LM71Dialog(
            self.window, model=model, output=self.window.output_dir_edit.text().strip(),
            track=track, executable=Path(CONFIG.mapdl_executable),
            processors=_processor_count(), model_nodes=default_nodes,
        )
        dialog.exec()
        dialog.deleteLater()

    def open_grafikstudio(self) -> None:
        if self._mesh_preview_busy():
            return
        previous = self._grafikstudio_dialog
        if previous is not None and not previous._close_pending:
            from window_controls import restore_window
            restore_window(previous)
            return
        if self._grafikstudio_busy():
            return
        threads = (self._mapdl_thread, self._auto_scan_thread, self._modal_thread, self._result_thread, self._lm71_queue_thread)
        if bridge_tool_mapdl_is_running() or any(t is not None and t.isRunning() for t in threads):
            QMessageBox.information(self.window, "Grafikstudio", "Bitte den laufenden BridgeTool-Vorgang zuerst beenden.")
            return
        from grafikstudio_dialog import GrafikstudioDialog
        summary = self.last_result_summary
        rst = Path(summary.rst_file) if summary is not None else None
        base = self.window.output_dir_edit.text().strip()
        project = Path(base) if base else Path(self.window.bridge_model_edit.text().strip()).parent
        modal = self._modal_result_directory or project_result_root(project) / "modal_analysis"
        previous = self._grafikstudio_dialog
        if previous is not None:
            previous.deleteLater()
        dialog = GrafikstudioDialog(self.window, CONFIG.mapdl_executable, rst=rst,
            modal_dir=modal, project_dir=project, current_set=self.window.result_slider.value())
        self._grafikstudio_dialog = dialog
        dialog.background_stopped.connect(self._grafikstudio_stopped)
        # Keep the modeless dialog alive through minimize and background tasks.
        dialog.show()

    def shutdown_for_exit(self) -> bool:
        """Stop BridgeTool-owned MAPDL before the GUI is destroyed.

        No ANSYS license service is stopped.  Ending the MAPDL process tree is
        sufficient for the checked-out solver license to be returned.
        """
        if self._mesh_preview_thread is not None:
            self.window.append_log("FE-Netzprüfung läuft. Bitte nach ihrem Ende erneut schließen (max. 120 s).")
            self.window.set_status("FE-Netzprüfung läuft – bitte kurz warten.", None)
            return False
        scan = getattr(self, '_node_scan_dialog', None)
        if scan is not None and scan.worker is not None:
            scan._cancel()
            self.window.append_log("Kontrollknoten-Stopp angefordert. Bitte nach Ende des laufenden Lastfalls erneut schließen.")
            return False
        if scan is not None:
            scan._save_state()
        # Close an idle studio (including its native session) before exit.
        # Never destroy the parent of a running Grafikstudio QThread.
        studio = getattr(self, '_grafikstudio_dialog', None)
        if studio is not None and studio.worker is None and not studio._close_pending:
            studio.reject()
        if self._grafikstudio_busy():
            return False
        threads = (
            self._mapdl_thread,
            self._auto_scan_thread,
            self._modal_thread,
            self._result_thread,
            self._lm71_queue_thread,
        )
        active_thread = any(
            thread is not None and thread.isRunning()
            for thread in threads
        )
        mapdl_active = bridge_tool_mapdl_is_running()

        if active_thread or mapdl_active:
            confirm_shutdown = getattr(self.window, "confirm_shutdown", None)
            if callable(confirm_shutdown):
                if not bool(confirm_shutdown(mapdl_active=mapdl_active)):
                    return False
            else:
                # Kompatibilitäts-Fallback für ältere GUI-Versionen.
                text = (
                    "Eine MAPDL-Berechnung läuft noch.\n\n"
                    "Beim Beenden wird der BridgeTool-MAPDL-Prozess beendet und "
                    "die ANSYS-Lizenz freigegeben."
                    if mapdl_active
                    else
                    "Ein BridgeTool-Vorgang läuft noch. Beim Beenden wird er abgebrochen."
                )
                answer = QMessageBox.question(
                    self.window,
                    "BridgeTool beenden",
                    text,
                    QMessageBox.Yes | QMessageBox.No,
                    QMessageBox.No,
                )
                if answer != QMessageBox.Yes:
                    return False

        if self._lm71_queue_thread is not None and self._lm71_queue_thread.isRunning():
            self.window._request_analysis_queue_stop()
            self.window.append_log("LM71-Stopp angefordert. Bitte nach Ende des laufenden Schritts erneut schließen.")
            return False
        self._acceleration_shutdown = True
        try:
            terminated = terminate_bridge_tool_mapdl_processes(
                grace_seconds=3.0,
                log_callback=self.window.append_log,
            )
            if terminated:
                self.window.set_status(
                    "MAPDL beendet – ANSYS-Lizenz wird freigegeben",
                    100,
                )
        except Exception as exc:
            # Exiting BridgeTool must not be blocked by cleanup errors.  The
            # process registry only contains BridgeTool-owned PIDs, so no
            # unrelated ANSYS process is touched here.
            self.logger.exception("MAPDL konnte beim Beenden nicht sauber gestoppt werden.")
            self.window.append_log(
                f"WARNUNG beim Beenden von MAPDL: {exc}"
            )

        # Give workers a short chance to observe that MAPDL has gone away and
        # return from their blocking run() methods.  Never use QThread.terminate().
        for thread in threads:
            if thread is None or not thread.isRunning():
                continue
            thread.requestInterruption()
            thread.quit()
            thread.wait(1500)

        return True

    def _connect_signals(self) -> None:
        self.window.damping_changed.connect(self._on_damping_changed)
        self.window.modal_run_requested.connect(
            self.run_modal_analysis
        )
        self.window.mode_shape_requested.connect(self.open_mode_shape)
        self.window.mapdl_run_requested.connect(
            self.run_mapdl
        )
        self.window.auto_scan_requested.connect(
            self.run_auto_speed_scan
        )
        if hasattr(self.window, "batch_scan_requested"):
            self.window.batch_scan_requested.connect(
                self.run_hslm_a_batch_analysis
            )
        if hasattr(self.window, "analysis_stop_requested"):
            self.window.analysis_stop_requested.connect(
                self.request_analysis_stop
            )
        self.window.results_read_requested.connect(
            self.read_results
        )
        self.window.excel_export_requested.connect(
            self.export_excel
        )
        # Die aktuelle GUI besitzt keinen PDF-Export mehr.
        # Deshalb darf der Controller hier kein nicht vorhandenes
        # pdf_export_requested-Signal voraussetzen.
        self.window.animation_export_requested.connect(
            self.export_animation
        )
        self.window.displacement_combo.currentIndexChanged.connect(
            self._on_displacement_mode_changed
        )
        self.window.calculation_mode_combo.currentIndexChanged.connect(
            self._on_calculation_mode_changed
        )
        self.window.result_card_selected.connect(
            self._on_result_card_selected
        )
        self.window.result_step_changed.connect(
            self._on_result_step_changed
        )
        self.window.result_series_comparison_requested.connect(self.compare_result_series)
        if hasattr(self.window, "report_chart_requested"):
            self.window.report_chart_requested.connect(
                self.show_report_chart
            )
        if hasattr(self.window, "mapdl_open_result_requested"):
            self.window.mapdl_open_result_requested.connect(
                self.open_current_result_in_mapdl
            )
        if hasattr(self.window, "convergence_archive_requested"):
            self.window.convergence_archive_requested.connect(self.open_convergence_archive)
        if hasattr(self.window, "dt_convergence_chart_requested"):
            self.window.dt_convergence_chart_requested.connect(
                self.show_dt_convergence_chart
            )
        if hasattr(self.window, "result_cleanup_requested"):
            self.window.result_cleanup_requested.connect(
                self.cleanup_current_result_files
            )

    @staticmethod
    def _is_pause_message(message: str) -> bool:
        return str(message).strip().startswith(PAUSE_MESSAGE_PREFIX)

    @Slot()
    def request_analysis_stop(self) -> None:
        active = (
            (self._mapdl_thread is not None and self._mapdl_thread.isRunning())
            or (self._auto_scan_thread is not None and self._auto_scan_thread.isRunning())
            or (self._lm71_queue_thread is not None and self._lm71_queue_thread.isRunning())
        )
        if not active:
            self.window.append_log("Keine laufende Analyse zum Pausieren.")
            if hasattr(self.window, "set_analysis_running"):
                self.window.set_analysis_running(False)
            return

        if hasattr(self.window, "set_analysis_running"):
            self.window.set_analysis_running(True, stop_pending=True)
        self.window.set_status(
            "Stopp angefordert … aktueller Solver-Schritt wird sauber beendet",
            None,
        )
        request_bridge_tool_mapdl_stop(log_callback=self.window.append_log)

    @Slot(dict)
    def run_modal_analysis(self, parameters: dict) -> None:
        if self._mesh_preview_busy():
            return
        if self._grafikstudio_busy():
            return
        if self._modal_thread is not None:
            self.window.append_log("Eine Modalanalyse läuft bereits.")
            return
        self.window.set_busy(True)
        self.window.set_status("Modalanalyse wird gestartet …", 5)
        self.window.append_log("Modalanalyse wird mit Block Lanczos gestartet.")
        thread = QThread(self)
        worker = ModalAnalysisWorker(parameters)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.progress.connect(self._on_background_progress)
        worker.finished.connect(self._on_modal_finished)
        worker.failed.connect(self._on_modal_failed)
        worker.finished.connect(thread.quit)
        worker.failed.connect(thread.quit)
        thread.finished.connect(worker.deleteLater)
        thread.finished.connect(thread.deleteLater)
        thread.finished.connect(self._clear_modal_thread)
        self._modal_thread = thread
        self._modal_worker = worker
        thread.start()

    @Slot(object)
    def _on_modal_finished(self, result: dict) -> None:
        self._modal_result_directory = Path(result["result_directory"])
        self.window.show_modal_results(
            result["rows"], result["csv_file"], result["result_directory"],
            result.get("characteristics", {}),
            model_hash=result.get("model_hash", ""),
        )
        self.window.append_log(
            f"Modalanalyse abgeschlossen: {len(result['rows'])} Eigenfrequenzen."
        )
        self.window.set_status("Modalanalyse abgeschlossen", 100)
        self.window.set_busy(False)

    @Slot(str)
    def _on_modal_failed(self, message: str) -> None:
        self.window.append_log(f"FEHLER Modalanalyse: {message}")
        self.window.modal_status_label.setText(f"Modalanalyse fehlgeschlagen: {message}")
        self.window.set_status("Modalanalyse fehlgeschlagen", 0)
        self.window.set_busy(False)

    @Slot()
    def _clear_modal_thread(self) -> None:
        self._modal_thread = None
        self._modal_worker = None

    @Slot(int, str)
    def open_mode_shape(self, mode: int, result_directory: str) -> None:
        if self._mesh_preview_busy():
            return
        if self._grafikstudio_busy():
            return
        if bridge_tool_mapdl_is_running():
            self.window.append_log("Laufende MAPDL-Berechnung zuerst beenden.")
            return
        try:
            directory = (
                Path(result_directory)
                if result_directory
                else self._modal_result_directory
            )
            if directory is None:
                raise RuntimeError("Zuerst eine Modalanalyse ausführen.")
            script, _process = launch_mode_shape(
                CONFIG.mapdl_executable, directory, mode
            )
            self.window.append_log(
                f"Eigenform {mode} wird in MAPDL geöffnet: {script}"
            )
            self.window.append_log("Automatische GUI-Neuzeichnung versucht; Diagnose: bt_view_status.txt im APDL-Ordner. Falls nötig: /INPUT,paper_view,inp im MAPDL-Befehlsfeld.")
        except Exception as error:
            QMessageBox.critical(
                self.window, "Eigenform konnte nicht geöffnet werden", str(error)
            )

    @Slot(int)
    def _on_displacement_mode_changed(
        self,
        _index: int,
    ) -> None:
        """
        Schaltet TOTAL/Ux/Uy/Uz sofort aus dem letzten Ergebniscache um.

        Es wird weder die RST-Datei erneut geöffnet noch SMISC neu gelesen.
        """
        summary = self.last_result_summary
        if summary is None:
            self.window._update_displacement_card_title()
            return

        mode = str(
            self.window.displacement_combo.currentData()
            or "TOTAL"
        ).upper()

        peak = summary.displacement_peaks.get(mode)
        if peak is None:
            return

        self.window.update_displacement_result(
            title=str(peak["title"]),
            maximum_mm=float(peak["maximum_mm"]),
            result_set=int(peak["result_set"]),
            time_s=float(peak["time_s"]),
            node_id=(
                int(peak["node_id"])
                if peak["node_id"] is not None
                else None
            ),
        )

        self.window.set_result_step(
            int(peak["result_set"])
        )

        self.window.set_status(
            f"{peak['name']} aus Cache angezeigt.",
            100,
        )

    @Slot()
    def _on_damping_changed(self) -> None:
        self._invalidate_result_cache("Dämpfung geändert")
        self._loaded_result_parameters = None
        self.last_apdl_result = None
        self.last_mapdl_result = None
        self._last_apdl_case_key = None
        self._active_case_directory = None

    @Slot(int)
    def _on_calculation_mode_changed(self, _index: int) -> None:
        """
        Verhindert, dass ein RST-Pfad des zuvor gewählten Ausgabemodus
        (z. B. Schnellscan) nach dem Wechsel zu Fein weiterverwendet wird.
        """
        self._invalidate_result_cache(
            "Berechnungsmodus wurde gewechselt"
        )
        self.last_mapdl_result = None
        self._last_apdl_case_key = None
        self._active_case_directory = None

    @Slot(str)
    def _on_result_card_selected(
        self,
        result_key: str,
    ) -> None:
        summary = self.last_result_summary
        if summary is None:
            return

        mode = str(
            self.window.displacement_combo.currentData()
            or "TOTAL"
        ).upper()
        displacement_peak = summary.displacement_peaks.get(mode, {})

        set_mapping = {
            "displacement": displacement_peak.get("result_set"),
            "acceleration": summary.acceleration_result_set,
            "stress": summary.stress_result_set,
            "reaction": summary.reaction_force_result_set,
            "axial": summary.beam_axial_force_result_set,
            "shear_y": summary.beam_shear_force_y_result_set,
            "shear_z": summary.beam_shear_force_z_result_set,
            "moment_y": summary.beam_bending_moment_y_result_set,
            "moment_z": summary.beam_bending_moment_z_result_set,
            "torsion": summary.beam_torsional_moment_result_set,
        }

        result_set = set_mapping.get(result_key)
        if result_set is None:
            return

        self.window.set_result_step(int(result_set))
        self.window.set_status(
            f"Zu Set {int(result_set)} gesprungen.",
            100,
        )

    @Slot(int)
    def _on_result_step_changed(
        self,
        result_set: int,
    ) -> None:
        summary = self.last_result_summary
        if summary is None:
            return

        index = max(
            0,
            min(
                int(result_set) - 1,
                summary.number_of_result_sets - 1,
            ),
        )

        mode = str(
            self.window.displacement_combo.currentData()
            or "TOTAL"
        ).upper()

        history = summary.displacement_history_mm.get(mode)
        displacement_mm = (
            float(history[index])
            if history is not None and index < len(history)
            else None
        )

        time_s = (
            float(summary.result_times_s[index])
            if index < len(summary.result_times_s)
            else 0.0
        )

        self.window.update_result_step_display(
            result_set=index + 1,
            time_s=time_s,
            displacement_mm=displacement_mm,
            number_of_sets=summary.number_of_result_sets,
        )

    @staticmethod
    def _case_key(
        parameters: dict,
    ) -> tuple[str, float, str, str]:
        """Physischer Lastfallschlüssel – unabhängig vom Suchschritt."""
        train = str(
            parameters.get("train_code", parameters.get("train", ""))
        ).strip().upper()
        train = train.replace("HSLM-", "").replace("HSLM_", "")

        return (
            train,
            float(parameters.get("speed_kmh", 0.0)),
            str(parameters.get("track", parameters.get("track_name", "")))
            .strip()
            .lower(),
            str(parameters.get("analysis_type", "transient")).strip().lower(),
        )

    @staticmethod
    def _required_saved_results(parameters: dict) -> set[str]:
        """Ermittelt die für das aktive, frei editierbare Profil nötigen OUTRES-Kategorien."""
        mode = str(parameters.get("calculation_mode", "fine")).strip().lower()
        # Explicit settings on the concrete Lastfall always win.  This is
        # essential for user-defined search steps, which deliberately share a
        # neutral compatibility mode token.
        resolved = dict(parameters)
        if "selected_results" not in resolved:
            resolved = _parameters_for_profile(parameters, mode)
        selected = {
            str(value).strip().lower()
            for value in resolved.get("selected_results", [])
            if str(value).strip()
        }
        if not selected:
            # Legacy-Fallback, falls ein altes Projekt noch keine Ergebnisauswahl kennt.
            return set(output_categories(resolved, {
                "fast": ("NSOL",),
                "standard": ("NSOL", "RSOL"),
                "fine": ("NSOL", "RSOL", "ESOL"),
            }.get(str(resolved.get("calculation_mode", "fine")), ("NSOL",))))

        # NSOL und direkte Beschleunigung A werden getrennt gespeichert.
        required = {"NSOL"}
        if "reaction" in selected:
            required.add("RSOL")
        if selected & {
            "stress", "axial", "shear_y", "shear_z",
            "moment_y", "moment_z", "torsion",
        }:
            required.add("ESOL")
        return set(output_categories(resolved, required))

    @classmethod
    def _requested_effective_dt(cls, parameters: dict) -> float | None:
        """Bestimmt den tatsächlich geforderten Zeitschritt des Lastfalls.

        Für die Wiederverwendung ist der *reale* Δt entscheidend, nicht der
        Name eines Suchschritts. Bei automatischer Zeitschrittwahl wird der
        reale FE-Schienenknoten-Cache verwendet, sofern er bereits existiert.
        """
        time_mode = str(parameters.get("time_step_mode", "auto")).strip().lower()
        if time_mode == "manual":
            try:
                value = float(parameters.get("manual_dt_s"))
            except (TypeError, ValueError):
                return None
            return value if value > 0 else None

        try:
            speed_kmh = float(parameters.get("speed_kmh", 0.0))
            n_s = max(1, int(parameters.get("spatial_substeps", 1)))
            max_dt = float(parameters.get("max_dt_s", 0.002))
        except (TypeError, ValueError):
            return None
        if speed_kmh <= 0 or max_dt <= 0:
            return None

        model_value = parameters.get("bridge_model")
        model_path = Path(model_value) if model_value else None
        track = str(parameters.get("track", "track1"))
        if model_path is None or not model_path.is_file():
            return None
        try:
            rail_coordinates = resolve_rail_coordinates(model_path, track, require_confirmed=True)
        except APDLGeneratorError:
            return None

        # Nur der reale FE-Knoten-Cache wird hier verwendet. Eine grobe
        # Keypoint-Geometrie könnte einen zu großen Δt vortäuschen und damit
        # einen tatsächlich gröberen Altfall fälschlich freigeben.
        tolerance = 1e-4
        try:
            identity = hashlib.sha256()
            identity.update(str(model_path.resolve()).encode("utf-8"))
            identity.update(model_path.read_bytes())
            identity.update(repr((rail_coordinates, tolerance)).encode("utf-8"))
            cache_file = (
                project_result_root(parameters.get("output_dir", model_path.parent))
                / "_cache"
                / "rail_nodes"
                / identity.hexdigest()[:24]
                / f"{model_path.stem}_{track}_rail_nodes.csv"
            )
            if not cache_file.is_file():
                return None
            rails = read_rail_nodes(cache_file, rail_coordinates, tolerance)
            stations = rails[0].stations
            minimum = min(
                right - left for left, right in zip(stations, stations[1:])
            )
            mesh_dt = float(minimum) / (n_s * (speed_kmh / 3.6))
            return min(mesh_dt, max_dt)
        except (OSError, ValueError, APDLGeneratorError, IndexError):
            return None

    @classmethod
    def _legacy_result_metadata(
        cls,
        apdl_file: Path,
        parameters: dict,
    ) -> dict:
        """Sammelt Wiederverwendungs-Metadaten auch aus älteren Lastfällen.

        Alte/migrierte Fälle besitzen häufig keine ``run_*_transient.json``
        mehr, obwohl RST, ``*_results.json`` und History vollständig sind.
        Diese Funktion rekonstruiert genau die Informationen, die für die
        sichere Superset-/Δt-Prüfung benötigt werden.
        """
        data: dict = {}

        generation_json = Path(apdl_file).with_suffix(".json")
        if generation_json.is_file():
            try:
                loaded = json.loads(generation_json.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                loaded = {}
            if isinstance(loaded, dict):
                data.update(loaded)

        directory = Path(apdl_file).parent
        matching_rst: Path | None = None
        for rst in sorted(directory.glob("*.rst")):
            try:
                meta = case_metadata(directory, rst)
                if cls._case_key(meta) != cls._case_key(parameters):
                    continue
            except (TypeError, ValueError, KeyError):
                continue
            matching_rst = rst
            for key, value in meta.items():
                data.setdefault(key, value)
            break

        # APDL selbst ist eine verlässliche Quelle für OUTRES und Δt, auch
        # wenn die dazugehörige Erzeugungs-JSON bei einer Migration fehlt.
        if Path(apdl_file).is_file():
            try:
                apdl_text = Path(apdl_file).read_text(
                    encoding="utf-8", errors="replace"
                )
            except OSError:
                apdl_text = ""
            if apdl_text:
                if "dt_s" not in data:
                    match = re.search(
                        r"!\s*Zeitschrittweite:\s*([0-9.eE+\-]+)\s*s",
                        apdl_text,
                        flags=re.IGNORECASE,
                    )
                    if match:
                        try:
                            data["dt_s"] = float(match.group(1))
                        except ValueError:
                            pass
                if not data.get("saved_results"):
                    categories = {
                        match.group(1).upper()
                        for match in re.finditer(
                            r"^\s*OUTRES\s*,\s*(NSOL|RSOL|ESOL|A)\s*,\s*(?:LAST|ALL|[1-9]\d*)\b",
                            apdl_text,
                            flags=re.IGNORECASE | re.MULTILINE,
                        )
                    }
                    if categories:
                        data["saved_results"] = sorted(categories)

        if matching_rst is not None:
            # ResultSummary liefert einen zweiten Nachweis dafür, welche
            # Ergebnisarten tatsächlich erfolgreich ausgewertet wurden.
            results_json = matching_rst.with_name(
                f"{matching_rst.stem}_results.json"
            )
            result_data: dict = {}
            if results_json.is_file():
                try:
                    loaded = json.loads(results_json.read_text(encoding="utf-8"))
                except (OSError, ValueError, TypeError):
                    loaded = {}
                if isinstance(loaded, dict):
                    result_data = loaded

            if "dt_s" not in data:
                times = result_data.get("result_times_s")
                if isinstance(times, list) and len(times) >= 2:
                    try:
                        diffs = [
                            float(b) - float(a)
                            for a, b in zip(times, times[1:])
                            if float(b) > float(a)
                        ]
                    except (TypeError, ValueError):
                        diffs = []
                    if diffs:
                        data["dt_s"] = min(diffs)

            saved = {
                str(value).strip().upper()
                for value in data.get("saved_results", [])
                if str(value).strip()
            }
            # Eine gültige Verschiebung im ResultSummary beweist NSOL.
            try:
                if float(result_data.get("maximum_displacement_mm")) >= 0:
                    saved.add("NSOL")
            except (TypeError, ValueError):
                pass
            try:
                reaction = result_data.get("maximum_reaction_force_kN")
                if reaction is not None and float(reaction) >= 0:
                    saved.add("RSOL")
            except (TypeError, ValueError):
                pass
            beam_keys = (
                "maximum_beam_stress_mpa",
                "maximum_axial_force_kN",
                "maximum_shear_force_y_kN",
                "maximum_shear_force_z_kN",
                "maximum_bending_moment_y_kNm",
                "maximum_bending_moment_z_kNm",
                "maximum_torsional_moment_kNm",
            )
            for key in beam_keys:
                try:
                    value = result_data.get(key)
                    if value is not None and float(value) >= 0:
                        saved.add("ESOL")
                        break
                except (TypeError, ValueError):
                    continue
            if saved:
                data["saved_results"] = sorted(saved)

            # History CSV ist ein Fallback für sehr alte Results ohne
            # result_times_s im JSON.
            if "dt_s" not in data:
                history = matching_rst.with_name(
                    f"{matching_rst.stem}_history.csv"
                )
                if history.is_file():
                    try:
                        with history.open(
                            "r", encoding="utf-8-sig", newline=""
                        ) as handle:
                            reader = csv.DictReader(handle)
                            first = next(reader, None)
                            second = next(reader, None)
                        if first and second:
                            dt = float(second["time_s"]) - float(first["time_s"])
                            if dt > 0:
                                data["dt_s"] = dt
                    except (OSError, KeyError, TypeError, ValueError):
                        pass

        return data

    @classmethod
    def _preserve_existing_finer_timestep(
        cls,
        parameters: dict,
        apdl_files: list[Path] | tuple[Path, ...],
    ) -> tuple[dict, float | None, float | None]:
        """Bewahrt bei notwendiger Neuberechnung die feinste vorhandene Δt-Auflösung.

        Ein vorhandener RST kann wegen fehlender OUTRES-Kategorien (z. B. RSOL)
        nicht wiederverwendbar sein, obwohl seine Zeitdiskretisierung feiner als
        die aktuell angeforderte ist. In diesem Fall darf die Neuberechnung die
        alte feinere Zeitauflösung nicht verschlechtern.

        Rückgabe: (angepasste Parameter, vorhandenes feinstes Δt, aktuell
        gefordertes effektives Δt).
        """
        resolved = dict(parameters)
        requested_dt = cls._requested_effective_dt(resolved)
        stored_dts: list[float] = []

        seen: set[str] = set()
        for apdl in apdl_files:
            path = Path(apdl)
            key = str(path.resolve()) if path.exists() else str(path)
            if key in seen:
                continue
            seen.add(key)
            try:
                metadata = cls._legacy_result_metadata(path, resolved)
                value = float(metadata.get("dt_s"))
            except (TypeError, ValueError, OSError):
                continue
            if value > 0 and math.isfinite(value):
                stored_dts.append(value)

        if not stored_dts:
            return resolved, None, requested_dt

        finest_existing_dt = min(stored_dts)
        # Nur verschärfen, niemals lockern. Ist der aktuelle Wunsch bereits
        # feiner, bleibt er unverändert.
        target_dt = (
            min(finest_existing_dt, requested_dt)
            if requested_dt is not None and requested_dt > 0
            else finest_existing_dt
        )

        time_mode = str(resolved.get("time_step_mode", "auto")).strip().lower()
        if time_mode == "manual":
            try:
                current = float(resolved.get("manual_dt_s", target_dt))
            except (TypeError, ValueError):
                current = target_dt
            resolved["manual_dt_s"] = min(current, target_dt) if current > 0 else target_dt
            resolved["max_dt_s"] = resolved["manual_dt_s"]
        else:
            try:
                current_max = float(resolved.get("max_dt_s", target_dt))
            except (TypeError, ValueError):
                current_max = target_dt
            resolved["max_dt_s"] = min(current_max, target_dt) if current_max > 0 else target_dt

        return resolved, finest_existing_dt, requested_dt

    def _preserve_single_case_resolution(self, parameters: dict) -> dict:
        """Apply the same no-coarsening rule to the manual APDL/run buttons."""
        if parameters.get('dt_convergence_mode') or parameters.get('time_step_mode') == 'convergence':
            return parameters
        paths = self._portable_case_files(parameters, '*.apdl')
        expected = self._expected_apdl_path(parameters)
        resolved, finest, desired = self._preserve_existing_finer_timestep(parameters,[expected,*paths])
        if finest is not None and (desired is None or finest < desired*(1-1e-9)):
            self.window.append_log(f"Feinere vorhandene Zeitauflösung bleibt erhalten: Δt ≤ {finest:.9g} s.")
        return resolved

    @classmethod
    def _apdl_settings_compatible(
        cls,
        apdl_file: Path,
        parameters: dict,
    ) -> bool:
        """Prüft echte Ergebnis-Superset- und Zeitauflösungs-Kompatibilität.

        Ein vorhandener Lastfall wird wiederverwendet, wenn
        1) alle aktuell benötigten OUTRES-Kategorien vorhanden sind und
        2) sein tatsächlicher Δt gleich oder kleiner als der aktuell geforderte
           effektive Δt ist.

        Suchschritt-/Profilnamen sind dabei vollständig irrelevant.
        """
        parameters = dict(parameters)
        data = cls._legacy_result_metadata(Path(apdl_file), parameters)
        if not data or not damping_compatible(apdl_file, data, parameters):
            return False
        # A run at the same speed/track name is not necessarily the same
        # physical load case after a model or track definition change.
        try:
            from models.track_detection import REFERENCE_SHA
            model = Path(parameters["bridge_model"])
            model_sha = hashlib.sha256(model.read_bytes()).hexdigest()
            coords = resolve_rail_coordinates(model, parameters.get("track", "track1"), require_confirmed=True)
            stored_sha = data.get("model_sha256")
            stored_coords = data.get("rail_coordinates")
            if stored_sha is not None and stored_sha != model_sha:
                return False
            if stored_coords is not None and [tuple(c) for c in stored_coords] != coords:
                return False
            # Legacy output without model/track proof is accepted only for
            # the exact bridge originally supported by the software.
            if model_sha != REFERENCE_SHA and (stored_sha is None or stored_coords is None):
                return False
        except (OSError, ValueError, TypeError, KeyError, APDLGeneratorError):
            return False
        if parameters.get("analysis_type", "transient") == "transient" and parameters.get("damping_model_hash"):
            if data.get("damping_model_hash") != parameters["damping_model_hash"]:
                return False

        required_results = cls._required_saved_results(parameters)
        stored_results = {
            str(value).strip().upper()
            for value in data.get("saved_results", [])
            if str(value).strip()
        }
        if not required_results.issubset(stored_results):
            return False

        try:
            stored_dt = float(data.get("dt_s"))
            if not (stored_dt > 0):
                stored_dt = None
        except (TypeError, ValueError):
            stored_dt = None

        desired_dt = cls._requested_effective_dt(parameters)
        if stored_dt is not None and desired_dt is not None:
            return stored_dt <= desired_dt * (1.0 + 1e-6)

        # Falls der reale FE-Knoten-Cache noch nicht verfügbar ist, wird für
        # neuere Metadaten konservativ auf n_s und Δt_max zurückgegriffen.
        desired_time_mode = str(
            parameters.get("time_step_mode", "auto")
        ).strip().lower()
        stored_time_mode = str(data.get("time_step_mode", "auto")).strip().lower()

        if desired_time_mode == "manual":
            try:
                desired_manual = float(parameters.get("manual_dt_s"))
            except (TypeError, ValueError):
                return False
            if stored_dt is not None:
                return stored_dt <= desired_manual * (1.0 + 1e-6)
            return False

        if stored_time_mode == "auto":
            try:
                stored_ns = max(1, int(data.get("spatial_substeps")))
                stored_max_dt = float(data.get("max_dt_s"))
                desired_ns = max(1, int(parameters.get("spatial_substeps", 1)))
                desired_max_dt = float(parameters.get("max_dt_s", 0.002))
            except (TypeError, ValueError):
                return False
            return (
                stored_ns >= desired_ns
                and stored_max_dt <= desired_max_dt * (1.0 + 1e-6)
            )

        # Manuell erzeugter Altfall ohne bestimmbaren tatsächlichen Δt kann
        # nicht sicher als feiner eingestuft werden.
        return False

    def _invalidate_result_cache(self, reason: str) -> None:
        self.last_result_summary = None
        self._last_result_signature = None
        self._last_rst_file = None
        self._last_result_case_key = None
        self._active_convergence_archive = None
        self.window.append_log(
            f"Ergebniscache wurde verworfen: {reason}"
        )

    @staticmethod
    def _case_file_labels(
        parameters: dict,
    ) -> tuple[str, str, str]:
        train = str(parameters["train"])
        speed_kmh = float(parameters["speed_kmh"])
        track = str(parameters["track"])

        safe_train = (
            train.upper()
            .replace("HSLM-", "")
            .replace(" ", "_")
        )
        speed_label = f"{speed_kmh:g}".replace(".", "_")

        return safe_train, speed_label, track

    @staticmethod
    def _safe_path_part(value: object) -> str:
        """Erzeugt einen Windows-kompatiblen Bestandteil für Ordnernamen."""
        text = re.sub(r'[<>:"/\\|?*]+', "_", str(value).strip())
        text = re.sub(r"\s+", "_", text)
        text = re.sub(r"_+", "_", text).strip(" ._")
        return text or "Unbekannt"

    @classmethod
    def _case_directory_prefix(cls, parameters: dict) -> str:
        train = cls._safe_path_part(
            parameters.get("train_code", parameters.get("train", "Zug"))
        )
        speed = float(parameters.get("speed_kmh", 0.0))
        speed_label = f"{speed:g}".replace(".", "_")
        track = cls._safe_path_part(
            parameters.get("track", parameters.get("track_name", "Gleis"))
        )
        analysis_type = cls._safe_path_part(
            parameters.get("analysis_type", "transient")
        )
        calculation_mode = str(
            parameters.get("calculation_mode", "fine")
        ).strip().lower()
        mode_labels = {
            "fast": "schnellscan",
            "schnellscan": "schnellscan",
            "standard": "standard",
            "fine": "fein",
            "fein": "fein",
        }
        mode_label = cls._safe_path_part(
            mode_labels.get(calculation_mode, calculation_mode)
        ).lower()
        return (
            f"{train}_v{speed_label}_{track}_{analysis_type}_{mode_label}"
        )

    @classmethod
    def _create_case_directory(cls, parameters: dict) -> Path:
        directory = new_case_directory(parameters)
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    @classmethod
    def _selected_case_directory(cls, parameters: dict) -> Path:
        return selected_case_directory(parameters)

    @classmethod
    def _directory_matches_case(
        cls,
        directory: Path,
        parameters: dict,
    ) -> bool:
        """
        Erkennt einen Lastfall anhand seiner internen JSON-Metadaten.

        Dadurch bleibt ein kompletter Ergebnisordner auch nach Verschieben
        oder Umbenennen lesbar. Der Ordnername dient nur als Rückfalllösung
        für ältere Lastfälle ohne JSON-Zusammenfassung.
        """
        expected = cls._case_key(parameters)

        for json_file in directory.glob("*.json"):
            if (
                json_file.name.endswith(".completed.json")
                or json_file.name.endswith(".bridgetool_cache.json")
                or json_file.name.endswith("_results.json")
            ):
                continue

            try:
                data = json.loads(json_file.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                continue

            if not isinstance(data, dict):
                continue

            try:
                actual = cls._case_key(data)
            except (TypeError, ValueError):
                continue

            if actual == expected:
                return True

        info = physical_case_info(directory)
        if info:
            return info[1].removeprefix("HSLM-").upper() == expected[0] and info[2:4] == expected[1:3] and directory.resolve() == new_case_directory(parameters).resolve()
        prefix = cls._case_directory_prefix(parameters)
        return directory.name == prefix

    @classmethod
    def _portable_case_files(
        cls,
        parameters: dict,
        pattern: str,
    ) -> list[Path]:
        """
        Sucht passende Dateien rekursiv im festgelegten Ergebnisordner.

        Ein verschobener Lastfall darf in einem Unterordner liegen; absolute
        Pfade aus einer früheren Programmsitzung werden nicht benötigt.
        """
        new = new_case_directory(parameters)
        selected = selected_case_directory(parameters)
        directories = [new, selected, *legacy_directories(parameters)]
        directories = list(dict.fromkeys(directories))
        candidates = []
        for directory in directories:
            for path in directory.glob(pattern):
                if not path.is_file():
                    continue
                if path.suffix.lower() == ".rst":
                    meta = case_metadata(directory, path)
                    try:
                        matches = cls._case_key(meta) == cls._case_key(parameters)
                    except (ValueError, KeyError, TypeError):
                        matches = False
                elif path.suffix.lower() == ".apdl":
                    train, speed, track = cls._case_file_labels(parameters)
                    matches = path.name == f"run_{train}_{speed}kmh_{track}_{parameters.get('analysis_type', 'transient')}.apdl"
                else:
                    matches = cls._directory_matches_case(directory, parameters)
                if matches:
                    candidates.append(path)
        return candidates

    @classmethod
    def _expected_rst_path(
        cls,
        parameters: dict,
    ) -> Path:
        directory = cls._selected_case_directory(parameters)
        return directory / f"{case_job_name(parameters, directory)}.rst"

    @classmethod
    def _expected_apdl_path(
        cls,
        parameters: dict,
    ) -> Path:
        safe_train, speed_label, track = cls._case_file_labels(
            parameters
        )
        return cls._selected_case_directory(parameters) / (
            f"run_{safe_train}_{speed_label}kmh_{track}_"
            f"{parameters.get('analysis_type', 'transient')}.apdl"
        )

    # ------------------------------------------------------------------
    # APDL
    # ------------------------------------------------------------------

    def _handle_apdl_success(
        self,
        result: APDLGenerationResult,
    ) -> None:
        generated_file = Path(result.generated_apdl)

        self.window.append_log(
            "APDL-Datei erfolgreich erzeugt:"
        )
        self.window.append_log(str(generated_file))
        self.window.append_log(
            f"Zugmodell: {result.train}"
        )
        self.window.append_log(
            "Analyseart: "
            + (
                "Statisch (Wanderlast)"
                if result.analysis_type == "static"
                else "Transient (dynamisch)"
            )
        )
        self.window.append_log(
            f"Geschwindigkeit: {result.speed_kmh:g} km/h"
        )
        self.window.append_log(
            f"Zeitschrittweite: {result.dt_s:.9f} s"
        )
        self.window.append_log(
            f"Anzahl der Achsen: {result.axles}"
        )
        self.window.append_log(
            f"Ergebniszeitschritte: {result.time_steps}"
        )

        output_level = getattr(result, "output_level", None)
        saved_results = getattr(result, "saved_results", None)

        if output_level is not None:
            self.window.append_log(
                "Berechnungseinstellungen wurden auf den Lastfall angewendet."
            )

        if saved_results is not None:
            self.window.append_log(
                "Gespeicherte Ergebnisse: "
                + ", ".join(saved_results)
            )

        if output_level is None or saved_results is None:
            self.window.append_log(
                "HINWEIS: Eine ältere apdl_generator.py-Version ist aktiv."
            )

        if result.summary_file:
            self.window.append_log(
                f"Zusammenfassung: {result.summary_file}"
            )

        self.window.set_status(
            "APDL erfolgreich erzeugt",
            100,
        )

    # ------------------------------------------------------------------
    # MAPDL
    # ------------------------------------------------------------------

    @Slot(dict)
    def run_auto_speed_scan(self, parameters: dict) -> None:
        if self._mesh_preview_busy():
            return
        if self._grafikstudio_busy():
            return
        if self._mapdl_thread is not None or self._auto_scan_thread is not None:
            self.window.append_log("Eine MAPDL-Berechnung läuft bereits.")
            return

        clear_bridge_tool_analysis_stop()
        self._invalidate_result_cache(
            "Zugmodellanalyse wurde gestartet"
        )
        self._active_auto_scan_parameters = dict(parameters)
        if hasattr(self.window, "set_analysis_running"):
            self.window.set_analysis_running(True)
        self.window.set_busy(True)

        if str(parameters.get("analysis_type", "transient")).lower() == "static":
            self.window.append_log(
                "Statische Zugmodellanalyse: Beschleunigung wird nicht bewertet; "
                "maßgebend sind Uz und – falls ausgewählt – die Auflagerreaktion. "
                "Die Geschwindigkeit wirkt hier nicht als dynamischer Resonanzparameter."
            )

        scan_mode = str(parameters.get("speed_scan_mode", "adaptive")).lower()
        start = float(parameters.get("speed_start_kmh", 0.0))
        end = float(parameters.get("speed_end_kmh", start))
        search_steps = parameters.get("search_steps")
        if (
            str(parameters.get("analysis_workflow", "")).lower() == "search"
            and isinstance(search_steps, list)
            and search_steps
        ):
            self.window.set_status(
                "Zugmodellanalyse wird vorbereitet ...",
                0,
            )
            step_text = " → ".join(
                f"Schritt {index + 1}: Δv={float(step.get('speed_step_kmh', 0.0)):g}"
                for index, step in enumerate(search_steps)
            )
            self.window.append_log(
                "Mehrstufige Zugmodellanalyse gestartet: "
                f"{start:g}–{end:g} km/h · {step_text} km/h."
            )
        elif scan_mode == "fixed":
            step = float(parameters.get("speed_step_kmh", 1.0))
            self.window.set_status(
                "Fester Geschwindigkeitsscan wird vorbereitet ...",
                0,
            )
            self.window.append_log(
                "Fester Geschwindigkeitsscan gestartet: "
                f"{start:g}–{end:g} km/h / Δv={step:g} km/h."
            )
        else:
            coarse = float(parameters.get("speed_coarse_step_kmh", 18.0))
            standard = float(parameters.get("speed_standard_step_kmh", 6.0))
            fine = float(parameters.get("speed_fine_step_kmh", 1.0))
            self.window.set_status(
                "Adaptive Geschwindigkeitsanalyse wird vorbereitet ...",
                0,
            )
            self.window.append_log(
                "Adaptive Folge gestartet: "
                f"{start:g}–{end:g} km/h · "
                f"{coarse:g} → {standard:g} → {fine:g} km/h."
            )

        thread = QThread(self)
        worker = AutoSpeedScanWorker(parameters)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.progress.connect(self._on_background_progress)
        worker.log.connect(self.window.append_log)
        worker.finished.connect(self._on_auto_scan_finished)
        worker.failed.connect(self._on_auto_scan_failed)
        worker.finished.connect(thread.quit)
        worker.failed.connect(thread.quit)
        thread.finished.connect(worker.deleteLater)
        thread.finished.connect(thread.deleteLater)
        thread.finished.connect(self._clear_auto_scan_thread)
        self._auto_scan_thread = thread
        self._auto_scan_worker = worker
        thread.start()

    @Slot(object)
    def _on_auto_scan_finished(self, result: dict) -> None:
        recommended = float(result["recommended_fine_speed_kmh"])
        displacement = result["displacement_peak"]
        acceleration = result.get("acceleration_peak")
        reaction = result.get("reaction_peak")
        analysis_type = str(result.get("analysis_type", "transient")).lower()
        fine_speeds = [float(value) for value in result.get("fine_speeds", [])]

        self.window.speed_spin.setValue(recommended)

        self.window.set_busy(False)
        if hasattr(self.window, "set_analysis_running"):
            self.window.set_analysis_running(False)
        self.window.set_status(
            "Zugmodellanalyse abgeschlossen",
            100,
        )
        self.window.append_log("Zugmodellanalyse abgeschlossen.")
        scan_mode = str(result.get("scan_mode", "adaptive")).lower()
        peak_label = (
            "Mehrstufige Suche"
            if scan_mode == "configurable"
            else ("Fester Scan" if scan_mode == "fixed" else "Adaptive Suche")
        )
        self.window.append_log(
            f"Endgültiger Uz-Peak ({peak_label}): "
            f"{displacement['speed_kmh']:g} km/h, "
            f"{displacement['displacement_z_mm']:.6f} mm"
        )
        if acceleration is not None:
            self.window.append_log(
                f"Endgültiger Az-Peak ({peak_label}): "
                f"{acceleration['speed_kmh']:g} km/h, "
                f"{acceleration['acceleration_m_s2']:.6f} m/s²"
            )
        if reaction is not None:
            self.window.append_log(
                f"Endgültiger R-Peak ({peak_label}): "
                f"{reaction['speed_kmh']:g} km/h, "
                f"{float(reaction['reaction_force_kN']):.6f} kN"
            )
        if fine_speeds:
            self.window.append_log(
                "Endgültig ausgewertete Geschwindigkeit(en): "
                + ", ".join(f"{value:g} km/h" for value in fine_speeds)
            )
        if result.get("master_csv"):
            self.window.append_log(f"Master CSV: {result['master_csv']}")
        if result.get("master_xlsx"):
            self.window.append_log(f"Master Excel: {result['master_xlsx']}")

        if scan_mode == "fixed":
            description = (
                f"Der feste Geschwindigkeitsscan mit {len(fine_speeds)} "
                "Geschwindigkeit(en) ist abgeschlossen."
            )
        elif scan_mode == "configurable":
            steps = list(result.get("search_steps", []))
            description = (
                "Die mehrstufige Zugmodellanalyse ist abgeschlossen: "
                + " → ".join(
                    f"{step.get('name', f'Schritt {index + 1}')} "
                    f"(Δv={float(step.get('speed_step_kmh', 0.0)):g} km/h)"
                    for index, step in enumerate(steps)
                )
            )
        else:
            active = self._active_auto_scan_parameters
            description = (
                "Die adaptive Geschwindigkeitsanalyse ist abgeschlossen: "
                f"{float(active.get('speed_coarse_step_kmh', 18.0)):g} → "
                f"{float(active.get('speed_standard_step_kmh', 6.0)):g} → "
                f"{float(active.get('speed_fine_step_kmh', 1.0)):g} km/h."
            )

        metric_lines = [f"Uz-Peak: {displacement['speed_kmh']:g} km/h"]
        if acceleration is not None:
            metric_lines.append(
                f"Az-Peak: {acceleration['speed_kmh']:g} km/h"
            )
        if reaction is not None:
            metric_lines.append(
                f"R-Peak: {reaction['speed_kmh']:g} km/h"
            )
        if analysis_type == "static":
            metric_lines.append(
                "Hinweis: Bei statischer Wanderlast ist die Geschwindigkeit "
                "kein dynamischer Resonanzparameter; sie parametrisiert die "
                "Lastpositionen/Abtastung."
            )

        if not getattr(self.window, "_queue_active", False):
            self.window._show_compact_message(
                QMessageBox.Information,
                "Zugmodellanalyse abgeschlossen",
                (
                    description + "\n\n"
                    + "\n".join(metric_lines) + "\n"
                    + f"Berechnet: {', '.join(f'{v:g} km/h' for v in fine_speeds) if fine_speeds else '—'}\n\n"
                    + "Das Ergebnis am maßgebenden Uz-Peak wird jetzt automatisch geöffnet."
                ),
            )

        peak_rst = Path(str(result.get("display_rst", displacement["rst_file"]))).resolve()
        if not peak_rst.is_file():
            self.window.append_log(
                "Automatische Ergebnisanzeige übersprungen: "
                f"Peak-RST nicht gefunden: {peak_rst}"
            )
            self.window.set_status(
                "Analyse abgeschlossen – Peak-RST nicht gefunden",
                100,
            )
            self._queued_analysis_outcome("Fehler")
            return

        self._auto_scan_restore_fine_speed = recommended

        bridge_model = self.window.bridge_model_edit.text().strip()
        read_request = dict(self._active_auto_scan_parameters)
        read_request.update({
            "result_directory": str(peak_rst.parent),
            "output_dir": str(peak_rst.parent),
            "bridge_model": (
                bridge_model
                if bridge_model and Path(bridge_model).is_file()
                else ""
            ),
            "train": result.get(
                "train",
                read_request.get("train", "HSLM-A1"),
            ),
            "speed_kmh": recommended,
            "displacement_mode": (
                "Z"
                if scan_mode != "fixed"
                else str(read_request.get("displacement_mode", "TOTAL"))
            ),
            "displacement_name": (
                "Verschiebung Uz"
                if scan_mode != "fixed"
                else str(
                    read_request.get(
                        "displacement_name",
                        "Gesamtverschiebung",
                    )
                )
            ),
            "calculation_mode": "fine",
            "open_existing_result": True,
        })

        self.window.append_log(
            "Ergebnis am maßgebenden Uz-Peak wird automatisch angezeigt: "
            f"{peak_rst}"
        )
        self.read_results(read_request)
    @Slot(str)
    def _on_auto_scan_failed(self, message: str) -> None:
        self._queued_analysis_outcome("Gestoppt" if self._is_pause_message(message) else "Fehler")
        if self._is_pause_message(message):
            clean = message.split(":", 1)[1].strip() if ":" in message else message
            self.window.append_log(f"Zugmodellanalyse pausiert: {clean}")
            self.window.set_status("Zugmodellanalyse pausiert – ▶ Fortsetzen", None)
            self.window.set_busy(False)
            if hasattr(self.window, "set_analysis_running"):
                self.window.set_analysis_running(False, paused=True)
            return
        self.window.append_log(
            f"FEHLER bei automatischer Zugmodellanalyse: {message}"
        )
        self.window.set_status("Automatische Zugmodellanalyse fehlgeschlagen", 0)
        self.window.set_busy(False)
        if hasattr(self.window, "set_analysis_running"):
            self.window.set_analysis_running(False)
        self.logger.error("Automatische Zugmodellanalyse: %s", message)

    @Slot()
    def _clear_auto_scan_thread(self) -> None:
        self._auto_scan_thread = None
        self._auto_scan_worker = None

    @Slot(dict)
    def run_hslm_a_batch_analysis(self, parameters: dict) -> None:
        if self._mesh_preview_busy():
            return
        if self._grafikstudio_busy():
            return
        """Startet die frei gewählte Zug-/Geschwindigkeitsserie nacheinander."""
        if self._mapdl_thread is not None or self._auto_scan_thread is not None:
            self.window.append_log("Eine MAPDL-/Serienanalyse läuft bereits.")
            return

        analysis_types = [
            str(value).strip().lower()
            for value in parameters.get(
                "analysis_types",
                [parameters.get("analysis_type", "transient")],
            )
            if str(value).strip().lower() in {"transient", "static"}
        ]
        analysis_types = list(dict.fromkeys(analysis_types))
        if not analysis_types:
            self.window.append_log("Keine gültige Analyseart ausgewählt.")
            self.window.set_status("Serienanalyse nicht verfügbar", 0)
            return

        selected = list(
            parameters.get("selected_trains")
            or [parameters.get("train", "HSLM-A1")]
        )
        workflow = str(parameters.get("analysis_workflow", "cases")).lower()
        workflow_title = "Zugmodellanalyse" if workflow == "search" else "Serienanalyse"
        clear_bridge_tool_analysis_stop()
        self._invalidate_result_cache(
            f"{workflow_title} wurde gestartet"
        )
        if hasattr(self.window, "set_analysis_running"):
            self.window.set_analysis_running(True)
        self.window.set_busy(True)
        self.window.set_status(
            f"{workflow_title} wird vorbereitet ...",
            0,
        )
        self.window.append_log(
            f"{workflow_title} gestartet: "
            + ", ".join(str(value) for value in selected)
            + ". Vorhandene vollständige RST-Dateien werden wiederverwendet."
        )
        if workflow == "search" and len(selected) > 1:
            self.window.append_log(
                f"Mehrmodell-Suche: {len(selected)} Zugmodelle werden nacheinander bearbeitet; "
                "jedes Modell erhält seine eigenen maßgebenden Uz/Az/R-Geschwindigkeiten."
            )
        convergence_combined = (
            len(analysis_types) > 1
            and "transient" in analysis_types
            and "static" in analysis_types
            and (
                bool(parameters.get("dt_convergence_mode", False))
                or str(parameters.get("time_step_mode", "")).strip().lower() == "convergence"
            )
        )
        if "static" in analysis_types:
            self.window.append_log(
                "Statische Wanderlastserie: Jede Zugposition wird unabhängig "
                "gelöst; eine physikalische Beschleunigung wird nicht ausgewertet."
            )
        if convergence_combined:
            self.window.append_log("Δt-Konvergenz: ausschließlich transiente Konvergenzreihe; statische Hauptresultate bleiben unverändert.")
        elif len(analysis_types) > 1:
            self.window.append_log(
                "Kombinierte Analyse: transient und statisch werden nacheinander "
                "berechnet und getrennt gespeichert."
            )

        thread = QThread(self)
        worker = HSLMABatchAnalysisWorker(parameters)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.progress.connect(self._on_background_progress)
        worker.log.connect(self.window.append_log)
        worker.finished.connect(self._on_hslm_a_batch_finished)
        worker.failed.connect(self._on_hslm_a_batch_failed)
        worker.finished.connect(thread.quit)
        worker.failed.connect(thread.quit)
        thread.finished.connect(worker.deleteLater)
        thread.finished.connect(thread.deleteLater)
        thread.finished.connect(self._clear_auto_scan_thread)
        self._auto_scan_thread = thread
        self._auto_scan_worker = worker
        thread.start()

    @Slot(object)
    def _on_hslm_a_batch_finished(self, result: dict) -> None:
        self.window.set_busy(False)
        if hasattr(self.window, "set_analysis_running"):
            self.window.set_analysis_running(False)
        workflow = str(result.get("analysis_workflow", "cases")).lower()
        workflow_title = "Zugmodellanalyse" if workflow == "search" else "Serienanalyse"
        self.window.set_status(f"{workflow_title} abgeschlossen", 100)

        models = list(result.get("models", []))
        selected = list(result.get("selected_trains", []))
        completed_trains = list(dict.fromkeys(
            str(model.get("train", "")) for model in models if str(model.get("train", ""))
        ))
        self.window.append_log("")
        self.window.append_log(
            f"{workflow_title} abgeschlossen: {len(completed_trains)}/"
            f"{max(1, len(selected) or len(completed_trains))} Zugmodell(e)."
        )
        for model in models:
            train = model.get("train", "HSLM-A?")
            analysis_type = str(model.get("analysis_type", "transient")).lower()
            kind = "dyn." if analysis_type == "transient" else "stat."
            displacement = model.get("displacement_peak", {}) or {}
            acceleration = model.get("acceleration_peak", {}) or {}
            reaction = model.get("reaction_peak", {}) or {}
            fine_speeds = model.get("fine_speeds", [])
            line = (
                f"{train} · {kind}: Uz {float(displacement.get('speed_kmh', 0.0)):g} km/h"
            )
            if analysis_type == "transient" and acceleration:
                line += f" · Az {float(acceleration.get('speed_kmh', 0.0)):g} km/h"
            if reaction:
                line += f" · R {float(reaction.get('speed_kmh', 0.0)):g} km/h"
            if fine_speeds:
                line += " · Lastfälle " + ", ".join(f"{float(v):g} km/h" for v in fine_speeds)
            self.window.append_log(line)
            if model.get("dt_convergence_xlsx"):
                self.window.append_log(
                    f"{train} · Δt-Konvergenz-Excel: {model['dt_convergence_xlsx']}"
                )

        if result.get("master_csv"):
            self.window.append_log(f"Master CSV: {result['master_csv']}")
        if result.get("master_xlsx"):
            self.window.append_log(f"Master Excel: {result['master_xlsx']}")
        if result.get("summary_file"):
            self.window.append_log(f"Serienübersicht: {result['summary_file']}")

        if result.get("convergence_only"):
            self.window._refresh_result_browser()
            body = "Δt-Konvergenz abgeschlossen. Die Hauptresultate und Master-Tabellen wurden nicht geändert."
        elif workflow == "search":
            body = (
                f"{len(completed_trains)} Zugmodell(e) vollständig analysiert.\n\n"
                "• Mehrstufige Suchstrategie je Zugmodell abgeschlossen\n"
                "• Maßgebende Geschwindigkeiten separat bestimmt\n"
                "• Gemeinsame Master-Tabelle aktualisiert"
            )
        else:
            body = (
                f"{len(completed_trains)} Zugmodell(e) vollständig bearbeitet.\n\n"
                "• Ausgewählte Geschwindigkeit(en) / Scan abgeschlossen\n"
                "• Vorhandene Ergebnisse wiederverwendet, soweit möglich\n"
                "• Gemeinsame Master-Tabelle aktualisiert"
            )

        if getattr(self.window, "_queue_active", False):
            self._queued_analysis_outcome("Abgeschlossen")
        else:
            self.window._show_compact_message(
                QMessageBox.Information,
                f"{workflow_title} abgeschlossen",
                body,
            )

    @Slot(str)
    def _on_hslm_a_batch_failed(self, message: str) -> None:
        self._queued_analysis_outcome("Gestoppt" if self._is_pause_message(message) else "Fehler")
        if self._is_pause_message(message):
            clean = message.split(":", 1)[1].strip() if ":" in message else message
            self.window.append_log(f"Serienanalyse pausiert: {clean}")
            self.window.append_log(
                "Bereits abgeschlossene RST-Dateien bleiben erhalten; beim Fortsetzen werden sie wiederverwendet."
            )
            self.window.set_status("Serienanalyse pausiert – ▶ Fortsetzen", None)
            self.window.set_busy(False)
            if hasattr(self.window, "set_analysis_running"):
                self.window.set_analysis_running(False, paused=True)
            return
        self.window.append_log(
            f"FEHLER bei Serienanalyse: {message}"
        )
        self.window.append_log(
            "Bereits abgeschlossene RST-Dateien bleiben erhalten. "
            "Die Serienanalyse kann erneut gestartet und fortgesetzt werden."
        )
        self.window.set_status("Serienanalyse unterbrochen", 0)
        self.window.set_busy(False)
        if hasattr(self.window, "set_analysis_running"):
            self.window.set_analysis_running(False)
        self.logger.error("Serienanalyse: %s", message)

    @Slot(dict)
    def run_mapdl(self, parameters: dict) -> None:
        if self._mesh_preview_busy():
            return
        if self._grafikstudio_busy():
            return
        if self._mapdl_thread is not None or self._auto_scan_thread is not None:
            self.window.append_log(
                "MAPDL läuft bereits."
            )
            return

        generated_apdl = self._resolve_generated_apdl(parameters)

        if generated_apdl is None:
            # "Analyse starten" soll ein echter Ein-Klick-Ablauf sein:
            # fehlt für den aktuellen Lastfall eine passende APDL-Datei, wird
            # sie automatisch erzeugt und anschließend direkt gerechnet.
            self.window.append_log(
                "Keine passende APDL-Datei vorhanden; sie wird automatisch erzeugt."
            )
            self.window.set_status(
                "APDL wird automatisch erzeugt ...",
                5,
            )
            try:
                parameters = self._preserve_single_case_resolution(parameters)
                case_directory = self._create_case_directory(parameters)
                generation_parameters = dict(parameters)
                generation_parameters["output_dir"] = str(case_directory)
                generation_parameters.setdefault(
                    "mapdl_number_of_processors",
                    _processor_count(parameters),
                )
                if not generation_parameters.get("mapdl_executable"):
                    generation_parameters["mapdl_executable"] = str(
                        CONFIG.mapdl_executable
                    )
                generation = generate_from_gui_parameters(
                    generation_parameters
                )
            except Exception as error:
                self._handle_error(
                    "APDL konnte für den Einzelfall nicht erzeugt werden.",
                    error,
                )
                return

            self.last_apdl_result = generation
            self._last_apdl_case_key = self._case_key(parameters)
            self._active_case_directory = case_directory
            generated_apdl = Path(generation.generated_apdl)
            self._handle_apdl_success(generation)

        expected_result_sets = self._resolve_expected_result_sets(
            generated_apdl
        )

        # MAPDL arbeitet direkt im Ordner der zuvor erzeugten APDL-Datei.
        # Es wird keine zweite APDL-Kopie im Projekt- oder Ergebnisordner
        # angelegt.
        case_apdl = generated_apdl.resolve()
        case_directory = case_apdl.parent

        run_parameters = dict(parameters)
        run_parameters["output_dir"] = str(case_directory)
        self._active_case_directory = case_directory

        request = create_request_from_gui_parameters(
            run_parameters,
            case_apdl,
            executable=CONFIG.mapdl_executable,
            number_of_processors=_processor_count(run_parameters),
        )
        self._active_mapdl_request = request
        self._active_expected_result_sets = expected_result_sets
        self._active_run_parameters = run_parameters

        existing_status = inspect_existing_result(
            request=request,
            # A newly generated APDL may request extra OUTRES categories even
            # when the set count is unchanged. Do not reuse the older RST.
            expected_result_sets=expected_result_sets,
            require_fresh_result=True,
        )

        if not existing_status.is_complete:
            legacy = selected_case_directory(parameters)
            if legacy != case_directory and legacy != new_case_directory(parameters):
                legacy_parameters = dict(parameters, output_dir=str(legacy))
                legacy_request = create_request_from_gui_parameters(
                    legacy_parameters, self._expected_apdl_path(parameters),
                    executable=CONFIG.mapdl_executable,
                    number_of_processors=_processor_count(legacy_parameters))
                legacy_status = inspect_existing_result(
                    request=legacy_request, expected_result_sets=None,
                    require_fresh_result=False)
                legacy_apdl = self._expected_apdl_path(legacy_parameters)
                if (
                    legacy_status.is_complete
                    and legacy_apdl.is_file()
                    and self._apdl_settings_compatible(legacy_apdl, parameters)
                ):
                    self.window.append_log(
                        "Vorhandenes kompatibles Legacy-Ergebnis wird ohne Neuberechnung gelesen."
                    )
                    legacy_parameters["_refresh_master_after_read"] = True
                    self.read_results(legacy_parameters)
                    return

        # Alte, noch nicht fertig berechnete APDL-Dateien besitzen eventuell
        # noch keine BridgeTool-Restart-Marker. Vollständige Alt-RST bleiben
        # unverändert wiederverwendbar; nur ein tatsächlich neu zu rechnender
        # transienter Fall wird einmal mit der aktuellen Restart-Struktur neu
        # erzeugt.
        if (
            not existing_status.is_complete
            and str(parameters.get("analysis_type", "transient")).lower() == "transient"
        ):
            try:
                apdl_text = case_apdl.read_text(encoding="utf-8", errors="replace")
            except OSError:
                apdl_text = ""
            restart_ready = (
                "BRIDGETOOL_LOADSTEP" in apdl_text
                and "RESCONTROL,DEFINE,-100,LAST,-1,,6" in apdl_text.upper()
            )
            if not restart_ready:
                target_directory = new_case_directory(parameters)
                target_directory.mkdir(parents=True, exist_ok=True)
                generation_parameters = dict(parameters)
                generation_parameters["output_dir"] = str(target_directory)
                generation_parameters.setdefault(
                    "mapdl_number_of_processors",
                    _processor_count(parameters),
                )
                if not generation_parameters.get("mapdl_executable"):
                    generation_parameters["mapdl_executable"] = str(CONFIG.mapdl_executable)
                generation = generate_from_gui_parameters(generation_parameters)
                self.last_apdl_result = generation
                self._last_apdl_case_key = self._case_key(parameters)
                self._active_case_directory = target_directory
                self.window.append_log(
                    "APDL für sicheren Stop/Fortsetzen-Modus wurde mit Restart-Checkpoints neu erzeugt."
                )
                self.run_mapdl(parameters)
                return

        resume_available = mapdl_resume_available(request, case_apdl)

        if existing_status.is_complete:
            if (
                existing_status.actual_sets is not None
                and existing_status.expected_sets is not None
            ):
                self.window.append_log(
                    "RST-Vollständigkeitsprüfung bestanden: "
                    f"{existing_status.actual_sets}/{existing_status.expected_sets} "
                    "Ergebnissätze."
                )
            else:
                self.window.append_log("RST-Vollständigkeitsprüfung bestanden.")
            self.window.append_log(
                "MAPDL wird automatisch übersprungen; "
                "Ergebnisse werden direkt gelesen."
            )
            self.window.set_status(
                "Vorhandenes Ergebnis wird verwendet",
                100,
            )
            run_parameters = dict(run_parameters)
            run_parameters["_refresh_master_after_read"] = True
            self.read_results(run_parameters)
            return

        elif existing_status.state == "incomplete":
            self.window.append_log(
                "Vorhandene RST-Datei ist unvollständig:"
            )
            self.window.append_log(existing_status.message)
            if resume_available:
                self.window.append_log(
                    "Pausierter MAPDL-Restart erkannt; Fortsetzung ab gespeichertem Checkpoint wird versucht."
                )
            else:
                self.window.append_log(
                    "Kein gültiger Restart-Checkpoint vorhanden; MAPDL wird vollständig neu gestartet."
                )

        elif existing_status.state == "unverified":
            self.window.append_log(
                "Vorhandene RST-Datei konnte nicht sicher als vollständig bestätigt werden:"
            )
            self.window.append_log(existing_status.message)
            self.window.append_log(
                "MAPDL wird aus Sicherheitsgründen vollständig neu gestartet."
            )

        elif existing_status.state == "corrupt":
            self.window.append_log(
                "Vorhandene RST-Datei ist beschädigt oder nicht lesbar:"
            )
            self.window.append_log(existing_status.message)
            self.window.append_log(
                "MAPDL wird vollständig neu gestartet."
            )

        elif existing_status.state == "outdated":
            self.window.append_log(
                existing_status.message
            )
            self.window.append_log(
                "MAPDL wird mit der aktuellen APDL-Datei neu gestartet."
            )

        target_directory = new_case_directory(parameters)
        if case_directory.resolve() != target_directory.resolve():
            new_parameters = dict(parameters, output_dir=str(target_directory))
            new_parameters.setdefault(
                "mapdl_number_of_processors",
                _processor_count(parameters),
            )
            if not new_parameters.get("mapdl_executable"):
                new_parameters["mapdl_executable"] = str(
                    CONFIG.mapdl_executable
                )
            generation = generate_from_gui_parameters(new_parameters)
            self.last_apdl_result = generation
            self._last_apdl_case_key = self._case_key(parameters)
            self.run_mapdl(parameters)
            return

        clear_bridge_tool_analysis_stop()
        self._invalidate_result_cache(
            "MAPDL-Neuberechnung wurde gestartet"
        )

        if hasattr(self.window, "set_analysis_running"):
            self.window.set_analysis_running(True)
        self.window.set_busy(True)
        self.window.set_status(
            "MAPDL wird vorbereitet ...",
            5,
        )
        self.window.append_log(
            "MAPDL-Berechnung wird gestartet:"
        )
        self.window.append_log(f"Lastfallordner: {case_directory}")
        self.window.append_log(str(case_apdl))

        thread = QThread(self)
        worker = MAPDLWorker(
            parameters=run_parameters,
            generated_apdl=case_apdl,
            expected_result_sets=expected_result_sets,
        )

        worker.moveToThread(thread)

        thread.started.connect(worker.run)
        worker.progress.connect(self._on_background_progress)
        worker.log.connect(self.window.append_log)
        worker.finished.connect(self._on_mapdl_finished)
        worker.failed.connect(self._on_mapdl_failed)

        worker.finished.connect(thread.quit)
        worker.failed.connect(thread.quit)

        thread.finished.connect(worker.deleteLater)
        thread.finished.connect(thread.deleteLater)
        thread.finished.connect(self._clear_mapdl_thread)

        self._mapdl_thread = thread
        self._mapdl_worker = worker

        thread.start()

    def _resolve_expected_result_sets(
        self,
        generated_apdl: Path,
    ) -> int | None:
        if self.last_apdl_result is not None:
            value = getattr(
                self.last_apdl_result,
                "time_steps",
                None,
            )
            try:
                parsed = int(value)
            except (TypeError, ValueError):
                parsed = 0

            if parsed > 0:
                return parsed

        summary_file = generated_apdl.with_suffix(".json")

        if not summary_file.is_file():
            return None

        try:
            import json

            data = json.loads(
                summary_file.read_text(encoding="utf-8")
            )
        except (OSError, ValueError, TypeError):
            return None

        for key in (
            "time_steps",
            "result_time_steps",
            "number_of_result_sets",
            "Ergebniszeitschritte",
        ):
            try:
                parsed = int(data.get(key))
            except (TypeError, ValueError):
                continue

            if parsed > 0:
                return parsed

        return None

    def _resolve_generated_apdl(
        self,
        parameters: dict,
    ) -> Optional[Path]:
        current_case_key = self._case_key(parameters)

        # Nur das letzte APDL-Ergebnis verwenden, wenn es exakt zum
        # aktuell ausgewählten Lastfall gehört.
        if self.last_apdl_result is not None:
            candidate = Path(
                self.last_apdl_result.generated_apdl
            )
            if (
                candidate.is_file()
                and self._last_apdl_case_key == current_case_key
                and analysis_root(candidate.parent) == analysis_root(new_case_directory(parameters))
                and self._apdl_settings_compatible(candidate, parameters)
            ):
                return candidate

        # Nach einem Neustart passende APDL-Dateien rekursiv anhand der
        # portablen Lastfall-Metadaten suchen.
        candidates = self._portable_case_files(
            parameters,
            "*.apdl",
        )

        candidates = [
            path
            for path in candidates
            if self._apdl_settings_compatible(path, parameters)
        ]
        if not candidates:
            return None

        return max(
            candidates,
            key=lambda path: path.stat().st_mtime_ns,
        )

    @Slot(object)
    def _on_mapdl_finished(
        self,
        result: MAPDLRunResult,
    ) -> None:
        self.last_mapdl_result = result

        generated_rst = Path(result.result_file)
        if generated_rst.is_file():
            self._last_rst_file = generated_rst
            self._active_case_directory = generated_rst.parent

        self.window.append_log(
            "MAPDL-Berechnung erfolgreich abgeschlossen."
        )
        self.window.append_log(
            f"RST-Datei: {result.result_file}"
        )
        self.window.append_log(
            f"Lastfallordner: {Path(result.result_file).parent}"
        )
        self.window.append_log(
            f"OUT-Datei: {result.output_file}"
        )
        self.window.append_log(
            f"Rechenzeit: {result.duration_seconds:.1f} s"
        )

        self.window.set_status(
            "MAPDL-Berechnung abgeschlossen",
            100,
        )
        self.window.set_busy(False)
        if hasattr(self.window, "set_analysis_running"):
            self.window.set_analysis_running(False)

        # Nach "Analyse starten" die RST automatisch auswerten. Die aktuellen
        # GUI-Parameter (Ergebnisauswahl, Verschiebungskomponente usw.) bleiben
        # erhalten, sodass kein zweiter manueller Schritt nötig ist.
        if self._active_run_parameters:
            read_parameters = dict(self._active_run_parameters)
            read_parameters["result_directory"] = str(
                Path(result.result_file).parent
            )
            read_parameters["_refresh_master_after_read"] = True
            self.read_results(read_parameters)

    @Slot(str)
    def _on_mapdl_failed(
        self,
        message: str,
    ) -> None:
        self._queued_analysis_outcome("Gestoppt" if self._is_pause_message(message) else "Fehler")
        if self._is_pause_message(message):
            clean = message.split(":", 1)[1].strip() if ":" in message else message
            self.window.append_log(f"MAPDL-Berechnung pausiert: {clean}")
            self.window.set_status("MAPDL pausiert – ▶ Fortsetzen", None)
            self.window.set_busy(False)
            if hasattr(self.window, "set_analysis_running"):
                self.window.set_analysis_running(False, paused=True)
            return
        self.window.append_log(
            f"FEHLER bei MAPDL: {message}"
        )
        self.window.set_status(
            "MAPDL-Fehler",
            0,
        )
        self.window.set_busy(False)
        if hasattr(self.window, "set_analysis_running"):
            self.window.set_analysis_running(False)

        self.logger.error(
            "MAPDL-Fehler: %s",
            message,
        )

    def _cleanup_mapdl_case_after_result_read(
        self,
        summary: ResultSummary,
        parameters: dict,
    ) -> None:
        """
        Bereinigt ausschließlich den Ergebnisordner, dessen RST gerade
        erfolgreich gelesen wurde.

        Andere Lastfallordner bleiben vollständig unangetastet.
        Bei Schnellscan/Standard übernimmt AutoSpeedScanWorker dieselbe
        Bereinigung separat für jeden tatsächlich gelesenen Fall.
        """
        cleanup_enabled = bool(
            parameters.get(
                "auto_cleanup",
                getattr(CONFIG, "auto_cleanup", False),
            )
        )
        if not cleanup_enabled:
            self.window.append_log(
                "Automatische Dateibereinigung ist deaktiviert."
            )
            return

        rst_file = Path(summary.rst_file).resolve()
        if not rst_file.is_file() or rst_file.stat().st_size <= 0:
            self.window.append_log(
                "Dateibereinigung übersprungen: RST-Datei fehlt oder ist leer."
            )
            return

        deleted, failed = _cleanup_single_result_case_directory(
            rst_file.parent,
            keep_db=bool(
                parameters.get(
                    "keep_db",
                    getattr(CONFIG, "keep_mapdl_db", True),
                )
            ),
            keep_out=bool(
                parameters.get(
                    "keep_out",
                    getattr(CONFIG, "keep_mapdl_out", True),
                )
            ),
        )

        if deleted:
            self.window.append_log(
                "MAPDL-Bereinigung abgeschlossen: "
                f"{len(deleted)} überflüssige Datei(en) im gerade "
                "gelesenen Ergebnisordner gelöscht."
            )
        else:
            self.window.append_log(
                "MAPDL-Bereinigung abgeschlossen: "
                "keine überflüssigen Dateien im gerade gelesenen "
                "Ergebnisordner gefunden."
            )

        if failed:
            self.window.append_log(
                "WARNUNG: "
                f"{len(failed)} Datei(en) im gerade gelesenen Ordner "
                "konnten nicht gelöscht werden."
            )

    @Slot()
    def _clear_mapdl_thread(self) -> None:
        self._mapdl_thread = None
        self._mapdl_worker = None

    @staticmethod
    def _rst_signature(
        rst_file: Path,
    ) -> tuple[str, int, int]:
        stat = rst_file.stat()

        return (
            str(rst_file.resolve()),
            int(stat.st_size),
            int(stat.st_mtime_ns),
        )

    @staticmethod
    def _direct_result_rst_candidates(result_directory: Path) -> list[Path]:
        """
        Findet RST-Dateien direkt aus dem vom Benutzer gewählten Ordner.

        Keine Lastfallparameter werden für die Suche vorausgesetzt.
        """
        result_directory = Path(result_directory).resolve()
        if not result_directory.is_dir():
            return []

        def usable(path: Path) -> bool:
            name = path.stem.lower()
            if name == "modal_analysis":
                return False
            if is_convergence_path(path) and not is_convergence_path(result_directory):
                return False
            if name.endswith("_0") or name.endswith("_1"):
                return False
            return path.is_file()

        direct = [
            path for path in result_directory.glob("*.rst")
            if usable(path)
        ]
        if direct:
            return sorted(
                direct,
                key=lambda p: p.stat().st_mtime_ns,
                reverse=True,
            )

        # Falls ein übergeordneter Fallordner gewählt wurde, rekursiv suchen.
        recursive = [
            path for path in result_directory.rglob("*.rst")
            if usable(path)
        ]
        return sorted(
            recursive,
            key=lambda p: p.stat().st_mtime_ns,
            reverse=True,
        )

    @staticmethod
    def _infer_case_from_result_files(
        result_directory: Path,
        rst_file: Path,
        base_parameters: dict,
    ) -> dict:
        """
        Leitet Lastfallparameter aus Ordner- und Dateinamen ab.

        Die RST-Datei bleibt die Quelle der Wahrheit; die erkannten Werte
        dienen nur dazu, die GUI nach dem Öffnen passend einzustellen.
        """
        inferred = dict(base_parameters)
        inferred["result_directory"] = str(result_directory)
        inferred["output_dir"] = str(rst_file.parent)

        # Defaults nur für Felder, die der ResultReader technisch benötigt.
        inferred.setdefault("analysis_type", "transient")
        inferred.setdefault("calculation_mode", "fine")
        inferred.setdefault("displacement_mode", "TOTAL")

        # 1) RST-Dateiname, z. B. A1_300kmh_track1.rst
        rst_name = rst_file.stem
        rst_match = re.match(
            r"^(?P<train>.+?)_(?P<speed>\d+(?:_\d+)?)kmh_(?P<track>track\d+)$",
            rst_name,
            flags=re.IGNORECASE,
        )
        if rst_match:
            train_token = rst_match.group("train").upper()
            if re.fullmatch(r"A\d+", train_token):
                inferred["train"] = f"HSLM-{train_token}"
            elif train_token == "B":
                inferred["train"] = "HSLM-B"
            else:
                inferred["train"] = train_token.replace("_", "-")

            inferred["speed_kmh"] = float(
                rst_match.group("speed").replace("_", ".")
            )
            inferred["track"] = rst_match.group("track").lower()
            inferred["track_name"] = (
                "Gleis " + inferred["track"][5:]
            )

        # 2) Fallordner, z. B.
        # HSLM-A1_v300_track1_transient_fein
        folder_candidates = [
            rst_file.parent.name,
            result_directory.name,
            result_directory.parent.name,
        ]
        for folder_name in folder_candidates:
            lower = folder_name.lower()

            train_match = re.search(r"(?:hslm[-_])?(a\d+|b)", lower)
            if train_match and not inferred.get("train"):
                token = train_match.group(1).upper()
                inferred["train"] = f"HSLM-{token}"

            speed_match = re.search(
                r"(?:^|[_-])v?(\d+(?:_\d+)?)(?:kmh)?(?:[_-]|$)",
                lower,
            )
            if speed_match and inferred.get("speed_kmh") is None:
                try:
                    inferred["speed_kmh"] = float(
                        speed_match.group(1).replace("_", ".")
                    )
                except ValueError:
                    pass

            track_match = re.search(r"(track[12])", lower)
            if track_match and not inferred.get("track"):
                inferred["track"] = track_match.group(1)

            if "static" in lower or "statisch" in lower:
                inferred["analysis_type"] = "static"
            elif "transient" in lower or "dynamisch" in lower:
                inferred["analysis_type"] = "transient"

            if "schnellscan" in lower or re.search(r"(?:^|[_-])fast(?:[_-]|$)", lower):
                inferred["calculation_mode"] = "fast"
            elif "standard" in lower:
                inferred["calculation_mode"] = "standard"
            elif "fein" in lower or re.search(r"(?:^|[_-])fine(?:[_-]|$)", lower):
                inferred["calculation_mode"] = "fine"

        # 3) APDL-Dateiname kann die Analyseart ergänzen.
        try:
            apdl_files = list(rst_file.parent.glob("run_*.apdl"))
        except OSError:
            apdl_files = []
        for apdl_file in apdl_files:
            name = apdl_file.stem.lower()
            if name.endswith("_static"):
                inferred["analysis_type"] = "static"
                break
            if name.endswith("_transient"):
                inferred["analysis_type"] = "transient"
                break

        # Explicitly opened files must not inherit the currently selected damping.
        for key in tuple(inferred):
            if key.startswith("damping_"):
                inferred.pop(key)
        inferred.update(case_metadata(rst_file.parent, rst_file))
        if inferred.get("open_existing_result") and inferred.get("analysis_type") != "static":
            inferred["selected_results"] = list(dict.fromkeys([*(inferred.get("selected_results") or ["displacement"]), "acceleration"]))

        if is_convergence_path(rst_file):
            inferred["selected_results"] = ["displacement", "acceleration"]
            inferred["displacement_mode"] = "Z"
        mode_names = {
            "fast": "Schnellscan (NSOL, grob)",
            "standard": "Standard (NSOL + RSOL)",
            "fine": "Fein (vollständig)",
        }
        inferred["calculation_mode_name"] = mode_names.get(
            str(inferred.get("calculation_mode", "fine")).lower(),
            str(inferred.get("calculation_mode", "fine")),
        )

        if inferred.get("analysis_type") == "static":
            inferred["analysis_name"] = "Statisch (Wanderlast)"
        else:
            inferred["analysis_name"] = "Transient (dynamisch)"

        return inferred

    # ------------------------------------------------------------------
    # Result Reader
    # ------------------------------------------------------------------

    @Slot(dict)
    def read_results(self, parameters: dict) -> None:
        # Qt slot exceptions must also reach the visible protocol, not just stderr.
        try:
            self._read_results_impl(parameters)
        except Exception as error:
            self.logger.exception("Ergebnisauswertung konnte nicht gestartet werden.")
            self._invalidate_result_cache("Ergebnislesen fehlgeschlagen")
            self._loaded_result_parameters = None
            self.window.update_results()
            self._on_results_failed(f"{type(error).__name__}: {error}")

    def _read_results_impl(self, parameters: dict) -> None:
        if self._mesh_preview_busy():
            return
        if self._grafikstudio_busy():
            self.window.append_log("Ergebnislesen blockiert: Grafikstudio arbeitet noch.")
            self._queued_analysis_outcome("Fehler")
            return
        if self._result_thread is not None:
            self.window.append_log("Die Ergebnisauswertung läuft bereits.")
            return

        parameters = dict(parameters)
        if parameters.get("open_existing_result"):
            self.window.append_log("Vorhandener Lastfall: Ergebnislesen angefordert.")
            self.window.set_status("Vorhandene Ergebnisse werden vorbereitet …", 0)
        self._active_convergence_archive = None
        self.window._convergence_retained_open = False
        refresh_master_after_read = bool(
            parameters.pop("_refresh_master_after_read", False)
        )

        # Beim manuellen Öffnen vorhandener Ergebnisse gilt ausschließlich
        # der gewählte Ordner. GUI-Lastfallparameter werden NICHT zur
        # Dateisuche verwendet.
        explicit_result_directory = str(
            parameters.get("result_directory", "")
        ).strip()
        explicit_rst_file = str(parameters.get("rst_file", "")).strip()

        if explicit_result_directory or explicit_rst_file:
            selected_root = (
                Path(explicit_result_directory)
                if explicit_result_directory
                else Path(explicit_rst_file).parent
            )

            if explicit_rst_file:
                requested_rst = Path(explicit_rst_file).resolve()
                if not requested_rst.is_file() or requested_rst.stat().st_size <= 0:
                    self.window.append_log(
                        "FEHLER: Die ausgewählte RST-Datei ist nicht mehr verfügbar."
                    )
                    self.window.set_status("RST-Datei nicht gefunden", 0)
                    return
                rst_file = requested_rst
                candidates = [rst_file]
            else:
                candidates = self._direct_result_rst_candidates(selected_root)
                if not candidates:
                    self.window.append_log(
                        "FEHLER: Im gewählten Ordner wurde keine verwendbare "
                        "RST-Datei gefunden."
                    )
                    self.window.set_status(
                        "Keine RST-Datei im Ergebnisordner",
                        0,
                    )
                    return
                rst_file = candidates[0]
                if len(candidates) > 1:
                    self.window.append_log(
                        f"{len(candidates)} RST-Dateien gefunden; "
                        f"die zuletzt geänderte Datei wird geöffnet: {rst_file.name}"
                    )

            parameters = self._infer_case_from_result_files(
                selected_root,
                rst_file,
                parameters,
            )
            self._loaded_result_parameters = dict(parameters)

            # GUI jetzt aus dem Ergebnisfall einstellen – nicht umgekehrt.
            apply_parameters = getattr(
                self.window,
                "apply_loaded_result_parameters",
                None,
            )
            # Selecting a report already updates its heading and case tree.
            # Never run the analysis-task form's callbacks while opening a
            # report: that form belongs to the queue, not to the result reader.
            if callable(apply_parameters) and not parameters.get("report_browse"):
                apply_parameters(parameters)
            if is_convergence_path(rst_file):
                combo = getattr(self.window, "displacement_combo", None)
                if combo is not None:
                    index = combo.findData("Z")
                    if index >= 0:
                        blocked = combo.blockSignals(True)
                        try:
                            combo.setCurrentIndex(index)
                        finally:
                            combo.blockSignals(blocked)

            self.window.append_log(
                "Lastfallparameter wurden aus dem Ergebnisordner übernommen:"
            )
            self.window.append_log(
                f"  Zug = {parameters.get('train', '—')}, "
                f"v = {parameters.get('speed_kmh', '—')} km/h, "
                f"Gleis = {parameters.get('track', '—')}, "
                f"Analyse = {parameters.get('analysis_type', '—')}, "
                f"Modus = {parameters.get('calculation_mode', '—')}"
            )
        else:
            # Normaler Workflow nach einer aktuellen Berechnung bleibt
            # unverändert.
            rst_file = self._resolve_rst_file(parameters)
            self._loaded_result_parameters = dict(parameters)

        if rst_file is None:
            current_case_key = self._case_key(parameters)

            if (
                self.last_result_summary is not None
                and self._last_result_case_key == current_case_key
            ):
                cached_rst = Path(
                    self.last_result_summary.rst_file
                )

                if cached_rst.is_file():
                    self._last_rst_file = cached_rst
                    self.window.append_log(
                        "RST-Pfad wurde aus dem Ergebniscache wiederhergestellt."
                    )
                    self.window.append_log(
                        "Zwischengespeicherte Ergebnisse werden verwendet."
                    )
                    self.window.set_status(
                        "Ergebnisse aus Arbeitsspeicher geladen",
                        100,
                    )
                    self._on_results_finished(
                        self.last_result_summary
                    )
                    return

            self.window.append_log(
                "FEHLER: Keine passende RST-Datei gefunden."
            )
            self.window.set_status(
                "Keine RST-Datei vorhanden",
                0,
            )
            return

        current_signature = self._rst_signature(rst_file)
        current_case_key = self._case_key(parameters)

        if (
            self.last_result_summary is not None
            and self._last_result_signature == current_signature
            and self._last_result_case_key == current_case_key
            and (not needs_acceleration(parameters) or (
                self.last_result_summary.acceleration_source == DIRECT_ACCELERATION
                and self.last_result_summary.acceleration_policy == "direct_all_sets_v2"
            ) or (parameters.get("open_existing_result") and self.last_result_summary.acceleration_policy == "numerical_confirmed_v1"))
            and Path(self.last_result_summary.rst_file).resolve()
            == rst_file.resolve()
        ):
            self.window.append_log(
                "Ergebnisse wurden bereits für genau diese RST-Datei geladen."
            )
            self.window.append_log(
                "Zwischengespeicherte Ergebnisse werden verwendet."
            )
            self.window.set_status(
                "Ergebnisse aus Arbeitsspeicher geladen",
                100,
            )
            self._on_results_finished(
                self.last_result_summary
            )
            return

        if parameters.get("open_existing_result"):
            self._invalidate_result_cache("Vorhandene RST wird ausgewertet")
            self._loaded_result_parameters = dict(parameters)
        self.window.set_busy(True)
        self.window.set_status(
            "RST-Datei wird ausgewertet ...",
            5,
        )
        self.window.append_log(
            "Ergebnisauswertung wird gestartet:"
        )
        self.window.append_log(str(rst_file))

        thread = QThread(self)
        worker = ResultReaderWorker(
            parameters=parameters,
            rst_file=rst_file,
            refresh_master_after_read=refresh_master_after_read,
        )

        worker.moveToThread(thread)

        thread.started.connect(worker.run)
        worker.progress.connect(self._on_background_progress)
        worker.finished.connect(self._on_results_finished)
        worker.failed.connect(self._on_results_failed)

        worker.finished.connect(thread.quit)
        worker.failed.connect(thread.quit)

        thread.finished.connect(worker.deleteLater)
        thread.finished.connect(thread.deleteLater)
        thread.finished.connect(self._clear_result_thread)

        self._result_thread = thread
        self._result_worker = worker

        thread.start()

    def _resolve_rst_file(
        self,
        parameters: dict,
    ) -> Optional[Path]:
        """
        Ermittelt ausschließlich die RST-Datei des aktuell ausgewählten
        Lastfalls.

        Wichtig: Frühere _last_rst_file-/ResultSummary-Werte dürfen nicht
        vor der exakten Dateisuche geprüft werden, da sonst beispielsweise
        HSLM-A2 weiterhin die zuvor geladene A1-RST verwenden würde.
        """
        expected = self._expected_rst_path(parameters)
        target_root = analysis_root(new_case_directory(parameters))

        def same_series(candidate: Path) -> bool:
            if is_convergence_path(candidate) != is_convergence(parameters):
                return False
            if analysis_root(candidate.parent) == target_root:
                return True
            return candidate.parent in legacy_directories(parameters)

        # 1. Exakte RST-Datei des aktuellen Lastfalls.
        if expected.is_file():
            return expected

        current_case_key = self._case_key(parameters)

        # 2. Ergebnis des zuletzt gestarteten MAPDL-Laufs für denselben
        # Lastfall verwenden. Der Pfad darf sich durch Verschieben ändern.
        if self.last_mapdl_result is not None:
            candidate = Path(
                self.last_mapdl_result.result_file
            )
            if (
                candidate.is_file()
                and same_series(candidate)
                and self._last_apdl_case_key == current_case_key
                and self._directory_matches_case(
                    candidate.parent,
                    parameters,
                )
            ):
                self._last_rst_file = candidate
                self._last_result_case_key = current_case_key
                return candidate

        # 3. Letzte erfolgreich gelesene Datei nur für denselben Lastfall.
        if (
            self._last_rst_file is not None
            and self._last_result_case_key == current_case_key
        ):
            candidate = Path(self._last_rst_file)
            if candidate.is_file() and same_series(candidate):
                return candidate

        if (
            self.last_result_summary is not None
            and self._last_result_case_key == current_case_key
        ):
            candidate = Path(
                self.last_result_summary.rst_file
            )
            if candidate.is_file() and same_series(candidate):
                return candidate

        # 4. Portabler Lastfall: rekursiv suchen und JSON-Metadaten prüfen.
        # Damit darf der vollständige Ordner verschoben oder umbenannt werden.
        candidates = [
            path
            for path in self._portable_case_files(parameters, "*.rst")
            if not path.stem.endswith("_0")
            and not path.stem.endswith("_1")
        ]

        if not candidates:
            return None

        return max(
            candidates,
            key=lambda path: path.stat().st_mtime,
        )

    @Slot(object)
    def _on_results_finished(
        self,
        summary: ResultSummary,
    ) -> None:
        self.last_result_summary = summary
        self._last_rst_file = Path(summary.rst_file)
        cache_parameters = self._loaded_result_parameters
        if cache_parameters is None:
            try:
                cache_parameters = self.window.collect_parameters()
            except Exception:
                cache_parameters = None

        self._last_result_case_key = (
            self._case_key(cache_parameters)
            if cache_parameters
            else None
        )
        self.window.configure_result_navigation(
            summary.number_of_result_sets
        )

        # Exakt denselben FE-Mesh wie MAPDL/DPF in der Modellansicht verwenden.
        if hasattr(self.window, "set_real_fe_nodes") and summary.mesh_nodes:
            # For an imported result, trust its own source metadata, not the
            # currently selected GUI model. If the source cannot be established,
            # keep the model view independent of the imported result.
            try:
                current = Path(self.window.bridge_model_edit.text().strip()).resolve()
                metadata = case_metadata(Path(summary.rst_file).parent, Path(summary.rst_file))
                source = metadata.get("source_model")
                if not source and cache_parameters and not cache_parameters.get("open_existing_result"):
                    source = cache_parameters.get("bridge_model")
                if (source and Path(source).resolve() == current and current.is_file()
                        and current.stat().st_mtime <= Path(summary.rst_file).stat().st_mtime
                        and not self.window.has_mapdl_mesh()):
                    self.window.set_real_fe_nodes(summary.mesh_nodes, source="RST")
                    self.window.append_log(f"{len(summary.mesh_nodes)} echte FE-Knoten aus der RST übernommen.")
            except (OSError, ValueError):
                pass

        try:
            self._last_result_signature = self._rst_signature(
                self._last_rst_file
            )
        except OSError:
            self._last_result_signature = None

        current_mode = str(
            self.window.displacement_combo.currentData()
            or summary.displacement_mode
        ).upper()
        selected_peak = summary.displacement_peaks.get(
            current_mode,
            summary.displacement_peaks[summary.displacement_mode],
        )

        selected_output_results = {
            str(value).strip().lower()
            for value in (cache_parameters or {}).get("selected_results", [])
            if str(value).strip()
        }
        show_all_results = not selected_output_results

        def wanted(key: str) -> bool:
            return show_all_results or key in selected_output_results

        self.window.update_results(
            max_displacement_mm=(
                float(selected_peak["maximum_mm"])
                if wanted("displacement") else None
            ),
            max_acceleration_m_s2=(
                summary.maximum_acceleration_m_s2
                if wanted("acceleration") else None
            ),
            max_stress_mpa=(
                summary.maximum_equivalent_stress_mpa
                if wanted("stress") else None
            ),
            max_reaction_force_kN=(
                summary.maximum_reaction_force_kN
                if wanted("reaction") else None
            ),
            max_axial_force_kN=(
                summary.maximum_beam_axial_force_kN
                if wanted("axial") else None
            ),
            max_shear_force_y_kN=(
                summary.maximum_beam_shear_force_y_kN
                if wanted("shear_y") else None
            ),
            max_shear_force_z_kN=(
                summary.maximum_beam_shear_force_z_kN
                if wanted("shear_z") else None
            ),
            max_bending_moment_y_kNm=(
                summary.maximum_beam_bending_moment_y_kNm
                if wanted("moment_y") else None
            ),
            max_bending_moment_z_kNm=(
                summary.maximum_beam_bending_moment_z_kNm
                if wanted("moment_z") else None
            ),
            max_torsional_moment_kNm=(
                summary.maximum_beam_torsional_moment_kNm
                if wanted("torsion") else None
            ),
            displacement_title=str(selected_peak["title"]),
            beam_peak_sections=summary.beam_peak_sections,

            displacement_result_set=(
                int(selected_peak["result_set"])
                if wanted("displacement") else None
            ),
            displacement_time_s=(
                float(selected_peak["time_s"])
                if wanted("displacement") else None
            ),
            acceleration_result_set=(
                summary.acceleration_result_set
                if wanted("acceleration") else None
            ),
            acceleration_time_s=(
                summary.acceleration_time_s
                if wanted("acceleration") else None
            ),
            stress_result_set=(
                summary.stress_result_set if wanted("stress") else None
            ),
            stress_time_s=(
                summary.stress_time_s if wanted("stress") else None
            ),
            reaction_result_set=(
                summary.reaction_force_result_set
                if wanted("reaction") else None
            ),
            reaction_time_s=(
                summary.reaction_force_time_s
                if wanted("reaction") else None
            ),
            axial_force_result_set=(
                summary.beam_axial_force_result_set
                if wanted("axial") else None
            ),
            axial_force_time_s=(
                summary.beam_axial_force_time_s
                if wanted("axial") else None
            ),
            shear_force_y_result_set=(
                summary.beam_shear_force_y_result_set
                if wanted("shear_y") else None
            ),
            shear_force_y_time_s=(
                summary.beam_shear_force_y_time_s
                if wanted("shear_y") else None
            ),
            shear_force_z_result_set=(
                summary.beam_shear_force_z_result_set
                if wanted("shear_z") else None
            ),
            shear_force_z_time_s=(
                summary.beam_shear_force_z_time_s
                if wanted("shear_z") else None
            ),
            bending_moment_y_result_set=(
                summary.beam_bending_moment_y_result_set
                if wanted("moment_y") else None
            ),
            bending_moment_y_time_s=(
                summary.beam_bending_moment_y_time_s
                if wanted("moment_y") else None
            ),
            bending_moment_z_result_set=(
                summary.beam_bending_moment_z_result_set
                if wanted("moment_z") else None
            ),
            bending_moment_z_time_s=(
                summary.beam_bending_moment_z_time_s
                if wanted("moment_z") else None
            ),
            torsional_moment_result_set=(
                summary.beam_torsional_moment_result_set
                if wanted("torsion") else None
            ),
            torsional_moment_time_s=(
                summary.beam_torsional_moment_time_s
                if wanted("torsion") else None
            ),
        )
        if summary.analysis_type == "static":
            self.window.acceleration_card.set_title(
                "Beschleunigung (statisch nicht definiert)"
            )
            self.window.acceleration_card.set_value("—")
            self.window.acceleration_card.set_peak_location(None, None)
        elif summary.acceleration_source == NO_ACCELERATION or summary.maximum_acceleration_m_s2 is None:
            self.window.acceleration_card.set_title("Beschleunigung (nicht ausgewählt)")
            self.window.acceleration_card.set_value("—")
            self.window.acceleration_card.set_peak_location(None, None)
        else:
            self.window.acceleration_card.set_title("Max. Az · Ableitung" if summary.acceleration_source == NUMERICAL_ACCELERATION else "Max. Az · RST")

        self.window.append_log(
            "Ergebnisse erfolgreich ausgelesen."
        )
        self.window.append_log(
            f"Maximale {selected_peak['name']}: "
            f"{float(selected_peak['maximum_mm']):.6f} mm "
            f"(Node {selected_peak['node_id']}, "
            f"Set {selected_peak['result_set']}, "
            f"t={float(selected_peak['time_s']):.6f} s)"
        )
        if summary.analysis_type == "static":
            self.window.append_log(
                "Beschleunigung: bei statischer Analyse nicht definiert."
            )
        elif summary.acceleration_source == NO_ACCELERATION or summary.maximum_acceleration_m_s2 is None:
            self.window.append_log("Beschleunigung: nicht ausgewählt.")
        else:
            self.window.append_log(f"Beschleunigungsquelle: {summary.acceleration_source}")
            self.window.append_log(
                "Maximale Beschleunigung: "
                f"{summary.maximum_acceleration_m_s2:.6f} m/s² "
                f"(Set {summary.acceleration_result_set}, "
                f"t={summary.acceleration_time_s:.6f} s)"
            )

        if summary.maximum_reaction_force_kN is not None:
            self.window.append_log(
                "Maximale Reaktionskraft: "
                f"{summary.maximum_reaction_force_kN:.6f} kN "
                f"(Set {summary.reaction_force_result_set}, "
                f"t={summary.reaction_force_time_s:.6f} s)"
            )
        else:
            self.window.append_log(
                "Keine Reaktionskraft konnte ermittelt werden."
            )

        if summary.maximum_equivalent_stress_mpa is not None:
            self.window.append_log(
                "Maximale Vergleichsspannung: "
                f"{summary.maximum_equivalent_stress_mpa:.6f} MPa "
                f"(Set {summary.stress_result_set}, "
                f"t={summary.stress_time_s:.6f} s)"
            )
        else:
            self.window.append_log(
                "Keine Vergleichsspannung konnte ermittelt werden."
            )

        beam_items = (
            (
                "Maximale Axialkraft",
                summary.maximum_beam_axial_force_kN,
                "kN",
                summary.beam_axial_force_result_set,
                summary.beam_axial_force_time_s,
            ),
            (
                "Maximale Querkraft Y",
                summary.maximum_beam_shear_force_y_kN,
                "kN",
                summary.beam_shear_force_y_result_set,
                summary.beam_shear_force_y_time_s,
            ),
            (
                "Maximale Querkraft Z",
                summary.maximum_beam_shear_force_z_kN,
                "kN",
                summary.beam_shear_force_z_result_set,
                summary.beam_shear_force_z_time_s,
            ),
            (
                "Maximales Biegemoment Y",
                summary.maximum_beam_bending_moment_y_kNm,
                "kN·m",
                summary.beam_bending_moment_y_result_set,
                summary.beam_bending_moment_y_time_s,
            ),
            (
                "Maximales Biegemoment Z",
                summary.maximum_beam_bending_moment_z_kNm,
                "kN·m",
                summary.beam_bending_moment_z_result_set,
                summary.beam_bending_moment_z_time_s,
            ),
            (
                "Maximales Torsionsmoment",
                summary.maximum_beam_torsional_moment_kNm,
                "kN·m",
                summary.beam_torsional_moment_result_set,
                summary.beam_torsional_moment_time_s,
            ),
        )

        for key, (label, value, unit, result_set, time_s) in zip(
            ("axial", "shear_y", "shear_z", "moment_y", "moment_z", "torsion"),
            beam_items,
        ):
            if value is not None:
                section = summary.beam_peak_sections.get(key)
                location = f", Element {section}" if section else ""
                self.window.append_log(
                    f"{label}: {value:.6f} {unit} "
                    f"(Set {result_set}, t={time_s:.6f} s{location})"
                )

        self.window.append_log(
            f"Ergebnisverlauf: {summary.history_csv}"
        )

        # Erst jetzt ist bestätigt, dass DPF die RST-Datei vollständig
        # auslesen und die Ergebniszusammenfassung erzeugen konnte.
        # Deshalb erfolgt die Bereinigung bewusst nach dem erfolgreichen
        # Ergebnislesen und nicht unmittelbar nach der MAPDL-Berechnung.
        if not (self._loaded_result_parameters or {}).get("open_existing_result"):
            self._cleanup_mapdl_case_after_result_read(
                summary,
                self.window.collect_parameters() or {},
            )
        else:
            self.window.append_log("Vorhandener Lastfall: keine automatische Dateibereinigung.")
        self.window.select_result_series_for_rst(Path(summary.rst_file))
        if is_convergence_path(summary.rst_file):
            self.window._convergence_retained_open = True
            self._active_convergence_archive = Path(summary.rst_file).parent
            meta = case_metadata(Path(summary.rst_file).parent, Path(summary.rst_file))
            dt = meta.get("dt_s")
            self.window.result_browser_detail_title.setText(self.window.result_browser_detail_title.text() + f"\nGespeicherte RST · Δt = {dt if dt is not None else 'unbekannt'} s")
            self.window.result_browser_retained_button.hide()

        current_mode = str(
            self.window.displacement_combo.currentData()
            or "TOTAL"
        ).upper()
        current_peak = summary.displacement_peaks.get(current_mode)

        if current_peak is not None:
            self.window.set_result_step(
                int(current_peak["result_set"])
            )

        self.window.set_status(
            "Ergebnisse erfolgreich ausgelesen",
            100,
        )
        if hasattr(self.window, "page_stack") and not getattr(self.window, "_queue_active", False):
            self.window._show_workflow_page(3)
        self.window.set_busy(False)

        # Nach einer Zugmodellanalyse bleibt die maßgebende Geschwindigkeit
        # als aktueller Lastfall vorbereitet; Suchschrittnamen ändern die
        # Ergebnisidentität nicht.
        if self._auto_scan_restore_fine_speed is not None:
            governing_speed = float(self._auto_scan_restore_fine_speed)
            self._auto_scan_restore_fine_speed = None
            self.window.speed_spin.setValue(governing_speed)
            self.window.append_log(
                f"Ergebnis angezeigt; maßgebender Lastfall "
                f"{governing_speed:g} km/h bleibt vorbereitet."
            )
            self.window.set_status(
                "Zugmodellanalyse-Ergebnis angezeigt",
                100,
            )

        self._queued_analysis_outcome("Abgeschlossen")

    @Slot(str)
    def _on_results_failed(
        self,
        message: str,
    ) -> None:
        self._queued_analysis_outcome("Fehler")
        if (self._loaded_result_parameters or {}).get("open_existing_result"):
            self._invalidate_result_cache("Ergebnisauswertung fehlgeschlagen")
            self._loaded_result_parameters = None
            self.window.update_results()
        self.window.append_log(
            f"FEHLER bei der Ergebnisauswertung: {message}"
        )
        self.window.set_status(
            "Fehler bei der Ergebnisauswertung",
            0,
        )
        self.window.set_busy(False)

        self.logger.error(
            "Ergebnisleser-Fehler: %s",
            message,
        )

        if self._auto_scan_restore_fine_speed is not None:
            fine_speed = float(self._auto_scan_restore_fine_speed)
            self._auto_scan_restore_fine_speed = None
            fine_index = self.window.calculation_mode_combo.findData("fine")
            if fine_index >= 0:
                self.window.calculation_mode_combo.setCurrentIndex(fine_index)
            self.window.speed_spin.setValue(fine_speed)

    @Slot()
    def _clear_result_thread(self) -> None:
        self._result_thread = None
        self._result_worker = None

    @Slot(str, object)
    def _on_background_progress(
        self,
        message: str,
        progress: int | None,
    ) -> None:
        self.window.set_status(message, progress)

    # ------------------------------------------------------------------
    # Export
    # ------------------------------------------------------------------

    def _require_results(self) -> ResultSummary | None:
        if self._result_thread is not None:
            self.window.set_status("Ergebnisse werden noch ausgelesen …", None)
            return None
        # A previous case may remain in memory after an unsuccessful switch.
        # Never use that result for charts/exports of a different selected RST.
        selected = getattr(self.window, "_result_browser_current_rst", None)
        if (self.last_result_summary is not None and selected is not None
                and getattr(self.window, "_active_workflow_id", None) == 3
                and Path(self.last_result_summary.rst_file).resolve() != Path(selected).resolve()):
            self.window.append_log("FEHLER: Der ausgewählte Lastfall wurde noch nicht erfolgreich ausgelesen.")
            self.window.set_status("Bitte ausgewählten Lastfall erneut öffnen", 0)
            return None
        if self.last_result_summary is None:
            self.window.append_log(
                "FEHLER: Bitte zuerst Ergebnisse auslesen."
            )
            self.window.set_status(
                "Keine Ergebnisse für Export vorhanden",
                0,
            )
            return None

        return self.last_result_summary

    @staticmethod
    def _human_file_size(size_bytes: int) -> str:
        size = float(max(0, int(size_bytes)))
        for unit in ("B", "KB", "MB", "GB", "TB"):
            if size < 1024.0 or unit == "TB":
                return f"{size:.1f} {unit}"
            size /= 1024.0
        return f"{size:.1f} TB"

    def _current_cleanup_directory(self) -> Path | None:
        """Ermittelt den konkreten aktuell geladenen Lastfallordner."""
        if self.last_result_summary is not None:
            rst = Path(str(self.last_result_summary.rst_file))
            if rst.parent.is_dir():
                return rst.parent.resolve()

        if isinstance(self._loaded_result_parameters, dict):
            for key in ("result_directory", "output_dir"):
                raw = str(self._loaded_result_parameters.get(key, "")).strip()
                if raw and Path(raw).is_dir():
                    return Path(raw).resolve()

        return None

    @Slot()
    def cleanup_current_result_files(self) -> None:
        """Bereinigt den aktuell geladenen Lastfallordner kontrolliert.

        Sicher:
            nur große/temporäre MAPDL-Arbeitsdateien (*.db, *.log, *.out).
        Archiv:
            zusätzlich die direkt im Lastfallordner liegenden *.rst-Dateien.

        Excel/CSV/JSON/APDL und der Δt-Cache werden in beiden Modi erhalten.
        Unterordner werden grundsätzlich nicht rekursiv gelöscht.
        """
        scan = getattr(self, "_node_scan_dialog", None)
        if self.window._solver_ui_locked() or (scan is not None and scan.worker is not None):
            QMessageBox.warning(self.window, "Ergebnisse bereinigen", "Bitte laufende Berechnungen und Auswertungen zuerst beenden.")
            return
        if self._grafikstudio_busy():
            return
        case_directory = self._current_cleanup_directory()
        if case_directory is None:
            selected = QFileDialog.getExistingDirectory(
                self.window,
                "Lastfallordner zum Bereinigen auswählen",
                "",
                QFileDialog.ShowDirsOnly,
            )
            if not selected:
                return
            case_directory = Path(selected).resolve()

        if not case_directory.is_dir():
            QMessageBox.warning(
                self.window,
                "Ergebnisse bereinigen",
                "Der ausgewählte Ergebnisordner existiert nicht mehr.",
            )
            return

        safe_suffixes = {".db", ".log", ".out"}
        direct_files = [p for p in case_directory.iterdir() if p.is_file()]
        safe_files = [p for p in direct_files if p.suffix.lower() in safe_suffixes]
        rst_files = [p for p in direct_files if p.suffix.lower() == ".rst"]

        safe_bytes = sum(p.stat().st_size for p in safe_files if p.exists())
        rst_bytes = sum(p.stat().st_size for p in rst_files if p.exists())

        clicked = choose_message(
            self.window, "Ergebnisse bereinigen",
            "Welche Dateien sollen im aktuell geladenen Lastfallordner entfernt werden?\n\n"
            f"Ordner: {case_directory}\n\n"
            f"Sicher bereinigen: {len(safe_files)} Datei(en), "
            f"{self._human_file_size(safe_bytes)}\n"
            "  löscht nur DB / LOG / OUT\n\n"
            f"Archivieren: zusätzlich {len(rst_files)} RST-Datei(en), "
            f"{self._human_file_size(rst_bytes)}\n"
            "  Excel / CSV / JSON / APDL / Δt-Cache bleiben erhalten.",
            choices=(("safe", "Sicher bereinigen"),
                     ("archive", "Archivieren (RST löschen)"),
                     ("cancel", "Abbrechen")),
            default="cancel", reject="cancel", icon=QMessageBox.Question,
            max_text_width=620,
        )
        if clicked == "cancel":
            return

        archive = clicked == "archive"
        files_to_delete = list(safe_files)
        if archive:
            confirm = QMessageBox.warning(
                self.window,
                "RST-Dateien wirklich löschen?",
                (
                    "Archivieren löscht die vollständigen RST-Dateien dauerhaft.\n\n"
                    f"Betroffen: {len(rst_files)} RST-Datei(en), "
                    f"{self._human_file_size(rst_bytes)}\n\n"
                    "Danach bleiben Zeitverläufe, Ergebnis-JSON, Excel und "
                    "Δt-Cache erhalten, aber eine erneute DPF/MAPDL-Auswertung "
                    "des vollständigen Ergebnisses ist ohne Neuberechnung nicht mehr möglich."
                ),
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if confirm != QMessageBox.Yes:
                return
            files_to_delete.extend(rst_files)

        deleted: list[str] = []
        failed: list[str] = []
        freed_bytes = 0
        for path in files_to_delete:
            try:
                if not path.is_file():
                    continue
                size = path.stat().st_size
                path.unlink()
                deleted.append(path.name)
                freed_bytes += size
            except OSError as exc:
                failed.append(f"{path.name}: {exc}")

        manifest = {
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "mode": "archive" if archive else "safe",
            "directory": str(case_directory),
            "deleted_files": deleted,
            "failed_files": failed,
            "freed_bytes": freed_bytes,
            "preserved": [
                "*.xlsx", "*.csv", "*.json", "*.apdl",
                "_dt_convergence_cache/",
            ],
        }
        try:
            (case_directory / "cleanup_manifest.json").write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError:
            pass

        self.window.append_log(
            "Ergebnisbereinigung abgeschlossen: "
            f"{len(deleted)} Datei(en) gelöscht, "
            f"{self._human_file_size(freed_bytes)} freigegeben."
        )
        if failed:
            self.window.append_log(
                "WARNUNG: Nicht gelöscht: " + " | ".join(failed)
            )

        if archive and rst_files:
            # Gelöschte RST dürfen nicht weiter als aktuell geladene Quelle gelten.
            self.last_result_summary = None
            self._last_result_signature = None
            self._last_rst_file = None
            self._last_result_case_key = None
            self._loaded_result_parameters = None

        refresh = getattr(self.window, "_refresh_result_browser", None)
        if callable(refresh):
            try:
                refresh()
            except Exception:
                pass

        QMessageBox.information(
            self.window,
            "Ergebnisse bereinigt",
            (
                f"{len(deleted)} Datei(en) wurden gelöscht.\n"
                f"Freigegeben: {self._human_file_size(freed_bytes)}"
                + (f"\n\n{len(failed)} Datei(en) konnten nicht gelöscht werden." if failed else "")
            ),
        )
        self.window.set_status("Ergebnisbereinigung abgeschlossen", 100)

    @Slot(dict)
    def export_excel(self, parameters: dict) -> None:
        summary = self._require_results()
        if summary is None:
            return

        default_file = (
            Path(summary.rst_file).parent
            / "Excel"
            / f"{Path(summary.rst_file).stem}_BridgeTool.xlsx"
        )
        default_file.parent.mkdir(parents=True, exist_ok=True)

        file_name, _ = QFileDialog.getSaveFileName(
            self.window,
            "Excel-Ergebnisdatei speichern",
            str(default_file),
            "Excel-Arbeitsmappe (*.xlsx)",
        )

        if not file_name:
            return

        try:
            output = export_excel(
                summary,
                self._loaded_result_parameters or parameters,
                Path(file_name),
            )
        except (ExportError, OSError) as exc:
            self._handle_error(
                "Excel-Export fehlgeschlagen:",
                exc,
            )
            return

        self.window.append_log(
            f"Excel-Datei erfolgreich exportiert: {output}"
        )
        self.window.set_status(
            "Excel-Export abgeschlossen",
            100,
        )

    @staticmethod
    def _report_summary_from_local_files(rst_file: Path) -> ResultSummary | None:
        """Lädt eine bereits ausgewertete Ergebniszusammenfassung ohne DPF-Neulauf."""
        rst_file = Path(rst_file)
        result_json = rst_file.with_name(f"{rst_file.stem}_results.json")
        data = None
        if result_json.is_file():
            try:
                payload = json.loads(result_json.read_text(encoding="utf-8"))
                if isinstance(payload, dict):
                    data = payload
            except (OSError, ValueError, TypeError):
                data = None

        if data is None:
            cache_json = rst_file.with_name(
                f"{rst_file.stem}.bridgetool_cache.json"
            )
            if cache_json.is_file():
                try:
                    payload = json.loads(cache_json.read_text(encoding="utf-8"))
                    if isinstance(payload, dict) and isinstance(payload.get("summary"), dict):
                        data = payload["summary"]
                except (OSError, ValueError, TypeError):
                    data = None

        if not isinstance(data, dict):
            return None

        data = dict(data)
        data["rst_file"] = str(rst_file.resolve())
        for field_name in ("history_csv", "summary_json"):
            old_value = data.get(field_name)
            if old_value:
                local_path = rst_file.parent / Path(str(old_value)).name
                if local_path.is_file():
                    data[field_name] = str(local_path.resolve())
        try:
            return ResultSummary.from_dict(data)
        except (TypeError, ValueError):
            return None

    def _refresh_legacy_report_summary(
        self,
        rst_file: Path,
        analysis_type: str,
    ) -> ResultSummary | None:
        """Aktualisiert eine alte Ergebniszusammenfassung ausschließlich per DPF.

        Alte RST-Dateien bleiben unverändert. Es wird kein MAPDL-Lauf gestartet;
        lediglich die für die Berichtskurven nötige neue Summary/Cache-Struktur
        aus der vorhandenen RST erzeugt.
        """
        rst_file = Path(rst_file).resolve()
        if not rst_file.is_file():
            return None

        parameters: dict = {}
        if isinstance(self._loaded_result_parameters, dict):
            parameters.update(self._loaded_result_parameters)
        else:
            try:
                parameters.update(self.window.collect_parameters())
            except Exception:
                pass

        try:
            parameters = self._infer_case_from_result_files(
                rst_file.parent,
                rst_file,
                parameters,
            )
        except Exception:
            parameters = dict(parameters)

        target = analysis_type.strip().lower()
        parameters["analysis_type"] = target
        parameters["analysis_name"] = (
            "Statisch (Wanderlast)"
            if target == "static"
            else "Transient (dynamisch)"
        )
        # Für die Berichtskurven niemals unnötig RSOL/ESOL/SMISC lesen.
        parameters["selected_results"] = (
            ["displacement"]
            if target == "static"
            else ["displacement", "acceleration"]
        )
        parameters["scan_peak_only"] = False
        parameters["scan_include_reaction"] = False

        self.window.append_log(
            f"Alte Ergebniszusammenfassung erkannt; DPF aktualisiert nur die "
            f"Berichtsdaten aus {rst_file.name} (kein MAPDL-Neulauf)."
        )
        self.window.set_status(
            "Alte Ergebnisdaten werden mit DPF aktualisiert …",
            15,
        )

        def progress(message: str, value: int | None) -> None:
            self.window.set_status(message, value)

        try:
            summary = read_cached_or_from_gui_parameters(
                parameters,
                rst_file=rst_file,
                progress_callback=progress,
                include_stress=False,
                force_refresh=False,
            )
        except Exception as exc:
            self.window.append_log(
                f"DPF-Aktualisierung der alten Ergebniszusammenfassung fehlgeschlagen: {exc}"
            )
            return None

        self.window.append_log(
            f"Berichtsdaten aktualisiert: {rst_file.name}"
        )
        return summary

    def _report_summary_for_analysis(
        self,
        base_summary: ResultSummary,
        analysis_type: str,
    ) -> ResultSummary | None:
        target = analysis_type.strip().lower()
        current_type = str(getattr(base_summary, "analysis_type", "transient")).lower()
        if current_type == target:
            return base_summary
        if is_convergence_path(base_summary.rst_file):
            return None

        current_rst = Path(base_summary.rst_file)
        stem = current_rst.stem
        if target == "static":
            target_stem = stem if stem.endswith("_static") else f"{stem}_static"
        else:
            target_stem = stem[:-7] if stem.endswith("_static") else stem
        target_rst = current_rst.with_name(f"{target_stem}.rst")
        info = physical_case_info(current_rst)
        if info:
            root, train, speed, track, series = info
            if target == 'transient' and current_type == 'static':
                chosen = self.window._result_archive_root()
                if chosen is not None and chosen.parent.name == '_series' and not chosen.name.startswith('Statisch'):
                    series = chosen.name
            target_dir = selected_case_directory(dict(output_dir=root,train=train,speed_kmh=speed,track=track,analysis_type=target,result_series_id=series))
            target_rst = target_dir / f"{target_stem}.rst"
        if not target_rst.is_file():
            return None

        summary = self._report_summary_from_local_files(target_rst)
        if summary is not None:
            # Auch formal lesbare ältere Summaries können die neuen
            # Kontrollpunkt-Zeitverläufe noch nicht besitzen.
            has_times = bool(getattr(summary, "result_times_s", []))
            has_uz = bool(getattr(summary, "uz_control_history_mm", []))
            has_az = bool(getattr(summary, "az_control_history_m_s2", []))
            if has_times and has_uz and (target == "static" or has_az):
                return summary

        # RST existiert, aber Summary ist alt/inkompatibel: nur DPF neu lesen.
        return self._refresh_legacy_report_summary(target_rst, target)

    @staticmethod
    def _report_uz_series(summary: ResultSummary) -> tuple[list[float], list[float], str]:
        times = [float(v) for v in getattr(summary, "result_times_s", [])]
        values = [float(v) for v in getattr(summary, "uz_control_history_mm", [])]
        node_id = getattr(summary, "uz_control_node_id", None)
        label = (
            "Statisch"
            if str(getattr(summary, "analysis_type", "transient")).lower() == "static"
            else "Dynamisch"
        )
        if node_id is not None:
            label += f" · Node {node_id}"
        return times, values, label

    @staticmethod
    def _report_az_series(summary: ResultSummary) -> tuple[list[float], list[float], str]:
        times = [float(v) for v in getattr(summary, "result_times_s", [])]
        values = [float(v) for v in getattr(summary, "az_control_history_m_s2", [])]
        node_id = getattr(summary, "az_control_node_id", None)
        label = "Dynamisch"
        if node_id is not None:
            label += f" · Node {node_id}"
        label += " · " + str(getattr(summary, "acceleration_source", "Quelle unbekannt"))
        return times, values, label

    def _report_requested_control_node(self) -> int | None:
        spin = getattr(self.window, "report_control_node_spin", None)
        if spin is None:
            return None
        try:
            value = int(spin.value())
        except Exception:
            return None
        return value if value > 0 else None

    def _report_chart_metadata(
        self,
        summary: ResultSummary,
        *,
        quantity: str,
        unit: str,
        chart_type: str,
        source_file: str | Path | None = None,
    ) -> dict:
        """Metadaten für Grafik/CSV aus dem tatsächlich angezeigten Lastfall."""
        rst_file = Path(summary.rst_file).resolve()
        meta: dict = {}
        try:
            meta.update(case_metadata(rst_file.parent, rst_file))
        except Exception:
            pass
        loaded = (
            self._loaded_result_parameters
            if isinstance(self._loaded_result_parameters, dict)
            else {}
        )
        train = meta.get("train") or loaded.get("train") or ""
        speed = meta.get("speed_kmh", loaded.get("speed_kmh", ""))
        track = meta.get("track") or loaded.get("track") or ""
        return {
            "train_model": str(train),
            "speed_kmh": speed,
            "track": str(track),
            "quantity": str(quantity),
            "unit": str(unit),
            "chart_type": str(chart_type),
            "source_file": str(source_file or rst_file),
            "acceleration_source": str(getattr(summary, "acceleration_source", "")) if quantity.lower() == "az" else "",
            "result_series": next((x.name for x in rst_file.parents if x.name.startswith(("Rayleigh_", "Ohne_Daempfung", "Statisch"))), "Bestand"),
        }

    def _report_node_series(
        self,
        summary: ResultSummary,
        node_id: int,
        *,
        quantity: str,
    ) -> tuple[list[float], list[float], str]:
        read_quantity = quantity
        if (quantity == "acceleration" and getattr(summary, "acceleration_source", "") == NUMERICAL_ACCELERATION
                and getattr(summary, "acceleration_policy", "") == "numerical_confirmed_v1"):
            read_quantity = "acceleration_from_displacement"
        times, values, source = read_node_component_history_with_source(
            Path(summary.rst_file),
            int(node_id),
            quantity=read_quantity,
            component="Z",
        )
        if quantity == "displacement":
            values = [float(value) * 1000.0 for value in values]
        label = (
            "Statisch"
            if str(getattr(summary, "analysis_type", "transient")).lower() == "static"
            else "Dynamisch"
        )
        if quantity == "acceleration":
            self._report_node_acceleration_source = source
            label += " · " + source
        return times, values, f"{label} · Node {int(node_id)}"

    @Slot()
    def open_current_result_in_mapdl(self) -> None:
        if self._mesh_preview_busy():
            return
        """Öffnet den aktuell eingelesenen RST-Lastfall interaktiv in MAPDL /POST1."""
        if self._grafikstudio_busy():
            return
        summary = self._require_results()
        if summary is None:
            return
        if bridge_tool_mapdl_is_running():
            self.window.append_log(
                "MAPDL-Ergebnisansicht kann während einer laufenden BridgeTool-Berechnung nicht gestartet werden."
            )
            self.window.set_status("Laufende MAPDL-Berechnung zuerst beenden", 0)
            return

        rst_file = Path(summary.rst_file).resolve()
        executable = Path(CONFIG.mapdl_executable)
        if not rst_file.is_file():
            QMessageBox.warning(
                self.window, "RST nicht gefunden", f"Die RST-Datei existiert nicht mehr:\n{rst_file}"
            )
            return
        if not executable.is_file():
            QMessageBox.warning(
                self.window, "MAPDL nicht gefunden", f"MAPDL wurde nicht gefunden:\n{executable}"
            )
            return

        from models.mapdl_view import prepare_view, launch_view, selected_displacement_peak
        peak_time = None
        result_set = None
        component = "SUM"
        try:
            component, peak = selected_displacement_peak(summary, self.window.displacement_combo.currentData())
            if peak.get("result_set") is not None:
                candidate = int(peak["result_set"])
                if 1 <= candidate <= int(summary.number_of_result_sets):
                    result_set = candidate
            if peak.get("time_s") is not None:
                peak_time = float(peak["time_s"])
        except (TypeError, ValueError, AttributeError, OverflowError):
            pass
        if result_set is None and peak_time is None:
            self.window.append_log(f"Kein gespeicherter U{component}-Extremwert-SET; letzter Ergebnissatz wird angezeigt.")
        try:
            script = prepare_view(rst_file, result_set=result_set, peak_time=peak_time, component=component)
            launch_view(executable, script)
        except Exception as exc:
            self.window.append_log(f"FEHLER MAPDL-Ergebnisansicht: {exc}")
            QMessageBox.critical(self.window, "MAPDL konnte nicht geöffnet werden", str(exc))
            return
        self.window.append_log(f"Ergebnis wird in MAPDL geöffnet: {rst_file} · U{component} · SET={result_set or 'Zeit/LAST'} · APDL: {script}")
        self.window.append_log("Automatische GUI-Neuzeichnung versucht; Diagnose: bt_view_status.txt im APDL-Ordner. Falls nötig: /INPUT,paper_view,inp im MAPDL-Befehlsfeld.")
        self.window.set_status("MAPDL-Ergebnisansicht gestartet", 100)

    @Slot(dict)
    def open_convergence_archive(self, case: dict) -> None:
        self._invalidate_result_cache("Δt-Konvergenz ausgewählt")
        self._loaded_result_parameters = None
        self._active_convergence_archive = Path(case["convergence_directory"])
        self.window._convergence_retained_open = False
        self.window.configure_result_navigation(1)
        self.window.show_model_preview()
        self.window.update_results(displacement_title="Max. Vertikalverschiebung Uz")
        try:
            data = read_dt_convergence_series(self._active_convergence_archive, persist=False)
            finest = data.get("finest_record") or {}
            if not finest:
                raise ValueError("Keine auswertbaren Δt-Punkte.")
            self.window.update_results(max_displacement_mm=finest.get("uz_mm"),
                max_acceleration_m_s2=finest.get("az_m_s2"),
                displacement_title="Max. Vertikalverschiebung Uz")
            self.window.result_browser_detail_title.setText(self.window.result_browser_detail_title.text() +
                f"\nFeinster Punkt · Δt = {float(finest['effective_dt_s']):.9g} s")
            self.window.displacement_card.setToolTip(f"Node {finest.get('uz_node')} · t = {finest.get('uz_time_s')} s")
            self.window.acceleration_card.setToolTip(f"Node {finest.get('az_node')} · t = {finest.get('az_time_s')} s")
            self.window.set_status("Δt-Konvergenzergebnisse geladen", 100)
        except Exception as exc:
            self.window._show_compact_message(QMessageBox.Warning, "Δt-Konvergenz", str(exc))

    @Slot(str)
    def show_dt_convergence_chart(self, quantity: str) -> None:
        """Zeigt die gewählte Δt-Konvergenzkurve im großen Hauptfenster."""
        quantity = str(quantity).strip().lower()
        if quantity not in {"uz", "az"}:
            quantity = "uz"

        active_archive = getattr(self, "_active_convergence_archive", None)
        summary = self.last_result_summary if active_archive else self._require_results()
        if summary is None and not active_archive:
            return
        case_directory = Path(active_archive) if active_archive else Path(summary.rst_file).resolve().parent
        search_directories = [case_directory] if active_archive else [case_directory / DT_DIRECTORY, case_directory]
        info=physical_case_info(case_directory)
        if info and case_directory.name.startswith('Statisch'):
            chosen=self.window._result_archive_root()
            series=chosen.name if chosen is not None and chosen.parent.name=='_series' and not chosen.name.startswith('Statisch') else 'Ohne_Daempfung'
            from models.result_paths import legacy_directories
            related = dict(output_dir=info[0],train=info[1],speed_kmh=info[2],track=info[3],result_series_id=series,analysis_type='transient')
            candidates = [new_case_directory(related), selected_case_directory(related), *legacy_directories(related)]
            search_directories[0:0] = list(dict.fromkeys(p for d in candidates if physical_case_info(d) for p in (d / DT_DIRECTORY, d)))
        # Ein RST kann während Schutz-/Wiederherstellungslogik vorübergehend
        # aus _dt_finest_protected stammen. Die Historie liegt trotzdem im
        # eigentlichen Lastfallordner eine Ebene darüber.
        if case_directory.name == "_dt_finest_protected":
            search_directories.append(case_directory.parent)
        # Zusätzlich die nächsten zwei Eltern prüfen. Das macht die Anzeige
        # robust gegenüber Legacy-/Unterordnern, ohne fremde Lastfälle zu durchsuchen.
        # Do not accidentally read the convergence workbook of another damping branch.
        if not info:
            parent = case_directory.parent
            for _ in range(2):
                if parent not in search_directories:
                    search_directories.append(parent)
                parent = parent.parent

        data = None
        errors = []
        locked_errors = []
        # No collect_parameters(): reading a result must not write series settings.
        view_parameters = {}
        if active_archive:
            search_directories = [case_directory]
        for directory in search_directories:
            try:
                data = read_dt_convergence_series(directory, view_parameters, persist=False)
                break
            except DtHistoryLockedError as exc:
                locked_errors.append(str(exc))
            except Exception as exc:
                errors.append(f"{directory}: {exc}")

        if data is None:
            if locked_errors:
                message = locked_errors[0]
                self.window.append_log("Δt-Konvergenzdatei gesperrt: " + message)
                self.window._show_compact_message(
                    QMessageBox.Warning,
                    "Δt-Konvergenzdatei geöffnet",
                    "Die Δt-Konvergenzhistorie wurde gefunden, kann aber derzeit "
                    "nicht gelesen werden.\n\n"
                    "Schließe die Datei in Excel und versuche es erneut. "
                    "BridgeTool behandelt eine gesperrte Datei nicht mehr als "
                    "'nicht vorhanden'.",
                )
                return
            if errors:
                self.window.append_log(
                    "Δt-Konvergenz konnte nicht geladen werden: " + " | ".join(errors)
                )
            self.window._show_compact_message(
                QMessageBox.Information,
                "Keine Δt-Konvergenz",
                "Für den aktuell ausgewählten Lastfall wurde keine gespeicherte "
                "Δt-Konvergenzhistorie gefunden.\n\n"
                "Erwartet wird eine Datei '*_dt_Konvergenz.xlsx' im "
                "Lastfallordner. Berechne den Lastfall zuerst mit "
                "'Δt-Konvergenz' oder wähle den Lastfall aus, zu dem die "
                "Konvergenzhistorie gehört.",
            )
            return

        if quantity == "az" and len(data.get("az_control", [])) >= 2:
            dt_key = "az_control_dt"
            value_key = "az_control"
        elif quantity == "uz" and len(data.get("uz_control", [])) >= 2:
            dt_key = "uz_control_dt"
            value_key = "uz_control"
        else:
            dt_key = "az_dt" if quantity == "az" else "uz_dt"
            value_key = "az" if quantity == "az" else "uz"
        dt_values = list(data.get(dt_key, []))
        values = list(data.get(value_key, []))
        if len(dt_values) < 2 or len(values) < 2:
            self.window._show_compact_message(
                QMessageBox.Information,
                "Zu wenige Δt-Punkte",
                "Für die gewählte Konvergenzkurve werden mindestens zwei gespeicherte Δt-Punkte benötigt.",
            )
            return

        convergence_node = (
            data.get("az_control_node")
            if quantity == "az" and value_key == "az_control"
            else (data.get("uz_control_node") if quantity == "uz" and value_key == "uz_control" else None)
        )
        convergence_source = str(data.get("xlsx", ""))
        convergence_meta = self._report_chart_metadata(
            summary, quantity="Az" if quantity == "az" else "Uz",
            unit="m/s²" if quantity == "az" else "mm", chart_type=f"dt_{quantity}_convergence",
            source_file=convergence_source,
        ) if summary is not None else {"source_file": convergence_source,
            "quantity": quantity.upper(), "unit": "m/s²" if quantity == "az" else "mm",
            "chart_type": f"dt_{quantity}_convergence"}
        if summary is None:
            case = getattr(self.window, "_result_browser_selected_case", {}) or {}
            convergence_meta.update(train_model=case.get("train"), speed_kmh=case.get("speed"),
                track=case.get("track"), result_series=case.get("series_id"))
        convergence_meta.update({
            "analysis_type": "dt_convergence",
            "node_id": convergence_node,
        })
        self.window.show_dt_convergence_plot(
            quantity=quantity,
            dt_values=dt_values,
            values=values,
            source_file=convergence_source,
            control_node_id=convergence_node,
            convergence_status=(
                data.get("az_control_converged")
                if quantity == "az" and value_key == "az_control"
                else (data.get("uz_control_converged") if quantity == "uz" and value_key == "uz_control" else None)
            ),
            metadata=convergence_meta,
        )

        # The result cards continue to display the explicitly selected source.
        # Do not replace formal/retained RST values with points from an Excel history.

        label = "Uz" if quantity == "uz" else "Az"
        self.window.append_log(
            f"Δt-Konvergenzkurve {label} im Hauptfenster angezeigt: {data.get('xlsx', '')}"
        )
        self.window.set_status(f"Δt-Konvergenz · {label} angezeigt", 100)

    def open_beam_scope(self):
        if self._mesh_preview_busy():
            return
        if self.window._solver_ui_locked() or self._grafikstudio_busy():
            self.window._show_compact_message(QMessageBox.Warning, "Schnittgrößen", "Bitte laufende Berechnung oder Auswertung zuerst beenden.")
            return
        base = self.window._result_project_base()
        if not base:
            self.window._show_compact_message(QMessageBox.Warning, "Schnittgrößen", "Bitte Projektordner auswählen.")
            return
        from models.result_series import discover_series
        from beam_scope_dialog import BeamScopeDialog
        try:
            dialog = BeamScopeDialog(self.window, discover_series(base),
                self.window.bridge_model_edit.text().strip(), self.window._result_archive_root())
            if not dialog.sources:
                self.window._show_compact_message(QMessageBox.Warning, "Schnittgrößen", "Keine transienten RST-Dateien gefunden.")
            else:
                dialog.exec()
            dialog.deleteLater()
        except Exception as exc:
            self.window._show_compact_message(QMessageBox.Warning, "Schnittgrößen", str(exc))

    def open_node_speed_scan(self):
        if self._mesh_preview_busy():
            return
        previous = getattr(self, '_node_scan_dialog', None)
        if previous is not None and (previous.worker is not None or previous.isVisible()):
            from window_controls import restore_window
            restore_window(previous)
            return
        if getattr(self.window, "_queue_active", False) or any(
                t is not None and t.isRunning() for t in (self._result_thread, self._auto_scan_thread, self._mapdl_thread, self._modal_thread)):
            self.window._show_compact_message(QMessageBox.Warning, "Kontrollknoten", "Bitte laufende Berechnung oder Auswertung zuerst beenden.")
            return
        base = self.window._result_project_base()
        if not base:
            self.window._show_compact_message(QMessageBox.Warning, "Kontrollknoten", "Bitte Projektordner auswählen.")
            return
        from models.result_series import discover_series
        from node_speed_scan_dialog import NodeSpeedScanDialog
        try:
            if previous is not None and getattr(previous, 'project_base', None) == base:
                from window_controls import restore_window
                restore_window(previous)
                return
            if previous is not None:
                previous.deleteLater(); self._node_scan_dialog = None
            params = self._loaded_result_parameters or {}
            train = str(params.get("train") or next(iter(self.window._selected_trains), "A1")).upper().replace("HSLM-", "")
            track = str(params.get("track", self.window.track_combo.currentData() or "track1"))
            dialog = NodeSpeedScanDialog(self.window, discover_series(base), active_root=self.window._result_archive_root(),
                                         train=train, track=track, node=self._report_requested_control_node() or 0, project_base=base)
            if not dialog.sources:
                self.window._show_compact_message(QMessageBox.Warning, "Kontrollknoten", "Keine transienten Ergebnisserien gefunden.")
                dialog.deleteLater()
            else:
                self._node_scan_dialog = dialog
                dialog.show()
        except Exception as exc:
            self.window._show_compact_message(QMessageBox.Warning, "Kontrollknoten", str(exc))

    @Slot()
    def compare_result_series(self):
        if any(t is not None and t.isRunning() for t in (self._result_thread,self._auto_scan_thread,self._mapdl_thread,self._modal_thread)):
            self.window.append_log("Bitte laufende Berechnung zuerst beenden.")
            return
        from models.result_series import discover_series, series_cases, speed_curves
        from models.results_aggregator import find_summary
        from result_series_dialog import SeriesComparisonDialog
        base = self.window.output_dir_edit.text().strip()
        if not base:
            self.window.append_log("Bitte Projektordner auswählen."); return
        sources=discover_series(base)
        sources=[s for s in sources if series_cases(s,require_rst=False)]
        if len(sources)<2:
            self.window._show_compact_message(QMessageBox.Warning,"Vergleich", "Mindestens zwei Ergebnisserien erforderlich."); return
        params=self._loaded_result_parameters or {}
        train=str(params.get("train", self.window._selected_trains[0])).upper().replace("HSLM-", "")
        track=str(params.get("track", self.window.track_combo.currentData() or "track1"))
        speed=float(params.get("speed_kmh",self.window.speed_spin.value()))
        dialog=SeriesComparisonDialog(self.window,sources,train,track,speed,self._report_requested_control_node())
        if not dialog.exec(): return
        try:
            first,second,kind,train,track,speed,node=dialog.selection()
            quantity=kind.split("_")[1]; unit="mm" if quantity=="uz" else "m/s²"
            entries=[]; notes=[]
            chart_meta={"train_model":"HSLM-"+train,"track":track,"quantity":quantity.upper(),"unit":unit,"chart_type":"damping_"+kind,"analysis_type":"transient"}
            if kind.startswith("speed"):
                for i,source in enumerate((first,second)):
                    groups=speed_curves(source,train,track,quantity)
                    if not groups: raise ValueError(f"Keine {quantity.upper()}-Geschwindigkeitsdaten in {source.label}.")
                    for j,(method,points) in enumerate(groups.items()):
                        # Each method gets its own curve, never interpolate/fill absent speeds.
                        entries.append(dict(label=source.label+(" · "+("Ableitung" if "Ableitung" in method else "RST" if method==DIRECT_ACCELERATION else method) if quantity=="az" else ""), times=[p[0] for p in points], values=[p[1] for p in points],color=QColor("#555555" if i==0 else "#C8102E"),dash=bool(i or j),metadata={**chart_meta,"result_series":source.label,"acceleration_source":method if quantity=="az" else "","source_files":[p[2] for p in points],"source_file":str(source.root)}))
                notes=[f"HSLM-{train} · {track}","Globale Maxima je Lastfall; nur vorhandene Geschwindigkeiten.","Az-Quellen getrennt; Δt und Modell vor Interpretation prüfen."]
                x_label="Geschwindigkeit [km/h]"
            else:
                key=(train,float(speed),track,"transient")
                paths=[series_cases(x).get(key) for x in (first,second)]
                if any(p is None for p in paths): raise ValueError("Passende RST-Datei für Zug, Geschwindigkeit und Gleis fehlt.")
                data,_=find_summary(paths[0])
                if not node:
                    node=data.get("uz_control_node_id" if quantity=="uz" else "az_control_node_id")
                    if not node: raise ValueError("Bitte eine gemeinsame Node-ID eingeben (Auto-Knoten fehlt).")
                coords=[read_node_coordinates(path,int(node)) for path in paths]
                if any(not math.isclose(x,y,rel_tol=0,abs_tol=1e-6) for x,y in zip(*coords)):
                    raise ValueError(f"Node {node} hat unterschiedliche Koordinaten. Vergleich abgebrochen.")
                for i,(source,path) in enumerate(zip((first,second),paths)):
                    data,_=find_summary(path)
                    method="displacement" if quantity=="uz" else "acceleration_from_displacement" if data.get("acceleration_source")==NUMERICAL_ACCELERATION and data.get("acceleration_policy")=="numerical_confirmed_v1" else "acceleration"
                    times,values,actual=read_node_component_history_with_source(path,int(node),quantity=method,component="Z")
                    if quantity=="uz": values=[1000*v for v in values]
                    entries.append(dict(label=source.label+(" · "+("Ableitung" if actual==NUMERICAL_ACCELERATION else "RST") if quantity=="az" else ""),times=times,values=values,color=QColor("#555555" if i==0 else "#C8102E"),dash=bool(i),metadata={**chart_meta,"speed_kmh":speed,"node_id":node,"result_series":source.label,"acceleration_source":actual if quantity=="az" else "","source_file":str(path)}))
                notes=[f"HSLM-{train} · {speed:g} km/h · {track} · Node {node}","Identische Node-ID; originale Zeitraster (keine Interpolation).","Modellgleichheit und Δt vor Interpretation prüfen."]
                chart_meta.update(speed_kmh=speed,node_id=node)
                x_label="Zeit [s]"
            self.window.show_time_history_comparison(title=quantity.upper()+" · Vergleich der Ergebnisserien",y_label=f"{quantity.upper()} [{unit}]",x_label=x_label,series=entries,info_lines=notes,metadata=chart_meta)
            self.window.set_status("Ergebnisserien verglichen",100)
        except Exception as exc:
            self.window._show_compact_message(QMessageBox.Warning,"Vergleich nicht möglich",str(exc))
        finally:
            dialog.deleteLater()

    @Slot(str)
    def show_report_chart(self, chart_key: str) -> None:
        if chart_key == "model":
            self.window.show_model_preview()
            self.window.set_status("Modellansicht aktiviert", 100)
            return

        if ":" in chart_key:
            result_key, display_mode = chart_key.split(":", 1)
        else:
            result_key, display_mode = chart_key, "dynamic"
        display_mode = display_mode.strip().lower()

        summary = self._require_results()
        if summary is None:
            return

        dynamic_summary = self._report_summary_for_analysis(summary, "transient")
        static_summary = self._report_summary_for_analysis(summary, "static")
        manual_node = self._report_requested_control_node()

        if result_key == "az" and display_mode == "static":
            self.window.append_log(
                "Statische Analyse besitzt keine physikalische Beschleunigung."
            )
            self.window.set_status(
                "Az ist für statische Wanderlast nicht definiert",
                0,
            )
            return

        if display_mode == "dynamic":
            selected_summary = dynamic_summary
            mode_title = "Dynamisch"
        elif display_mode == "static":
            selected_summary = static_summary
            mode_title = "Statisch"
        else:
            selected_summary = None
            mode_title = "Dynamisch / Statisch"

        if display_mode in {"dynamic", "static"} and selected_summary is None:
            self.window.append_log(
                f"Kein passendes {mode_title.lower()}es Ergebnis für diesen Lastfall gefunden."
            )
            self.window.set_status(
                f"Kein {mode_title.lower()}es Vergleichsergebnis vorhanden",
                0,
            )
            return

        if result_key == "uz":
            if display_mode in {"dynamic", "static"}:
                try:
                    if manual_node is not None:
                        times, values, label = self._report_node_series(
                            selected_summary, manual_node, quantity="displacement"
                        )
                    else:
                        times, values, label = self._report_uz_series(selected_summary)
                except Exception as exc:
                    self.window.append_log(f"Kontrollpunkt konnte nicht gelesen werden: {exc}")
                    self.window.set_status("Kontrollpunkt nicht verfügbar", 0)
                    return
                if not times or not values:
                    self.window.set_status("Kein Uz-Zeitverlauf verfügbar", 0)
                    return
                peak_index = max(range(len(values)), key=lambda idx: abs(values[idx]))
                node_id = manual_node or getattr(selected_summary, "uz_control_node_id", None)
                info_lines = [
                    f"Darstellung: {mode_title}",
                    f"Kontrollpunkt: Node {node_id if node_id is not None else '—'}",
                    f"Max. |Uz| = {abs(values[peak_index]):.4f} mm",
                ]
                chart_meta = self._report_chart_metadata(
                    selected_summary,
                    quantity="Uz",
                    unit="mm",
                    chart_type=("uz_dynamic" if display_mode == "dynamic" else "uz_static"),
                )
                series_meta = dict(chart_meta)
                series_meta.update({
                    "analysis_type": str(getattr(selected_summary, "analysis_type", display_mode)),
                    "node_id": node_id,
                    "source_file": str(Path(selected_summary.rst_file).resolve()),
                })
                self.window.show_time_history_plot(
                    title=f"Uz-Verlauf · {mode_title}",
                    y_label="Uz [mm]",
                    times=times,
                    values=values,
                    info_lines=info_lines,
                    label=label,
                    metadata=chart_meta,
                    series_metadata=series_meta,
                )
                self.window.set_status(f"Uz · {mode_title} angezeigt", 100)
                return

            # Vergleich: beide Kurven werden zwingend am exakt gleichen
            # Kontrollpunkt direkt aus den beiden vorhandenen RST-Dateien
            # gelesen. Keine Neu-Berechnung in MAPDL und kein Fallback auf den
            # jeweiligen Extremknoten der anderen Analyse.
            compare_node = manual_node
            if compare_node is None and dynamic_summary is not None:
                compare_node = getattr(dynamic_summary, "uz_control_node_id", None)
            if compare_node is None and static_summary is not None:
                compare_node = getattr(static_summary, "uz_control_node_id", None)

            if compare_node is None:
                self.window.set_status("Kein gemeinsamer Kontrollpunkt verfügbar", 0)
                return
            if dynamic_summary is None or static_summary is None:
                missing = "dynamische" if dynamic_summary is None else "statische"
                message = (
                    f"Uz-Vergleich an Node {int(compare_node)} nicht möglich: "
                    f"Die {missing} RST/Ergebnisdatei fehlt. Es wird nicht auf "
                    "einen anderen Knoten ausgewichen."
                )
                self.window.append_log("FEHLER: " + message)
                self.window._show_compact_message(
                    QMessageBox.Warning,
                    "Uz-Vergleich nicht möglich",
                    message,
                )
                self.window.set_status("Uz-Vergleichsdaten fehlen", 0)
                return

            info_lines = [
                "Vergleich desselben Zugmodells, Geschwindigkeit und Gleises",
                f"Gemeinsamer Kontrollpunkt: Node {int(compare_node)}",
            ]
            series = []
            for candidate, color, dash in (
                (dynamic_summary, QColor("#C8102E"), False),
                (static_summary, QColor("#555555"), True),
            ):
                analysis_type = str(
                    getattr(candidate, "analysis_type", "transient")
                ).lower()
                try:
                    times, values, label = self._report_node_series(
                        candidate, int(compare_node), quantity="displacement"
                    )
                except Exception as exc:
                    message = (
                        f"Node {int(compare_node)} konnte aus "
                        f"{Path(candidate.rst_file).name} nicht gelesen werden: {exc}. "
                        "Der Vergleich wird abgebrochen; es wird kein anderer "
                        "Knoten verwendet."
                    )
                    self.window.append_log("FEHLER: " + message)
                    self.window._show_compact_message(
                        QMessageBox.Warning,
                        "Kontrollpunkt nicht lesbar",
                        message,
                    )
                    self.window.set_status("Gemeinsamer Kontrollpunkt nicht lesbar", 0)
                    return
                if not times or not values or len(times) != len(values):
                    message = (
                        f"Node {int(compare_node)} liefert in "
                        f"{Path(candidate.rst_file).name} keinen vollständigen Uz-Verlauf. "
                        "Der Vergleich wird ohne Fallback abgebrochen."
                    )
                    self.window.append_log("FEHLER: " + message)
                    self.window._show_compact_message(
                        QMessageBox.Warning,
                        "Uz-Zeitverlauf unvollständig",
                        message,
                    )
                    self.window.set_status("Uz-Vergleich unvollständig", 0)
                    return

                entry_meta = self._report_chart_metadata(
                    candidate,
                    quantity="Uz",
                    unit="mm",
                    chart_type="uz_comparison",
                )
                entry_meta.update({
                    "analysis_type": analysis_type,
                    "node_id": int(compare_node),
                    "source_file": str(Path(candidate.rst_file).resolve()),
                })
                series.append({
                    "label": label,
                    "times": times,
                    "values": values,
                    "color": color,
                    "dash": dash,
                    "metadata": entry_meta,
                })

            chart_meta = self._report_chart_metadata(
                dynamic_summary,
                quantity="Uz",
                unit="mm",
                chart_type="uz_comparison",
                source_file=dynamic_summary.rst_file,
            )
            chart_meta.update({
                "analysis_type": "transient+static",
                "node_id": int(compare_node),
            })
            self.window.show_time_history_comparison(
                title="Uz am gemeinsamen Kontrollpunkt · transient vs. statisch",
                y_label="Uz [mm]",
                x_label="Zeit / Lastparameter [s]",
                series=series,
                info_lines=info_lines,
                metadata=chart_meta,
            )
            self.window.set_status("Uz-Vergleich angezeigt", 100)
            return

        if result_key == "az":
            # Beschleunigung ist nur für die transiente Analyse definiert.
            if dynamic_summary is None:
                self.window.set_status("Kein dynamischer Az-Zeitverlauf vorhanden", 0)
                return
            try:
                if manual_node is not None:
                    times, values, label = self._report_node_series(
                        dynamic_summary, manual_node, quantity="acceleration"
                    )
                else:
                    times, values, label = self._report_az_series(dynamic_summary)
            except Exception as exc:
                self.window.append_log(f"Kontrollpunkt konnte nicht gelesen werden: {exc}")
                self.window.set_status("Kontrollpunkt nicht verfügbar", 0)
                return
            if not times or not values:
                self.window.set_status("Kein Az-Zeitverlauf verfügbar", 0)
                return
            peak_index = max(range(len(values)), key=lambda idx: abs(values[idx]))
            actual_source = self._report_node_acceleration_source if manual_node is not None else dynamic_summary.acceleration_source
            info_lines = [
                "Quelle: " + str(actual_source),
                f"Kontrollpunkt: Node {manual_node or getattr(dynamic_summary, 'az_control_node_id', None) or '—'}",
                f"Max. |Az| = {abs(values[peak_index]):.4f} m/s²",
            ]
            az_node_id = manual_node or getattr(dynamic_summary, "az_control_node_id", None)
            chart_meta = self._report_chart_metadata(
                dynamic_summary,
                quantity="Az",
                unit="m/s²",
                chart_type="az_dynamic",
            )
            chart_meta["acceleration_source"] = actual_source
            series_meta = dict(chart_meta)
            series_meta.update({
                "analysis_type": "transient",
                "node_id": az_node_id,
                "source_file": str(Path(dynamic_summary.rst_file).resolve()),
            })
            self.window.show_time_history_plot(
                title="Az-Verlauf · Dynamisch",
                y_label="Az [m/s²]",
                times=times,
                values=values,
                info_lines=info_lines,
                label=label,
                metadata=chart_meta,
                series_metadata=series_meta,
            )
            self.window.set_status("Az · Dynamisch angezeigt", 100)
            return

    @Slot(dict)
    def export_pdf(self, parameters: dict) -> None:
        summary = self._require_results()
        if summary is None:
            return

        default_file = (
            Path(summary.rst_file).parent
            / "PDF"
            / f"{Path(summary.rst_file).stem}_BridgeTool_Report.pdf"
        )
        default_file.parent.mkdir(parents=True, exist_ok=True)

        file_name, _ = QFileDialog.getSaveFileName(
            self.window,
            "PDF-Bericht speichern",
            str(default_file),
            "PDF-Bericht (*.pdf)",
        )

        if not file_name:
            return

        try:
            output = export_pdf(
                summary,
                parameters,
                Path(file_name),
            )
        except (ExportError, OSError) as exc:
            self._handle_error(
                "PDF-Export fehlgeschlagen:",
                exc,
            )
            return

        self.window.append_log(
            f"PDF-Bericht erfolgreich exportiert: {output}"
        )
        self.window.set_status(
            "PDF-Export abgeschlossen",
            100,
        )

    @Slot(dict)
    def export_animation(self, parameters: dict) -> None:
        summary = self._require_results()
        if summary is None:
            return

        default_file = (
            Path(summary.rst_file).parent
            / "Animation"
            / f"{Path(summary.rst_file).stem}_BridgeTool.gif"
        )
        default_file.parent.mkdir(parents=True, exist_ok=True)

        file_name, _ = QFileDialog.getSaveFileName(
            self.window,
            "Animation speichern",
            str(default_file),
            "GIF-Animation (*.gif);;MP4-Video (*.mp4)",
        )

        if not file_name:
            return

        try:
            output = create_animation(
                summary,
                parameters,
                Path(file_name),
            )
        except (AnimationExportError, OSError) as exc:
            self._handle_error(
                "Animationsexport fehlgeschlagen:",
                exc,
            )
            return

        self.window.append_log(
            f"Animation erfolgreich exportiert: {output}"
        )
        self.window.set_status(
            "Animationsexport abgeschlossen",
            100,
        )

    def _handle_error(
        self,
        context: str,
        error: Exception,
    ) -> None:
        message = f"{context} {error}"

        self.window.append_log(
            f"FEHLER: {message}"
        )
        self.window.set_status(
            "Fehler",
            0,
        )

        self.logger.error(
            "%s %s",
            context,
            error,
        )
