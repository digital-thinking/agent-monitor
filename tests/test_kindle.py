"""Kindle mirror tests: the page renderer, frame encoding and adb output parsing (no device needed)."""
import json
import os
import sys
import unittest
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agent_monitor import kindle  # noqa: E402
from agent_monitor.model import (IDLE, WAITING, WORKING, Activity, Agent, Provider, Usage, Window,  # noqa: E402
                                 main_windows)

NOW = 1_800_000_000.0


def snapshot(**overrides):
    claude = Provider("claude", "Claude", usage=Usage(
        windows=[Window("5h", 42.0, resets_at=NOW + 3600, minutes=300), Window("7d", 91.0, resets_at=NOW + 86400)],
        as_of=NOW - 30, source="statusline snapshot"))
    claude.activity = Activity(agents=[
        Agent("fix <login> & tests", WORKING, detail="Bash: npm test", where="web-app", last_active=NOW,
              children=[Agent("explore", WORKING, kind="Explore")]),
        Agent("docs", IDLE, where="handbook", last_active=NOW - 600),
    ])
    agy = Provider("agy", "Antigravity", usage=Usage(windows=[
        Window("5h", 0.0, state="untouched", group="Claude+GPT"), Window("7d", 0.0, state="untouched",
                                                                         group="Claude+GPT"),
        Window("5h", 10.0, resets_at=NOW + 100, minutes=300, group="Gemini")]))
    ollama = Provider("ollama", "Ollama", has_usage=False, activity=Activity(empty_text="no model loaded"))
    snap = {"providers": [claude, agy, ollama], "busy": [], "last_fast": NOW}
    snap.update(overrides)
    return snap


class RenderTests(unittest.TestCase):
    def render(self, **overrides):
        return kindle.render(snapshot(**overrides), NOW, datetime(2026, 12, 1, 14, 5))

    def test_header_and_panes(self):
        body = self.render()
        self.assertIn('<span class="clock">14:05</span>', body)
        self.assertIn('<i class="sq working"></i>2 working', body)  # one session and its subagent
        self.assertNotIn("waiting</span>", body)
        self.assertEqual(body.count('<div class="pane"'), 2)
        self.assertIn('<table id="grid" class="n2"><tr><td style="width:50.000%">', body)
        self.assertIn('<span class="title" style="color:#e08a6b">claude</span>', body)
        self.assertIn('<span class="counts"><i class="sq working"></i>2</span>', body)
        self.assertIn("no agent working", self.render(providers=[]))

    def test_ollama_only_when_used(self):
        self.assertNotIn("ollama", self.render())  # nothing loaded, no recent requests
        snap = snapshot()
        snap["providers"][2].activity = Activity(notes=["3 requests in 30m"], empty_text="no model loaded")
        body = kindle.render(snap, NOW, datetime(2026, 12, 1, 14, 5))
        self.assertIn(">ollama</span>", body)
        self.assertIn("3 requests in 30m", body)
        self.assertIn("&gt; no model loaded", body)
        self.assertIn('class="n3"', body)

    def test_meters(self):
        body = self.render()
        self.assertIn('<span class="r">resets 1h 00m</span>5-hour</div>', body)
        self.assertIn('style="color:#e8eaef">42<small>%</small>', body)  # plain below 75 %
        self.assertIn('style="color:#f0555c">91<small>%</small>', body)  # red from 90 %
        self.assertIn('style="width:42.0%;background:#e08a6b"', body)  # the tool's colour below 75 %
        self.assertIn('class="tick" style="left:80.0%"', body)  # 4 of 5 hours gone
        self.assertIn("Gemini 5-hour", body)
        self.assertIn("Claude+GPT: not used this week", body)
        self.assertIn("statusline snapshot 30s ago", body)

    def test_agents_are_escaped_and_nested(self):
        body = self.render()
        self.assertIn("fix &lt;login&gt; &amp; tests", body)
        self.assertNotIn("<login>", body)
        self.assertIn('class="ag d1 working"', body)
        self.assertIn("Explore · explore", body)
        self.assertIn('<span class="r">handbook  idle 10m</span>', body)
        self.assertIn('&gt; Bash: npm test<i class="cur"></i>', body)  # working: blinking cursor
        self.assertIn('data-extra="0"', body)

    def test_many_agents_are_capped(self):
        snap = snapshot()
        snap["providers"][0].activity.agents = [Agent(f"s{i}", WAITING) for i in range(kindle.MAX_ROWS + 7)]
        body = kindle.render(snap, NOW, datetime(2026, 12, 1, 14, 5))
        self.assertIn('data-extra="7"', body)
        self.assertEqual(body.count('class="ag d0 waiting"'), kindle.MAX_ROWS)

    def test_status(self):
        self.assertIn("starting…", self.render(last_fast=None))
        self.assertIn("refreshing codex, agy…", self.render(busy=["codex", "agy"]))

    def test_frame_is_one_ascii_call(self):
        data = kindle.frame_js("<p>  · …</p>", 7, 45)
        text = data.decode("ascii")
        self.assertTrue(text.startswith("onFrame(") and text.rstrip().endswith(");"))
        self.assertEqual(json.loads(text.strip()[len("onFrame("):-2]),
                         {"seq": 7, "stale": 45, "html": "<p>  · …</p>"})

    def test_page_has_no_placeholders_left(self):
        page = kindle.page()
        self.assertNotIn("$", page)
        self.assertIn("frame.js?", page)
        self.assertIn("color:#e8eaef", page)  # theme colours filled in


class MainWindowsTests(unittest.TestCase):
    """The pair of bars the mini widget shows per tool."""

    def test_busiest_group_and_order(self):
        usage = Usage(windows=[
            Window("7d", 0.0, state="untouched", group="Claude+GPT"), Window("5h", 0.0, state="untouched",
                                                                             group="Claude+GPT"),
            Window("7d", 25.0, group="Gemini"), Window("5h", 100.0, group="Gemini")])
        self.assertEqual([(w.group, w.label) for w in main_windows(usage)], [("Gemini", "5h"), ("Gemini", "7d")])

    def test_plain_and_missing(self):
        usage = Usage(windows=[Window("5h", 4.0), Window("7d", 54.0)])
        self.assertEqual([w.used for w in main_windows(usage)], [4.0, 54.0])
        self.assertEqual(main_windows(None), [])
        self.assertEqual(main_windows(Usage()), [])
        self.assertEqual([w.label for w in main_windows(Usage(windows=[Window("1d", 3.0)]))], ["1d"])


class AdbParsingTests(unittest.TestCase):
    def test_devices(self):
        text = ("* daemon not running; starting now at tcp:5037\n* daemon started successfully\n"
                "List of devices attached\nKINDLE0SERIAL000\tdevice\n"
                "192.168.1.20:5555   unauthorized usb:1-1 transport_id:2\n\n")
        self.assertEqual(kindle.parse_devices(text),
                         [("KINDLE0SERIAL000", "device"), ("192.168.1.20:5555", "unauthorized")])
        self.assertEqual(kindle.parse_devices("List of devices attached\n\n"), [])

    def test_screen_state(self):
        on_40 = "  mIsPowered=true mPowerState=3 mScreenOffTime=1 ms\n  mPowerState=SCREEN_BRIGHT_BIT SCREEN_ON_BIT \n"
        off_40 = "  mIsPowered=true mPowerState=0 mScreenOffTime=1 ms\n  mPowerState=\n"
        self.assertFalse(kindle.screen_is_off(on_40))
        self.assertTrue(kindle.screen_is_off(off_40))
        self.assertTrue(kindle.screen_is_off("Power Manager State:\n  mWakefulness=Asleep\n"))
        self.assertFalse(kindle.screen_is_off("  mWakefulness=Awake\n"))
        self.assertFalse(kindle.screen_is_off("something else entirely"))

    def test_screen_timeout(self):
        self.assertFalse(kindle.screen_sleeps("  mScreenOffTimeoutSetting=-1 mMaximumScreenOffTimeout=2147483647\n"))
        self.assertTrue(kindle.screen_sleeps("  mScreenOffTimeoutSetting=300000 mMaximumScreenOffTimeout=1\n"))
        self.assertFalse(kindle.screen_sleeps("  mScreenOffTimeoutSetting=2147483647\n"))
        self.assertFalse(kindle.screen_sleeps("unknown format"))

    def test_find_adb_prefers_configured_path(self):
        self.assertEqual(kindle.find_adb(__file__), __file__)
        self.assertIsNone(kindle.find_adb(os.path.join(os.path.dirname(__file__), "no-such-adb.exe")))


if __name__ == "__main__":
    unittest.main()
