"""The data the widget shows, and small helpers the collectors share."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone

WORKING, WAITING, IDLE = "working", "waiting", "idle"


@dataclass
class Window:
    """One rate-limit window, e.g. Claude's 5-hour window."""
    label: str                      # "5h", "7d"
    used: float | None              # percent used, 0..100
    resets_at: float | None = None  # epoch seconds
    minutes: int | None = None      # window length, for the pace marker
    state: str = "ok"               # ok | untouched (window not started) | reset (rolled over since the reading)
    group: str = ""                 # model group, e.g. "Gemini" for agy


@dataclass
class Usage:
    windows: list[Window] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)  # plan, credits, ...
    as_of: float | None = None       # when the numbers were true (epoch seconds)
    source: str = ""                 # where they came from, e.g. "live" or "statusline snapshot"


@dataclass
class Agent:
    """A running session or subagent."""
    name: str
    state: str                       # working | waiting | idle
    detail: str = ""                 # what it is doing, e.g. "Bash: npm test"
    where: str = ""                  # project folder
    last_active: float | None = None  # epoch seconds
    kind: str = ""                   # e.g. subagent type, or "vscode" for a Codex thread
    children: list["Agent"] = field(default_factory=list)


@dataclass
class Activity:
    agents: list[Agent] = field(default_factory=list)
    processes: int = 0               # running CLI/app processes of this tool
    notes: list[str] = field(default_factory=list)
    empty_text: str = ""             # summary when there are no agents, e.g. "no model loaded"


@dataclass
class Provider:
    key: str                         # claude | codex | agy | ollama
    title: str
    has_usage: bool = True           # False for local tools without plan limits (Ollama)
    usage: Usage | None = None
    usage_error: str | None = None
    usage_fetched_at: float | None = None
    activity: Activity = field(default_factory=Activity)
    activity_error: str | None = None


def parse_time(value) -> float | None:
    """Epoch seconds from an epoch number (s or ms) or an ISO-8601 string."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return value / 1000 if value > 1e11 else float(value)
    text = str(value).strip()
    if text.isdigit():
        return parse_time(int(text))
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def fmt_span(seconds: float) -> str:
    """A short duration: 42s, 37m, 5h 07m, 3d 10h."""
    s = max(0, int(seconds))
    if s < 60:
        return f"{s}s"
    m = s // 60
    if m < 60:
        return f"{m}m"
    h, m = divmod(m, 60)
    if h < 24:
        return f"{h}h {m:02d}m"
    d, h = divmod(h, 24)
    return f"{d}d {h}h"


def mtime(path: str) -> float | None:
    try:
        return os.path.getmtime(path)
    except OSError:
        return None


def tail_json_lines(path: str, max_bytes: int = 256 * 1024) -> list[dict]:
    """The JSON objects on the last lines of a JSONL file (reads only its end)."""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - max_bytes))
            chunk = fh.read()
    except OSError:
        return []
    lines = chunk.split(b"\n")
    if size > max_bytes:
        lines = lines[1:]  # the first line is cut off
    out = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def short(text: str, limit: int = 120) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def folder_name(path: str | None) -> str:
    if not path:
        return ""
    path = str(path)
    if path.startswith("\\\\?\\"):
        path = path[4:]
    return os.path.basename(path.rstrip("\\/")) or path
