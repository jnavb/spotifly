"""Everything spotifly draws: the wordmark, the live progress view, summaries.

Runs talk to a sink with plain dict events; LiveView draws them for people,
JsonSink prints them as NDJSON for agents and scripts."""

import json
import math
import os
import sys
import time
from datetime import datetime

from rich.console import Console, Group
from rich.live import Live
from rich.padding import Padding
from rich.panel import Panel
from rich.progress_bar import ProgressBar
from rich.spinner import Spinner
from rich.table import Table
from rich.text import Text

from .runner import KIND_LABELS

ACCENT = "#e9c46a"  # gold from the vinyl palette
GRADIENT = [(0xF5, 0xE6, 0xC8), (0xE9, 0xC4, 0x6A), (0xD9, 0x77, 0x06)]  # vinyl: cream label → gold → amber

console = Console(highlight=False)
err_console = Console(stderr=True, highlight=False)

WORDMARK = """\
                      ██   ▀▀  ▄█▀▀ ██
▄█▀▀▀▀ ██▀▀█▄ ▄█▀▀█▄ ▀██▀▀ ██ ▀██▀▀ ██  ██  ██
 ▀▀▀█▄ ██  ██ ██  ██  ██   ██  ██   ██  ██  ██
▄▄▄▄█▀ ██▄▄█▀ ▀█▄▄█▀  ▀█▄▄ ██  ██   ▀█▄ ▀█▄▄██
       ██                               ▄▄▄▄█▀"""

RECORD_ROWS = 12
CELL_AR = 2.1  # a terminal cell is about 2.1 times taller than wide
BRAILLE_BITS = [0x01, 0x08, 0x02, 0x10, 0x04, 0x20, 0x40, 0x80]  # dot order: row by row, left then right
REST = 0.915  # spin angle the record stops at: glint top right and bottom left


def _mix(t):
    t = max(0.0, min(1.0, t)) * (len(GRADIENT) - 1)
    i = min(int(t), len(GRADIENT) - 2)
    a, b, f = GRADIENT[i], GRADIENT[i + 1], t - i
    return "#%02x%02x%02x" % tuple(round(x + (y - x) * f) for x, y in zip(a, b))


def _vinyl(x, y, spin):
    """What a point of the record shows: groove, alternate groove, label, glint, or nothing."""
    d = math.hypot(x, y)
    if d > 1 or d < 0.09:
        return None
    if d < 0.36:
        return "label"
    if 0.42 < d < 0.97 and (math.atan2(y, x) - spin * 2.4) % math.pi < 0.32:
        return "glint"
    return "dim" if int(d * 13) % 2 == 0 else "groove"


def record(spin=REST, rows=RECORD_ROWS):
    """The spinning record drawn in braille: 2×4 dots per cell. Rows of (char, part) cells."""
    unit = 2 / (rows * CELL_AR)
    cols = round(2 / unit)
    out = []
    for r in range(rows):
        line = []
        for c in range(cols):
            bits, parts = 0, {}
            for j in range(4):
                for i in range(2):
                    part = _vinyl(-cols * unit / 2 + (c + (i + 0.5) / 2) * unit, -1 + (r + (j + 0.5) / 4) * 2 / rows, spin)
                    if part:
                        bits |= BRAILLE_BITS[j * 2 + i]
                        parts[part] = parts.get(part, 0) + 1
            line.append((chr(0x2800 + bits), max(parts, key=parts.get)) if bits else (" ", None))
        out.append(line)
    return out


def wordmark(spin=REST):
    """The record stacked over the wordmark, gradient running top to bottom."""
    lines = WORDMARK.split("\n")
    width = max(map(len, lines))
    if console.width < width + 4:
        return Text.assemble(("◉ ", _mix(1)), ("spotifly", f"bold {_mix(0.5)}"))
    disc = record(spin)
    rows = [[(" ", None)] * ((width - len(disc[0])) // 2) + line for line in disc]
    rows += [[]] + [[(ch, None if ch == " " else "groove") for ch in line] for line in lines]
    text = Text()
    for r, cells in enumerate(rows):
        color = _mix(r / (len(rows) - 1))
        for ch, part in cells:
            style = {"groove": color, "dim": f"{color} dim", "label": _mix(1), "glint": "bold bright_white"}.get(part, "")
            text.append(ch, style)
        text.append("\n")
    text.rstrip()
    return text


def banner(animate=False):
    if animate and console.is_terminal and not os.environ.get("NO_COLOR"):
        frames = 36
        with Live(wordmark(REST - 1.3), console=console, refresh_per_second=60, transient=True) as live:
            for k in range(frames + 1):
                live.update(wordmark(REST - 1.3 * (1 - k / frames) ** 2))  # spins down to rest
                time.sleep(0.025)
    console.print(wordmark())


def human_time(seconds):
    seconds = int(max(0, seconds))
    d, rem = divmod(seconds, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    if d:
        return f"{d}d {h}h"
    if h:
        return f"{h}h {m:02d}m"
    if m:
        return f"{m}m {s:02d}s"
    return f"{s}s"


def clock(ts):
    dt = datetime.fromtimestamp(ts)
    same_day = dt.date() == datetime.now().date()
    return dt.strftime("%H:%M") if same_day else dt.strftime("%a %H:%M")


# --- sinks ---

class JsonSink:
    def emit(self, ev):
        print(json.dumps({"ts": round(time.time(), 3), **ev}, ensure_ascii=False), flush=True)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


LABELS = KIND_LABELS


class Row:
    def __init__(self, kind, done=0, total=None, unit=None, detail=None, pace=None):
        self.kind, self.done, self.total, self.unit, self.detail, self.pace = kind, done, total, unit, detail, pace
        self.requests = None
        self.status = "pending"
        self.t0 = self.d0 = None

    def eta(self):
        if self.status != "active" or not self.total or self.t0 is None:
            return None
        left = self.total - self.done
        if self.pace:
            return left * self.pace
        elapsed, moved = time.time() - self.t0, self.done - self.d0
        if moved <= 0 or elapsed < 3:
            return None
        return left * elapsed / moved


class LiveView:
    """The interactive screen: one row per kind, plus pause and throttle states."""

    def __init__(self):
        self.rows = {}
        self.head = None
        self.paused = None
        self.throttle_until = 0
        self.problems = []
        self.budget = None
        self.started = time.time()
        self.finished = None
        self.live = Live(self, console=console, refresh_per_second=8, transient=False)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        if self.live.is_started:
            self.live.stop()

    def emit(self, ev):
        t = ev["type"]
        if t == "start":
            self.head = ev
            old = self.rows
            self.rows = {s["kind"]: Row(s["kind"], s.get("done") or 0, s.get("total"), s.get("unit"),
                                        s.get("detail"), s.get("pace")) for s in ev["sections"]}
            for s in ev["sections"]:
                self.rows[s["kind"]].requests = s.get("requests")
            for k, r in self.rows.items():
                if k in old and old[k].status == "done":
                    r.status = "done"
            if not self.live.is_started:
                self.live.start()
        elif t in ("section", "progress"):
            r = self.rows.get(ev["kind"])
            if not r:
                return
            for f in ("done", "total", "detail", "pace", "requests"):
                if ev.get(f) is not None:
                    setattr(r, f, ev[f])
            if t == "section":
                r.status = ev["status"]
                if r.status == "active":
                    r.t0, r.d0 = time.time(), r.done
                elif r.status == "done" and r.total is not None and not (self.head or {}).get("dry_run"):
                    r.done = max(r.done, r.total)
        elif t == "paused":
            self.paused = ev
            for r in self.rows.values():
                if r.status == "active":
                    r.status = "paused"
            if ev["waiting"] and not self.live.is_started:
                self.live.start()
        elif t == "resumed":
            self.paused = None
        elif t == "throttled":
            self.throttle_until = time.time() + ev["seconds"]
        elif t == "problem":
            if ev["message"] not in self.problems:
                self.problems.append(ev["message"])
        elif t == "done":
            self.finished = ev
            if self.live.is_started:
                self.live.refresh()
                self.live.stop()
            summary(self, ev)
        elif t == "budget":
            self.budget = ev
        # "log" events carry the engine's own printout: kept for --json, the rows show the same here

    def __rich__(self):
        parts = []
        if self.head:
            h = self.head
            title = Table.grid(expand=True)
            title.add_column()
            title.add_column(justify="right")
            arrow = Text.assemble(("♫ ", ACCENT), (h["op"], f"bold {ACCENT}"), "  ", (h["source"], "bold"),
                                  ("  →  ", "dim"), (h["target"], "bold"))
            if h.get("dry_run"):
                arrow.append("   dry run · nothing is changed", "yellow")
            elif h.get("resumed"):
                arrow.append("   resuming", "dim")
            title.add_row(arrow, Text(human_time(time.time() - self.started), style="dim"))
            parts += [title]
            if line := self.budget_line():
                parts.append(line)
            parts.append(Text(""))
        grid = Table.grid(padding=(0, 2))
        for col in [dict(width=2), dict(min_width=18), dict(justify="right", min_width=13),
                    dict(width=26), dict()]:
            grid.add_column(**col)
        for r in self.rows.values():
            grid.add_row(*self.row_cells(r))
        parts.append(grid)
        if not self.finished:
            parts += [Text(""), self.footer()]
        return Group(*parts)

    def budget_line(self):
        """Spotify's daily request quota, which decides how many days a big import takes."""
        b = self.budget
        if not b:
            return None
        left = max(0, b["quota"] - b["used"])
        line = Text(style="dim")
        line.append(f"{b['used']:,}", "bold" if left else "bold yellow")
        line.append(f" of ~{b['quota']:,} requests used in the last 24h" + ("" if b["observed"] else " (quota is a guess)"))
        needed = sum(r.requests or 0 for r in self.rows.values() if r.status != "done")
        if needed and not (self.head or {}).get("op") == "export":
            line.append(f" · {needed:,} still needed")
            if needed > left:
                days = -(-(needed - left) // max(b["quota"], 1))
                line.append(f" · ≈ {days} more quota reset{'s' * (days != 1)}", "yellow")
        return line

    def row_cells(self, r):
        icon = {"done": Text("✓", style=ACCENT), "pending": Text("·", style="dim"),
                "paused": Text("⏸", style="yellow"), "skipped": Text("–", style="dim"),
                "active": Spinner("dots", style=ACCENT)}[r.status]
        label = Text(LABELS.get(r.kind, r.kind), style="dim" if r.status == "pending" else "")
        count = Text(f"{r.done:,}" + (f" / {r.total:,}" if r.total is not None else ""),
                     style="bold" if r.status == "active" else "dim" if r.status == "pending" else "")
        if r.total:
            bar = ProgressBar(total=r.total, completed=min(r.done, r.total), width=26,
                              complete_style=ACCENT if r.status != "paused" else "grey50",
                              finished_style=ACCENT, style="grey23")
        else:
            bar = Text("")
        info = Text(style="dim", no_wrap=True, overflow="ellipsis")
        eta = r.eta()
        if eta is not None and r.status == "active":
            info.append(f"ETA {human_time(eta)}", style="")
            info.append("  ")
        if r.detail:
            info.append(r.detail)
        return icon, label, count, bar, info

    def footer(self):
        if self.paused:
            p = self.paused
            left = p["until"] - time.time()
            body = Group(
                Text.assemble(("⏸  Spotify's quota for this app is used up.", "bold yellow")),
                Text.assemble("Continues by itself at ", (clock(p["until"]), "bold"),
                              (f"  (in {human_time(left)})", "yellow")),
                Text("Progress is saved. Ctrl-C to stop; the same command resumes later:", style="dim"),
                Text(p["resume"], style=f"bold {ACCENT}"),
            )
            return Panel(body, border_style="yellow", padding=(0, 2), expand=False)
        if self.throttle_until > time.time():
            return Text(f"Spotify asked to slow down · retrying in {human_time(self.throttle_until - time.time())}",
                        style="yellow")
        hint = "Ctrl-C is safe · progress is saved after every batch"
        if self.problems:
            hint = f"{len(self.problems)} problem{'s' * (len(self.problems) != 1)} (listed at the end) · " + hint
        return Text(hint, style="dim")


def summary(view, ev):
    """The closing verdict. The rows above already show the counts, so this only says
    how it went, what needs a look, and what to run next."""
    dry = ev.get("dry_run")
    if dry:
        todo = sum(max((r.total or 0) - r.done, 0) for r in view.rows.values())
        head = Text.assemble(("● ", "yellow"), ("Dry run", "bold"), (f" · an import would save {todo:,} items · nothing changed", "dim"))
    else:
        moved = sum(r.done for r in view.rows.values())
        head = Text.assemble(("✓ ", ACCENT), (f"{ev['op'].capitalize()} finished", "bold"),
                             (f" in {human_time(time.time() - view.started)} · {moved:,} items", "dim"))
    lines = [head]
    if view.problems:
        n = len(view.problems)
        lines += [Text(""), Text(f"{n} item{'s' * (n != 1)} couldn't be copied", style="bold yellow")]
        for p in view.problems[:10]:
            lines.append(Text(f"  · {p}", style="yellow", overflow="ellipsis", no_wrap=True))
        if n > 10:
            lines.append(Text(f"  … and {n - 10} more (run with --json to get them all)", style="dim"))
    if ev["op"] == "export":
        lines.append(Text.assemble(("  saved to ", "dim"), (ev["file"], "bold")))
    if (ip := ev.get("in_progress")) and ip["count"]:
        n = ip["count"]
        lines += [Text(""), Text.assemble(("◐ ", ACCENT), (f"{n} episode{'s' * (n != 1)} half-listened", "bold"),
                                          (" · Spotify can't copy where you are; resume them from this list:", "dim")),
                  Text.assemble(("  ", ""), (ip["file"], "bold"))]
    if ev["op"] == "export":
        lines += [Text(""), Text.assemble(("next  ", "dim"),
                                          (f"spotifly import {ev['file']} --to <new-account>", f"bold {ACCENT}"))]
    console.print()
    console.print(Padding(Group(*lines), (0, 0, 0, 1)))
    console.print()


def paused_exit(resume, until):
    console.print(Panel(Group(
        Text.assemble(("⏸  Spotify's quota for this app is used up", "bold yellow"),
                      f" until {clock(until)} (in {human_time(until - time.time())})."),
        Text("Progress is saved. Run this then (or now, with --wait, to let it wait):", style="dim"),
        Text(resume, style=f"bold {ACCENT}"),
    ), border_style="yellow", padding=(1, 2), expand=False))


def error(message, hint=None, as_json=False):
    if as_json:
        print(json.dumps({"ts": round(time.time(), 3), "type": "error", "message": message, "hint": hint},
                         ensure_ascii=False), flush=True)
        return
    err_console.print(Text.assemble(("✗ ", "bold red"), (message, "bold")))
    if hint:
        err_console.print(Text("  " + hint, style="dim"))


def is_interactive():
    return sys.stdin.isatty() and sys.stdout.isatty()
