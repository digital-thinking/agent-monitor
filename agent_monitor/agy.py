"""Google Antigravity (agy CLI and IDE): quota via `agy -p /usage`, conversations from ~/.gemini.

Usage: `agy -p /usage --output-format json` is answered by the CLI itself (no model turn); the
answer carries a `command.data` object. If an answer ever comes back without it, agy ran a model
turn instead, which costs quota, so the collector stops polling agy (`ModelTurnError`). The CLI
writes a log file per run; `--log-file` points it at one file of our own instead.

Activity: each conversation is a SQLite file in ~/.gemini/antigravity-cli/conversations (and
~/.gemini/antigravity/conversations for the IDE). Its .db / .db-wal modification time says when it
last changed. Those databases are never opened here: even a read-only SQLite connection touches a
WAL database's side files, which would fake the very timestamps used as the activity signal. The
summaries table next to them lags behind, so it is used only for titles.
"""
from __future__ import annotations

import glob
import json
import os
import shutil
import sqlite3
import time

from . import winproc
from .model import IDLE, WORKING, Activity, Agent, Usage, Window, folder_name, mtime, parse_time, short

WORKING_S = 120  # a conversation written to within this window, with agy running, is shown as working
GROUP_NAMES = {"gemini models": "Gemini", "claude and gpt models": "Claude+GPT"}


class ModelTurnError(RuntimeError):
    """agy answered /usage with a model turn instead of the built-in command."""


def home() -> str:
    return os.path.expanduser("~/.gemini")


# ---------------------------------------------------------------- usage

def fetch_usage(state_dir: str, now: float | None = None, timeout: float = 45) -> Usage:
    now = time.time() if now is None else now
    agy = shutil.which("agy")
    if not agy:
        raise FileNotFoundError("agy is not on PATH")
    log = os.path.join(state_dir, "agy-cli.log")
    try:
        os.remove(log)  # our own file: keep only the last run's log
    except OSError:
        pass
    run = winproc.run_quiet([agy, "-p", "/usage", "--output-format", "json", "--print-timeout", "20s",
                             "--log-file", log], timeout=timeout)
    try:
        answer = json.loads(run.stdout.decode("utf-8", errors="replace"))
    except ValueError:
        raise RuntimeError(f"agy gave no JSON (exit {run.returncode})") from None
    return parse_usage(answer, now)


def parse_usage(answer: dict, now: float) -> Usage:
    command = answer.get("command") if isinstance(answer, dict) else None
    if not isinstance(command, dict) or not isinstance(command.get("data"), dict):
        raise ModelTurnError("agy answered /usage with a model turn, not the built-in command; "
                             "agy polling stopped to save quota")
    windows = []
    for group in command["data"].get("groups") or []:
        name = group.get("name") or "?"
        label_group = GROUP_NAMES.get(name.lower(), name)
        for bucket in group.get("buckets") or []:
            left = bucket.get("remaining_fraction")
            if left is None:
                continue
            window = bucket.get("window")
            label, minutes = {"weekly": ("7d", 10080), "5h": ("5h", 300)}.get(window, (str(window), None))
            resets = parse_time(bucket.get("reset_time"))
            state = "ok"
            if resets is None or resets < 86400 * 366:  # an untouched window reports the epoch
                resets, state = None, "untouched"
            elif resets <= now:
                state = "reset"
            windows.append(Window(label, round((1 - float(left)) * 100, 1), resets, minutes, state, label_group))
    groups = list(dict.fromkeys(w.group for w in windows))
    windows.sort(key=lambda w: (groups.index(w.group), w.minutes or 0))  # 5-hour before weekly
    return Usage(windows=windows, as_of=now, source="live")


# ---------------------------------------------------------------- activity

def _titles(base: str) -> dict[str, str]:
    path = os.path.join(base, "conversation_summaries.db")
    if not os.path.exists(path):
        return {}
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1)
        try:
            return {cid: title for cid, title in
                    con.execute("select conversation_id, title from conversation_summaries") if title}
        finally:
            con.close()
    except sqlite3.Error:
        return {}


def _history(base: str) -> dict[str, dict]:
    """First prompt and workspace per conversation, from the CLI's prompt history."""
    out: dict[str, dict] = {}
    try:
        with open(os.path.join(base, "history.jsonl"), encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                cid = entry.get("conversationId")
                if cid and cid not in out and not str(entry.get("display", "")).startswith("/"):
                    out[cid] = entry  # the first real prompt, not a slash command like /model
    except OSError:
        pass
    return out


def read_activity(base: str, procs: dict[int, winproc.Proc], now: float | None = None,
                  recent_s: float = 30 * 60) -> Activity:
    now = time.time() if now is None else now
    cli = sum(1 for p in procs.values() if p.exe.lower() == "agy.exe")
    ide = any(p.exe.lower() == "antigravity.exe" for p in procs.values())
    notes = ["IDE open"] if ide else []
    agents = []
    for app in ("antigravity-cli", "antigravity"):
        folder = os.path.join(base, app)
        conversations = glob.glob(os.path.join(glob.escape(folder), "conversations", "*.db"))
        recent = []
        for db in conversations:
            written = max(filter(None, [mtime(db), mtime(db + "-wal")]), default=0)
            if now - written <= recent_s:
                recent.append((db, written))
        if not recent:
            continue
        titles, history = _titles(folder), _history(folder)
        running = cli if app == "antigravity-cli" else int(ide)
        for db, written in recent:
            cid = os.path.basename(db)[: -len(".db")]
            first = history.get(cid) or {}
            prompt = short(first.get("display") or "", 140)
            title = titles.get(cid) or prompt or cid[:8]
            agents.append(Agent(
                name=title,
                state=WORKING if running and now - written < WORKING_S else IDLE,
                detail=prompt if prompt and prompt != title else "",
                where=folder_name(first.get("workspace")),
                last_active=written,
                kind="ide" if app == "antigravity" else "cli",
            ))
    agents.sort(key=lambda a: (a.state != WORKING, -(a.last_active or 0)))
    return Activity(agents=agents, processes=cli, notes=notes)
