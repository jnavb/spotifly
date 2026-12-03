"""Export and import, reporting progress as events and surviving quota stops.

The import runs the engine's own Importer (batching, ordering, retries, state
file) and only hooks in to report progress, so changes to spotify_migrate.py
apply here as they are. The export writes the same file as the engine's, but
checkpoints into <name>.partial.json after every page so it can resume.
"""

import time
from datetime import datetime, timezone
from pathlib import Path

from . import store
from .core import core

EXIT_OK, EXIT_ERROR, EXIT_USAGE, EXIT_PAUSED, EXIT_AUTH = 0, 1, 2, 75, 77

KIND_LABELS = {
    "playlists": "playlists", "liked": "liked songs", "albums": "albums", "episodes": "saved episodes",
    "audiobooks": "audiobooks", "artists": "artists", "followed_playlists": "followed playlists", "shows": "shows",
    "played": "played episodes",
}


class UsageError(Exception):
    """Something the user has to change; .hint says what."""

    def __init__(self, message, hint=None):
        super().__init__(message)
        self.hint = hint


def run_resumable(sink, attempt, *, wait, retry_every, max_wait, resume_cmd, force=False):
    """Runs attempt() until it finishes, sleeping through quota stops if wait.

    attempt must be safe to repeat: both runs below reload their progress file."""
    deadline = time.time() + max_wait
    while True:
        until = None if force else store.paused_until()
        force = False
        if until:
            sink.emit({"type": "paused", "until": until, "waiting": wait, "resume": resume_cmd})
            if not wait:
                return EXIT_PAUSED
            if until > deadline:
                sink.emit({"type": "error", "message": "The quota resets after --max-wait.",
                           "hint": f"Run again later: {resume_cmd}"})
                return EXIT_PAUSED
            store.keep_awake()
            while time.time() < until + 5:
                time.sleep(min(1.0, until + 5 - time.time()))
            sink.emit({"type": "resumed"})
        try:
            attempt()
        except core.QuotaExceeded as e:
            try:
                seconds = int(e.args[0])
            except (IndexError, TypeError, ValueError):
                seconds = retry_every
            store.record_pause(seconds)
            continue
        store.clear_pause()
        return EXIT_OK


def whoami(sink, profile, c):
    me = c.get("/me")
    store.remember_account(profile, me)
    return me


# --- import ---

def tracks(playlist):
    return [i for i in playlist["items"] if not i["is_local"] and not i["uri"].startswith("spotify:local:")]


def budget_event(c):
    """Requests used in the last 24h against the app's (estimated) daily quota."""
    if not hasattr(c, "ledger"):
        return None
    quota, observed = c.ledger.quota()
    return {"type": "budget", "used": c.ledger.last_24h(), "quota": quota, "observed": observed}


class ImportRun:
    """One import attempt: builds the engine's Importer with progress hooks and runs it."""

    def __init__(self, sink, profile, file, *, only, dry_run=False, limit=None):
        self.sink, self.profile, self.file = sink, profile, Path(file)
        self.only, self.dry_run, self.limit = only, dry_run, limit

    def __call__(self):
        sink = self.sink

        class Hooked(core.Importer):
            current = None
            saves = 0

            def counts(self, kind):
                """(done, total, requests still needed) for one kind, from the state file."""
                if kind == "playlists":
                    pls = self.take(self.data["playlists"])
                    return (sum(min(self.state["playlists"].get(p["id"], {}).get("added", 0), len(self.playlist_items(p)))
                                for p in pls),
                            sum(len(self.playlist_items(p)) for p in pls),
                            sum(self.playlist_cost(p) for p in pls))
                total = len(self.library_items(kind))
                return min(self.state["saved"].get(kind, 0), total), total, len(self.library_batches(kind))

            def section(self, kind, status):
                done, total, requests = self.counts(kind)
                left = total - done
                ev = {"type": "section", "kind": kind, "status": status, "done": done, "total": total,
                      "requests": requests}
                if kind in getattr(core, "EXACT_ORDER", {"liked"}) and requests and left:
                    # paced: one request per ~1.1s so each group keeps its own timestamp
                    ev["pace"] = 1.1 * requests / left
                    ev["detail"] = "keeps your order"
                if kind == "playlists":
                    ev["detail"] = f"{len(self.take(self.data['playlists']))} playlists"
                sink.emit(ev)

            def save(self):
                super().save()
                if self.current:
                    done, total, requests = self.counts(self.current)
                    sink.emit({"type": "progress", "kind": self.current, "done": done, "total": total, "requests": requests})
                self.saves += 1
                if self.saves % 25 == 0 and (b := budget_event(self.c)):
                    sink.emit(b)

            def save_to_library(self, kind):
                self.current = kind
                self.section(kind, "active")
                super().save_to_library(kind)
                self.section(kind, "done")

            def copy_playlists(self):
                self.current = "playlists"
                self.section("playlists", "active")
                super().copy_playlists()
                self.section("playlists", "done")

        try:
            imp = Hooked(self.profile, str(self.file), self.dry_run, self.limit)
        except SystemExit as e:  # the engine exits on e.g. importing into the source account
            raise UsageError(str(e.code), "Import into the other account, e.g. --to <new-account>.")
        if not store.account_name(self.profile):  # costs a request, so only the first time
            whoami(sink, self.profile, imp.c)
        kinds = [k for k in core.KINDS if k in self.only]
        sections = []
        for kind in kinds:
            done, total, requests = imp.counts(kind)
            sections.append({"kind": kind, "done": done, "total": total, "requests": requests})
        me = core.load_json(store.ACCOUNTS, {}).get(self.profile, {})
        sink.emit({"type": "start", "op": "import", "dry_run": self.dry_run, "source": imp.data["source"]["name"],
                   "target": me.get("name") or self.profile, "sections": sections})
        if b := budget_event(imp.c):
            sink.emit(b)
        imp.run(set(self.only))
        for p in imp.problems:
            sink.emit({"type": "problem", "message": p})
        if b := budget_event(imp.c):
            sink.emit(b)
        if imp.quota_hit:
            raise core.QuotaExceeded(imp.quota_hit)
        done = {"type": "done", "op": "import", "dry_run": self.dry_run}
        listed = in_progress_path(self.file)
        if "episodes" in self.only and listed.exists() and (n := len(listed.read_text().splitlines())):
            done["in_progress"] = {"count": n, "file": str(listed)}
        sink.emit(done)


# --- export ---

def partial_path(out):
    out = Path(out)
    return out.with_name(out.stem + ".partial.json")


# Sections in the order they're read: (API path, how to turn an item into an export
# entry, extra params, key the page sits under, whether the app may be refused).
# Entries match spotify_migrate.export so either tool's file works with both.
READERS = {
    "liked": ("/me/tracks", lambda i: i.get("track") and {
        "uri": i["track"]["uri"], "name": i["track"]["name"], "artists": core.artists_of(i["track"]),
        "added_at": i["added_at"], "is_local": i["track"].get("is_local", False)}, None, None, False),
    "albums": ("/me/albums", lambda i: {
        "uri": i["album"]["uri"], "name": i["album"]["name"], "artists": core.artists_of(i["album"]),
        "added_at": i["added_at"]}, None, None, False),
    "artists": ("/me/following", lambda a: {"uri": a["uri"], "name": a["name"]}, {"type": "artist"}, "artists", False),
    "shows": ("/me/shows", lambda i: {
        "uri": i["show"]["uri"], "name": i["show"]["name"], "added_at": i["added_at"]}, None, None, True),
    "episodes": ("/me/episodes", lambda i: (e := i.get("episode")) and {
        "uri": e["uri"], "name": e["name"], "show": (e.get("show") or {}).get("name"),
        "added_at": i["added_at"], "duration_ms": e.get("duration_ms"),
        "resume_point": e.get("resume_point")}, None, None, True),
    "audiobooks": ("/me/audiobooks", lambda i: (b := i.get("audiobook", i)) and {
        "uri": b["uri"], "name": b["name"], "added_at": i.get("added_at")}, None, None, True),
}
EXPORT_SECTIONS = [k for k in getattr(core, "SECTIONS", list(READERS) + ["playlists"]) if k in READERS or k in ("playlists", "played")]


def in_progress_episodes(episodes):
    """Saved episodes listened partway: Spotify's API can't copy a position, so
    these are listed for resuming by hand."""
    return [e for e in episodes
            if (e.get("resume_point") or {}).get("resume_position_ms") and not e["resume_point"].get("fully_played")]


def in_progress_path(out):
    out = Path(out)
    return out.with_name(out.stem + "-episodes-in-progress.txt")


class ExportRun:
    """Reads an account into `out`. With `only`, refreshes just those sections of
    an existing export and keeps the rest as is."""

    def __init__(self, sink, profile, out, only=None):
        self.sink, self.profile = sink, profile
        self.out, self.partial = Path(out), partial_path(out)
        self.sections = [k for k in EXPORT_SECTIONS if not only or k in only]
        self.forced = bool(only)  # asked for by name: read "played" whatever it costs

    def __call__(self):
        self.c = core.Client(self.profile)
        me = whoami(self.sink, self.profile, self.c)
        self.p = core.load_json(self.partial)
        if self.p and self.p["data"]["source"]["id"] != me["id"]:
            raise UsageError(f"{self.partial} is a half-finished export of another account.",
                             f"Export to another file with -o, or delete {self.partial}.")
        if self.p and self.p.get("sections", EXPORT_SECTIONS) != self.sections:
            raise UsageError(f"{self.out} has a half-finished export of other sections "
                             f"({', '.join(self.p.get('sections', EXPORT_SECTIONS))}).",
                             "Finish that one first: run it again with the same --only.")
        if not self.p:
            self.p = {"data": self.base(me), "sections": self.sections, "cursors": {}, "playlist_index": []}
        d, cur = self.p["data"], self.p["cursors"]
        self.sink.emit({"type": "start", "op": "export", "source": d["source"]["name"], "target": str(self.out),
                        "resumed": bool(cur),
                        "sections": [{"kind": k, "done": self.count(k),
                                      "total": len(d["playlists"]) if k == "playlists" and "playlists" in d
                                      else len(self.p["played_shows"]) if k == "played" and "played_shows" in self.p
                                      else cur.get(k, {}).get("total"),
                                      "unit": {"playlists": "playlists", "played": "shows"}.get(k)}
                                     for k in self.sections]})
        for kind in self.sections:
            if kind == "playlists":
                self.export_playlists(me)
            elif kind == "played":
                self.export_played()
            else:
                self.collect(kind)

        core.write_private(self.out, d)
        self.partial.unlink(missing_ok=True)
        done = {"type": "done", "op": "export", "file": str(self.out),
                "counts": {k: len(d[k]) for k in KIND_LABELS if k in d}}
        if "episodes" in self.sections:
            done["in_progress"] = self.write_in_progress(d["episodes"])
        self.sink.emit(done)

    def base(self, me):
        """A fresh export, or with --only the existing one minus the sections being re-read."""
        existing = core.load_json(self.out) if self.sections != EXPORT_SECTIONS else None
        if existing and existing["source"]["id"] != me["id"]:
            raise UsageError(f"{self.out} was exported from another account ({existing['source']['name']}).",
                             "Refresh it with that account, or export to another file with -o.")
        if not existing:
            self.sections = EXPORT_SECTIONS  # nothing to refresh, so read everything
            return {"exported_at": datetime.now(timezone.utc).isoformat(),
                    "source": {"id": me["id"], "name": me.get("display_name")}}
        for k in self.sections:  # re-read from scratch, keeping the key's place in the file
            if k == "playlists":
                existing.pop("playlists", None)
                existing.pop("followed_playlists", None)
            else:
                existing[k] = []
        return existing

    def write_in_progress(self, episodes):
        rows = in_progress_episodes(episodes)
        path = in_progress_path(self.out)
        if hasattr(core, "write_in_progress"):
            core.write_in_progress(self.out, episodes)  # the engine's format, so both tools agree
        return {"count": len(rows), "file": str(path)}

    def count(self, kind):
        if kind in ("playlists", "played"):
            prefix = "playlist:" if kind == "playlists" else "played:"
            return sum(1 for k, c in self.p["cursors"].items() if k.startswith(prefix) and c.get("done"))
        return len(self.p["data"].get(kind, []))

    def checkpoint(self):
        store.write_atomic(self.partial, self.p)

    def pages(self, cursor_key, path, params=None, key=None):
        """Pages of items, starting where the last run stopped. The caller
        checkpoints after each page, so a page is never stored twice."""
        cur = self.p["cursors"].setdefault(cursor_key, {"next": None, "done": False})
        if cur["done"]:
            return
        page = self.c.get(cur["next"]) if cur["next"] else self.c.get(path, {"limit": getattr(core, "PAGE", 50), **(params or {})})
        while True:
            if key:
                page = page[key]
            cur.update(total=page.get("total"), next=page.get("next"), done=not page.get("next"))
            yield page["items"]
            if cur["done"]:
                return
            page = self.c.get(cur["next"])

    def collect(self, kind):
        path, to_entry, params, key, optional = READERS[kind]
        items = self.p["data"].setdefault(kind, [])
        self.sink.emit({"type": "section", "kind": kind, "status": "active", "done": len(items),
                        "total": self.p["cursors"].get(kind, {}).get("total")})
        try:
            for page in self.pages(kind, path, params, key):
                items.extend(e for e in map(to_entry, page) if e)
                self.checkpoint()
                self.sink.emit({"type": "progress", "kind": kind, "done": len(items),
                                "total": self.p["cursors"][kind]["total"]})
        except RuntimeError as e:  # a Development Mode app may be refused these
            if not optional:
                raise
            items.clear()
            self.p["cursors"][kind] = {"done": True, "total": 0}
            self.checkpoint()
            self.sink.emit({"type": "problem", "kind": kind, "message": f"{KIND_LABELS[kind]} skipped: {e}"})
            self.sink.emit({"type": "section", "kind": kind, "status": "skipped", "detail": "Spotify refused"})
            return
        self.sink.emit({"type": "section", "kind": kind, "status": "done", "done": len(items)})

    def export_playlists(self, me):
        d, index = self.p["data"], self.p["playlist_index"]
        self.sink.emit({"type": "section", "kind": "playlists", "status": "active", "done": self.count("playlists"),
                        "detail": "listing playlists"})
        for page in self.pages("playlist_index", "/me/playlists"):
            index.extend({"id": p["id"], "uri": p["uri"], "name": p["name"], "owner": p["owner"]["id"],
                          "public": p.get("public"), "collaborative": p.get("collaborative", False),
                          "description": p.get("description") or ""} for p in page)
            self.checkpoint()
        if "playlists" not in d:
            d["playlists"], d["followed_playlists"] = [], []
            for p in index:
                entry = {k: p[k] for k in ["id", "uri", "name", "owner", "public", "collaborative"]}
                if p["owner"] != me["id"]:
                    d["followed_playlists"].append(entry)
                else:
                    d["playlists"].append({**entry, "description": p["description"], "items": []})
            self.checkpoint()
        total = len(d["playlists"])
        for entry in d["playlists"]:
            self.sink.emit({"type": "progress", "kind": "playlists", "done": self.count("playlists"),
                            "total": total, "detail": entry["name"]})
            for page in self.pages(f"playlist:{entry['id']}", f"/playlists/{entry['id']}/items",
                                   {"additional_types": "track,episode"}):
                entry["items"].extend({"uri": i["item"]["uri"], "name": i["item"].get("name"),
                                       "is_local": i.get("is_local", False)} for i in page if i.get("item"))
                self.checkpoint()
        self.sink.emit({"type": "section", "kind": "playlists", "status": "done", "done": total, "total": total,
                        "detail": f"+ {len(d['followed_playlists'])} followed"})

    def export_played(self):
        """Episodes of followed shows with a resume point, read show by show. Skipped
        when that costs more than core.PLAYED_MAX_REQUESTS, unless asked for by name."""
        d = self.p["data"]
        if "played_shows" not in self.p:
            self.p["played_shows"] = [{"id": s["id"], "name": s["name"], "requests": n}
                                      for s, n in core.played_shows(self.c)]
            self.checkpoint()
        shows = self.p["played_shows"]
        cost = sum(s["requests"] for s in shows)
        if cost > core.PLAYED_MAX_REQUESTS and not self.forced:
            d["played_skipped"] = cost
            self.checkpoint()
            self.sink.emit({"type": "section", "kind": "played", "status": "skipped",
                            "detail": f"~{cost} requests; --only played reads them"})
            return
        d.pop("played_skipped", None)
        items = d.setdefault("played", [])
        self.sink.emit({"type": "section", "kind": "played", "status": "active", "done": self.count("played"),
                        "total": len(shows), "unit": "shows"})
        try:
            for show in shows:
                for page in self.pages(f"played:{show['id']}", f"/shows/{show['id']}/episodes"):
                    items.extend(p for e in page if e and (p := core.played_entry(e, show)))
                    self.checkpoint()
                self.sink.emit({"type": "progress", "kind": "played", "done": self.count("played"),
                                "total": len(shows), "detail": show["name"]})
        except RuntimeError as e:  # a Development Mode app may be refused these
            items.clear()
            self.p["cursors"] = {k: c for k, c in self.p["cursors"].items() if not k.startswith("played:")}
            self.checkpoint()
            self.sink.emit({"type": "problem", "kind": "played", "message": f"played episodes skipped: {e}"})
            self.sink.emit({"type": "section", "kind": "played", "status": "skipped", "detail": "Spotify refused"})
            return
        self.sink.emit({"type": "section", "kind": "played", "status": "done", "done": len(shows),
                        "total": len(shows), "detail": f"{len(items)} played"})
