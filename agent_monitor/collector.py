"""Background collection on two cadences; the widget only reads snapshots.

- fast loop (every `activity_interval_s`): local files only — running sessions, threads and
  conversations, and Claude's statusline snapshot.
- slow loop: Codex (`codex app-server`, every `codex_interval_s`) and agy (`agy -p /usage`, every
  `agy_interval_s`). A failed fetch keeps the last good numbers and shows the error beside them.
"""
from __future__ import annotations

import copy
import logging
import threading
import time

from . import agy, claude, codex, ollama, winproc
from .model import Provider, short

log = logging.getLogger(__name__)


class Collector:
    def __init__(self, cfg: dict, state_dir: str):
        self.cfg = cfg
        self.state_dir = state_dir
        self.providers = {
            "claude": Provider("claude", "Claude"),
            "codex": Provider("codex", "Codex"),
            "agy": Provider("agy", "Antigravity"),
            "ollama": Provider("ollama", "Ollama", has_usage=False),
        }
        self.lock = threading.Lock()
        self.busy: set[str] = set()
        self.last_fast: float | None = None
        self.agy_stopped: str | None = None
        self._wake_fast = threading.Event()
        self._wake_slow = threading.Event()
        self._next = {"codex": 0.0, "agy": 0.0}

    # ------------------------------------------------------------ public

    def start(self) -> None:
        threading.Thread(target=self._fast_loop, name="fast", daemon=True).start()
        threading.Thread(target=self._slow_loop, name="slow", daemon=True).start()

    def refresh(self) -> None:
        """Fetch everything now (menu: Refresh)."""
        self._next = {"codex": 0.0, "agy": 0.0}
        self._wake_fast.set()
        self._wake_slow.set()

    def snapshot(self) -> dict:
        with self.lock:
            return {
                "providers": copy.deepcopy(list(self.providers.values())),
                "busy": sorted(self.busy),
                "last_fast": self.last_fast,
            }

    def collect_once(self) -> None:
        """One full pass, for --json."""
        self.collect_fast()
        self.fetch("codex")
        self.fetch("agy")

    # ------------------------------------------------------------ fast

    def collect_fast(self) -> None:
        now = time.time()
        procs = winproc.list_processes()
        recent = self.cfg["recent_minutes"] * 60
        readers = {
            "claude": lambda: claude.read_activity(claude.home(), procs, now),
            "codex": lambda: codex.read_activity(codex.home(), procs, now, recent),
            "agy": lambda: agy.read_activity(agy.home(), procs, now, recent),
            "ollama": lambda: ollama.read_activity(procs, now, recent),
        }
        results = {}
        for key, read in readers.items():
            try:
                results[key] = (read(), None)
            except Exception as error:  # one broken source must not hide the others
                log.exception("activity %s", key)
                results[key] = (None, short(f"{type(error).__name__}: {error}", 160))
        try:
            claude_usage, claude_error = claude.read_usage(claude.home(), now), None
        except Exception as error:
            claude_usage, claude_error = None, short(str(error), 160)
        with self.lock:
            for key, (activity, error) in results.items():
                p = self.providers[key]
                if activity is not None:
                    p.activity = activity
                p.activity_error = error
            p = self.providers["claude"]
            if claude_usage is not None:
                p.usage = claude_usage
                p.usage_fetched_at = now
            p.usage_error = claude_error
            self.last_fast = now

    def _fast_loop(self) -> None:
        while True:
            try:
                self.collect_fast()
            except Exception:
                log.exception("fast loop")
            self._wake_fast.wait(self.cfg["activity_interval_s"])
            self._wake_fast.clear()

    # ------------------------------------------------------------ slow

    def fetch(self, key: str) -> None:
        if key == "agy" and self.agy_stopped:
            return
        with self.lock:
            self.busy.add(key)
        now = time.time()
        usage = error = None
        try:
            if key == "codex":
                try:
                    usage = codex.fetch_usage(now)
                except Exception as live_error:
                    log.warning("codex live usage: %s", live_error)
                    error = short(f"live: {live_error}", 160)
                    with self.lock:
                        current = self.providers["codex"].usage
                    if current is None or current.source != "live":  # keep last live numbers over old ones
                        usage = codex.rollout_rate_limits(codex.home(), now)
            else:
                usage = agy.fetch_usage(self.state_dir, now)
        except agy.ModelTurnError as stop:
            self.agy_stopped = str(stop)
            error = str(stop)
            log.error("%s", stop)
        except Exception as failure:
            log.warning("%s usage: %s", key, failure)
            error = short(f"{type(failure).__name__}: {failure}", 160)
        with self.lock:
            p = self.providers[key]
            if usage is not None:
                p.usage = usage
                p.usage_fetched_at = now
            p.usage_error = error
            self.busy.discard(key)

    def _slow_loop(self) -> None:
        intervals = {"codex": "codex_interval_s", "agy": "agy_interval_s"}
        while True:
            for key, setting in intervals.items():
                if time.time() >= self._next[key]:
                    self._next[key] = time.time() + self.cfg[setting]
                    try:
                        self.fetch(key)
                    except Exception:
                        log.exception("slow loop %s", key)
            wait = max(1.0, min(self._next.values()) - time.time())
            self._wake_slow.wait(wait)
            self._wake_slow.clear()
