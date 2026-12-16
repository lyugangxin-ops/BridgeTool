"""Keep mutable project data outside a frozen application's resource directory."""
from pathlib import Path
import sys


def project_root() -> Path:
    if getattr(sys, 'frozen', False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def resource_root() -> Path:
    return Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parent))


def worker_command(module: str, *args: str) -> tuple[str, list[str]]:
    if module not in ('models.live_rst_worker', 'models.modal_preview'):
        raise ValueError(f'Unsupported worker: {module}')
    if getattr(sys, 'frozen', False):
        return str(project_root() / 'BridgeTool_worker.exe'), ['--worker', module, *args]
    return sys.executable, ['-m', module, *args]
