from __future__ import annotations

import pathlib
import sys


def app_root() -> pathlib.Path:
    """Return the runtime root for source runs and PyInstaller builds."""
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return pathlib.Path(meipass).resolve()
        return pathlib.Path(sys.executable).resolve().parent
    return pathlib.Path(__file__).resolve().parent


def app_path(*parts: str) -> pathlib.Path:
    return app_root().joinpath(*parts)

