"""Settings in %LOCALAPPDATA%\\agent-monitor\\config.json (position, monitor, intervals, look)."""
from __future__ import annotations

import json
import os

DEFAULTS = {
    "mode": "widget",            # widget | screen (fullscreen on one monitor)
    "monitor": None,             # monitor number for screen mode (1 = primary)
    "x": None,                   # widget position; None = top right of the primary screen
    "y": None,
    "topmost": True,
    "opacity": 1.0,
    "size": 1.0,                 # text and layout scale
    "width": 360,                # widget width at size 1.0, in 96-dpi pixels
    "mini": False,               # widget shows only the 5-hour and weekly bars of each tool
    "activity_interval_s": 15,   # local files: sessions, threads, conversations, Claude snapshot
    "codex_interval_s": 300,     # spawns `codex app-server` for live limits
    "agy_interval_s": 600,       # spawns `agy -p /usage`
    "recent_minutes": 30,        # how long finished Codex/agy conversations stay listed
    "max_agents": 5,             # rows per tool in widget mode
    "kindle": False,             # also show the monitor on a Kindle Fire over adb
    "kindle_interval_s": 10,     # how often a new frame is pushed to the Kindle
    "kindle_device": None,       # adb serial; None = the first Amazon device adb lists
    "adb": None,                 # path to adb.exe; None = PATH, then the usual install folders
}


def state_dir() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~/.local/state")
    path = os.path.join(base, "agent-monitor")
    os.makedirs(path, exist_ok=True)
    return path


def load() -> dict:
    cfg = dict(DEFAULTS)
    try:
        with open(os.path.join(state_dir(), "config.json"), encoding="utf-8") as fh:
            saved = json.load(fh)
        cfg.update({k: v for k, v in saved.items() if k in DEFAULTS})
    except (OSError, ValueError):
        pass
    return cfg


def save(cfg: dict) -> None:
    path = os.path.join(state_dir(), "config.json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({k: cfg.get(k) for k in DEFAULTS}, fh, indent=2)
    os.replace(tmp, path)
