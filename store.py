"""Local SQLite store: every collected transaction, account, balance and upcoming payment.

History builds up across refreshes instead of being replaced: each refresh is saved in one
database transaction, and for the dates it fetched, BNZ's data is authoritative (rows BNZ no
longer lists in that range, such as reversals, are removed). Older history is kept. The file
lives in the data directory, next to the other private state, and never leaves the host.
"""
import json
import sqlite3
from datetime import date, timedelta

from records import read, root

FILE = "household.sqlite3"
VERSION = 2  # 2: transactions keyed by content and BNZ's filter date (bank_day) stored.
OVERLAP_DAYS = 7  # Re-fetch this many days before stored coverage ends, for late postings.

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    alias TEXT PRIMARY KEY, kind TEXT NOT NULL, name TEXT, product TEXT, last4 TEXT, number TEXT,
    source TEXT, coverage_start TEXT NOT NULL, coverage_end TEXT NOT NULL, captured TEXT NOT NULL,
    balance_current TEXT, balance_available TEXT, first_seen_refresh TEXT, last_seen_refresh TEXT);
CREATE TABLE IF NOT EXISTS transactions (
    id TEXT PRIMARY KEY, alias TEXT NOT NULL REFERENCES accounts(alias), day TEXT NOT NULL,
    amount TEXT NOT NULL, description TEXT, payee TEXT, kind TEXT, category TEXT, other TEXT,
    balance_after TEXT, original_currency TEXT, first_seen_refresh TEXT NOT NULL, bank_day TEXT);
CREATE INDEX IF NOT EXISTS transactions_by_day ON transactions(alias, day);
CREATE TABLE IF NOT EXISTS balances (
    refresh_id TEXT NOT NULL, alias TEXT NOT NULL, captured TEXT NOT NULL, current TEXT, available TEXT,
    PRIMARY KEY (refresh_id, alias));
CREATE TABLE IF NOT EXISTS upcoming (
    refresh_id TEXT NOT NULL, alias TEXT NOT NULL, captured TEXT NOT NULL, schedule TEXT NOT NULL,
    PRIMARY KEY (refresh_id, alias));
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS refreshes (
    refresh_id TEXT PRIMARY KEY, started_at TEXT, completed_at TEXT, window_start TEXT, window_end TEXT,
    source TEXT NOT NULL, fetched TEXT NOT NULL, added TEXT NOT NULL, removed TEXT NOT NULL);
"""

ROW_FIELDS = ("id", "day", "amount", "description", "payee", "kind", "category", "other", "balance_after",
              "original_currency", "bank_day")


def path():
    return root() / FILE


def connect():
    """Open the store, creating it, and import a pre-database snapshot the first time."""
    root().mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(path(), timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA foreign_keys=ON")
    db.executescript(SCHEMA)
    _upgrade(db)
    if not db.execute("SELECT 1 FROM refreshes LIMIT 1").fetchone():
        legacy = read("household", ".batch.json")
        if legacy:
            last = read("refresh", ".last_success.json") or {}
            commit(legacy, refresh_id="imported-snapshot", started_at=None, completed_at=last.get("completed_at"),
                   source="imported from household.batch.json", db=db)
            with db:  # The snapshot used BNZ's own IDs: the next refresh re-fetches in full.
                db.execute("INSERT OR REPLACE INTO meta VALUES ('refetch_all', '1')")
    return db


def _upgrade(db):
    """Bring an older database up to VERSION. Rows stored under version 1 used BNZ's own IDs,
    which change between sign-ins, so every account is marked for one full re-fetch: that
    refresh replaces those rows (the same transactions, under content keys)."""
    columns = {r["name"] for r in db.execute("PRAGMA table_info(transactions)")}
    if "bank_day" not in columns:
        db.execute("ALTER TABLE transactions ADD COLUMN bank_day TEXT")
    row = db.execute("SELECT value FROM meta WHERE key = 'version'").fetchone()
    version = int(row["value"]) if row else (1 if db.execute("SELECT 1 FROM transactions LIMIT 1").fetchone() else VERSION)
    if version < 2:
        with db:
            db.execute("INSERT OR REPLACE INTO meta VALUES ('refetch_all', '1')")
    with db:
        db.execute("INSERT OR REPLACE INTO meta VALUES ('version', ?)", (str(VERSION),))


def since(start, end, db=None):
    """Per account: the date to fetch from. Accounts whose stored history already covers
    `start` are fetched only from shortly before their coverage ends; others in full."""
    with _use(db) as db:
        result = {}
        if db.execute("SELECT 1 FROM meta WHERE key = 'refetch_all'").fetchone():
            return result  # A full re-fetch is due after an upgrade.
        for a in db.execute("SELECT alias, coverage_start, coverage_end FROM accounts"):
            if a["coverage_start"] <= start.isoformat() and a["coverage_end"] >= (start - timedelta(days=1)).isoformat():
                result[a["alias"]] = max(start, date.fromisoformat(a["coverage_end"]) - timedelta(days=OVERLAP_DAYS))
        return {k: min(v, end) for k, v in result.items()}


def commit(result, refresh_id, started_at, completed_at, window=None, source="bnz_api", db=None):
    """Save one refresh: result is collect()'s {alias: {ledger, ap}}. All or nothing."""
    with _use(db) as db, db:
        fetched, added, removed = {}, {}, {}
        for alias, item in result.items():
            led = item["ledger"]
            start, end = led["start"], led["end"]
            fetched[alias] = [start, end]
            old = db.execute("SELECT * FROM accounts WHERE alias = ?", (alias,)).fetchone()
            balances = led.get("balance_fields") or {}
            if old:
                db.execute("""UPDATE accounts SET kind=?, name=?, product=?, last4=?, number=?, source=?,
                              coverage_start=min(coverage_start, ?), coverage_end=max(coverage_end, ?), captured=?,
                              balance_current=?, balance_available=?, last_seen_refresh=? WHERE alias=?""",
                           (led["kind"], led.get("name"), led.get("product"), led.get("last4"), led.get("number"),
                            led.get("source"), start, end, led["captured"], balances.get("current"),
                            balances.get("available"), refresh_id, alias))
            else:
                db.execute("""INSERT INTO accounts VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                           (alias, led["kind"], led.get("name"), led.get("product"), led.get("last4"), led.get("number"),
                            led.get("source"), start, end, led["captured"], balances.get("current"),
                            balances.get("available"), refresh_id, refresh_id))
            incoming = {r["id"]: r for r in led["rows"]}
            # Rows BNZ would have returned for these dates: it filters on the transaction date
            # (bank_day), which for card purchases can be days before posting (day).
            stored = {r["id"] for r in db.execute(
                "SELECT id FROM transactions WHERE alias = ? AND coalesce(bank_day, day) BETWEEN ? AND ?",
                (alias, start, end))}
            gone = stored - set(incoming)
            db.executemany("DELETE FROM transactions WHERE id = ?", [(i,) for i in gone])
            known = {r["id"] for r in db.execute(
                f"SELECT id FROM transactions WHERE id IN ({','.join('?' * len(incoming))})", list(incoming))} \
                if incoming else set()
            for row in incoming.values():
                values = [row.get(k) for k in ROW_FIELDS]
                values[2] = str(row["amount"])
                if row["id"] in known:
                    db.execute(f"""UPDATE transactions SET alias=?, {', '.join(f'{k}=?' for k in ROW_FIELDS[1:])}
                                   WHERE id=?""", [alias, *values[1:], row["id"]])
                else:
                    db.execute(f"""INSERT INTO transactions (alias, {', '.join(ROW_FIELDS)}, first_seen_refresh)
                                   VALUES ({','.join('?' * (len(ROW_FIELDS) + 2))})""", [alias, *values, refresh_id])
            added[alias], removed[alias] = len(set(incoming) - known), len(gone)
            db.execute("INSERT OR REPLACE INTO balances VALUES (?,?,?,?,?)",
                       (refresh_id, alias, led["captured"], balances.get("current"), balances.get("available")))
            if item.get("ap") is not None:
                db.execute("INSERT OR REPLACE INTO upcoming VALUES (?,?,?,?)",
                           (refresh_id, alias, led["captured"], json.dumps(item["ap"])))
        if source == "bnz_api":
            db.execute("DELETE FROM meta WHERE key = 'refetch_all'")
        window = window or [min((v[0] for v in fetched.values()), default=None),
                            max((v[1] for v in fetched.values()), default=None)]
        db.execute("INSERT OR REPLACE INTO refreshes VALUES (?,?,?,?,?,?,?,?,?)",
                   (refresh_id, started_at, completed_at, window[0], window[1], source,
                    json.dumps(fetched), json.dumps(added), json.dumps(removed)))
        return dict(fetched=fetched, added=added, removed=removed)


def accounts(db=None):
    """Every stored account with coverage, balances, transaction and upcoming-payment counts."""
    with _use(db) as db:
        out = {}
        for a in db.execute("SELECT * FROM accounts ORDER BY alias"):
            count = db.execute("SELECT count(*) FROM transactions WHERE alias = ?", (a["alias"],)).fetchone()[0]
            schedule = upcoming(a["alias"], db)
            out[a["alias"]] = dict(
                kind=a["kind"], start=a["coverage_start"], end=a["coverage_end"], captured=a["captured"],
                balance_fields={k: v for k, v in (("current", a["balance_current"]), ("available", a["balance_available"]))
                                if v is not None},
                **{k: a[k] for k in ("name", "product", "last4", "source") if a[k] is not None},
                transaction_count=count,
                **({"upcoming_payments": len(schedule["payments"])} if schedule and isinstance(schedule.get("payments"), list) else {}))
        return out


def ledger(alias, start, end, db=None):
    """One account's metadata plus its rows between start and end (inclusive), or None."""
    with _use(db) as db:
        a = db.execute("SELECT * FROM accounts WHERE alias = ?", (alias,)).fetchone()
        if not a:
            return None
        rows = []
        for r in db.execute(f"""SELECT {', '.join(ROW_FIELDS)} FROM transactions
                                WHERE alias = ? AND day BETWEEN ? AND ? ORDER BY day, id""",
                            (alias, start.isoformat(), end.isoformat())):
            row = dict(account=alias, **{k: r[k] for k in ROW_FIELDS if r[k] is not None or k == "other"})
            rows.append(row)
        return dict(start=a["coverage_start"], end=a["coverage_end"], kind=a["kind"], captured=a["captured"],
                    number=a["number"], rows=rows)


def upcoming(alias, db=None):
    """The most recent upcoming-payments list captured for an account."""
    with _use(db) as db:
        r = db.execute("""SELECT u.schedule FROM upcoming u JOIN refreshes f ON f.refresh_id = u.refresh_id
                          WHERE u.alias = ? ORDER BY u.captured DESC, f.completed_at DESC LIMIT 1""", (alias,)).fetchone()
        return json.loads(r["schedule"]) if r else None


def history(limit=20, db=None):
    """Recent refreshes: windows fetched and rows added or removed per account (no bank data)."""
    with _use(db) as db:
        return [dict(refresh_id=r["refresh_id"], completed_at=r["completed_at"], source=r["source"],
                     window=[r["window_start"], r["window_end"]], fetched=json.loads(r["fetched"]),
                     added=json.loads(r["added"]), removed=json.loads(r["removed"]))
                for r in db.execute("SELECT * FROM refreshes ORDER BY completed_at DESC, rowid DESC LIMIT ?", (limit,))]


def totals(db=None):
    with _use(db) as db:
        return dict(accounts=db.execute("SELECT count(*) FROM accounts").fetchone()[0],
                    transactions=db.execute("SELECT count(*) FROM transactions").fetchone()[0])


class _use:
    """Use the given connection, or open (and close) one."""

    def __init__(self, db):
        self.db, self.own = db, db is None

    def __enter__(self):
        if self.own:
            self.db = connect()
        return self.db

    def __exit__(self, *exc):
        if self.own:
            self.db.close()
