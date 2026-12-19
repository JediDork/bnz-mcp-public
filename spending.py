"""Local, conservative spending analytics; no external services."""
from collections import defaultdict
from decimal import Decimal
import re

RULES = [
    (r"\b(NEW WORLD|WOOLWORTHS|COUNTDOWN|PAK\s*N\s*SAVE|FOUR SQUARE)\b", "Groceries"),
    (r"\b(NPD|GULL|Z ENERGY|BP|MOBIL|WAITOMO)\b", "Fuel merchants"),
    (r"\b(POWERSHOP|MERIDIAN|GENESIS ENERGY|CONTACT ENERGY)\b", "Electricity"),
    (r"\b(BOTTLE\s*O|SUPER LIQUOR|LIQUORLAND)\b", "Liquor stores"),
    (r"\b(MITRE 10|BUNNINGS)\b", "Hardware"),
    (r"\b(ALIEXPRESS|TEMU)\b", "Online marketplaces"),
    (r"\b(2DEGREES|ONE NZ|SPARK NZ)\b", "Telecommunications"),
    (r"\b(INSURANCE|AMI|STATE INSURANCE)\b", "Insurance"),
    (r"\b(CHATGPT|NETFLIX|SPOTIFY)\b", "Subscriptions"),
    (r"\b(CAFE|RESTAURANT|SUBWAY|MCDONALDS|KFC)\b", "Hospitality"),
]
ALIASES = ["NEW WORLD", "WOOLWORTHS", "COUNTDOWN", "PAK N SAVE", "FOUR SQUARE",
           "ALIEXPRESS", "TEMU", "MITRE 10", "POWERSHOP", "NPD", "2DEGREES",
           "ONE NZ", "CHATGPT", "BOTTLE O", "SUPER LIQUOR"]

def merchant(row):
    name = re.sub(r"[^A-Z0-9]+", " ", (row.get("payee") or row.get("description") or "Unknown").upper()).strip()
    for alias in ALIASES:
        if re.search(r"\b" + alias + r"\b", name):
            return alias
    return name

def category(row):
    existing = row.get("category")
    if existing and existing.lower() not in {"uncategorised", "uncategorized", "unknown"}:
        return existing
    name = merchant(row)
    for pattern, label in RULES:
        if re.search(pattern, name):
            return label
    return "Uncategorised"

def spending(rows, kinds):
    merchants = defaultdict(lambda: {"purchases": 0, "gross": Decimal(0), "refunds": Decimal(0)})
    categories = defaultdict(Decimal)
    months = defaultdict(Decimal)
    review = []
    small_count = 0
    small_total = Decimal(0)
    for row in rows:
        amount = Decimal(row["amount"])
        kind = row.get("kind", "").upper()
        account_kind = kinds[row["account"]]
        if row.get("within_selected"):
            continue
        # Card repayments and loan principal are financing, not purchases.
        if account_kind == "loan" or kind == "CARD PAYMENT":
            continue
        if kind == "TRANSFER":
            review.append(row["id"])
            continue
        if amount > 0 and kind not in {"CARD PURCHASE", "EFTPOS", "REFUND", "CARD REFUND"}:
            continue
        if not amount:
            continue
        if account_kind != "card" and kind not in {"CARD PURCHASE", "EFTPOS", "DIRECT DEBIT", "FEE", "INTEREST", "REFUND", "CARD REFUND"}:
            review.append(row["id"])
            continue
        name, cat = merchant(row), category(row)
        entry = merchants[name]
        if amount < 0:
            entry["purchases"] += 1
            entry["gross"] -= amount
            if -amount <= 20:
                small_count += 1
                small_total -= amount
        else:
            entry["refunds"] += amount
        categories[cat] -= amount
        months[row["day"][:7]] -= amount
    for entry in merchants.values():
        entry["net"] = entry["gross"] - entry["refunds"]
    return {"net_identified_spending": sum(categories.values(), Decimal(0)),
            "by_category": dict(categories), "by_month": dict(months),
            "merchants": dict(sorted(merchants.items(), key=lambda pair: -pair[1]["net"])),
            "small_purchase_count": small_count, "small_purchase_total": small_total,
            "unresolved_transaction_ids": review,
            "limitations": "Identified spending only, not cash flow. Unresolved transfers and ambiguous cash debits excluded; review separately. Refunds grouped by merchant/category, not linked to individual purchases. Merchant categories are estimates; mixed retailers may sell multiple categories."}
