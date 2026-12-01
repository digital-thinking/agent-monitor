"""Ollama: which models are loaded and whether they are generating (local, so no usage limits).

- Runner processes: `ollama serve` starts one child per loaded model (llama-server.exe in recent
  versions, ollama_llama_server.exe or `ollama runner` in older ones). No runner = nothing loaded,
  and then the HTTP API is not called at all, so idle polling adds nothing to Ollama's log.
- `GET /api/ps` names the loaded models, their VRAM share and when they unload.
- Generating: a runner that used at least BUSY_CPU_S of CPU since the previous poll. The runner's
  `--model …\\blobs\\sha256-<digest>` argument is matched against each loaded model's manifest so
  the right model is marked when several are loaded.
- Recent requests: the `[GIN]` lines of server.log, written when a request finishes.
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.request
from datetime import datetime

from . import winproc
from .model import IDLE, WORKING, Activity, Agent, fmt_span, parse_time

BUSY_CPU_S = 0.5            # CPU seconds a runner must use between two polls to count as generating
SERVER_EXES = {"ollama.exe", "ollama"}
NOT_RUNNERS = {"conhost.exe"}
GENERATION = re.compile(r"/(api/(generate|chat|embed|embeddings)|v1/(chat/completions|completions|embeddings|"
                        r"responses|messages))\b")
GIN = re.compile(r"^\[GIN\] (\d{4}/\d{2}/\d{2} - \d{2}:\d{2}:\d{2}) \| *(\d+) \| *([^|]+?) *\| *[^|]+\| *"
                 r"(\w+) +\"([^\"]+)\"")
_cpu: dict[int, float] = {}           # runner pid -> CPU seconds at the previous poll
_blobs: dict[int, str | None] = {}    # runner pid -> model blob digest from its command line
_layers: dict[str, set[str]] = {}     # model name -> digests in its manifest


def base_url() -> str:
    host = os.environ.get("OLLAMA_HOST", "").strip() or "127.0.0.1:11434"
    if "://" not in host:
        host = "http://" + host
    scheme, rest = host.split("://", 1)
    rest = rest.rstrip("/")
    if rest.startswith("0.0.0.0"):
        rest = "127.0.0.1" + rest[len("0.0.0.0"):]
    if ":" not in rest.split("/")[0]:
        rest += ":11434"
    return f"{scheme}://{rest}"


_local = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # never route localhost via a proxy


def http_json(url: str, timeout: float = 2) -> dict:
    with _local.open(url, timeout=timeout) as reply:
        return json.loads(reply.read().decode("utf-8"))


def server_log() -> str:
    local = os.environ.get("LOCALAPPDATA")
    if local and os.path.exists(os.path.join(local, "Ollama", "server.log")):
        return os.path.join(local, "Ollama", "server.log")
    return os.path.expanduser("~/.ollama/logs/server.log")


def models_dir(runner_blob_path: str | None = None) -> str:
    if os.environ.get("OLLAMA_MODELS"):
        return os.environ["OLLAMA_MODELS"]
    if runner_blob_path:
        return os.path.dirname(os.path.dirname(runner_blob_path))
    return os.path.expanduser("~/.ollama/models")


def manifest_digests(base: str, name: str) -> set[str]:
    """Layer digests (hex) of a model's manifest, e.g. 'minicpm-v4.6:latest'."""
    if name in _layers:
        return _layers[name]
    model, tag = (name.rsplit(":", 1) if ":" in name.rsplit("/", 1)[-1] else (name, "latest"))
    parts = model.split("/")
    if len(parts) == 1:
        parts = ["registry.ollama.ai", "library"] + parts
    elif len(parts) == 2:
        parts = ["registry.ollama.ai"] + parts
    digests: set[str] = set()
    try:
        with open(os.path.join(base, "manifests", *parts, tag), encoding="utf-8") as fh:
            for layer in json.load(fh).get("layers") or []:
                digests.add(str(layer.get("digest", "")).replace("sha256:", "").replace("sha256-", ""))
    except (OSError, ValueError):
        pass
    _layers[name] = digests
    return digests


def recent_requests(path: str, now: float, recent_s: float) -> tuple[int, float | None, str]:
    """(generation requests finished in the window, when the last one finished, what it was)."""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - 128 * 1024))
            lines = fh.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return 0, None, ""
    count, last_when, last_what = 0, None, ""
    for line in lines:
        match = GIN.match(line)
        if not match or not GENERATION.search(match.group(5)):
            continue
        try:
            when = datetime.strptime(match.group(1), "%Y/%m/%d - %H:%M:%S").timestamp()
        except ValueError:
            continue
        if now - when > recent_s:
            continue
        count += 1
        last_when, last_what = when, f"{match.group(5)} ({match.group(3).strip()})"
    return count, last_when, last_what


def read_activity(procs: dict[int, winproc.Proc], now: float | None = None, recent_s: float = 30 * 60,
                  fetch=http_json, cpu=winproc.cpu_seconds, cmdline=winproc.command_line,
                  log_path: str | None = None) -> Activity:
    now = time.time() if now is None else now
    ollama_pids = {p.pid for p in procs.values() if p.exe.lower() in SERVER_EXES}
    runners = [p for p in procs.values() if p.ppid in ollama_pids and p.exe.lower() not in NOT_RUNNERS]
    servers = [pid for pid in ollama_pids if procs[pid].ppid not in ollama_pids]
    if not servers:
        return Activity(processes=0, empty_text="not running")

    busy: dict[int, bool] = {}
    for runner in runners:
        used = cpu(runner.pid)
        before = _cpu.get(runner.pid)
        if used is not None:
            _cpu[runner.pid] = used
        busy[runner.pid] = used is not None and before is not None and used - before >= BUSY_CPU_S
    for pid in list(_cpu):
        if pid not in busy:
            _cpu.pop(pid, None)
            _blobs.pop(pid, None)

    notes = []
    count, when, what = recent_requests(log_path or server_log(), now, recent_s)
    if count:
        notes.append(f"{count} request{'s' if count != 1 else ''} in {int(recent_s // 60)}m · "
                     f"last {what} {fmt_span(now - when)} ago")

    if not runners:
        return Activity(processes=len(servers), notes=notes, empty_text="no model loaded")
    loaded = fetch(base_url() + "/api/ps").get("models") or []

    blob_paths = {}
    for runner in runners:
        if runner.pid not in _blobs:
            line = cmdline(runner.pid) or ""
            match = re.search(r"--model\s+\"?([^\"]*?sha256-([0-9a-f]{64}))", line)
            _blobs[runner.pid] = match.group(2) if match else None
            if match:
                blob_paths[runner.pid] = match.group(1)
    base = models_dir(next(iter(blob_paths.values()), None))
    agents, unmatched = [], {pid for pid in busy}
    for entry in loaded:
        name = entry.get("name") or entry.get("model") or "?"
        digests = manifest_digests(base, entry.get("model") or name)
        mine = [pid for pid in busy if _blobs.get(pid) and _blobs[pid] in digests]
        unmatched -= set(mine)
        generating = any(busy[pid] for pid in mine)
        if not mine and len(loaded) == 1:
            generating = any(busy.values())
            unmatched.clear()
        size, vram = entry.get("size") or 0, entry.get("size_vram") or 0
        where = f"{(vram / size * 100) if size else 0:.0f}% GPU · {size / 1e9:.1f} GB"
        expires = parse_time(entry.get("expires_at"))
        if expires and expires - now > 365 * 86400:
            stays = "stays loaded"
        elif expires:
            stays = f"unloads in {max(0, int((expires - now) // 60))}m"
        else:
            stays = ""
        details = entry.get("details") or {}
        agents.append(Agent(
            name=name,
            state=WORKING if generating else IDLE,
            detail=" · ".join(filter(None, ["generating" if generating else "loaded", stays,
                                            details.get("parameter_size")])),
            where=where,
            last_active=now if generating else None,
            kind="model",
        ))
    if any(busy[pid] for pid in unmatched):
        notes.append("a runner is busy that no loaded model could be matched to")
    agents.sort(key=lambda a: a.state != WORKING)
    return Activity(agents=agents, processes=len(servers), notes=notes, empty_text="no model loaded")
