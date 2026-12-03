"""spotifly: export a Spotify library from one account and import it into another."""

import json
import re
import shlex
import urllib.error
import sys
from pathlib import Path
from typing import Optional

import typer
from rich.padding import Padding

from . import __version__, store, ui
from .auth import AuthRequired, ensure_client_id, ensure_login
from .core import core
from .runner import (EXIT_AUTH, EXIT_ERROR, EXIT_OK, EXIT_PAUSED, EXIT_USAGE, EXPORT_SECTIONS, ExportRun, ImportRun,
                     UsageError, partial_path, run_resumable)
from .status import EXPORTS, collect, export_files, render

AGENTS = """

[bold]Agents & scripts[/]  When stdout isn't a terminal (or with [bold]--json[/]), spotifly prints one JSON
event per line and never prompts. Events: start, section, progress, problem, throttled,
paused, resumed, auth_required, setup_required, logged_in, done, error.
Exit codes: [bold]0[/] done · [bold]75[/] paused on Spotify's quota (re-run the same command later) ·
[bold]77[/] login or setup needed · [bold]2[/] bad usage · [bold]1[/] error.
"""

app = typer.Typer(
    add_completion=False, rich_markup_mode="rich", no_args_is_help=False,
    context_settings={"help_option_names": ["-h", "--help"]},
    pretty_exceptions_enable=False,
    help="Move your Spotify library between accounts.\n\n"
         "[bold]spotifly export old[/]                            library of 'old' → exports/old.json\n"
         "[bold]spotifly import exports/old.json --to new[/]      replay it into 'new'\n\n"
         "Accounts are names you pick; the first run of each logs it in through your browser.\n"
         "Both commands resume where they stopped, and wait out Spotify's quota by themselves."
         + AGENTS,
)

KINDS = list(core.KINDS)
PROFILE_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def duration(value: str) -> int:
    m = re.fullmatch(r"(\d+)\s*([smhd]?)", value.strip())
    if not m:
        raise typer.BadParameter("use e.g. 90s, 30m, 1h, 2d")
    return int(m[1]) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[m[2]]


def resume_cmd():
    return "spotifly " + shlex.join(a for a in sys.argv[1:] if a != "--force")


def check_profile(name):
    if not PROFILE_RE.match(name):
        raise UsageError(f"'{name}' isn't a usable account name.", "Use letters, digits, '.', '_' or '-', e.g. old, new.")


class Session:
    """Picks the output (live screen or NDJSON) and turns outcomes into exit codes."""

    def __init__(self, as_json):
        self.json = as_json or not sys.stdout.isatty()
        self.interactive = ui.is_interactive() and not self.json
        self.sink = ui.JsonSink() if self.json else ui.LiveView()

    def run(self, body):
        # The engine prints throttling waits; show them as events instead.
        def engine_log(msg):
            m = re.match(r"\s*rate limited, waiting (\d+)s", msg)
            self.sink.emit({"type": "throttled", "seconds": int(m[1])} if m else {"type": "log", "message": msg.strip()})
        core.log = engine_log
        try:
            with self.sink:
                code = body()
        except UsageError as e:
            ui.error(str(e), e.hint, self.json)
            return EXIT_USAGE
        except AuthRequired:
            if not self.json:
                ui.error("Login or setup is needed and there's no terminal to do it in.",
                         "Run the same command in a terminal, or use --json to get the login URL.")
            return EXIT_AUTH
        except store.Busy as e:
            ui.error(f"Another run is already working on this file ({e}).",
                     "Let it finish, or stop it first. Two runs at once would save things twice.", self.json)
            return EXIT_USAGE
        except KeyboardInterrupt:
            if not self.json:
                ui.console.print(f"\n[yellow]Stopped.[/] Progress is saved. Resume with  [bold {ui.ACCENT}]{resume_cmd()}[/]")
            return 130
        except urllib.error.HTTPError as e:  # token refresh refused: the login was revoked or expired
            ui.error(f"Spotify refused to refresh a login ({e.code}).",
                     f"Log in again: delete {core.CONFIG_DIR}/tokens/<account>.json and run the same command.", self.json)
            return EXIT_AUTH
        except urllib.error.URLError as e:
            ui.error(f"Can't reach Spotify ({e.reason}).",
                     "Check the connection and run the same command again; progress is saved.", self.json)
            return EXIT_ERROR
        except RuntimeError as e:
            ui.error(f"Spotify said no: {e}", "Nothing was lost; fix the cause and run the same command again.", self.json)
            return EXIT_ERROR
        if code == EXIT_PAUSED and not self.json:
            until = store.paused_until()
            if until:
                ui.paused_exit(resume_cmd(), until)
        return code


@app.callback(invoke_without_command=True)
def main_cb(
    ctx: typer.Context,
    as_json: bool = typer.Option(False, "--json", help="Print status as JSON."),
    version: bool = typer.Option(False, "--version", "-V", help="Show the version."),
):
    if version:
        print(f"spotifly {__version__}")
        raise typer.Exit()
    if ctx.invoked_subcommand:
        return
    s = collect()
    if as_json or not sys.stdout.isatty():
        print(json.dumps(s, indent=2, ensure_ascii=False))
        return
    ui.console.print()
    ui.banner(animate=True)
    ui.console.print()
    ui.console.print(Padding(render(s), (0, 0, 0, 2)))
    ui.console.print()


WAIT = typer.Option(True, "--wait/--no-wait",
                    help="When Spotify's quota runs out, wait for the reset and carry on (default), "
                         "or stop with exit code 75 so you can run the same command later.")
RETRY_EVERY = typer.Option("1h", "--retry-every", metavar="DURATION",
                           help="How long to wait when Spotify doesn't say when the quota resets.")
MAX_WAIT = typer.Option("48h", "--max-wait", metavar="DURATION", help="Give up waiting after this long.")
JSON = typer.Option(False, "--json", help="One JSON event per line, no prompts (automatic when piped).")
CLIENT_ID = typer.Option(None, "--client-id", metavar="ID",
                         help="Your Spotify app's Client ID, to skip the setup wizard.")


@app.command("export", epilog="Examples\n\n"
             "  spotifly export old\n\n"
             "  spotifly export old --only episodes,audiobooks     add just these to an existing export\n\n"
             "  spotifly export old -o ~/backups/spotify.json --no-wait")
def export_cmd(
    account: str = typer.Argument(..., metavar="ACCOUNT",
                                  help="Name for the account to read from, e.g. old. Logs it in the first time."),
    out: Optional[Path] = typer.Option(None, "-o", "--out", help="Where to write it. Default: exports/ACCOUNT.json"),
    only: Optional[str] = typer.Option(None, "--only", metavar="SECTIONS",
                                       help=f"Re-read just these sections of an existing export and keep the rest: "
                                            f"{', '.join(EXPORT_SECTIONS)}."),
    wait: bool = WAIT, retry_every: str = RETRY_EVERY, max_wait: str = MAX_WAIT,
    as_json: bool = JSON, client_id: Optional[str] = CLIENT_ID,
    force: bool = typer.Option(False, "--force", help="Re-read sections an import is using; ignore a known quota pause."),
):
    """Copy an account's liked songs, albums, artists, podcasts, audiobooks and playlists into a file.

    Saves progress after every page: run it again to continue where it stopped.
    Half-listened episodes are listed next to the export, since Spotify can't copy where you are.
    Which episodes of followed shows you played is kept too (section played), for a future API."""
    s = Session(as_json)
    out = out or EXPORTS / f"{account}.json"

    def body():
        check_profile(account)
        sections = only.split(",") if only else EXPORT_SECTIONS
        if bad := set(sections) - set(EXPORT_SECTIONS):
            raise UsageError(f"Unknown section: {', '.join(sorted(bad))}.", f"Choose from: {', '.join(EXPORT_SECTIONS)}")
        if out.exists() and not partial_path(out).exists() and not force:
            if busy := imported_sections(out) & set(sections):
                raise UsageError(f"An import of {out} is partway through {', '.join(sorted(busy))}.",
                                 "Import progress counts positions in this file, so re-reading those could skip or "
                                 "repeat items. Add other sections with --only, export to another file with -o, "
                                 "or pass --force.")
        if (pids := store.running_script("export", out)) and not force:
            raise UsageError(f"A spotify_migrate.py export of {out.name} is running or queued (pid {', '.join(map(str, pids))}).",
                             "Two exports would fight over the file. Let it finish, or pass --force.")
        ensure_client_id(s.sink, s.interactive, client_id)
        ensure_login(s.sink, account, s.interactive, "from")
        with store.Lock(out):
            return run_resumable(s.sink, ExportRun(s.sink, account, out, only=sections if only else None), wait=wait,
                                 retry_every=duration(retry_every), max_wait=duration(max_wait),
                                 resume_cmd=resume_cmd(), force=force)

    raise typer.Exit(s.run(body))


def imported_sections(export):
    """Export sections some import has already started on (followed playlists count as playlists)."""
    started = set()
    for state_file in export.parent.glob(f"{export.stem}.state-*.json"):
        state = core.load_json(state_file, {})
        started |= {k for k, n in state.get("saved", {}).items() if n}
        if state.get("playlists") or "followed_playlists" in started:
            started.add("playlists")
    return started


@app.command("import", epilog="Examples\n\n"
             "  spotifly import exports/old.json --to new\n\n"
             "  spotifly import --to new --only liked,playlists --dry-run")
def import_cmd(
    file: Optional[Path] = typer.Argument(None, metavar="FILE",
                                          help="An export. Can be left out when exports/ holds just one."),
    to: str = typer.Option(..., "--to", "-t", metavar="ACCOUNT",
                           help="Name for the account to write to, e.g. new. Logs it in the first time."),
    only: Optional[str] = typer.Option(None, "--only", metavar="KINDS", help=f"Comma-separated subset of: {', '.join(KINDS)}."),
    dry_run: bool = typer.Option(False, "--dry-run", "-n", help="Show what would be saved; change nothing."),
    limit: Optional[int] = typer.Option(None, "--limit", hidden=True, help="Only the first N of each kind (testing)."),
    wait: bool = WAIT, retry_every: str = RETRY_EVERY, max_wait: str = MAX_WAIT,
    as_json: bool = JSON, client_id: Optional[str] = CLIENT_ID,
    force: bool = typer.Option(False, "--force", help="Run even if spotify_migrate.py is importing; ignore a known quota pause."),
):
    """Replay an export into another account, most valued first: playlists, liked songs,
    albums, episodes, audiobooks, artists, followed playlists, shows. Liked songs and
    episodes keep their original order.

    Saves progress after every batch: run it again to continue, nothing is added twice."""
    s = Session(as_json)

    def body():
        nonlocal file
        check_profile(to)
        if file is None:
            found = export_files()
            if len(found) != 1:
                raise UsageError("Which export? " + ("There are several in exports/." if found else "There's none in exports/."),
                                 "Name it: spotifly import exports/<name>.json --to " + to if found
                                 else "Make one first: spotifly export <old-account>")
            file = found[0]
        if file.name.endswith(".partial.json"):
            raise UsageError(f"{file} is an unfinished export.",
                             f"Finish it first: spotifly export <account> -o {str(file).replace('.partial.json', '.json')}")
        if not file.exists():
            raise UsageError(f"{file} doesn't exist.", "List exports with: spotifly")
        kinds = set(only.split(",")) if only else set(KINDS)
        if bad := kinds - set(KINDS):
            raise UsageError(f"Unknown kind: {', '.join(sorted(bad))}.", f"Choose from: {', '.join(KINDS)}")
        if not dry_run and (pids := store.running_script("import", file)) and not force:
            raise UsageError(f"A spotify_migrate.py import of {file.name} is running or queued (pid {', '.join(map(str, pids))}).",
                             "Both would write the same progress file. Let it finish, or pass --force.")
        ensure_client_id(s.sink, s.interactive, client_id)
        ensure_login(s.sink, to, s.interactive, "to")
        with store.Lock(file.with_suffix(f".state-{to}.json")):
            if not dry_run:
                store.keep_awake()
            return run_resumable(s.sink, ImportRun(s.sink, to, file, only=kinds, dry_run=dry_run, limit=limit),
                                 wait=wait and not dry_run, retry_every=duration(retry_every), max_wait=duration(max_wait),
                                 resume_cmd=resume_cmd(), force=force)

    raise typer.Exit(s.run(body))


def main():
    app()
