"""
BridgeTool 3.3
config.py

Zentrale Konfiguration des gesamten Programms.
Alle globalen Einstellungen werden ausschließlich hier verwaltet.
"""

from __future__ import annotations

import os
from pathlib import Path
from dataclasses import dataclass
from runtime_paths import project_root


# ============================================================
# Projektpfade
# ============================================================

PROJECT_ROOT = project_root()

OUTPUT_DIR = PROJECT_ROOT / "output_analysis"
TEMP_DIR = PROJECT_ROOT / "temp"
RESOURCE_DIR = PROJECT_ROOT / "resources"
ICON_DIR = PROJECT_ROOT / "icons"

# Der Standard-Ausgabepfad wird nur als Pfad definiert.
# Er wird nicht automatisch angelegt; der Benutzer wählt den
# tatsächlichen Ausgabeordner in der GUI aus.
TEMP_DIR.mkdir(exist_ok=True)


# ============================================================
# MAPDL
# ============================================================

LEGACY_MAPDL_PATH = Path(
    r"D:\ANSYS Inc\ANSYS Student\v261\ansys\bin\winx64\MAPDL.exe"
)


def _discover_mapdl_executable() -> Path:
    """Ermittelt MAPDL portabel; die frühere D:-Installation bleibt Fallback."""
    environment_candidates = [
        os.getenv("MAPDL_EXECUTABLE"),
        os.getenv("ANSYS_EXECUTABLE"),
    ]
    for value in environment_candidates:
        if value:
            candidate = Path(value)
            if candidate.is_file():
                return candidate

    direct_candidates = [
        LEGACY_MAPDL_PATH,
        Path(r"C:\Program Files\ANSYS Inc\ANSYS Student\v261\ansys\bin\winx64\MAPDL.exe"),
        Path(r"C:\Program Files\ANSYS Inc\v261\ansys\bin\winx64\ansys261.exe"),
    ]
    for candidate in direct_candidates:
        if candidate.is_file():
            return candidate

    roots = []
    program_files = os.getenv("ProgramFiles")
    if program_files:
        roots.append(Path(program_files) / "ANSYS Inc")
    roots.extend([
        Path(r"C:\Program Files\ANSYS Inc"),
        Path(r"D:\ANSYS Inc"),
        Path(r"D:\Program Files\ANSYS Inc"),
        Path(r"G:\ANSYS Inc"),
        Path(r"G:\Program Files\ANSYS Inc"),
    ])

    seen: set[str] = set()
    for root in roots:
        key = str(root).lower()
        if key in seen or not root.exists():
            continue
        seen.add(key)
        try:
            # Keine rekursive Vollsuche über die gesamte ANSYS-Installation:
            # die bekannten Layouts liegen direkt unter ``ANSYS Inc`` oder
            # ``ANSYS Inc/ANSYS Student``. Das hält den Programmstart schnell.
            version_dirs = []
            for base in (root, root / "ANSYS Student"):
                if base.is_dir():
                    version_dirs.extend(item for item in base.glob("v*") if item.is_dir())
            version_dirs = sorted(
                {item.resolve() for item in version_dirs},
                key=lambda item: item.name.lower(),
                reverse=True,
            )
        except OSError:
            continue
        for version_dir in version_dirs:
            winx64 = version_dir / "ansys" / "bin" / "winx64"
            if not winx64.is_dir():
                continue
            candidates = [
                winx64 / "MAPDL.exe",
                *sorted(winx64.glob("ansys*.exe"), reverse=True),
            ]
            for candidate in candidates:
                if candidate.is_file():
                    return candidate

    # Bewusster Fallback: main.py kann dann weiterhin eindeutig "nicht gefunden"
    # melden und zeigt den historisch erwarteten Pfad an.
    return LEGACY_MAPDL_PATH


DEFAULT_MAPDL_PATH = _discover_mapdl_executable()
MAPDL_EXECUTABLE = DEFAULT_MAPDL_PATH


# ============================================================
# Recheneinstellungen
# ============================================================

def _env_positive_int(name: str, default: int) -> int:
    """Liest eine positive Ganzzahl aus der Umgebung, sonst den Standardwert."""
    try:
        value = int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


# BridgeTool verwendet standardmäßig einen einzelnen MAPDL-Prozessor.
# Dadurch bleiben die Läufe reproduzierbar und es entstehen keine
# zusätzlichen parallelen _0/_1-Ergebnisdateien.
DEFAULT_PROCESSORS = 1

DEFAULT_TIMEOUT = None

STALL_TIMEOUT = 300

ANSYS_LOCK = "OFF"



# ============================================================
# Automatische Geschwindigkeitsanalyse
# ============================================================

AUTO_SCAN_MIN_SPEED_KMH = 144
AUTO_SCAN_MAX_SPEED_KMH = 360
AUTO_SCAN_FAST_STEP_KMH = 18
AUTO_SCAN_STANDARD_STEP_KMH = 6
AUTO_SCAN_STANDARD_HALF_WIDTH_KMH = 18
AUTO_SCAN_ADAPTIVE_STEP_KMH = 1

# ============================================================
# APDL-Ausgabe
# ============================================================

OUTPUT_MINIMAL = "minimal"
OUTPUT_STANDARD = "standard"
OUTPUT_FULL = "full"

DEFAULT_OUTPUT_LEVEL = OUTPUT_STANDARD


# ============================================================
# Ergebnis speichern
# ============================================================

SAVE_DISPLACEMENT = True
SAVE_ACCELERATION = True
SAVE_REACTION = True
SAVE_SMISC = True

# Ergebnisordner während laufender Serienberechnungen NICHT automatisch
# bereinigen. Erst nach abgeschlossener Analyse gezielt aufräumen.
AUTO_CLEANUP = False
# Nach einer vollständig erfolgreichen automatischen Geschwindigkeitsanalyse
# werden MAPDL-Arbeitsdateien und Parallel-Teilresultate (_0/_1/...) entfernt.
# Bei Abbruch/Fehler bleibt alles für die Diagnose erhalten.
AUTO_CLEANUP_AFTER_AUTO_SCAN = True
KEEP_MAPDL_DB = True
KEEP_MAPDL_OUT = True


# ============================================================
# Numerik
# ============================================================

MAX_TIME_STEP = 0.002

SPATIAL_SUBSTEPS = 4

COORDINATE_TOLERANCE = 1e-4


# ============================================================
# GUI
# ============================================================

WINDOW_TITLE = "BridgeTool 3.3"

COMPANY = "Universität Stuttgart"

VERSION = "3.3"


# ============================================================
# Logging
# ============================================================

LOG_FILE = OUTPUT_DIR / "BridgeTool.log"

LOG_LEVEL = "INFO"


# ============================================================
# Standard-Messpunkt
# ============================================================

DEFAULT_MONITOR_POINT = (
    32.75,
    3.55,
    10.05,
)


# ============================================================
# Dataclass
# ============================================================

@dataclass(frozen=True)
class Config:

    project_root: Path = PROJECT_ROOT

    output_dir: Path = OUTPUT_DIR

    temp_dir: Path = TEMP_DIR

    resource_dir: Path = RESOURCE_DIR

    icon_dir: Path = ICON_DIR

    mapdl_executable: Path = MAPDL_EXECUTABLE

    processors: int = DEFAULT_PROCESSORS

    timeout: float | None = DEFAULT_TIMEOUT

    stall_timeout: int = STALL_TIMEOUT


    auto_scan_min_speed_kmh: int = AUTO_SCAN_MIN_SPEED_KMH
    auto_scan_max_speed_kmh: int = AUTO_SCAN_MAX_SPEED_KMH
    auto_scan_fast_step_kmh: int = AUTO_SCAN_FAST_STEP_KMH
    auto_scan_standard_step_kmh: int = AUTO_SCAN_STANDARD_STEP_KMH
    auto_scan_standard_half_width_kmh: int = AUTO_SCAN_STANDARD_HALF_WIDTH_KMH
    auto_scan_adaptive_step_kmh: int = AUTO_SCAN_ADAPTIVE_STEP_KMH

    output_level: str = DEFAULT_OUTPUT_LEVEL

    save_displacement: bool = SAVE_DISPLACEMENT

    save_acceleration: bool = SAVE_ACCELERATION

    save_reaction: bool = SAVE_REACTION

    save_smisc: bool = SAVE_SMISC

    auto_cleanup: bool = AUTO_CLEANUP
    auto_cleanup_after_auto_scan: bool = AUTO_CLEANUP_AFTER_AUTO_SCAN
    keep_mapdl_db: bool = KEEP_MAPDL_DB
    keep_mapdl_out: bool = KEEP_MAPDL_OUT

    max_time_step: float = MAX_TIME_STEP

    spatial_substeps: int = SPATIAL_SUBSTEPS

    coordinate_tolerance: float = COORDINATE_TOLERANCE

    monitor_point: tuple = DEFAULT_MONITOR_POINT


CONFIG = Config()