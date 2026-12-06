#!/usr/bin/env python3
"""Copy a Spotify library from one account to another via the Web API.

  spotify_migrate.py setup <client_id> [--app NAME]
  spotify_migrate.py login <profile> [--app NAME]   # e.g. old, new
  spotify_migrate.py export <profile> [-o FILE] [--plan]
  spotify_migrate.py import <profile> FILE [--dry-run] [--only KIND,...] [--limit N]
  spotify_migrate.py budget [--app NAME]

Export reads the old account into a JSON file; import replays it into the new one.
Import keeps a state file next to FILE so it can be re-run after a failure or a
quota stop without creating duplicates. Standard library only.

Development Mode apps share an undocumented request quota per developer account
(observed: roughly 1,000 requests per rolling 24 hours). Every request is logged
per app so `budget`, `export --plan` and `import --dry-run` can tell whether a
job fits before spending anything.
"""

import argparse
import base64
import hashlib
import http.server
import itertools
import json
import math
import os
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime, timezone
from pathlib import Path

API = "https://api.spotify.com/v1"
AUTH_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
REDIRECT_PORT = 8888
REDIRECT_URI = f"http://127.0.0.1:{REDIRECT_PORT}/callback"
SCOPES = " ".join([
    "user-library-read", "user-library-modify",
    "user-follow-read", "user-follow-modify",
    "playlist-read-private", "playlist-read-collaborative",
    "playlist-modify-public", "playlist-modify-private",
    "user-read-playback-position",  # resume points of saved episodes
])
CONFIG_DIR = Path.home() / ".config" / "spoti-migratio"
PAGE = 50              # max page size for library/playlist reads
LIBRARY_BATCH = 40     # PUT /me/library max URIs
PLAYLIST_BATCH = 100   # POST /playlists/{id}/items max URIs
QUOTA_GUESS = 1000     # until a QUOTA_EXCEEDED has been observed for an app
FAILED_REQUESTS_PER_KIND = 20  # stop isolating bad items after this many failures
PLAYED_MAX_REQUESTS = 200  # a full export skips "played" above this; `--only played` reads it anyway
# Import order = value order, so a quota stop leaves the least important undone.
KINDS = ["playlists", "liked", "albums", "episodes", "audiobooks", "artists", "followed_playlists", "shows"]
# Library kinds whose order is kept exactly (others are sorted, batched by 40).
EXACT_ORDER = {"liked", "episodes"}
# Export sections, in the order they are read; `export --only` refreshes a subset.
# "played" (episodes of followed shows you finished or started) is last: it is the
# costliest and nothing can import it yet, it is kept for when an API can.
SECTIONS = ["liked", "albums", "artists", "shows", "episodes", "audiobooks", "playlists", "played"]


class QuotaExceeded(Exception):
    """args[0] is Spotify's Retry-After in seconds."""


def log(msg):
    print(msg, flush=True)


def write_private(path, data):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=2)


def load_json(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except FileNotFoundError:
        return default


def app_client_id(app="default"):
    """config.json: {"client_id": <default app>, "apps": {<name>: <client_id>}}."""
    cfg = load_json(CONFIG_DIR / "config.json")
    if not cfg:
        sys.exit("Run `setup <client_id>` first.")
    apps = {**cfg.get("apps", {}), "default": cfg.get("client_id")}
    if not apps.get(app):
        sys.exit(f"Unknown app '{app}'; run `setup <client_id> --app {app}`.")
    return apps[app]


def client_id():
    return app_client_id()


# --- request budget ---

class Ledger:
    """Timestamps of every request made with one app (Client ID). Spotify counts
    the quota per developer account; one ledger per app is close enough when
    each developer account has one app."""

    def __init__(self, cid):
        self.path = CONFIG_DIR / f"requests-{cid}.log"
        self.quota_path = CONFIG_DIR / f"quota-{cid}.json"

    def record(self):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with open(self.path, "a") as f:
            f.write(f"{time.time():.0f}\n")

    def last_24h(self):
        try:
            since = time.time() - 86400
            return sum(1 for line in self.path.read_text().split() if float(line) > since)
        except FileNotFoundError:
            return 0

    def quota(self):
        """(estimated daily quota, whether it was observed rather than guessed)."""
        q = load_json(self.quota_path)
        return (q["observed"], True) if q else (QUOTA_GUESS, False)

    def quota_hit(self):
        used = self.last_24h()
        if used > 50:  # too few logged requests means the ledger missed earlier use
            write_private(self.quota_path, {"observed": used, "at": datetime.now(timezone.utc).isoformat()})

    def report(self, planned=None):
        used = self.last_24h()
        quota, observed = self.quota()
        left = max(0, quota - used)
        log(f"Budget: {used} requests in the last 24h, quota ~{quota}"
            f" ({'observed' if observed else 'guess'}), ~{left} left.")
        if planned is not None:
            if planned <= left:
                log(f"Plan: {planned} requests, fits in what's left today.")
            else:
                days = math.ceil((planned - left) / quota)
                log(f"Plan: {planned} requests, needs ~{days} more quota reset(s)"
                    " (re-run the same command after each).")


# --- auth (Authorization Code with PKCE, no client secret) ---

def token_request(data):
    req = urllib.request.Request(TOKEN_URL, data=urllib.parse.urlencode(data).encode(),
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req) as r:
        tok = json.load(r)
    tok["expires_at"] = time.time() + tok["expires_in"] - 60
    return tok


def finish_login(profile, code):
    pending = load_json(CONFIG_DIR / f"pending-{profile}.json")
    if not pending:
        sys.exit(f"No pending login for '{profile}'; run `login {profile}` again.")
    cid = pending.get("client_id") or app_client_id()
    tok = token_request({"grant_type": "authorization_code", "code": code,
                         "redirect_uri": REDIRECT_URI, "client_id": cid,
                         "code_verifier": pending["verifier"]})
    tok["client_id"] = cid
    write_private(CONFIG_DIR / "tokens" / f"{profile}.json", tok)
    (CONFIG_DIR / f"pending-{profile}.json").unlink()
    try:
        me = Client(profile).get("/me")
    except QuotaExceeded:
        return log(f"'{profile}' is logged in (account name not checked: quota used up).")
    log(f"'{profile}' is logged in as {me.get('display_name')} ({me['id']})")


def login(profile, app="default", callback_url=None, resume=False):
    """Opens the consent page and waits for the redirect. If that wait is
    interrupted, `login <profile> --callback <url>` finishes from the URL the
    browser ended up on (the verifier is kept in pending-<profile>.json)."""
    if callback_url:
        q = urllib.parse.parse_qs(urllib.parse.urlparse(callback_url).query)
        pending = load_json(CONFIG_DIR / f"pending-{profile}.json", {})
        if q.get("state", [None])[0] != pending.get("state"):
            sys.exit("That callback URL belongs to a different login attempt; run `login` again.")
        return finish_login(profile, q["code"][0])
    pending = load_json(CONFIG_DIR / f"pending-{profile}.json") if resume else None
    if pending:
        state = pending["state"]
        log("Waiting for the pending login's redirect (reload the callback tab).")
    else:
        cid = app_client_id(app)
        verifier = secrets.token_urlsafe(64)
        state = secrets.token_urlsafe(16)
        write_private(CONFIG_DIR / f"pending-{profile}.json",
                      {"verifier": verifier, "state": state, "client_id": cid})
    result = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if q.get("state", [None])[0] == state:
                result.update({k: v[0] for k, v in q.items()})
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write("Done, you can close this tab.".encode())

        def log_message(self, *a):
            pass

    # Threading server: browsers open speculative empty connections that would
    # block a single-request server forever.
    server = http.server.ThreadingHTTPServer(("127.0.0.1", REDIRECT_PORT), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    if not pending:
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        url = AUTH_URL + "?" + urllib.parse.urlencode({
            "client_id": cid, "response_type": "code", "redirect_uri": REDIRECT_URI,
            "scope": SCOPES, "state": state, "code_challenge_method": "S256",
            "code_challenge": challenge, "show_dialog": "true",
        })
        log(f"Log in as the account for '{profile}' (use 'Not you?' to switch):\n{url}")
        if not os.environ.get("NO_BROWSER"):
            webbrowser.open(url)
    while "code" not in result and "error" not in result:
        time.sleep(0.2)
    server.shutdown()
    server.server_close()
    if "error" in result:
        sys.exit(f"Authorization failed: {result['error']}")
    finish_login(profile, result["code"])


# --- API client ---

class Client:
    def __init__(self, profile):
        self.path = CONFIG_DIR / "tokens" / f"{profile}.json"
        self.tok = load_json(self.path)
        if not self.tok:
            sys.exit(f"Run `login {profile}` first.")
        self.client_id = self.tok.get("client_id") or app_client_id()
        self.ledger = Ledger(self.client_id)

    def access_token(self):
        if time.time() > self.tok["expires_at"]:
            new = token_request({"grant_type": "refresh_token", "client_id": self.client_id,
                                 "refresh_token": self.tok["refresh_token"]})
            new.setdefault("refresh_token", self.tok["refresh_token"])
            new["client_id"] = self.client_id
            self.tok = new
            write_private(self.path, new)
        return self.tok["access_token"]

    def request(self, method, path, params=None, body=None):
        url = path if path.startswith("http") else API + path
        if params:
            url += "?" + urllib.parse.urlencode(params, safe=":,")
        for attempt in range(8):
            data = json.dumps(body).encode() if body is not None else None
            req = urllib.request.Request(url, data=data, method=method, headers={
                "Authorization": f"Bearer {self.access_token()}",
                "Content-Type": "application/json"})
            self.ledger.record()
            try:
                with urllib.request.urlopen(req) as r:
                    raw = r.read()
                    return json.loads(raw) if raw.strip() else None
            except urllib.error.HTTPError as e:
                text = e.read().decode(errors="replace")
                if e.code == 429:
                    if "QUOTA_EXCEEDED" in text:
                        self.ledger.quota_hit()
                        raise QuotaExceeded(int(e.headers.get("Retry-After", "1800")))
                    wait = int(e.headers.get("Retry-After", "5"))
                    log(f"  rate limited, waiting {wait}s")
                    time.sleep(wait + 1)
                elif e.code == 401 and attempt == 0:
                    self.tok["expires_at"] = 0
                elif e.code >= 500:
                    time.sleep(2 ** attempt)
                else:
                    raise RuntimeError(f"{method} {url} -> {e.code}: {text}") from None
        raise RuntimeError(f"{method} {url} kept failing")

    def get(self, path, params=None):
        return self.request("GET", path, params)

    def paged(self, path, params=None, key=None):
        page = self.get(path, {"limit": PAGE, **(params or {})})
        while page:
            if key:
                page = page[key]
            yield from page["items"]
            page = self.get(page["next"]) if page.get("next") else None

    def total(self, path, params=None, key=None):
        page = self.get(path, {"limit": 1, **(params or {})})
        return (page[key] if key else page)["total"]


# --- export ---

def pages(n):
    return max(1, math.ceil(n / PAGE))


def artists_of(obj):
    return ", ".join(a["name"] for a in obj.get("artists", []))


def write_in_progress(out, episodes):
    """Spotify has no API to set an episode's position or played mark, so list
    the half-listened saved episodes for resuming them by hand."""
    rows = []
    for e in episodes:
        rp = e.get("resume_point") or {}
        if rp.get("resume_position_ms") and not rp.get("fully_played"):
            pos, dur = rp["resume_position_ms"] // 1000, (e.get("duration_ms") or 0) // 1000
            rows.append(f"{pos // 3600}:{pos // 60 % 60:02}:{pos % 60:02} of "
                        f"{dur // 3600}:{dur // 60 % 60:02}:{dur % 60:02}  {e['show']} — {e['name']}"
                        f"  https://open.spotify.com/episode/{e['uri'].rsplit(':', 1)[-1]}")
    path = Path(out).with_name(Path(out).stem + "-episodes-in-progress.txt")
    path.write_text("\n".join(rows) + "\n" if rows else "")
    log(f"  half-listened episodes: {len(rows)} (listed in {path})")


def played_shows(c):
    """Followed shows, each with the requests reading all its episodes takes."""
    return [(i["show"], pages(i["show"].get("total_episodes") or 0)) for i in c.paged("/me/shows")]


def played_entry(e, show):
    """An episode with a resume point (finished or started), or None. Spotify has
    no API to mark episodes played, so these are only kept for when it does."""
    rp = e.get("resume_point") or {}
    if not e.get("uri") or not (rp.get("fully_played") or rp.get("resume_position_ms")):
        return None
    return {"uri": e["uri"], "name": e["name"], "show": show["name"], "release_date": e.get("release_date"),
            "duration_ms": e.get("duration_ms"), "resume_point": rp}


def export_played(c, data, profile, forced):
    shows = played_shows(c)
    cost = sum(n for _, n in shows)
    if cost > PLAYED_MAX_REQUESTS and not forced:
        data["played_skipped"] = cost
        return log(f"  played episodes: skipped, {len(shows)} shows' episodes take ~{cost} requests"
                   f" (over {PLAYED_MAX_REQUESTS}); `export {profile} --only played` reads them anyway")
    data.pop("played_skipped", None)
    data["played"] = [p for show, _ in shows
                      for e in c.paged(f"/shows/{show['id']}/episodes") if e and (p := played_entry(e, show))]
    log(f"  played episodes: {len(data['played'])} in {len(shows)} followed shows")


def plan_export(profile):
    """Estimates the export's cost from totals (about 5 requests + 1 per 50 playlists)."""
    c = Client(profile)
    rows = [("liked songs", c.total("/me/tracks")), ("saved albums", c.total("/me/albums")),
            ("followed artists", c.total("/me/following", {"type": "artist"}, key="artists"))]
    for name, path in [("saved shows", "/me/shows"), ("saved episodes", "/me/episodes"),
                       ("saved audiobooks", "/me/audiobooks")]:
        try:
            rows.append((name, c.total(path)))
        except RuntimeError:
            rows.append((name, 0))
    me = c.get("/me")
    playlists = list(c.paged("/me/playlists"))
    own = [p for p in playlists if p["owner"]["id"] == me["id"]]
    cost = 1 + sum(pages(n) for _, n in rows) + pages(len(playlists)) + sum(pages(p["items"]["total"]) for p in own)
    for name, n in rows:
        log(f"  {name}: {n}")
    log(f"  own playlists: {len(own)} ({sum(p['items']['total'] for p in own)} items),"
        f" followed playlists: {len(playlists) - len(own)}")
    try:
        played = 1 + sum(n for _, n in played_shows(c))
    except RuntimeError:
        played = 0
    if played > PLAYED_MAX_REQUESTS:
        log(f"  played episodes: ~{played} requests, skipped (over {PLAYED_MAX_REQUESTS}; `--only played` reads them)")
    else:
        log(f"  played episodes: ~{played} requests")
        cost += played
    c.ledger.report(planned=cost)


def export(profile, out, only=None):
    """Reads the account into `out`. With `only`, refreshes just those sections
    of an existing export and keeps the rest (and the import progress) as is."""
    c = Client(profile)
    me = c.get("/me")
    out = Path(out or f"exports/{profile}.json")
    data = load_json(out) if only and out.exists() else None
    if data and data["source"]["id"] != me["id"]:
        sys.exit(f"{out} was exported from another account ({data['source']['name']}).")
    data = data or {"exported_at": datetime.now(timezone.utc).isoformat(),
                    "source": {"id": me["id"], "name": me.get("display_name")}}
    sections = only or SECTIONS
    log(f"Exporting {me.get('display_name')} ({me['id']}): {', '.join(sections)}")

    def optional(name, read):  # sections a Development Mode app may be refused
        try:
            return read()
        except RuntimeError as e:
            log(f"  {name}: skipped ({e})")
            return []

    if "liked" in sections:
        data["liked"] = [{"uri": i["track"]["uri"], "name": i["track"]["name"],
                          "artists": artists_of(i["track"]), "added_at": i["added_at"],
                          "is_local": i["track"].get("is_local", False)}
                         for i in c.paged("/me/tracks") if (i.get("track") or {}).get("uri")]
        log(f"  liked songs: {len(data['liked'])}")
    if "albums" in sections:
        data["albums"] = [{"uri": i["album"]["uri"], "name": i["album"]["name"],
                           "artists": artists_of(i["album"]), "added_at": i["added_at"]}
                          for i in c.paged("/me/albums")]
        log(f"  saved albums: {len(data['albums'])}")
    if "artists" in sections:
        data["artists"] = [{"uri": a["uri"], "name": a["name"]}
                           for a in c.paged("/me/following", {"type": "artist"}, key="artists")]
        log(f"  followed artists: {len(data['artists'])}")
    if "shows" in sections:
        data["shows"] = optional("saved shows", lambda: [
            {"uri": i["show"]["uri"], "name": i["show"]["name"], "added_at": i["added_at"]}
            for i in c.paged("/me/shows")])
        log(f"  saved shows: {len(data['shows'])}")
    if "episodes" in sections:
        data["episodes"] = optional("saved episodes", lambda: [
            {"uri": e["uri"], "name": e["name"], "show": (e.get("show") or {}).get("name"),
             "added_at": i["added_at"], "duration_ms": e.get("duration_ms"),
             "resume_point": e.get("resume_point")}
            for i in c.paged("/me/episodes") if (e := i.get("episode")) and e.get("uri")])  # gone ones have no URI
        log(f"  saved episodes: {len(data['episodes'])}")
        write_in_progress(out, data["episodes"])
    if "audiobooks" in sections:
        data["audiobooks"] = optional("saved audiobooks", lambda: [
            {"uri": b["uri"], "name": b["name"], "added_at": i.get("added_at")}
            for i in c.paged("/me/audiobooks") if (b := i.get("audiobook", i)) and b.get("uri")])
        log(f"  saved audiobooks: {len(data['audiobooks'])}")

    if "playlists" in sections:
        data["playlists"], data["followed_playlists"] = [], []
        for p in c.paged("/me/playlists"):
            entry = {"id": p["id"], "uri": p["uri"], "name": p["name"],
                     "owner": p["owner"]["id"], "public": p.get("public"),
                     "collaborative": p.get("collaborative", False)}
            if p["owner"]["id"] != me["id"]:
                data["followed_playlists"].append(entry)
                continue
            entry["description"] = p.get("description") or ""
            entry["items"] = [{"uri": i["item"]["uri"], "name": i["item"].get("name"),
                               "is_local": i.get("is_local", False)}
                              for i in c.paged(f"/playlists/{p['id']}/items",
                                               {"additional_types": "track,episode"})
                              if (i.get("item") or {}).get("uri")]
            data["playlists"].append(entry)
            log(f"  playlist '{p['name']}': {len(entry['items'])} items")
        log(f"  own playlists: {len(data['playlists'])}, followed playlists: {len(data['followed_playlists'])}")
    if "played" in sections:
        write_private(out, data)  # the rest is kept if the quota runs out in here
        try:
            optional("played episodes", lambda: export_played(c, data, profile, forced=bool(only)))
        except QuotaExceeded as e:
            log(f"  played episodes: quota exceeded; the rest is in {out}."
                f" Run `export {profile} --only played` in {e.args[0]}s.")

    write_private(out, data)
    log(f"Wrote {out}")
    c.ledger.report()


# --- import ---

def chunks(seq, n):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


class Importer:
    def __init__(self, profile, file, dry_run, limit):
        self.c = Client(profile)
        self.data = load_json(file)
        self.state_path = Path(file).with_suffix(f".state-{profile}.json")
        self.state = load_json(self.state_path, {"playlists": {}, "saved": {}})
        self.dry_run, self.limit = dry_run, limit
        self.problems = []
        self.quota_hit = 0
        me = self.c.get("/me")
        if me["id"] == self.data["source"]["id"]:
            sys.exit(f"'{profile}' is the source account ({me['id']}); log in with the new one.")
        log(f"Importing {self.data['source']['name']} -> {me.get('display_name')} ({me['id']})"
            + (" [dry run]" if dry_run else ""))

    def save(self):
        if not self.dry_run:
            write_private(self.state_path, self.state)

    def take(self, items):
        return items[:self.limit] if self.limit else items

    # What each kind still has to do, as lists of request batches.

    def library_items(self, kind):
        # Older exports lack some kinds, and may hold items Spotify no longer has (no URI).
        items = [i for i in self.data.get(kind, []) if i.get("uri") and not i.get("is_local")]
        if items and "added_at" in items[0]:  # audiobooks may come without one
            items = sorted(items, key=lambda i: i["added_at"] or "")
        return self.take(items)

    def library_batches(self, kind):
        """Items saved in one request (or within the same second) share a timestamp
        and Spotify orders ties its own way. EXACT_ORDER kinds therefore batch only
        items that already shared a timestamp in the source (e.g. an album liked at
        once), which keeps their order exact at a fraction of one-per-request."""
        todo = self.library_items(kind)[self.state["saved"].get(kind, 0):]
        if kind in EXACT_ORDER:
            return [b for _, g in itertools.groupby(todo, key=lambda i: i["added_at"])
                    for b in chunks(list(g), LIBRARY_BATCH)]
        return list(chunks(todo, LIBRARY_BATCH))

    def playlist_items(self, p):
        return [i for i in p["items"]
                if i.get("uri") and not i["is_local"] and not i["uri"].startswith("spotify:local:")]

    def playlist_cost(self, p):
        st = self.state["playlists"].get(p["id"], {})
        left = len(self.playlist_items(p)) - st.get("added", 0)
        return (0 if "new_id" in st else 1) + math.ceil(max(0, left) / PLAYLIST_BATCH)

    def plan(self, only):
        log("Plan (requests still needed):")
        total = 0
        for kind in KINDS:
            if kind not in only:
                continue
            if kind == "playlists":
                cost = sum(self.playlist_cost(p) for p in self.take(self.data["playlists"]))
            else:
                cost = len(self.library_batches(kind))
            total += cost
            log(f"  {kind:<20}{cost:>6}")
        self.c.ledger.report(planned=total)

    # Doing it.

    def put_library(self, kind, batch, failures):
        """Saves a batch; on failure splits it in halves to isolate bad items,
        giving up on the kind after FAILED_REQUESTS_PER_KIND failed requests."""
        if failures[0] >= FAILED_REQUESTS_PER_KIND:
            self.problems.extend(f"{kind}: {i['name']} ({i['uri']}): not tried, too many failures" for i in batch)
            return
        try:
            self.c.request("PUT", "/me/library", {"uris": ",".join(i["uri"] for i in batch)})
        except RuntimeError as e:
            failures[0] += 1
            if len(batch) == 1:
                self.problems.append(f"{kind}: {batch[0]['name']} ({batch[0]['uri']}): {e}")
            else:
                half = len(batch) // 2
                self.put_library(kind, batch[:half], failures)
                self.put_library(kind, batch[half:], failures)

    def save_to_library(self, kind):
        """PUT /me/library in batches; state['saved'][kind] counts items done, in order."""
        total = len(self.library_items(kind))
        done = self.state["saved"].get(kind, 0)
        batches = self.library_batches(kind)
        gone = sum(1 for i in self.data.get(kind, []) if not i.get("uri"))
        log(f"{kind}: {total} total, {done} done, {total - done} to save in {len(batches)} requests"
            + (f" ({gone} no longer on Spotify, skipped)" if gone else ""))
        if self.dry_run or not batches:
            return
        failures, last = [0], 0.0
        for batch in batches:
            if kind in EXACT_ORDER:  # keep consecutive groups in distinct seconds
                time.sleep(max(0.0, last + 1.1 - time.time()))
                last = time.time()
            self.put_library(kind, batch, failures)
            prev, done = done, done + len(batch)
            self.state["saved"][kind] = done
            self.save()
            if done // 200 != prev // 200 or done == total:
                log(f"  {done}/{total}")

    def copy_playlists(self):
        playlists = self.take(self.data["playlists"])
        log(f"playlists: {len(playlists)} to copy")
        for p in playlists:
            st = self.state["playlists"].get(p["id"], {})
            items = self.playlist_items(p)
            if st.get("added", -1) >= len(items):
                continue
            for i in p["items"]:
                if i not in items:
                    self.problems.append(f"playlist '{p['name']}': local file skipped: {i['name']}")
            log(f"  '{p['name']}': {len(items)} items, {st.get('added', 0)} done")
            if self.dry_run:
                continue
            if "new_id" not in st:
                new = self.c.request("POST", "/me/playlists", body={
                    "name": p["name"], "description": p["description"],
                    "public": bool(p["public"]) and not p["collaborative"],
                    "collaborative": p["collaborative"]})
                st = {"new_id": new["id"], "added": 0}
                self.state["playlists"][p["id"]] = st
                self.save()
            for batch in chunks(items[st["added"]:], PLAYLIST_BATCH):
                self.c.request("POST", f"/playlists/{st['new_id']}/items",
                               body={"uris": [i["uri"] for i in batch]})
                st["added"] += len(batch)
                self.save()

    def run(self, only):
        self.plan(only)
        try:
            for kind in KINDS:
                if kind not in only:
                    continue
                if kind == "playlists":
                    self.copy_playlists()
                else:
                    self.save_to_library(kind)
        except QuotaExceeded as e:
            log(f"Spotify quota exceeded, resets in {e.args[0]}s. Progress is saved; re-run the same command then.")
            self.quota_hit = e.args[0]
        finally:
            if self.problems:
                log(f"\n{len(self.problems)} problems:")
                for p in self.problems:
                    log(f"  - {p}")
            if not self.dry_run:
                self.c.ledger.report()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    st = sub.add_parser("setup")
    st.add_argument("client_id")
    st.add_argument("--app", default="default", help="name for this app, if you use more than one")
    lg = sub.add_parser("login")
    lg.add_argument("profile")
    lg.add_argument("--app", default="default")
    lg.add_argument("--callback", help="finish an interrupted login from the redirect URL")
    lg.add_argument("--resume", action="store_true", help="wait again for the pending login's redirect")
    ex = sub.add_parser("export")
    ex.add_argument("profile")
    ex.add_argument("-o", "--out")
    ex.add_argument("--plan", action="store_true", help="only estimate the export's request cost")
    ex.add_argument("--only", help=f"refresh only these sections of an existing export: {','.join(SECTIONS)}")
    im = sub.add_parser("import")
    im.add_argument("profile")
    im.add_argument("file")
    im.add_argument("--dry-run", action="store_true", help="show the plan and budget, change nothing")
    im.add_argument("--only", default=",".join(KINDS), help=f"comma-separated subset of {','.join(KINDS)}")
    im.add_argument("--limit", type=int, help="only the first N of each kind (for testing)")
    bd = sub.add_parser("budget", help="requests used in the last 24h vs the quota")
    bd.add_argument("--app", default="default")
    a = ap.parse_args()

    if a.cmd == "setup":
        cfg = load_json(CONFIG_DIR / "config.json", {})
        if a.app == "default":
            cfg["client_id"] = a.client_id
        else:
            cfg.setdefault("apps", {})[a.app] = a.client_id
        write_private(CONFIG_DIR / "config.json", cfg)
        log(f"Saved app '{a.app}'. Redirect URI to register in the dashboard: {REDIRECT_URI}")
    elif a.cmd == "login":
        login(a.profile, a.app, a.callback, a.resume)
    elif a.cmd == "budget":
        Ledger(app_client_id(a.app)).report()
    elif a.cmd == "export":
        try:
            only = a.only.split(",") if a.only else None
            if only and (bad := set(only) - set(SECTIONS)):
                sys.exit(f"unknown sections: {bad}")
            plan_export(a.profile) if a.plan else export(a.profile, a.out, only)
        except QuotaExceeded as e:
            sys.exit(f"Spotify quota exceeded, resets in {e.args[0]}s; export again then.")
    elif a.cmd == "import":
        only = set(a.only.split(","))
        if bad := only - set(KINDS):
            sys.exit(f"unknown kinds: {bad}")
        retry_file = CONFIG_DIR / "retry-after"
        retry_file.unlink(missing_ok=True)
        try:
            importer = Importer(a.profile, a.file, a.dry_run, a.limit)
            importer.run(only)
            wait = importer.quota_hit
        except QuotaExceeded as e:
            log(f"Spotify quota exceeded, resets in {e.args[0]}s. Re-run the same command then.")
            wait = e.args[0]
        if wait:
            retry_file.write_text(str(wait))
            sys.exit(2)  # lets a wrapper loop sleep `cat retry-after` seconds and retry


if __name__ == "__main__":
    main()
