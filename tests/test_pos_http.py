"""POS / ERP ulanishi haqiqiy HTTP orqali: mahalliy server Poster va ERP o'rnida javob beradi."""
import asyncio
import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

from app.pos.poster import PosterPos
from app.pos.webhook import WebhookPos, parse_payload

SEEN = []
POSTER = {
    "settings.getAllSettings": {"COMPANY_ID": "1"},
    "dash.getTransactions": [
        {"transaction_id": 77, "table_id": 4, "date_start": "2026-12-20 12:00:00", "date_close": "2026-12-20 12:40:00", "payed_sum": "18500000", "status": "2"},
        {"transaction_id": 78, "table_id": 0, "date_start": "2026-12-20 12:10:00", "date_close": "0000-00-00 00:00:00", "sum": "0", "status": "1"}],
    "storage.getStorageLeftovers": [{"ingredient_id": 5, "ingredient_name": "Un", "ingredient_unit": "kg", "storage_ingredient_left": "40.5"}],
}
ERP = {"orders": [{"external_id": "A1", "table_ref": 4, "closed_at": "2026-12-20T14:40:00+05:00", "total": "185 000"}],
       "stock": [{"external_id": "un", "name": "Un", "unit": "kg", "qty": "12,5"}]}


class _H(BaseHTTPRequestHandler):
    def do_GET(self):
        u = urlparse(self.path)
        SEEN.append((u.path, parse_qs(u.query), self.headers.get("Authorization")))
        name = u.path.rsplit("/", 1)[-1]
        if name == "erp":
            code, body = 200, ERP
        elif parse_qs(u.query).get("token") != ["tok"]:
            code, body = 200, {"error": 10, "message": "token"}     # Poster xatoni 200 bilan qaytaradi
        else:
            code, body = 200, {"response": POSTER[name]}
        self.send_response(code)
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def log_message(self, *a):
        pass


class PosHttp(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = HTTPServer(("127.0.0.1", 0), _H)
        cls.url = f"http://127.0.0.1:{cls.srv.server_port}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    async def test_poster(self):
        p = PosterPos("demo", "tok")
        p.base = self.url + "/api/"
        self.assertTrue(await p.check())
        a, b = await p.orders(time.time())
        self.assertEqual((a.external_id, a.table_ref, a.total, a.status), ("77", "4", 185000.0, "closed"))
        self.assertTrue(a.closed_at.endswith("Z"))
        self.assertEqual((b.closed_at, b.status, b.table_ref), (None, "open", None))  # 0 = stolsiz
        self.assertEqual((await p.stock())[0].qty, 40.5)
        bad = PosterPos("demo", "xato")
        bad.base = p.base
        self.assertFalse(await bad.check())

    async def test_erp_pull(self):
        w = WebhookPos(self.url + "/erp", "kalit")
        self.assertTrue(await w.check())
        o = (await w.orders(0))[0]
        self.assertEqual((o.closed_at, o.total, o.table_ref), ("2026-12-20T09:40:00.000Z", 185000.0, "4"))
        self.assertEqual((await w.stock())[0].qty, 12.5)
        self.assertEqual(SEEN[-1][2], "Bearer kalit")
        self.assertFalse(await WebhookPos("http://127.0.0.1:9/yoq", "").check())

    async def test_push_latest_state_wins(self):
        w = WebhookPos("", "")
        w.push({"orders": [{"external_id": "B1", "table_ref": "4", "opened_at": "2026-12-20T09:00:00Z"}]})
        w.push({"orders": [{"external_id": "B1", "table_ref": "4", "closed_at": "2026-12-20T09:40:00Z", "total": 90000}]})
        o = await w.orders(0)
        self.assertEqual([(x.status, x.total) for x in o], [("closed", 90000.0)])

    def test_bad_values_do_not_break_sync(self):
        orders, stock = parse_payload({"orders": [{"external_id": 1, "closed_at": "kecha", "total": "x"}], "stock": [{"external_id": "a", "qty": None}]})
        self.assertEqual((orders[0].closed_at, orders[0].total, stock[0].qty), (None, 0.0, 0.0))


if __name__ == "__main__":
    unittest.main()
