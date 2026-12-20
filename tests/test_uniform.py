"""Kiyim qoidasi (TZ F-29). Hodisa, klip va baza haqiqiy; kamera, AI va Telegram soxta."""
import asyncio
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

import cv2
import numpy as np

from app import uniform as uni
from app.bot import KIND_ROLES, _caption
from app.db import Db
from app.events import Hub

COOK, GUEST = (100, 60, 220, 400), (400, 60, 520, 400)
FRAME = np.full((480, 640, 3), 90, np.uint8)


class Rules(unittest.TestCase):
    def test_verdict(self):
        n, y = [False], [True]
        self.assertIsNone(uni.verdict(n * 4))               # hali kam kadr
        self.assertIsNone(uni.verdict(y * 2))
        self.assertIs(uni.verdict(y * 3), True)             # uchtasi ham joyida: vaqt ketkazilmaydi
        self.assertIs(uni.verdict(n * 5), False)
        self.assertIsNone(uni.verdict(n * 4 + y))           # bitta "bor" ham shubha: yana kadr olinadi
        self.assertIs(uni.verdict(n * 9 + y), False)
        self.assertIsNone(uni.verdict(n * 3 + y * 2))       # ikkilansa signal yo'q
        self.assertIs(uni.verdict(y * 4 + n), True)
        self.assertIs(uni.verdict(n * 10 + y * 10), True)   # fartuk taqib keldi

    def test_usable(self):
        ok = lambda b, o=(): uni.usable(b, o, 640, 480)  # noqa: E731
        self.assertTrue(ok(COOK))
        self.assertFalse(ok((100, 60, 300, 260)))           # faqat yelkasigacha ko'ringan
        self.assertFalse(ok((100, 60, 140, 150)))           # juda uzoq
        self.assertFalse(ok((0, 60, 60, 400)))              # kadr chetida kesilgan
        self.assertFalse(ok(COOK, [(120, 60, 240, 400)]))   # boshqa odam to'sgan


class Flow(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.dir.cleanup)
        self.tmp = Path(self.dir.name)
        for m in (mock.patch.object(uni, "CLIPS", self.tmp), mock.patch.object(uni, "DEMO_PERIOD", 0.0),
                  mock.patch.object(uni, "POST_SEC", 0.0)):
            m.start()
            self.addCleanup(m.stop)
        self.db = Db(self.tmp / "t.db")
        self.addCleanup(self.db.conn.close)
        self.sent, self.answers, self.rules = [], {}, []
        self.only("apron")

    def only(self, *on):
        self.db.set_setting("uniform", {r: r in on for r in uni.RULES})

    def make(self, people, kind="kitchen"):
        jpg = cv2.imencode(".jpg", FRAME)[1].tobytes()
        an = NS(latest=(time.time(), FRAME, people), marks={}, extra=[],
                frames_between=lambda a, b: [(a + i / 10, jpg) for i in range(20)])
        test = self

        class Ai:
            calls = 0
            async def check(self, rule, jpeg):
                Ai.calls += 1
                if "oq" in test.answers:                    # javob rasmga qarab: oq kiyimli odam fartuksiz
                    return cv2.imdecode(np.frombuffer(jpeg, np.uint8), 0).mean() < test.answers["oq"]
                test.rules.append(rule)
                if rule in test.answers:
                    return test.answers[rule]
                return test.answers.get(Ai.calls, test.answers["*"])

        class Bot:
            async def send_event(self, e, clip, snap, roles=None):
                test.sent.append((e, clip, snap))
                return [(1, 2)]

        self.an, self.ai = an, Ai
        return uni.UniformService(self.db, NS(units={7: NS(cam={"name": "Oshxona", "kind": kind}, analyzer=an)}),
                                  Ai(), Bot(), Hub(), lambda: True, lambda: self.ready)

    ready = True

    async def run_ticks(self, s, n):
        for _ in range(n):
            self.an.latest = (time.time(), *self.an.latest[1:])
            await s.sample()
            await s.ask()
        if s._tasks:
            await asyncio.gather(*s._tasks)
        await s.sample()                                    # jonli sahifadagi qator yangilansin

    async def test_alert_once(self):
        self.answers = {"*": False}
        s = self.make([(1, COOK)])
        await self.run_ticks(s, 4)
        self.assertEqual(self.sent, [])
        await self.run_ticks(s, 1)
        e, clip, snap = self.sent[0]
        self.assertEqual((e["kind"], e["zone_name"], e["vlm"]), ("uniform", "Oshxona", {"rule": "apron", "seen": 5, "no": 5}))
        self.assertTrue(Path(clip).stat().st_size > 500 and Path(snap).exists())
        self.assertEqual(self.an.marks[1], ["Fartuk yo'q"])
        self.assertTrue(self.an.extra[0]["hot"])
        self.an.latest = (time.time(), FRAME, [(2, COOK)])  # o'sha odam yangi raqam bilan qaytdi
        await self.run_ticks(s, 8)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(KIND_ROLES["uniform"], ["manager"])
        self.assertIn("5 kadrdan 5 tasida", _caption(e))

    async def test_apron_ok_and_one_mistake(self):
        self.answers = {"*": True, 2: False}
        s = self.make([(1, COOK)])
        await self.run_ticks(s, 12)
        self.assertEqual((self.sent, self.an.marks[1], self.an.extra[0]["state"]), ([], [], "Qoidada"))

    async def test_two_people(self):
        s = self.make([(1, COOK), (2, GUEST)])
        self.answers = {"oq": 150}
        frame = FRAME.copy()
        frame[:, 390:530] = 250
        self.an.latest = (time.time(), frame, self.an.latest[2])
        await self.run_ticks(s, 10)
        self.assertEqual((self.an.marks, len(self.sent)), ({1: [], 2: ["Fartuk yo'q"]}, 1))

    async def test_not_asked(self):
        self.answers = {"*": False}
        s = self.make([(1, COOK)], kind="hall")             # zal kamerasida ishlamaydi
        await self.run_ticks(s, 6)
        self.assertEqual(self.ai.calls, 0)
        s = self.make([(1, COOK)])
        self.only()                                         # sozlamada o'chirilgan
        await self.run_ticks(s, 6)
        self.only("apron")
        self.ready = False                                  # Ollama yo'q
        await self.run_ticks(s, 6)
        self.assertEqual((self.ai.calls, self.an.extra[0]["state"], self.sent), (0, "AI ulanmagan", []))

    async def test_all_rules(self):
        self.only(*uni.RULES)
        self.answers = {"apron": False, "shoes": False, "head": True}
        s = self.make([(1, COOK)])
        await self.run_ticks(s, 20)
        self.assertEqual(self.an.marks[1], ["Fartuk yo'q", "Ochiq shippak"])
        # ikki signal parallel yuboriladi: qaysi biri oldin yetishi kafolatlanmagan
        self.assertEqual(sorted(e["note"] for e, *_ in self.sent), ["Xodim fartuksiz ishlayapti", "Xodim ochiq shippakda ishlayapti"])
        self.assertEqual(len(self.rules), 13)               # xulosadan keyin tinmay so'ralmaydi

    async def test_person_left(self):
        """Xodim ko'rinib ketdi, AI javobi keyin keldi: xabar baribir, o'sha paytdagi klip bilan boradi."""
        self.answers = {"*": False}
        s = self.make([(1, COOK)])
        for _ in range(5):
            self.an.latest = (time.time(), *self.an.latest[1:])
            await s.sample()
        self.an.latest = (time.time(), FRAME, [])
        s.seen[(7, 1)] -= 5
        for _ in range(5):
            await s.ask()
        await asyncio.gather(*s._tasks)
        self.assertEqual(len(self.sent), 1)
        self.assertTrue(Path(self.sent[0][1]).exists())
        self.assertFalse(s.queue)

    async def test_clip_after_long_queue(self):
        """AI navbati uzoq cho'zilib, bufer yangilanib ketgan: klip baribir bor."""
        self.answers = {"*": False}
        s = self.make([(1, COOK)])
        for _ in range(6):
            self.an.latest = (time.time(), *self.an.latest[1:])
            await s.sample()
        self.an.frames_between = lambda a, b: []
        self.an.latest = (time.time(), FRAME, [])
        s.seen[(7, 1)] -= 5
        for _ in range(5):
            await s.ask()
        await asyncio.gather(*s._tasks)
        self.assertTrue(self.sent[0][1] and Path(self.sent[0][1]).stat().st_size > 500)

    async def test_track_jumps_to_other_person(self):
        """Iz raqami fartuksiz xodimdan fartukli xodimga o'tib ketsa, ovozlar aralashmaydi."""
        self.answers = {"*": False}
        s = self.make([(1, COOK)])
        await self.run_ticks(s, 4)
        white = np.full_like(FRAME, 250)
        self.answers = {"*": True}
        self.an.latest = (time.time(), white, [(1, COOK)])
        await self.run_ticks(s, 6)
        self.assertEqual((self.sent, self.an.marks[1]), ([], []))

    def test_crops(self):
        self.assertIsNone(uni.crop_part(FRAME, (100, 60, 220, 479), "shoes"))   # oyog'i ko'rinmaydi
        self.assertIsNone(uni.crop_part(FRAME, (100, 0, 220, 400), "head"))
        shape = lambda r: cv2.imdecode(np.frombuffer(uni.crop_part(FRAME, COOK, r), np.uint8), 1).shape  # noqa: E731
        self.assertTrue(shape("apron")[0] > shape("apron")[1] and shape("shoes")[0] < shape("shoes")[1])

    async def test_ai_silent(self):
        self.answers = {"*": None}
        s = self.make([(1, COOK)])
        await self.run_ticks(s, 8)
        self.assertEqual((self.sent, self.db.events()), ([], []))

    def test_migration_keeps_events(self):
        p = self.tmp / "eski.db"
        new = Db(p); new.event_create(zone_id=1, zone_name="Stol 4", kind="wait", created_at="2026-12-20T07:00:00.000Z"); new.conn.close()
        c = sqlite3.connect(p)
        sql = c.execute("SELECT sql FROM sqlite_master WHERE name='events'").fetchone()[0].replace(",'uniform'", "")
        c.executescript(f"ALTER TABLE events RENAME TO x; {sql}; INSERT INTO events SELECT * FROM x; DROP TABLE x;"); c.close()
        db = Db(p)
        self.addCleanup(db.conn.close)
        self.assertEqual(db.event(1)["zone_name"], "Stol 4")
        self.assertEqual(db.event_create(zone_id=0, zone_name="Oshxona", kind="uniform", created_at="2026-12-20T08:00:00.000Z")["id"], 2)


if __name__ == "__main__":
    unittest.main()
