"""Discovery, normalisation, worker and MCP-tool tests against a synthetic in-memory bank."""
import json
import os
import tempfile
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import fixtures as fx
from bnz import CollectionError, collect, discover, transaction, transactions
from records import NZ, read, save
import store


class FakeSession:
    def __init__(self, bank):
        self.bank, self.calls, self.guard, self.second_factor = bank, 0, {"blocked": 0}, "AUTHENTICATED_POST_LOGIN"
        self.logged_out = False

    def api(self, path, params):
        self.calls += 1
        return self.bank.api(path, params)

    def logout(self):
        self.logged_out = True


@contextmanager
def no_browser():
    yield None


class DiscoveryTests(unittest.TestCase):
    def test_kinds_aliases_and_skips(self):
        accounts, skipped, registry = discover(fx.accounts())
        by_alias = {a["alias"]: a for a in accounts}
        self.assertEqual(sorted(by_alias), ["credit-card", "home-loan", "household-bills", "synthetic-online-saver"])
        self.assertEqual(by_alias["household-bills"]["kind"], "checking")
        self.assertEqual(by_alias["synthetic-online-saver"]["kind"], "savings")
        self.assertEqual(by_alias["home-loan"]["kind"], "loan")
        self.assertEqual(by_alias["credit-card"]["kind"], "card")
        self.assertEqual(by_alias["household-bills"]["number"], "0200000000001000")
        self.assertEqual(by_alias["household-bills"]["balances"], {"current": "1520.50", "available": "1500.25"})
        # Card and loan numbers are never stored, only the last four digits.
        self.assertIsNone(by_alias["credit-card"]["number"])
        self.assertEqual(by_alias["credit-card"]["last4"], "9999")
        self.assertEqual([s["reason"] for s in skipped], ["non-NZD account"])
        self.assertEqual(len(registry), 5)

    def test_aliases_survive_nickname_changes_and_duplicates(self):
        _, _, registry = discover(fx.accounts())
        renamed = fx.accounts()
        renamed["accountList"][0]["nickname"] = "Renamed"
        accounts, _, _ = discover(renamed, registry)
        self.assertIn("household-bills", [a["alias"] for a in accounts])
        twins = fx.accounts()
        twins["accountList"][1]["nickname"] = "Household Bills"
        accounts, _, _ = discover(twins)
        self.assertEqual([a["alias"] for a in accounts][:2], ["household-bills", "household-bills-2"])

    def test_local_overrides(self):
        accounts, skipped, _ = discover(fx.accounts(), overrides=dict(
            aliases={"Household Bills": "everyday"}, kinds={"everyday": "savings"}, exclude=["Credit Card"]))
        by_alias = {a["alias"]: a for a in accounts}
        self.assertEqual(by_alias["everyday"]["kind"], "savings")
        self.assertNotIn("credit-card", by_alias)
        self.assertIn("excluded by local configuration", [s["reason"] for s in skipped])

    def test_unrecognised_payload(self):
        with self.assertRaises(CollectionError):
            discover({"unexpected": True})


class TransactionTests(unittest.TestCase):
    def test_row_mapping(self):
        end = datetime.now(NZ).date()
        row = transaction(fx.tx(1, end, "-40.00", "AP", "Synthetic Insurer", other=fx.OWN_SAVER), "everyday",
                          {"synthetic insurer": "Insurance"})
        self.assertEqual((row["kind"], row["amount"], row["payee"], row["category"]), ("STANDING ORDER", "-40.00", "Synthetic Insurer", "Insurance"))
        self.assertEqual(row["other"], "0200000000002000")
        self.assertEqual(row["day"], end.isoformat())
        self.assertNotIn("syn-1", json.dumps(row))
        with self.assertRaises(CollectionError):
            transaction(fx.tx(2, end, "1.234"), "everyday")

    def test_real_bnz_type_codes(self):
        # Codes seen on real BNZ accounts: loans are numeric, cards use PUR/PAY.
        end = datetime.now(NZ).date()
        kinds = {code: transaction(fx.tx(code, end, "-1.00", code), "x")["kind"]
                 for code in ("21", "27", "36", "PUR", "PAY", "BP", "DC", "INT", "ZZ")}
        self.assertEqual(kinds, {"21": "LOAN", "27": "INTEREST", "36": "DRAWDOWN", "PUR": "CARD PURCHASE",
                                 "PAY": "CARD PAYMENT", "BP": "BILL PAYMENT", "DC": "DIRECT CREDIT",
                                 "INT": "INTEREST", "ZZ": "ZZ"})
        loan = fx.tx("l", end, "-500.00", "21")
        del loan["runningBalance"], loan["status"]["timestamp"]  # Real loan rows have neither.
        self.assertEqual(transaction(loan, "loan")["day"], end.isoformat())

    def test_overseas_card_purchase_checked_against_running_balance(self):
        # Real BNZ card rows: an overseas purchase is labelled USD, but the amount is the NZD charged.
        end = datetime.now(NZ).date()

        def page(newer_balance):
            rows = [fx.tx("new", end, "-10.00", "PUR"), fx.tx("usd", end, "-23.45", "PUR"), fx.tx("old", end, "-5.00", "PUR")]
            rows[1]["value"]["currency"] = "USD"
            for row, balance in zip(rows, (newer_balance, "-1023.45", "-1000.00")):
                row["runningBalance"]["amount"] = balance
            return lambda path, params: {"status": 200, "body": {"transactions": rows, "_links": {}}, "total": "3"}

        acct = dict(id="card", alias="card")
        rows, stats = transactions(page("-1033.45"), acct, end - timedelta(days=1), end)
        usd = next(r for r in rows if r["amount"] == "-23.45")
        self.assertEqual((usd["original_currency"], stats["foreign_labelled"]), ("USD", 1))
        bad = dict(page("-1033.45")(None, None))
        bad["body"]["transactions"][2]["runningBalance"]["amount"] = "-990.00"
        with self.assertRaises(CollectionError) as caught:
            transactions(lambda path, params: bad, acct, end - timedelta(days=1), end)
        self.assertEqual(caught.exception.code, "unexpected_currency")

    def test_paging_and_pending(self):
        end = datetime.now(NZ).date()
        bank = fx.FakeBank(end, count=250)
        acct = dict(id=fx.EVERYDAY_ID, alias="everyday")
        seen = []
        rows, stats = transactions(bank.api, acct, end - timedelta(days=89), end, progress=lambda n, t: seen.append((n, t)))
        self.assertEqual(len(rows), 254)
        self.assertEqual(stats["pending_skipped"], 1)
        self.assertEqual(stats["pages"], 3)
        self.assertEqual(seen[-1], (254, 255))
        self.assertEqual(rows, sorted(rows, key=lambda r: (r["day"], r["id"])))


def stored():
    """Everything in the local database, per account: metadata and all rows."""
    from datetime import date
    return {alias: store.ledger(alias, date.min, date.max) for alias in store.accounts()}


class CollectionTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        env = patch.dict(os.environ, BNZ_DATA_DIR=self.dir.name, BNZ_CONFIG=str(Path(self.dir.name) / "missing.json"))
        env.start()
        self.addCleanup(env.stop)
        self.end = datetime.now(NZ).date()

    def run_worker(self, bank, days=90):
        import refresh
        session = FakeSession(bank)
        refresh.run(days, login=lambda ctx, status: session, launch=no_browser)
        return session

    def test_end_to_end_snapshot_and_tools(self):
        from server import cash_budget, list_accounts, review_automatic_payments, transactions as tool_transactions
        import refresh
        session = self.run_worker(fx.FakeBank(self.end))
        self.assertTrue(session.logged_out)
        status = refresh.public_status()
        self.assertEqual(status["state"], "complete")
        self.assertEqual(status["last_success"]["accounts"], ["household-bills", "synthetic-online-saver", "home-loan", "credit-card"])
        self.assertEqual(status["progress"]["accounts_total"], 4)
        listed = list_accounts()
        self.assertEqual(listed["household-bills"]["balance_fields"]["available"], "1500.25")
        self.assertEqual(listed["household-bills"]["upcoming_payments"], 1)
        self.assertEqual(listed["credit-card"]["last4"], "9999")
        start = self.end - timedelta(days=89)
        cash = ["household-bills", "synthetic-online-saver"]
        budget = cash_budget(cash, start, self.end)
        # The transfer between the two discovered cash accounts is internal and excluded.
        self.assertEqual(budget["transfers_counted_for_review"], [])
        self.assertEqual(budget["posted_inflows"], "2500.00")
        review = review_automatic_payments(cash, start, self.end)
        payment = review["schedules"]["household-bills"]["payments"][0]
        self.assertEqual((payment["payee"], payment["amount"], payment["frequency"]), ("Synthetic Insurer", "40.0", "Monthly - Fixed Date - (21)"))
        self.assertEqual(len(review["posted_automatic_payments"]), 2)
        self.assertEqual(tool_transactions(["home-loan"], start, self.end)["rows"][0]["kind"], "LOAN")
        with self.assertRaises(ValueError):
            cash_budget(["credit-card"], start, self.end)
        history = refresh.diagnostics()
        self.assertEqual(history["recent_runs"][0]["state"], "complete")
        self.assertEqual(history["recent_runs"][0]["accounts"][0]["transactions"], 154)
        self.assertEqual(history["configuration"]["mode"], "automatic discovery")
        # Status and diagnostics never carry account numbers, payees or balances.
        text = json.dumps([status, history])
        for secret in ("0000001", "Synthetic Insurer", "1500.25", fx.EVERYDAY_ID):
            self.assertNotIn(secret, text)

    def test_failed_refresh_keeps_previous_snapshot(self):
        import refresh
        self.run_worker(fx.FakeBank(self.end))
        before = stored()

        class Broken(fx.FakeBank):
            def api(self, path, params):
                if path == "/ib/api/transactions" and params["account"] == fx.LOAN_ID:
                    return {"status": 200, "body": {"oops": []}, "total": None}
                return super().api(path, params)

        self.run_worker(Broken(self.end))
        status = refresh.public_status()
        self.assertEqual(status["state"], "failed")
        self.assertEqual(status["error"]["code"], "unexpected_transactions_response")
        self.assertEqual(status["progress"]["account"], "home-loan")
        self.assertEqual(stored(), before)
        self.assertEqual(status["last_success"]["transactions_stored"], sum(len(v["rows"]) for v in before.values()))

        def crash(ctx, status):
            raise RuntimeError("secret detail 02-0000-0000001-000")
        refresh.run(30, login=crash, launch=no_browser)
        status = refresh.public_status()
        self.assertEqual(status["error"]["type"], "RuntimeError")
        self.assertNotIn("0000001", json.dumps(status))
        self.assertEqual(stored(), before)

    def test_history_builds_up_and_later_refreshes_fetch_only_new_dates(self):
        import refresh
        from server import list_accounts, transactions as tool_transactions
        self.run_worker(fx.FakeBank(self.end), days=90)
        first = stored()

        class Recent(fx.FakeBank):
            """BNZ a few days later: the same history, one reversed (removed) transaction,
            and it records which dates the collector asked for."""
            asked = []

            def api(self, path, params):
                result = super().api(path, params)
                if path == "/ib/api/transactions":
                    Recent.asked.append((params["account"], params["from"]))
                    if params["account"] == fx.EVERYDAY_ID and result["status"] == 200:
                        result["body"]["transactions"] = [t for t in result["body"]["transactions"] if t["id"] != "syn-0"]
                return result

        self.run_worker(Recent(self.end), days=30)
        status = refresh.public_status()
        self.assertEqual(status["state"], "complete", status)
        recent = (self.end - timedelta(days=store.OVERLAP_DAYS)).isoformat()
        self.assertEqual({frm for _, frm in Recent.asked}, {recent})  # Only the last week re-fetched.
        self.assertEqual(sorted(status["last_success"]["incremental_accounts"]), sorted(first))
        self.assertEqual(status["last_success"]["transactions_removed"], 1)
        self.assertEqual(status["last_success"]["transactions_added"], 0)
        after = stored()
        # Older history is kept even though this refresh asked for 30 days; the reversal is gone.
        self.assertEqual(after["household-bills"]["start"], first["household-bills"]["start"])
        self.assertEqual(len(after["household-bills"]["rows"]), len(first["household-bills"]["rows"]) - 1)
        self.assertEqual(list_accounts()["household-bills"]["transaction_count"], len(after["household-bills"]["rows"]))
        start = self.end - timedelta(days=89)
        self.assertEqual(tool_transactions(["household-bills"], start, self.end)["total"], len(after["household-bills"]["rows"]))
        saves = refresh.diagnostics()["database"]["recent_saves"]
        self.assertEqual(len(saves), 2)
        self.assertEqual(saves[0]["removed"]["household-bills"], 1)
        # A longer window than history covers is fetched in full.
        Recent.asked.clear()
        self.run_worker(Recent(self.end), days=120)
        self.assertEqual({frm for _, frm in Recent.asked}, {(self.end - timedelta(days=119)).isoformat()})

    def test_live_findings_ids_change_and_cards_post_late(self):
        # Seen live: BNZ gives some transactions new IDs at each sign-in, and filters card
        # transactions by purchase date while they are filed by posting date.
        import refresh
        late = fx.tx("late", self.end - timedelta(days=9), "-80.00", "PUR", "Synthetic Hardware")
        late["status"]["timestamp"] = (self.end - timedelta(days=6)).isoformat()  # Posted 3 days later.

        class Bank(fx.FakeBank):
            session = 0

            def __init__(self, end):
                super().__init__(end)
                self.rows[fx.CARD_ID].append(late)
                Bank.session += 1

            def api(self, path, params):
                result = super().api(path, params)
                if path == "/ib/api/transactions" and result["status"] == 200:
                    result["body"]["transactions"] = [dict(t, id=f"{t['id']}-session{Bank.session}")
                                                      for t in result["body"]["transactions"]]
                return result

        self.run_worker(Bank(self.end), days=90)
        first = stored()
        self.assertEqual({r["bank_day"] for r in first["credit-card"]["rows"] if r["amount"] == "-80.00"},
                         {(self.end - timedelta(days=9)).isoformat()})
        self.run_worker(Bank(self.end), days=90)
        status = refresh.public_status()
        self.assertEqual(status["state"], "complete", status)
        self.assertEqual((status["last_success"]["transactions_added"], status["last_success"]["transactions_removed"]), (0, 0))
        self.assertEqual(stored(), first)  # Same rows, same keys; the late-posted purchase kept.
        self.assertIn("-80.00", {r["amount"] for r in stored()["credit-card"]["rows"]})

    def test_existing_snapshot_is_imported_once(self):
        result, _, _ = collect(FakeSession(fx.FakeBank(self.end)).api, {}, self.end - timedelta(days=29), self.end)
        save("household", ".batch.json", result)
        held = stored()
        self.assertEqual(sorted(held), sorted(result))
        self.assertEqual(len(held["household-bills"]["rows"]), len(result["household-bills"]["ledger"]["rows"]))
        self.assertEqual(store.history()[0]["source"], "imported from household.batch.json")
        store.connect().close()
        self.assertEqual(len(store.history()), 1)
        # The snapshot used BNZ's own IDs, so the next refresh re-fetches everything and
        # replaces those rows instead of adding a second copy.
        self.assertEqual(store.since(self.end - timedelta(days=29), self.end), {})
        self.run_worker(fx.FakeBank(self.end), days=30)
        held = stored()
        self.assertEqual(len(held["household-bills"]["rows"]), len(result["household-bills"]["ledger"]["rows"]))
        self.assertNotEqual(store.since(self.end - timedelta(days=29), self.end), {})

    def test_restart_marks_interrupted(self):
        import refresh
        save("refresh", ".status.json", {"state": "collecting", "step": "collect transactions"})
        self.assertEqual(refresh.public_status()["state"], "interrupted")

    def test_optional_configuration(self):
        import refresh
        self.assertEqual(refresh.config()["aliases"], {})
        path = Path(self.dir.name) / "cfg.json"
        path.write_text(json.dumps({"accounts": {"everyday": {"name": "Household Bills", "kind": "checking"}},
                                    "payee_categories": {"Synthetic Insurer": "Insurance"}, "exclude": ["home-loan"]}))
        with patch.dict(os.environ, BNZ_CONFIG=str(path)):
            cfg = refresh.config()
            self.assertEqual(cfg["aliases"], {"Household Bills": "everyday"})
            session = self.run_worker(fx.FakeBank(self.end))
            held = stored()
            self.assertIn("everyday", held)
            self.assertNotIn("home-loan", held)
            self.assertIn("Insurance", {r["category"] for r in held["everyday"]["rows"]})
            path.write_text("{not json")
            with self.assertRaises(ValueError):
                refresh.config()

    def test_watchdog_fails_a_stalled_worker(self):
        import time
        import refresh
        report = refresh.Reporter(30)
        report("waiting_for_bnz_login", step="approve the sign-in in the BNZ app")
        report.note("confirm sign-in on www.bnz.co.nz/ib/app")
        entry = dict(run_id=report.data["run_id"], started_at=report.data["started_at"], days=30)
        exits = []
        refresh.watchdog(report, entry, stall_seconds=0.3, exit=exits.append)
        deadline = time.monotonic() + 5
        while not exits and time.monotonic() < deadline:
            time.sleep(.05)
        self.assertEqual(exits, [3])
        status = read("refresh", ".status.json")
        self.assertEqual((status["state"], status["error"]["code"]), ("failed", "worker_stalled"))
        self.assertEqual(status["error"]["step"], "approve the sign-in in the BNZ app")
        self.assertEqual(status["error"]["operation"], "confirm sign-in on www.bnz.co.nz/ib/app")
        self.assertEqual(refresh.diagnostics()["recent_runs"][0]["error_code"], "worker_stalled")

    def test_watchdog_quiet_while_progressing(self):
        import time
        import refresh
        report = refresh.Reporter(30)
        report("collecting", step="collect transactions")
        exits = []
        refresh.watchdog(report, {"run_id": "x"}, stall_seconds=0.6, exit=exits.append)
        for _ in range(8):
            time.sleep(.15)
            report.collecting(step="collect transactions", transactions=1)
        report.finished = True
        time.sleep(.3)
        self.assertEqual(exits, [])

    def test_collect_rejects_bad_account_list(self):
        def api(path, params):
            return {"status": 401, "body": None}
        with self.assertRaises(CollectionError):
            collect(api, {}, self.end, self.end)


if __name__ == "__main__":
    unittest.main()
