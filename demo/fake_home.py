#!/usr/bin/env python3
"""Builds a throwaway HOME with made-up accounts, an export and an import
halfway through, so `spotifly` can be recorded without real data.

  python3 demo/fake_home.py DIR   # then: HOME=DIR SPOTIFLY_EXPORTS=DIR/exports spotifly
"""

import json
import random
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

root = Path(sys.argv[1]).resolve()
config = root / ".config" / "spoti-migratio"
exports = root / "exports"
rng = random.Random(7)


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) if not isinstance(data, str) else data)


def uri(kind):
    return f"spotify:{kind}:" + "".join(rng.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(22))


def items(kind, n, **extra):
    return [{"uri": uri(kind), "name": f"{kind} {i}", "added_at": "2026-01-01T00:00:00Z", **extra} for i in range(n)]


client_id = "0" * 32
write(config / "config.json", {"client_id": client_id})
for profile in ("old", "new"):
    write(config / "tokens" / f"{profile}.json", {"access_token": "demo", "refresh_token": "demo",
                                                  "expires_at": 0, "client_id": client_id})
write(config / "spotifly" / "accounts.json", {"old": {"id": "demo-old", "name": "Alex"},
                                              "new": {"id": "demo-new", "name": "Alex Rivera"}})
now = time.time()
write(config / f"requests-{client_id}.log", "".join(f"{now - rng.uniform(0, 80000):.0f}\n" for _ in range(412)))

playlists = [{"id": uri("playlist").split(":")[2], "name": name, "owner": "demo-old", "public": True,
              "collaborative": False, "description": "", "items": items("track", n, is_local=False)}
             for name, n in (("Sunday morning", 86), ("Road trip", 214), ("Discover Weekly Archive", 1240))]
export = {
    "exported_at": (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat(),
    "source": {"id": "demo-old", "name": "Alex"},
    "liked": items("track", 2140, artists="", is_local=False),
    "albums": items("album", 212, artists=""),
    "artists": items("artist", 96),
    "shows": items("show", 14),
    "episodes": items("episode", 31, show="", duration_ms=0, resume_point=None),
    "audiobooks": items("audiobook", 3),
    "playlists": playlists,
    "followed_playlists": items("playlist", 22),
    "played": [],
}
write(exports / "old.json", export)
write(exports / "old.state-new.json", {
    "playlists": {p["id"]: {"new_id": uri("playlist").split(":")[2], "added": len(p["items"])} for p in playlists[:2]},
    "saved": {"followed_playlists": 22, "albums": 212, "shows": 14, "artists": 96, "liked": 640},
})
