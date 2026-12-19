"""Normal BNZ sign-in with BNZ app approval, then a GET-only session for reading data.

The worker types the account holder's own access number and password into BNZ's
login page once, then waits for the holder to approve the sign-in in the BNZ app.
It never answers or bypasses MFA. Once signed in, every non-GET request from the
browser is blocked, so neither the collector nor the BNZ web client can change
anything at the bank during the collection.
"""
import http.cookiejar
import json
import os
import re
import secrets as random
import ssl
import urllib.error
import urllib.request
from pathlib import Path
from time import monotonic
from urllib.parse import urlencode, urlsplit

from bnz import ALLOWED_PATHS, CLIENT_URL, LOGIN_URL, LOGOUT_PATH, SECOND_FACTOR, CollectionError

# Third-party services BNZ's sign-in pages depend on. Its foyer page loads LaunchDarkly
# feature flags just before moving to Internet Banking (seen in a real sign-in capture).
# Only reads are allowed; every other non-BNZ host stays blocked.
THIRD_PARTY_READS = {"app.launchdarkly.com", "clientsdk.launchdarkly.com", "clientstream.launchdarkly.com"}

# BNZ's MFA page polls this for the app request's state: "requested", then "authenticated".
MFA_STATUS = re.compile(r"^/v2/multichannelauthentications/[^/]+$")
APPROVED_STATES = {"authenticated", "approved"}
WAITING_STATES = {"requested", "pending", "sent", "created"}

# BNZ's web client requests these itself once a session is signed in.
SIGNED_IN_PATHS = {"/ib/api/accounts", "/ib/api/user"}  # The MFA page itself checks second-factor status.

APPROVAL_SECONDS = int(os.environ.get("BNZ_APPROVAL_SECONDS", "180"))

# Honest identification. BNZ's login rejects an unrecognised browser ("Something went wrong"),
# so Chromium's own identity is kept unchanged and an explicit tag is appended to it.
CLIENT_TAG = "BNZ-MCP-Server/1.0 (automated; self-hosted)"


def identify(ctx, page):
    """Append the BNZ MCP Server tag to the page's real Chromium User-Agent."""
    try:
        cdp = ctx.new_cdp_session(page)
        agent = cdp.send("Browser.getVersion")["userAgent"]
        if CLIENT_TAG not in agent:
            agent = f"{agent} {CLIENT_TAG}"
            cdp.send("Emulation.setUserAgentOverride", {"userAgent": agent})
        return agent
    except Exception:
        return None  # Non-Chromium browsers keep their own identity.
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}

# Browser activity seen by this worker; the stall watchdog reports it, to show whether the
# browser was still talking to us when the worker stopped making progress.
ACTIVITY = {"routed": 0, "responses": 0, "last": None}


def _seen(kind):
    ACTIVITY[kind] += 1
    ACTIVITY["last"] = monotonic()

FETCH = """async ([path, params]) => {
  const url = new URL(path, location.origin);
  for (const [k, v] of Object.entries(params || {})) url.searchParams.set(k, v);
  const hex = n => Array.from(crypto.getRandomValues(new Uint8Array(n)), b => b.toString(16).padStart(2, '0')).join('');
  const abort = new AbortController();
  const timer = setTimeout(() => abort.abort(), 10000);
  try {
    const r = await fetch(url.toString(), {method: 'GET', credentials: 'same-origin', cache: 'no-store', redirect: 'manual',
      signal: abort.signal,
      headers: {'Accept': 'application/json', 'X-API-Client-ID': 'YouMoney', 'X-Requested-With': 'XMLHttpRequest',
                'BNZAPI-Request-Id': `00-${hex(16)}-${hex(8)}-01`}});
    const type = r.headers.get('content-type') || '';
    let body = null;
    if (type.includes('json')) { try { body = await r.json(); } catch (e) { body = null; } }
    return {status: r.status, body, total: r.headers.get('bnzapi-total-item-count')};
  } catch (e) {
    return {status: e && e.name === 'AbortError' ? -1 : 0, body: null, total: null};
  } finally {
    clearTimeout(timer);
  }
}"""


class PageTimeout(Exception):
    pass


def run_js(page, script, arg=None, timeout=15000):
    """Evaluate in the page with a hard time limit enforced outside the page.

    A plain page.evaluate can wait forever when BNZ navigates or freezes the
    document mid-call (it did after app approval), so every call goes through
    wait_for_function, whose timeout Playwright enforces even if the page stalls.
    """
    from playwright.sync_api import TimeoutError as PlaywrightTimeout
    wrapped = f"async (arg) => ({{value: await ({script})(arg)}})"
    try:
        handle = page.wait_for_function(wrapped, arg=arg, timeout=timeout, polling=250)
        return handle.json_value()["value"]
    except PlaywrightTimeout:
        raise PageTimeout from None


def bank_url(url):
    u = urlsplit(url)
    return (u.scheme == "https" and (u.hostname == "bnz.co.nz" or (u.hostname or "").endswith(".bnz.co.nz"))
            and not u.username and not u.password and u.port in (None, 443))


def same_origin(a, b):
    return bank_url(a) and bank_url(b) and urlsplit(a).hostname == urlsplit(b).hostname


def secret(name):
    value = os.environ.get(name.upper())
    if value is None:
        value = Path(os.environ.get(name.upper() + "_FILE", str(Path("/run/secrets") / name))).read_text().rstrip("\r\n")
    if not value:
        raise ValueError("Empty mounted BNZ credential.")
    return value


def urls():
    login = os.environ.get("BNZ_LOGIN_URL") or LOGIN_URL
    client = os.environ.get("BNZ_CLIENT_URL") or CLIENT_URL
    if not bank_url(login) or not bank_url(client):
        raise CollectionError("bad_bank_url", "BNZ_LOGIN_URL and BNZ_CLIENT_URL must be BNZ HTTPS addresses.")
    return login, client


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _opener(jar):
    """Python's own HTTP client: a hard socket time limit, no redirects, verified TLS."""
    return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar), _NoRedirect(),
                                       urllib.request.HTTPSHandler(context=ssl.create_default_context()))


class PageBank:
    """Reads BNZ JSON endpoints from a quiet same-site tab (robots.txt: no BNZ scripts),
    with Chromium's own cookies and network stack, as BNZ's web client does."""

    def __init__(self, ctx, client_url, note=lambda *_: None):
        self.client = client_url
        note("open a quiet BNZ tab for reading")
        self.page = ctx.new_page()
        identify(ctx, self.page)
        origin = urlsplit(client_url)._replace(path="/robots.txt", query="", fragment="").geturl()
        self.page.goto(origin, wait_until="domcontentloaded", timeout=15000)

    def get(self, path, params=None, timeout=10):
        try:
            return run_js(self.page, FETCH, [path, params or {}], (timeout + 2) * 1000)
        except PageTimeout:
            return {"status": -1, "body": None, "total": None}


class BankClient:
    """Reads BNZ JSON endpoints with a copy of the browser's signed-in cookies.

    Nothing here goes through the browser or Playwright's driver, so neither BNZ's own
    page scripts nor a wedged browser connection can hold a read past its time limit.
    Cookies BNZ refreshes in its responses are kept for later reads.
    """

    def __init__(self, ctx, client_url, agent=None, note=lambda *_: None):
        self.client, self.agent = client_url, agent
        note("copy signed-in cookies from the browser")
        self.jar = http.cookiejar.CookieJar()
        bnz = [c for c in ctx.cookies() if bank_url("https://" + c["domain"].lstrip(".") + "/")]
        for c in bnz:
            self.jar.set_cookie(http.cookiejar.Cookie(
                0, c["name"], c["value"], None, False, c["domain"], True, c["domain"].startswith("."),
                c.get("path") or "/", True, bool(c.get("secure")), None if c.get("expires", -1) < 0 else int(c["expires"]),
                False, None, None, {}))
        self.opener = _opener(self.jar)

    def get(self, path, params=None, timeout=10):
        url = _api_url(self.client, path, params)
        if not bank_url(url):
            raise CollectionError("blocked_host", "The collector attempted a request outside BNZ.")
        headers = {"Accept": "application/json", "X-API-Client-ID": "YouMoney", "X-Requested-With": "XMLHttpRequest",
                   "BNZAPI-Request-Id": f"00-{random.token_hex(16)}-{random.token_hex(8)}-01", "Referer": self.client}
        if self.agent:
            headers["User-Agent"] = self.agent
        try:
            response = self.opener.open(urllib.request.Request(url, headers=headers, method="GET"), timeout=timeout)
        except urllib.error.HTTPError as error:
            response = error
        except (TimeoutError, OSError) as error:
            timed_out = isinstance(error, TimeoutError) or "timed out" in str(error).casefold()
            return {"status": -1 if timed_out else 0, "body": None, "total": None, "error": type(error).__name__}
        with response:
            try:
                raw = response.read()
            except (TimeoutError, OSError):
                return {"status": -1, "body": None, "total": None}
            body = None
            if "json" in (response.headers.get("Content-Type") or ""):
                try:
                    body = json.loads(raw)
                except ValueError:
                    body = None
            return {"status": response.status if hasattr(response, "status") else response.code, "body": body,
                    "total": response.headers.get("bnzapi-total-item-count")}


def _api_url(client_url, path, params=None):
    query = urlencode(params or {})
    return urlsplit(client_url)._replace(path=path, query=query, fragment="").geturl()


class Session:
    """A signed-in browser page that can only issue whitelisted GETs to BNZ."""

    def __init__(self, bank, guard):
        self.bank, self.guard = bank, guard
        self.calls = 0

    def api(self, path, params):
        if path not in ALLOWED_PATHS:
            raise CollectionError("blocked_path", "The collector attempted an endpoint outside its read-only list.")
        self.calls += 1
        result = self.bank.get(path, params)
        if result["status"] == -1:
            raise CollectionError("bank_timeout", "A BNZ data request took longer than 10 seconds; try again later.")
        if result["status"] in (301, 302, 303, 307, 308, 401, 403, 0) and path != SECOND_FACTOR:
            raise CollectionError("session_ended", f"BNZ ended or refused the signed-in session (HTTP {result['status']}).")
        if result["status"] >= 500:
            raise CollectionError("bank_unavailable", f"BNZ returned HTTP {result['status']}; try again later.")
        return result

    def logout(self):
        self.bank.get(LOGOUT_PATH)


# BNZ marks its whole <main> (form and fine print) aria-live, so only small,
# form-free message elements count, and only text that appeared after submitting.
ALERTS = """() => Array.from(document.querySelectorAll('[role=alert], [aria-live=assertive], [aria-live=polite]'))
  .filter(e => (e.offsetWidth || e.offsetHeight) && !['MAIN', 'BODY', 'FORM', 'SECTION'].includes(e.tagName)
           && !e.querySelector('input, form, button, main'))
  .map(e => (e.innerText || '').split(/\\s+/).join(' ').trim())
  .filter(t => t.length >= 3 && t.length <= 300)"""


def _alerts(page):
    try:
        return run_js(page, ALERTS, None, 3000)
    except Exception:
        return []


def _new_alert(page, baseline):
    for text in _alerts(page):
        if text not in baseline:
            return text[:200]
    return None


def _field(page, *selectors):
    for selector in selectors:
        loc = page.locator(selector)
        if loc.count():
            return loc.first
    raise CollectionError("login_form_changed", "The BNZ login form was not recognised; the collector needs an update.")


def login(ctx, status, login_url=None, client_url=None):
    """Sign in once, wait for BNZ app approval, and return a read-only Session."""
    default_login, default_client = urls()
    login_url, client_url = login_url or default_login, client_url or default_client
    guard = {"locked": False, "blocked": 0}

    def route(r):
        _seen("routed")
        request = r.request
        if not bank_url(request.url):
            if urlsplit(request.url).hostname in THIRD_PARTY_READS and request.method in SAFE_METHODS:
                return r.fallback()
            return r.abort()
        if guard["locked"] and request.method not in SAFE_METHODS:
            guard["blocked"] += 1
            return r.abort()
        return r.fallback()

    # Only BNZ hosts are reachable. Storage is never persisted between refreshes.
    # Websockets are not routed here: Playwright's websocket routing froze the whole worker
    # once BNZ's web client opened its messaging socket. Chromium's own host rules
    # (refresh.CHROMIUM_ARGS) stop websockets, and everything else, reaching non-BNZ hosts.
    ctx.route("**/*", route)
    page = ctx.new_page()
    agent = identify(ctx, page)
    page.set_default_timeout(20000)
    status("starting", step="open BNZ login page")
    response = page.goto(login_url, wait_until="domcontentloaded")
    if response is not None and response.status in (403, 429):
        raise CollectionError("bank_blocked_browser", f"BNZ refused the headless browser (HTTP {response.status}). "
                              "The collector does not disguise automation; try again later.")
    if not bank_url(page.url):
        raise CollectionError("login_redirected", "The BNZ login page redirected outside BNZ.")
    user = _field(page, "input[name=principal]", "input[autocomplete=username]", "#field-principal")
    user.fill(secret("bnz_access_number"))
    password = _field(page, "input[name=credentials]", "input[type=password]")
    if password.get_attribute("type") != "password":
        raise CollectionError("login_form_changed", "The BNZ password field was not recognised.")
    password.fill(secret("bnz_password"))
    if not bank_url(page.url):
        raise CollectionError("login_redirected", "The BNZ login origin changed during sign-in.")
    baseline = set(_alerts(page))
    note = getattr(status, "note", lambda operation: None)
    client_host = urlsplit(client_url).hostname
    signals = {}  # BNZ's own API responses, by path: written by a listener that only reads values.

    approvals = []  # BNZ's own approval-status responses, read later from the main loop.

    def on_response(response):
        _seen("responses")
        u = urlsplit(response.url)
        if u.hostname == client_host and u.path in SIGNED_IN_PATHS:
            signals[u.path] = response.status
        elif bank_url(response.url) and MFA_STATUS.match(u.path) and response.request.method == "GET":
            approvals.append(response)

    ctx.on("response", on_response)
    note("submit BNZ login form")
    _field(page, "form button[type=submit]", "button[type=submit]").click()
    deadline = monotonic() + APPROVAL_SECONDS
    status("waiting_for_bnz_login", step="approve the sign-in in the BNZ app",
           message="Approve the sign-in you initiated in the BNZ app. Do not enter credentials in chat.",
           approval_deadline_seconds=APPROVAL_SECONDS)
    last_report = 0
    probes, seen = {}, {}
    approval, read_upto = None, 0
    next_probe, readers = 0, {}
    while monotonic() < deadline:
        if len(approvals) > read_upto:
            note("read BNZ app approval state")
            latest, read_upto = approvals[-1], len(approvals)
            try:
                state = str((latest.json() or {}).get("state") or "").casefold() or None
            except Exception:
                state = None
            if state and state != approval:
                approval = state
                if state in APPROVED_STATES:
                    status("waiting_for_bnz_login", step="approved in the BNZ app; finishing sign-in",
                           message="Approved. Finishing BNZ sign-in.", approval_state=state, pages=_locations(ctx))
                elif state in WAITING_STATES:
                    status("waiting_for_bnz_login", step="approve the sign-in in the BNZ app",
                           message="BNZ has sent the request to your BNZ app. Approve it there.", approval_state=state)
                else:
                    raise CollectionError("approval_declined", f"The BNZ app request ended as '{state}'. "
                                          "Start another refresh if you want to sign in.")
        # Never call into BNZ's own pages: they redirect, and its web client is heavy enough
        # to block calls into it. Read only addresses and recorded responses here, and do
        # every bank read from a separate quiet page on the same site.
        now = monotonic()
        tabs = list(ctx.pages)
        seen = {id(t): seen[id(t)] if seen.get(id(t), (None,))[0] == t.url else (t.url, now) for t in tabs}
        arrived = any(same_origin(loc, client_url) and not urlsplit(loc).path.startswith("/client/mfa")
                      and now - since >= 1 for loc, since in seen.values())
        signed_in = approval in APPROVED_STATES or any(code == 200 for code in signals.values())
        if (signed_in or arrived) and now >= next_probe:
            next_probe = now + 2
            accounts, bank = {"status": None}, None
            try:
                if readers.get("tab") is None:
                    readers["tab"] = PageBank(ctx, client_url, note)
                note(f"confirm sign-in from a quiet tab on {client_host}")
                accounts = readers["tab"].get("/ib/api/accounts")
                probes["tab"], bank = accounts["status"], readers["tab"]
            except Exception as error:
                probes["tab"] = type(error).__name__
            if accounts.get("status") != 200:
                bank = BankClient(ctx, client_url, agent, note)
                note(f"confirm sign-in with a direct request to {client_host}")
                accounts = bank.get("/ib/api/accounts")
                probes["direct"] = accounts["status"]
            if accounts["status"] == 200 and isinstance(accounts.get("body"), dict):
                guard["locked"] = True
                ctx.remove_listener("response", on_response)
                session = Session(bank, guard)
                probe = bank.get(SECOND_FACTOR)
                session.second_factor = (probe.get("body") or {}).get("sfaStatus") if isinstance(probe.get("body"), dict) else None
                _park(ctx, note, keep=getattr(bank, "page", None))
                return session
        if urlsplit(page.url).path == urlsplit(login_url).path and same_origin(page.url, login_url):
            note("check login page for a BNZ error")
            alert = _new_alert(page, baseline)
            if alert:
                raise CollectionError("login_declined", "BNZ reported a sign-in problem: " + alert)
        remaining = int(deadline - monotonic())
        if last_report - remaining >= 15 or not last_report:
            last_report = remaining
            approved = approval in APPROVED_STATES
            status("waiting_for_bnz_login",
                   step="approved in the BNZ app; finishing sign-in" if approved else "approve the sign-in in the BNZ app",
                   message="Approved. Finishing BNZ sign-in." if approved else
                   "Approve the sign-in you initiated in the BNZ app. Do not enter credentials in chat.",
                   approval_seconds_remaining=remaining, pages=_locations(ctx), account_list_checks=dict(probes),
                   bank_signals=dict(signals), approval_state=approval)
        note("wait between sign-in checks")
        page.wait_for_timeout(500)
    checks = "; ".join(f"account list from {path}: HTTP {code}" for path, code in probes.items())
    raise CollectionError("approval_timeout", "BNZ app approval was not completed in time, or the BNZ client did not load. "
                          + _login_state(ctx, login_url) + (f" ({checks})" if checks else ""))


def _park(ctx, note, keep=None):
    """Close BNZ's web client tabs so they do not compete with collection on a small NAS.
    Closing does not wait on the page, unlike navigating it away."""
    for tab in [t for t in ctx.pages if t is not keep]:
        note("close BNZ web client tab")
        try:
            tab.close(run_before_unload=False)
        except Exception:
            pass


def _locations(ctx):
    return [f"{urlsplit(t.url).hostname or '?'}{urlsplit(t.url).path}" for t in list(ctx.pages)]


# Pre-login page only: headings, buttons and short messages. Never read once signed in.
PAGE_STATE = """() => {
  const vis = e => e.offsetWidth || e.offsetHeight;
  const txt = sel => Array.from(document.querySelectorAll(sel)).filter(vis)
    .map(e => (e.innerText || '').split(/\\s+/).join(' ').trim()).filter(t => t && t.length <= 120);
  return {headings: txt('h1, h2, h3').slice(0, 5), buttons: txt('button, [role=button]').slice(0, 8),
          messages: txt('[role=alert], [role=status], [role=dialog] p, p').filter(t => t.length >= 12).slice(0, 6)};
}"""


def _login_state(ctx, login_url):
    parts = []
    try:
        for tab in list(ctx.pages):
            u = urlsplit(tab.url)
            parts.append(f"tab {u.hostname or '?'}{u.path}")
            if same_origin(tab.url, login_url):
                state = run_js(tab, PAGE_STATE, None, 3000)
                for key in ("headings", "messages", "buttons"):
                    if state.get(key):
                        parts.append(f"{key}: " + " | ".join(state[key]))
    except Exception as error:
        parts.append("page state unavailable: " + type(error).__name__)
    return ("Login page state: " + "; ".join(parts))[:900]
