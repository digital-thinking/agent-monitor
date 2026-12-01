"""Show the monitor on an old Android tablet (a Kindle Fire) over adb, by USB or adb over Wi-Fi.

The tablet's browser opens a page stored on the tablet itself, file:///sdcard/agent-monitor/index.html.
Every `kindle_interval_s` the PC renders the collector's snapshot to HTML, wraps it in frame.js
(`onFrame({...})`) and pushes it with adb: to a temporary name first, then `mv`, so the page never
reads half a file. The page loads frame.js again every 3 s with a fresh query string (Silk would
serve the plain URL from its cache, and it refuses an XMLHttpRequest to a file:// URL) and swaps in
the new HTML.

Why not a web server on the PC: Android 4.0 has no `adb reverse`, and a LAN port would need a
firewall rule and would show prompts and project names to the whole network. All times (clock,
"resets in", "idle 5m") are computed on the PC; the tablet's clock is not used. When frames stop
arriving the page says so instead of showing old numbers as current.

Only devices made by Amazon are picked automatically, so a phone plugged in for charging is never
taken over; set `kindle_device` to an adb serial to use any other device.
"""
from __future__ import annotations

import glob
import html
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from collections import OrderedDict
from datetime import datetime
from string import Template

from . import winproc
from .model import IDLE, WAITING, WORKING, Agent, Provider, Window, agent_name, fmt_span, pace, short
from .theme import ACCENT, AMBER, DIM, GREEN, LINE, MUTED, RED, TEXT, bar_color

log = logging.getLogger(__name__)

DEVICE_DIR = "/sdcard/agent-monitor"
PAGE_URL = f"file://{DEVICE_DIR}/index.html"
SILK = "com.amazon.cloud9/.browsing.BrowserActivityAlias"
MAX_ROWS = 30  # agent rows sent per card; the page hides the ones that do not fit


# ---------------------------------------------------------------- adb

class AdbError(Exception):
    pass


def find_adb(configured: str | None = None) -> str | None:
    """adb.exe: the configured path, else PATH, else the folders winget and Android Studio install to."""
    if configured:
        return configured if os.path.isfile(configured) else None
    found = shutil.which("adb")
    if found:
        return found
    candidates = []
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidates += sorted(glob.glob(os.path.join(local, "Microsoft", "WinGet", "Packages",
                                                    "Google.PlatformTools*", "platform-tools", "adb.exe")))
        candidates.append(os.path.join(local, "Android", "Sdk", "platform-tools", "adb.exe"))
    for var in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        if os.environ.get(var):
            candidates.append(os.path.join(os.environ[var], "platform-tools", "adb.exe"))
    return next((c for c in candidates if os.path.isfile(c)), None)


def parse_devices(text: str) -> list[tuple[str, str]]:
    """(serial, state) pairs from `adb devices`; state is device, unauthorized, offline, ..."""
    out = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and not line.startswith(("List of devices", "*")):
            out.append((parts[0], parts[1]))
    return out


def screen_is_off(dumpsys_power: str) -> bool:
    """From `dumpsys power`; False when the format is unknown (then the screen is left alone)."""
    for line in dumpsys_power.splitlines():
        line = line.strip()
        if line.startswith("mPowerState="):  # Android 4.0 / 4.1
            return "SCREEN_ON_BIT" not in line
        if line.startswith("mWakefulness="):  # 4.2 and later
            return not line.startswith("mWakefulness=Awake")
    return False


def screen_sleeps(dumpsys_power: str) -> bool:
    """True when the screen timeout is set to a time rather than "never" (Kindle stores never as -1)."""
    match = re.search(r"mScreenOffTimeoutSetting=(-?\d+)", dumpsys_power)
    return bool(match) and 0 <= int(match.group(1)) < 24 * 3600 * 1000


class Adb:
    def __init__(self, path: str):
        self.path = path
        self.server_up = False

    def run(self, args: list[str], serial: str | None = None, timeout: float = 20) -> str:
        if not self.server_up:
            # Start the server on its own and without pipes: a server started by a client whose output
            # is captured inherits the pipe and keeps communicate() waiting until the timeout.
            try:
                subprocess.run([self.path, "start-server"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, creationflags=winproc.CREATE_NO_WINDOW, timeout=60,
                               check=False)
            except (OSError, subprocess.TimeoutExpired) as error:
                raise AdbError(f"adb start-server: {error}") from None
            self.server_up = True
        command = [self.path] + (["-s", serial] if serial else []) + args
        try:
            result = winproc.run_quiet(command, timeout)
        except subprocess.TimeoutExpired:
            raise AdbError(f"adb {args[0]}: no answer in {timeout:.0f} s") from None
        except OSError as error:
            raise AdbError(f"adb: {error}") from None
        out = (result.stdout or b"").decode("utf-8", "replace").replace("\r", "")
        if result.returncode != 0:
            err = (result.stderr or b"").decode("utf-8", "replace").strip() or out.strip()
            raise AdbError(f"adb {args[0]}: {short(err, 160)}")
        return out

    def shell(self, command: str, serial: str, timeout: float = 20) -> str:
        # Before Android 7 `adb shell` always exits 0, so callers check the output where it matters.
        return self.run(["shell", command], serial, timeout)


# ---------------------------------------------------------------- rendering
#
# Made to be read from across a room: one column per tool, framed like a terminal pane with the tool's
# name cut into the top border, thick segmented bars with large percentages, and a blinking block
# cursor on the lines of agents that are working (the only motion on the page).

def esc(text) -> str:
    return html.escape(str(text), quote=True)


def rgba(hex_color: str, alpha: float) -> str:
    r, g, b = (int(hex_color[i:i + 2], 16) for i in (1, 3, 5))
    return f"rgba({r},{g},{b},{alpha})"


def shown(providers: list[Provider]) -> list[Provider]:
    """Every tool but Ollama, which is shown only while a model is loaded or it served requests lately."""
    return [p for p in providers if p.key != "ollama" or p.activity.agents or p.activity.notes]


def tally(agents: list[Agent]) -> dict[str, int]:
    """Sessions and subagents per state."""
    out = {WORKING: 0, WAITING: 0, IDLE: 0}
    for x in (x for a in agents for x in [a] + a.children):
        out[x.state] = out.get(x.state, 0) + 1
    return out


def render(snap: dict, now: float, local: datetime) -> str:
    """The page body for one snapshot: a status line, then one pane per tool side by side."""
    providers = shown(snap["providers"])
    working = sum(tally(p.activity.agents)[WORKING] for p in providers)
    waiting = sum(tally(p.activity.agents)[WAITING] for p in providers)
    totals = []
    if working:
        totals.append(f'<span class="tot"><i class="sq working"></i>{working} working</span>')
    if waiting:
        totals.append(f'<span class="tot"><i class="sq waiting"></i>{waiting} waiting</span>')
    if not totals:
        totals.append('<span class="tot quiet">no agent working</span>')
    status = "starting…" if snap["last_fast"] is None else (
        "refreshing " + ", ".join(snap["busy"]) + "…" if snap["busy"] else "")
    out = [f'<div id="hdr"><span class="totals">{"".join(totals)}</span>',
           f'<span class="clock">{local:%H:%M}</span>',
           f'<span class="date">{esc(local.strftime("%a %d %b").lower())}</span>']
    if status:
        out.append(f'<span class="status">{esc(status)}</span>')
    out.append(f'</div><table id="grid" class="n{len(providers)}"><tr>')
    width = f"{100 / max(1, len(providers)):.3f}%"  # old WebKit splits a fixed table evenly only when told
    out += [f'<td style="width:{width}">{pane(p, now)}</td>' for p in providers]
    out.append("</tr></table>")
    return "".join(out)


def pane(p: Provider, now: float) -> str:
    accent = ACCENT.get(p.key, TEXT)
    t = tally(p.activity.agents)
    counts = [f'<i class="sq {state}"></i>{t[state]}' for state in (WORKING, WAITING) if t[state]]
    out = [f'<div class="pane" style="border-color:{rgba(accent, 0.6)}">',
           f'<span class="title" style="color:{accent}">{esc(p.title.lower())}</span>']
    if counts:
        out.append(f'<span class="counts">{"&nbsp;&nbsp;".join(counts)}</span>')
    out.append('<div class="body">')
    usage = p.usage
    if p.has_usage:
        if usage and usage.windows:
            groups: OrderedDict[str, list[Window]] = OrderedDict()
            for win in usage.windows:
                groups.setdefault(win.group, []).append(win)
            for group, wins in groups.items():
                if group and all(win.state == "untouched" for win in wins):
                    out.append(f'<div class="note">{esc(group)}: not used this week</div>')
                else:
                    out += [meter(win, accent, now) for win in wins]
        else:
            out.append(f'<div class="note">{"no usage data" if p.usage_error else "loading usage…"}</div>')
    meta = []
    if usage and usage.as_of:
        meta.append(f"{usage.source} {fmt_span(now - usage.as_of)} ago")
    if usage:
        meta += usage.notes
    meta += p.activity.notes
    if meta:
        out.append(f'<div class="meta">{esc(" | ".join(meta))}</div>')
    for error in (p.usage_error, p.activity_error):
        if error:
            out.append(f'<div class="err">{esc(error)}</div>')
    rows = []
    for a in p.activity.agents:
        rows.append(agent_html(a, 0, now))
        rows += [agent_html(kid, 1, now) for kid in a.children]
    if rows:
        out.append(f'<div class="agents" data-extra="{max(0, len(rows) - MAX_ROWS)}">' + "".join(rows[:MAX_ROWS])
                   + '</div><div class="more"></div>')
    else:
        empty = p.activity.empty_text or ("nothing recent" if p.activity.processes else "not running")
        out.append(f'<div class="empty">&gt; {esc(empty)}</div>')
    out.append("</div></div>")
    return "".join(out)


def meter(win: Window, accent: str, now: float) -> str:
    """One usage window: label and reset time, then a thick bar with the percentage beside it."""
    name = {"5h": "5-hour", "7d": "weekly"}.get(win.label, win.label)
    label = f"{win.group} {name}" if win.group else name
    used = win.used or 0.0
    if win.state == "untouched":
        right = "not started"
    elif win.state == "reset":
        right = f"reset {fmt_span(now - win.resets_at)} ago"
    else:
        right = f"resets {fmt_span(win.resets_at - now)}" if win.resets_at else ""
    ok = win.state == "ok"
    fill = ""
    if ok and used > 0:
        fill = f'<div class="fill" style="width:{min(used, 100):.1f}%;background:{bar_color(used, accent)}"></div>'
    elapsed = pace(win, now)
    tick = f'<div class="tick" style="left:{elapsed * 100:.1f}%"></div>' if elapsed is not None else ""
    number = TEXT if used < 75 else bar_color(used, accent)
    return (f'<div class="m{"" if ok else " off"}"><div class="mh"><span class="r">{esc(right)}</span>'
            f'{esc(label)}</div><div class="mb"><span class="pct" style="color:{number}">{used:.0f}'
            f'<small>%</small></span><div class="bar">{fill}<div class="seg"></div>{tick}</div></div></div>')


def agent_html(a: Agent, depth: int, now: float) -> str:
    """Two lines: the name, then what it is doing with its folder and idle time on the right."""
    side = a.where if depth == 0 else ""
    if a.state != WORKING and a.last_active:
        side = f"{side}  {a.state} {fmt_span(now - a.last_active)}".strip()
    out = f'<div class="ag d{depth} {a.state}"><div class="nm"><i class="sq {a.state}"></i>' \
          f'{esc(agent_name(a, depth))}</div>'
    if a.detail or side or a.state == WORKING:
        out += '<div class="dt">'
        if side:
            out += f'<span class="r">{esc(side)}</span>'
        out += '<div class="l">' + (f"&gt; {esc(a.detail)}" if a.detail else "")
        if a.state == WORKING:
            out += '<i class="cur"></i>'
        out += "</div></div>"
    return out + "</div>"


def frame_js(body: str, seq: int, stale_after: int) -> bytes:
    """frame.js: one call with the new body. JSON is valid JavaScript and json.dumps keeps it ASCII."""
    return ("onFrame(" + json.dumps({"seq": seq, "stale": stale_after, "html": body}) + ");\n").encode("ascii")


# The page that stays on the tablet. Old WebKit (Silk on Android 4.0 is AppleWebKit 535): no flexbox,
# no CSS variables, ES5 only. Each pane body gets a fixed height and drops agent rows from the end
# until it fits. Below 900 px width (the tablet turned to portrait) the panes stack.
PAGE = Template("""<!DOCTYPE html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no">
<title>Agent Monitor</title>
<style>
html,body{margin:0;padding:0;height:100%;overflow:hidden;background:#000;color:$TEXT}
body{font-family:"Droid Sans Mono",monospace;font-size:18px;-webkit-text-size-adjust:none;-webkit-user-select:none}
#app{padding:4px 12px 0 12px}
#hdr{height:58px;line-height:58px;white-space:nowrap;overflow:hidden;padding:0 8px}
.clock{font-size:46px;font-weight:bold;letter-spacing:-2px;margin-right:18px}
.date{font-size:21px;color:$MUTED;margin-right:18px}
.status{font-size:17px;color:$DIM}
.totals{float:right;font-size:24px}
.tot{margin-left:30px}
.quiet{color:$DIM}
.sq{display:inline-block;width:13px;height:13px;margin-right:9px;background:$DIM}
.sq.working{background:$GREEN}
.sq.waiting{background:$AMBER}
#grid{width:100%;border-collapse:collapse;table-layout:fixed}
#grid td{padding:16px 7px 0 7px;vertical-align:top}
.pane{position:relative;border:2px solid $DIM;border-radius:10px;padding:22px 18px 6px 18px}
.title{position:absolute;z-index:2;top:-17px;left:12px;padding:0 10px;background:#000;font-size:26px;font-weight:bold;
 line-height:30px}
.counts{position:absolute;z-index:1;top:-13px;right:12px;padding:0 10px;background:#000;font-size:20px;line-height:24px;
 color:$MUTED}
.counts .sq{margin-right:6px}
.body{overflow:hidden}
.m{margin-bottom:12px}
.mh{font-size:18px;line-height:22px;color:$MUTED;white-space:nowrap;overflow:hidden}
.mh .r{float:right}
.mb{position:relative;height:52px}
.pct{position:absolute;right:0;top:0;width:120px;text-align:right;font-size:48px;font-weight:bold;
 line-height:52px;letter-spacing:-3px}
.pct small{font-size:22px;letter-spacing:0;margin-left:3px}
.bar{position:absolute;left:0;right:134px;top:15px;height:22px;background:#1d2227}
.fill{position:absolute;left:0;top:0;bottom:0}
.seg{position:absolute;left:0;top:0;right:0;bottom:0;
 background-image:-webkit-repeating-linear-gradient(left,rgba(0,0,0,0) 0,rgba(0,0,0,0) 10px,#000 10px,#000 12px)}
.tick{position:absolute;top:-7px;bottom:-7px;width:3px;margin-left:-1px;background:$TEXT}
.m.off .pct,.m.off .mh{color:$DIM}
.note,.meta{font-size:15px;line-height:20px;color:$DIM;margin-bottom:8px;white-space:nowrap;overflow:hidden;
 text-overflow:ellipsis}
.err{font-size:15px;line-height:20px;color:$RED;margin-bottom:8px}
.agents,.empty{border-top:1px dashed $LINE;margin-top:4px;padding-top:12px}
.empty{color:$DIM;font-size:19px}
.ag{margin-bottom:11px}
.nm{font-size:22px;line-height:28px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.ag.working .nm{font-weight:bold}
.ag.idle .nm{color:$MUTED}
.dt{font-size:16px;line-height:22px;color:$MUTED;padding-left:22px;white-space:nowrap;overflow:hidden}
.dt .r{float:right;margin-left:12px;color:$DIM}
.dt .l{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.ag.idle .dt{color:$DIM}
.ag.d1{margin-left:22px}
.ag.d1 .nm{font-size:18px;line-height:24px}
.ag.d1 .sq{width:10px;height:10px}
.cur{display:inline-block;width:10px;height:18px;margin-left:6px;vertical-align:-3px;background:$GREEN;
 -webkit-animation:blink 1.1s steps(1) infinite}
@-webkit-keyframes blink{0%{opacity:1}50%{opacity:0}100%{opacity:0}}
.more{font-size:16px;color:$DIM}
.n4 .pct{width:96px;font-size:38px}
.n4 .bar{right:106px}
.n4 .nm{font-size:19px}
.n4 .title{font-size:22px}
.n4 .counts{font-size:16px}
@media (max-width:899px){#grid td{display:block;width:auto;padding-top:20px}}
#wait{color:$MUTED;font-size:24px;padding:40px 12px}
#stale{display:none;position:absolute;left:0;right:0;bottom:0;padding:14px 20px;background:#3a1d20;color:#ffd5d7;
 font-size:19px}
body.stale #stale{display:block}
body.stale #app{opacity:.4}
</style></head>
<body>
<div id="app"><div id="wait">&gt; waiting for Agent Monitor on the PC<i class="cur"></i></div></div>
<div id="stale">No update from the PC for <span id="age"></span>. Is Agent Monitor running with
&ldquo;Show on Kindle&rdquo; switched on, and is the cable in?</div>
<script>
(function () {
  var POLL = 3000, n = 0, ticks = 0, seq = null, changed = 0, staleAfter = 60, body = '';
  var app = document.getElementById('app'), age = document.getElementById('age');
  // Silk caches every frame.js?query it has loaded, across page loads too, so each load of this page
  // needs query strings that no earlier load used.
  var load_id = new Date().getTime().toString(36) + Math.floor(Math.random() * 1e9).toString(36);

  function trim(box) {
    var list = box.getElementsByClassName('agents')[0], more = box.getElementsByClassName('more')[0];
    if (!list || !more) return;
    var hidden = parseInt(list.getAttribute('data-extra'), 10) || 0;
    more.innerHTML = hidden ? '+' + hidden + ' more' : '';
    while (box.scrollHeight > box.clientHeight + 1 && list.lastChild) {
      list.removeChild(list.lastChild);
      hidden++;
      more.innerHTML = '+' + hidden + ' more';
    }
  }

  // Side by side every pane body gets the full height. Stacked (portrait), they share it by need:
  // a body that needs less than an even share keeps just that and the busier ones split the rest.
  function fit() {
    var grid = document.getElementById('grid');
    if (!grid) return;
    var bodies = grid.getElementsByClassName('body'), frame = [], need = [], order = [], height = [];
    var i, k, top = grid.getBoundingClientRect().top, left = window.innerHeight - top - 8;
    var stacked = window.innerWidth < 900;
    for (i = 0; i < bodies.length; i++) {
      bodies[i].style.height = 'auto';
    }
    for (i = 0; i < bodies.length; i++) {
      // frame: everything around a body (its pane's border and padding, the cell's top padding). Not the
      // cell's height: side by side, every cell is as tall as the tallest pane.
      var pane = bodies[i].parentNode, cell = pane.parentNode;
      need[i] = bodies[i].offsetHeight;
      frame[i] = pane.offsetHeight - need[i] + pane.getBoundingClientRect().top - cell.getBoundingClientRect().top;
      order.push(i);
    }
    if (!stacked) {
      for (i = 0; i < bodies.length; i++) {
        bodies[i].style.height = Math.max(60, left - frame[i]) + 'px';
        trim(bodies[i]);
      }
      return;
    }
    for (i = 0; i < bodies.length; i++) left -= frame[i];
    order.sort(function (a, b) { return need[a] - need[b]; });
    for (k = 0; k < order.length; k++) {
      i = order[k];
      height[i] = Math.min(need[i], Math.floor(left / (order.length - k)));
      left -= height[i];
    }
    for (i = 0; i < bodies.length; i++) {
      bodies[i].style.height = Math.max(60, height[i] + Math.floor(left / bodies.length)) + 'px';
      trim(bodies[i]);
    }
  }

  function show() { app.innerHTML = body; fit(); }

  function stale() {
    var s = (ticks - changed) * POLL / 1000, on = seq !== null && s > staleAfter;
    document.body.className = on ? 'stale' : '';
    if (on) age.innerHTML = s < 120 ? Math.round(s) + ' s' : Math.round(s / 60) + ' min';
  }

  window.onFrame = function (f) {
    if (f.seq !== seq) { seq = f.seq; changed = ticks; }
    if (f.stale) staleAfter = f.stale;
    if (f.html !== body) { body = f.html; show(); }
    stale();
  };

  function load() {
    var head = document.getElementsByTagName('head')[0], s = document.createElement('script');
    s.src = 'frame.js?' + load_id + '.' + (++n);
    s.onload = s.onerror = function () { if (s.parentNode) s.parentNode.removeChild(s); };
    head.appendChild(s);
  }

  window.onresize = function () { if (body) show(); };
  setInterval(function () { ticks++; load(); stale(); }, POLL);
  load();
  setTimeout(function () { location.reload(); }, 6 * 3600 * 1000);  // a fresh page now and then
})();
</script>
</body></html>
""")


def page() -> str:
    return PAGE.substitute(TEXT=TEXT, MUTED=MUTED, DIM=DIM, LINE=LINE, GREEN=GREEN, AMBER=AMBER, RED=RED)


# ---------------------------------------------------------------- the mirror

class Mirror:
    """While switched on, pushes a frame to the Kindle every `kindle_interval_s` (one background thread)."""

    def __init__(self, collector, cfg: dict, state_dir: str):
        self.collector, self.cfg = collector, cfg
        self.dir = os.path.join(state_dir, "kindle")
        self.status = "off"
        self.enabled = False
        self.adb: Adb | None = None
        self.serial: str | None = None  # the device the page is set up on
        self.makers: dict[str, str] = {}
        self.hint = ""  # something to fix on the device, shown with the status
        self.lost_at: float | None = None  # when the Kindle the page was on went away
        self._thread: threading.Thread | None = None
        self._wake = threading.Event()

    def start(self) -> None:
        self.enabled = True
        self.serial = None  # open the page again
        self.status = "starting"
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="kindle", daemon=True)
            self._thread.start()
        self._wake.set()

    def stop(self) -> None:
        self.enabled = False
        self.status = "off"

    def _loop(self) -> None:
        while True:
            if self.enabled:
                try:
                    self.tick()
                except AdbError as error:
                    if self.serial:
                        log.warning("kindle %s: %s", self.serial, error)
                        self.lost_at = time.time()
                    self.status = short(str(error), 80)
                    self.serial = None
                    if self.adb:
                        self.adb.server_up = False
                except Exception as error:
                    log.exception("kindle")
                    self.status = short(f"{type(error).__name__}: {error}", 80)
                    self.serial = None
            self._wake.wait(max(2, int(self.cfg["kindle_interval_s"])))
            self._wake.clear()

    def tick(self) -> None:
        if self.adb is None:
            path = find_adb(self.cfg.get("adb"))
            if not path:
                self.status = "adb not found"
                return
            self.adb = Adb(path)
        if self.serial is None:
            serial = self.find_device()
            if serial is None:
                return
            self.setup(serial)
            self.serial, self.lost_at = serial, None
        self.push_frame(self.serial)
        self.status = f"showing; {self.hint}" if self.hint else "showing"

    def find_device(self) -> str | None:
        devices = parse_devices(self.adb.run(["devices"]))
        ready = [serial for serial, state in devices if state == "device"]
        wanted = self.cfg.get("kindle_device")
        if wanted:
            if wanted in ready:
                return wanted
            self.status = f"{wanted} not connected"
            return None
        for serial in ready:
            if serial not in self.makers:
                self.makers[serial] = self.adb.shell("getprop ro.product.manufacturer", serial).strip()
            if self.makers[serial].lower() == "amazon":
                return serial
        if any(state == "unauthorized" for _serial, state in devices):
            self.status = "allow USB debugging on the Kindle"
        elif ready:
            self.status = "no Kindle among the adb devices"
        else:
            self.status = "no Kindle connected"
        if self.lost_at and time.time() - self.lost_at > 60:
            # The Kindle went away a minute ago and adb still does not list it. An adb server can lose
            # an old device for good (Windows still has it); a fresh server sees it again. Once per loss.
            log.info("kindle: restarting the adb server")
            self.lost_at = None
            subprocess.run([self.adb.path, "kill-server"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, creationflags=winproc.CREATE_NO_WINDOW, timeout=30,
                           check=False)
            self.adb.server_up = False
        return None

    def setup(self, serial: str) -> None:
        """Put the page on the device and open it in the browser, with the screen on."""
        adb = self.adb
        adb.shell(f"mkdir {DEVICE_DIR}", serial)  # "File exists" is fine; Android 4.0's mkdir has no -p
        self.push_file(serial, "index.html", page().encode("utf-8"))
        self.push_frame(serial)
        # The screen has to stay on by itself: Fire OS kills `svc power stayon` and there is no other
        # way in from adb on Android 4.0, so a timeout other than "never" is reported in the status.
        power = adb.shell("dumpsys power", serial)
        self.hint = "set the Kindle's screen timeout to never" if screen_sleeps(power) else ""
        if screen_is_off(power):
            adb.shell("input keyevent 26", serial)
        silk = "package:com.amazon.cloud9" in adb.shell("pm list packages com.amazon.cloud9", serial)
        target = f"-n {SILK} " if silk else ""
        answer = adb.shell(f"am start {target}-a android.intent.action.VIEW -d {PAGE_URL}", serial)
        if "Error" in answer:
            raise AdbError(f"opening the page: {short(answer, 120)}")
        log.info("kindle %s: page opened", serial)

    def push_file(self, serial: str, name: str, data: bytes) -> None:
        os.makedirs(self.dir, exist_ok=True)
        local = os.path.join(self.dir, name)
        with open(local, "wb") as fh:
            fh.write(data)
        remote = f"{DEVICE_DIR}/{name}"
        self.adb.run(["push", local, remote + ".tmp"], serial)
        answer = self.adb.shell(f"mv {remote}.tmp {remote}", serial).strip()
        if answer:
            raise AdbError(f"mv {name}: {short(answer, 120)}")

    def push_frame(self, serial: str) -> None:
        body = render(self.collector.snapshot(), time.time(), datetime.now())
        interval = int(self.cfg["kindle_interval_s"])
        self.push_file(serial, "frame.js", frame_js(body, int(time.time() * 1000), max(45, 3 * interval + 15)))
