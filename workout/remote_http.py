"""Setwise MCP over HTTPS for one owner, signed in with a passphrase.

Built for the Grok Bot connector. Tailscale terminates TLS and forwards to
127.0.0.1. Every connection needs the owner's passphrase on /login.

Storage: tokens, codes, sign-in requests and client secrets are kept only as
SHA-256 hashes. Every change goes through one file lock and re-reads the state
file, so `revoke-all` (run from another process) wins against any in-flight
sign-in, code exchange or refresh.

Logging: uvicorn's access log is off. A request logger records method, path
without its query string, status, client IP, Host and Origin.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import fcntl
import getpass
import hashlib
import hmac
import html
import json
import logging
import os
import secrets
import sys
import time
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlparse

from mcp.server.auth import routes as auth_routes
from mcp.server.auth.middleware.client_auth import ClientAuthenticator
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

SCOPE = "setwise"
ACCESS_TTL = 3600
REFRESH_TTL = 30 * 24 * 3600
CODE_TTL = 300
LOGIN_TTL = 600
MAX_CLIENTS = 50
MAX_REDIRECTS = 5
MAX_CLIENT_BYTES = 4096
MAX_STATE = 512
MAX_PENDING_PER_CLIENT = 5
LOCKOUT_FAILURES = 10
GLOBAL_LOCKOUT_FAILURES = 100
LOCKOUT_WINDOW = 15 * 60
MIN_PASSPHRASE = 12
LOCAL_HOSTS = {"localhost", "127.0.0.1", "[::1]", "::1"}
SECRET_PREFIX = "sha256:"

log = logging.getLogger("setwise.remote")


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _scrypt(passphrase: str, salt: bytes) -> bytes:
    return hashlib.scrypt(passphrase.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)


def _write_private(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def write_passphrase(path: Path, passphrase: str) -> None:
    if len(passphrase) < MIN_PASSPHRASE:
        raise ValueError(f"Passphrase must be at least {MIN_PASSPHRASE} characters.")
    salt = secrets.token_bytes(16)
    _write_private(path, {"salt": salt.hex(), "hash": _scrypt(passphrase, salt).hex()})


def check_passphrase(path: Path, passphrase: str) -> bool:
    try:
        rec = json.loads(path.read_text())
    except FileNotFoundError:
        return False
    return hmac.compare_digest(_scrypt(passphrase, bytes.fromhex(rec["salt"])), bytes.fromhex(rec["hash"]))


# -- state file -------------------------------------------------------------

EMPTY_STATE = {"clients": {}, "pending": {}, "codes": {}, "access": {}, "refresh": {}}


class StateStore:
    """The OAuth state file. Reads are lock-free (writes are atomic renames);
    every change holds an exclusive lock and starts from a fresh read."""

    def __init__(self, state_dir: Path, mode: str):
        self.dir = state_dir
        self.path = state_dir / f"{mode}-oauth-state.json"
        self.lock_path = state_dir / f"{mode}-oauth-state.lock"

    def read(self) -> dict:
        try:
            data = json.loads(self.path.read_text())
        except FileNotFoundError:
            data = {}
        return {k: dict(data.get(k, {})) for k in EMPTY_STATE}

    @contextlib.contextmanager
    def change(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.dir, 0o700)
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            state = self.read()
            yield state  # an exception here skips the write below
            now = time.time()
            for kind in ("pending", "codes", "access", "refresh"):
                state[kind] = {k: v for k, v in state[kind].items()
                               if v.get("expires_at") is None or v["expires_at"] > now}
            _write_private(self.path, state)
        finally:
            os.close(fd)


def revoke_all(state_dir: Path, clients: bool = False, *, mode: str = "journal") -> dict[str, int]:
    """Delete every sign-in request, code, access and refresh token (and
    optionally every registered client). Takes effect on the next request."""
    store = StateStore(state_dir, mode)
    with store.change() as state:
        kinds = ("pending", "codes", "access", "refresh") + (("clients",) if clients else ())
        counts = {k: len(state[k]) for k in kinds}
        for k in kinds:
            state[k] = {}
    return counts


# -- client secrets ---------------------------------------------------------

def _presented_secret(request: Request, form) -> str | None:
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Basic "):
        import base64
        from urllib.parse import unquote
        try:
            decoded = base64.b64decode(auth[6:]).decode()
            return unquote(decoded.split(":", 1)[1]) if ":" in decoded else None
        except (ValueError, UnicodeDecodeError):
            return None
    value = form.get("client_secret")
    return value if isinstance(value, str) else None


class HashedSecretAuthenticator(ClientAuthenticator):
    """The SDK compares the stored client_secret in plaintext. We store only a
    hash, so check the presented secret against it, then hand the SDK either
    the presented secret (match) or a random one (no match, so it rejects)."""

    async def authenticate_request(self, request: Request) -> OAuthClientInformationFull:
        form = await request.form()
        presented = _presented_secret(request, form)
        provider = self.provider

        class _View:
            async def get_client(self, client_id: str):
                client = await provider.get_client(client_id)
                if client and client.client_secret:
                    ok = presented is not None and hmac.compare_digest(
                        client.client_secret, SECRET_PREFIX + _hash(presented))
                    client = client.model_copy(update={
                        "client_secret": presented if ok else secrets.token_hex(32)})
                return client

        return await ClientAuthenticator(_View()).authenticate_request(request)


# -- provider ---------------------------------------------------------------

class PassphraseProvider:
    """OAuth authorization server for a single owner (MCP SDK provider protocol)."""

    def __init__(self, public_url: str, state_dir: Path, redirect_hosts: set[str] | None,
                 consent_text: str, *, mode: str):
        self.public_url = public_url.rstrip("/")
        self.store = StateStore(state_dir, mode)
        self.passphrase_file = state_dir / "passphrase.json"
        self.redirect_hosts = redirect_hosts  # None: any https host (probe only)
        self.consent_text = consent_text
        self.failures: dict[str, list[float]] = {}

    def _redirect_ok(self, uri: str) -> bool:
        u = urlparse(uri)
        host = u.hostname or ""
        if u.scheme == "https":
            ok = self.redirect_hosts is None or host in self.redirect_hosts
        else:
            ok = u.scheme == "http" and host in LOCAL_HOSTS
        log.info("redirect_uri host=%s scheme=%s accepted=%s", host, u.scheme, ok)
        return ok

    # clients
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        d = self.store.read()["clients"].get(client_id)
        return OAuthClientInformationFull.model_validate(d) if d else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        uris = [str(u) for u in client_info.redirect_uris or []]
        if not uris or len(uris) > MAX_REDIRECTS or not all(self._redirect_ok(u) for u in uris):
            raise RegistrationError("invalid_redirect_uri", "Redirect URI is not allowed.")
        blob = client_info.model_dump(mode="json", exclude_none=True)
        if client_info.client_secret:
            blob["client_secret"] = SECRET_PREFIX + _hash(client_info.client_secret)
        if len(json.dumps(blob)) > MAX_CLIENT_BYTES:
            raise RegistrationError("invalid_client_metadata", "Client metadata too large.")
        with self.store.change() as state:
            clients = state["clients"]
            if len(clients) >= MAX_CLIENTS:
                live = {v["client_id"] for v in state["refresh"].values()}
                idle = [c for c in clients if c not in live]
                if not idle:
                    raise RegistrationError("invalid_client_metadata", "Registration is full.")
                del clients[min(idle, key=lambda c: clients[c].get("client_id_issued_at") or 0)]
            clients[client_info.client_id] = blob
        log.info("registered client auth_method=%s", client_info.token_endpoint_auth_method)

    # authorization
    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if len(params.state or "") > MAX_STATE:
            raise AuthorizeError("invalid_request", "state is too long.")
        req = secrets.token_urlsafe(24)
        with self.store.change() as state:
            pending = state["pending"]
            mine = sorted((v["expires_at"], k) for k, v in pending.items() if v["client_id"] == client.client_id)
            for _, k in mine[: max(0, len(mine) - MAX_PENDING_PER_CLIENT + 1)]:
                del pending[k]
            pending[_hash(req)] = {"client_id": client.client_id,
                                   "params": params.model_dump(mode="json"),
                                   "expires_at": time.time() + LOGIN_TTL}
        return f"{self.public_url}/login?req={req}"

    async def load_authorization_code(self, client: OAuthClientInformationFull,
                                      authorization_code: str) -> AuthorizationCode | None:
        d = self.store.read()["codes"].get(_hash(authorization_code))
        if d and d["client_id"] == client.client_id and d["expires_at"] > time.time():
            return AuthorizationCode(code=authorization_code, **d)
        return None

    async def exchange_authorization_code(self, client: OAuthClientInformationFull,
                                          authorization_code: AuthorizationCode) -> OAuthToken:
        # Re-check under the lock: a revoke-all since load_authorization_code wins.
        # (TokenError is frozen, so it can't be raised through the context manager.)
        tokens = None
        with self.store.change() as state:
            d = state["codes"].pop(_hash(authorization_code.code), None)
            if d and d["client_id"] == client.client_id and d["expires_at"] > time.time():
                tokens = self._issue(state, client.client_id, d["scopes"], d.get("resource"))
        if tokens is None:
            raise TokenError("invalid_grant", "Authorization code is no longer valid.")
        return tokens

    # tokens
    @staticmethod
    def _issue(state: dict, client_id: str, scopes: list[str], resource: str | None) -> OAuthToken:
        now = int(time.time())
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        base = {"client_id": client_id, "scopes": scopes, "resource": resource, "subject": "owner"}
        state["access"][_hash(access)] = {**base, "expires_at": now + ACCESS_TTL}
        state["refresh"][_hash(refresh)] = {**base, "expires_at": now + REFRESH_TTL}
        return OAuthToken(access_token=access, token_type="Bearer", expires_in=ACCESS_TTL,
                          scope=" ".join(scopes), refresh_token=refresh)

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        d = self.store.read()["refresh"].get(_hash(refresh_token))
        if d and d["client_id"] == client.client_id and d["expires_at"] > time.time():
            return RefreshToken(token=refresh_token, client_id=d["client_id"], scopes=d["scopes"],
                                expires_at=d["expires_at"], subject=d.get("subject"))
        return None

    async def exchange_refresh_token(self, client: OAuthClientInformationFull, refresh_token: RefreshToken,
                                     scopes: list[str]) -> OAuthToken:
        # Re-check under the lock: a revoke-all since load_refresh_token wins.
        tokens = None
        with self.store.change() as state:
            d = state["refresh"].pop(_hash(refresh_token.token), None)
            if d and d["client_id"] == client.client_id and d["expires_at"] > time.time():
                tokens = self._issue(state, client.client_id, scopes or d["scopes"], d.get("resource"))
        if tokens is None:
            raise TokenError("invalid_grant", "Refresh token is no longer valid.")
        return tokens

    async def load_access_token(self, token: str) -> AccessToken | None:
        d = self.store.read()["access"].get(_hash(token))
        if d and d["expires_at"] > time.time():
            return AccessToken(token=token, **d)
        return None

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        h = _hash(token.token)
        with self.store.change() as state:
            state["access"].pop(h, None)
            state["refresh"].pop(h, None)

    # the owner's sign-in page
    def _locked(self, ip: str) -> bool:
        cutoff = time.time() - LOCKOUT_WINDOW
        self.failures = {k: kept for k, v in self.failures.items() if (kept := [t for t in v if t > cutoff])}
        total = sum(len(v) for v in self.failures.values())
        return len(self.failures.get(ip, [])) >= LOCKOUT_FAILURES or total >= GLOBAL_LOCKOUT_FAILURES

    async def login(self, request: Request) -> Response:
        if request.method == "POST":
            form = {k: v[0] for k, v in parse_qs((await request.body()).decode(errors="replace")).items()}
            req = form.get("req", "")
        else:
            form, req = {}, request.query_params.get("req", "")
        entry = self.store.read()["pending"].get(_hash(req))
        if not entry or entry["expires_at"] < time.time():
            return _page("This sign-in link expired. Start the connection again from your app.", status=400)
        params = AuthorizationParams.model_validate(entry["params"])
        client = await self.get_client(entry["client_id"])
        who = html.escape((client.client_name if client else None) or entry["client_id"])
        dest = html.escape(urlparse(str(params.redirect_uri)).hostname or "")
        if request.method == "GET":
            return _form(req, who, dest, self.consent_text)
        ip = client_ip(request)
        if self._locked(ip):
            return _page("Too many wrong passphrases. Wait 15 minutes and try again.", status=429)
        if not check_passphrase(self.passphrase_file, form.get("passphrase", "")):
            self.failures.setdefault(ip, []).append(time.time())
            await asyncio.sleep(1)
            return _form(req, who, dest, self.consent_text, error="Wrong passphrase.")
        code = secrets.token_urlsafe(32)
        # Re-check under the lock: a revoke-all during the passphrase check wins.
        issued = False
        with self.store.change() as state:
            entry = state["pending"].pop(_hash(req), None)
            if entry and entry["expires_at"] >= time.time():
                issued = True
                state["codes"][_hash(code)] = AuthorizationCode(
                    code=code, scopes=params.scopes or [SCOPE], expires_at=time.time() + CODE_TTL,
                    client_id=entry["client_id"], code_challenge=params.code_challenge,
                    redirect_uri=params.redirect_uri,
                    redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
                    resource=params.resource or f"{self.public_url}/mcp", subject="owner",
                ).model_dump(mode="json", exclude={"code"})
        if not issued:
            return _page("This sign-in link expired. Start the connection again from your app.", status=400)
        log.info("sign-in approved")
        return RedirectResponse(construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state),
                                status_code=302)


def client_ip(request: Request) -> str:
    """Behind a local proxy (Tailscale), trust only the right-most X-Forwarded-For entry."""
    peer = request.client.host if request.client else ""
    fwd = request.headers.get("x-forwarded-for", "")
    if peer in LOCAL_HOSTS and fwd:
        return fwd.split(",")[-1].strip()
    return peer


_HEADERS = {"Cache-Control": "no-store", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'"}
_STYLE = ("body{font:16px system-ui;max-width:26rem;margin:4rem auto;padding:0 1rem}"
          "input,button{font:inherit;width:100%;padding:.6rem;margin:.4rem 0;box-sizing:border-box}"
          ".e{color:#b00}")


def _page(msg: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(f"<!doctype html><title>Setwise</title><style>{_STYLE}</style><p>{msg}</p>",
                        status_code=status, headers=_HEADERS)


def _form(req: str, who: str, dest: str, consent: str, error: str = "") -> HTMLResponse:
    err = f'<p class="e">{error}</p>' if error else ""
    body = (f"<!doctype html><title>Setwise sign-in</title><style>{_STYLE}</style>"
            f"<h2>Setwise</h2><p><b>{who}</b> wants {html.escape(consent)}."
            f" It will return to <b>{dest}</b>.</p>{err}"
            f'<form method="post" action="/login"><input type="hidden" name="req" value="{html.escape(req)}">'
            f'<input type="password" name="passphrase" placeholder="Passphrase" autofocus autocomplete="current-password">'
            f"<button>Allow</button></form>")
    return HTMLResponse(body, status_code=401 if error else 200, headers=_HEADERS)


# -- logging ----------------------------------------------------------------

class RequestLog:
    """ASGI middleware: one line per request, never the query string or body."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        status = {"code": 0}

        async def capture(message):
            if message["type"] == "http.response.start":
                status["code"] = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, capture)
        finally:
            headers = {k.decode().lower(): v.decode(errors="replace") for k, v in scope.get("headers", [])}
            peer = (scope.get("client") or ("", 0))[0]
            fwd = headers.get("x-forwarded-for", "")
            ip = fwd.split(",")[-1].strip() if peer in LOCAL_HOSTS and fwd else peer
            log.info("%s %s %s ip=%s host=%s origin=%s ua=%s", scope["method"], scope["path"], status["code"],
                     ip, headers.get("host", "-"), headers.get("origin", "-"),
                     headers.get("user-agent", "-")[:80])


# -- app --------------------------------------------------------------------

def auth_kwargs(public_url: str, provider: PassphraseProvider, extra_origins: list[str]) -> dict:
    public_url = public_url.rstrip("/")
    netloc = urlparse(public_url).netloc
    host_only = urlparse(public_url).hostname
    return {
        "auth_server_provider": provider,
        "auth": AuthSettings(
            issuer_url=public_url,
            resource_server_url=f"{public_url}/mcp",
            client_registration_options=ClientRegistrationOptions(
                enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE]),
            revocation_options=RevocationOptions(enabled=True),
            required_scopes=[SCOPE],
            validate_token_resource=True,
        ),
        "host": "127.0.0.1",
        "transport_security": TransportSecuritySettings(
            allowed_hosts=sorted({netloc, host_only, "127.0.0.1:*", "localhost:*"}),
            allowed_origins=[public_url, *extra_origins],
        ),
    }


def build_app(server, provider: PassphraseProvider):
    """Starlette app with the hashed-secret authenticator and request logger."""
    server.custom_route("/login", methods=["GET", "POST"])(provider.login)
    with mock.patch.object(auth_routes, "ClientAuthenticator", HashedSecretAuthenticator):
        app = server.streamable_http_app()
    app.add_middleware(RequestLog)
    return app


def probe_server(public_url: str, state_dir: Path, redirect_hosts, origins):
    """One harmless tool, no journal access: for reachability and sign-in only."""
    from mcp.server.fastmcp import FastMCP

    provider = PassphraseProvider(public_url, state_dir, redirect_hosts,
                                  "to run a harmless test tool (no journal access)", mode="probe")
    server = FastMCP("Setwise probe", **auth_kwargs(public_url, provider, origins))

    @server.tool()
    def ping() -> str:
        """Connectivity check. Returns a fixed reply and touches no data."""
        return "pong from Setwise probe"

    return server, provider


DISPOSABLE_MARKER = ".setwise-disposable"


def check_disposable(paths: list[Path]) -> None:
    """Refuse a database that already exists unless its folder was created as disposable.

    A fresh folder gets a marker on first use, so restarts keep working, while a real
    journal folder (existing files, no marker) is never opened in disposable mode.
    """
    for path in paths:
        marker = path.parent / DISPOSABLE_MARKER
        if marker.exists():
            continue
        if any(p.exists() for p in paths if p.parent == path.parent):
            raise SystemExit(f"{path.parent} holds existing databases and is not marked disposable; refusing.")
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        marker.write_text("Created by remote_http --disposable. Safe to delete.\n")


def full_server(public_url: str, state_dir: Path, redirect_hosts, origins, workout_db: Path,
                nutrition_db: Path, history_db: Path, *, mode: str = "journal"):
    """The installed Setwise tool set, unchanged, with passphrase OAuth in front.

    The server is built by the same create_server the stdio launcher uses; only the
    FastMCP constructor is wrapped to add the auth and transport settings, so tool
    names, schemas and behaviour are the stdio server's own.
    """
    import inspect
    from mcp.server.fastmcp import FastMCP
    from . import mcp_server

    provider = PassphraseProvider(public_url, state_dir, redirect_hosts,
                                  "to read and change your Setwise workouts and nutrition journal", mode=mode)
    extra = auth_kwargs(public_url, provider, origins)

    def authed(*args, **kwargs):
        return FastMCP(*args, **kwargs, **extra)

    kwargs = {"db_path": str(workout_db), "nutrition_db_path": str(nutrition_db)}
    if "history_db_path" in inspect.signature(mcp_server.create_server).parameters:
        kwargs["history_db_path"] = str(history_db)
    os.environ["WORKOUT_DB"] = str(workout_db)  # nothing may fall back to a default journal
    with mock.patch.object(mcp_server, "FastMCP", authed):
        server = mcp_server.create_server(**kwargs)
    if getattr(server, "_auth_server_provider", None) is not provider:
        raise RuntimeError("Auth was not attached to the Setwise server; refusing to serve.")
    return server, provider


async def serve(app, port: int) -> None:
    import uvicorn

    config = uvicorn.Config(app, host="127.0.0.1", port=port, access_log=False, log_config=None,
                            proxy_headers=False, server_header=False)
    await uvicorn.Server(config).serve()


def _configure_logging() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s",
                        stream=sys.stderr)
    logging.getLogger("uvicorn.access").disabled = True
    logging.getLogger("httpx").setLevel(logging.WARNING)


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(prog="python -m workout.remote_http", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)

    sp = sub.add_parser("set-passphrase", help="Set the sign-in passphrase (prompts; never pass it as an argument).")
    sp.add_argument("--state-dir", type=Path, required=True)

    rv = sub.add_parser("revoke-all", help="Sign out every connection immediately.")
    rv.add_argument("--state-dir", type=Path, required=True)
    rv.add_argument("--mode", choices=("probe", "disposable", "journal"), default="journal",
                    help="Select which server mode to sign out. Defaults to journal.")
    rv.add_argument("--clients", action="store_true", help="Also forget every registered client.")

    sv = sub.add_parser("serve", help="Run the HTTP server on 127.0.0.1.")
    sv.add_argument("--state-dir", type=Path, required=True)
    sv.add_argument("--public-url", required=True, help="https://host:port as clients see it")
    sv.add_argument("--port", type=int, default=8767)
    sv.add_argument("--probe", action="store_true", help="Serve only the harmless ping tool.")
    sv.add_argument("--redirect-host", action="append", default=[], help="Allowed https redirect host (repeatable).")
    sv.add_argument("--any-https-redirect", action="store_true",
                    help="Probe only: accept any https redirect host and log it.")
    sv.add_argument("--allow-origin", action="append", default=[], help="Extra allowed Origin (repeatable).")
    sv.add_argument("--workout-db", type=Path, help="Full mode: workout journal path (required).")
    sv.add_argument("--nutrition-db", type=Path, help="Full mode: nutrition journal path (required).")
    sv.add_argument("--history-db", type=Path, help="Full mode: history journal path (required).")
    mode = sv.add_mutually_exclusive_group()
    mode.add_argument("--disposable", action="store_true",
                      help="Full mode on test databases: refuses any existing journal not created as disposable.")
    mode.add_argument("--real-journal", action="store_true",
                      help="Full mode on the owner's real journal. Use only after the disposable checks pass.")

    args = parser.parse_args(argv)
    if args.command == "set-passphrase":
        first = getpass.getpass("New Setwise remote passphrase (12+ characters): ")
        if first != getpass.getpass("Repeat it: "):
            raise SystemExit("Passphrases did not match; nothing changed.")
        try:
            write_passphrase(args.state_dir / "passphrase.json", first)
        except ValueError as e:
            raise SystemExit(str(e))
        print("Saved. Restart the server for it to take effect.")
        return
    if args.command == "revoke-all":
        counts = revoke_all(args.state_dir, clients=args.clients, mode=args.mode)
        print("Revoked: " + ", ".join(f"{k}={v}" for k, v in counts.items()))
        return

    if urlparse(args.public_url).scheme != "https":
        raise SystemExit("--public-url must be the https:// address clients use.")
    if not (args.state_dir / "passphrase.json").exists():
        raise SystemExit("No passphrase yet. Run set-passphrase first.")
    if args.any_https_redirect and not args.probe:
        raise SystemExit("--any-https-redirect is for the probe only.")
    redirect_hosts = None if args.any_https_redirect else set(args.redirect_host)
    if args.probe:
        _configure_logging()
        server, provider = probe_server(args.public_url, args.state_dir, redirect_hosts, args.allow_origin)
    else:
        dbs = [args.workout_db, args.nutrition_db, args.history_db]
        if not all(dbs):
            raise SystemExit("Full mode needs --workout-db, --nutrition-db and --history-db.")
        if not (args.disposable or args.real_journal):
            raise SystemExit("Full mode needs --disposable or --real-journal.")
        if not redirect_hosts:
            raise SystemExit("Full mode needs at least one --redirect-host.")
        dbs = [p.expanduser().resolve() for p in dbs]
        if args.disposable:
            check_disposable(dbs)
        else:
            for path in dbs:
                if not path.is_file():
                    raise SystemExit(f"Real journal database must already exist: {path}")
        _configure_logging()
        server, provider = full_server(args.public_url, args.state_dir, redirect_hosts, args.allow_origin,
                                       *dbs, mode="disposable" if args.disposable else "journal")
    asyncio.run(serve(build_app(server, provider), args.port))


if __name__ == "__main__":
    main()
