from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import Final

from runtime_paths import project_root, resource_root

# The separate console bootloader preserves stdout for Qt QProcess workers.
if __name__ == "__main__" and len(sys.argv) >= 3 and sys.argv[1] == "--worker":
    import runpy
    module = sys.argv[2]
    if module not in ("models.live_rst_worker", "models.modal_preview"):
        raise SystemExit(2)
    sys.argv = [module, *sys.argv[3:]]
    runpy.run_module(module, run_name="__main__", alter_sys=True)
    raise SystemExit(0)

from PySide6.QtCore import QCoreApplication
from PySide6.QtGui import QFont, QIcon
from PySide6.QtWidgets import QApplication

from controller import BridgeToolController
from gui import BridgeToolWindow
from models.config import CONFIG


APP_NAME: Final[str] = "BridgeTool"
APP_VERSION = "3.4.24"
ORGANIZATION_NAME: Final[str] = "BridgeTool Project"


def configure_logging() -> None:
    log_dir = project_root() / "temp"
    log_dir.mkdir(parents=True, exist_ok=True)
    handlers = [logging.FileHandler(log_dir / "BridgeTool.log", encoding="utf-8")]
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler())
    logging.basicConfig(
        level=logging.INFO,
        handlers=handlers,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def get_project_root() -> Path:
    return project_root()


def ensure_project_directories(
    project_root: Path,
) -> None:
    required_directories = (
        project_root / "temp",
        project_root / "resources",
        project_root / "icons",
        project_root / "models",
    )

    for directory in required_directories:
        directory.mkdir(
            parents=True,
            exist_ok=True,
        )


def create_application() -> QApplication:
    existing_application = QApplication.instance()

    if existing_application is not None:
        return existing_application

    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("BridgeTool.Project.BridgeTool")
        except (AttributeError, OSError):
            pass
    application = QApplication(sys.argv)
    application.setWindowIcon(QIcon(str(resource_root() / "icons" / "BridgeTool.ico")))

    QCoreApplication.setApplicationName(APP_NAME)
    QCoreApplication.setApplicationVersion(APP_VERSION)
    QCoreApplication.setOrganizationName(
        ORGANIZATION_NAME
    )

    application.setFont(
        QFont("Segoe UI", 10)
    )
    application.setQuitOnLastWindowClosed(True)

    return application



def check_dpf_available() -> bool:
    try:
        from ansys.dpf import core as _dpf  # noqa: F401
        return True
    except ImportError:
        return False


def check_mapdl_available() -> bool:
    return CONFIG.mapdl_executable.is_file()

def main() -> int:
    configure_logging()

    logger = logging.getLogger(APP_NAME)
    project_root = get_project_root()

    try:
        ensure_project_directories(project_root)

        application = create_application()

        window = BridgeToolWindow()
        window.setWindowTitle(APP_NAME)

        controller = BridgeToolController(window)

        # Referenz behalten, damit der Controller nicht vom
        # Python-Garbage-Collector entfernt wird.
        window.controller = controller

        mapdl_available = check_mapdl_available()
        dpf_available = check_dpf_available()

        window.show_environment_status(
            mapdl_available=mapdl_available,
            dpf_available=dpf_available,
            mapdl_path=str(CONFIG.mapdl_executable),
        )

        if not mapdl_available:
            window.set_status("MAPDL nicht gefunden", 0)
        elif not dpf_available:
            window.set_status("DPF nicht installiert", 0)
        else:
            window.set_status("Bereit", 0)

        window.show()

        logger.info(
            "%s %s wurde gestartet. Projektverzeichnis: %s",
            APP_NAME,
            APP_VERSION,
            project_root,
        )

        return application.exec()

    except Exception:
        logger.exception(
            "BridgeTool konnte nicht gestartet werden."
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
