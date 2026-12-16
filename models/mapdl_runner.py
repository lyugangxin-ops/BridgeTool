from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
from statistics import median
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Iterable


class MAPDLRunnerError(RuntimeError):
    """Fehler beim Starten oder Ausführen von ANSYS MAPDL."""


class MAPDLPauseRequested(MAPDLRunnerError):
    """Benutzer hat eine laufende BridgeTool-Analyse sauber pausiert."""


RESTART_CHECKPOINT_INTERVAL = 100
RESTART_MAX_FILES = 6
PAUSE_MESSAGE_PREFIX = "BRIDGETOOL_PAUSED:"


@dataclass(frozen=True)
class MAPDLRunRequest:
    """
    Einstellungen für einen MAPDL-Lauf.

    Beispiel:
        request = MAPDLRunRequest(
            apdl_file=Path("G:/MA/run_A1_300kmh_track1.apdl"),
            working_directory=Path("G:/MA"),
            job_name="A1_300_track1",
        )
    """

    apdl_file: Path
    working_directory: Path
    job_name: str

    executable: Path | None = None
    number_of_processors: int = 2
    memory_mb: int | None = None
    timeout_seconds: float | None = None

    # Für ANSYS Student ist meist "ansys" passend.
    product: str = "ansys"

    # MAPDL im Batch-Modus ohne grafische Oberfläche starten.
    batch_mode: bool = True

    # Vorhandene Lock-Datei entfernen, wenn kein MAPDL-Prozess mehr läuft.
    remove_stale_lock: bool = True

    # Vorhandene Ergebnisdateien mit gleichem Jobnamen überschreiben.
    overwrite_existing_results: bool = True

    # Hilfsläufe (z. B. Export einer Knotentabelle) erzeugen bewusst keine
    # RST-Datei. Für normale Berechnungen bleibt die Prüfung standardmäßig an.
    require_result_file: bool = True


@dataclass(frozen=True)
class MAPDLRunResult:
    executable: str
    command: list[str]
    working_directory: str
    job_name: str
    input_file: str
    output_file: str
    result_file: str
    error_file: str | None
    return_code: int
    duration_seconds: float
    result_file_exists: bool
    output_file_exists: bool


ProgressCallback = Callable[[str, int | None], None]
LogCallback = Callable[[str], None]


@dataclass(frozen=True)
class ExistingResultStatus:
    """Bewertung eines bereits vorhandenen MAPDL-Ergebnisses."""

    state: str
    message: str
    result_file: str
    output_file: str
    marker_file: str
    expected_sets: int | None
    actual_sets: int | None
    apdl_is_newer: bool
    last_set_readable: bool

    @property
    def is_complete(self) -> bool:
        return self.state == "complete"

    @property
    def must_recalculate(self) -> bool:
        return self.state in {
            "missing",
            "incomplete",
            "corrupt",
            "outdated",
            "unverified",
        }


# ---------------------------------------------------------------------------
# BridgeTool-owned MAPDL process registry
# ---------------------------------------------------------------------------
# Only processes started by this Python process are kept in memory. A small
# JSON record is additionally written below output_analysis/_cache so the PID
# remains attributable to BridgeTool if the GUI is closed unexpectedly.
_PROCESS_LOCK = threading.RLock()
_ACTIVE_PROCESSES: dict[int, subprocess.Popen] = {}
_ACTIVE_PROCESS_RECORDS: dict[int, Path] = {}
_ACTIVE_PROCESS_INFO: dict[int, tuple[Path, str]] = {}
_STOP_REQUESTED_PIDS: set[int] = set()
_ANALYSIS_STOP_EVENT = threading.Event()


def _process_record_directory(working_directory: Path) -> Path:
    directory = Path(working_directory).resolve()
    for candidate in (directory, *directory.parents):
        if candidate.name.lower() == "output_analysis":
            target = candidate / "_cache" / "mapdl_processes"
            target.mkdir(parents=True, exist_ok=True)
            return target
    target = directory / ".bridgetool" / "mapdl_processes"
    target.mkdir(parents=True, exist_ok=True)
    return target


def register_bridge_tool_mapdl_process(
    process: subprocess.Popen,
    *,
    executable: Path | str,
    working_directory: Path | str,
    job_name: str,
    source: str = "analysis",
) -> Path | None:
    """Register exactly one MAPDL process started by BridgeTool."""
    pid = int(process.pid)
    record_path: Path | None = None
    try:
        record_dir = _process_record_directory(Path(working_directory))
        record_path = record_dir / f"mapdl_{pid}.json"
        payload = {
            "pid": pid,
            "executable": str(Path(executable)),
            "executable_name": Path(executable).name,
            "working_directory": str(Path(working_directory)),
            "job_name": str(job_name),
            "source": str(source),
            "started_at_unix": time.time(),
        }
        temporary = record_path.with_suffix(record_path.suffix + ".tmp")
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        temporary.replace(record_path)
    except OSError:
        record_path = None

    with _PROCESS_LOCK:
        _ACTIVE_PROCESSES[pid] = process
        _ACTIVE_PROCESS_INFO[pid] = (Path(working_directory).resolve(), str(job_name))
        if record_path is not None:
            _ACTIVE_PROCESS_RECORDS[pid] = record_path
    return record_path


def unregister_bridge_tool_mapdl_process(pid: int) -> None:
    """Remove a finished BridgeTool MAPDL process from the process registry."""
    pid = int(pid)
    with _PROCESS_LOCK:
        _ACTIVE_PROCESSES.pop(pid, None)
        _ACTIVE_PROCESS_INFO.pop(pid, None)
        record_path = _ACTIVE_PROCESS_RECORDS.pop(pid, None)
    if record_path is not None:
        try:
            record_path.unlink(missing_ok=True)
        except OSError:
            pass


def bridge_tool_mapdl_is_running() -> bool:
    with _PROCESS_LOCK:
        processes = list(_ACTIVE_PROCESSES.values())
    return any(process.poll() is None for process in processes)


def bridge_tool_mapdl_pids() -> list[int]:
    with _PROCESS_LOCK:
        return sorted(
            pid for pid, process in _ACTIVE_PROCESSES.items()
            if process.poll() is None
        )


def clear_bridge_tool_analysis_stop() -> None:
    """Löscht einen alten Pause-Wunsch vor einem neuen/Fortsetzungs-Lauf."""
    _ANALYSIS_STOP_EVENT.clear()
    with _PROCESS_LOCK:
        _STOP_REQUESTED_PIDS.clear()


def bridge_tool_analysis_stop_requested() -> bool:
    return _ANALYSIS_STOP_EVENT.is_set()


def request_bridge_tool_mapdl_stop(
    *,
    log_callback: LogCallback | None = None,
) -> list[str]:
    """Fordert einen sauberen MAPDL-Stopp über ``Jobname.abt`` an.

    Für Full-Transient-Läufe entspricht das dem von MAPDL vorgesehenen
    Clean-Stop-Mechanismus. Der Solver beendet nicht mitten in einem bereits
    abgeschlossenen Zustand; Restart-Dateien bleiben erhalten.
    """
    _ANALYSIS_STOP_EVENT.set()
    with _PROCESS_LOCK:
        snapshot = [
            (pid, process, _ACTIVE_PROCESS_INFO.get(pid))
            for pid, process in _ACTIVE_PROCESSES.items()
            if process.poll() is None
        ]

    written: list[str] = []
    for pid, process, info in snapshot:
        if info is None:
            continue
        working_directory, job_name = info
        abort_file = working_directory / f"{job_name}.abt"
        try:
            abort_file.write_text("nonlinear\n", encoding="ascii")
        except OSError as exc:
            if log_callback is not None:
                log_callback(
                    f"Stop-Anforderung konnte nicht geschrieben werden: {abort_file} ({exc})"
                )
            continue
        with _PROCESS_LOCK:
            _STOP_REQUESTED_PIDS.add(int(pid))
        written.append(str(abort_file))
        if log_callback is not None:
            log_callback(
                f"Sicherer MAPDL-Stopp angefordert (PID {pid}); "
                "der aktuelle Solver-Schritt wird sauber beendet."
            )

    if not written and log_callback is not None:
        log_callback(
            "Pause angefordert. Sobald der aktuelle Lastfall/Arbeitsschritt beendet ist, "
            "wird die Serienanalyse angehalten."
        )
    return written


def _process_stop_requested(pid: int) -> bool:
    with _PROCESS_LOCK:
        return int(pid) in _STOP_REQUESTED_PIDS


def _clear_process_stop_request(pid: int) -> None:
    with _PROCESS_LOCK:
        _STOP_REQUESTED_PIDS.discard(int(pid))


def _resume_state_path(request: MAPDLRunRequest) -> Path:
    return Path(request.working_directory) / f"{request.job_name}.resume.json"


def _resume_apdl_path(request: MAPDLRunRequest) -> Path:
    return Path(request.working_directory) / f"{request.job_name}_resume.apdl"


def _restart_artifacts(request: MAPDLRunRequest) -> list[Path]:
    directory = Path(request.working_directory)
    job = re.escape(str(request.job_name))
    pattern = re.compile(rf"^{job}\.r\d+$", re.IGNORECASE)
    files: list[Path] = []
    try:
        for candidate in directory.iterdir():
            if candidate.is_file() and pattern.match(candidate.name):
                files.append(candidate)
    except OSError:
        pass
    return sorted(files)


def _load_resume_state(
    request: MAPDLRunRequest,
    source_apdl: Path,
) -> dict | None:
    state_file = _resume_state_path(request)
    if not state_file.is_file() or not source_apdl.is_file():
        return None
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict) or data.get("status") != "paused":
        return None
    if str(data.get("job_name")) != str(request.job_name):
        return None
    try:
        if str(data.get("source_apdl_sha256", "")).lower() != _sha256_file(source_apdl):
            return None
    except OSError:
        return None
    checkpoint = _positive_int(data.get("checkpoint_load_step"))
    if checkpoint is None:
        return None
    directory = Path(request.working_directory)
    if not (directory / f"{request.job_name}.rdb").is_file():
        return None
    if not (directory / f"{request.job_name}.ldhi").is_file():
        return None
    if not _restart_artifacts(request):
        return None
    return data


def mapdl_resume_available(
    request: MAPDLRunRequest,
    source_apdl: Path,
) -> bool:
    return _load_resume_state(request, Path(source_apdl).resolve()) is not None


def _discard_resume_state(
    request: MAPDLRunRequest,
    *,
    remove_restart_files: bool,
) -> None:
    paths = [
        _resume_state_path(request),
        _resume_apdl_path(request),
        Path(request.working_directory) / f"{request.job_name}.abt",
    ]
    if remove_restart_files:
        paths.extend([
            Path(request.working_directory) / f"{request.job_name}.rdb",
            Path(request.working_directory) / f"{request.job_name}.ldhi",
            *_restart_artifacts(request),
        ])
    for path in paths:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def _build_resume_apdl(
    request: MAPDLRunRequest,
    source_apdl: Path,
    state: dict,
) -> Path | None:
    checkpoint = _positive_int(state.get("checkpoint_load_step"))
    if checkpoint is None:
        return None
    try:
        lines = source_apdl.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None

    next_load_step = checkpoint + 1
    marker = re.compile(
        rf"^\s*!\s*BRIDGETOOL_LOADSTEP\s*,\s*{next_load_step}\s*,",
        re.IGNORECASE,
    )
    start_index = next((i for i, line in enumerate(lines) if marker.search(line)), None)
    if start_index is None:
        return None

    resume_file = _resume_apdl_path(request)
    prefix = [
        "! ============================================================",
        "! BridgeTool - automatische Fortsetzung einer pausierten Rechnung",
        f"! Restart ab Lastschritt {checkpoint}",
        "! ============================================================",
        f"RESUME,'{request.job_name}',rdb",
        "/SOLU",
        f"ANTYPE,,REST,{checkpoint},1,CONTINUE",
        "",
    ]
    resume_file.write_text("\n".join(prefix + lines[start_index:]) + "\n", encoding="utf-8")
    return resume_file

def _terminate_process_tree(process: subprocess.Popen, grace_seconds: float) -> bool:
    """Stop one BridgeTool-owned process tree without touching other ANSYS jobs."""
    if process.poll() is not None:
        return True
    pid = int(process.pid)

    if os.name == "nt":
        # First stop the exact PID tree. If it does not leave quickly, force
        # only this tree. Manually opened ANSYS/MAPDL instances are untouched.
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=max(1.0, grace_seconds),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
        try:
            process.wait(timeout=max(0.2, grace_seconds))
            return True
        except subprocess.TimeoutExpired:
            pass
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=5.0,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
    else:
        try:
            process.terminate()
        except OSError:
            pass
        try:
            process.wait(timeout=max(0.2, grace_seconds))
            return True
        except subprocess.TimeoutExpired:
            try:
                process.kill()
            except OSError:
                pass

    try:
        process.wait(timeout=5.0)
    except (subprocess.TimeoutExpired, OSError):
        return process.poll() is not None
    return True


def terminate_bridge_tool_mapdl_processes(
    *,
    grace_seconds: float = 3.0,
    log_callback: LogCallback | None = None,
) -> list[int]:
    """Terminate only MAPDL processes launched by this BridgeTool instance."""
    with _PROCESS_LOCK:
        snapshot = list(_ACTIVE_PROCESSES.items())

    terminated: list[int] = []
    for pid, process in snapshot:
        if process.poll() is None:
            if log_callback is not None:
                log_callback(f"BridgeTool-MAPDL PID {pid} wird beendet ...")
            _terminate_process_tree(process, grace_seconds)
            terminated.append(int(pid))
        unregister_bridge_tool_mapdl_process(pid)

    if terminated and log_callback is not None:
        log_callback(
            "BridgeTool-MAPDL beendet; die von diesen Prozessen belegte "
            "ANSYS-Lizenz wird freigegeben."
        )
    return terminated



class MAPDLRunner:
    """
    Startet MAPDL als externen Prozess und wartet auf das Ende der Berechnung.

    Die Implementierung verwendet bewusst subprocess statt einer zusätzlichen
    Python-ANSYS-Bibliothek. Dadurch bleibt BridgeTool unabhängig und kann eine
    vorhandene lokale MAPDL-Installation direkt verwenden.
    """

    def run(
        self,
        request: MAPDLRunRequest,
        progress_callback: ProgressCallback | None = None,
        log_callback: LogCallback | None = None,
        expected_result_sets: int | None = None,
        progress_completed_offset: int = 0,
        completion_source_apdl: Path | None = None,
    ) -> MAPDLRunResult:
        self._validate_request(request)

        executable = (
            request.executable.resolve()
            if request.executable is not None
            else self.find_mapdl_executable()
        )

        working_directory = request.working_directory.resolve()
        working_directory.mkdir(parents=True, exist_ok=True)

        apdl_file = request.apdl_file.resolve()
        job_name = self._sanitize_job_name(request.job_name)

        input_file = working_directory / f"{job_name}.inp"
        output_file = working_directory / f"{job_name}.out"
        result_file = working_directory / f"{job_name}.rst"
        error_file = working_directory / f"{job_name}.err"
        lock_file = working_directory / f"{job_name}.lock"

        initial_progress = 0
        if expected_result_sets and progress_completed_offset > 0:
            initial_progress = max(0, min(99, round(100 * progress_completed_offset / expected_result_sets)))
        self._notify(
            progress_callback,
            (
                "MAPDL-Fortsetzung wird vorbereitet ..."
                if progress_completed_offset > 0
                else "MAPDL-Lauf wird vorbereitet ..."
            ),
            initial_progress,
        )

        if apdl_file != input_file:
            shutil.copy2(apdl_file, input_file)

        if request.remove_stale_lock and lock_file.exists():
            try:
                lock_file.unlink()
            except OSError as exc:
                raise MAPDLRunnerError(
                    f"Lock-Datei konnte nicht entfernt werden: {lock_file}"
                ) from exc

        if request.overwrite_existing_results:
            # Ein abgebrochener Neulauf darf niemals alte Abschluss-/DPF-
            # Metadaten neben einer neuen Teil-RST zurücklassen. Sonst könnte
            # die Fortsetzungslogik die Teil-RST fälschlich als vollständig
            # einstufen. Deshalb werden alle fallbezogenen Statusdateien VOR
            # dem neuen MAPDL-Lauf atomar verworfen.
            self._remove_existing_output_files(
                result_file,
                output_file,
                error_file,
                working_directory / f"{job_name}.completed.json",
                working_directory / f"{job_name}_results.json",
                working_directory / f"{job_name}.bridgetool_cache.json",
                working_directory / f"{job_name}_history.csv",
            )

        command = self.build_command(
            executable=executable,
            request=request,
            job_name=job_name,
            input_file=input_file,
            output_file=output_file,
        )

        environment = os.environ.copy()
        environment["ANSYS_LOCK"] = "OFF"

        self._notify(
            progress_callback,
            ("MAPDL-Fortsetzung wird gestartet ..." if progress_completed_offset > 0 else "MAPDL wird gestartet ..."),
            initial_progress,
        )
        self._log(
            log_callback,
            f"MAPDL-Job: {job_name}",
        )
        self._log(
            log_callback,
            f"Eingabedatei: {input_file}",
        )

        start_time = time.perf_counter()

        try:
            process = subprocess.Popen(
                command,
                cwd=working_directory,
                env=environment,
                creationflags=self._windows_creation_flags(
                    request.batch_mode
                ),
            )
            register_bridge_tool_mapdl_process(
                process,
                executable=executable,
                working_directory=working_directory,
                job_name=job_name,
                source="analysis",
            )
            # Fortschritt wird ausschließlich aus nativen MAPDL-Solvermeldungen
            # gelesen. Eigene /COM-Fortschrittsmarker werden bewusst nicht
            # ausgewertet, weil MAPDL Eingabezeilen vorzeitig in die OUT-Datei
            # spiegeln kann und dadurch sonst fälschlich 100 % gemeldet würde.
            native_completed: set[tuple[int, int]] = set()
            native_last_load_step = 0
            native_last_substep = 0
            last_reported_completed = max(0, int(progress_completed_offset))
            last_report_time = 0.0
            last_output_size = 0
            output_remainder = ""

            # Typische MAPDL-Batchausgabe (Whitespace variiert je Version):
            # *** LOAD STEP     123   SUBSTEP     1  COMPLETED.    CUM ITER = ...
            native_completed_pattern = re.compile(
                r"LOAD\s+STEP\s+(\d+)\s+SUBSTEP\s+(\d+)\s+COMPLETED",
                re.IGNORECASE,
            )
            native_time_pattern = re.compile(
                r"\bTIME\s*=\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[Ee][+-]?\d+)?)",
                re.IGNORECASE,
            )
            native_time_value: float | None = None

            while process.poll() is None:
                elapsed = time.perf_counter() - start_time
                if (
                    request.timeout_seconds is not None
                    and elapsed > request.timeout_seconds
                ):
                    process.kill()
                    process.wait()
                    raise subprocess.TimeoutExpired(
                        command,
                        request.timeout_seconds,
                    )

                if output_file.exists():
                    try:
                        current_size = output_file.stat().st_size
                        if current_size < last_output_size:
                            last_output_size = 0
                            output_remainder = ""
                            native_completed.clear()
                            native_last_load_step = 0
                            native_last_substep = 0
                            last_reported_completed = max(0, int(progress_completed_offset))
                        if current_size > last_output_size:
                            with output_file.open(
                                "r",
                                encoding="utf-8",
                                errors="ignore",
                            ) as source:
                                source.seek(last_output_size)
                                chunk = source.read()
                                last_output_size = source.tell()

                            # Etwas Überlappung behalten, falls MAPDL eine Zeile
                            # zwischen zwei Poll-Zyklen schreibt.
                            text = output_remainder + chunk

                            # 1) Primärquelle: native MAPDL-Solvermeldungen.
                            for match in native_completed_pattern.finditer(text):
                                load_step = int(match.group(1))
                                substep = int(match.group(2))
                                native_completed.add((load_step, substep))
                                if (load_step, substep) >= (
                                    native_last_load_step,
                                    native_last_substep,
                                ):
                                    native_last_load_step = load_step
                                    native_last_substep = substep
                                    # TIME steht je nach MAPDL-Version auf derselben
                                    # oder einer unmittelbar folgenden Zeile.
                                    nearby = text[
                                        match.start(): min(len(text), match.end() + 320)
                                    ]
                                    tmatch = native_time_pattern.search(nearby)
                                    if tmatch:
                                        try:
                                            native_time_value = float(tmatch.group(1))
                                        except ValueError:
                                            pass

                            native_count = len(native_completed)
                            completed = max(
                                int(progress_completed_offset) + native_count,
                                native_last_load_step,
                            )
                            total = int(expected_result_sets or 0)
                            if total > 0:
                                completed = min(completed, total)
                            source_label = "MAPDL Solver"

                            if completed > last_reported_completed and total > 0:
                                last_reported_completed = completed
                                fraction = min(1.0, completed / total)
                                # Solange der MAPDL-Prozess noch läuft, darf der
                                # Balken nie 100 % anzeigen. Nach dem letzten SOLVE
                                # können noch POST26/Dateioperationen folgen. 100 %
                                # wird erst nach Prozessende und erfolgreicher RST-
                                # Vollständigkeitsprüfung gemeldet.
                                progress = max(0, min(99, round(100 * fraction)))
                                eta_text = ""
                                if completed > 1 and completed < total:
                                    remaining = elapsed * (total - completed) / completed
                                    eta_text = (
                                        f" · Restzeit ca. "
                                        f"{self._format_duration(remaining)}"
                                    )
                                native_detail = ""
                                if native_count > 0:
                                    native_detail = (
                                        f" · LOAD STEP {native_last_load_step}"
                                        f" / SUBSTEP {native_last_substep}"
                                    )
                                    if native_time_value is not None:
                                        native_detail += f" · TIME={native_time_value:.6g} s"
                                status_text = (
                                    f"{source_label}: {completed}/{total} abgeschlossen"
                                    f" · {fraction * 100:.1f} %"
                                    f"{native_detail}"
                                    f" · Laufzeit {self._format_duration(elapsed)}"
                                    f"{eta_text}"
                                )
                                self._notify(
                                    progress_callback,
                                    status_text,
                                    progress,
                                )

                            output_remainder = text[-1024:]
                    except OSError:
                        pass

                if elapsed - last_report_time >= 10.0:
                    last_report_time = elapsed
                    if last_reported_completed == 0:
                        self._notify(
                            progress_callback,
                            (
                                "MAPDL Solver initialisiert das Modell "
                                f"· Laufzeit {self._format_duration(elapsed)}"
                            ),
                            0,
                        )

                time.sleep(0.25)

            completed_return_code = process.returncode
            user_stop_requested = _process_stop_requested(process.pid)
            process_pid = int(process.pid)
            unregister_bridge_tool_mapdl_process(process.pid)
            _clear_process_stop_request(process_pid)
        except subprocess.TimeoutExpired as exc:
            if "process" in locals():
                unregister_bridge_tool_mapdl_process(process.pid)
            raise MAPDLRunnerError(
                "Die MAPDL-Berechnung hat das Zeitlimit überschritten."
            ) from exc
        except OSError as exc:
            raise MAPDLRunnerError(
                f"MAPDL konnte nicht gestartet werden: {executable}"
            ) from exc

        duration = time.perf_counter() - start_time

        if locals().get("user_stop_requested", False):
            source_apdl = Path(completion_source_apdl or request.apdl_file).resolve()
            checkpoint = (max(0, int(native_last_load_step)) // RESTART_CHECKPOINT_INTERVAL) * RESTART_CHECKPOINT_INTERVAL
            state_file = _resume_state_path(request)
            state_payload = {
                "version": 1,
                "status": "paused",
                "job_name": job_name,
                "source_apdl": str(source_apdl),
                "source_apdl_sha256": (_sha256_file(source_apdl) if source_apdl.is_file() else ""),
                "last_completed_load_step": int(native_last_load_step),
                "last_completed_substep": int(native_last_substep),
                "checkpoint_interval": RESTART_CHECKPOINT_INTERVAL,
                "checkpoint_load_step": int(checkpoint),
                "expected_result_sets": int(expected_result_sets or 0),
                "paused_at_unix": time.time(),
                "result_file": str(result_file),
                "output_file": str(output_file),
            }
            try:
                state_file.write_text(json.dumps(state_payload, ensure_ascii=False, indent=2), encoding="utf-8")
            except OSError:
                pass
            if checkpoint > 0:
                message = (
                    f"{PAUSE_MESSAGE_PREFIX} Berechnung pausiert nach LOAD STEP "
                    f"{native_last_load_step}; Fortsetzung ab Checkpoint {checkpoint}."
                )
            else:
                message = (
                    f"{PAUSE_MESSAGE_PREFIX} Berechnung pausiert nach LOAD STEP "
                    f"{native_last_load_step}; vor dem ersten 100er-Checkpoint wird der Lastfall beim Fortsetzen neu gestartet."
                )
            self._notify(progress_callback, message.removeprefix(PAUSE_MESSAGE_PREFIX).strip(), None)
            raise MAPDLPauseRequested(message)

        self._notify(
            progress_callback,
            "MAPDL-Prozess beendet · Ergebnisdatei wird geprüft ...",
            None,
        )

        result = MAPDLRunResult(
            executable=str(executable),
            command=command,
            working_directory=str(working_directory),
            job_name=job_name,
            input_file=str(input_file),
            output_file=str(output_file),
            result_file=str(result_file),
            error_file=str(error_file) if error_file.exists() else None,
            return_code=completed_return_code,
            duration_seconds=duration,
            result_file_exists=result_file.exists(),
            output_file_exists=output_file.exists(),
        )

        self._check_run_result(
            result,
            require_result_file=request.require_result_file,
        )

        if not request.require_result_file:
            self._notify(
                progress_callback,
                "MAPDL-Hilfslauf erfolgreich abgeschlossen.",
                100,
            )
            return result

        final_status = inspect_existing_result(
            request=request,
            expected_result_sets=expected_result_sets,
            require_fresh_result=False,
        )

        if not final_status.is_complete:
            raise MAPDLRunnerError(
                "MAPDL wurde beendet, aber die RST-Datei ist nicht vollständig. "
                f"Returncode: {result.return_code}. {final_status.message}"
            )

        self._write_completion_marker(
            request=request,
            result=result,
            expected_result_sets=expected_result_sets,
            actual_result_sets=final_status.actual_sets,
            source_apdl=completion_source_apdl,
        )
        _discard_resume_state(request, remove_restart_files=True)

        self._log(
            log_callback,
            "RST-Prüfung erfolgreich: "
            f"{final_status.actual_sets or 'unbekannt'} Ergebnissätze.",
        )

        self._notify(
            progress_callback,
            "MAPDL-Berechnung erfolgreich abgeschlossen.",
            100,
        )

        return result

    @staticmethod
    def build_command(
        executable: Path,
        request: MAPDLRunRequest,
        job_name: str,
        input_file: Path,
        output_file: Path,
    ) -> list[str]:
        command = [
            str(executable),
            "-b",
            "-p",
            request.product,
            "-j",
            job_name,
            "-np",
            str(request.number_of_processors),
            "-dir",
            str(request.working_directory.resolve()),
            "-i",
            str(input_file),
            "-o",
            str(output_file),
        ]

        if request.memory_mb is not None:
            command.extend(
                [
                    "-m",
                    str(request.memory_mb),
                ]
            )

        return command

    @staticmethod
    def find_mapdl_executable() -> Path:
        """
        Sucht typische MAPDL-Installationspfade unter Windows.

        Unterstützt unter anderem:
        - ANSYS 2026 R1: ansys261.exe
        - ältere Versionen wie ansys252.exe, ansys251.exe usw.
        """
        candidates: list[Path] = []

        environment_candidates = (
            os.environ.get("MAPDL_EXECUTABLE"),
            os.environ.get("ANSYS_EXECUTABLE"),
        )

        for value in environment_candidates:
            if value:
                candidates.append(Path(value))

        ansys_root = Path(r"C:\Program Files\ANSYS Inc")
        if ansys_root.exists():
            versions = sorted(
                (
                    path
                    for path in ansys_root.iterdir()
                    if path.is_dir() and path.name.lower().startswith("v")
                ),
                reverse=True,
            )

            for version_directory in versions:
                winx64 = (
                    version_directory
                    / "ansys"
                    / "bin"
                    / "winx64"
                )

                if not winx64.exists():
                    continue

                executable_candidates = sorted(
                    winx64.glob("ansys*.exe"),
                    reverse=True,
                )
                candidates.extend(executable_candidates)

        path_candidates = (
            shutil.which("ansys261"),
            shutil.which("ansys260"),
            shutil.which("ansys252"),
            shutil.which("ansys251"),
            shutil.which("ansys"),
        )

        for value in path_candidates:
            if value:
                candidates.append(Path(value))

        for candidate in candidates:
            if candidate.is_file():
                return candidate.resolve()

        raise MAPDLRunnerError(
            "MAPDL-Programm wurde nicht gefunden. "
            "Bitte MAPDL_EXECUTABLE als Umgebungsvariable setzen "
            "oder den Pfad im Controller übergeben."
        )

    @staticmethod
    def _validate_request(request: MAPDLRunRequest) -> None:
        if not request.apdl_file.is_file():
            raise MAPDLRunnerError(
                f"APDL-Datei nicht gefunden: {request.apdl_file}"
            )

        if request.number_of_processors < 1:
            raise MAPDLRunnerError(
                "number_of_processors muss mindestens 1 sein."
            )

        if request.memory_mb is not None and request.memory_mb < 256:
            raise MAPDLRunnerError(
                "memory_mb muss mindestens 256 MB betragen."
            )

        if (
            request.timeout_seconds is not None
            and request.timeout_seconds <= 0
        ):
            raise MAPDLRunnerError(
                "timeout_seconds muss positiv sein."
            )

        if request.executable is not None:
            if not request.executable.is_file():
                raise MAPDLRunnerError(
                    f"MAPDL-Programm nicht gefunden: {request.executable}"
                )

    @staticmethod
    def _sanitize_job_name(job_name: str) -> str:
        cleaned = "".join(
            character
            if character.isalnum() or character in {"_", "-"}
            else "_"
            for character in job_name.strip()
        )

        if not cleaned:
            raise MAPDLRunnerError(
                "Der MAPDL-Jobname darf nicht leer sein."
            )

        # MAPDL-Jobnamen besser relativ kurz halten.
        return cleaned[:64]

    @staticmethod
    def _remove_existing_output_files(
        *paths: Path,
    ) -> None:
        for path in paths:
            if path.exists():
                try:
                    path.unlink()
                except OSError as exc:
                    raise MAPDLRunnerError(
                        f"Vorhandene Datei konnte nicht entfernt werden: {path}"
                    ) from exc

    @staticmethod
    def _windows_creation_flags(
        batch_mode: bool,
    ) -> int:
        if os.name != "nt":
            return 0

        if batch_mode:
            return getattr(
                subprocess,
                "CREATE_NO_WINDOW",
                0,
            )

        return 0

    @staticmethod
    def _check_run_result(
        result: MAPDLRunResult,
        require_result_file: bool = True,
    ) -> None:
        # ANSYS/MAPDL kann unter Windows/Student in einzelnen Batch-Konstellationen
        # mit Returncode 7 enden, obwohl eine verwertbare OUT-/RST-Datei vorliegt.
        # Deshalb Returncode 7 nicht pauschal verwerfen: Bei normalen Rechnungen
        # prüft inspect_existing_result() anschließend die RST-Datei inhaltlich.
        if result.return_code not in (0, 7):
            raise MAPDLRunnerError(
                "MAPDL wurde mit einem Fehler beendet. "
                f"Returncode: {result.return_code}. "
                f"Ausgabedatei: {result.output_file}"
            )

        if not result.output_file_exists:
            raise MAPDLRunnerError(
                "MAPDL hat keine Ausgabedatei erzeugt."
            )

        if require_result_file and not result.result_file_exists:
            raise MAPDLRunnerError(
                "MAPDL wurde beendet, aber es wurde keine RST-Datei erzeugt. "
                f"Returncode: {result.return_code}. "
                f"Bitte Ausgabedatei prüfen: {result.output_file}"
            )

    @staticmethod
    def _write_completion_marker(
        *,
        request: MAPDLRunRequest,
        result: MAPDLRunResult,
        expected_result_sets: int | None,
        actual_result_sets: int | None,
        source_apdl: Path | None = None,
    ) -> None:
        marker_file = (
            Path(result.working_directory)
            / f"{result.job_name}.completed.json"
        )

        marker_source = Path(source_apdl or request.apdl_file).resolve()
        marker_data = {
            "job_name": result.job_name,
            "apdl_file": str(marker_source),
            "apdl_sha256": _sha256_file(marker_source),
            "result_file": result.result_file,
            "output_file": result.output_file,
            "return_code": result.return_code,
            "expected_result_sets": expected_result_sets,
            "actual_result_sets": actual_result_sets,
            "duration_seconds": result.duration_seconds,
            "completed_at_unix": time.time(),
        }

        marker_file.write_text(
            json.dumps(marker_data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    @staticmethod
    def _log(
        callback: LogCallback | None,
        message: str,
    ) -> None:
        if callback is not None:
            callback(message)

    @staticmethod
    def _notify(
        callback: ProgressCallback | None,
        message: str,
        progress: int | None,
    ) -> None:
        if callback is not None:
            callback(message, progress)

    @staticmethod
    def _format_duration(seconds: float) -> str:
        total_seconds = max(0, int(round(seconds)))
        hours, remainder = divmod(total_seconds, 3600)
        minutes, secs = divmod(remainder, 60)
        if hours:
            return f"{hours:d}:{minutes:02d}:{secs:02d}"
        return f"{minutes:02d}:{secs:02d}"



def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()

    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)

    return digest.hexdigest()


def _positive_int(value) -> int | None:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _positive_float(value) -> float | None:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not (parsed > 0.0):
        return None
    return parsed


def _read_generation_expectation(
    generated_apdl: Path,
) -> tuple[int | None, float | None, str | None]:
    """Liest Soll-Satzanzahl und Soll-Endzeit aus *Erzeugungs*-Metadaten.

    Wichtig: Ergebnis-/DPF-Dateien werden hier absichtlich NICHT als Quelle
    verwendet. Eine abgebrochene RST kann selbst eine plausible Satzanzahl
    melden; die unabhängige Sollgröße muss aus dem vor dem Solver erzeugten
    JSON/APDL stammen.
    """
    summary_file = generated_apdl.with_suffix(".json")
    if summary_file.is_file():
        try:
            data = json.loads(summary_file.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            data = {}
        if isinstance(data, dict):
            expected_sets = None
            for key in (
                "time_steps",
                "result_time_steps",
                "Ergebniszeitschritte",
            ):
                expected_sets = _positive_int(data.get(key))
                if expected_sets is not None:
                    break
            dt_s = _positive_float(data.get("dt_s"))
            expected_last_time = (
                expected_sets * dt_s
                if expected_sets is not None and dt_s is not None
                else None
            )
            if expected_sets is not None:
                return expected_sets, expected_last_time, "Erzeugungs-JSON"

    if generated_apdl.is_file():
        try:
            text = generated_apdl.read_text(
                encoding="utf-8", errors="replace"
            )
        except OSError:
            text = ""

        totals: list[int] = []
        # Aktuelle Dateien verwenden nur passive Kommentar-Marker; sie werden
        # von MAPDL nicht ausgeführt und können daher den Laufzeit-Fortschritt
        # nicht verfälschen. Der alte BRIDGETOOL_PROGRESS-Marker wird hier
        # ausschließlich als Kompatibilitäts-Fallback für historische APDLs
        # zur Bestimmung der Soll-Satzanzahl gelesen.
        for pattern in (
            r"BRIDGETOOL_LOADSTEP\s*,\s*\d+\s*,\s*(\d+)",
            r"BRIDGETOOL_PROGRESS\s*,\s*\d+\s*,\s*(\d+)",
        ):
            for match in re.finditer(pattern, text, flags=re.IGNORECASE):
                value = _positive_int(match.group(1))
                if value is not None:
                    totals.append(value)
        expected_sets = max(totals) if totals else None

        dt_match = re.search(
            r"!\s*Zeitschrittweite:\s*([0-9.eE+\-]+)\s*s",
            text,
            flags=re.IGNORECASE,
        )
        dt_s = _positive_float(dt_match.group(1)) if dt_match else None
        expected_last_time = (
            expected_sets * dt_s
            if expected_sets is not None and dt_s is not None
            else None
        )
        if expected_sets is not None:
            return expected_sets, expected_last_time, "APDL-Sollsatzmarker"

    return None, None, None


def _read_trusted_completion_expectation(
    marker_file: Path,
    *,
    result_file: Path,
    generated_apdl: Path,
) -> tuple[int | None, str | None]:
    """Fallback für alte Fälle ohne Erzeugungs-JSON/APDL-Marker.

    Nur ``expected_result_sets`` ist eine Sollgröße. ``actual_result_sets``
    darf NIE als Ersatz verwendet werden, weil genau dadurch ein abgebrochener
    Lauf seine eigene Teilanzahl zur vermeintlichen Sollanzahl machen würde.
    Außerdem muss der Marker jünger als die aktuelle RST sein; so wird ein
    alter Marker nach einem später abgebrochenen Neulauf verworfen.
    """
    if not marker_file.is_file() or not result_file.is_file():
        return None, None
    try:
        payload = json.loads(marker_file.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None, None
    if not isinstance(payload, dict):
        return None, None

    expected = _positive_int(payload.get("expected_result_sets"))
    if expected is None:
        return None, None

    try:
        # Der Marker wird NACH erfolgreicher RST-Prüfung geschrieben. Ist die
        # RST neuer, stammt der Marker sicher aus einem älteren Lauf.
        if marker_file.stat().st_mtime_ns < result_file.stat().st_mtime_ns:
            return None, None
    except OSError:
        return None, None

    if generated_apdl.is_file():
        marker_hash = str(payload.get("apdl_sha256") or "").strip().lower()
        if marker_hash:
            try:
                if marker_hash != _sha256_file(generated_apdl).lower():
                    return None, None
            except OSError:
                return None, None

    marker_result = Path(str(payload.get("result_file") or result_file.name)).name
    if marker_result.lower() != result_file.name.lower():
        return None, None

    return expected, "gültiger Abschlussmarker"


def _extract_last_time_from_support(support) -> float | None:
    """DPF-Versionen liefern die Zeitwerte über leicht verschiedene APIs."""
    try:
        frequencies = support.time_frequencies
    except Exception:
        return None

    for candidate in (
        getattr(frequencies, "data", None),
        getattr(frequencies, "data_as_list", None),
    ):
        if callable(candidate):
            try:
                candidate = candidate()
            except Exception:
                continue
        if candidate is None:
            continue
        try:
            values = list(candidate)
        except Exception:
            continue
        if values:
            try:
                return float(values[-1])
            except (TypeError, ValueError):
                pass
    return None


def _read_rst_integrity(
    result_file: Path,
) -> tuple[int | None, bool, str | None, float | None]:
    """Prüft Metadaten sowie Anfang/Mitte/Ende einer vorhandenen RST.

    Nur ``RST lässt sich öffnen`` reicht nicht: nach einem Abbruch kann eine
    Teil-RST durchaus lesbar sein. Daher werden mehrere Ergebnissätze physisch
    angefordert; die Sollanzahl wird anschließend unabhängig verglichen.
    """
    try:
        from ansys.dpf import core as dpf
    except ImportError:
        return None, False, (
            "ansys-dpf-core ist nicht installiert; "
            "die RST-Vollständigkeit kann nicht sicher geprüft werden."
        ), None

    try:
        model = dpf.Model(str(result_file))
        support = model.metadata.time_freq_support
        number_of_sets = int(support.n_sets)
        last_time = _extract_last_time_from_support(support)

        if number_of_sets <= 0:
            return (
                number_of_sets,
                False,
                "Die RST-Datei enthält keine Ergebnissätze.",
                last_time,
            )

        sentinel_sets = sorted({
            1,
            max(1, (number_of_sets + 1) // 2),
            number_of_sets,
        })

        try:
            result = model.results.displacement.on_time_scoping(sentinel_sets)
            fields_container = result.outputs.fields_container()
        except AttributeError:
            operator = dpf.operators.result.displacement()
            operator.inputs.data_sources.connect(model.metadata.data_sources)
            time_scoping = dpf.Scoping(
                ids=sentinel_sets,
                location=dpf.locations.time_freq,
            )
            operator.inputs.time_scoping.connect(time_scoping)
            fields_container = operator.outputs.fields_container()

        if len(fields_container) != len(sentinel_sets):
            return (
                number_of_sets,
                False,
                "Anfang/Mitte/Ende der RST konnten nicht vollständig gelesen werden.",
                last_time,
            )

        for field in fields_container:
            if len(field.data) == 0:
                return (
                    number_of_sets,
                    False,
                    "Mindestens ein geprüfter Ergebnissatz enthält keine Verschiebungsdaten.",
                    last_time,
                )

        return number_of_sets, True, None, last_time

    except Exception as exc:
        return None, False, f"DPF konnte die RST-Datei nicht lesen: {exc}", None


def _trusted_sibling_bytes_per_set(
    request: MAPDLRunRequest,
    *,
    current_result_file: Path,
) -> list[float]:
    """Referenzwerte aus nachweislich vollständigen Geschwisterfällen.

    Das ist nur eine zusätzliche Plausibilitätsprüfung. Es gibt KEINE feste
    100-MB-Grenze, weil Schnellscan/Standard/Fein und andere Modelle legitimer-
    weise unterschiedliche Dateigrößen besitzen. Verglichen werden nur Fälle
    im selben HSLM-/Berechnungsmodus-Ordner und die Dateigröße pro Soll-Satz.
    """
    case_directory = request.working_directory.resolve()
    from .result_paths import physical_case_info, new_case_directory, SPEED_TRACK
    info = physical_case_info(case_directory)
    if info:
        root, train, _, track, series = info
        kind = 'static' if case_directory.name.startswith('Statisch') else 'transient'
        train_dir = root / train
        if not train_dir.is_dir(): return []
        siblings = []
        for speed_dir in train_dir.iterdir():
            m = SPEED_TRACK.fullmatch(speed_dir.name)
            if not m or m['track'].lower() != track: continue
            siblings.append(new_case_directory(dict(output_dir=root,train=train,speed_kmh=float(m['speed'].replace('_','.')),track=track,analysis_type=kind,result_series_id=series)))
    else:
        mode_directory = case_directory.parent
        if not mode_directory.is_dir(): return []
        siblings = mode_directory.iterdir()

    ratios: list[float] = []
    for sibling in siblings:
        if not sibling.is_dir() or sibling.resolve() == case_directory:
            continue

        apdls = sorted(sibling.glob("run_*_transient.apdl"))
        if not apdls:
            apdls = sorted(sibling.glob("run_*_static.apdl"))
        if not apdls:
            continue
        sibling_apdl = apdls[0]
        try:
            current_meta=json.loads(Path(request.apdl_file).with_suffix('.json').read_text(encoding='utf-8'))
            sibling_meta=json.loads(sibling_apdl.with_suffix('.json').read_text(encoding='utf-8'))
            if set(current_meta.get('saved_results',[])) != set(sibling_meta.get('saved_results',[])):
                continue
        except (OSError,ValueError,TypeError):
            pass
        sibling_expected, _, _ = _read_generation_expectation(sibling_apdl)
        if sibling_expected is None:
            continue

        main_rsts = [
            path for path in sibling.glob("*.rst")
            if path.is_file() and not re.search(r"_\d+$", path.stem.lower())
        ]
        if len(main_rsts) != 1:
            continue
        sibling_rst = main_rsts[0]

        trusted = False
        results_json = sibling / f"{sibling_rst.stem}_results.json"
        if results_json.is_file():
            try:
                payload = json.loads(results_json.read_text(encoding="utf-8"))
                summary = payload.get("summary", payload)
                result_sets = _positive_int(
                    summary.get("number_of_result_sets")
                    if isinstance(summary, dict) else None
                )
                trusted = result_sets == sibling_expected
            except (OSError, ValueError, TypeError):
                trusted = False

        if not trusted:
            marker = sibling / f"{sibling_rst.stem}.completed.json"
            marker_expected, _ = _read_trusted_completion_expectation(
                marker,
                result_file=sibling_rst,
                generated_apdl=sibling_apdl,
            )
            if marker_expected == sibling_expected:
                try:
                    marker_payload = json.loads(marker.read_text(encoding="utf-8"))
                    marker_actual = _positive_int(marker_payload.get("actual_result_sets"))
                except (OSError, ValueError, TypeError):
                    marker_actual = None
                trusted = marker_actual == sibling_expected

        if not trusted:
            continue

        try:
            size = sibling_rst.stat().st_size
        except OSError:
            continue
        if size > 0:
            ratios.append(size / float(sibling_expected))

    return ratios


def _rst_size_sanity_error(
    request: MAPDLRunRequest,
    *,
    result_file: Path,
    expected_sets: int,
) -> str | None:
    """Erkennt stark verkleinerte Teil-RSTs relativ zu vollständigen Nachbarn."""
    references = _trusted_sibling_bytes_per_set(
        request,
        current_result_file=result_file,
    )
    if len(references) < 2:
        return None

    try:
        current_ratio = result_file.stat().st_size / float(expected_sets)
    except (OSError, ZeroDivisionError):
        return None

    reference_ratio = float(median(references))
    if reference_ratio <= 0:
        return None

    # Sehr konservativ: nur Dateien <60 % der typischen Bytes/Satz werden
    # verworfen. Damit fängt z. B. eine 80–90-MB-Teil-RST gegenüber normalen
    # ~200-MB-Standard-RSTs zuverlässig ab, ohne eine globale Größenannahme.
    if current_ratio < 0.60 * reference_ratio:
        current_mb = result_file.stat().st_size / (1024.0 * 1024.0)
        expected_mb = reference_ratio * expected_sets / (1024.0 * 1024.0)
        return (
            f"Die RST-Datei ist mit {current_mb:.1f} MB ungewöhnlich klein "
            f"(vergleichbare vollständige Fälle ca. {expected_mb:.1f} MB). "
            "Sie wird vorsichtshalber als unvollständig behandelt."
        )
    return None


def inspect_existing_result(
    *,
    request: MAPDLRunRequest,
    expected_result_sets: int | None = None,
    require_fresh_result: bool = True,
) -> ExistingResultStatus:
    """Prüft konservativ, ob ein vorhandenes Ergebnis wiederverwendet werden darf.

    Ein Lastfall wird NUR übersprungen, wenn eine unabhängige Soll-Satzanzahl
    bekannt ist UND die RST exakt diese Anzahl besitzt. Zusätzlich werden
    Anfang/Mitte/Ende physisch mit DPF gelesen, die Endzeit plausibilisiert und
    stark verkleinerte Dateien relativ zu vollständigen Geschwisterfällen
    verworfen. Dateigröße allein ist niemals ein Freigabekriterium.
    """
    working_directory = request.working_directory.resolve()
    job_name = MAPDLRunner._sanitize_job_name(request.job_name)

    result_file = working_directory / f"{job_name}.rst"
    output_file = working_directory / f"{job_name}.out"
    marker_file = working_directory / f"{job_name}.completed.json"

    try:
        explicit_expected = (
            int(expected_result_sets)
            if expected_result_sets is not None else 0
        )
    except (TypeError, ValueError):
        explicit_expected = 0

    expected_sets = explicit_expected if explicit_expected > 0 else None
    expected_last_time: float | None = None
    expectation_source: str | None = "expliziter Solverwert" if expected_sets else None

    generation_sets, generation_last_time, generation_source = (
        _read_generation_expectation(request.apdl_file)
    )
    if expected_sets is None and generation_sets is not None:
        expected_sets = generation_sets
        expected_last_time = generation_last_time
        expectation_source = generation_source
    elif expected_sets is not None and generation_sets == expected_sets:
        expected_last_time = generation_last_time

    if not result_file.is_file():
        return ExistingResultStatus(
            state="missing",
            message="Keine vorhandene RST-Datei gefunden.",
            result_file=str(result_file),
            output_file=str(output_file),
            marker_file=str(marker_file),
            expected_sets=expected_sets,
            actual_sets=None,
            apdl_is_newer=False,
            last_set_readable=False,
        )

    if expected_sets is None:
        marker_expected, marker_source = _read_trusted_completion_expectation(
            marker_file,
            result_file=result_file,
            generated_apdl=request.apdl_file,
        )
        if marker_expected is not None:
            expected_sets = marker_expected
            expectation_source = marker_source

    apdl_is_newer = (
        request.apdl_file.is_file()
        and request.apdl_file.stat().st_mtime
        > result_file.stat().st_mtime + 1e-6
    )

    if require_fresh_result and apdl_is_newer:
        return ExistingResultStatus(
            state="outdated",
            message=(
                "Die APDL-Datei wurde nach der RST-Datei geändert. "
                "Das Ergebnis ist veraltet."
            ),
            result_file=str(result_file),
            output_file=str(output_file),
            marker_file=str(marker_file),
            expected_sets=expected_sets,
            actual_sets=None,
            apdl_is_newer=True,
            last_set_readable=False,
        )

    actual_sets, readable, read_error, actual_last_time = _read_rst_integrity(
        result_file
    )

    if not readable:
        return ExistingResultStatus(
            state="corrupt",
            message=(read_error or "Die RST-Datei konnte nicht vollständig gelesen werden."),
            result_file=str(result_file),
            output_file=str(output_file),
            marker_file=str(marker_file),
            expected_sets=expected_sets,
            actual_sets=actual_sets,
            apdl_is_newer=apdl_is_newer,
            last_set_readable=False,
        )

    if expected_sets is None:
        return ExistingResultStatus(
            state="unverified",
            message=(
                f"Die RST-Datei ist lesbar ({actual_sets} Ergebnissätze), aber "
                "es fehlt eine unabhängige Soll-Satzanzahl aus Erzeugungs-JSON, "
                "APDL oder einem gültigen Abschlussmarker. Der Lastfall wird "
                "vorsichtshalber neu berechnet."
            ),
            result_file=str(result_file),
            output_file=str(output_file),
            marker_file=str(marker_file),
            expected_sets=None,
            actual_sets=actual_sets,
            apdl_is_newer=apdl_is_newer,
            last_set_readable=True,
        )

    if actual_sets != expected_sets:
        relation = "nur" if (actual_sets or 0) < expected_sets else "abweichend"
        return ExistingResultStatus(
            state="incomplete",
            message=(
                f"Die RST-Datei enthält {relation} {actual_sets} statt exakt "
                f"{expected_sets} erwarteten Ergebnissätzen. Der vorherige Lauf "
                "ist unvollständig oder gehört nicht eindeutig zu diesem Lastfall."
            ),
            result_file=str(result_file),
            output_file=str(output_file),
            marker_file=str(marker_file),
            expected_sets=expected_sets,
            actual_sets=actual_sets,
            apdl_is_newer=apdl_is_newer,
            last_set_readable=True,
        )

    if expected_last_time is not None and actual_last_time is not None:
        # Die APDL-TIME-Werte sind ein zweites, von der Satzanzahl unabhängiges
        # Kriterium. Ein halber Zeitschritt Toleranz wäre zu großzügig; die
        # Werte sollten praktisch identisch sein.
        tolerance = max(1e-6, abs(expected_last_time) * 1e-5)
        if abs(actual_last_time - expected_last_time) > tolerance:
            return ExistingResultStatus(
                state="incomplete",
                message=(
                    "Die RST-Endzeit stimmt nicht mit dem erzeugten Lastfall "
                    f"überein: {actual_last_time:.9g} s statt "
                    f"{expected_last_time:.9g} s. Der Lastfall wird neu berechnet."
                ),
                result_file=str(result_file),
                output_file=str(output_file),
                marker_file=str(marker_file),
                expected_sets=expected_sets,
                actual_sets=actual_sets,
                apdl_is_newer=apdl_is_newer,
                last_set_readable=True,
            )

    size_error = _rst_size_sanity_error(
        request,
        result_file=result_file,
        expected_sets=expected_sets,
    )
    if size_error:
        return ExistingResultStatus(
            state="incomplete",
            message=size_error,
            result_file=str(result_file),
            output_file=str(output_file),
            marker_file=str(marker_file),
            expected_sets=expected_sets,
            actual_sets=actual_sets,
            apdl_is_newer=apdl_is_newer,
            last_set_readable=True,
        )

    return ExistingResultStatus(
        state="complete",
        message=(
            "Vorhandene RST-Datei ist vollständig geprüft "
            f"({actual_sets}/{expected_sets} Ergebnissätze; "
            f"Quelle: {expectation_source or 'unbekannt'})."
        ),
        result_file=str(result_file),
        output_file=str(output_file),
        marker_file=str(marker_file),
        expected_sets=expected_sets,
        actual_sets=actual_sets,
        apdl_is_newer=apdl_is_newer,
        last_set_readable=True,
    )

def create_request_from_gui_parameters(
    parameters: dict,
    generated_apdl: Path,
    *,
    executable: Path | None = None,
    number_of_processors: int = 2,
    timeout_seconds: float | None = None,
) -> MAPDLRunRequest:
    """
    Erstellt eine MAPDLRunRequest aus den aktuellen GUI-Parametern.
    """
    output_directory = Path(parameters["output_dir"])
    train = str(parameters["train"])
    speed_kmh = float(parameters["speed_kmh"])
    track = str(parameters["track"])

    safe_train = (
        train.upper()
        .replace("HSLM-", "")
        .replace(" ", "_")
    )
    speed_label = f"{speed_kmh:g}".replace(".", "_")

    from .result_paths import job_name as case_job_name
    job_name = case_job_name(parameters, output_directory)

    return MAPDLRunRequest(
        apdl_file=generated_apdl,
        working_directory=output_directory,
        job_name=job_name,
        executable=executable,
        number_of_processors=number_of_processors,
        timeout_seconds=timeout_seconds,
    )


def run_from_gui_parameters(
    parameters: dict,
    generated_apdl: Path,
    *,
    executable: Path | None = None,
    number_of_processors: int = 2,
    timeout_seconds: float | None = None,
    progress_callback: ProgressCallback | None = None,
    log_callback: LogCallback | None = None,
    expected_result_sets: int | None = None,
) -> MAPDLRunResult:
    """
    Komfortfunktion für den Controller.
    """
    source_apdl = Path(generated_apdl).resolve()
    request = create_request_from_gui_parameters(
        parameters,
        source_apdl,
        executable=executable,
        number_of_processors=number_of_processors,
        timeout_seconds=timeout_seconds,
    )

    # Export in the calculation worker, using the exact solver input (also on
    # restart). The workbook is an optional audit artifact, not a solver input.
    from .load_excel import export_solver_node_loads
    try:
        if log_callback is not None:
            log_callback("Knotenlasten: Excel-Export wird geprüft …")
        if progress_callback is not None:
            progress_callback("Knotenlasten: Excel-Export …", None)
        workbook = export_solver_node_loads(source_apdl)
        if workbook is not None and log_callback is not None:
            log_callback(f"Knotenlasten: {workbook.name}")
    except Exception as error:
        if log_callback is not None:
            log_callback(f"WARNUNG: Knotenlasten-Excel nicht erstellt: {error}")
    if bridge_tool_analysis_stop_requested():
        raise MAPDLPauseRequested(f"{PAUSE_MESSAGE_PREFIX} Analyse pausiert.")

    progress_offset = 0
    resume_state = _load_resume_state(request, source_apdl)
    if resume_state is not None:
        checkpoint = _positive_int(resume_state.get("checkpoint_load_step")) or 0
        resume_apdl = _build_resume_apdl(request, source_apdl, resume_state)
        if checkpoint > 0 and resume_apdl is not None:
            try:
                (Path(request.working_directory) / f"{request.job_name}.abt").unlink(missing_ok=True)
            except OSError:
                pass
            request = replace(
                request,
                apdl_file=resume_apdl,
                overwrite_existing_results=False,
            )
            progress_offset = checkpoint
            if log_callback is not None:
                log_callback(
                    "Unterbrochene MAPDL-Berechnung gefunden: "
                    f"Fortsetzung ab Restart-Checkpoint LOAD STEP {checkpoint}."
                )
            if progress_callback is not None and expected_result_sets:
                progress_callback(
                    f"Fortsetzung ab Checkpoint {checkpoint}/{expected_result_sets}",
                    max(0, min(99, round(100 * checkpoint / expected_result_sets))),
                )
        else:
            if log_callback is not None:
                log_callback(
                    "Pausezustand gefunden, aber noch kein gültiger 100er-Restart-Checkpoint; "
                    "dieser Lastfall wird sicher vollständig neu gerechnet."
                )
            _discard_resume_state(request, remove_restart_files=True)
    else:
        state_file = _resume_state_path(request)
        if state_file.exists():
            if log_callback is not None:
                log_callback(
                    "Alter/inkompatibler Pausezustand wird verworfen; vollständiger Neulauf."
                )
            _discard_resume_state(request, remove_restart_files=True)

    try:
        return MAPDLRunner().run(
            request,
            progress_callback=progress_callback,
            log_callback=log_callback,
            expected_result_sets=expected_result_sets,
            progress_completed_offset=progress_offset,
            completion_source_apdl=source_apdl,
        )
    except MAPDLRunnerError as exc:
        # Falls die lokale Student-Installation einen Mehrkernlauf mit
        # Returncode 7 bereits beim Start ablehnt, einmal automatisch mit
        # einem Kern wiederholen. Echte Solver-/Modellfehler werden dadurch
        # nicht verschluckt: schlägt auch der 1-Kern-Lauf fehl, wird der Fehler
        # unverändert weitergegeben.
        if request.number_of_processors > 1 and "Returncode: 7" in str(exc):
            if log_callback is not None:
                log_callback(
                    "MAPDL-Mehrkernlauf wurde mit Returncode 7 beendet; "
                    "einmaliger Wiederholungsversuch mit 1 Prozessor."
                )
            retry_request = MAPDLRunRequest(
                apdl_file=request.apdl_file,
                working_directory=request.working_directory,
                job_name=request.job_name,
                executable=request.executable,
                number_of_processors=1,
                memory_mb=request.memory_mb,
                timeout_seconds=request.timeout_seconds,
                product=request.product,
                batch_mode=request.batch_mode,
                remove_stale_lock=request.remove_stale_lock,
                overwrite_existing_results=request.overwrite_existing_results,
                require_result_file=request.require_result_file,
            )
            return MAPDLRunner().run(
                retry_request,
                progress_callback=progress_callback,
                log_callback=log_callback,
                expected_result_sets=expected_result_sets,
                progress_completed_offset=progress_offset,
                completion_source_apdl=source_apdl,
            )
        raise
