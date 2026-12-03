# spotifly

Move a Spotify library from one account to another: liked songs, albums, artists, podcasts and
saved episodes, audiobooks, followed playlists, and your own playlists (recreated in the new
account).

![spotifly](demo/spotifly.gif)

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
