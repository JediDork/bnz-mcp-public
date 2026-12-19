"""Synthetic BNZ API payloads shaped like the signed-in web client's JSON. No real data."""
from datetime import date, timedelta

EVERYDAY_ID = "a" * 50
SAVER_ID = "b" * 50
LOAN_ID = "c" * 50
CARD_ID = "d" * 50
USD_ID = "e" * 50
OWN_EVERYDAY = "02-0000-0000001-000"
OWN_SAVER = "02-0000-0000002-000"


def actions(view=True):
    return {"viewTransactions": {"available": view}, "maintain": {"maintainAllowed": True}}


def account(id, type, product, nickname, current, available=None, currency="NZD", deposit=None, view=True, number=None):
    item = dict(id=id, enterpriseAccountId="X" * 52, type=type, productCode="SYN", productname=product,
                nickname=nickname, currency=currency, currentBalance=current, actions=actions(view),
                statementRetrievalAvailable=True, images={})
    if available is not None:
        item["availableBalance"] = available
    if deposit:
        bank, branch, acct, suffix = deposit.split("-")
        item.update(bankCode=bank, branchCode=branch, accountNumber=acct, suffix=suffix)
    elif number:
        item["accountNumber"] = number
    return item


def accounts():
    items = [account(EVERYDAY_ID, "C", "Synthetic Everyday", "Household Bills", 1520.5, 1500.25, deposit=OWN_EVERYDAY),
             account(SAVER_ID, "C", "Synthetic Online Saver", "", 8000, 8000, deposit=OWN_SAVER),
             account(LOAN_ID, "IL", "Synthetic Home Loan", "Home Loan", -350000.0, number="1111222233334444"),
             account(CARD_ID, "V", "Synthetic Visa", "Credit Card", -420.1, 4579.9, number="4000-0000-0000-9999"),
             account(USD_ID, "C", "Synthetic USD", "Travel", 50, 50, currency="USD", deposit="02-0000-0000003-000")]
    return {"accountCount": len(items), "accountList": items}


def tx(i, day, amount, type="POS", name="Synthetic Shop", other="", status="POSTED", particulars=""):
    return {"id": f"syn-{i}", "thisAccount": {"accountHash": "h", "details": {"particulars": particulars, "code": "", "reference": ""}},
            "otherAccount": {"accountNumber": other, "holder": {"name": name}, "details": {}},
            "timestamp": f"{day.isoformat()}T10:00:00.000000", "status": {"code": status, "timestamp": day.isoformat()},
            "value": {"currency": "NZD", "amount": amount}, "runningBalance": {"currency": "NZD", "amount": "100.00"},
            "type": {"code": type, "description": {"POS": "EFTPOS", "AP": "Automatic Payment", "FT": "Funds Transfer",
                                                   "DC": "Direct Credit", "TL": "Term Loan"}.get(type, type)}}


def ledger(end, count=150):
    """Synthetic transactions per account id, newest first like BNZ."""
    rows = {EVERYDAY_ID: [], SAVER_ID: [], LOAN_ID: [], CARD_ID: []}
    for i in range(count):
        day = end - timedelta(days=i % 60)
        rows[EVERYDAY_ID].append(tx(i, day, f"-{(i % 7) + 1}.50"))
    rows[EVERYDAY_ID].append(tx("w1", end - timedelta(days=3), "2500.00", "DC", "Synthetic Employer"))
    rows[EVERYDAY_ID].append(tx("ap1", end - timedelta(days=5), "-40.00", "AP", "Synthetic Insurer"))
    rows[EVERYDAY_ID].append(tx("ap2", end - timedelta(days=35), "-40.00", "AP", "Synthetic Insurer"))
    rows[EVERYDAY_ID].append(tx("ft1", end - timedelta(days=2), "-200.00", "FT", "Me", other=OWN_SAVER))
    rows[EVERYDAY_ID].append(tx("pend", end, "-9.99", "PND", "Pending Shop", status="PENDING"))
    rows[SAVER_ID].append(tx("ft2", end - timedelta(days=2), "200.00", "FT", "Me", other=OWN_EVERYDAY))
    rows[LOAN_ID].append(tx("tl1", end - timedelta(days=10), "-1200.00", "TL", "Synthetic Home Loan", particulars="LOAN PAYMT"))
    rows[CARD_ID].append(tx("c1", end - timedelta(days=1), "-55.00", "POS", "Synthetic Grocer"))
    for items in rows.values():
        items.sort(key=lambda t: t["timestamp"], reverse=True)
    return rows


def upcoming(end):
    return [{"fromStatementDetails": {"particulars": "SYN"}, "toStatementDetails": {"particulars": "SYN", "reference": "R1"},
             "amount": 40.0, "date": (end + timedelta(days=25)).isoformat(), "transactionId": "t1", "accountId": EVERYDAY_ID,
             "otherPartyName": "Synthetic Insurer", "transactionTypeCode": "AP", "transactionTypeDescription": "AUTOMATIC PAYMENT",
             "paymentCyclesToSuspend": 0, "frequencyDescription": "Monthly - Fixed Date - (21)", "deleteAllowed": True,
             "retryingInstanceFound": False, "uniqueIdHash": "u1"},
            {"amount": 999.0, "date": end.isoformat(), "accountId": "unknown", "transactionTypeCode": "AP"}]


class FakeBank:
    """In-memory stand-in for the read-only endpoints, with BNZ-style paging."""

    def __init__(self, end, count=150):
        self.end = end
        self.rows = ledger(end, count)
        self.calls = []

    def api(self, path, params):
        self.calls.append((path, dict(params)))
        if path == "/ib/api/accounts":
            return {"status": 200, "body": accounts(), "total": None}
        if path == "/ib/api/upcoming/payments":
            return {"status": 200, "body": upcoming(self.end), "total": None}
        if path == "/ib/api/secondfactor/status":
            return {"status": 200, "body": {"sfaStatus": "AUTHENTICATED_POST_LOGIN"}, "total": None}
        if path == "/ib/api/transactions":
            return page(self.rows.get(params["account"], []), params)
        return {"status": 404, "body": None, "total": None}


def page(rows, params):
    start, end = date.fromisoformat(params["from"]), date.fromisoformat(params["to"])
    rows = [r for r in rows if start.isoformat() <= r["timestamp"][:10] <= end.isoformat()]
    offset, limit = int(params.get("offset", 0)), int(params.get("limit", 100))
    chunk = rows[offset:offset + limit]
    links = {"self": {"href": "/transactions"}, "first": {"href": "/transactions"}, "last": {"href": "/transactions"}}
    if offset + limit < len(rows):
        links["next"] = {"href": "/transactions"}
    return {"status": 200, "body": {"transactions": chunk, "_links": links}, "total": str(len(rows))}
