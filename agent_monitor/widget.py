"""The tkinter window: a borderless, draggable widget, or fullscreen on one monitor.

Everything is drawn on one Canvas and redrawn once a second from the collector's snapshot, so
countdowns tick and working agents pulse. Right-click opens the menu; double-click refreshes;
Esc leaves fullscreen.
"""
from __future__ import annotations

import logging
import os
import time
import tkinter as tk
import tkinter.font as tkfont
from collections import OrderedDict
from datetime import datetime

from . import config, monitors
from .model import (IDLE, WORKING, Agent, Provider, Window, agent_name, agent_side, fmt_span, main_windows, pace,
                    summary, window_text)
from .theme import ACCENT, BG, CARD, DIM, GREEN, GREEN_HALO, LINE, MUTED, RED, STATE_COLOR, TEXT, TRACK, bar_color

log = logging.getLogger(__name__)

MINI_WIDTH = 280  # mini widget width at size 1.0, in 96-dpi pixels
MINI_NAMES = {"agy": "agy"}  # row labels in the mini widget, where the title is too long


class Widget:
    def __init__(self, root: tk.Tk, collector, cfg: dict, place_on: int | None = None, mirror=None):
        self.root, self.collector, self.cfg = root, collector, cfg
        self.mirror = mirror  # kindle.Mirror, switched on and off from the menu
        self.frame = 0
        self.size: tuple[int, int] | None = None
        self.drag: tuple[int, int] | None = None
        self.vars: dict[str, tk.Variable] = {}
        root.title("Agent Monitor")
        root.overrideredirect(True)
        root.configure(bg=BG)
        self.canvas = tk.Canvas(root, bg=BG, highlightthickness=0, bd=0)
        self.canvas.pack(fill="both", expand=True)
        self.dpi = root.winfo_fpixels("1i") / 96.0
        self.k = 1.0
        self.fonts: dict[str, tkfont.Font] = {}
        # Mouse bindings on the canvas only: it fills the window, and a toplevel binding would fire
        # a second time for the same click (the toplevel is in every child's bindtags).
        self.canvas.bind("<ButtonPress-1>", self.on_press)
        self.canvas.bind("<B1-Motion>", self.on_drag)
        self.canvas.bind("<ButtonRelease-1>", self.on_release)
        self.canvas.bind("<Button-3>", self.show_menu)
        self.canvas.bind("<Double-Button-1>", lambda _e: self.collector.refresh())
        root.bind("<Escape>", lambda _e: self.to_widget() if self.cfg["mode"] == "screen" else None)
        if place_on and self.cfg["mode"] == "widget":
            mon = self.monitor(place_on)
            if mon:
                self.cfg["x"], self.cfg["y"] = self.corner(mon, self.cfg["size"])
        self.apply_mode()
        self.tick()

    # ------------------------------------------------------------ geometry

    def px(self, n: float) -> int:
        return int(round(n * self.dpi * self.k))

    def lh(self, font: str) -> int:
        return self.fonts[font].metrics("linespace")

    def monitor(self, number: int | None) -> monitors.Monitor | None:
        mons = monitors.list_monitors()
        if not mons:
            w, h = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
            return monitors.Monitor(1, 0, 0, w, h, 0, 0, w, h, True)
        if number and 1 <= number <= len(mons):
            return mons[number - 1]
        return mons[-1]  # default: the last external monitor, or the only one

    def corner(self, mon: monitors.Monitor, k: float) -> tuple[int, int]:
        width = int(round((MINI_WIDTH if self.cfg["mini"] else self.cfg["width"]) * self.dpi * k))
        margin = int(round(16 * self.dpi))
        return mon.work_x + mon.work_width - width - margin, mon.work_y + margin

    def make_fonts(self) -> None:
        spec = {"title": ("Segoe UI Semibold", 11), "head": ("Segoe UI Semibold", 15),
                "body": ("Segoe UI", 13), "bold": ("Segoe UI Semibold", 13), "small": ("Segoe UI", 11),
                "small_bold": ("Segoe UI Semibold", 11), "clock": ("Segoe UI Light", 30)}
        for name, (family, size) in spec.items():
            if name in self.fonts:
                self.fonts[name].configure(family=family, size=-self.px(size))
            else:
                self.fonts[name] = tkfont.Font(root=self.root, family=family, size=-self.px(size))

    def apply_mode(self) -> None:
        root = self.root
        root.attributes("-topmost", bool(self.cfg["topmost"]))
        root.attributes("-alpha", float(self.cfg["opacity"]))
        if self.cfg["mode"] == "screen":
            mon = self.monitor(self.cfg.get("monitor"))
            self.k = float(self.cfg["size"]) * max(1.0, mon.width / self.dpi / 1280)
            self.screen = (mon.x, mon.y, mon.width, mon.height)
            root.geometry(f"{mon.width}x{mon.height}+{mon.x}+{mon.y}")
            root.after(50, root.focus_force)
        else:
            self.k = float(self.cfg["size"])
            self.screen = None
            x, y = self.cfg["x"], self.cfg["y"]
            mons = monitors.list_monitors()
            if x is None or y is None or (mons and not any(m.contains(x + 20, y + 20) for m in mons)):
                x, y = self.corner(self.monitor(1), self.k)
            root.geometry(f"+{int(x)}+{int(y)}")
        self.make_fonts()
        self.size = None
        self.render()

    def save(self) -> None:
        try:
            config.save(self.cfg)
        except OSError:
            log.exception("saving settings")

    # ------------------------------------------------------------ events

    def on_press(self, event) -> None:
        if self.cfg["mode"] == "widget":
            self.drag = (event.x_root - self.root.winfo_x(), event.y_root - self.root.winfo_y())

    def on_drag(self, event) -> None:
        if self.drag:
            self.root.geometry(f"+{event.x_root - self.drag[0]}+{event.y_root - self.drag[1]}")

    def on_release(self, _event) -> None:
        if self.drag:
            self.drag = None
            self.cfg["x"], self.cfg["y"] = self.root.winfo_x(), self.root.winfo_y()
            self.save()

    def to_widget(self, mon: monitors.Monitor | None = None) -> None:
        self.cfg["mode"] = "widget"
        if mon:
            self.cfg["x"], self.cfg["y"] = self.corner(mon, float(self.cfg["size"]))
        self.save()
        self.apply_mode()

    def to_screen(self, mon: monitors.Monitor) -> None:
        self.cfg["mode"], self.cfg["monitor"] = "screen", mon.number
        self.save()
        self.apply_mode()

    def set(self, key: str, value) -> None:
        self.cfg[key] = value
        self.save()
        self.apply_mode()

    def set_kindle(self, on: bool) -> None:
        self.cfg["kindle"] = bool(on)
        self.save()
        if on:
            self.mirror.start()
        else:
            self.mirror.stop()

    def show_menu(self, event) -> None:
        menu = tk.Menu(self.root, tearoff=0)
        menu.add_command(label="Refresh now", command=self.collector.refresh)
        menu.add_separator()
        mons = monitors.list_monitors() or [self.monitor(1)]
        place = tk.Menu(menu, tearoff=0)
        full = tk.Menu(menu, tearoff=0)
        for mon in mons:
            place.add_command(label=mon.label(), command=lambda m=mon: self.to_widget(m))
            full.add_command(label=mon.label(), command=lambda m=mon: self.to_screen(m))
        menu.add_cascade(label="Widget on", menu=place)
        menu.add_cascade(label="Fullscreen on", menu=full)
        if self.cfg["mode"] == "screen":
            menu.add_command(label="Back to widget (Esc)", command=self.to_widget)
        menu.add_separator()
        if self.cfg["mode"] == "widget":
            self.vars["mini"] = tk.BooleanVar(value=bool(self.cfg["mini"]))
            menu.add_checkbutton(label="Mini (only the usage bars)", variable=self.vars["mini"],
                                 command=lambda: self.set("mini", self.vars["mini"].get()))
        self.vars["topmost"] = tk.BooleanVar(value=bool(self.cfg["topmost"]))
        menu.add_checkbutton(label="Always on top", variable=self.vars["topmost"],
                             command=lambda: self.set("topmost", self.vars["topmost"].get()))
        for key, label, choices in (("size", "Size", [("Small", 0.85), ("Normal", 1.0), ("Large", 1.25),
                                                      ("Extra large", 1.5)]),
                                    ("opacity", "Opacity", [("100%", 1.0), ("95%", 0.95), ("85%", 0.85),
                                                            ("70%", 0.7)])):
            sub = tk.Menu(menu, tearoff=0)
            self.vars[key] = tk.DoubleVar(value=float(self.cfg[key]))
            for text, value in choices:
                sub.add_radiobutton(label=text, value=value, variable=self.vars[key],
                                    command=lambda k=key, v=value: self.set(k, v))
            menu.add_cascade(label=label, menu=sub)
        if self.mirror:
            self.vars["kindle"] = tk.BooleanVar(value=bool(self.cfg["kindle"]))
            label = "Show on Kindle" + (f"  ({self.mirror.status})" if self.cfg["kindle"] else "")
            menu.add_checkbutton(label=label, variable=self.vars["kindle"],
                                 command=lambda: self.set_kindle(self.vars["kindle"].get()))
        menu.add_separator()
        menu.add_command(label="Open settings folder", command=lambda: os.startfile(config.state_dir()))
        menu.add_command(label="Quit", command=self.root.destroy)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    # ------------------------------------------------------------ drawing

    def tick(self) -> None:
        self.frame += 1
        try:
            self.render()
        except Exception:
            log.exception("render")
        self.root.after(1000, self.tick)

    def elide(self, text: str, font: str, width: float) -> str:
        f = self.fonts[font]
        if width <= 0:
            return ""
        if f.measure(text) <= width:
            return text
        lo, hi = 0, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if f.measure(text[:mid] + "…") <= width:
                lo = mid
            else:
                hi = mid - 1
        return text[:lo].rstrip() + "…"

    def text(self, x, y, text, font, fill, anchor="nw", width=None):
        if width is not None:
            text = self.elide(text, font, width)
        return self.canvas.create_text(x, y, text=text, font=self.fonts[font], fill=fill, anchor=anchor)

    def round_rect(self, x1, y1, x2, y2, r, **kw):
        r = max(0, min(r, (x2 - x1) / 2, (y2 - y1) / 2))
        # Doubled points keep the smoothed spline on the straight edges; corners are the single points.
        pts = [x1 + r, y1, x1 + r, y1, x2 - r, y1, x2 - r, y1, x2, y1,
               x2, y1 + r, x2, y1 + r, x2, y2 - r, x2, y2 - r, x2, y2,
               x2 - r, y2, x2 - r, y2, x1 + r, y2, x1 + r, y2, x1, y2,
               x1, y2 - r, x1, y2 - r, x1, y1 + r, x1, y1 + r, x1, y1]
        return self.canvas.create_polygon(pts, smooth=True, **kw)

    def render(self) -> None:
        c = self.canvas
        c.delete("all")
        snap = self.collector.snapshot()
        now = time.time()
        if self.cfg["mini"] and not self.screen:
            self.fit(self.px(MINI_WIDTH), int(self.draw_mini(snap, now)))
            return
        pad = self.px(10)
        if self.screen:
            _x, _y, width, height = self.screen
        else:
            width, height = self.px(self.cfg["width"]), None
        y = self.draw_header(snap, pad, pad, width - 2 * pad, now)
        providers = snap["providers"]
        if self.screen:
            if not providers:
                return
            # One row of cards on wide screens, a 2-column grid on narrow ones.
            gap = self.px(14)
            cols = len(providers) if width / self.dpi >= 1500 else 2
            rows = -(-len(providers) // cols)
            colw = (width - 2 * pad - gap * (cols - 1)) / cols
            rowh = (height - pad - y - gap * (rows - 1)) / rows
            for i, p in enumerate(providers):
                top = y + (i // cols) * (rowh + gap)
                self.draw_provider(p, pad + (i % cols) * (colw + gap), top, colw, now, max_agents=99,
                                   y_limit=top + rowh)
            return
        for p in providers:
            y = self.draw_provider(p, pad, y, width - 2 * pad, now, max_agents=int(self.cfg["max_agents"])) \
                + self.px(8)
        self.fit(width, int(y - self.px(8) + pad))

    def fit(self, width: int, height: int) -> None:
        """Resize the widget window to its content."""
        size = (width, height)
        if size != self.size and not self.drag:
            self.size = size
            # Grow downwards from the chosen position, but never past the bottom of the work area.
            x = self.root.winfo_x()
            want_y = self.cfg["y"] if self.cfg["y"] is not None else self.root.winfo_y()
            mon = next((m for m in monitors.list_monitors() if m.contains(x + 20, int(want_y) + 20)), None)
            top = int(want_y)
            if mon:
                top = max(mon.work_y, min(top, mon.work_y + mon.work_height - size[1]))
            self.root.geometry(f"{size[0]}x{size[1]}+{x}+{top}")

    def draw_mini(self, snap: dict, now: float) -> float:
        """Mini widget: the 5-hour and weekly bar of each tool, one row per tool. Returns the height."""
        pad, gap = self.px(10), self.px(12)
        rows = [(p, main_windows(p.usage)) for p in snap["providers"] if p.has_usage]
        if not rows:
            self.text(pad, pad, "loading…", "small", DIM)
            return pad + self.lh("small") + pad
        names = [MINI_NAMES.get(p.key, p.title) for p, _wins in rows]
        label_w = max(self.fonts["small_bold"].measure(name) for name in names) + gap
        pct_w = self.fonts["small_bold"].measure("100%")
        col_w = (self.px(MINI_WIDTH) - 2 * pad - label_w - gap) / 2
        x0 = pad + label_w
        y = self.px(6)
        for i, caption in enumerate(("5-hour", "weekly")):
            self.text(x0 + i * (col_w + gap), y, caption, "small", DIM)
        y += self.lh("small") + self.px(1)
        for (p, wins), name in zip(rows, names):
            accent = ACCENT.get(p.key, TEXT)
            self.text(pad, y, name, "small_bold", accent)
            if not wins:
                self.text(x0, y, "no usage data" if p.usage_error else "loading…", "small", DIM)
            for i, win in enumerate(wins):
                self.draw_mini_bar(win, x0 + i * (col_w + gap), y, col_w, pct_w, accent, now)
            y += self.lh("small_bold") + self.px(4)
        return y - self.px(4) + pad

    def draw_mini_bar(self, win: Window, x, y, w, pct_w, accent, now) -> None:
        used = win.used or 0.0
        ok = win.state == "ok"
        bar = max(3, self.px(6))
        bw = w - pct_w - self.px(6)
        top = y + (self.lh("small_bold") - bar) / 2
        self.round_rect(x, top, x + bw, top + bar, bar / 2, fill=TRACK, outline="")
        if ok and used > 0:
            self.round_rect(x, top, x + max(bar, bw * min(used, 100) / 100), top + bar, bar / 2,
                            fill=bar_color(used, accent), outline="")
        elapsed = pace(win, now)
        if elapsed is not None:
            mx = x + bw * elapsed
            self.canvas.create_line(mx, top - self.px(2), mx, top + bar + self.px(2), fill=MUTED,
                                    width=max(1, self.px(1.5)))
        # A window that rolled over since the reading has an unknown new value.
        text = "–" if win.state == "reset" else f"{used:.0f}%"
        color = (TEXT if used < 75 else bar_color(used, accent)) if ok else DIM
        self.text(x + w, y, text, "small_bold", color, anchor="ne")

    def draw_header(self, snap: dict, x, y, w, now) -> float:
        """Title, number of working agents, refresh state and the clock."""
        providers = snap["providers"]
        working = sum(1 for p in providers for a in p.activity.agents if a.state == WORKING)
        working += sum(1 for p in providers for a in p.activity.agents for k in a.children if k.state == WORKING)
        clock = datetime.now().strftime("%H:%M")
        status = "starting…" if snap["last_fast"] is None else (
            "refreshing " + ", ".join(snap["busy"]) + "…" if snap["busy"] else "")
        big = "clock" if self.screen else "title"
        left = self.px(2)
        if self.screen:
            self.text(x + left, y, clock, "clock", TEXT)
            after = x + left + self.fonts["clock"].measure(clock) + self.px(18)
            base = y + self.lh("clock") - self.lh("bold") - self.px(6)
            self.text(x + w, base, "AGENT MONITOR", "title", DIM, anchor="ne")
        else:
            self.text(x + left, y, "AGENT MONITOR", "title", DIM)
            self.text(x + w - left, y, clock, "title", MUTED, anchor="ne")
            after = x + left + self.fonts["title"].measure("AGENT MONITOR") + self.px(14)
            base = y
        font = "bold" if self.screen else "title"
        if working:
            r = self.px(3.5)
            cy = base + self.lh(font) / 2
            self.canvas.create_oval(after - r, cy - r, after + r, cy + r, fill=GREEN, outline="")
            self.text(after + r + self.px(6), base, f"{working} working", font, GREEN)
            after += r + self.px(6) + self.fonts[font].measure(f"{working} working") + self.px(14)
        if status:
            reserved = self.fonts["title"].measure("AGENT MONITOR" if self.screen else clock) + self.px(16)
            self.text(after, base, status, font, DIM, width=x + w - reserved - after)
        return y + self.lh(big) + self.px(6)

    def draw_provider(self, p: Provider, x, y, w, now, max_agents: int, y_limit: float | None = None) -> float:
        c = self.canvas
        top = y
        pad = self.px(12)
        ix, iw = x + pad, w - 2 * pad
        accent = ACCENT.get(p.key, TEXT)
        y += self.px(10)
        self.text(ix, y, p.title, "head", accent)
        self.text(ix + iw, y + (self.lh("head") - self.lh("small")) / 2, summary(p), "small", MUTED, anchor="ne",
                  width=iw - self.fonts["head"].measure(p.title) - self.px(12))
        y += self.lh("head") + self.px(6)

        usage = p.usage
        if not p.has_usage:
            pass
        elif usage and usage.windows:
            groups: OrderedDict[str, list[Window]] = OrderedDict()
            for win in usage.windows:
                groups.setdefault(win.group, []).append(win)
            for group, wins in groups.items():
                if group and all(win.state == "untouched" for win in wins):
                    self.text(ix, y, f"{group} · not used this week", "small", DIM)
                    y += self.lh("small") + self.px(6)
                    continue
                for win in wins:
                    y = self.draw_window(win, ix, y, iw, accent, now)
        else:
            self.text(ix, y, "loading usage…" if not p.usage_error else "no usage data", "small", DIM)
            y += self.lh("small") + self.px(6)

        meta = []
        if usage and usage.as_of:
            meta.append(f"{usage.source} · {fmt_span(now - usage.as_of)} ago")
        if usage:
            meta += usage.notes
        meta += p.activity.notes
        for line, color in [(" · ".join(meta), DIM), (p.usage_error, RED), (p.activity_error, RED)]:
            if line:
                item = c.create_text(ix, y, text=line, font=self.fonts["small"], fill=color, anchor="nw", width=iw)
                y = c.bbox(item)[3] + self.px(2)

        agents = p.activity.agents
        if agents:
            y += self.px(6)
            c.create_line(ix, y, ix + iw, y, fill=LINE)
            y += self.px(8)
            row = self.lh("body") + self.lh("small") + self.px(6)
            more = self.lh("small") + self.px(4)  # height of a "+N more" line
            shown = 0
            for agent in agents:
                if shown >= max_agents or (y_limit and y + row > y_limit - self.px(8)):
                    break
                y = self.draw_agent(agent, ix, y, iw, now, 0)
                shown += 1
                kids = agent.children
                limit = len(kids) if self.screen else 3
                for kid in kids[:limit]:
                    if y_limit and y + row > y_limit - self.lh("small") - pad:
                        break
                    y = self.draw_agent(kid, ix, y, iw, now, 1)
                if len(kids) > limit:
                    self.text(ix + self.px(30), y, f"+{len(kids) - limit} more subagents", "small", DIM)
                    y += self.lh("small") + self.px(4)
            if len(agents) > shown and not (y_limit and y + more > y_limit - self.px(4)):
                self.text(ix, y, f"+{len(agents) - shown} more", "small", DIM)
                y += more
        y += self.px(8)
        bottom = y_limit if (self.screen and y_limit) else y
        card = self.round_rect(x, top, x + w, bottom, self.px(10), fill=CARD, outline="")
        c.tag_lower(card)
        return y

    def draw_window(self, win: Window, x, y, w, accent, now) -> float:
        c = self.canvas
        label, right = window_text(win, now)
        used = win.used or 0.0
        right_w = self.fonts["small_bold"].measure(right) + self.px(8)
        self.text(x, y, label, "small", MUTED, width=w - right_w)
        self.text(x + w, y, right, "small_bold", TEXT if win.state == "ok" else MUTED, anchor="ne")
        y += self.lh("small") + self.px(3)
        bar = max(3, self.px(6))
        self.round_rect(x, y, x + w, y + bar, bar / 2, fill=TRACK, outline="")
        if win.state == "ok" and used > 0:
            self.round_rect(x, y, x + max(bar, w * min(used, 100) / 100), y + bar, bar / 2,
                            fill=bar_color(used, accent), outline="")
        elapsed = pace(win, now)
        if elapsed is not None:  # pace marker: where usage would be if spent evenly over the window
            mx = x + w * elapsed
            c.create_line(mx, y - self.px(2), mx, y + bar + self.px(2), fill=MUTED, width=max(1, self.px(1.5)))
        return y + bar + self.px(9)

    def draw_agent(self, a: Agent, x, y, w, now, depth: int) -> float:
        c = self.canvas
        x0 = x + self.px(16) * depth
        font = "body" if depth == 0 else "small"
        lh = self.lh(font)
        r = self.px(4 if depth == 0 else 3)
        cx, cy = x0 + r + self.px(1), y + lh / 2
        color = STATE_COLOR.get(a.state, DIM)
        if a.state == WORKING and self.frame % 2:
            halo = r + self.px(3)
            c.create_oval(cx - halo, cy - halo, cx + halo, cy + halo, outline=GREEN_HALO, width=max(1, self.px(1.5)))
        c.create_oval(cx - r, cy - r, cx + r, cy + r, fill=color, outline="")
        tx = x0 + 2 * r + self.px(9)
        right = agent_side(a, now, depth)
        right_w = self.fonts["small"].measure(right) + self.px(8) if right else 0
        self.text(tx, y, agent_name(a, depth), "bold" if depth == 0 and a.state == WORKING else font,
                  TEXT if a.state != IDLE else MUTED, width=x + w - tx - right_w)
        if right:
            self.text(x + w, y + (lh - self.lh("small")) / 2, right, "small", DIM, anchor="ne")
        y += lh + self.px(1)
        if a.detail and (a.state != IDLE or self.screen):  # idle rows stay one line in the widget
            self.text(tx, y, a.detail, "small", MUTED if a.state != IDLE else DIM, width=x + w - tx)
            y += self.lh("small")
        return y + self.px(5)
