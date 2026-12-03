"""The real spotify_migrate.py with a made-up Spotify behind it, for recording the demo.

  SPOTIFLY_CORE=demo/fake_engine.py spotifly export old

Only Client changes: it answers from a generated library instead of the Web API,
and the engine's pauses run faster, so export and import play out in seconds.
"""

import random
import time as _time
import urllib.parse
from pathlib import Path

_engine = Path(__file__).resolve().parents[1] / "spotify_migrate.py"
exec(compile(_engine.read_text(), str(_engine), "exec"))


class _FastTime:
    """The engine's time module, with sleeps (exact-order pacing) cut short."""

    def __getattr__(self, name):
        return getattr(_time, name)

    def sleep(self, seconds):
        _time.sleep(seconds / 25)


time = _FastTime()
LATENCY = 0.03
rng = random.Random(7)


def _id():
    return "".join(rng.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(22))


def _stamps(n, groups):
    """n added_at values, newest first, in runs (an album liked at once shares one)."""
    out, t = [], 1_764_000_000
    while len(out) < n:
        t -= rng.randint(3_600, 400_000)
        out += [_time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime(t))] * min(n - len(out), rng.randint(1, groups))
    return out


ARTISTS = ["Khruangbin", "Little Simz", "Rosalía", "Bonobo", "Phoebe Bridgers", "Kendrick Lamar", "Floating Points",
           "Nils Frahm", "Sault", "Fred again..", "Caribou", "Arooj Aftab", "Four Tet", "Mitski", "Tame Impala"]
PLAYLISTS = [("Sunday morning", 86), ("Road trip", 214), ("Deep focus", 132), ("Running", 61),
             ("Discover Weekly archive", 412), ("Songs to cook to", 47)]
SHOWS = ["Song Exploder", "Radiolab", "99% Invisible", "Hard Fork", "The Daily", "Reply All", "Lex Fridman",
         "Darknet Diaries", "Acquired", "This American Life", "Huberman Lab", "Dithering"]
BOOKS = ["Project Hail Mary", "Educated", "The Midnight Library"]


def _artist():
    return [{"name": rng.choice(ARTISTS)}]


LIBRARY = {
    "/me/tracks": [{"added_at": a, "track": {"uri": f"spotify:track:{_id()}", "name": f"Track {i}",
                                             "artists": _artist(), "is_local": False}}
                   for i, a in enumerate(_stamps(1_240, 60))],
    "/me/albums": [{"added_at": a, "album": {"uri": f"spotify:album:{_id()}", "name": f"Album {i}", "artists": _artist()}}
                   for i, a in enumerate(_stamps(86, 1))],
    "/me/following": [{"uri": f"spotify:artist:{_id()}", "name": f"Artist {i}"} for i in range(64)],
    "/me/shows": [{"added_at": a, "show": {"id": (sid := _id()), "uri": f"spotify:show:{sid}", "name": name,
                                           "total_episodes": rng.randint(20, 90)}}
                  for name, a in zip(SHOWS, _stamps(len(SHOWS), 1))],
    "/me/episodes": [{"added_at": a, "episode": {
        "uri": f"spotify:episode:{_id()}", "name": f"Episode {i}", "show": {"name": rng.choice(SHOWS)},
        "duration_ms": 3_000_000, "resume_point": {"fully_played": False,
                                                   "resume_position_ms": rng.choice([0, 0, 0, 1_200_000])}}}
                     for i, a in enumerate(_stamps(38, 1))],
    "/me/audiobooks": [{"added_at": a, "audiobook": {"uri": f"spotify:audiobook:{_id()}", "name": name}}
                       for name, a in zip(BOOKS, _stamps(len(BOOKS), 1))],
    "/me/playlists": [{"id": (pid := _id()), "uri": f"spotify:playlist:{pid}", "name": name,
                       "owner": {"id": "demo-old"}, "public": True, "collaborative": False, "description": "",
                       "_size": n} for name, n in PLAYLISTS]
                     + [{"id": (pid := _id()), "uri": f"spotify:playlist:{pid}", "name": f"Followed {i}",
                         "owner": {"id": "spotify"}, "public": True, "collaborative": False, "description": ""}
                        for i in range(9)],
}
NAMES = {"old": "Alex", "new": "Alex Rivera"}


def _items(path):
    if path in LIBRARY:
        return LIBRARY[path]
    if path.startswith("/playlists/"):
        size = next(p["_size"] for p in LIBRARY["/me/playlists"] if p["id"] == path.split("/")[2])
        return [{"item": {"uri": f"spotify:track:{_id()}", "name": f"Track {i}"}, "is_local": False} for i in range(size)]
    if path.startswith("/shows/"):
        return [{"uri": f"spotify:episode:{_id()}", "name": f"Episode {i}", "release_date": "2026-01-01",
                 "duration_ms": 3_000_000, "resume_point": {"fully_played": rng.random() < 0.3, "resume_position_ms": 0}}
                for i in range(40)]
    raise RuntimeError(f"GET {path} -> 404")


class Client(Client):  # noqa: F811 - replaces the engine's
    def __init__(self, profile):
        self.profile = profile
        self.client_id = app_client_id()
        self.ledger = Ledger(self.client_id)

    def request(self, method, path, params=None, body=None):
        self.ledger.record()
        _time.sleep(LATENCY)
        url = urllib.parse.urlsplit(path)
        path = url.path.removeprefix("/v1")
        params = {**dict(urllib.parse.parse_qsl(url.query)), **(params or {})}
        if method == "POST" and path == "/me/playlists":
            return {"id": _id()}
        if method != "GET":
            return None
        if path == "/me":
            return {"id": f"demo-{self.profile}", "display_name": NAMES.get(self.profile, self.profile)}
        items = _items(path)
        offset, limit = int(params.get("offset", 0)), int(params.get("limit", PAGE))
        nxt = offset + limit < len(items)
        page = {"items": items[offset:offset + limit], "total": len(items),
                "next": f"{API}{path}?" + urllib.parse.urlencode({**params, "offset": offset + limit}) if nxt else None}
        return {"artists": page} if path == "/me/following" else page
