"""Claude Code: plan usage from the statusline snapshot, sessions and subagents from ~/.claude.

Usage: Claude Code hands `rate_limits` (5-hour and 7-day used percentage + reset time) to the
statusline command on every refresh; a statusline wrapper saves that JSON to
~/.claude/usage/statusline.json. The numbers are account-wide, so the latest snapshot from any
session is the current state as of its age. Nothing here calls Anthropic.

Activity: every running Claude Code process keeps ~/.claude/sessions/<pid>.json with its session
id, name, cwd and status (busy / idle / ...). Files of exited processes stay behind, so a file
counts only while its pid is alive, is a Claude process, and (when recorded) started at the
recorded time. Subagents write ~/.claude/projects/<project>/<session>/subagents/agent-*.jsonl
with a .meta.json beside it; the meta has no `finished` field while the subagent runs.
"""
from __future__ import annotations

import glob
import json
import os
import time
from typing import Callable

from . import winproc
from .model import IDLE, WAITING, WORKING, Activity, Agent, Usage, Window, folder_name, mtime, parse_time, short, \
    tail_json_lines

CLAUDE_EXES = {"claude.exe", "node.exe", "bun.exe", "claude"}
SUBAGENT_STALE_S = 30 * 60      # an unfinished subagent with no write for this long is treated as gone
SUBAGENT_WORKING_S = 90         # written to within this window: working; else waiting (e.g. a long command)
_transcripts: dict[str, str] = {}


def home() -> str:
    return os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")


# ---------------------------------------------------------------- usage

WINDOWS = {"five_hour": ("5h", 300), "seven_day": ("7d", 10080)}


def read_usage(base: str, now: float | None = None) -> Usage:
    now = time.time() if now is None else now
    path = os.path.join(base, "usage", "statusline.json")
    if not os.path.exists(path):
        raise FileNotFoundError("no statusline snapshot yet (written by the statusline wrapper)")
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    limits = data.get("rate_limits") or {}
    if not limits:
        raise ValueError("the statusline JSON has no rate_limits")
    windows = []
    for key, value in limits.items():
        if not isinstance(value, dict) or value.get("used_percentage") is None:
            continue
        label, minutes = WINDOWS.get(key, (key.replace("_", " "), None))
        resets = parse_time(value.get("resets_at"))
        state = "reset" if resets is not None and resets <= now else "ok"
        windows.append(Window(label, float(value["used_percentage"]), resets, minutes, state))
    order = {"5h": 0, "7d": 1}
    windows.sort(key=lambda w: order.get(w.label, 2))
    return Usage(windows=windows, as_of=mtime(path), source="statusline snapshot")


# ---------------------------------------------------------------- activity

def session_state(status: str | None) -> tuple[str, str]:
    """(state, note) for a sessions/<pid>.json status."""
    s = (status or "").lower()
    if s == "busy":
        return WORKING, ""
    if s in ("idle", ""):
        return IDLE, ""
    if any(word in s for word in ("wait", "permission", "input", "approval", "blocked", "ask")):
        return WAITING, s.replace("_", " ")
    return IDLE, s.replace("_", " ")


def describe_tool(name: str, args: dict | None) -> str:
    args = args or {}
    if name.startswith("mcp__"):
        name = name.split("__")[-1]
    arg = ""
    if "command" in args:
        arg = str(args["command"]).strip().splitlines()[0] if str(args["command"]).strip() else ""
    elif "file_path" in args or "notebook_path" in args:
        arg = os.path.basename(str(args.get("file_path") or args.get("notebook_path")))
    elif "description" in args:
        arg = str(args["description"])
    elif "pattern" in args:
        arg = str(args["pattern"])
    elif "url" in args:
        arg = str(args["url"])
    elif "query" in args:
        arg = str(args["query"])
    elif "skill" in args:
        arg = str(args["skill"])
    return short(f"{name}: {arg}" if arg else name, 140)


def last_action(entries: list[dict]) -> str:
    """What a transcript's last steps say the session is doing."""
    for entry in reversed(entries):
        kind = entry.get("type")
        message = entry.get("message") or {}
        content = message.get("content")
        if kind == "assistant" and isinstance(content, list):
            for block in reversed(content):
                if block.get("type") == "tool_use":
                    return describe_tool(block.get("name", "?"), block.get("input"))
                if block.get("type") == "text" and block.get("text", "").strip():
                    return short("replying: " + block["text"], 140)
        if kind == "user":
            if isinstance(content, str) and content.strip():
                return short("on: " + content, 140)
            if isinstance(content, list) and any(b.get("type") == "text" for b in content if isinstance(b, dict)):
                text = " ".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
                if text.strip() and not text.lstrip().startswith("<"):
                    return short("on: " + text, 140)
    return ""


def find_transcript(base: str, session_id: str) -> str | None:
    path = _transcripts.get(session_id)
    if path and os.path.exists(path):
        return path
    found = glob.glob(os.path.join(glob.escape(os.path.join(base, "projects")), "*", session_id + ".jsonl"))
    if found:
        _transcripts[session_id] = found[0]
        return found[0]
    return None


def read_subagents(transcript: str, now: float) -> list[Agent]:
    folder = os.path.join(transcript[: -len(".jsonl")], "subagents")
    agents = []
    for meta_path in glob.glob(os.path.join(glob.escape(folder), "*.meta.json")):
        try:
            with open(meta_path, encoding="utf-8") as fh:
                meta = json.load(fh)
        except (OSError, ValueError):
            continue
        log = meta_path[: -len(".meta.json")] + ".jsonl"
        written = mtime(log) or mtime(meta_path) or 0
        # A running subagent's meta has no `finished` field yet; it gets `finished: true` at the
        # end (and `false` was only seen on agents that ended abnormally).
        if "finished" in meta or now - written > SUBAGENT_STALE_S:
            continue
        state = WORKING if now - written < SUBAGENT_WORKING_S else WAITING
        agents.append(Agent(
            name=meta.get("description") or os.path.basename(log),
            state=state,
            detail=last_action(tail_json_lines(log, 64 * 1024)),
            last_active=written,
            kind=meta.get("agentType") or "agent",
        ))
    agents.sort(key=lambda a: -(a.last_active or 0))
    return agents


def read_activity(base: str, procs: dict[int, winproc.Proc], now: float | None = None,
                  creation: Callable[[int], int | None] = winproc.creation_filetime) -> Activity:
    now = time.time() if now is None else now
    agents = []
    for path in glob.glob(os.path.join(glob.escape(os.path.join(base, "sessions")), "*.json")):
        try:
            with open(path, encoding="utf-8") as fh:
                info = json.load(fh)
        except (OSError, ValueError):
            continue
        pid = info.get("pid")
        proc = procs.get(pid) if isinstance(pid, int) else None
        if proc is None or proc.exe.lower() not in CLAUDE_EXES:
            continue  # left behind by a process that has exited
        started = info.get("procStart")
        if started and str(started).isdigit():
            actual = creation(pid)
            if actual is not None and abs(actual - int(started)) > 20_000_000:  # 2 s in FILETIME ticks
                continue  # the pid now belongs to another process
        session_id = info.get("sessionId") or ""
        state, note = session_state(info.get("status"))
        transcript = find_transcript(base, session_id) if session_id else None
        last = max(filter(None, [mtime(transcript) if transcript else None,
                                 parse_time(info.get("statusUpdatedAt") or info.get("updatedAt"))]), default=None)
        detail = note
        if transcript and state != IDLE:
            detail = last_action(tail_json_lines(transcript)) or note
        agents.append(Agent(
            name=info.get("name") or session_id[:8] or f"pid {pid}",
            state=state,
            detail=detail,
            where=folder_name(info.get("cwd")),
            last_active=last,
            kind=info.get("kind") or "",
            children=read_subagents(transcript, now) if transcript else [],
        ))
    rank = {WORKING: 0, WAITING: 1, IDLE: 2}
    agents.sort(key=lambda a: (rank.get(a.state, 3), -(a.last_active or 0)))
    processes = sum(1 for p in procs.values() if p.exe.lower() == "claude.exe")
    return Activity(agents=agents, processes=max(processes, len(agents)))
