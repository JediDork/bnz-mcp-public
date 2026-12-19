"""Read-only BNZ Internet Banking data model: account discovery and normalisation.

The signed-in BNZ web client (www.bnz.co.nz/client) loads its own data from
same-origin JSON endpoints under /ib/api. After the account holder signs in and
approves the BNZ app challenge, the collector reads the same endpoints through
that browser session, using GET only. Nothing here can sign in, approve MFA or
change anything at the bank.

Pure functions take already-fetched JSON so they can be tested without a bank.
"""
import hashlib
import json
import re
from datetime import date
from decimal import Decimal, InvalidOperation

from records import number

LOGIN_URL = "https://secure.bnz.co.nz/auth/personal-login"
CLIENT_URL = "https://www.bnz.co.nz/client"

# The only bank endpoints the collector may call. All are GET.
ACCOUNTS = "/ib/api/accounts"
TRANSACTIONS = "/ib/api/transactions"
UPCOMING = "/ib/api/upcoming/payments"
SECOND_FACTOR = "/ib/api/secondfactor/status"
ALLOWED_PATHS = {ACCOUNTS, TRANSACTIONS, UPCOMING, SECOND_FACTOR}
LOGOUT_PATH = "/ib/app/logout"

PAGE_SIZE = 100
MAX_PAGES = 400  # 40,000 transactions per account per refresh

CARD_TYPES = {"V", "M", "A", "CC", "MC", "VC"}
LOAN_TYPES = {"IL", "L", "HL", "ML", "RL", "LN"}
CASH_TYPES = {"C", "S", "D"}
SAVINGS_WORDS = ("save", "saver", "savings", "term", "deposit", "rapid", "goal", "notice")

# BNZ transaction type codes, as seen on real accounts. Loans use numeric codes.
TYPE_KINDS = {"AP": "STANDING ORDER", "AUTOMATIC PAYMENT": "STANDING ORDER", "DD": "DIRECT DEBIT",
              "TFR": "TRANSFER", "FT": "TRANSFER", "TL": "LOAN", "21": "LOAN",
              "27": "INTEREST", "INT": "INTEREST", "36": "DRAWDOWN", "BP": "BILL PAYMENT",
              "DC": "DIRECT CREDIT", "POS": "EFTPOS", "PS": "EFTPOS", "PUR": "CARD PURCHASE",
              "PAY": "CARD PAYMENT", "FEE": "FEE", "ATM": "ATM", "MAN": "MANUAL"}


class CollectionError(Exception):
    """A failure whose message is safe to show to the MCP client (no bank data)."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def fingerprint(value):
    return hashlib.sha256(("bnz-mcp:" + value).encode()).hexdigest()[:20]


def slug(text):
    text = re.sub(r"[^a-z0-9]+", "-", (text or "").casefold()).strip("-")
    text = re.sub(r"-{2,}", "-", text)[:32].strip("-")
    if not text or not text[0].isalpha():
        text = ("acct-" + text).strip("-")
    return text


def account_number(item):
    """NZ bank-branch-account-suffix for deposit accounts. Card numbers are never kept."""
    parts = [str(item.get(k) or "") for k in ("bankCode", "branchCode", "accountNumber", "suffix")]
    if all(parts):
        return number("-".join(parts))
    return None


def last4(item):
    digits = re.sub(r"\D", "", str(item.get("accountNumber") or ""))
    return digits[-4:] if len(digits) >= 4 else None


def classify(item):
    code = str(item.get("type") or "").upper()
    label = " ".join(str(item.get(k) or "") for k in ("productname", "nickname")).casefold()
    if "kiwisaver" in label:
        return "other"
    if code in CARD_TYPES:
        return "card"
    if code in LOAN_TYPES:
        return "loan"
    if code in CASH_TYPES:
        return "savings" if any(w in label for w in SAVINGS_WORDS) else "checking"
    return "other"


def amount(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        return None
    return result if result.is_finite() else None


def money(value):
    value = amount(value)
    return None if value is None else str(value.quantize(Decimal(".01")))


def discover(payload, registry=None, overrides=None):
    """Turn /ib/api/accounts into stable account descriptors.

    registry maps account fingerprints to aliases from earlier runs so aliases stay
    stable when nicknames change. overrides is the optional local configuration
    (aliases by visible name, kinds by alias, excluded aliases or names).
    """
    if not isinstance(payload, dict) or not isinstance(payload.get("accountList"), list):
        raise CollectionError("unexpected_accounts_response", "BNZ returned an unrecognised account list.")
    registry = dict(registry or {})
    overrides = overrides or {}
    by_name = {str(k).casefold(): v for k, v in (overrides.get("aliases") or {}).items()}
    excluded = {str(x).casefold() for x in overrides.get("exclude") or []}
    kinds = overrides.get("kinds") or {}
    used = set(registry.values())
    accounts, skipped = [], []
    for item in payload["accountList"]:
        if not isinstance(item, dict) or not item.get("id"):
            skipped.append({"reason": "missing identifier"})
            continue
        own = account_number(item)
        key = fingerprint(own or ("id:" + str(item["id"])))
        name = (item.get("nickname") or "").strip() or (item.get("productname") or "").strip() or "Account"
        product = (item.get("productname") or "").strip()
        alias = registry.get(key)
        wanted = by_name.get(name.casefold()) or by_name.get(product.casefold())
        if wanted and wanted != alias and wanted not in used:
            alias = wanted
        if not alias:
            base = slug(name)
            alias, n = base, 2
            while alias in used:
                alias = f"{base}-{n}"
                n += 1
        registry[key] = alias
        used.add(alias)
        kind = kinds.get(alias) if kinds.get(alias) in {"checking", "savings", "loan", "card", "other"} else classify(item)
        record = dict(alias=alias, key=key, id=str(item["id"]), name=name, product=product, kind=kind,
                      type_code=str(item.get("type") or ""), currency=item.get("currency") or "NZD",
                      number=own, last4=last4(item),
                      balances={k: v for k, v in (("current", money(item.get("currentBalance"))),
                                                  ("available", money(item.get("availableBalance")))) if v is not None})
        viewable = ((item.get("actions") or {}).get("viewTransactions") or {}).get("available", True)
        if alias.casefold() in excluded or name.casefold() in excluded:
            skipped.append({"alias": alias, "reason": "excluded by local configuration"})
        elif record["currency"] != "NZD":
            skipped.append({"alias": alias, "reason": "non-NZD account"})
        elif viewable is False:
            skipped.append({"alias": alias, "reason": "BNZ does not allow transaction viewing"})
        else:
            accounts.append(record)
    return accounts, skipped, registry


def _day(tx):
    status = tx.get("status") if isinstance(tx.get("status"), dict) else {}
    raw = status.get("timestamp") or tx.get("timestamp") or tx.get("date") or ""
    return date.fromisoformat(str(raw)[:10])


def _details(part):
    details = (part or {}).get("details") or {}
    return [str(details.get(k) or "").strip() for k in ("particulars", "code", "reference")]


def transaction(tx, alias, categories=None):
    """Normalise one /ib/api/transactions item to the budgeting engine's row format."""
    value = amount(((tx.get("value") or {}).get("amount")))
    if value is None or value != value.quantize(Decimal(".01")):
        raise CollectionError("unexpected_transaction", "BNZ returned a transaction amount the collector cannot read.")
    # Overseas card purchases carry the original currency's label, but the amount is the NZD
    # amount charged (it matches the running balance); transactions() checks that.
    currency = str((tx.get("value") or {}).get("currency") or "NZD").upper()
    other = tx.get("otherAccount") or {}
    kind_code = str((tx.get("type") or {}).get("code") or "").upper()
    kind_text = str((tx.get("type") or {}).get("description") or "").strip()
    payee = str((other.get("holder") or {}).get("name") or "").strip() or kind_text or kind_code
    description = " ".join(x for x in [payee, *_details(tx.get("thisAccount"))] if x)
    # BNZ's own transaction IDs are not stable across sign-ins for every transaction (seen
    # live), so the key is the content: BNZ's transaction time, amount, type, other party and
    # references. transactions() numbers exact repeats. bank_day is the date BNZ filters on.
    stamp = str(tx.get("timestamp") or (tx.get("status") or {}).get("timestamp") or "")
    if not stamp:
        raise CollectionError("unexpected_transaction", "BNZ returned a transaction without a timestamp.")
    content = json.dumps([alias, stamp, str(value), kind_code, payee, str(other.get("accountNumber") or ""),
                          *_details(tx.get("thisAccount")), *_details(other)])
    row = dict(id=hashlib.sha256(content.encode()).hexdigest()[:24], account=alias,
               day=_day(tx).isoformat(), bank_day=stamp[:10], amount=str(value), description=description, payee=payee,
               kind=TYPE_KINDS.get(kind_code) or kind_text.upper() or kind_code or "OTHER", category="Uncategorised",
               other=number(str(other.get("accountNumber") or "")))
    balance = money((tx.get("runningBalance") or {}).get("amount"))
    if balance is not None:
        row["balance_after"] = balance
    if currency != "NZD":
        row["original_currency"] = currency
    category = (categories or {}).get(payee.casefold())
    if category:
        row["category"] = category
    return row


def _check_foreign(newer, older):
    """BNZ lists newest first. A foreign-labelled amount is accepted only when the running
    balance shows it was charged in NZD: newer balance - older balance == newer amount."""
    if newer is None or "original_currency" not in newer:
        return
    if "balance_after" in newer and "balance_after" in older and \
            Decimal(newer["balance_after"]) - Decimal(older["balance_after"]) != Decimal(newer["amount"]):
        raise CollectionError("unexpected_currency", f"BNZ returned a {newer['original_currency']} amount "
                              "that does not match the account's NZD running balance.")


def transactions(api, account, start, end, categories=None, progress=None):
    """Page through one account's posted transactions for the inclusive window."""
    rows, seen, offset, total = [], set(), 0, None
    stats = dict(pages=0, pending_skipped=0, outside_window=0, foreign_labelled=0)
    newer = None  # The previous posted row in BNZ's order (newest first), to check foreign-labelled amounts.
    for _ in range(MAX_PAGES):
        result = api(TRANSACTIONS, {"account": account["id"], "from": start.isoformat(), "to": end.isoformat(),
                                    "offset": str(offset), "limit": str(PAGE_SIZE)})
        body = result.get("body")
        if not isinstance(body, dict) or not isinstance(body.get("transactions"), list):
            raise CollectionError("unexpected_transactions_response", "BNZ returned an unrecognised transaction page.")
        page = body["transactions"]
        stats["pages"] += 1
        if result.get("total") not in (None, ""):
            try:
                total = int(result["total"])
            except ValueError:
                total = None
        for tx in page:
            code = ((tx.get("status") or {}).get("code") if isinstance(tx.get("status"), dict) else tx.get("status")) or "POSTED"
            if str(code).upper() != "POSTED":
                stats["pending_skipped"] += 1
                continue
            row = transaction(tx, account["alias"], categories)
            _check_foreign(newer, row)
            newer = row
            stats["foreign_labelled"] += "original_currency" in row
            if not start.isoformat() <= row["day"] <= end.isoformat():
                stats["outside_window"] += 1
                continue
            base, n = row["id"], 1
            while row["id"] in seen:  # The same content twice (e.g. two identical purchases).
                n += 1
                row["id"] = f"{base}-{n}"
            seen.add(row["id"])
            rows.append(row)
        offset += len(page)
        if progress:
            progress(len(rows), total)
        has_next = isinstance(body.get("_links"), dict) and "next" in body["_links"]
        if not page or len(page) < PAGE_SIZE or (total is not None and offset >= total) or (not has_next and total is None):
            stats["reported_total"] = total
            rows.sort(key=lambda r: (r["day"], r["id"]))
            return rows, stats
    raise CollectionError("pagination_limit", "Transaction paging did not finish; shorten the refresh window.")


def upcoming(payload, accounts, as_of):
    """Group /ib/api/upcoming/payments by discovered account."""
    if not isinstance(payload, list):
        raise CollectionError("unexpected_upcoming_response", "BNZ returned an unrecognised upcoming-payments list.")
    by_id = {a["id"]: a["alias"] for a in accounts}
    grouped = {a["alias"]: [] for a in accounts}
    unmatched = 0
    for item in payload:
        alias = by_id.get(str(item.get("accountId")))
        if alias is None:
            unmatched += 1
            continue
        out = amount(item.get("amount"))
        code = str(item.get("transactionTypeCode") or "").upper()
        details = item.get("toStatementDetails") or {}
        grouped[alias].append(dict(
            date=str(item.get("date") or "")[:10], amount=None if out is None else str(abs(out)), direction="out",
            payee=str(item.get("otherPartyName") or "").strip(), type=TYPE_KINDS.get(code, code),
            type_description=str(item.get("transactionTypeDescription") or "").strip(),
            frequency=str(item.get("frequencyDescription") or "").strip() or None,
            automatic=code in {"AP", "AUTOMATIC PAYMENT"},
            reference=" ".join(str(details.get(k) or "").strip() for k in ("particulars", "code", "reference")).strip() or None,
            suspended_cycles=item.get("paymentCyclesToSuspend") or 0))
    schedules = {}
    for alias, rows in grouped.items():
        rows.sort(key=lambda r: (r["date"], r["payee"]))
        schedules[alias] = dict(as_of=str(as_of), source="BNZ upcoming payments (all accounts)", payments=rows,
                                status="none scheduled" if not rows else "scheduled payments found")
    return schedules, unmatched


def collect(api, cfg, start, end, progress=lambda **kw: None, registry=None, since=None):
    """Discover accounts and collect balances, transactions and upcoming payments.

    since maps an alias to the date to fetch it from (history already stored before that);
    other accounts are fetched from start. Each ledger's start is the date actually fetched.
    """
    since = since or {}
    progress(step="discover accounts")
    found = api(ACCOUNTS, {})
    if found.get("status") != 200:
        raise CollectionError("accounts_unavailable", f"BNZ account list returned HTTP {found.get('status')}.")
    accounts, skipped, registry = discover(found.get("body"), registry, cfg)
    if not accounts:
        raise CollectionError("no_accounts", "No viewable NZD accounts were discovered.")
    progress(step="read upcoming payments", accounts_total=len(accounts))
    due = api(UPCOMING, {})
    if due.get("status") != 200:
        raise CollectionError("upcoming_unavailable", f"BNZ upcoming payments returned HTTP {due.get('status')}.")
    schedules, unmatched = upcoming(due.get("body"), accounts, end)
    result, report = {}, dict(accounts=[], skipped=skipped, upcoming_unmatched=unmatched)
    categories = {str(k).casefold(): v for k, v in (cfg.get("payee_categories") or {}).items()}
    for index, account in enumerate(accounts):
        progress(step="collect transactions", account=account["alias"], accounts_done=index, transactions=0)
        first = max(start, since.get(account["alias"], start))
        rows, stats = transactions(api, account, first, end, categories,
                                   lambda n, total: progress(step="collect transactions", account=account["alias"],
                                                             accounts_done=index, transactions=n, reported_total=total))
        schedule = schedules[account["alias"]]
        if account["kind"] in {"loan", "card"} and not schedule["payments"]:
            schedule["status"] = "none scheduled from this account; repayments appear in transactions"
        result[account["alias"]] = dict(
            ledger=dict(start=str(first), end=str(end), kind=account["kind"], captured=str(end),
                        number=account["number"], rows=rows, balance_fields=account["balances"],
                        name=account["name"], product=account["product"], last4=account["last4"], source="bnz_api"),
            ap=schedule)
        report["accounts"].append(dict(alias=account["alias"], kind=account["kind"], fetched_from=str(first), transactions=len(rows),
                                       upcoming=len(schedule["payments"]), **stats))
    progress(step="collected", accounts_done=len(accounts))
    return result, report, registry
