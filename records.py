import csv
import hashlib
import io
import json
import os
import re
import tempfile
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo

NZ = ZoneInfo("Pacific/Auckland")


def root():
    return Path(os.environ.get("BNZ_DATA_DIR", Path.home() / ".bnz-budget")).expanduser()


def alias_ok(alias):
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,39}", alias):
        raise ValueError("Use a short lower-case account alias.")
    return alias


def number(value):
    value = value.strip()
    if not re.fullmatch(r"\d{2}-?\d{4}-?\d{7}-?\d{2,3}", value):
        return None
    digits = value.replace("-", "")
    return digits[:13] + digits[13:].zfill(3)


def bank_date(value):
    for fmt in ("%d/%m/%Y", "%d-%m-%Y", "%d/%m/%y", "%d-%m-%y", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    raise ValueError("Unexpected CSV date.")


def parse_csv(raw, alias, start, end):
    text = raw.decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(text, newline=""))
    reader.fieldnames = [k.lower().strip() for k in reader.fieldnames or []]
    if not {"date", "amount", "payee", "tran type"} <= set(reader.fieldnames):
        raise ValueError("Expected a BNZ transaction CSV with Date, Amount, Payee and Tran Type.")
    rows, accounts, repeats = [], set(), {}
    for r in reader:
        if None in r or any(v is None for v in r.values()):
            raise ValueError("Malformed CSV row.")
        day = bank_date(r["date"].strip())
        if not start <= day <= end:
            raise ValueError("Dates fall outside the declared export period.")
        try:
            amount = Decimal(r["amount"].strip().replace(",", ""))
        except InvalidOperation:
            raise ValueError("Invalid CSV amount.") from None
        if not amount.is_finite() or amount != amount.quantize(Decimal(".01")):
            raise ValueError("Invalid NZD amount.")
        account = number(r.get("this party account", ""))
        if account:
            accounts.add(account)
        desc = " ".join(r[k].strip() for k in ("payee","particulars","code","reference","memo") if r.get(k,"").strip())
        kind = r["tran type"].strip().upper()
        kind = {"AP":"STANDING ORDER","AUTOMATIC PAYMENT":"STANDING ORDER","DD":"DIRECT DEBIT",
                "TFR":"TRANSFER","FT":"TRANSFER"}.get(kind,kind)
        digest = hashlib.sha256(json.dumps([alias, sorted(r.items())]).encode()).hexdigest()[:24]
        repeats[digest] = repeats.get(digest, 0) + 1
        rows.append(dict(id=f"{digest}-{repeats[digest]}", account=alias, day=day.isoformat(),
                         amount=str(amount), description=desc, payee=r["payee"].strip(), kind=kind, category=r.get("category") or "Uncategorised",
                         other=number(r.get("other party account",""))))
    if len(accounts) > 1:
        raise ValueError("Use one account per export.")
    return rows, next(iter(accounts), None)


def save(alias, suffix, obj):
    folder = root()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = folder / (alias_ok(alias) + suffix)
    with tempfile.NamedTemporaryFile(dir=folder, mode="w", encoding="utf8", delete=False) as f:
        tmp = Path(f.name)
        try:
            json.dump(obj, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    try:
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def read(alias, suffix):
    path = root() / (alias_ok(alias) + suffix)
    return json.loads(path.read_text(encoding="utf8")) if path.is_file() else None
