"""Headless batch collector: one BNZ sign-in, automatic account discovery, atomic snapshot.

No configuration file is required. An optional refresh-config.json may rename
aliases, override account kinds, exclude accounts or map payees to categories.
The last complete snapshot is replaced only after every discovered account
has been collected; failed or interrupted refreshes leave it untouched.
"""
import json
import os
import secrets
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import store
from bnz import CollectionError, collect
from records import NZ, alias_ok, read, root, save

ACTIVE = {"starting", "waiting_for_bnz_login", "collecting"}
KINDS = {"checking", "savings", "loan", "card", "other"}
HISTORY = 20


class Timeout(TimeoutError):
    pass


@contextmanager
def FileLock(path, timeout):
    """The OS releases the lock if a worker exits or the host restarts."""
    with open(path, "a+b") as lock:
        deadline = time.monotonic() + timeout
        if os.name == "nt":
            import msvcrt
        else:
            import fcntl
        while True:
            try:
                lock.seek(0)
                if os.name == "nt":
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as error:
                if time.monotonic() >= deadline:
                    raise Timeout from error
                time.sleep(.05)
        yield


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def log(message):
    """Container log line. Never pass bank data, credentials or account identifiers."""
    print(f"[bnz-refresh] {message}", file=sys.stderr, flush=True)


def public_status():
    status = read("refresh", ".status.json") or {"state": "never_run"}
    if status["state"] in ACTIVE:
        try:
            root().mkdir(mode=0o700, parents=True, exist_ok=True)
            with FileLock(str(root() / "worker.lock"), timeout=0):
                status = dict(status, state="interrupted",
                              message="The worker stopped before finishing (container restart or crash). Start another refresh.")
        except Timeout:
            pass
    updated = status.get("updated_at")
    if updated:
        status["seconds_since_update"] = int((datetime.now(timezone.utc) - datetime.fromisoformat(updated)).total_seconds())
    status["last_success"] = read("refresh", ".last_success.json")
    return status


def diagnostics():
    """Recent run history; treat aliases, counts, timestamps and error text as sensitive."""
    try:
        database = dict(file=store.FILE, **store.totals(), recent_saves=store.history(10))
    except Exception as error:
        database = dict(file=store.FILE, error=type(error).__name__)
    return dict(current=public_status(), recent_runs=read("refresh", ".history.json") or [],
                database=database, configuration=config_summary())


def config():
    """Optional local overrides. Missing file means fully automatic discovery."""
    path = Path(os.environ.get("BNZ_CONFIG", "/config/refresh-config.json"))
    data = {}
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            raise ValueError("The optional refresh-config.json is not valid JSON; fix or remove it.") from None
        if not isinstance(data, dict):
            raise ValueError("The optional refresh-config.json must contain a JSON object.")
    result = dict(aliases={}, kinds={}, exclude=[], payee_categories={})
    try:
        # Legacy format: {"accounts": {"alias": {"name": "Visible name", "kind": "checking"}}}
        for alias, item in (data.get("accounts") or {}).items():
            result["aliases"][str(item["name"]).strip()] = alias_ok(alias)
            if item.get("kind") in KINDS:
                result["kinds"][alias] = item["kind"]
        for name, alias in (data.get("aliases") or {}).items():
            result["aliases"][str(name).strip()] = alias_ok(alias)
        for alias, kind in (data.get("kinds") or {}).items():
            if kind not in KINDS:
                raise ValueError(f"Unknown account kind for {alias}.")
            result["kinds"][alias_ok(alias)] = kind
        result["exclude"] = [str(x).strip() for x in data.get("exclude") or [] if str(x).strip()]
        result["payee_categories"] = {str(k): str(v) for k, v in (data.get("payee_categories") or {}).items()}
    except (TypeError, KeyError, AttributeError):
        raise ValueError("The optional refresh-config.json has an unexpected structure.") from None
    result["exclude"] += [x.strip() for x in os.environ.get("BNZ_EXCLUDE_ACCOUNTS", "").split(",") if x.strip()]
    if len(set(result["aliases"].values())) != len(result["aliases"]):
        raise ValueError("Use distinct aliases in refresh-config.json.")
    result["source"] = str(path) if path.is_file() else None
    return result


def config_summary():
    try:
        cfg = config()
    except ValueError as error:
        return {"valid": False, "message": str(error)}
    return {"valid": True, "file": cfg["source"], "mode": "automatic discovery",
            "alias_overrides": len(cfg["aliases"]), "kind_overrides": len(cfg["kinds"]),
            "exclusions": len(cfg["exclude"]), "payee_categories": len(cfg["payee_categories"])}


def start(days):
    if not 1 <= days <= 730:
        raise ValueError("Choose 1–730 days.")
    config()
    root().mkdir(mode=0o700, parents=True, exist_ok=True)
    with FileLock(str(root() / "dispatch.lock"), timeout=15):
        status = public_status()
        if status["state"] in ACTIVE:
            return status
        # A separate process survives the end of an individual MCP session.
        proc = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), str(days)],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
        for _ in range(100):
            if proc.poll() is not None:
                return public_status() if proc.returncode == 0 else {"state": "failed", "message": "Worker startup failed."}
            try:
                with FileLock(str(root() / "worker.lock"), timeout=0):
                    pass
            except Timeout:
                status = public_status()
                if status["state"] in ACTIVE:
                    return status
            time.sleep(.08)
        return {"state": "starting", "message": "Poll refresh_status."}


STALL_SECONDS = int(os.environ.get("BNZ_STALL_SECONDS", "90"))


class Reporter:
    """Writes the shared status file that refresh_status reads."""

    def __init__(self, days):
        self.data = dict(run_id=secrets.token_hex(4), days=days, started_at=now())
        self.progress = {}
        self.step = "start"
        self.beat = time.monotonic()
        self.finished = False
        self.operation = None

    def note(self, operation):
        """Record the operation about to start (no file write), so a stall can name it."""
        self.operation = operation

    def __call__(self, state, step=None, **more):
        if step:
            if step != self.step:
                log(f"run {self.data['run_id']}: {state} - {step}")
            self.step = step
        self.beat = time.monotonic()
        self.data.update(state=state, step=self.step, updated_at=now(), **more)
        self.data["elapsed_seconds"] = int((datetime.fromisoformat(self.data["updated_at"])
                                            - datetime.fromisoformat(self.data["started_at"])).total_seconds())
        if self.progress:
            self.data["progress"] = dict(self.progress)
        save("refresh", ".status.json", self.data)

    def collecting(self, step=None, **progress):
        if progress.get("account") and progress["account"] != self.progress.get("account"):
            self.progress.pop("transactions", None)
            self.progress.pop("reported_total", None)
        self.progress.update({k: v for k, v in progress.items() if v is not None})
        self("collecting", step=step)


def watchdog(report, entry, stall_seconds=None, exit=None):
    """End a worker that stops reporting progress, so a stalled browser call cannot hold the refresh lock."""
    import threading
    limit = stall_seconds or STALL_SECONDS

    def watch():
        while not report.finished:
            time.sleep(min(5, limit / 3))
            if not report.finished and time.monotonic() - report.beat > limit:
                report.finished = True
                browser = _browser_activity()
                entry.update(state="failed", error_code="worker_stalled", finished_at=now(), step=report.step,
                             stalled_operation=report.operation, browser_activity=browser)
                try:
                    _dump_stacks(entry["run_id"])
                    report("failed", error=dict(code="worker_stalled", step=report.step, operation=report.operation,
                                                browser_activity=browser,
                                                message=f"No progress for {limit} seconds at this step "
                                                        f"(last operation: {report.operation or 'unknown'})."),
                           message=f"The refresh stalled at '{report.step}' and was stopped. Start another refresh. "
                                   "The last complete snapshot remains available.")
                    remember(entry)
                    log(f"run {entry['run_id']}: stalled at step '{report.step}', stopping worker")
                finally:
                    (exit or os._exit)(3)
    thread = threading.Thread(target=watch, daemon=True)
    thread.start()
    return thread


def _browser_activity():
    """How much the browser was still doing for this worker, and how long since it last did."""
    try:
        import headless
        last = headless.ACTIVITY["last"]
        return dict(routed_requests=headless.ACTIVITY["routed"], responses=headless.ACTIVITY["responses"],
                    seconds_since_last=None if last is None else round(time.monotonic() - last))
    except Exception:
        return None


def _dump_stacks(run_id):
    """Write where every thread was stuck to the container log: code locations only, no data."""
    import faulthandler
    log(f"run {run_id}: stack of each thread at the stall follows")
    try:
        faulthandler.dump_traceback(file=sys.stderr, all_threads=True)
    except Exception:
        pass


def remember(entry):
    history = read("refresh", ".history.json") or []
    save("refresh", ".history.json", ([entry] + history)[:HISTORY])


def run(days, login=None, launch=None, guard=False):
    """Worker entry point. login/launch are injectable for tests; guard starts the stall watchdog."""
    report = Reporter(days)
    session = None
    entry = dict(run_id=report.data["run_id"], started_at=report.data["started_at"], days=days)
    try:
        root().mkdir(mode=0o700, parents=True, exist_ok=True)
        with FileLock(str(root() / "worker.lock"), timeout=0):
            try:
                report("starting", step="load optional configuration", message=None, error=None)
                if guard:
                    watchdog(report, entry)
                cfg = config()
                end_day = datetime.now(NZ).date()
                start_day = end_day - timedelta(days=days - 1)
                report.data["window"] = dict(start=str(start_day), end=str(end_day))
                report("starting", step="launch headless Chromium")
                with (launch or _launch)() as ctx:
                    if login is None:
                        from headless import login as login
                    session = login(ctx, report)
                    entry["second_factor"] = getattr(session, "second_factor", None)
                    report("collecting", step="signed in", message="Signed in. Collecting read-only data.")
                    registry = read("accounts", ".registry.json") or {}
                    stored = store.since(start_day, end_day)
                    result, details, registry = collect(session.api, cfg, start_day, end_day,
                                                        report.collecting, registry, since=stored)
                    entry.update(bank_requests=session.calls,
                                 blocked_write_requests=(getattr(session, "guard", None) or {}).get("blocked", 0))
                    report("collecting", step="sign out of BNZ")
                    session.logout()
                report("collecting", step="save to local database")
                completed = now()
                saved = store.commit(result, refresh_id=entry["run_id"], started_at=entry["started_at"],
                                     completed_at=completed, window=[str(start_day), str(end_day)])
                save("accounts", ".registry.json", registry)
                held = store.totals()
                summary = dict(completed_at=completed, start=str(start_day), end=str(end_day), accounts=list(result),
                               transactions_fetched=sum(len(x["ledger"]["rows"]) for x in result.values()),
                               transactions_added=sum(saved["added"].values()),
                               transactions_removed=sum(saved["removed"].values()),
                               transactions_stored=held["transactions"],
                               incremental_accounts=sorted(a for a in result if a in stored),
                               upcoming_payments=sum(len(x["ap"]["payments"]) for x in result.values()),
                               skipped_accounts=details["skipped"])
                save("refresh", ".last_success.json", summary)
                entry.update(state="complete", accounts=details["accounts"], skipped=details["skipped"])
                report("complete", step="done", message="Saved to the local database.", accounts=list(result),
                       start=str(start_day), end=str(end_day))
            except CollectionError as error:
                entry.update(state="failed", error_code=error.code)
                report("failed", error=dict(code=error.code, step=report.step, message=error.message),
                       message=f"{error.message} The last complete snapshot remains available.")
            except Exception as error:  # Unknown failures: report the type, never the content.
                entry.update(state="failed", error_code="unexpected_" + type(error).__name__)
                report("failed", error=dict(code="unexpected_error", step=report.step, type=type(error).__name__),
                       message="Unexpected failure at the reported step. Check BNZ app approval and the container logs. "
                               "The last complete snapshot remains available.")
            finally:
                report.finished = True
                entry.update(finished_at=now(), step=report.step, elapsed_seconds=report.data.get("elapsed_seconds"))
                remember(entry)
                log(f"run {entry['run_id']}: finished {entry.get('state', 'unknown')} at step '{report.step}'")
    except Timeout:
        return


# Pages BNZ navigates away from must be discarded, not kept frozen in the back-forward
# cache, where an in-flight call into them never completes.
# Chromium resolves only BNZ and the LaunchDarkly read hosts; every other host, for any
# kind of connection including websockets, fails to resolve.
ALLOWED_HOSTS = ["*.bnz.co.nz", "bnz.co.nz", "app.launchdarkly.com", "clientsdk.launchdarkly.com",
                 "clientstream.launchdarkly.com"]
CHROMIUM_ARGS = ["--disable-features=BackForwardCache", "--disable-back-forward-cache",
                 "--host-resolver-rules=MAP * ~NOTFOUND, " + ", ".join(f"EXCLUDE {h}" for h in ALLOWED_HOSTS)]


def context_options():
    return dict(accept_downloads=False, service_workers="block", locale="en-NZ", timezone_id="Pacific/Auckland")


@contextmanager
def _launch():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, executable_path=os.environ.get("CHROMIUM_PATH") or None,
                                    chromium_sandbox=os.environ.get("CHROMIUM_SANDBOX") == "1", args=CHROMIUM_ARGS)
        try:
            yield browser.new_context(**context_options())
        finally:
            browser.close()


if __name__ == "__main__":
    os.umask(0o077)
    run(int(sys.argv[1]), guard=True)
