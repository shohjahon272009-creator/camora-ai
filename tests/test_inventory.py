"""Ombor va POS moduli: simulyator bilan, vaqtinchalik bazada."""
import asyncio
import json
import os
import tempfile
import time
import unittest

from app import inventory as inv_mod
from app.db import Db, iso
from app.inventory import InventoryService
from app.pos.mock import MockPos
from app.pos.webhook import parse_payload


class _Hub:
    def __init__(self):
        self.msgs = []

    async def broadcast(self, m):
        self.msgs.append(m)


class _Notifier:
    def __init__(self):
        self.sent = []

    async def send_event(self, e, clip, snap):
        self.sent.append(e)
        return []


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


class InventoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = Db(os.path.join(self.tmp, "t.db"))
        self.pos = MockPos(os.path.join(self.tmp, "pos.json"))
        self.hub, self.tg = _Hub(), _Notifier()
        self.svc = InventoryService(self.db, self.pos, self.tg, self.hub, sync_sec=60)
        inv_mod.RECEIPT_GRACE_SEC = 0  # testda kutmaymiz

    def test_sync_and_low_stock(self):
        run(self.svc.sync())
        stock = self.db.stock()
        self.assertEqual(len(stock), 8)
        self.assertTrue(self.svc.connected)
        pom = next(s for s in stock if s["external_id"] == "pomidor")
        self.db.stock_set_min(pom["id"], 5)          # qoldiq 3 < 5
        run(self.svc.sync())
        ev = self.db.events(kind="low_stock")
        self.assertEqual(len(ev), 1)
        self.assertIn("Pomidor", ev[0]["note"])
        run(self.svc.sync())                         # 6 soat ichida takrorlanmaydi
        self.assertEqual(len(self.db.events(kind="low_stock")), 1)
        self.assertEqual(len(self.tg.sent), 1)

    def test_receipt_missing_and_present(self):
        zone = self.db.zone_save({"name": "Stol 4", "kind": "table", "polygon": [[0, 0], [1, 0], [1, 1]], "pos_table": "4"})
        now = time.time()
        # chek yo'q -> signal
        run(self.svc.check_receipt(zone, now - 1800, now - 60, demo=False))
        ev = self.db.events(kind="no_receipt")
        self.assertEqual(len(ev), 1)
        self.assertIn("4-stol", ev[0]["note"])
        # chek bor -> signal yo'q
        self.pos.add_order("4", 185000, ts=now - 30)
        run(self.svc.check_receipt(zone, now - 1800, now - 60, demo=False))
        self.assertEqual(len(self.db.events(kind="no_receipt")), 1)
        # boshqa stol cheki yordam bermaydi
        self.pos.add_order("7", 90000, ts=now - 20)
        zone2 = self.db.zone_save({"name": "Stol 9", "kind": "table", "polygon": [[0, 0], [1, 0], [1, 1]], "pos_table": "9"})
        run(self.svc.check_receipt(zone2, now - 1800, now - 60, demo=True))
        self.assertEqual(len(self.db.events(kind="no_receipt")), 2)

    def test_short_session_and_no_pos_table_skipped(self):
        zone = self.db.zone_save({"name": "Stol 1", "kind": "table", "polygon": [[0, 0], [1, 0], [1, 1]], "pos_table": "1"})
        now = time.time()
        run(self.svc.check_receipt(zone, now - 60, now - 10, demo=False))   # 50 s: qisqa
        zone2 = self.db.zone_save({"name": "Stol 2", "kind": "table", "polygon": [[0, 0], [1, 0], [1, 1]]})
        run(self.svc.check_receipt(zone2, now - 1800, now - 10, demo=False))  # pos_table yo'q
        self.assertEqual(self.db.events(kind="no_receipt"), [])

    def test_pos_down_no_false_alarm(self):
        zone = self.db.zone_save({"name": "Stol 4", "kind": "table", "polygon": [[0, 0], [1, 0], [1, 1]], "pos_table": "4"})

        async def down():
            return False
        self.pos.check = down
        now = time.time()
        run(self.svc.check_receipt(zone, now - 1800, now - 60, demo=False))
        self.assertEqual(self.db.events(kind="no_receipt"), [])

    def test_webhook_payload(self):
        orders, stock = parse_payload(json.loads('{"orders":[{"external_id":"A1","table_ref":4,"closed_at":"2026-12-20T09:40:00Z","total":"185000"},'
                                                 '{"bad":1}],"stock":[{"external_id":"un","name":"Un","unit":"kg","qty":40}]}'))
        self.assertEqual(len(orders), 1)
        self.assertEqual(orders[0].table_ref, "4")
        self.assertEqual(orders[0].status, "closed")
        self.assertEqual(orders[0].total, 185000.0)
        self.assertEqual(stock[0].qty, 40.0)

    def test_migration_adds_columns(self):
        cols = [r[1] for r in self.db.conn.execute("PRAGMA table_info(events)")]
        self.assertIn("note", cols)
        self.assertIn("pos_table", [r[1] for r in self.db.conn.execute("PRAGMA table_info(zones)")])
        e = self.db.event_create(zone_id=0, zone_name="Ombor", kind="low_stock", created_at=iso(), note="x")
        self.assertEqual(e["kind"], "low_stock")


if __name__ == "__main__":
    unittest.main()
