"""Where ReelDeal keeps its data, and its settings file."""

from __future__ import annotations

import copy
import json
import os
import sys
import threading
from contextlib import contextmanager
from pathlib import Path

from . import APP_NAME

PACKAGE_DIR = Path(__file__).resolve().parent
PROJECT_DIR = PACKAGE_DIR.parent
DEFAULT_PORT = 8795  # 8787 is a common default for other local tools

# Folders that never hold your movies (or that Plex/NAS software manages itself).
DEFAULT_EXCLUDES = [
    "$RECYCLE.BIN", "System Volume Information", ".recycle", "#recycle", "@eaDir", ".Trash-1000",
    "Windows", "Program Files", "Program Files (x86)", "ProgramData", "AppData", "steamapps",
    "node_modules", ".git", ".venv", "Plex Versions", "_Serato_",
    "ReelDeal Test Clips",  # ReelDeal's own 60 s clips (2.8); Plex sees them, the library doesn't
]

DEFAULT_SETTINGS = {
    "sources": [],  # [{"display": "P:\\", "path": "\\\\nas\\Media\\", "enabled": true}]
    "setups": [],  # each install sets up its own TVs (Settings page)
    "scan": {"workers": 6, "min_size_mb": 20, "probe_timeout_sec": 90, "frame_timeout_sec": 30, "exclude": DEFAULT_EXCLUDES},
    # Fix/encode jobs. An empty work_dir means <data folder>\work (a local disk: never encode over Wi-Fi).
    # max_attempts: runs per job before it stays failed (auto-retry with backoff); keep_resume_days: how long a
    # failed shrink's finished chunks are kept for Retry to resume from.
    "jobs": {"work_dir": "", "quarantine_name": ".reeldeal-quarantine", "remux_lanes": 2, "encode_lanes": 1,
             "cpu_lanes": 1, "max_attempts": 3, "keep_resume_days": 7},
    # Optional (2.10): with a token, ReelDeal asks Plex to rescan a folder right after a swap.
    "plex": {"url": "http://127.0.0.1:32400", "token": ""},
    # 4.1: GPU power profile while GPU encodes run (off = never touch the card's limit; see power.py)
    "power": {"profile": "off"},
}


def data_dir() -> Path:
    env = os.environ.get("REELDEAL_DATA")
    if env:
        p = Path(env)
    elif sys.platform == "win32":
        p = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")) / APP_NAME
    else:
        p = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share")) / "reeldeal"
    p.mkdir(parents=True, exist_ok=True)
    return p


class Settings:
    """settings.json in the data folder; missing keys fall back to defaults."""

    def __init__(self, folder: Path):
        self.path = folder / "settings.json"
        self._lock = threading.RLock()
        self.data = copy.deepcopy(DEFAULT_SETTINGS)
        if self.path.exists():
            try:
                saved = json.loads(self.path.read_text(encoding="utf-8"))
                for k, v in saved.items():
                    if isinstance(v, dict) and isinstance(self.data.get(k), dict):
                        self.data[k].update(v)
                    else:
                        self.data[k] = v
            except (OSError, ValueError):
                pass  # corrupt settings: run on defaults, don't crash

    def save(self) -> None:
        """Write only what differs from the defaults, so improved defaults reach existing users."""
        with self._lock:
            out = {}
            for k, v in self.data.items():
                d = DEFAULT_SETTINGS.get(k)
                if isinstance(v, dict) and isinstance(d, dict):
                    diff = {sk: sv for sk, sv in v.items() if d.get(sk) != sv}
                    if diff:
                        out[k] = diff
                elif v != d:
                    out[k] = v
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(out, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)

    @contextmanager
    def edit(self):
        """Read-modify-save as one step: `with settings.edit() as data: ...` saves on a clean exit."""
        with self._lock:
            yield self.data
            self.save()

    def __getitem__(self, key):
        return self.data[key]
