#!/usr/bin/env python3
"""Builds a throwaway HOME with two made-up logged-in accounts, so `spotifly` can be
recorded without real data. Pair it with demo/fake_engine.py, which plays Spotify.

  python3 demo/fake_home.py DIR   # then: HOME=DIR SPOTIFLY_CORE=demo/fake_engine.py spotifly ...
"""

import json
import random
import sys
import time
from pathlib import Path

root = Path(sys.argv[1]).resolve()
config = root / ".config" / "spoti-migratio"
rng = random.Random(7)


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) if not isinstance(data, str) else data)


client_id = "0" * 32
write(config / "config.json", {"client_id": client_id})
for profile in ("old", "new"):
    write(config / "tokens" / f"{profile}.json", {"access_token": "demo", "refresh_token": "demo",
                                                  "expires_at": 0, "client_id": client_id})
write(config / "spotifly" / "accounts.json", {"old": {"id": "demo-old", "name": "Alex"},
                                              "new": {"id": "demo-new", "name": "Alex Rivera"}})
now = time.time()
write(config / f"requests-{client_id}.log", "".join(f"{now - rng.uniform(0, 80000):.0f}\n" for _ in range(64)))
