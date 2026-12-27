"""Where PageForce keeps its files.

Running from source (python hub.py), everything stays in this folder, as
before. The installed Windows app keeps its program files in Program Files,
which Windows protects, so its settings, device list, pager assignments and
logs go to C:\\ProgramData\\PageForce instead. PAGEFORCE_DATA overrides both.
"""
from __future__ import annotations

import os
import pathlib
import sys

# Program files: the web app and the bundled firmware store
HERE = pathlib.Path(getattr(sys, "_MEIPASS", pathlib.Path(__file__).resolve().parent))
FROZEN = bool(getattr(sys, "frozen", False))


def _data_dir() -> pathlib.Path:
    if os.environ.get("PAGEFORCE_DATA"):
        d = pathlib.Path(os.environ["PAGEFORCE_DATA"])
    elif FROZEN:
        d = pathlib.Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")) / "PageForce"
    else:
        d = pathlib.Path(__file__).resolve().parent
    d.mkdir(parents=True, exist_ok=True)
    return d


DATA = _data_dir()                       # config.json, devices.json, assignments.json
LOGS = DATA / "logs"
FIRMWARE = (DATA / "firmware") if (DATA / "firmware").is_dir() or not (HERE / "firmware").is_dir() \
    else HERE / "firmware"               # an updated store in DATA wins over the bundled one
