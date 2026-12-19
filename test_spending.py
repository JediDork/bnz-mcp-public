import unittest
from decimal import Decimal
from spending import spending, category

class SpendingTests(unittest.TestCase):
    def test_purchases_refunds_and_repayments(self):
        def row(id, account, kind, amount, payee, internal=False):
            return dict(id=id, account=account, kind=kind, amount=amount,
                        payee=payee, day="2026-01-01", within_selected=internal)
        rows = [
            row("1","card","CARD PURCHASE","-100","www.aliexpress.com"),
            row("2","card","CARD PURCHASE","10","AliExpress"),
            row("3","card","CARD PAYMENT","100","Payment"),
            row("4","cash","TRANSFER","-100","Visa"),
            row("5","cash","TRANSFER","-50","Savings",True),
            row("6","cash","DIRECT DEBIT","-20","Powershop"),
        ]
        result = spending(rows, {"card":"card","cash":"checking"})
        self.assertEqual(result["net_identified_spending"], Decimal(110))
        self.assertEqual(result["merchants"]["ALIEXPRESS"]["net"], Decimal(90))
        self.assertEqual(result["unresolved_transaction_ids"], ["4"])
        self.assertEqual(result["small_purchase_count"], 1)

    def test_eftpos_cash_purchase(self):
        rows = [dict(id="1", account="cash", kind="EFTPOS", amount="-15",
                     payee="Synthetic Grocer", day="2026-01-01")]
        result = spending(rows, {"cash": "checking"})
        self.assertEqual(result["net_identified_spending"], Decimal(15))
        self.assertEqual(result["unresolved_transaction_ids"], [])

    def test_category_override(self):
        self.assertEqual(category({"payee":"New World","category":"Custom"}), "Custom")
        self.assertEqual(category({"payee":"New World Example Store"}), "Groceries")
        self.assertEqual(category({"payee":"Unknown shop"}), "Uncategorised")
