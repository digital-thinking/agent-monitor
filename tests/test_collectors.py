"""Collector tests on synthetic fixtures (temp dirs, made-up ids; no real account data)."""
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from datetime import datetime  # noqa: E402

from agent_monitor import agy, claude, codex, ollama  # noqa: E402
from agent_monitor.model import IDLE, WAITING, WORKING, parse_time, tail_json_lines  # noqa: E402
from agent_monitor.winproc import Proc  # noqa: E402

NOW = 1_800_000_000.0


def write(path, content, mtime=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content if isinstance(content, str) else json.dumps(content))
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def jsonl(*entries):
    return "\n".join(json.dumps(e) for e in entries) + "\n"


class Temp(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()


class ModelTests(Temp):
    def test_parse_time(self):
        self.assertEqual(parse_time(1796156400), 1796156400.0)
        self.assertEqual(parse_time(1796156400123), 1796156400.123)
        self.assertEqual(parse_time("2026-12-01T18:26:18Z"), parse_time("2026-12-01T18:26:18+00:00"))
        self.assertIsNotNone(parse_time("2026-11-29T15:18:21.4572009Z"))  # 7 fraction digits
        self.assertIsNone(parse_time("nonsense"))
        self.assertIsNone(parse_time(None))

    def test_tail_skips_cut_line(self):
        path = write(os.path.join(self.dir, "t.jsonl"), jsonl(*({"n": i, "pad": "x" * 50} for i in range(100))))
        entries = tail_json_lines(path, max_bytes=500)
        self.assertTrue(entries)
        self.assertEqual(entries[-1]["n"], 99)
        self.assertTrue(all("pad" in e for e in entries))


class ClaudeUsageTests(Temp):
    def test_windows_and_reset(self):
        write(os.path.join(self.dir, "usage", "statusline.json"), {"rate_limits": {
            "five_hour": {"used_percentage": 46, "resets_at": NOW - 60},
            "seven_day": {"used_percentage": 48, "resets_at": NOW + 3600},
        }})
        usage = claude.read_usage(self.dir, NOW)
        self.assertEqual([w.label for w in usage.windows], ["5h", "7d"])
        self.assertEqual(usage.windows[0].state, "reset")
        self.assertEqual(usage.windows[1].state, "ok")
        self.assertEqual(usage.windows[1].minutes, 10080)

    def test_missing_snapshot(self):
        with self.assertRaises(FileNotFoundError):
            claude.read_usage(self.dir, NOW)


class ClaudeActivityTests(Temp):
    def session(self, pid, sid, status="busy", proc_start="134000000000000000"):
        write(os.path.join(self.dir, "sessions", f"{pid}.json"), {
            "pid": pid, "sessionId": sid, "cwd": "C:\\work\\proj", "status": status, "name": f"proj-{pid}",
            "procStart": proc_start, "kind": "interactive", "statusUpdatedAt": (NOW - 30) * 1000})
        transcript = write(os.path.join(self.dir, "projects", "C--work-proj", f"{sid}.jsonl"), jsonl(
            {"type": "user", "message": {"role": "user", "content": "fix the tests"}},
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": "Bash", "input": {"command": "pytest -q\nsecond line"}}]}},
        ), mtime=NOW - 5)
        return transcript

    def test_live_dead_and_reused_pids(self):
        self.session(10, "s-live")
        self.session(11, "s-dead")
        self.session(12, "s-reused")
        procs = {10: Proc(10, 1, "claude.exe"), 12: Proc(12, 1, "claude.exe")}
        creation = {10: 134000000000000000, 12: 134000000999999999}.get
        activity = claude.read_activity(self.dir, procs, NOW, creation=creation)
        self.assertEqual([a.name for a in activity.agents], ["proj-10"])
        agent = activity.agents[0]
        self.assertEqual(agent.state, WORKING)
        self.assertEqual(agent.detail, "Bash: pytest -q")
        self.assertEqual(agent.where, "proj")

    def test_other_exe_on_pid_is_ignored(self):
        self.session(20, "s-x")
        activity = claude.read_activity(self.dir, {20: Proc(20, 1, "chrome.exe")}, NOW, creation=lambda _p: None)
        self.assertEqual(activity.agents, [])

    def test_states(self):
        self.assertEqual(claude.session_state("busy"), (WORKING, ""))
        self.assertEqual(claude.session_state("idle"), (IDLE, ""))
        self.assertEqual(claude.session_state("waiting_for_permission")[0], WAITING)

    def test_subagents(self):
        transcript = self.session(30, "s-sub")
        folder = os.path.join(transcript[:-len(".jsonl")], "subagents")
        log = jsonl({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Grep", "input": {"pattern": "def main"}}]}})
        write(os.path.join(folder, "agent-a.meta.json"), {"agentType": "Explore", "description": "map code"})
        write(os.path.join(folder, "agent-a.jsonl"), log, mtime=NOW - 10)            # running, working
        write(os.path.join(folder, "agent-b.meta.json"), {"agentType": "Plan", "description": "long cmd"})
        write(os.path.join(folder, "agent-b.jsonl"), log, mtime=NOW - 600)           # running, quiet
        write(os.path.join(folder, "agent-c.meta.json"), {"description": "done", "finished": True})
        write(os.path.join(folder, "agent-c.jsonl"), log, mtime=NOW - 5)
        write(os.path.join(folder, "agent-d.meta.json"), {"description": "abandoned", "finished": False})
        write(os.path.join(folder, "agent-d.jsonl"), log, mtime=NOW - 5)
        write(os.path.join(folder, "agent-e.meta.json"), {"description": "ancient"})
        write(os.path.join(folder, "agent-e.jsonl"), log, mtime=NOW - 3 * 3600)
        activity = claude.read_activity(self.dir, {30: Proc(30, 1, "claude.exe")}, NOW, creation=lambda _p: None)
        kids = activity.agents[0].children
        self.assertEqual([(k.name, k.state) for k in kids], [("map code", WORKING), ("long cmd", WAITING)])
        self.assertEqual(kids[0].detail, "Grep: def main")
        self.assertEqual(kids[0].kind, "Explore")


LIVE_LIMITS = {
    "ordinaryUsageAllowed": True,
    "rateLimits": {
        "limitId": "codex", "planType": "plus",
        "primary": {"usedPercent": 0, "windowDurationMins": 300, "resetsAt": int(NOW + 300 * 60)},
        "secondary": {"usedPercent": 55, "windowDurationMins": 10080, "resetsAt": int(NOW + 86400)},
        "credits": {"hasCredits": False, "unlimited": False, "balance": "0"},
    },
    "rateLimitsByLimitId": {
        "codex": {},
        "other": {"limitName": "Spark", "primary": {"usedPercent": 10, "windowDurationMins": 300,
                                                     "resetsAt": int(NOW + 3600)}},
    },
    "rateLimitResetCredits": {"availableCount": 2, "credits": [
        {"status": "available", "expiresAt": int(NOW + 7200)},
        {"status": "available", "expiresAt": int(NOW + 99999)},
    ]},
}


class CodexUsageTests(Temp):
    def test_live_answer(self):
        usage = codex.parse_rate_limits(LIVE_LIMITS, NOW)
        five, week, extra = usage.windows
        self.assertEqual((five.label, five.state), ("5h", "untouched"))
        self.assertEqual((week.label, week.used, week.state), ("7d", 55.0, "ok"))
        self.assertEqual((extra.group, extra.used), ("Spark", 10.0))
        self.assertIn("plan plus", usage.notes)
        self.assertTrue(any(n.startswith("2 free resets") for n in usage.notes))
        self.assertEqual(usage.source, "live")

    def test_started_window_at_zero_is_not_untouched(self):
        answer = json.loads(json.dumps(LIVE_LIMITS))
        answer["rateLimits"]["primary"]["resetsAt"] = int(NOW + 3600)
        self.assertEqual(codex.parse_rate_limits(answer, NOW).windows[0].state, "ok")

    def test_rollout_fallback(self):
        path = os.path.join(self.dir, "sessions", "2026", "11", "29", "rollout-x.jsonl")
        write(path, jsonl({"timestamp": "2026-11-29T19:00:00Z", "type": "event_msg", "payload": {
            "type": "token_count", "rate_limits": {
                "primary": {"used_percent": 16, "window_minutes": 300, "resets_at": NOW - 10},
                "secondary": {"used_percent": 55, "window_minutes": 10080, "resets_at": NOW + 1000}}}}))
        usage = codex.rollout_rate_limits(self.dir, NOW)
        self.assertEqual([(w.label, w.used, w.state) for w in usage.windows],
                         [("5h", 16.0, "reset"), ("7d", 55.0, "ok")])
        self.assertEqual(usage.source, "last session")


def rollout(*events):
    return jsonl(*events)


STARTED = {"type": "event_msg", "payload": {"type": "task_started"}}
DONE = {"type": "event_msg", "payload": {"type": "task_complete"}}
CALL = {"type": "response_item", "payload": {"type": "function_call", "name": "shell",
                                             "arguments": json.dumps({"command": ["git", "status"]})}}
EXEC = {"type": "response_item", "payload": {"type": "custom_tool_call", "name": "exec",
                                             "input": 'text(await tools.exec_command({cmd:"npm test"}))'}}


class CodexActivityTests(Temp):
    def test_turn_state(self):
        self.assertEqual(codex.turn_state([STARTED, CALL]), (True, False, "shell: git status"))
        self.assertEqual(codex.turn_state([STARTED, EXEC, DONE])[:2], (False, False))
        self.assertEqual(codex.turn_state([STARTED, EXEC])[2], "exec: npm test")
        approval = {"type": "event_msg", "payload": {"type": "exec_approval_request"}}
        self.assertEqual(codex.turn_state([STARTED, CALL, approval])[:2], (True, True))

    def test_threads(self):
        db = os.path.join(self.dir, "state_5.sqlite")
        con = sqlite3.connect(db)
        con.execute("create table threads (id text, rollout_path text, updated_at_ms integer, source text, cwd text,"
                    " title text, archived integer, agent_nickname text, agent_role text)")
        con.execute("create table thread_spawn_edges (parent_thread_id text, child_thread_id text, status text)")
        rows = [
            ("t-run", STARTED, CALL, NOW - 20, None, None),
            ("t-done", STARTED, DONE, NOW - 100, None, None),
            ("t-old", STARTED, DONE, NOW - 7200, None, None),
            ("t-child", STARTED, EXEC, NOW - 30, "Scout", "explorer"),
        ]
        for tid, a, b, when, nick, role in rows:
            path = write(os.path.join(self.dir, "sessions", f"rollout-{tid}.jsonl"), rollout(a, b), mtime=when)
            con.execute("insert into threads values (?,?,?,?,?,?,0,?,?)",
                        (tid, path, int(when * 1000), "cli", "\\\\?\\C:\\work\\repo", f"task {tid}", nick, role))
        con.execute("insert into thread_spawn_edges values ('t-run', 't-child', 'open')")
        con.commit()
        con.close()
        activity = codex.read_activity(self.dir, {}, NOW, recent_s=1800)
        self.assertEqual([(a.name, a.state) for a in activity.agents], [("task t-run", WORKING), ("task t-done", IDLE)])
        run = activity.agents[0]
        self.assertEqual(run.detail, "shell: git status")
        self.assertEqual(run.where, "repo")
        self.assertEqual([(k.name, k.state, k.kind) for k in run.children],
                         [("Scout: task t-child", WORKING, "explorer")])


AGY_ANSWER = {"conversation_id": "x", "status": "SUCCESS", "command": {"data": {"groups": [
    {"name": "Gemini Models", "buckets": [
        {"window": "weekly", "remaining_fraction": 0.9, "reset_time": "2026-12-08T18:26:18Z"},
        {"window": "5h", "remaining_fraction": 0.7, "reset_time": "2026-12-01T23:26:18Z"}]},
    {"name": "Claude and GPT models", "buckets": [
        {"window": "weekly", "remaining_fraction": 1, "reset_time": "1970-01-01T00:00:00Z"},
        {"window": "5h", "remaining_fraction": 1, "reset_time": "1970-01-01T00:00:00Z"}]},
]}}}


class AgyTests(Temp):
    def test_usage(self):
        now = parse_time("2026-12-01T19:00:00Z")
        usage = agy.parse_usage(AGY_ANSWER, now)
        self.assertEqual([(w.group, w.label, w.state) for w in usage.windows], [
            ("Gemini", "5h", "ok"), ("Gemini", "7d", "ok"),
            ("Claude+GPT", "5h", "untouched"), ("Claude+GPT", "7d", "untouched")])
        self.assertAlmostEqual(usage.windows[0].used, 30.0)

    def test_model_turn_is_refused(self):
        with self.assertRaises(agy.ModelTurnError):
            agy.parse_usage({"conversation_id": "x", "status": "ERROR", "response": ""}, NOW)

    def test_activity(self):
        base = os.path.join(self.dir, "antigravity-cli")
        conv = os.path.join(base, "conversations")
        write(os.path.join(conv, "c-active.db"), "", mtime=NOW - 600)
        write(os.path.join(conv, "c-active.db-wal"), "x", mtime=NOW - 30)
        write(os.path.join(conv, "c-quiet.db"), "", mtime=NOW - 900)
        write(os.path.join(conv, "c-old.db"), "", mtime=NOW - 9000)
        write(os.path.join(base, "history.jsonl"), jsonl(
            {"display": "/model Fast", "workspace": "C:\\work\\repo", "conversationId": "c-active"},
            {"display": "review the pipeline", "workspace": "C:\\work\\repo", "conversationId": "c-active"}))
        running = agy.read_activity(self.dir, {5: Proc(5, 1, "agy.exe")}, NOW)
        self.assertEqual([(a.name, a.state, a.where) for a in running.agents],
                         [("review the pipeline", WORKING, "repo"), ("c-quiet", IDLE, "")])
        closed = agy.read_activity(self.dir, {}, NOW)
        self.assertEqual([a.state for a in closed.agents], [IDLE, IDLE])  # no agy process: nothing works


BLOB_A, BLOB_B = "a" * 64, "b" * 64


class OllamaTests(Temp):
    def setUp(self):
        super().setUp()
        for cache in (ollama._cpu, ollama._blobs, ollama._layers):
            cache.clear()
        self.models = os.path.join(self.dir, "models")
        for name, blob in (("small", BLOB_A), ("big", BLOB_B)):
            write(os.path.join(self.models, "manifests", "registry.ollama.ai", "library", name, "latest"), {"layers": [
                {"mediaType": "application/vnd.ollama.image.model", "digest": f"sha256:{blob}"}]})
        stamp = lambda ago: datetime.fromtimestamp(NOW - ago).strftime("%Y/%m/%d - %H:%M:%S")  # noqa: E731
        self.log = write(os.path.join(self.dir, "server.log"), "\n".join([
            f'[GIN] {stamp(7200)} | 200 |   3.1s |       127.0.0.1 | POST     "/api/chat"',
            f'[GIN] {stamp(300)} | 200 |  549.6ms |       127.0.0.1 | POST     "/v1/chat/completions"',
            f'[GIN] {stamp(120)} | 200 |   10.04s |       127.0.0.1 | POST     "/api/generate"',
            f'[GIN] {stamp(60)} | 200 |    1.06ms |       127.0.0.1 | GET      "/api/ps"',
            "time=... level=INFO msg=unrelated",
        ]) + "\n")
        self.procs = {1: Proc(1, 0, "ollama app.exe"), 2: Proc(2, 1, "ollama.exe"),
                      3: Proc(3, 2, "llama-server.exe"), 4: Proc(4, 2, "conhost.exe")}
        self.cmd = {3: f'llama-server.exe --model {self.models}\\blobs\\sha256-{BLOB_B} --port 5792'}

    @staticmethod
    def ps(*names):
        return {"models": [{"name": n, "model": n, "size": 2_000_000_000, "size_vram": 1_000_000_000,
                            "expires_at": "2027-01-01T00:00:00Z", "details": {"parameter_size": "8B"}}
                           for n in names]}

    def read(self, procs, cpu, fetch, now=NOW):
        return ollama.read_activity(procs, now, 1800, fetch=fetch, cpu=lambda pid: cpu.get(pid),
                                    cmdline=self.cmd.get, log_path=self.log)

    def test_not_running(self):
        activity = self.read({}, {}, fetch=None)
        self.assertEqual((activity.agents, activity.empty_text), ([], "not running"))

    def test_server_without_model_does_not_call_the_api(self):
        def fail(_url):
            raise AssertionError("no runner, so /api/ps must not be called")
        procs = {k: v for k, v in self.procs.items() if k != 3}
        activity = self.read(procs, {}, fetch=fail)
        self.assertEqual(activity.empty_text, "no model loaded")
        self.assertEqual(len(activity.notes), 1)
        self.assertTrue(activity.notes[0].startswith("2 requests in 30m · last /api/generate (10.04s) 2m ago"))

    def test_generating_needs_cpu_between_polls(self):
        first = self.read(self.procs, {3: 10.0}, fetch=lambda _u: self.ps("big:latest"))
        self.assertEqual(first.agents[0].state, IDLE)  # no earlier sample yet
        second = self.read(self.procs, {3: 14.0}, fetch=lambda _u: self.ps("big:latest"), now=NOW + 15)
        model = second.agents[0]
        self.assertEqual((model.name, model.state, model.where), ("big:latest", WORKING, "50% GPU · 2.0 GB"))
        third = self.read(self.procs, {3: 14.1}, fetch=lambda _u: self.ps("big:latest"), now=NOW + 30)
        self.assertEqual(third.agents[0].state, IDLE)

    def test_busy_runner_marks_its_own_model(self):
        procs = {**self.procs, 5: Proc(5, 2, "llama-server.exe")}
        self.cmd[5] = f'llama-server.exe --model {self.models}\\blobs\\sha256-{BLOB_A} --port 5800'
        fetch = lambda _u: self.ps("small", "big:latest")  # noqa: E731
        self.read(procs, {3: 1.0, 5: 1.0}, fetch)
        activity = self.read(procs, {3: 9.0, 5: 1.0}, fetch, now=NOW + 15)
        self.assertEqual([(a.name, a.state) for a in activity.agents], [("big:latest", WORKING), ("small", IDLE)])


class FormatTests(unittest.TestCase):
    def test_spans(self):
        from agent_monitor.model import fmt_span
        self.assertEqual(fmt_span(42), "42s")
        self.assertEqual(fmt_span(37 * 60), "37m")
        self.assertEqual(fmt_span(5 * 3600 + 7 * 60), "5h 07m")
        self.assertEqual(fmt_span(3 * 86400 + 10 * 3600), "3d 10h")
        self.assertEqual(fmt_span(-5), "0s")


if __name__ == "__main__":
    unittest.main()
