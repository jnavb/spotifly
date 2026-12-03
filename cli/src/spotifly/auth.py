"""First-run setup (the Spotify developer app) and per-account login.

Uses the engine's PKCE flow and files (config.json, pending-<profile>.json,
tokens/<profile>.json), so logins are shared with spotify_migrate.py."""

import base64
import hashlib
import http.server
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import webbrowser

from rich.console import Group
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from . import store
from .core import core
from .runner import UsageError
from .ui import ACCENT, console

DASHBOARD = "https://developer.spotify.com/dashboard"
CLIENT_ID_RE = re.compile(r"^[0-9a-f]{32}$")


class AuthRequired(Exception):
    pass


def open_browser(url):
    """Opens url unless NO_BROWSER is set (same switch as spotify_migrate.py)."""
    if not os.environ.get("NO_BROWSER"):
        webbrowser.open(url)


def copy(text):
    if shutil.which("pbcopy"):
        subprocess.run(["pbcopy"], input=text.encode())
        return True
    return False


def save_client_id(value):
    value = value.strip()
    if not CLIENT_ID_RE.match(value):
        raise UsageError("That doesn't look like a Client ID (32 characters, 0-9 and a-f).",
                         f"Copy it from your app's Settings page on {DASHBOARD}")
    cfg = core.load_json(core.CONFIG_DIR / "config.json", {})  # keeps the engine's other apps
    core.write_private(core.CONFIG_DIR / "config.json", {**cfg, "client_id": value})


def ensure_client_id(sink, interactive, given=None):
    if given:
        save_client_id(given)
        return
    if store.has_client_id():
        return
    if not interactive:
        sink.emit({"type": "setup_required", "dashboard": DASHBOARD, "redirect_uri": core.REDIRECT_URI,
                   "message": "No Spotify developer app configured.",
                   "hint": "Create an app (Web API, redirect URI above, both accounts under User Management), "
                           "then pass --client-id <id>."})
        raise AuthRequired()

    copied = copy(core.REDIRECT_URI)
    steps = Table.grid(padding=(0, 2))
    steps.add_column(style=f"bold {ACCENT}", justify="right")
    steps.add_column()
    fields = Table.grid(padding=(0, 2))
    fields.add_column(style="dim")
    fields.add_column()
    fields.add_row("App name", "anything, e.g. spotifly")
    fields.add_row("Redirect URI", Text.assemble((core.REDIRECT_URI, "bold"),
                                                 ("   ⎘ copied to clipboard", ACCENT) if copied else ""))
    fields.add_row("APIs used", "Web API")
    steps.add_row("1", Group(Text.assemble("Create an app on ", (DASHBOARD, "underline"), ("" if os.environ.get("NO_BROWSER") else "  (opening it now)", "dim")),
                             fields))
    steps.add_row("", "")
    steps.add_row("2", Group("Open the app's [bold]User Management[/] and add the e-mail of [bold]both[/] accounts.",
                             Text("Apps in development mode only accept listed users; "
                                  "otherwise login fails with a vague error.", style="dim")))
    steps.add_row("", "")
    steps.add_row("3", "Open [bold]Settings[/], copy the [bold]Client ID[/] and paste it below.")
    console.print()
    console.print(Panel(Group(Text("spotifly talks to Spotify through a free developer app you own. "
                                   "It takes about a minute.\n", style="dim"), steps),
                        title="[bold]First run · connect to Spotify[/]", title_align="left",
                        border_style=ACCENT, padding=(1, 2), expand=False))
    open_browser(DASHBOARD)
    while True:
        value = console.input(f"[bold {ACCENT}]Client ID ›[/] ")
        try:
            save_client_id(value)
        except UsageError as e:
            console.print(f"[red]✗[/] {e}")
            continue
        console.print(f"[{ACCENT}]✓[/] Saved. Next: log in.\n")
        return


SCOPE_NAMES = {"user-read-playback-position": "where you are in podcast episodes"}


def missing_scopes(profile, role):
    """Permissions the engine asks for now that this login predates. Export needs
    the read ones, import the modify ones; a login lacking the other kind is fine."""
    tok = core.load_json(core.CONFIG_DIR / "tokens" / f"{profile}.json", {})
    if "scope" not in tok:
        return []
    have = set(tok["scope"].split())
    return [s for s in core.SCOPES.split() if s not in have and (("-read" in s) == (role == "from"))]


def ensure_login(sink, profile, interactive, role):
    if not store.is_logged_in(profile):
        return login(sink, profile, interactive, role)
    missing = missing_scopes(profile, role)
    if not missing:
        return
    what = ", ".join(SCOPE_NAMES.get(s, s) for s in missing)
    if interactive:
        console.print(Panel(Group(
            Text.assemble("spotifly can now also read ", (what, "bold"), f", but '{profile}' was logged in before that."),
            Text("Log in again to allow it, or carry on without it.", style="dim"),
        ), title="[bold]New permission[/]", title_align="left", border_style="yellow", padding=(1, 2), expand=False))
        if console.input(f"[bold {ACCENT}]Log in again now?[/] [dim](Y/n)[/] ").strip().lower() in ("", "y", "yes"):
            return login(sink, profile, interactive, role)
    sink.emit({"type": "problem", "kind": "auth",
               "message": f"'{profile}' hasn't allowed reading {what}; that part is left out. "
                          f"Log in again to include it (delete {core.CONFIG_DIR}/tokens/{profile}.json)."})


def login(sink, profile, interactive, role, timeout=600):
    """role: 'from' or 'to', to say which account to pick on the consent page."""
    cid = core.client_id()
    verifier = secrets.token_urlsafe(64)
    state = secrets.token_urlsafe(16)
    core.write_private(core.CONFIG_DIR / f"pending-{profile}.json",
                       {"verifier": verifier, "state": state, "client_id": cid})
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    url = core.AUTH_URL + "?" + urllib.parse.urlencode({
        "client_id": cid, "response_type": "code", "redirect_uri": core.REDIRECT_URI,
        "scope": core.SCOPES, "state": state, "code_challenge_method": "S256",
        "code_challenge": challenge, "show_dialog": "true",
    })
    result = {}

    def accept(query):
        q = {k: v[0] for k, v in urllib.parse.parse_qs(query).items()}
        if q.get("state") == state:
            result.update(q)
            return True
        return False

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            ok = accept(urllib.parse.urlparse(self.path).query)
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            msg = "Got it. Back to your terminal; you can close this tab." if ok else "Waiting for Spotify…"
            self.wfile.write(f"<body style='font:20px system-ui;background:#121212;color:#e9c46a;"
                             f"display:grid;place-items:center;height:90vh'>{msg}</body>".encode())

        def log_message(self, *a):
            pass

    try:
        server = http.server.ThreadingHTTPServer(("127.0.0.1", core.REDIRECT_PORT), Handler)
    except OSError:
        raise UsageError(f"Port {core.REDIRECT_PORT} is busy, so the login redirect can't come back.",
                         f"Is another login running? Find it with: lsof -i :{core.REDIRECT_PORT}")
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()

    which = "the account you're moving FROM" if role == "from" else "the account you're moving TO"
    sink.emit({"type": "auth_required", "profile": profile, "url": url,
               "message": f"Log in to Spotify as {which} ('{profile}')."})
    if interactive:
        console.print(Panel(Group(
            Text.assemble("Log in as ", (which, "bold"), " — this becomes ", (f"'{profile}'", f"bold {ACCENT}"), "."),
            Text("Spotify may show the wrong account first: use “Not you?” to switch.", style="dim"),
            Text(""),
            Text.from_markup(("Opening your browser. If it doesn't, [bold {g}][link={u}]open the login page[/link][/]."
                              if not os.environ.get("NO_BROWSER") else "[bold {g}][link={u}]Open the login page[/link][/]")
                             .format(g=ACCENT, u=url) + " The full link is below."),
            Text("Browser landed on an error page? Paste its address here and press Enter.", style="dim"),
        ), title=f"[bold]Log in · {profile}[/]", title_align="left", border_style=ACCENT, padding=(1, 2), expand=False))
        console.print(Text(url, style="dim"), soft_wrap=True)
        open_browser(url)

        def read_pasted():
            try:
                line = input()
            except EOFError:
                return
            accept(urllib.parse.urlparse(line.strip()).query)

        threading.Thread(target=read_pasted, daemon=True).start()
    try:
        with console.status(f"[{ACCENT}]Waiting for Spotify…[/]", spinner="dots") if interactive else _Null():
            deadline = time.time() + timeout
            while "code" not in result and "error" not in result:
                if time.time() > deadline:
                    raise AuthRequired()
                time.sleep(0.2)
    finally:
        server.shutdown()
        server.server_close()
    if "error" in result:
        raise UsageError(f"Spotify refused the login: {result['error']}.",
                         "Check the account is listed under User Management in your developer app.")

    try:
        tok = core.token_request({"grant_type": "authorization_code", "code": result["code"],
                                  "redirect_uri": core.REDIRECT_URI, "client_id": cid,
                                  "code_verifier": verifier})
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")
        if "invalid_client" in detail:
            raise UsageError("Spotify doesn't know that Client ID.",
                             f"Copy it again from your app's Settings on {DASHBOARD}, then run with --client-id <id>.")
        raise UsageError(f"Spotify didn't accept the login ({e.code}: {detail.strip()[:200]}).",
                         "Check the Client ID and that this account is under User Management, then run it again.")
    tok["client_id"] = cid  # the engine refreshes with the app that issued the token
    core.write_private(core.CONFIG_DIR / "tokens" / f"{profile}.json", tok)
    (core.CONFIG_DIR / f"pending-{profile}.json").unlink(missing_ok=True)
    try:
        me = core.Client(profile).get("/me")
        store.remember_account(profile, me)
        name = me.get("display_name") or me["id"]
    except core.QuotaExceeded:
        name = profile
    sink.emit({"type": "logged_in", "profile": profile, "name": name})
    if interactive:
        console.print(f"[{ACCENT}]✓[/] '{profile}' is [bold]{name}[/]\n")


class _Null:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass
