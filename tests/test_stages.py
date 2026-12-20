"""Bosqichli xabar, eslatma va "ketib qoldi" (TZ F-25...F-28, T-12...T-14).

Qoidalar, hodisa xizmati, ffmpeg va baza haqiqiy; kamera, AI va Telegram soxta.
"""
import asyncio
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import cv2
import numpy as np

from app import events as ev_mod
from app import inventory as inv_mod
from app.bot import KIND_ROLES, Notifier, _caption
from app.db import Db
from app.events import EventService, Hub
from app.inventory import InventoryService
from app.pos.mock import MockPos
from app.rules import DEF_STAGES, RuleEngine, ZoneCfg
from tests.test_logic import TABLE, of, person, simulate, staff

GUEST = person(500, 500)


class StageRules(unittest.TestCase):
    def run_demo(self, dets, sec, **kw):
        return simulate(RuleEngine([TABLE], demo=True, **kw), dets, sec)[0]

    def test_t12_three_stages_and_reminder(self):
        ev = self.run_demo(lambda t: [GUEST], 60)
        got = [(e["type"], round(e["wait_sec"])) for e in ev if e["type"].startswith("wait")]
        self.assertEqual(got, [("wait_notice", 12), ("wait_alert", 20), ("wait_remind", 35), ("wait_escalate", 40)])

    def test_t13_staff_after_notice(self):
        ev = self.run_demo(lambda t: [GUEST] + staff(t, 13, 18), 60)
        self.assertEqual([e["type"] for e in ev if e["type"].startswith("wait")], ["wait_notice"])
        self.assertEqual(len(of(ev, "served")), 1)

    def test_t14_left_unserved(self):
        ev = self.run_demo(lambda t: [GUEST] if t < 25 else [], 50)
        end = of(ev, "session_end")[0]
        self.assertTrue(end["unserved"])
        self.assertTrue(24 <= end["wait_sec"] <= 27, end)
        self.assertEqual(end["people"], 1)
        self.assertEqual(of(ev, "wait_escalate") + of(ev, "wait_remind"), [])   # bo'sh stolga xabar yo'q

    def test_served_then_left_is_not_unserved(self):
        ev = self.run_demo(lambda t: ([GUEST] if t < 30 else []) + staff(t, 10, 15), 55)
        self.assertFalse(of(ev, "session_end")[0]["unserved"])

    def test_cleaning_after_leave_is_not_service(self):
        ev = self.run_demo(lambda t: ([GUEST] if t < 25 else []) + staff(t, 32, 38), 60)
        self.assertEqual(of(ev, "served"), [])
        self.assertTrue(of(ev, "session_end")[0]["unserved"])

    def test_stage_off_and_times(self):
        st = {"stages": [dict(DEF_STAGES["stages"][0], on=False), dict(DEF_STAGES["stages"][1], on=False),
                         DEF_STAGES["stages"][2]], "remind": DEF_STAGES["remind"]}
        ev = self.run_demo(lambda t: [GUEST], 60, stages=st)
        self.assertEqual([(e["type"], e["stage"]) for e in ev if e["type"].startswith("wait")], [("wait_alert", 3)])
        eng = RuleEngine([TABLE])
        self.assertEqual(eng._stage_times(TABLE), ({1: 120, 2: 180, 3: 360}, 120))
        z = ZoneCfg(1, "a", "table", TABLE.polygon, wait_sec=90)
        self.assertEqual(eng._stage_times(z), ({1: 60, 2: 90, 3: 180}, 60))


class _Cams:
    """Bufer o'rnida: so'ralgan oraliq uchun 10 kadr/s rasm beradi."""
    def latest_clean(self, zid):
        return None

    def frames_between(self, zid, a, b):
        ok, jpg = cv2.imencode(".jpg", np.zeros((120, 160, 3), np.uint8))
        return [(a + i / 10, jpg.tobytes()) for i in range(int((b - a) * 10))]


class _Vlm:
    def __init__(self):
        self.verdict = {"guests_seated": True, "staff_at_table": False}

    async def verify_table(self, jpg):
        return self.verdict


class _Tg:
    def __init__(self):
        self.log, self.n = [], 0

    def _ids(self):
        self.n += 1
        return [(1, self.n)]

    async def send_notice(self, zone, sec, roles, demo):
        self.log.append(("notice", roles, None))
        return self._ids()

    async def send_event(self, e, clip, snap, roles=None):
        self.log.append((e["kind"], roles or KIND_ROLES[e["kind"]], bool(clip and Path(clip).stat().st_size > 500)))
        return self._ids()

    async def send_reminder(self, e, sec, roles, targets):
        self.log.append(("remind", roles, None))

    async def send_resolved(self, e, targets):
        self.log.append(("resolved", len(targets), e["response_sec"]))


class StageService(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        for m in (ev_mod, inv_mod):
            p = mock.patch.object(m, "CLIPS", self.tmp)
            p.start()
            self.addCleanup(p.stop)
        self.db = Db(self.tmp / "t.db")
        self.addCleanup(self.db.conn.close)
        self.zone = self.db.zone_save({"name": "Stol 4", "kind": "table", "polygon": TABLE.polygon, "pos_table": "4"})
        self.tg, self.vlm = _Tg(), _Vlm()
        self.svc = EventService(self.db, _Cams(), self.vlm, self.tg, Hub())
        self.svc.ollama_ok = False

    async def play(self, dets, sec, hook=None):
        eng = RuleEngine([ZoneCfg(self.zone["id"], "Stol 4", "table", TABLE.polygon)], demo=True)
        evs, _ = simulate(eng, dets, sec)
        base = time.time() - 1000
        self.svc.ollama_ok = True
        self.vlm.prewarm = mock.AsyncMock()
        for e in evs:
            e["ts"] += base
            if "left_at" in e:
                e["left_at"] += base
            if e["type"] in ("wait_notice", "wait_alert", "wait_escalate"):
                e.update(frame=np.zeros((200, 200, 3), np.uint8), polygon=TABLE.polygon)
            e["demo"] = True
            if hook:
                await hook(e)
            await self.svc.handle(e)

    async def test_t12(self):
        await self.play(lambda t: [GUEST] + staff(t, 45, 50), 60)
        self.assertEqual(self.tg.log, [
            ("notice", ["staff"], None), ("wait", ["manager"], True), ("remind", ["manager"], None),
            ("wait", ["owner"], True), ("resolved", 3, mock.ANY)])
        e = self.db.events(kind="wait")
        self.assertEqual((len(e), e[0]["stage"], e[0]["value_sec"] < 21), (1, 3, True))
        self.assertEqual(list(self.tmp.glob("esc_*")), [])

    async def test_t13(self):
        await self.play(lambda t: [GUEST] + staff(t, 13, 18), 40)
        self.assertEqual([x[0] for x in self.tg.log], ["notice", "resolved"])
        self.assertEqual(self.db.events(), [])

    async def test_t14_and_no_receipt_check(self):
        inv = InventoryService(self.db, MockPos(str(self.tmp / "pos.json")), self.tg, Hub())
        self.svc.inventory = inv
        with mock.patch.object(inv, "check_receipt", mock.AsyncMock()) as chk:
            await self.play(lambda t: [GUEST] if t < 25 else [], 50)
            await asyncio.sleep(0)
            chk.assert_not_called()
        self.assertEqual(self.tg.log[-1], ("left", ["manager", "owner"], True))
        left = self.db.events(kind="left")
        self.assertEqual(len(left), 1)
        self.assertTrue(24 <= left[0]["value_sec"] <= 27 and left[0]["clip"] and left[0]["snapshot"])
        self.assertEqual(self.db.stats_today(True)["left"], 1)
        self.assertIn("ketib qoldi", _caption(left[0]))

    async def test_served_guest_still_gets_receipt_check(self):
        inv = InventoryService(self.db, MockPos(str(self.tmp / "pos.json")), self.tg, Hub())
        self.svc.inventory = inv
        with mock.patch.object(inv_mod, "MIN_SESSION_SEC", 10), mock.patch.object(inv_mod, "RECEIPT_GRACE_SEC", 0):
            await self.play(lambda t: ([GUEST] if t < 30 else []) + staff(t, 10, 15), 55)
            for _ in range(100):
                if self.db.events(kind="no_receipt"):
                    break
                await asyncio.sleep(0.02)
        self.assertEqual(len(self.db.events(kind="no_receipt")), 1)
        self.assertEqual(self.db.events(kind="left"), [])

    async def test_manager_says_false_stops_escalation(self):
        async def hook(e):
            if e["type"] == "wait_remind":
                await self.svc.feedback(self.db.events(kind="wait")[0]["id"], "false", "menejer")
        await self.play(lambda t: [GUEST] if t < 45 else [], 70, hook)
        self.assertEqual([x[0] for x in self.tg.log], ["notice", "wait"])
        self.assertEqual(self.db.events(kind="left")[0]["status"], "ai_rejected")

    async def test_ai_reject_then_seen_at_stage3(self):
        self.vlm.verdict = {"guests_seated": False, "staff_at_table": False}

        async def hook(e):
            if e["type"] == "wait_escalate":
                self.vlm.verdict = {"guests_seated": True, "staff_at_table": False}
        await self.play(lambda t: [GUEST], 45, hook)
        self.assertEqual(self.tg.log, [("wait", ["owner"], True)])
        self.assertEqual(self.db.events(kind="wait")[0]["status"], "new")

    async def test_friend_mistaken_for_staff(self):
        """Kech kelgan do'st avval "xodim" deb olinadi, keyin o'tiradi: bosqichlar davom etadi."""
        def dets(t):
            d = [GUEST]
            if 12.5 <= t < 14.5:
                d.append(person(900 - (t - 12.5) * 200, 560))
            elif t >= 14.5:
                d.append(person(540, 560))
            return d
        await self.play(dets, 45)
        kinds = [x[0] for x in self.tg.log]
        self.assertEqual(kinds[0], "notice")
        self.assertEqual(kinds.count("wait"), 2)
        row = self.db._all("SELECT * FROM sessions")[0]
        self.assertIsNone(row["served_at"])


class RolesAndMigration(unittest.TestCase):
    def test_roles(self):
        chats = {"staff": [-5], "manager": [1, 2], "owner": [2, 3]}
        n = Notifier("", lambda: chats, None, None)
        self.assertEqual(n._chats(["manager", "owner"]), [1, 2, 3])
        self.assertEqual(n._allowed(), [-5, 1, 2, 3])
        chats["owner"] = []
        self.assertEqual(n._chats(["owner"]), [1, 2])
        chats["staff"] = []
        self.assertEqual(n._chats(["staff"]), [])       # guruh yo'q bo'lsa boshqalarni bezovta qilmaydi

    def test_old_db_keeps_rows(self):
        path = os.path.join(tempfile.mkdtemp(), "old.db")
        c = sqlite3.connect(path)
        c.executescript("""CREATE TABLE events (id INTEGER PRIMARY KEY, zone_id INTEGER NOT NULL, zone_name TEXT NOT NULL,
          session_id INTEGER, kind TEXT NOT NULL CHECK (kind IN ('wait','queue','no_receipt','low_stock')),
          created_at TEXT NOT NULL, resolved_at TEXT, value_sec REAL, people INTEGER, response_sec REAL, note TEXT,
          status TEXT NOT NULL DEFAULT 'new', vlm TEXT, clip TEXT, snapshot TEXT, tg_targets TEXT,
          feedback_by TEXT, feedback_at TEXT, demo INTEGER NOT NULL DEFAULT 0);
          INSERT INTO events(zone_id,zone_name,kind,created_at,status,clip) VALUES(1,'Stol 4','wait','2026-12-20T08:00:00.000Z','confirmed','1.mp4');""")
        c.commit()
        c.close()
        for _ in range(2):                              # ikkinchi ochilish ham xavfsiz
            db = Db(path)
            e = db.event(1)
            self.assertEqual((e["status"], e["clip"], e["stage"]), ("confirmed", "1.mp4", None))
            db.conn.close()
        db = Db(path)
        self.assertEqual(db.event_create(zone_id=1, zone_name="x", kind="left", created_at="2026-12-20T08:00:00.000Z")["kind"], "left")
        db.conn.close()


if __name__ == "__main__":
    unittest.main()
