"""Codex CLI / desktop app: live plan usage via `codex app-server`, threads from ~/.codex.

Usage: a short-lived `codex app-server` (JSON-RPC over stdio) answers `account/rateLimits/read`
from the account, without a model turn. If that fails, the last `rate_limits` record a session
rollout wrote is used instead (snake_case there, camelCase in the live answer).

Activity: ~/.codex/state_<n>.sqlite lists threads with their rollout file; the rollout's
task_started / task_complete events say whether a turn is running.
"""
from __future__ import annotations

import glob
import json
import os
import queue
import re
import shutil
import sqlite3
import subprocess
import threading
import time
from datetime import datetime

from . import __version__, winproc
from .model import IDLE, WAITING, WORKING, Activity, Agent, Usage, Window, folder_name, mtime, parse_time, short, \
    tail_json_lines

RUNNING_STALE_S = 10 * 60   # a turn that started but wrote nothing for this long is shown as waiting
_codex_cmd: list[str] | None = None


def home() -> str:
    return os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")


def window_label(minutes: int | None) -> str:
    if not minutes:
        return "?"
    if minutes == 300:
        return "5h"
    if minutes == 10080:
        return "7d"
    if minutes % 1440 == 0:
        return f"{minutes // 1440}d"
    if minutes % 60 == 0:
        return f"{minutes // 60}h"
    return f"{minutes}m"


# ---------------------------------------------------------------- usage

def codex_command() -> list[str]:
    """The native codex.exe when it can be found (an npm .cmd shim is a second process to clean up)."""
    global _codex_cmd
    if _codex_cmd:
        return _codex_cmd
    override = os.environ.get("AGENT_MONITOR_CODEX")
    if override:
        _codex_cmd = [override]
        return _codex_cmd
    for name in ("codex.cmd", "codex"):
        shim = shutil.which(name)
        if not shim:
            continue
        base = os.path.join(glob.escape(os.path.dirname(shim)), "node_modules", "@openai", "codex")
        for pattern in ("node_modules/@openai/codex-win32-*/vendor/*/bin/codex.exe", "vendor/*/codex/codex.exe",
                        "vendor/*/bin/codex.exe"):
            found = glob.glob(os.path.join(base, *pattern.split("/")))
            if found:
                _codex_cmd = [found[0]]
                return _codex_cmd
    exe = shutil.which("codex.exe") or shutil.which("codex")
    if not exe:
        raise FileNotFoundError("codex is not on PATH")
    _codex_cmd = [exe]
    return _codex_cmd


def app_server_rate_limits(timeout: float = 30) -> dict:
    """Ask a fresh `codex app-server` for the account rate limits; always cleans the process up."""
    proc = subprocess.Popen(codex_command() + ["app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, creationflags=winproc.CREATE_NO_WINDOW,
                            text=True, encoding="utf-8", errors="replace")
    lines: queue.Queue = queue.Queue()

    def pump():
        for line in proc.stdout:
            lines.put(line)
        lines.put(None)

    threading.Thread(target=pump, daemon=True).start()
    deadline = time.monotonic() + timeout

    def send(message: dict):
        proc.stdin.write(json.dumps(message) + "\n")
        proc.stdin.flush()

    def request(rid: int, method: str, params: dict | None = None) -> dict:
        message = {"id": rid, "method": method}
        if params is not None:
            message["params"] = params
        send(message)
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError(f"codex app-server did not answer {method}")
            try:
                line = lines.get(timeout=left)
            except queue.Empty:
                continue
            if line is None:
                raise RuntimeError("codex app-server exited early")
            try:
                reply = json.loads(line)
            except ValueError:
                continue
            if reply.get("id") == rid:
                if "error" in reply:
                    raise RuntimeError(f"{method}: {(reply['error'] or {}).get('message', reply['error'])}")
                return reply.get("result") or {}

    try:
        request(1, "initialize", {"clientInfo": {"name": "agent-monitor", "version": __version__}})
        send({"method": "initialized"})
        return request(2, "account/rateLimits/read")
    finally:
        try:
            proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            winproc.kill_tree(proc.pid)
            proc.wait(timeout=5)


def _when(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%a %H:%M")


def parse_rate_limits(result: dict, now: float) -> Usage:
    """Usage from an account/rateLimits/read result (camelCase)."""
    main = result.get("rateLimits") or {}
    windows = _windows(main, now, "")
    for limit_id, extra in (result.get("rateLimitsByLimitId") or {}).items():
        if limit_id != main.get("limitId") and isinstance(extra, dict):
            windows += _windows(extra, now, extra.get("limitName") or limit_id)
    notes = []
    if main.get("planType"):
        notes.append(f"plan {main['planType']}")
    credits = main.get("credits") or {}
    if credits.get("unlimited"):
        notes.append("credits unlimited")
    elif credits.get("hasCredits"):
        notes.append(f"credits {credits.get('balance')}")
    resets = result.get("rateLimitResetCredits") or {}
    count = resets.get("availableCount") or 0
    if count:
        expiries = [c.get("expiresAt") for c in resets.get("credits") or []
                    if c.get("status") == "available" and c.get("expiresAt")]
        note = f"{count} free reset{'s' if count != 1 else ''}"
        if expiries:
            note += f" (1 expires {_when(min(expiries))})"
        notes.append(note)
    if result.get("ordinaryUsageAllowed") is False or main.get("rateLimitReachedType"):
        notes.append("LIMIT REACHED")
    return Usage(windows=windows, notes=notes, as_of=now, source="live")


def _windows(limits: dict, now: float, group: str) -> list[Window]:
    out = []
    for key in ("primary", "secondary"):
        w = limits.get(key)
        if not isinstance(w, dict) or w.get("usedPercent") is None:
            continue
        minutes = w.get("windowDurationMins")
        resets = parse_time(w.get("resetsAt"))
        used = float(w["usedPercent"])
        state = "ok"
        # A window that has not started yet reports 0% and a reset one full window from now.
        if used == 0 and resets and minutes and abs((resets - now) - minutes * 60) < 180:
            state = "untouched"
        out.append(Window(window_label(minutes), used, resets, minutes, state, group))
    return out


def rollout_rate_limits(base: str, now: float) -> Usage:
    """Fallback: the last rate_limits record a session rollout wrote (only as fresh as that session)."""
    files = sorted(glob.glob(os.path.join(glob.escape(base), "sessions", "*", "*", "*", "rollout-*.jsonl")),
                   key=lambda p: mtime(p) or 0, reverse=True)
    for path in files[:20]:
        found = None
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if '"rate_limits"' not in line:
                        continue
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    payload = event.get("payload") or {}
                    limits = payload.get("rate_limits") or (payload.get("info") or {}).get("rate_limits")
                    if limits and (limits.get("primary") or limits.get("secondary")):
                        found = (parse_time(event.get("timestamp")) or mtime(path), limits)
        except OSError:
            continue
        if not found:
            continue
        stamp, limits = found
        windows = []
        for key in ("primary", "secondary"):
            w = limits.get(key)
            if not w or w.get("used_percent") is None:
                continue
            minutes = w.get("window_minutes")
            resets = parse_time(w.get("resets_at"))
            state = "reset" if resets and resets <= now else "ok"
            windows.append(Window(window_label(minutes), float(w["used_percent"]), resets, minutes, state))
        return Usage(windows=windows, as_of=stamp, source="last session")
    raise FileNotFoundError("no Codex session has reported rate limits yet")


def fetch_usage(now: float | None = None) -> Usage:
    now = time.time() if now is None else now
    return parse_rate_limits(app_server_rate_limits(), now)


# ---------------------------------------------------------------- activity

_CMD = re.compile(r'\bcmd\s*:\s*"((?:[^"\\]|\\.)*)"')


def describe_call(payload: dict) -> str:
    name = payload.get("name") or payload.get("type") or "tool"
    raw = payload.get("arguments") or payload.get("input") or ""
    arg = ""
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            cmd = parsed.get("cmd") or parsed.get("command")
            arg = " ".join(cmd) if isinstance(cmd, list) else str(cmd or "")
        if not arg:
            match = _CMD.search(raw)
            if match:
                arg = match.group(1).encode().decode("unicode_escape", errors="replace")
    elif isinstance(raw, dict):
        cmd = raw.get("cmd") or raw.get("command")
        arg = " ".join(cmd) if isinstance(cmd, list) else str(cmd or "")
    return short(f"{name}: {arg}" if arg else name, 140)


def turn_state(entries: list[dict]) -> tuple[bool, bool, str]:
    """(turn running, waiting for approval, last action) from a rollout's last events."""
    started = ended = approval = last_event = -1
    action = ""
    for i, entry in enumerate(entries):
        payload = entry.get("payload") or {}
        kind = payload.get("type") or ""
        if entry.get("type") == "event_msg":
            last_event = i
            if kind == "task_started":
                started = i
            elif kind in ("task_complete", "turn_aborted", "task_aborted", "shutdown_complete"):
                ended = i
            elif "approval" in kind:
                approval = i
        elif entry.get("type") == "response_item":
            if kind in ("function_call", "custom_tool_call", "local_shell_call", "web_search_call"):
                action = describe_call(payload)
            elif kind == "message" and payload.get("role") == "assistant":
                action = "replying"
    running = started > ended
    # Waiting for approval: the newest event of a running turn is an approval request.
    return running, running and approval > started and approval == last_event, action


def state_db(base: str) -> str | None:
    found = glob.glob(os.path.join(glob.escape(base), "state_*.sqlite"))
    if not found:
        return None
    return max(found, key=lambda p: int(re.sub(r"\D", "", os.path.basename(p)) or 0))


def read_activity(base: str, procs: dict[int, winproc.Proc], now: float | None = None,
                  recent_s: float = 30 * 60) -> Activity:
    now = time.time() if now is None else now
    codex_pids = [p.pid for p in procs.values() if p.exe.lower() == "codex.exe"]
    notes = []
    if any("OpenAI.Codex" in (winproc.image_path(pid) or "") for pid in codex_pids):
        notes.append("app open")
    db = state_db(base)
    if not db:
        return Activity(processes=len(codex_pids), notes=notes)
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
    con.row_factory = sqlite3.Row
    try:
        cutoff_ms = (now - recent_s) * 1000
        rows = con.execute("select * from threads where archived = 0 and updated_at_ms >= ? "
                           "order by updated_at_ms desc limit 40", (cutoff_ms,)).fetchall()
        try:
            edges = {r[1]: r[0] for r in con.execute("select parent_thread_id, child_thread_id from thread_spawn_edges")}
        except sqlite3.Error:
            edges = {}
    finally:
        con.close()
    by_id: dict[str, Agent] = {}
    order = []
    for row in rows:
        keys = row.keys()
        rollout = row["rollout_path"] if "rollout_path" in keys else None
        written = (mtime(rollout) if rollout else None) or row["updated_at_ms"] / 1000
        if now - written > recent_s:
            continue
        running, approval, action = turn_state(tail_json_lines(rollout, 128 * 1024)) if rollout else (False, False, "")
        if approval:
            state = WAITING
            action = "needs approval"
        elif running:
            state = WORKING if now - written < RUNNING_STALE_S else WAITING
        else:
            state = IDLE
        title = next((row[k] for k in ("name", "title", "preview", "first_user_message")
                      if k in keys and row[k]), row["id"][:8])
        nickname = row["agent_nickname"] if "agent_nickname" in keys else None
        role = row["agent_role"] if "agent_role" in keys else None
        agent = Agent(
            name=short(f"{nickname}: {title}" if nickname else title, 120),
            state=state,
            detail=action if state != IDLE else "",
            where=folder_name(row["cwd"] if "cwd" in keys else ""),
            last_active=written,
            kind=role or (row["source"] if "source" in keys else "") or "",
        )
        by_id[row["id"]] = agent
        order.append(row["id"])
    agents = []
    for thread_id in order:
        parent = by_id.get(edges.get(thread_id, ""))
        (parent.children if parent else agents).append(by_id[thread_id])
    rank = {WORKING: 0, WAITING: 1, IDLE: 2}
    agents.sort(key=lambda a: (rank.get(a.state, 3), -(a.last_active or 0)))
    return Activity(agents=agents, processes=len(codex_pids), notes=notes)
