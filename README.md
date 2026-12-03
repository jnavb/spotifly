# spotifly

Move a Spotify library from one account to another: liked songs, albums, artists, podcasts and
saved episodes, audiobooks, followed playlists, and your own playlists (recreated in the new
account).

![spotifly](demo/spotifly.gif)

## Let an agent do it

Paste this into an agent that can run commands and drive your browser (for example Claude Code
with Claude in Chrome, or OpenAI Codex), while you're logged in to Spotify there:

```text
Move my Spotify library from my old account to my new one with spotifly
(https://github.com/jnavb/spotifly).

1. Install uv if it's missing (https://docs.astral.sh/uv/), make sure Python 3.11+ is available,
   then clone the repo and run `uv tool install -e cli` in it.
2. In my browser, create a Spotify developer app at https://developer.spotify.com/dashboard:
   any name and description, "Web API" ticked, redirect URI http://127.0.0.1:8888/callback.
   Under User Management, add the emails of both accounts (ask me for them). Copy the Client ID.
3. Run `spotifly export old --json --no-wait --client-id <id>`. When it prints an `auth_required` event,
   open its `url` in my browser and log in as my OLD account (ask me to log in if needed).
4. Run `spotifly import exports/old.json --to new --json --no-wait`, logging in as my NEW account the same way.
   Log out of the old account first so the login doesn't pick it.
5. Exit code 75 means Spotify's daily quota ran out: tell me when it resets (`paused.until`)
   and run the same command again then. Bare `spotifly --json` shows progress at any time.
```

## Install

Needs Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```sh
git clone https://github.com/jnavb/spotifly && cd spotifly
uv tool install -e cli      # puts `spotifly` on PATH
```

## Use

```sh
spotifly                                   # status and the next command to run
spotifly export old                        # library of 'old' → exports/old.json
spotifly import exports/old.json --to new  # replay it into 'new'
```

`old` and `new` are names you pick for the two accounts. Each logs in through the browser the
first time.

## Your own Spotify app

Spotify only lets apps you register talk to its Web API, so you need a (free) developer app.
The first `spotifly export` walks you through it:

1. Create an app at [developer.spotify.com/dashboard](https://developer.spotify.com/dashboard),
   with **Web API** ticked.
2. Add the redirect URI `http://127.0.0.1:8888/callback`.
3. Under **User Management**, add the email of both Spotify accounts (apps in development mode
   only work for users listed there).
4. Paste the app's Client ID when spotifly asks.

No client secret is needed (the login uses PKCE). The Client ID and logins are kept in
`~/.config/spoti-migratio/`; exports go to `exports/`, which git ignores.

## How long it takes

Apps in development mode get roughly 1,000 requests a day, and liked songs and saved episodes
are mostly saved one per request so they keep their exact order. A big library can take a few days. Ctrl-C is always safe: running
the same command continues where it stopped and never adds anything twice. When the quota runs
out, spotifly waits for the reset and carries on.

See [cli/README.md](cli/README.md) for everything else: podcasts, `--only`, quota handling, and
the JSON mode for scripts and agents.

## Without installing

`spotify_migrate.py` is the engine spotifly runs on, and works on its own with only the
standard library:

```sh
./spotify_migrate.py setup <client_id>
./spotify_migrate.py login old && ./spotify_migrate.py login new
./spotify_migrate.py export old
./spotify_migrate.py import new exports/old.json
```

## License

[MIT](LICENSE)
