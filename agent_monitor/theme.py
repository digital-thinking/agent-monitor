"""Colours shared by the desktop widget and the Kindle page."""
from __future__ import annotations

from .model import WAITING, WORKING

BG = "#0f1115"
CARD = "#181b21"
LINE = "#262a32"
TEXT = "#e8eaef"
MUTED = "#9aa2b1"
DIM = "#646c7a"
TRACK = "#2a2e37"
GREEN = "#3ddc97"
GREEN_HALO = "#1d5e47"
AMBER = "#f2b33d"
RED = "#f0555c"
ACCENT = {"claude": "#e08a6b", "codex": "#36c2a6", "agy": "#77a6ff", "ollama": "#d9d4c7"}
STATE_COLOR = {WORKING: GREEN, WAITING: AMBER}


def bar_color(used: float, accent: str) -> str:
    return RED if used >= 90 else AMBER if used >= 75 else accent
