"""Exercise sign-in, simulated app approval, read-only lock and API collection in real headless Chromium.

A local HTTPS fixture plays both BNZ hosts. It is synthetic: it never contacts BNZ.
"""
import base64
import hashlib
import json
import os
import ssl
import subprocess
import tempfile
import threading
import unittest
from contextlib import contextmanager
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qsl, urlsplit

from playwright.sync_api import sync_playwright

import fixtures as fx
import headless
from records import NZ, read

LOGIN_HOST, CLIENT_HOST, API_HOST = "login.fixture.bnz.co.nz", "www.fixture.bnz.co.nz", "api.fixture.bnz.co.nz"
FLAGS_HOST = "app.launchdarkly.com"  # Mapped to the local fixture; never contacted.
LOGIN_URL, CLIENT_URL = f"https://{LOGIN_HOST}/auth/personal-login", f"https://{CLIENT_HOST}/client"
# Mirrors BNZ's real structure: the whole <main>, including the form and fine print, is aria-live.
LOGIN = """<main aria-live="assertive"><div role="status">Update your app to keep using two-step authentication</div>
<form id="f"><h1>Welcome</h1><label>Access number<input name="principal" autocomplete="username"></label>
<label>Password<input name="credentials" type="password"></label><button type="button">Show</button>
<p>We've added a new security feature.</p><button type="submit">Log in</button></form><p id="msg"></p>
<div aria-live="assertive" id="live"></div></main>
<script>document.getElementById('f').onsubmit = e => { e.preventDefault();
  const v = document.querySelector('[name=principal]').value;
  if (v === 'stall') { document.querySelector('h1').textContent = 'Check your BNZ app'; return; }
  if (v !== 'synthetic' && v !== 'decline') { const m = document.getElementById('msg'); m.setAttribute('role','alert'); m.textContent = 'Incorrect details'; return; }
  location.href = 'https://""" + CLIENT_HOST + """/client/mfa?mode=' + (v === 'decline' ? 'decline' : 'approve'); };</script>"""

# The flow captured from a real BNZ sign-in: /client/mfa polls the app request's state on the
# API host until "authenticated", then the login host's foyer loads LaunchDarkly flags before
# sending the browser to /ib/app, which redirects to /client where the web client loads data.
MFA = """<main><h1>Check your BNZ app</h1></main><script>
fetch('/ib/api/accounts', {headers: {'X-API-Client-ID': 'YouMoney', 'BNZAPI-Request-Id': '00-x'}});
const mode = new URLSearchParams(location.search).get('mode');
const poll = async () => {
  const r = await (await fetch('https://""" + API_HOST + """/v2/multichannelauthentications/req1?mode=' + mode)).json();
  if (r.state === 'authenticated') location.href = 'https://""" + LOGIN_HOST + """/foyer/code';
  else if (r.state === 'requested') setTimeout(poll, 300);
};
poll();</script>"""
FOYER = """<main>Signing you in</main><script>
fetch('https://""" + FLAGS_HOST + """/sdk/goals/x').then(r => r.json()).then(() => location.href = 'https://""" + CLIENT_HOST + """/ib/app');
</script>"""
# BNZ's real web client is several megabytes of script; this one hogs its page for 25 s after
# loading, so a collector that works inside the web client's page would stall.
# Like BNZ's: right after sign-in it opens a third-party messaging websocket (atomic.io).
# With Playwright websocket routing this froze the whole worker, live and here.
APP = """<main>Synthetic client</main><script>
try { new WebSocket('wss://67-3.client-api.atomic.io/socket'); } catch (e) {}
fetch('/ib/api/user', {headers: {'X-API-Client-ID': 'YouMoney', 'BNZAPI-Request-Id': '00-x'}})
  .then(() => setTimeout(() => { const t = Date.now(); while (Date.now() - t < 25000) {} }, 100));</script>"""


class Bank(BaseHTTPRequestHandler):
    state = None

    def reply(self, status, body, ctype="application/json", headers=()):
        payload = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        for k, v in headers:
            self.send_header(k, v)
        try:
            self.end_headers()
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionError):
            pass  # The client gave up, e.g. the collector's request time limit.

    def do_POST(self):
        self.state["writes"] += 1
        self.reply(200, {"ok": True})

    do_PUT = do_DELETE = do_POST

    def do_GET(self):
        url = urlsplit(self.path)
        self.state.setdefault("agents", set()).add((self.headers.get("User-Agent") or "", url.path))
        host = (self.headers.get("Host") or "").split(":")[0]
        if host == LOGIN_HOST and url.path == "/auth/personal-login":
            return self.reply(200, LOGIN, "text/html")
        if host == LOGIN_HOST and url.path == "/foyer/code":
            return self.reply(200, FOYER, "text/html")
        cors = [("Access-Control-Allow-Origin", "*")]
        if host == FLAGS_HOST:
            self.state["flags"] = self.state.get("flags", 0) + 1
            return self.reply(200, [], headers=cors)
        if host == API_HOST and url.path.startswith("/v2/multichannelauthentications/"):
            polls = self.state["polls"] = self.state.get("polls", 0) + 1
            final = "declined" if dict(parse_qsl(url.query)).get("mode") == "decline" else "authenticated"
            return self.reply(200, {"action": "login", "state": "requested" if polls < 4 else final,
                                    "type": "retailBanking"}, headers=cors)
        if host != CLIENT_HOST:
            return self.reply(404, "", "text/plain")
        if url.path == "/robots.txt":
            return self.reply(200, "User-agent: *", "text/plain")
        if url.path == "/client/mfa":
            busy = "<script>{ const t = Date.now(); while (Date.now() - t < 8000) {} }</script>" if self.state.get("mfa_busy") else ""
            return self.reply(200, MFA + busy, "text/html")
        if url.path == "/ib/app":
            return self.reply(302, "", "text/plain", [("Location", "/client"),
                              ("Set-Cookie", "session=approved; Path=/; Secure; HttpOnly; SameSite=Lax")])
        if url.path == "/client":
            return self.reply(200, APP, "text/html",
                              [("Set-Cookie", "session=approved; Path=/; Secure; HttpOnly; SameSite=Lax")])
        if url.path == "/slow":
            import time
            time.sleep(12)
            return self.reply(200, {"late": True})
        if url.path == "/ib/app/logout":
            self.state["logout"] += 1
            return self.reply(200, "Logged out", "text/html", [("Set-Cookie", "session=; Path=/; Max-Age=0")])
        if url.path.startswith("/ib/api/"):
            if "session=approved" not in (self.headers.get("Cookie") or ""):
                return self.reply(401, {"error": "unauthenticated"})
            if self.headers.get("X-API-Client-ID") != "YouMoney" or not self.headers.get("BNZAPI-Request-Id", "").startswith("00-"):
                return self.reply(400, {"error": "headers"})
            if url.path == "/ib/api/user":
                return self.reply(200, {"accessNumber": "synthetic"})
            result = self.state["bank"].api(url.path, dict(parse_qsl(url.query)))
            headers = [("bnzapi-total-item-count", result["total"])] if result.get("total") else []
            return self.reply(result["status"], result["body"], headers=headers)
        self.reply(404, "", "text/plain")

    def log_message(self, *args):
        pass


def tunnel(target_port):
    """A local CONNECT proxy that sends every host to the fixture, for both Chromium and
    Playwright's request client (which does not use Chromium's host mapping)."""
    import socket
    import socketserver

    class Tunnel(socketserver.BaseRequestHandler):
        def handle(self):
            head = b""
            while b"\r\n\r\n" not in head:
                chunk = self.request.recv(4096)
                if not chunk:
                    return
                head += chunk
            if not head.startswith(b"CONNECT "):
                return self.request.sendall(b"HTTP/1.1 405 Method Not Allowed\r\n\r\n")
            host = head.split(b" ")[1].decode().rsplit(":", 1)[0]
            if host not in (LOGIN_HOST, CLIENT_HOST, API_HOST, FLAGS_HOST):
                return self.request.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")  # e.g. Chromium's own Google services
            upstream = socket.create_connection(("127.0.0.1", target_port))
            self.request.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")

            def pipe(src, dst):
                try:
                    while data := src.recv(65536):
                        dst.sendall(data)
                except OSError:
                    pass
                finally:
                    for sock in (src, dst):
                        try:
                            sock.shutdown(socket.SHUT_RDWR)
                        except OSError:
                            pass

            threading.Thread(target=pipe, args=(upstream, self.request), daemon=True).start()
            pipe(self.request, upstream)

    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Tunnel)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class FixtureBrowser:
    """Contexts reach the fixture through the tunnel; certificate checks are relaxed only
    here, for the ephemeral fixture certificate."""

    def __init__(self, browser, proxy):
        self.browser, self.proxy = browser, proxy

    def new_context(self, **options):
        return self.browser.new_context(proxy={"server": self.proxy}, ignore_https_errors=True, **options)


class BrowserTests(unittest.TestCase):
    @contextmanager
    def fixture_browser(self):
        with tempfile.TemporaryDirectory() as temp, sync_playwright() as p:
            key, cert = Path(temp) / "key.pem", Path(temp) / "cert.pem"
            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                            "-subj", "/CN=fixture.bnz.co.nz", "-addext", f"subjectAltName=DNS:{LOGIN_HOST},DNS:{CLIENT_HOST},DNS:{API_HOST},DNS:{FLAGS_HOST}",
                            "-keyout", str(key), "-out", str(cert)],
                           check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            Bank.state = {"writes": 0, "logout": 0, "bank": fx.FakeBank(datetime.now(NZ).date())}
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), Bank)
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.load_cert_chain(cert, key)
            httpd.socket = tls.wrap_socket(httpd.socket, server_side=True)
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            self.addCleanup(httpd.server_close)
            self.addCleanup(httpd.shutdown)
            # Trust only this ephemeral fixture key; production never disables certificate checks.
            public_key = subprocess.check_output(["openssl", "x509", "-in", str(cert), "-pubkey", "-noout"])
            spki = subprocess.check_output(["openssl", "pkey", "-pubin", "-outform", "DER"], input=public_key)
            pin = base64.b64encode(hashlib.sha256(spki).digest()).decode()
            proxy = tunnel(httpd.server_port)
            self.addCleanup(proxy.server_close)
            self.addCleanup(proxy.shutdown)
            import refresh
            browser = p.chromium.launch(headless=True, executable_path=os.getenv("CHROMIUM_PATH") or None,
                                        args=[a for a in refresh.CHROMIUM_ARGS if not a.startswith("--host-resolver-rules")]
                                        + [f"--ignore-certificate-errors-spki-list={pin}"])  # The tunnel admits only fixture hosts.
            proxy_url = f"http://127.0.0.1:{proxy.server_address[1]}"
            unverified = ssl.create_default_context()
            unverified.check_hostname, unverified.verify_mode = False, ssl.CERT_NONE  # Fixture certificate only.

            def opener(jar):
                import urllib.request
                return urllib.request.build_opener(urllib.request.ProxyHandler({"https": proxy_url}),
                                                   urllib.request.HTTPCookieProcessor(jar), headless._NoRedirect(),
                                                   urllib.request.HTTPSHandler(context=unverified))
            try:
                with patch.object(headless, "_opener", opener):
                    yield FixtureBrowser(browser, proxy_url)
            finally:
                browser.close()

    def test_sign_in_approval_and_read_only_collection(self):
        statuses = []
        with self.fixture_browser() as browser, tempfile.TemporaryDirectory() as data, \
                patch.object(headless, "secret", return_value="synthetic"), \
                patch.dict(os.environ, BNZ_DATA_DIR=data, BNZ_CONFIG=str(Path(data) / "none.json")):
            import refresh

            @contextmanager
            def launch():
                ctx = browser.new_context(**refresh.context_options())
                try:
                    yield ctx
                finally:
                    ctx.close()

            def login(ctx, status):
                def record(state, **kw):
                    statuses.append(state)
                    status(state, **kw)
                session = headless.login(ctx, record, LOGIN_URL, CLIENT_URL)
                # BNZ's own tabs are closed, and the browser cannot send a write, even from page script.
                self.assertEqual([urlsplit(t.url).path for t in ctx.pages], ["/robots.txt"])  # Only the quiet reading tab.
                tab = ctx.new_page()
                headless.identify(ctx, tab)
                tab.goto(f"https://{CLIENT_HOST}/robots.txt")
                outcome = tab.evaluate("fetch('/ib/api/payments', {method: 'POST'}).then(() => 'sent', () => 'blocked')")
                self.assertEqual(outcome, "blocked")
                tab.close()
                with self.assertRaises(Exception):
                    session.api("/ib/api/payments", {})
                return session

            refresh.run(90, login=login, launch=launch)
            status = refresh.public_status()
            self.assertEqual(status["state"], "complete", status)
            self.assertIn("waiting_for_bnz_login", statuses)
            self.assertGreaterEqual(Bank.state["polls"], 4)
            self.assertGreaterEqual(Bank.state.get("flags", 0), 1, "foyer needs LaunchDarkly reads")
            import store
            from datetime import date
            self.assertEqual(sorted(store.accounts()), ["credit-card", "home-loan", "household-bills", "synthetic-online-saver"])
            self.assertEqual(len(store.ledger("household-bills", date.min, date.max)["rows"]), 154)
            self.assertEqual(store.upcoming("household-bills")["payments"][0]["payee"], "Synthetic Insurer")
            self.assertEqual(Bank.state["writes"], 0)
            self.assertEqual(Bank.state["logout"], 1)
            # Every request keeps Chromium's real identity and carries the honest BNZ MCP Server tag.
            # (Chromium fetches favicons itself, outside the page's identity.)
            for agent, path in Bank.state["agents"]:
                if path == "/favicon.ico":
                    continue
                self.assertIn("Chrome/", agent, path)
                self.assertTrue(agent.endswith(headless.CLIENT_TAG), f"{path}: {agent}")
            run = refresh.diagnostics()["recent_runs"][0]
            self.assertEqual(run["blocked_write_requests"], 1)
            self.assertEqual(run["second_factor"], "AUTHENTICATED_POST_LOGIN")

    def test_declined_app_request_fails_fast(self):
        import time
        steps = []
        with self.fixture_browser() as browser, patch.object(headless, "secret", return_value="decline"):
            ctx = browser.new_context(service_workers="block")
            began = time.monotonic()
            with self.assertRaises(headless.CollectionError) as caught:
                headless.login(ctx, lambda state, **kw: steps.append(kw.get("approval_state")), LOGIN_URL, CLIENT_URL)
            self.assertEqual(caught.exception.code, "approval_declined")
            self.assertIn("declined", caught.exception.message)
            self.assertLess(time.monotonic() - began, 20)
            self.assertIn("requested", steps)
            ctx.close()

    def test_declined_sign_in_is_reported(self):
        with self.fixture_browser() as browser, patch.object(headless, "secret", return_value="wrong"):
            ctx = browser.new_context(service_workers="block")
            with self.assertRaises(headless.CollectionError) as caught:
                headless.login(ctx, lambda *a, **kw: None, LOGIN_URL, CLIENT_URL)
            self.assertEqual(caught.exception.code, "login_declined")
            self.assertIn("Incorrect details", caught.exception.message)
            ctx.close()

    def test_stalled_bank_request_is_cut_off(self):
        import time
        with self.fixture_browser() as browser:
            ctx = browser.new_context(service_workers="block")
            bank = headless.BankClient(ctx, CLIENT_URL)
            began = time.monotonic()
            result = bank.get("/slow", timeout=3)
            self.assertEqual(result["status"], -1)
            self.assertLess(time.monotonic() - began, 6)
            self.assertEqual(bank.get("/ib/api/accounts")["status"], 401)
            with self.assertRaises(headless.CollectionError):
                headless.BankClient(ctx, "https://example.com/client").get("/ib/api/accounts")
            ctx.close()

    def test_busy_bnz_page_cannot_stall_sign_in(self):
        # Live failure: BNZ's MFA page (its full web client) kept the renderer busy, and a
        # check run inside a page never returned. Reads no longer go through any page.
        import time
        with self.fixture_browser() as browser, patch.object(headless, "secret", return_value="synthetic"):
            ctx = browser.new_context(service_workers="block")
            began = time.monotonic()
            Bank.state["mfa_busy"] = True
            session = headless.login(ctx, lambda *a, **k: None, LOGIN_URL, CLIENT_URL)
            self.assertEqual(session.api("/ib/api/accounts", {})["status"], 200)
            self.assertLess(time.monotonic() - began, 60)
            ctx.close()

    def test_frozen_page_cannot_stall_the_worker(self):
        import time
        with self.fixture_browser() as browser:
            ctx = browser.new_context(service_workers="block")
            page = ctx.new_page()
            page.goto(f"https://{CLIENT_HOST}/robots.txt")
            ctx.add_cookies([{"name": "session", "value": "approved", "url": f"https://{CLIENT_HOST}/"}])
            self.assertEqual(headless.run_js(page, "(x) => x * 2", 21), 42)
            result = headless.run_js(page, headless.FETCH, ["/ib/api/accounts", {}])
            self.assertEqual((result["status"], len(result["body"]["accountList"])), (200, 5))
            # Block the page's main thread, as a frozen or mid-navigation document would.
            page.evaluate("setTimeout(() => { const t = Date.now(); while (Date.now() - t < 15000) {} }, 0)")
            page.wait_for_timeout(200)
            began = time.monotonic()
            with self.assertRaises(headless.PageTimeout):
                headless.run_js(page, headless.FETCH, ["/ib/api/accounts", {}], 2000)
            self.assertLess(time.monotonic() - began, 6)
            ctx.close()

    def test_approval_timeout_reports_login_page_state(self):
        with self.fixture_browser() as browser, patch.object(headless, "secret", return_value="stall"), \
                patch.object(headless, "APPROVAL_SECONDS", 3):
            ctx = browser.new_context(service_workers="block")
            with self.assertRaises(headless.CollectionError) as caught:
                headless.login(ctx, lambda *a, **kw: None, LOGIN_URL, CLIENT_URL)
            self.assertEqual(caught.exception.code, "approval_timeout")
            self.assertIn("tab login.fixture.bnz.co.nz/auth/personal-login", caught.exception.message)
            self.assertIn("Check your BNZ app", caught.exception.message)
            self.assertNotIn("stall", caught.exception.message)
            ctx.close()


if __name__ == "__main__":
    unittest.main()
