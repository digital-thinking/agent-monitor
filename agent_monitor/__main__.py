"""Command line: start the widget, or print one snapshot as JSON."""
from __future__ import annotations

import argparse
import ctypes
import dataclasses
import json
import logging
import logging.handlers
import os
import sys
import time

from . import __version__, config, kindle, monitors
from .collector import Collector

_mutex = None


def single_instance() -> bool:
    """False if another widget is already running (a named mutex per user session)."""
    global _mutex
    if sys.platform != "win32":
        return True
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _mutex = k32.CreateMutexW(None, False, "Local\\agent-monitor-widget")
    return ctypes.get_last_error() != 183  # ERROR_ALREADY_EXISTS


def setup_logging(state: str, console: bool) -> None:
    handler = logging.handlers.RotatingFileHandler(os.path.join(state, "agent-monitor.log"),
                                                   maxBytes=512 * 1024, backupCount=1, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    handlers: list[logging.Handler] = [handler]
    if console and sys.stderr:
        handlers.append(logging.StreamHandler())
    logging.basicConfig(level=logging.INFO, handlers=handlers)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agent-monitor", description=__doc__)
    parser.add_argument("--json", action="store_true", help="collect once, print JSON and exit (no window)")
    parser.add_argument("--list-monitors", action="store_true", help="print the monitor numbers and exit")
    parser.add_argument("--monitor", type=int, help="monitor number to show on (see --list-monitors)")
    parser.add_argument("--screen", action="store_true", help="fullscreen on --monitor (default: last external)")
    parser.add_argument("--widget", action="store_true", help="widget mode (leave fullscreen)")
    parser.add_argument("--kindle", action="store_true",
                        help="also show the monitor on a Kindle Fire connected over adb (remembered)")
    parser.add_argument("--no-kindle", action="store_true", help="stop showing it on the Kindle (remembered)")
    parser.add_argument("--no-window", action="store_true",
                        help="no desktop widget, only the Kindle; runs until Ctrl+C")
    parser.add_argument("--version", action="version", version=__version__)
    args = parser.parse_args(argv)

    monitors.set_dpi_awareness()
    state = config.state_dir()
    setup_logging(state, console=args.json or args.list_monitors or args.no_window)

    if args.list_monitors:
        for mon in monitors.list_monitors():
            print(f"{mon.label()}  at {mon.x},{mon.y}")
        return 0

    cfg = config.load()
    if args.json:
        collector = Collector(cfg, state)
        collector.collect_once()
        snap = collector.snapshot()
        snap["providers"] = [dataclasses.asdict(p) for p in snap["providers"]]
        print(json.dumps(snap, indent=2, ensure_ascii=False))
        return 0

    if not single_instance():
        if args.no_window:
            print("Agent Monitor is already running; switch on \"Show on Kindle\" in its menu.", file=sys.stderr)
        elif sys.platform == "win32":
            ctypes.windll.user32.MessageBoxW(None, "Agent Monitor is already running.\n"
                                             "Right-click it for options.", "Agent Monitor", 0x40)
        return 1

    if args.kindle or args.no_kindle:
        cfg["kindle"] = bool(args.kindle)
    if args.screen:
        cfg["mode"], cfg["monitor"] = "screen", args.monitor
    elif args.widget or args.monitor:
        cfg["mode"] = "widget"
    if not args.no_window:
        config.save(cfg)

    collector = Collector(cfg, state)
    collector.start()
    mirror = kindle.Mirror(collector, cfg, state)
    if args.no_window:
        return run_headless(mirror)
    if cfg["kindle"]:
        mirror.start()

    import tkinter as tk
    from .widget import Widget

    root = tk.Tk()
    Widget(root, collector, cfg, place_on=args.monitor if not args.screen else None, mirror=mirror)
    root.mainloop()
    return 0


def run_headless(mirror: kindle.Mirror) -> int:
    """Kindle only: print each change of the Kindle status until Ctrl+C."""
    mirror.start()
    print("Showing Agent Monitor on the Kindle. Ctrl+C stops.", flush=True)
    last = None
    try:
        while True:
            if mirror.status != last:
                last = mirror.status
                print(f"{time.strftime('%H:%M:%S')}  Kindle: {last}", flush=True)
            time.sleep(1)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
