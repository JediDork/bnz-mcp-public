from collections import defaultdict
from datetime import date
from decimal import Decimal
from statistics import median


def commitments(rows):
    """Summarise recurring outflows, retaining ambiguous and single posted APs."""
    streams = defaultdict(list)
    for r in rows:
        if r["amount"] < 0:
            streams[(r["account"], r.get("payee") or r["description"], r["kind"], r["within_selected"])].append(r)
    result = []
    for (account,payee,kind,internal), entries in streams.items():
        entries.sort(key=lambda r:r["day"])
        days = [date.fromisoformat(r["day"]) for r in entries]
        gaps = [(b-a).days for a,b in zip(days,days[1:])]
        cadence = None
        if len(gaps) >= 2:
            for label,low,high in [("weekly",5,9),("fortnightly",12,16),("monthly",26,33),
                                   ("quarterly",86,96),("annual",360,370)]:
                if all(low <= d <= high for d in gaps):
                    cadence = label
                    break
        if not cadence and kind not in {"STANDING ORDER","DIRECT DEBIT","LOAN"}:
            continue
        amounts = [-r["amount"] for r in entries]
        result.append(dict(account=account,payee=payee,type=kind,count=len(entries),first=entries[0]["day"],
                           last=entries[-1]["day"],last_amount=str(amounts[-1]),typical_amount=str(median(amounts)),
                           total=str(sum(amounts)),inferred_cadence=cadence,internal_transfer=internal))
    return result
