"""Remote HTTP sign-in: real uvicorn on 127.0.0.1, real OAuth flow, no network."""
import asyncio
import base64
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlparse

import httpx
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from workout import remote_http

ROOT = Path(__file__).resolve().parent.parent
PASSPHRASE = "correct horse battery staple"


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def revoke_all_subprocess(state_dir):
    """Run revoke-all the way Sam would: a separate process."""
    subprocess.run([sys.executable, "-m", "workout.remote_http", "revoke-all", "--state-dir", str(state_dir),
                    "--mode", "probe"],
                   cwd=ROOT, check=True, capture_output=True)


class ServerHarness(unittest.IsolatedAsyncioTestCase):
    redirect_hosts = {"grok.example"}

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tmp.name) / "remote"
        remote_http.write_passphrase(self.state_dir / "passphrase.json", PASSPHRASE)
        self.log = io.StringIO()
        self.handler = logging.StreamHandler(self.log)
        # Capture everything the server side logs, even at DEBUG; skip the test's own HTTP client.
        self.handler.addFilter(lambda r: not r.name.startswith(("httpx", "httpcore", "mcp.client")))
        root = logging.getLogger()
        self.old_level = root.level
        root.setLevel(logging.DEBUG)
        root.addHandler(self.handler)
        port = free_port()
        self.base = f"http://127.0.0.1:{port}"
        server, self.provider = self.make_server()
        app = remote_http.build_app(server, self.provider)
        config = uvicorn.Config(app, host="127.0.0.1", port=port, access_log=False, log_config=None)
        self.server = uvicorn.Server(config)
        self.task = asyncio.create_task(self.server.serve())
        while not self.server.started:
            await asyncio.sleep(0.02)
        self.http = httpx.AsyncClient(base_url=self.base, follow_redirects=False)

    async def asyncTearDown(self):
        await self.http.aclose()
        self.server.should_exit = True
        await self.task
        root = logging.getLogger()
        root.removeHandler(self.handler)
        root.setLevel(self.old_level)
        self.tmp.cleanup()

    # -- helpers
    def make_server(self):
        return remote_http.probe_server(self.base, self.state_dir, self.redirect_hosts, [])

    async def register(self, auth_method="client_secret_post", redirect="https://grok.example/callback"):
        r = await self.http.post("/register", json={
            "redirect_uris": [redirect], "token_endpoint_auth_method": auth_method,
            "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
            "client_name": "Test Bot"})
        return r

    async def start_login(self, client):
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        state = secrets.token_urlsafe(16)
        r = await self.http.get("/authorize", params={
            "response_type": "code", "client_id": client["client_id"],
            "redirect_uri": client["redirect_uris"][0], "code_challenge": challenge,
            "code_challenge_method": "S256", "state": state, "scope": "setwise",
            "resource": f"{self.base}/mcp"})
        self.assertEqual(r.status_code, 302, r.text)
        req = parse_qs(urlparse(r.headers["location"]).query)["req"][0]
        return {"verifier": verifier, "challenge": challenge, "state": state, "req": req}

    async def submit_login(self, req, passphrase=PASSPHRASE):
        return await self.http.post("/login", content=f"req={req}&passphrase={passphrase.replace(' ', '+')}",
                                    headers={"content-type": "application/x-www-form-urlencoded"})

    async def token(self, client, **form):
        body = {"client_id": client["client_id"], **form}
        if client.get("client_secret"):
            body["client_secret"] = client["client_secret"]
        return await self.http.post("/token", data=body)

    async def sign_in(self, client):
        login = await self.start_login(client)
        r = await self.submit_login(login["req"])
        self.assertEqual(r.status_code, 302, r.text)
        query = parse_qs(urlparse(r.headers["location"]).query)
        self.assertEqual(query["state"][0], login["state"])
        code = query["code"][0]
        r = await self.token(client, grant_type="authorization_code", code=code,
                             redirect_uri=client["redirect_uris"][0], code_verifier=login["verifier"],
                             resource=f"{self.base}/mcp")
        self.assertEqual(r.status_code, 200, r.text)
        return r.json(), login, code

    async def ping(self, access_token):
        async with httpx.AsyncClient(headers={"Authorization": f"Bearer {access_token}"}) as http:
            async with streamable_http_client(f"{self.base}/mcp", http_client=http) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    result = await session.call_tool("ping", {})
                    return result.content[0].text

    def state_text(self):
        return self.provider.store.path.read_text()

    def state(self):
        return json.loads(self.state_text())


class RemoteHTTPTests(ServerHarness):
    # -- tests
    async def test_full_flow_keeps_secrets_out_of_logs_and_state(self):
        client = (await self.register()).json()
        tokens, login, code = await self.sign_in(client)
        self.assertEqual(await self.ping(tokens["access_token"]), "pong from Setwise probe")
        r = await self.token(client, grant_type="refresh_token", refresh_token=tokens["refresh_token"])
        self.assertEqual(r.status_code, 200, r.text)
        refreshed = r.json()
        self.assertEqual(await self.ping(refreshed["access_token"]), "pong from Setwise probe")

        secret_values = [client["client_secret"], tokens["access_token"], tokens["refresh_token"],
                         refreshed["access_token"], refreshed["refresh_token"], code, login["req"],
                         login["state"], login["verifier"], login["challenge"], PASSPHRASE]
        logs = self.log.getvalue()
        self.assertIn("POST /token 200", logs)
        for value in secret_values:
            self.assertNotIn(value, logs)
        for marker in ("code=", "state=", "code_challenge", "code_verifier", "client_secret=", "Bearer ", "req="):
            self.assertNotIn(marker, logs)
        text = self.state_text()
        for value in secret_values:
            self.assertNotIn(value, text)
        stored = self.state()["clients"][client["client_id"]]["client_secret"]
        self.assertTrue(stored.startswith("sha256:"))
        mode = self.provider.store.path.stat().st_mode & 0o777
        self.assertEqual(mode, 0o600)

    async def test_probe_credentials_are_not_valid_for_full_mode(self):
        client = (await self.register()).json()
        tokens, _, _ = await self.sign_in(client)
        state_db = self.state_dir / "workouts.sqlite3"
        nutrition_db = self.state_dir / "nutrition.sqlite3"
        for mode in ("disposable", "journal"):
            _, provider = remote_http.full_server(
                self.base, self.state_dir, self.redirect_hosts, [],
                state_db, nutrition_db, state_db, mode=mode,
            )
            self.assertIsNone(await provider.get_client(client["client_id"]))
            self.assertIsNone(await provider.load_access_token(tokens["access_token"]))

    async def test_client_secret_is_checked_against_hash(self):
        client = (await self.register()).json()
        _, login, code = await self.sign_in(client)  # right secret works (inside sign_in)
        login = await self.start_login(client)
        r = await self.submit_login(login["req"])
        code = parse_qs(urlparse(r.headers["location"]).query)["code"][0]
        base = {"grant_type": "authorization_code", "code": code, "redirect_uri": client["redirect_uris"][0],
                "code_verifier": login["verifier"]}
        for secret in ("wrong", remote_http.SECRET_PREFIX + remote_http._hash(client["client_secret"])):
            r = await self.http.post("/token", data={"client_id": client["client_id"], "client_secret": secret, **base})
            self.assertEqual(r.status_code, 401, r.text)
        r = await self.http.post("/token", data={"client_id": client["client_id"], **base})
        self.assertEqual(r.status_code, 401, r.text)

    async def test_public_pkce_client_and_redirect_allow_list(self):
        r = await self.register(redirect="https://evil.example/callback")
        self.assertEqual(r.status_code, 400)
        self.assertIn("redirect_uri host=evil.example", self.log.getvalue())
        client = (await self.register(auth_method="none")).json()
        self.assertNotIn("client_secret", client)
        tokens, _, _ = await self.sign_in(client)
        self.assertEqual(await self.ping(tokens["access_token"]), "pong from Setwise probe")

    async def test_wrong_passphrase_issues_nothing(self):
        client = (await self.register()).json()
        login = await self.start_login(client)
        r = await self.submit_login(login["req"], "not the passphrase at all")
        self.assertEqual(r.status_code, 401)
        self.assertEqual(self.state()["codes"], {})

    async def test_revoke_all_signs_out_immediately(self):
        client = (await self.register()).json()
        tokens, _, _ = await self.sign_in(client)
        self.assertEqual(await self.ping(tokens["access_token"]), "pong from Setwise probe")
        revoke_all_subprocess(self.state_dir)
        r = await self.http.post("/mcp", json={}, headers={"Authorization": f"Bearer {tokens['access_token']}"})
        self.assertEqual(r.status_code, 401)
        r = await self.token(client, grant_type="refresh_token", refresh_token=tokens["refresh_token"])
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["error"], "invalid_grant")

    async def test_refresh_in_flight_cannot_restore_revoked_grant(self):
        client = (await self.register()).json()
        tokens, _, _ = await self.sign_in(client)
        original = self.provider.load_refresh_token

        async def load_then_revoke(*args):
            loaded = await original(*args)
            self.assertIsNotNone(loaded)  # the refresh token was valid when the request started
            revoke_all_subprocess(self.state_dir)
            return loaded

        with mock.patch.object(self.provider, "load_refresh_token", load_then_revoke):
            r = await self.token(client, grant_type="refresh_token", refresh_token=tokens["refresh_token"])
        self.assertEqual(r.status_code, 400, r.text)
        self.assertEqual(r.json()["error"], "invalid_grant")
        state = self.state()
        self.assertEqual((state["access"], state["refresh"]), ({}, {}))

    async def test_code_issued_before_revoke_cannot_be_exchanged(self):
        client = (await self.register()).json()
        login = await self.start_login(client)
        r = await self.submit_login(login["req"])
        code = parse_qs(urlparse(r.headers["location"]).query)["code"][0]
        original = self.provider.load_authorization_code

        async def load_then_revoke(*args):
            loaded = await original(*args)
            self.assertIsNotNone(loaded)
            revoke_all_subprocess(self.state_dir)
            return loaded

        with mock.patch.object(self.provider, "load_authorization_code", load_then_revoke):
            r = await self.token(client, grant_type="authorization_code", code=code,
                                 redirect_uri=client["redirect_uris"][0], code_verifier=login["verifier"])
        self.assertEqual(r.status_code, 400, r.text)
        state = self.state()
        self.assertEqual((state["access"], state["refresh"]), ({}, {}))

    async def test_login_started_before_revoke_cannot_mint_code(self):
        client = (await self.register()).json()
        login = await self.start_login(client)
        self.assertEqual((await self.http.get("/login", params={"req": login["req"]})).status_code, 200)
        revoke_all_subprocess(self.state_dir)
        r = await self.submit_login(login["req"])
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.state()["codes"], {})

    async def test_revoke_during_passphrase_check_cannot_mint_code(self):
        client = (await self.register()).json()
        login = await self.start_login(client)
        real_check = remote_http.check_passphrase

        def check_then_revoke(path, passphrase):
            ok = real_check(path, passphrase)
            self.assertTrue(ok)
            revoke_all_subprocess(self.state_dir)
            return ok

        with mock.patch.object(remote_http, "check_passphrase", check_then_revoke):
            r = await self.submit_login(login["req"])
        self.assertEqual(r.status_code, 400, r.text)
        self.assertNotIn("location", r.headers)
        self.assertEqual(self.state()["codes"], {})


async def tool_catalog(session):
    tools = (await session.list_tools()).tools
    return {t.name: {"inputSchema": t.inputSchema, "outputSchema": t.outputSchema} for t in tools}


class FullServerTests(ServerHarness):
    """Full mode: the real Setwise tools behind the same sign-in, on explicit test databases."""

    def make_server(self):
        self.db_dir = Path(self.tmp.name) / "db"
        self.dbs = [self.db_dir / "workouts.sqlite3", self.db_dir / "nutrition.sqlite3",
                    self.db_dir / "workouts.sqlite3"]
        remote_http.check_disposable(self.dbs)
        return remote_http.full_server(self.base, self.state_dir, self.redirect_hosts, [], *self.dbs)

    async def session_call(self, access_token, fn):
        async with httpx.AsyncClient(headers={"Authorization": f"Bearer {access_token}"}) as http:
            async with streamable_http_client(f"{self.base}/mcp", http_client=http) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    return await fn(session)

    async def test_same_tools_and_schemas_as_stdio_server(self):
        from workout.mcp_server import create_server
        from mcp.shared.memory import create_connected_server_and_client_session
        with tempfile.TemporaryDirectory() as other:
            plain = create_server(str(Path(other) / "w.sqlite3"), str(Path(other) / "n.sqlite3"))
            async with create_connected_server_and_client_session(plain._mcp_server) as local:
                expected = await tool_catalog(local)
        client = (await self.register()).json()
        tokens, _, _ = await self.sign_in(client)
        actual = await self.session_call(tokens["access_token"], tool_catalog)
        self.assertGreater(len(expected), 5)
        self.assertEqual(actual, expected)

    async def test_requires_sign_in(self):
        r = await self.http.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                                 headers={"accept": "application/json, text/event-stream"})
        self.assertEqual(r.status_code, 401)

    async def test_writes_land_in_the_named_database_only(self):
        client = (await self.register()).json()
        tokens, _, _ = await self.sign_in(client)

        async def start(session):
            r = await session.call_tool("start_session", {"request_id": "http-test-0001", "title": "HTTP test"})
            self.assertFalse(r.isError, r.content)
            r = await session.call_tool("workout_state", {})
            return r.structuredContent or json.loads(r.content[0].text)

        state = await self.session_call(tokens["access_token"], start)
        self.assertEqual(state["active_session"]["title"], "HTTP test")
        from workout.store import Store
        self.assertEqual(Store(str(self.dbs[0])).state()["active_session"]["title"], "HTTP test")
        self.assertTrue((self.db_dir / remote_http.DISPOSABLE_MARKER).exists())


class ProbeCommandTests(unittest.TestCase):
    def serve(self, temp, *extra):
        cmd = [sys.executable, "-m", "workout.remote_http", "serve", "--state-dir", temp,
               "--public-url", "https://example.test:8443", *extra]
        return subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=30)

    def test_serve_refuses_unsafe_full_mode_and_missing_passphrase(self):
        with tempfile.TemporaryDirectory() as temp:
            self.assertIn("No passphrase", self.serve(temp, "--probe").stderr)
            remote_http.write_passphrase(Path(temp) / "passphrase.json", PASSPHRASE)
            self.assertIn("needs --workout-db", self.serve(temp).stderr)
            dbs = ["--workout-db", f"{temp}/d/w", "--nutrition-db", f"{temp}/d/n", "--history-db", f"{temp}/d/w"]
            self.assertIn("--disposable or --real-journal", self.serve(temp, *dbs).stderr)
            self.assertIn("--redirect-host", self.serve(temp, *dbs, "--disposable").stderr)
            self.assertIn("probe only", self.serve(temp, *dbs, "--disposable", "--any-https-redirect").stderr)
            real = self.serve(temp, *dbs, "--real-journal", "--redirect-host", "grok.example")
            self.assertIn("Real journal database must already exist", real.stderr)
            self.assertFalse(Path(temp, "d").exists())

    def test_disposable_refuses_an_existing_journal(self):
        with tempfile.TemporaryDirectory() as temp:
            real = Path(temp) / "real"
            real.mkdir()
            (real / "workouts.sqlite3").write_bytes(b"journal")
            with self.assertRaises(SystemExit):
                remote_http.check_disposable([real / "workouts.sqlite3", real / "n.sqlite3"])
            self.assertFalse((real / remote_http.DISPOSABLE_MARKER).exists())
            fresh = [Path(temp) / "test" / "w.sqlite3", Path(temp) / "test" / "n.sqlite3"]
            remote_http.check_disposable(fresh)
            fresh[0].write_bytes(b"x")
            remote_http.check_disposable(fresh)  # restart of a disposable folder is fine

    def test_revoke_all_command_reports_counts(self):
        with tempfile.TemporaryDirectory() as temp:
            r = subprocess.run([sys.executable, "-m", "workout.remote_http", "revoke-all", "--state-dir", temp,
                                "--clients"], cwd=ROOT, capture_output=True, text=True, check=True)
            self.assertIn("access=0", r.stdout)
            self.assertIn("clients=0", r.stdout)
            mode = (Path(temp) / "journal-oauth-state.json").stat().st_mode & 0o777
            self.assertEqual(mode, 0o600)


if __name__ == "__main__":
    unittest.main()
