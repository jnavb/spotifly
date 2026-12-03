"""What bare `spotifly` shows: accounts, exports, imports in progress, and the next command."""

import os
import time
from datetime import datetime
from pathlib import Path

from rich.console import Group
from rich.progress_bar import ProgressBar
from rich.table import Table
from rich.text import Text

from . import store
from .core import core
from .runner import EXPORT_SECTIONS, KIND_LABELS, in_progress_path, partial_path, tracks
from .ui import ACCENT, clock, human_time

from .core import _path as ENGINE


def _exports_dir():
    """$SPOTIFLY_EXPORTS, else ./exports if there is one, else the exports/ next to the engine."""
    if os.environ.get("SPOTIFLY_EXPORTS"):
        return Path(os.environ["SPOTIFLY_EXPORTS"])
    here = Path("exports")
    if here.is_dir():
        return here
    home = ENGINE.parent / "exports"
    return Path(os.path.relpath(home)) if home.is_relative_to(Path.cwd()) else home


EXPORTS = _exports_dir()


def export_files(folder=EXPORTS):
    return sorted(p for p in folder.glob("*.json") if ".state-" not in p.name and not p.name.endswith(".partial.json"))


def import_progress(export, data, profile):
    """(done, total) items for one export imported into one account, as the import counts them."""
    state = core.load_json(export.with_suffix(f".state-{profile}.json"), {"playlists": {}, "saved": {}})
    done = total = 0
    for p in data["playlists"]:
        n = len(tracks(p))
        total += n
        done += min(state["playlists"].get(p["id"], {}).get("added", 0), n)
    for kind in (k for k in core.KINDS if k != "playlists"):
        items = [i for i in data.get(kind, []) if not i.get("is_local")]  # older exports lack newer kinds
        total += len(items)
        done += min(state["saved"].get(kind, 0), len(items))
    return done, total


def collect(folder=EXPORTS):
    until = store.paused_until()
    def name(profile):  # accounts logged in by the script: take the name from their export
        return store.account_name(profile) or (core.load_json(folder / f"{profile}.json") or {}).get("source", {}).get("name")
    s = {"client_id": store.has_client_id(),
         "accounts": [{"profile": p, "name": name(p)} for p in store.profiles()],
         "paused_until": until, "exports": [], "partial_exports": [], "imports": []}
    for f in sorted(folder.glob("*.partial.json")):
        p = core.load_json(f)
        s["partial_exports"].append({"file": str(f).replace(".partial.json", ".json"),
                                     "source": p["data"]["source"]["name"],
                                     "sections_done": [k for k in EXPORT_SECTIONS
                                                       if p["cursors"].get(k, {}).get("done")]})
    for f in export_files(folder):
        data = core.load_json(f)
        counts = {k: len(data.get(k, [])) for k in KIND_LABELS}
        listed = in_progress_path(f)
        s["exports"].append({"file": str(f), "source": data["source"]["name"],
                             "exported_at": data.get("exported_at"), "counts": counts,
                             "items": sum(counts.values()),
                             "missing": [k for k in EXPORT_SECTIONS if k not in data and f"{k}_skipped" not in data],
                             "account": f.stem if f.stem in store.profiles() else None,
                             "episodes_in_progress": len(listed.read_text().splitlines()) if listed.exists() else 0})
        for state in sorted(f.parent.glob(f"{f.stem}.state-*.json")):
            profile = state.name.split(".state-", 1)[1].removesuffix(".json")
            done, total = import_progress(f, data, profile)
            s["imports"].append({"file": str(f), "to": profile, "to_name": store.account_name(profile),
                                 "source": data["source"]["name"], "done": done, "total": total})
    cid = core.load_json(core.CONFIG_DIR / "config.json", {}).get("client_id")
    if cid and hasattr(core, "Ledger"):
        ledger = core.Ledger(cid)
        quota, observed = ledger.quota()
        s["budget"] = {"used_24h": ledger.last_24h(), "quota": quota, "observed": observed}
    s["next"] = next_step(s)
    return s


def next_step(s):
    for e in s["exports"]:  # newer sections are a few requests to add, so first
        if e["missing"]:
            out = "" if Path(e["file"]) == EXPORTS / f"{e['account']}.json" else f" -o {e['file']}"
            return f"spotifly export {e['account'] or '<account>'} --only {','.join(e['missing'])}{out}"
    for i in s["imports"]:
        if i["done"] < i["total"]:
            return f"spotifly import {i['file']} --to {i['to']}"
    if s["partial_exports"]:
        e = s["partial_exports"][0]
        return f"spotifly export <account> -o {e['file']}"
    if not s["exports"]:
        return "spotifly export <old-account>"
    if not s["imports"]:
        return f"spotifly import {s['exports'][0]['file']} --to <new-account>"
    return None


def render(s):
    grid = Table.grid(padding=(0, 3))
    grid.add_column(style="dim", min_width=8)  # labels
    grid.add_column()

    if not s["client_id"]:
        grid.add_row("setup", Text("not connected yet · the first export walks you through it", style="yellow"))
    accounts = Text()
    for a in s["accounts"]:
        accounts.append("● ", ACCENT)
        accounts.append(a["profile"], "bold")
        if a["name"] and a["name"] != a["profile"]:
            accounts.append(f"  {a['name']}", "dim")
        accounts.append("     ")
    grid.add_row("accounts", accounts if s["accounts"] else Text("none logged in", style="dim"))

    exports = []
    for e in s["exports"]:
        when = datetime.fromisoformat(e["exported_at"]).astimezone().strftime("%-d %b %H:%M") if e["exported_at"] else ""
        line = Text.assemble((e["file"], "bold"), (f"   {e['source']} · {when} · {e['items']:,} items", "dim"))
        if e["missing"]:
            line.append(f" · no {' or '.join(KIND_LABELS.get(k, k) for k in e['missing'])} yet", "yellow")
        elif e["episodes_in_progress"]:
            line.append(f" · {e['episodes_in_progress']} episodes half-listened", "dim")
        exports.append(line)
    for e in s["partial_exports"]:
        exports.append(Text.assemble((e["file"], "bold"), ("   half done", "yellow"),
                                     (f" · {e['source']} · {len(e['sections_done'])}/{len(EXPORT_SECTIONS)} sections", "dim")))
    grid.add_row("exports", Group(*exports) if exports else Text("none yet", style="dim"))

    imports = []
    for i in s["imports"]:
        row = Table.grid(padding=(0, 2))
        row.add_column()
        row.add_column(width=24)
        row.add_column(justify="right")
        row.add_column()
        complete = i["done"] >= i["total"]
        pct = 100 * i["done"] / i["total"] if i["total"] else 100
        state = Text("done", style=ACCENT) if complete else (
            Text("paused", style="yellow") if s["paused_until"] else Text(f"{i['total'] - i['done']:,} to go", style="dim"))
        row.add_row(Text.assemble((i["source"], "bold"), (" → ", "dim"), (i["to"], "bold")),
                    ProgressBar(total=max(i["total"], 1), completed=i["done"], width=24,
                                complete_style=ACCENT if not s["paused_until"] or complete else "grey50",
                                finished_style=ACCENT, style="grey23"),
                    Text(f"{pct:.0f}%", style="bold"), state)
        imports.append(row)
    grid.add_row("imports", Group(*imports) if imports else Text("none yet", style="dim"))
    if s["paused_until"]:
        grid.add_row("quota", Text.assemble(("used up", "bold yellow"),
                                            (f" · resets {clock(s['paused_until'])} (in {human_time(s['paused_until'] - time.time())})",
                                             "yellow")))
    elif b := s.get("budget"):
        left = max(0, b["quota"] - b["used_24h"])
        grid.add_row("budget", Text.assemble((f"{b['used_24h']:,}", "bold"),
                                             (f" of ~{b['quota']:,} requests used today · ~{left:,} left"
                                              + ("" if b["observed"] else " (quota is a guess)"), "dim")))

    usage = Table.grid(padding=(0, 3))
    usage.add_column(style=f"bold {ACCENT}")
    usage.add_column(style="dim")
    usage.add_row("spotifly export <account>", "copy an account's library into a file")
    usage.add_row("spotifly import <file> --to <account>", "replay it into another account")
    usage.add_row("spotifly <command> --help", "options, examples, agent mode (--json)")

    if s["next"]:
        grid.add_row("", "")
        grid.add_row("next", Text(s["next"], style=f"bold {ACCENT}"))
    parts = [Text("Moves your Spotify library between accounts.", style="dim"), Text(""), grid, Text("")]
    parts.append(usage)
    return Group(*parts)
