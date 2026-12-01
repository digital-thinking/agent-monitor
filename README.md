# Agent Monitor

A small always-on-top desktop widget for Windows. It shows the plan usage of **Claude Code**, **Codex** and
**Google Antigravity (agy)**, and which agents are running right now in those tools and in **Ollama**. It can
also run fullscreen on a second monitor.

Python 3.12 standard library only (tkinter + ctypes); no packages to install.

## Start

```powershell
.\start.cmd                         # widget, no console window
.\start.cmd --screen --monitor 2    # fullscreen on monitor 2
py -3.12 -m agent_monitor --list-monitors
py -3.12 -m agent_monitor --json    # one collection pass as JSON, no window
```

Double-clicking `agent-monitor.pyw` starts the widget as well. Only one widget runs at a time.

- **Drag** the widget anywhere; its position is remembered.
- **Right-click** opens the menu: refresh now, place the widget on a monitor, fullscreen on a monitor, mini, always
  on top, size, opacity, show on Kindle, settings folder, quit.
- **Mini** shrinks the widget to the 5-hour and weekly bar of each tool (for agy and Codex: the busiest model group).
- **Double-click** refreshes everything now. **Esc** leaves fullscreen.

Start at login (opt-in): `scripts\install-autostart.ps1` (extra arguments are passed on, e.g. `--screen --monitor 2`);
undo with `scripts\uninstall-autostart.ps1`.

## Show it on a Kindle Fire

An old Kindle Fire (tested: Kindle Fire HD 8.9", Android 4.0) can hang on the wall as a second screen for the
monitor. It shows one column per tool with large numbers; Ollama gets a column only while a model is loaded or it
served requests in the last `recent_minutes`.

1. On the Kindle (menu names differ between models): Settings → Security → Enable ADB on; Settings → Display →
   Screen timeout → Never; keep Wi-Fi on (without it Silk may cover the page with a "no network" dialog).
2. On the PC: `winget install Google.PlatformTools` (adb).
3. Connect the Kindle by USB and start with `.\start.cmd --kindle` (remembered), or switch on **Show on Kindle** in
   the widget's menu. `py -3.12 -m agent_monitor --no-window` shows it on the Kindle without the desktop widget.

The widget opens the page in Silk on the Kindle and pushes a new frame every 10 s. The page lives on the Kindle
(`/sdcard/agent-monitor`) and the frames go over adb, so nothing listens on the network; all times come from the PC,
not the Kindle's clock. If the frames stop (widget closed, cable out) the page dims and says so. When the Kindle
comes back, the page is opened again. Tap Silk's full-screen button once on the Kindle to hide its address bar. The
menu item shows the Kindle's status, e.g. "no Kindle connected". Only Amazon devices are picked automatically; set
`kindle_device` for another Android device.

## Setup for Claude usage

Claude's plan usage reaches the widget through the statusline. Put the wrapper in front of your statusline command
in `~/.claude/settings.json` (leave out `<your statusline command>` if you have none):

```json
"statusLine": {
  "type": "command",
  "command": "bash /path/to/agent-monitor/scripts/statusline-capture.sh <your statusline command>"
}
```

Without it the Claude card shows "no statusline snapshot yet"; everything else works without setup. Codex, agy and
Ollama are found on `PATH` and in their usual folders.

## What it shows

One card per tool. Each card has its usage windows (where the tool has any), then its sessions:

- ● green: working
- ● amber: waiting (e.g. a long command, an approval)
- ● grey: idle

| Tool | Usage | Activity |
|---|---|---|
| Claude Code | 5-hour and weekly %, from the statusline snapshot | running sessions (busy / idle), their current tool call, running subagents |
| Codex | 5-hour and weekly %, plan, credits, free resets, **live** | threads active in the last 30 min, current tool call, spawned sub-threads |
| Antigravity | per model group, 5-hour and weekly %, **live** | conversations changed in the last 30 min, with their first prompt |
| Ollama | none (local) | loaded models, GPU share and size, whether each is generating; recent requests |

The thin vertical tick on a usage bar marks **even pace**: where usage would be if the window's budget were
spent evenly up to now. A bar left of the tick has budget to spare; right of it is spending faster than even.

## Where the numbers come from

Everything is read locally. Nothing here talks to Anthropic, OpenAI or Google itself; the Codex and agy CLIs make
their own usual calls. No files under `~/.claude`, `~/.codex` or `~/.gemini` are written. The only exception is the
shared-memory index (`-shm`) that SQLite updates for every reader of a WAL database: Codex's state database and
agy's summaries database are read that way.

- **Claude usage:** `~/.claude/usage/statusline.json`. Claude Code passes a JSON object, including
  `rate_limits`, to the statusline command on every refresh. `scripts/statusline-capture.sh` saves it and then hands
  it on to your real statusline command (see [Setup](#setup-for-claude-usage)). The numbers are account-wide and as
  fresh as the last refresh in any session; the card shows their age. Usage on claude.ai between refreshes is not
  seen. A window whose reset time has passed shows "reset … ago".
- **Claude activity:** `~/.claude/sessions/<pid>.json` (a file counts only while its process is alive and started
  at the recorded time) and the session transcripts. A subagent counts as running while its `.meta.json` has no
  `finished` field and its transcript changed within 30 min.
- **Codex usage:** every 5 min a short-lived `codex app-server` answers `account/rateLimits/read` (no model turn). If
  that fails, the last `rate_limits` record a session wrote is used, marked "last session".
- **Codex activity:** threads in `~/.codex/state_*.sqlite` (read-only); the rollout's `task_started` /
  `task_complete` events say whether a turn is running.
- **agy usage:** every 10 min `agy -p /usage --output-format json`. The CLI answers that itself (no model turn). Its
  log goes to this tool's own folder instead of a new file in agy's log folder each time. If agy ever answers with
  a model turn instead, polling agy stops and the card says so.
- **agy activity:** the modification time of each conversation database (`~/.gemini/antigravity-cli/conversations`,
  and `~/.gemini/antigravity/conversations` for the IDE). These databases are never opened: even a read-only SQLite
  connection touches a database's side files and would fake the timestamps. Working = changed in the last 2 min
  while `agy.exe` runs.
- **Ollama:** runner processes of `ollama serve` (one per loaded model). `GET /api/ps` is only called while a
  runner exists, so idle polling adds nothing to Ollama's log. A model counts as generating when its runner used
  ≥ 0.5 s of CPU since the previous poll. Runners are matched to models through the model manifests. Recent requests
  come from the `[GIN]` lines of `server.log`.

Local data is read every 15 s; Codex every 5 min; agy every 10 min.

## Settings

`%LOCALAPPDATA%\agent-monitor\config.json` (also where the log `agent-monitor.log` lives):

| Key | Default | Meaning |
|---|---|---|
| `mode` | `widget` | `widget` or `screen` (fullscreen) |
| `monitor` | `null` | monitor number for fullscreen (`null`: the last external monitor) |
| `x`, `y` | `null` | widget position (`null`: top right of the primary monitor) |
| `topmost`, `opacity`, `size`, `width` | `true`, `1.0`, `1.0`, `360` | look |
| `activity_interval_s` | `15` | local reads |
| `codex_interval_s`, `agy_interval_s` | `300`, `600` | live usage calls |
| `recent_minutes` | `30` | how long finished Codex / agy conversations stay listed |
| `max_agents` | `5` | rows per tool in the widget |
| `kindle` | `false` | also show the monitor on a Kindle Fire (`--kindle` / `--no-kindle`, or the menu) |
| `kindle_interval_s` | `10` | how often a new frame goes to the Kindle |
| `kindle_device` | `null` | adb serial of the device to use (`null`: the first Amazon device adb lists) |
| `adb` | `null` | path to `adb.exe` (`null`: `PATH`, then winget's and Android Studio's folders) |

## Tests

```powershell
py -3.12 -m unittest discover -s tests
```

The tests use synthetic fixtures only.

## License

[MIT](LICENSE)
