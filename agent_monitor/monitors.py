"""Monitor list and DPI awareness (ctypes, Windows only)."""
from __future__ import annotations

import ctypes
import sys
from dataclasses import dataclass


@dataclass
class Monitor:
    number: int      # 1 = primary, then left to right
    x: int
    y: int
    width: int
    height: int
    work_x: int      # work area: the monitor minus the taskbar
    work_y: int
    work_width: int
    work_height: int
    primary: bool

    def label(self) -> str:
        return f"Monitor {self.number}{' (primary)' if self.primary else ''}  {self.width}×{self.height}"

    def contains(self, x: int, y: int) -> bool:
        return self.x <= x < self.x + self.width and self.y <= y < self.y + self.height


def set_dpi_awareness() -> None:
    """Per-monitor DPI awareness, so window coordinates are real pixels on every monitor."""
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except (AttributeError, OSError):
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except (AttributeError, OSError):
            pass


def list_monitors() -> list[Monitor]:
    if sys.platform != "win32":
        return []
    from ctypes import wintypes as wt

    class MONITORINFO(ctypes.Structure):
        _fields_ = [("cbSize", wt.DWORD), ("rcMonitor", wt.RECT), ("rcWork", wt.RECT), ("dwFlags", wt.DWORD)]

    found = []
    user32 = ctypes.windll.user32
    proc_type = ctypes.WINFUNCTYPE(wt.BOOL, wt.HMONITOR, wt.HDC, ctypes.POINTER(wt.RECT), wt.LPARAM)

    def callback(hmon, _hdc, _rect, _data):
        info = MONITORINFO()
        info.cbSize = ctypes.sizeof(info)
        if user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
            m, w = info.rcMonitor, info.rcWork
            found.append(Monitor(0, m.left, m.top, m.right - m.left, m.bottom - m.top,
                                 w.left, w.top, w.right - w.left, w.bottom - w.top, bool(info.dwFlags & 1)))
        return True

    user32.EnumDisplayMonitors(None, None, proc_type(callback), 0)
    found.sort(key=lambda m: (not m.primary, m.x, m.y))
    for i, mon in enumerate(found, 1):
        mon.number = i
    return found
