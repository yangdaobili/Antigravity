"""当前用户的 Windows Startup 启动项。"""

import os
import sys
from pathlib import Path

from .backend import _write_bytes


def get_startup_dir() -> Path:
    appdata = os.environ.get("APPDATA")
    if not appdata:
        raise OSError("无法定位当前用户的启动文件夹，APPDATA 未设置。")
    return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"


def get_autostart_file(startup_dir: Path | None = None) -> Path:
    folder = get_startup_dir() if startup_dir is None else Path(startup_dir)
    return folder / "AntigravityPromptCapsule.cmd"


def is_autostart_enabled(startup_dir: Path | None = None) -> bool:
    return get_autostart_file(startup_dir).is_file()


def enable_autostart(project_root: Path | None = None, startup_dir: Path | None = None) -> Path:
    if getattr(sys, "frozen", False):
        launcher = sys.executable.replace("%", "%%")
        command = f'start "" "{launcher}"'
    else:
        root = Path(__file__).resolve().parent.parent if project_root is None else Path(project_root).resolve()
        launcher = str(root / "启动提示词胶囊.bat").replace("%", "%%")
        command = f'"{launcher}"'
    destination = get_autostart_file(startup_dir)
    # The launcher is the last command, so cmd can transfer to it without CALL's second expansion.
    script = (
        "@echo off\r\n"
        "chcp 65001 >nul\r\n"
        "setlocal DisableDelayedExpansion\r\n"
        f'if exist "{launcher}" {command}\r\n'
    )
    _write_bytes(destination, script.encode("utf-8"))
    return destination


def disable_autostart(startup_dir: Path | None = None) -> None:
    get_autostart_file(startup_dir).unlink(missing_ok=True)


def toggle_autostart(project_root: Path | None = None, startup_dir: Path | None = None) -> bool:
    if is_autostart_enabled(startup_dir):
        disable_autostart(startup_dir)
        return False
    enable_autostart(project_root, startup_dir)
    return True
