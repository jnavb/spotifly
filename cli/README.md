# spotifly

Transfer a Spotify library (liked songs, playlists, albums, artists, podcasts and saved
episodes, audiobooks) from one account to another. Full guide:
[github.com/jnavb/spotifly](https://github.com/jnavb/spotifly).

```sh
spotifly                                   # status: accounts, exports, imports, quota, next step
spotifly export old                        # library of 'old' → exports/old.json
spotifly import exports/old.json --to new  # replay it into 'new'
spotifly export old --only episodes,audiobooks   # add sections to an existing export
```

`old` and `new` are names you pick. The first run sets up the Spotify developer app (it opens
the dashboard, copies the redirect URI, and reminds you to add both accounts under User
Management) and logs each account in through the browser.

## Podcasts and audiobooks

Saved episodes are imported in their original order, like liked songs. Spotify's API can't set
where you are in an episode, so the export lists half-listened ones (time, show, link) in
`<export>-episodes-in-progress.txt` for resuming by hand. Reading those positions needs a
permission older logins lack; spotifly notices and offers to log in again.

The export also keeps which episodes of your followed shows you finished or started (section
`played`), for the day Spotify's API can mark episodes played; nothing imports it yet. Reading
it costs one request per 50 episodes of each show, so a full export skips it when that's over
200 requests; `spotifly export old --only played` reads it anyway.

`--only` re-reads just some sections of an existing export. Sections an import is partway
through are refused (their positions would shift); new ones are always safe to add.

## Install

```sh
uv tool install -e cli      # from the repo root; puts `spotifly` on PATH
```

## Quota

Spotify apps in development mode get roughly 1,000 requests a day, so a big library can take
several days. spotifly is built for that:

- Progress is saved after every batch (import) and every page (export). Ctrl-C is always safe;
  the same command continues where it stopped and never adds anything twice.
- When the quota runs out it waits for the reset Spotify announces and carries on
  (`--wait`, the default), keeping the Mac awake. `--no-wait` exits with code 75 instead.
- A known pause is remembered, so re-running early doesn't spend a request to find out.
- The header shows requests used in the last 24h and how many quota resets the rest needs.

## Agents and scripts

When stdout isn't a terminal, or with `--json`, spotifly prints one JSON event per line and
never prompts. Bare `spotifly --json` prints the status as one JSON document.

| exit | meaning |
|---|---|
| 0 | done |
| 75 | paused on Spotify's quota; run the same command later (`paused.until` says when) |
| 77 | setup or login needed (`setup_required` / `auth_required` events carry the URLs) |
| 2 | bad usage (`error.hint` says what to change) |
| 1 | other error |

Events: `start`, `section`, `progress`, `budget`, `problem`, `throttled`, `paused`, `resumed`,
`auth_required`, `setup_required`, `logged_in`, `done`, `error`, `log` (the engine's own output).

## How it fits with `spotify_migrate.py`

`spotify_migrate.py` (repo root) is the engine. spotifly loads it at runtime
(`SPOTIFLY_CORE` to point elsewhere) and shares its config, logins, export format and
import state, so both tools can continue each other's work.

- **import** runs the engine's `Importer` unchanged, hooking only its save and section
  methods to report progress.
- **export** writes the engine's file format, but through its own loop so it can checkpoint
  into `<name>.partial.json` and resume.
- spotifly refuses to import a file the script is importing at the same moment, and takes a
  lock so two spotifly runs can't either.
