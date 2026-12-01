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

from . import __version__, config, monitors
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
    parser.add_argument("--version", action="version", version=__version__)
    args = parser.parse_args(argv)

    monitors.set_dpi_awareness()
    state = config.state_dir()
    setup_logging(state, console=args.json or args.list_monitors)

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
        if sys.platform == "win32":
            ctypes.windll.user32.MessageBoxW(None, "Agent Monitor is already running.\n"
                                             "Right-click it for options.", "Agent Monitor", 0x40)
        return 1

    if args.screen:
        cfg["mode"], cfg["monitor"] = "screen", args.monitor
    elif args.widget or args.monitor:
        cfg["mode"] = "widget"
    config.save(cfg)

    import tkinter as tk
    from .widget import Widget

    root = tk.Tk()
    collector = Collector(cfg, state)
    collector.start()
    Widget(root, collector, cfg, place_on=args.monitor if not args.screen else None)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
