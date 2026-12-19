import os
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch
from starlette.testclient import TestClient

from records import parse_csv, save, read
from server import cash_budget, review_automatic_payments
from service import build_app
from headless import bank_url, secret

DAY = date(2026,1,5)
CSV = b"Date,Amount,Payee,Tran Type\n05/01/2026,100,Wages,DC\n05/01/2026,-40,Insurer,AP\n"


class ServiceTests(unittest.TestCase):
    def test_auth_and_host(self):
        with tempfile.TemporaryDirectory() as d:
            token = "a"*64
            f = Path(d)/"token"
            f.write_text(token)
            with patch.dict(os.environ,MCP_TOKEN=token, MCP_TOKEN_FILE="/nonexistent", MCP_ALLOWED_HOSTS="nas.test"):
                with TestClient(build_app(),base_url="http://nas.test") as c:
                    self.assertEqual(c.get("/healthz").status_code,200)
                    self.assertEqual(c.post("/mcp").status_code,401)
                    self.assertEqual(c.post("/mcp?url_secret="+token).status_code,401)
                    self.assertEqual(c.post("/bnz/"+token).status_code,401)
                    self.assertEqual(c.post("/mcp",headers={"Authorization":"Bearer wrong","X-Forwarded-User":"admin"}).status_code,401)
                    self.assertEqual(c.post("/mcp",headers=[("Authorization","Bearer "+token),("Authorization","Bearer wrong")]).status_code,401)
                    headers={"authorization":"Bearer "+token,"accept":"application/json, text/event-stream"}
                    msg={"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"test","version":"1"}}}
                    self.assertEqual(c.post("/mcp",headers=headers,json=msg).status_code,200)
                    self.assertNotEqual(c.post("/mcp",headers={**headers,"host":"wrong.test"},json=msg).status_code,200)

    def test_credentials_from_environment(self):
        with patch.dict(os.environ, BNZ_ACCESS_NUMBER="synthetic", BNZ_PASSWORD="literal $ password"):
            self.assertEqual(secret("bnz_access_number"), "synthetic")
            self.assertEqual(secret("bnz_password"), "literal $ password")
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {}, clear=True):
            path = Path(d)/"password"
            path.write_text("file secret\n")
            with patch.dict(os.environ, BNZ_PASSWORD_FILE=str(path)):
                self.assertEqual(secret("bnz_password"), "file secret")

    def test_cash_and_ap_review(self):
        rows,_=parse_csv(CSV,"cash",DAY,DAY)
        with tempfile.TemporaryDirectory() as d,patch.dict(os.environ,BNZ_DATA_DIR=d):
            save("household",".batch.json",{"cash":{"ledger":{"start":str(DAY),"end":str(DAY),"captured":str(DAY),
                 "kind":"checking","number":None,"rows":rows},"ap":{"as_of":str(DAY),"upcoming_evidence":"insurance"}}})
            self.assertEqual(cash_budget(["cash"],DAY,DAY)["net_cash"],"60.00")
            result=review_automatic_payments(["cash"],DAY,DAY)
            self.assertEqual(result["recurring_outflows"][0]["payee"],"Insurer")
            self.assertEqual(len(result["posted_automatic_payments"]),1)

    def test_only_bnz_https(self):
        for url in ("https://bnz.co.nz.invalid", "http://www.bnz.co.nz","https://www.bnz.co.nz@untrusted.test"):
            self.assertFalse(bank_url(url))
