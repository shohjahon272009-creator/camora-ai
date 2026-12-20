"""Chekka holatlar: 5 ta asosiy jarayon uchun bo'sh, juda katta, bir vaqtdagi, uzilgan va noto'g'ri kiritish.

Kamera, AI va Telegram soxta; baza vaqtinchalik papkada, ffmpeg haqiqiy. Tarmoqqa chiqilmaydi.

`@unittest.expectedFailure` bilan belgilangan testlar dasturdagi HAQIQIY kamchilikni ko'rsatadi: ustidagi
izohda sababi yozilgan. Kamchilik tuzatilgach test "kutilmagan muvaffaqiyat" beradi, belgini olib tashlang.
"""
import asyncio
import hashlib
import hmac
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

import cv2
import httpx
import numpy as np
from fastapi import FastAPI

from app import api as api_mod
from app import events as ev_mod
from app import inventory as inv_mod
from app import uniform as uni
from app.bot import KIND_ROLES, _caption, fmt_duration
from app.db import Db, day_bounds, iso
from app.events import EventService, Hub, encode_clip
from app.inventory import InventoryService
from app.pos.base import PosAdapter
from app.pos.mock import MockPos
from app.pos.poster import PosterPos
from app.pos.webhook import WebhookPos, parse_payload
from app.rules import DEF_STAGES, RuleEngine, ZoneCfg
from app.tracker import Tracker
from app.vlm import Vlm
from tests.test_logic import H, QUEUE, TABLE, W, of, person, simulate, staff
from tests.test_stages import _Cams, _Tg, _Vlm

GUEST = person(500, 500)
SQUARE = [[0.4, 0.4], [0.6, 0.4], [0.6, 0.6], [0.4, 0.6]]


class _NoFrames(_Cams):
    """Kamera kadr bermaydi."""
    def frames_between(self, zid, a, b):
        return []


class _DeadTg(_Tg):
    """Telegram yiqilgan: har bir yuborish xato beradi."""
    async def send_notice(self, *a, **k):
        raise RuntimeError("telegram yiqildi")

    async def send_event(self, *a, **k):
        raise RuntimeError("telegram yiqildi")


def alert(zid, typ="wait_alert", stage=2, wait=20.0, people=1, **kw):
    ev = {"type": typ, "stage": stage, "zone_id": zid, "ts": time.time() - 1000, "wait_sec": wait,
          "people": people, "demo": True, **kw}
    if wait is None:
        del ev["wait_sec"]
    return ev


def grid(n, x0, dx, y0, dy, cols, w, h):
    """n ta o'zaro tegmaydigan odam (iz tez-tez aralashmasligi uchun)."""
    return [person(x0 + (i % cols) * dx, y0 + (i // cols) * dy, w=w, h=h) for i in range(n)]


class TmpMixin:
    def tmp_setup(self):
        self.dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.dir.cleanup)
        self.tmp = Path(self.dir.name)
        for mod in (ev_mod, inv_mod, uni, api_mod):
            p = mock.patch.object(mod, "CLIPS", self.tmp)
            p.start()
            self.addCleanup(p.stop)
        self.db = Db(self.tmp / "t.db")
        self.addCleanup(self.db.conn.close)


class ApiMixin:
    """FastAPI marshrutlari haqiqiy, ASGI orqali (serversiz) chaqiriladi."""
    def api_setup(self, service=None, inv=None, cams=None):
        self.conf = {"provider": "none", "account": "", "token": "", "url": ""}
        self.inv = inv or InventoryService(self.db, PosAdapter(), NS(send_event=mock.AsyncMock(return_value=[])), Hub())
        st = NS(cfg=NS(secret_key="k", dashboard_password="pw", pos_webhook_secret="sec"), db=self.db,
                cams=cams or NS(units={}, reload=lambda: None), service=service, inventory=self.inv,
                pos_conf=lambda: self.conf, set_pos=lambda c: self.conf.update(c), hub=Hub(),
                get_demo=lambda: False, set_demo=lambda v: None, chats=lambda: {"staff": [], "manager": [], "owner": []},
                get_stages=lambda: DEF_STAGES, set_stages=lambda s: None)
        app = FastAPI()
        app.include_router(api_mod.build(st))
        exp = int(time.time()) + 3600
        tok = f"{exp}.{hmac.new(b'k', str(exp).encode(), hashlib.sha256).hexdigest()}"
        self.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver",
                                      headers={"Cookie": f"{api_mod.COOKIE}={tok}"})
        self.anon = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")
        self.addAsyncCleanup(self.http.aclose)
        self.addAsyncCleanup(self.anon.aclose)

    def raw(self, client, method, url, body: bytes, **kw):
        return client.request(method, url, content=body, headers={"Content-Type": "application/json", **kw.pop("headers", {})}, **kw)


# ==========================================================================================
# 1. Mehmon kutyapti: bosqichli signal (rules + events)
# ==========================================================================================
class WaitingGuestRules(unittest.TestCase):
    def test_no_people_no_events(self):
        eng = RuleEngine([TABLE], demo=True)
        ev, pr = simulate(eng, lambda t: [], 60, probe={59.0: 1})
        self.assertEqual(ev, [])
        self.assertEqual((pr[59.0][0]["state"], pr[59.0][0]["wait_sec"], pr[59.0][0]["people"]), ("BOSH", None, 0))

    def test_no_zones_at_all(self):
        eng = RuleEngine([], demo=True)
        ev, pr = simulate(eng, lambda t: [GUEST], 30, probe={29.0: 1})
        self.assertEqual((ev, pr[29.0]), ([], []))

    def test_empty_and_degenerate_polygons_never_fire(self):
        for name, poly in (("bo'sh", []), ("2 nuqta", [[0.4, 0.4], [0.6, 0.6]]), ("1 nuqta", [[0.5, 0.5]]),
                           ("bir chiziqda", [[0.4, 0.5], [0.5, 0.5], [0.6, 0.5]]), ("bir nuqta 3 marta", [[0.5, 0.5]] * 3)):
            with self.subTest(name):
                eng = RuleEngine([ZoneCfg(1, "x", "table", poly)], demo=True)
                ev, _ = simulate(eng, lambda t: [GUEST], 40)
                self.assertEqual(of(ev, "wait_alert") + of(ev, "session_start"), [])

    def test_200_people_in_frame(self):
        crowd = grid(200, 30, 60, 70, 70, 16, 30, 60)       # 200 odam, ba'zilari stolning o'zida
        t0 = time.time()
        eng = RuleEngine([TABLE], demo=True)
        ev, _ = simulate(eng, lambda t: crowd, 22, step=0.2)
        self.assertLess(time.time() - t0, 60)
        self.assertEqual(len(of(ev, "session_start")), 1)
        self.assertEqual(len(of(ev, "wait_alert")), 1)
        self.assertGreaterEqual(of(ev, "wait_alert")[0]["people"], 3)

    def test_two_tables_signal_at_same_time(self):
        t2 = ZoneCfg(2, "Stol 2", "table", [[0.1, 0.1], [0.3, 0.1], [0.3, 0.3], [0.1, 0.3]])
        eng = RuleEngine([TABLE, t2], demo=True)
        ev, _ = simulate(eng, lambda t: [GUEST, person(200, 200)], 25)
        al = of(ev, "wait_alert")
        self.assertEqual(sorted(e["zone_id"] for e in al), [1, 2])
        self.assertEqual(abs(al[0]["ts"] - al[1]["ts"]) < 0.5, True)

    def test_all_stages_off_no_signal_but_session_tracked(self):
        off = {"stages": [dict(s, on=False) for s in DEF_STAGES["stages"]], "remind": DEF_STAGES["remind"]}
        eng = RuleEngine([TABLE], demo=True, stages=off)
        ev, _ = simulate(eng, lambda t: [GUEST] if t < 40 else [], 70)
        self.assertEqual([e["type"] for e in ev if e["type"].startswith("wait")], [])
        end = of(ev, "session_end")[0]
        self.assertTrue(end["unserved"] and end["wait_sec"] > 30)

    def _clock_jump(self):
        eng, tr, out, snaps = RuleEngine([TABLE], demo=True), Tracker(), [], []
        times = [100 + i * 0.1 for i in range(150)] + [50 + i * 0.1 for i in range(100)]
        for ts in times:
            out += eng.update(tr.update([GUEST], ts), ts, W, H)
            snaps.append(eng.snapshot(ts)[0])
        return out, snaps

    def test_clock_jumps_backwards_events_not_negative(self):
        """Soat orqaga surilsa (NTP tuzatishi) dastur yiqilmaydi va hodisalarda manfiy kutish vaqti chiqmaydi."""
        out, _ = self._clock_jump()
        waits = [e["wait_sec"] for e in out if e.get("wait_sec") is not None]
        self.assertTrue(all(w >= 0 for w in waits), waits)

    # Kamchilik: soat orqaga surilsa snapshot() manfiy "wait_sec" qaytaradi (rules.py snapshot: ts - z.wait_start),
    # dashboard "-50 s kutyapti" ko'rsatadi, bosqich taymerlari esa soat yetib olguncha to'xtab turadi.
    def test_clock_jumps_backwards_snapshot_not_negative(self):
        _, snaps = self._clock_jump()
        self.assertTrue(all(s["wait_sec"] is None or s["wait_sec"] >= 0 for s in snaps))

    def test_set_zones_mid_session(self):
        eng = RuleEngine([TABLE], demo=True)
        tr, ts = Tracker(), 0.0
        for i in range(120):
            ts = i * 0.1
            eng.update(tr.update([GUEST], ts), ts, W, H)
        self.assertEqual(eng.snapshot(ts)[0]["state"], "KUTMOQDA")
        eng.set_zones([])
        self.assertEqual(eng.snapshot(ts), [])
        eng.update(tr.update([GUEST], ts + 0.1), ts + 0.1, W, H)
        eng.set_zones([TABLE])                                  # qaytadan qo'shilsa, toza holat
        self.assertEqual(eng.snapshot(ts)[0]["state"], "BOSH")
        eng.set_zones([ZoneCfg(1, "Stol 1", "queue", TABLE.polygon)])  # shu raqam, boshqa tur
        self.assertEqual(eng.snapshot(ts)[0]["kind"], "queue")


class WaitingGuestService(TmpMixin, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp_setup()
        self.zone = self.db.zone_save({"name": "Stol 4", "kind": "table", "polygon": SQUARE, "pos_table": "4"})
        self.zid = self.zone["id"]
        self.tg, self.vlm = _Tg(), _Vlm()
        self.svc = EventService(self.db, _Cams(), self.vlm, self.tg, Hub())
        self.svc.ollama_ok = False

    async def start(self, zid=None):
        await self.svc.handle({"type": "session_start", "zone_id": zid or self.zid, "ts": time.time() - 1010, "demo": True})

    async def test_unknown_event_type_and_missing_keys(self):
        await self.svc.handle({"type": "zzz", "zone_id": 1, "ts": 1.0})            # noma'lum tur: indamay o'tadi
        await self.svc._safe({"type": "session_end", "zone_id": 77, "ts": time.time(), "unserved": True})  # left_at yo'q
        await self.svc._safe({"zone_id": 1})                                        # "type" yo'q
        self.assertEqual((self.db.events(), self.tg.log), ([], []))

    async def test_alert_for_zone_missing_in_db(self):
        await self.start(99)
        await self.svc.handle(alert(99))
        e = self.db.events(kind="wait")[0]
        self.assertEqual((e["zone_name"], e["zone_id"]), ("Zona 99", 99))
        self.assertEqual(len(self.tg.log), 1)

    async def test_ai_down_alert_still_sent(self):
        """AI ulanmagan (ConnectError): mehmon baribir xabarsiz qolmasligi kerak."""
        vlm = Vlm("http://127.0.0.1:9", "m", timeout=1.0)
        vlm._chat = mock.AsyncMock(side_effect=httpx.ConnectError("yo'q"))
        self.svc.vlm, self.svc.ollama_ok = vlm, True
        await self.start()
        await self.svc.handle(alert(self.zid, frame=np.zeros((200, 200, 3), np.uint8), polygon=SQUARE))
        e = self.db.events(kind="wait")[0]
        self.assertEqual((e["status"], e["vlm"]), ("new", None))
        self.assertEqual(self.tg.log[0][0], "wait")

    async def test_ai_hangs_timeout_returns_fast(self):
        async def hang(*a, **k):
            await asyncio.sleep(30)
        vlm = Vlm("http://127.0.0.1:9", "m", timeout=0.1)
        vlm._chat = hang
        t0 = time.time()
        self.assertIsNone(await vlm.verify_table(b"x"))
        self.assertLess(time.time() - t0, 3)

    async def test_ai_garbage_answers(self):
        vlm = Vlm("http://127.0.0.1:9", "m", timeout=1.0)
        for bad in ({"guests_seated": "ha", "staff_at_table": False}, {"guests_seated": True}, [], "matn", None):
            with self.subTest(bad=bad):
                vlm._chat = mock.AsyncMock(return_value=bad)
                self.assertIsNone(await vlm.verify_table(b"x"))
        self.assertTrue(Vlm.should_send(None))                  # javob yo'q: baribir yuboriladi

    async def test_telegram_down_event_kept_and_service_survives(self):
        self.svc.notifier = _DeadTg()
        await self.start()
        await self.svc._safe(alert(self.zid))                   # Telegram yiqildi: xato yutiladi
        e = self.db.events(kind="wait")[0]
        self.assertTrue(e["clip"] and (self.tmp / e["clip"]).exists())
        self.assertEqual(e["tg_targets"], [])
        self.svc.notifier = self.tg                             # Telegram tiklandi: keyingi hodisa ishlaydi
        await self.svc._safe(alert(self.zid, typ="wait_escalate", stage=3, wait=40.0))
        self.assertEqual([x[0] for x in self.tg.log], ["wait"])

    async def test_camera_gives_no_frames(self):
        self.svc.cams = _NoFrames()
        await self.start()
        await self.svc.handle(alert(self.zid))
        e = self.db.events(kind="wait")[0]
        self.assertEqual((e["clip"], e["snapshot"]), (None, None))
        self.assertEqual(self.tg.log, [("wait", ["manager"], False)])   # klipsiz bo'lsa ham xabar ketadi

    async def test_two_zones_alert_concurrently(self):
        z2 = self.db.zone_save({"name": "Stol 5", "kind": "table", "polygon": SQUARE})["id"]
        await self.start()
        await self.start(z2)
        await asyncio.gather(self.svc.handle(alert(self.zid)), self.svc.handle(alert(z2)))
        ev = self.db.events(kind="wait")
        self.assertEqual(sorted(e["zone_name"] for e in ev), ["Stol 4", "Stol 5"])
        self.assertEqual(len({e["clip"] for e in ev}), 2)
        self.assertEqual(len(self.tg.log), 2)

    async def test_served_arrives_while_escalation_in_flight(self):
        await self.start()
        await self.svc.handle(alert(self.zid))
        self.tg.log.clear()
        served = {"type": "served", "zone_id": self.zid, "ts": time.time(), "wait_sec": 41.0}
        await asyncio.gather(self.svc.handle(alert(self.zid, typ="wait_escalate", stage=3, wait=40.0)), self.svc.handle(served))
        self.assertNotIn("wait", [x[0] for x in self.tg.log])   # xodim kelgach 3-bosqich ketmaydi
        self.assertEqual(self.db.events(kind="wait")[0]["stage"], 2)

    async def test_served_and_end_without_session(self):
        now = time.time()
        await self.svc.handle({"type": "served", "zone_id": 55, "ts": now, "wait_sec": 3.0})
        await self.svc.handle({"type": "session_end", "zone_id": 55, "ts": now, "unserved": False})
        self.assertEqual(self.db.events(), [])
        await self.svc.handle({"type": "session_end", "zone_id": 55, "ts": now, "unserved": True, "left_at": now - 30,
                               "people": 1, "wait_sec": 30.0, "demo": True})
        left = self.db.events(kind="left")
        self.assertEqual((len(left), left[0]["session_id"], left[0]["zone_name"]), (1, None, "Zona 55"))


# ==========================================================================================
# 2. Kassada navbat (rules)
# ==========================================================================================
class QueueEdge(TmpMixin, unittest.IsolatedAsyncioTestCase):
    def test_empty_queue(self):
        eng = RuleEngine([QUEUE], demo=True)
        ev, pr = simulate(eng, lambda t: [], 30, probe={29.0: 1})
        self.assertEqual((ev, pr[29.0][0]["state"], pr[29.0][0]["people"]), ([], "TINCH", 0))

    def test_degenerate_polygon_never_alerts(self):
        crowd = grid(5, 100, 20, 100, 100, 1, 40, 80)
        for poly in ([], [[0, 0], [0.3, 0.3]], [[0.1, 0.1]] * 3, [[0, 0.5], [0.15, 0.5], [0.3, 0.5]]):
            with self.subTest(poly=poly):
                eng = RuleEngine([ZoneCfg(2, "N", "queue", poly)], demo=True)
                ev, _ = simulate(eng, lambda t: crowd, 20)
                self.assertEqual(ev, [])

    def test_200_people_in_queue(self):
        crowd = [person(10 + 18 * (i % 16), 50 + 70 * (i // 16), w=20, h=40) for i in range(200)]
        eng = RuleEngine([QUEUE], demo=True)
        ev, _ = simulate(eng, lambda t: crowd, 15, step=0.2)
        al = of(ev, "queue_alert")
        self.assertEqual((len(al), al[0]["people"]), (1, 200))

    def test_clock_backwards_and_unknown_kind(self):
        eng, tr = RuleEngine([QUEUE, ZoneCfg(9, "Noma'lum", "zzz", QUEUE.polygon)], demo=True), Tracker()
        crowd = grid(3, 100, 0, 300, 300, 1, 40, 80)
        crowd = [person(100, 300), person(100, 600), person(100, 900)]
        for ts in [100 + i * 0.1 for i in range(80)] + [10 + i * 0.1 for i in range(80)]:
            for e in eng.update(tr.update(crowd, ts), ts, W, H):
                self.assertTrue(e.get("duration", 0) >= 0, e)

    async def test_queue_alert_and_end_through_service(self):
        self.tmp_setup_done = True
        tg = _Tg()
        svc = EventService(self.db, _Cams(), _Vlm(), tg, Hub())
        now = time.time()
        await svc.handle(alert(2, typ="queue_alert", people=200, duration=31.0, wait=None) | {"ts": now - 1000})
        e = self.db.events(kind="queue")[0]
        self.assertEqual((e["people"], e["zone_name"]), (200, "Zona 2"))
        self.assertIn("200 kishi", _caption(e))
        self.assertEqual(tg.log, [("queue", KIND_ROLES["queue"], True)])
        await svc.handle({"type": "queue_end", "zone_id": 2, "ts": now - 900, "duration": 100.0})
        await svc.handle({"type": "queue_end", "zone_id": 2, "ts": now - 800, "duration": 5.0})   # ikkinchi marta: hech narsa
        await svc.handle({"type": "queue_end", "zone_id": 88, "ts": now, "duration": 5.0})        # hech qachon ochilmagan
        e = self.db.event(e["id"])
        self.assertEqual((e["response_sec"], bool(e["resolved_at"])), (100.0, True))

    async def test_queue_telegram_down(self):
        svc = EventService(self.db, _Cams(), _Vlm(), _DeadTg(), Hub())
        await svc._safe(alert(2, typ="queue_alert", people=4, duration=40.0, wait=None))
        self.assertEqual(len(self.db.events(kind="queue")), 1)

    def setUp(self):
        self.tmp_setup()


# ==========================================================================================
# 3. Kiyim qoidasi (uniform)
# ==========================================================================================
COOK, GUEST2 = (100, 60, 220, 400), (400, 60, 520, 400)
FRAME = np.full((480, 640, 3), 90, np.uint8)


class UniformEdge(TmpMixin, unittest.IsolatedAsyncioTestCase):
    ready = True

    def setUp(self):
        self.tmp_setup()
        for m in (mock.patch.object(uni, "DEMO_PERIOD", 0.0), mock.patch.object(uni, "POST_SEC", 0.0)):
            m.start()
            self.addCleanup(m.stop)
        self.sent, self.answers, self.bot_fail, self.delay = [], {"*": False}, False, 0.0
        self.db.set_setting("uniform", {"apron": True, "shoes": False, "head": False})

    def make(self, people, frame=FRAME, vlm=None, kind="kitchen"):
        jpg = cv2.imencode(".jpg", frame)[1].tobytes()
        an = NS(latest=(time.time(), frame, people), marks={}, extra=[],
                frames_between=lambda a, b: [(a + i / 10, jpg) for i in range(20)])
        test = self

        class Ai:
            calls = 0

            async def check(self, rule, jpeg):
                Ai.calls += 1
                if test.delay:
                    await asyncio.sleep(test.delay)
                return test.answers.get(rule, test.answers["*"])

        class Bot:
            async def send_event(self, e, clip, snap, roles=None):
                if test.bot_fail:
                    raise RuntimeError("telegram yiqildi")
                test.sent.append((e, clip, snap))
                return [(1, 2)]

        self.an, self.ai = an, Ai
        return uni.UniformService(self.db, NS(units={7: NS(cam={"name": "Oshxona", "kind": kind}, analyzer=an)}),
                                  vlm or Ai(), Bot(), Hub(), lambda: True, lambda: self.ready)

    async def ticks(self, s, n):
        for _ in range(n):
            if self.an.latest:
                self.an.latest = (time.time(), *self.an.latest[1:])
            await s.sample()
            await s.ask()
        if s._tasks:
            await asyncio.gather(*s._tasks)
        await s.sample()

    def test_verdict_extremes(self):
        self.assertIsNone(uni.verdict([]))
        self.assertIsNone(uni.verdict([False, False]))
        self.assertIs(uni.verdict([True] * 1000), True)
        self.assertIs(uni.verdict([False] * 1000), False)
        self.assertIsNot(uni.verdict([True, False] * 500), False)       # yarmi-yarmi: signal yo'q

    def test_usable_degenerate_boxes(self):
        for box in ((0, 0, 0, 0), (200, 400, 100, 60), (-50, -50, -10, -10), (100, 60, 220, 60), (5000, 5000, 5100, 5300)):
            with self.subTest(box=box):
                self.assertFalse(uni.usable(box, [], 640, 480))
        self.assertFalse(uni.usable(COOK, [], 0, 0))                     # kadr o'lchami 0

    # Kamchilik: eni 0 bo'lgan ramka (x1 == x2) usable() dan "yaroqli" bo'lib o'tadi (bo'y/en tekshiruvi
    # bw=0 da hamma narsani o'tkazadi). Oshxona detektori bunday ramka bermaydi, shuning uchun xavf past.
    def test_usable_rejects_zero_width_box(self):
        self.assertFalse(uni.usable((100, 60, 100, 400), [], 640, 480))

    # Kamchilik: eni 0 ramka shirt() ichida bo'sh kesim beradi, cv2.cvtColor xato tashlaydi, xato
    # sample() dan chiqib ketadi va shu tikda KEYINGI xodimlar ham tekshirilmaydi. Xavf past (detektor bermaydi).
    async def test_sample_survives_one_degenerate_box(self):
        s = self.make([(1, (100, 60, 100, 400)), (2, COOK)])
        await s.sample()
        self.assertTrue(any(q[0][1] == 2 for q in s.queue))

    async def test_camera_gives_no_frame_or_stale_frame(self):
        s = self.make([(1, COOK)])
        self.an.latest = None
        await self.ticks(s, 4)
        self.assertEqual((self.ai.calls, self.an.extra[0]["state"]), (0, "Xodim ko'rinmayapti"))
        self.an.latest = (time.time() - 30, FRAME, [(1, COOK)])         # eski kadr
        await s.sample()
        await s.ask()
        self.assertEqual((self.ai.calls, len(s.queue)), (0, 0))

    async def test_200_people_in_kitchen_frame(self):
        frame = np.full((600, 8000, 3), 90, np.uint8)
        people = [(i + 1, (i * 40 + 5, 100, i * 40 + 35, 400)) for i in range(200)]
        s = self.make(people, frame=frame)
        t0 = time.time()
        await s.sample()
        await s.sample()
        self.assertLess(time.time() - t0, 60)
        self.assertTrue(0 < len(s.queue) <= uni.QUEUE)                   # navbat xotira uchun cheklangan
        self.assertEqual(len(self.an.marks), 200)

    async def test_ai_silent_with_real_vlm_class(self):
        vlm = Vlm("http://127.0.0.1:9", "m", timeout=1.0)
        vlm._chat = mock.AsyncMock(side_effect=httpx.ConnectError("yo'q"))
        s = self.make([(1, COOK)], vlm=vlm)
        await self.ticks(s, 8)
        self.assertEqual((self.sent, self.db.events()), ([], []))
        self.assertLessEqual(len(s.queue), uni.QUEUE)

    async def test_vlm_check_garbage_and_busy(self):
        vlm = Vlm("http://127.0.0.1:9", "m", timeout=1.0)
        for bad in ({"apron": "ha"}, {"x": 1}, [], None):
            with self.subTest(bad=bad):
                vlm._chat = mock.AsyncMock(return_value=bad)
                self.assertIsNone(await vlm.check("apron", b"x"))
        async with vlm._lock:                                            # model band: kutilmaydi
            self.assertIsNone(await vlm.check("apron", b"x"))

    async def test_telegram_down_event_still_saved(self):
        self.bot_fail = True
        s = self.make([(1, COOK)])
        await self.ticks(s, 6)
        e = self.db.events(kind="uniform")
        self.assertEqual(len(e), 1)
        self.assertTrue(e[0]["clip"] and (self.tmp / e[0]["clip"]).exists())
        self.assertEqual(e[0]["tg_targets"], [])

    async def test_two_violators_at_once_one_alert(self):
        s = self.make([(1, COOK), (2, GUEST2)])
        await self.ticks(s, 12)
        self.assertEqual(len(self.sent), 1)                              # bitta kamera + qoida: bitta signal

    async def test_concurrent_ask_counts_one_vote(self):
        self.delay = 0.02
        s = self.make([(1, COOK)])
        for _ in range(3):
            await s.sample()
        self.assertGreaterEqual(len(s.queue), 2)
        await asyncio.gather(s.ask(), s.ask())
        self.assertEqual(len(s.votes[(7, 1, "apron")]), 1)

    async def test_unknown_rules_and_missing_setting(self):
        self.db.set_setting("uniform", {"zzz": True, "apron": True, "shoes": False, "head": False})
        self.assertEqual(self.make([]).rules, ["apron"])
        self.db.set_setting("uniform", {})
        self.assertEqual(self.make([]).rules, ["apron", "shoes"])        # standart: bosh kiyim o'chiq
        self.db.set_setting("uniform", {r: False for r in uni.RULES})
        s = self.make([(1, COOK)])
        await self.ticks(s, 3)
        self.assertEqual((self.ai.calls, self.an.extra[0]["state"]), (0, "Tekshiruv o'chiq"))


# ==========================================================================================
# 4. Hodisa hayoti: baza, klip, belgilash, kunlik hisob, API
# ==========================================================================================
class EventLifeDb(TmpMixin, unittest.TestCase):
    def setUp(self):
        self.tmp_setup()

    def bulk(self, n, status_cycle=("new", "confirmed", "false"), kind="wait", demo=0):
        now = time.time()
        rows = [(1, "Stol 1", kind, iso(now - i * 0.0001), status_cycle[i % len(status_cycle)], demo) for i in range(n)]
        with self.db.lock:
            self.db.conn.executemany("INSERT INTO events(zone_id,zone_name,kind,created_at,status,demo) VALUES(?,?,?,?,?,?)", rows)
            self.db.conn.commit()

    def test_empty_day(self):
        self.assertEqual(self.db.events(), [])
        st = self.db.stats_today(False)
        self.assertEqual((st["alerts"], st["accuracy"], st["avg_wait_sec"], st["max_wait_sec"], len(st["hourly"])), (0, None, None, None, 24))

    def test_5000_events(self):
        self.bulk(5000)
        t0 = time.time()
        got = self.db.events()
        st = self.db.stats_today(False)
        self.assertLess(time.time() - t0, 5)
        self.assertEqual(len(got), 500)                                  # ro'yxat 500 ta bilan cheklangan
        self.assertGreater(got[0]["id"], got[-1]["id"])
        self.assertEqual((st["alerts"], sum(h["alerts"] for h in st["hourly"])), (5000, 5000))
        self.assertEqual(st["confirmed"] + st["false"], 5000 - 1667)

    def test_very_long_names_and_notes(self):
        long = "я" * 100_000
        e = self.db.event_create(zone_id=1, zone_name=long, kind="no_receipt", created_at=iso(), note=long, demo=1)
        got = self.db.event(e["id"])
        self.assertEqual((len(got["zone_name"]), len(got["note"])), (100_000, 100_000))
        self.assertIn("chek yo'q", _caption(got))

    def test_unknown_kind_and_status_rejected_and_db_still_works(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.event_create(zone_id=1, zone_name="x", kind="zzz", created_at=iso())
        e = self.db.event_create(zone_id=1, zone_name="x", kind="wait", created_at=iso())
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.event_update(e["id"], status="zzz")
        self.assertEqual(self.db.event(e["id"])["status"], "new")
        self.assertEqual(len(self.db.events()), 1)

    def test_feedback_twice_and_unknown(self):
        e = self.db.event_create(zone_id=1, zone_name="x", kind="wait", created_at=iso())
        self.assertEqual(self.db.event_feedback(e["id"], "confirmed", "a")["status"], "confirmed")
        self.assertIsNone(self.db.event_feedback(e["id"], "false", "b"))
        self.assertEqual(self.db.event(e["id"])["feedback_by"], "a")
        self.assertIsNone(self.db.event_feedback(9999, "confirmed", "a"))
        self.assertIsNone(self.db.event_feedback(-1, "confirmed", "a"))

    def test_feedback_from_many_threads_only_one_wins(self):
        e = self.db.event_create(zone_id=1, zone_name="x", kind="wait", created_at=iso())
        res, bar = [], threading.Barrier(16)

        def go(i):
            bar.wait()
            res.append(self.db.event_feedback(e["id"], "confirmed" if i % 2 else "false", f"u{i}"))
        ts = [threading.Thread(target=go, args=(i,)) for i in range(16)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        won = [r for r in res if r]
        self.assertEqual(len(won), 1)
        self.assertEqual(self.db.event(e["id"])["status"], won[0]["status"])

    def test_day_boundaries(self):
        a, b, _ = day_bounds()
        self.db.event_create(zone_id=1, zone_name="bugun", kind="wait", created_at=a)
        self.db.event_create(zone_id=1, zone_name="ertaga", kind="wait", created_at=b)
        self.db.event_create(zone_id=1, zone_name="kecha", kind="wait", created_at=iso(time.time() - 2 * 86400))
        self.assertEqual([e["zone_name"] for e in self.db.events()], ["bugun"])
        self.assertEqual(self.db.stats_today(False)["alerts"], 1)

    def test_stats_accuracy_demo_and_rejected(self):
        for st, demo in (("confirmed", 0), ("confirmed", 0), ("false", 0), ("ai_rejected", 0), ("false", 1)):
            e = self.db.event_create(zone_id=1, zone_name="x", kind="wait", created_at=iso(), demo=demo)
            self.db.event_update(e["id"], status=st)
        s = self.db.stats_today(False)
        self.assertEqual((s["alerts"], s["confirmed"], s["false"], s["accuracy"]), (3, 2, 1, 0.667))
        self.assertEqual(self.db.stats_today(True)["alerts"], 1)

    def test_negative_times_formatted_safely(self):
        self.assertEqual(fmt_duration(-5), "0 soniya")
        e = self.db.event_create(zone_id=1, zone_name="Stol 1", kind="wait", created_at=iso(), value_sec=-12.5)
        self.assertIn("0 soniya", _caption(e))
        self.assertEqual(fmt_duration(10 ** 7), "166666 daqiqa 40 soniya")

    def test_encode_clip_edge_cases(self):
        out = self.tmp / "o.mp4"
        good = cv2.imencode(".jpg", np.zeros((64, 64, 3), np.uint8))[1].tobytes()
        self.assertFalse(encode_clip([], str(out)))
        self.assertFalse(encode_clip([(0.0, good)] * 4, str(out)))        # 5 kadrdan kam
        self.assertFalse(encode_clip([(i / 10, b"bu rasm emas") for i in range(10)], str(out)))
        self.assertTrue(encode_clip([(5.0, good)] * 6, str(out)) and out.stat().st_size > 500)   # barcha vaqt bir xil
        out.unlink()
        self.assertTrue(encode_clip([(10 - i / 10, good) for i in range(10)], str(out)))          # vaqt teskari


class EventLifeApi(TmpMixin, ApiMixin, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp_setup()
        self.tg = _Tg()
        self.svc = EventService(self.db, _Cams(), _Vlm(), self.tg, Hub())
        self.db.camera_save("Zal", "hall", "0", {})
        self.api_setup(service=self.svc)

    def mk(self, **kw):
        return self.db.event_create(**{"zone_id": 1, "zone_name": "x", "kind": "wait", "created_at": iso(), **kw})

    async def test_full_life_create_clip_confirm_stats(self):
        zid = self.db.zone_save({"name": "Stol 4", "kind": "table", "polygon": SQUARE})["id"]
        await self.svc.handle({"type": "session_start", "zone_id": zid, "ts": time.time() - 1010, "demo": False})
        await self.svc.handle(alert(zid, demo=False))
        eid = self.db.events(kind="wait")[0]["id"]
        r = await self.http.get(f"/api/media/{eid}.mp4")
        self.assertEqual((r.status_code, r.headers["content-type"]), (200, "video/mp4"))
        self.assertGreater(len(r.content), 500)
        r = await self.http.post(f"/api/events/{eid}/feedback", json={"status": "confirmed"})
        self.assertEqual((r.status_code, r.json()["status"]), (200, "confirmed"))
        self.assertNotIn("tg_targets", r.json())
        st = (await self.http.get("/api/stats/today")).json()
        self.assertEqual((st["alerts"], st["confirmed"], st["accuracy"]), (1, 1, 1.0))
        r = await self.http.post(f"/api/events/{eid}/feedback", json={"status": "false"})
        self.assertEqual(r.status_code, 409)

    async def test_concurrent_feedback_one_wins(self):
        e = self.mk()
        rs = await asyncio.gather(*[self.http.post(f"/api/events/{e['id']}/feedback", json={"status": s})
                                    for s in ("confirmed", "false", "confirmed", "false")])
        codes = sorted(r.status_code for r in rs)
        self.assertEqual(codes, [200, 409, 409, 409])
        winner = next(r.json()["status"] for r in rs if r.status_code == 200)
        self.assertEqual(self.db.event(e["id"])["status"], winner)

    async def test_feedback_bad_input(self):
        e = self.mk()
        url = f"/api/events/{e['id']}/feedback"
        for name, resp in (
            ("noto'g'ri status", await self.http.post(url, json={"status": "yaxshi"})),
            ("ai_rejected qo'lda", await self.http.post(url, json={"status": "ai_rejected"})),
            ("bo'sh obyekt", await self.http.post(url, json={})),
            ("ro'yxat", await self.http.post(url, json=[1, 2])),
            ("buzuq JSON", await self.raw(self.http, "POST", url, b"{status:")),
            ("bo'sh tana", await self.raw(self.http, "POST", url, b"")),
            ("id harf", await self.http.post("/api/events/abc/feedback", json={"status": "confirmed"})),
        ):
            with self.subTest(name):
                self.assertEqual(resp.status_code, 422)
        self.assertEqual((await self.http.post("/api/events/99999/feedback", json={"status": "confirmed"})).status_code, 409)
        self.assertEqual((await self.http.post("/api/events/-3/feedback", json={"status": "confirmed"})).status_code, 409)
        self.assertEqual(self.db.event(e["id"])["status"], "new")

    async def test_feedback_on_ai_rejected_is_refused(self):
        e = self.mk(status="ai_rejected")
        r = await self.http.post(f"/api/events/{e['id']}/feedback", json={"status": "confirmed"})
        self.assertEqual(r.status_code, 409)

    async def test_events_list_filters_and_bad_input(self):
        self.mk()
        for q in ("kind=zzz", "status=zzz", "date=abc", "date=2026-13-45", "date=2026-02-30", "date=0000-01-01",
                  "date=2026-1-1", "date=%27%3B%20DROP%20TABLE%20events%3B--"):
            with self.subTest(q):
                self.assertEqual((await self.http.get(f"/api/events?{q}")).status_code, 422)
        self.assertEqual(len((await self.http.get("/api/events")).json()), 1)
        self.assertEqual((await self.http.get("/api/events/99999")).status_code, 404)

    # Kamchilik: sana 9999-12-31 (yoki juda eski, masalan 0001-01-02) regex'dan o'tadi, lekin day_bounds()
    # OverflowError/OSError tashlaydi; api.py faqat ValueError'ni ushlaydi, shuning uchun 422 o'rniga 500.
    async def test_events_extreme_dates_do_not_crash(self):
        for d in ("9999-12-31", "0001-01-02"):
            r = await self.http.get(f"/api/events?date={d}")
            self.assertIn(r.status_code, (200, 422), d)

    async def test_5000_events_api_returns_500(self):
        now = time.time()
        with self.db.lock:
            self.db.conn.executemany("INSERT INTO events(zone_id,zone_name,kind,created_at) VALUES(1,'x','wait',?)",
                                     [(iso(now - i * 0.0001),) for i in range(5000)])
            self.db.conn.commit()
        r = await self.http.get("/api/events")
        self.assertEqual((r.status_code, len(r.json())), (200, 500))

    async def test_media_rejects_traversal(self):
        (self.tmp / "7.mp4").write_bytes(b"x" * 600)
        for name in ("..%2F..%2Fapp%2Fapi.py", "7.mp4.exe", "..%5C7.mp4", "%2e%2e/7.mp4", "7.png", "abc.mp4", "99.mp4"):
            with self.subTest(name):
                self.assertEqual((await self.http.get(f"/api/media/{name}")).status_code, 404)
        self.assertEqual((await self.http.get("/api/media/7.mp4")).status_code, 200)

    async def test_auth_required(self):
        for url in ("/api/events", "/api/stats/today", "/api/zones", "/api/stock"):
            self.assertEqual((await self.anon.get(url)).status_code, 401, url)
        self.assertEqual((await self.anon.post("/api/events/1/feedback", json={"status": "confirmed"})).status_code, 401)
        bad = await self.anon.get("/api/events", headers={"Cookie": f"{api_mod.COOKIE}=1.abc"})
        self.assertEqual(bad.status_code, 401)
        old = await self.anon.get("/api/events", headers={"Cookie": f"{api_mod.COOKIE}=1.{'0' * 64}"})
        self.assertEqual(old.status_code, 401)

    # Kamchilik: cookie qiymatida ASCII bo'lmagan belgi (exp kelajakda) bo'lsa, hmac.compare_digest(str, str)
    # TypeError tashlaydi va 401 o'rniga 500 chiqadi (api.py valid()). Kirish ochilmaydi, faqat xato.
    async def test_non_ascii_cookie_gives_401_not_crash(self):
        r = await self.anon.get("/api/events", headers={"Cookie": api_mod.COOKIE.encode() + b"=99999999999.\xe9"})
        self.assertEqual(r.status_code, 401)

    async def test_odd_digits_in_cookie_give_401(self):
        """'²' isdigit() dan o'tadi, int() esa yiqiladi; juda uzun raqam ham shunday: 500 emas, 401 bo'lishi kerak."""
        for raw in (b"=\xb2.abc", b"=" + b"9" * 5000 + b".abc"):
            r = await self.anon.get("/api/events", headers={"Cookie": api_mod.COOKIE.encode() + raw})
            self.assertEqual(r.status_code, 401, raw[:8])

    async def test_zone_bad_input(self):
        good = {"name": "Stol 1", "kind": "table", "polygon": SQUARE}
        bad = {
            "polygon 2 nuqta": {**good, "polygon": [[0, 0], [1, 1]]},
            "polygon bo'sh": {**good, "polygon": []},
            "polygon 41 nuqta": {**good, "polygon": [[0.1, 0.1]] * 41},
            "polygon 0..1 dan tashqari": {**good, "polygon": [[0, 0], [2, 0], [1, 1]]},
            "polygon manfiy": {**good, "polygon": [[-0.1, 0], [1, 0], [1, 1]]},
            "polygon 3 koordinata": {**good, "polygon": [[0, 0, 0], [1, 0, 0], [1, 1, 0]]},
            "polygon matn": {**good, "polygon": [["a", "b"], [1, 0], [1, 1]]},
            "noma'lum tur": {**good, "kind": "kassa"},
            "nom bo'sh": {**good, "name": ""},
            "nom 41 belgi": {**good, "name": "x" * 41},
            "manfiy kutish": {**good, "wait_sec": -1},
            "kutish 4 s": {**good, "wait_sec": 4},
            "navbat 0 kishi": {**good, "kind": "queue", "queue_n": 0},
        }
        for name, body in bad.items():
            with self.subTest(name):
                self.assertEqual((await self.http.post("/api/zones", json=body)).status_code, 422)
        self.assertEqual((await self.raw(self.http, "POST", "/api/zones", b"{buzuq")).status_code, 422)
        self.assertEqual((await self.http.post("/api/zones", json={**good, "camera_id": 999})).status_code, 422)
        self.assertEqual((await self.http.put("/api/zones/999", json=good)).status_code, 404)
        self.assertEqual(self.db.zones(), [])
        ok = await self.http.post("/api/zones", json={**good, "name": "x" * 40, "wait_sec": 5})
        self.assertEqual(ok.status_code, 200)

    # Kamchilik: JSON'dagi NaN (Python json uni qabul qiladi) tekshiruvdan o'tmaydi, lekin FastAPI 422 javobini
    # yasayotganda `input: nan` ni JSON'ga yozolmay ValueError beradi: 422 o'rniga 500. Faqat kirgan foydalanuvchi
    # buzuq so'rov yuborsa chiqadi; boshqa yo'llarda ham shunday (pastdagi min_qty testiga qarang).
    async def test_zone_nan_polygon_gives_422_not_500(self):
        r = await self.raw(self.http, "POST", "/api/zones", b'{"name":"a","kind":"table","polygon":[[NaN,0],[1,0],[1,1]]}')
        self.assertEqual(r.status_code, 422)

    async def test_zone_nan_body_gives_422_not_500(self):
        self.assertEqual((await self.raw(self.http, "POST", "/api/zones", b"NaN")).status_code, 422)

    async def test_settings_bad_stages(self):
        s = [{"on": True, "sec": 120, "demo_sec": 12, "to": ["staff"]}, {"on": True, "sec": 180, "demo_sec": 20, "to": ["manager"]},
             {"on": True, "sec": 360, "demo_sec": 40, "to": ["owner"]}]
        rm = {"on": True, "sec": 120, "demo_sec": 15}
        ok = await self.http.put("/api/settings", json={"stages": {"stages": s, "remind": rm}})
        self.assertEqual(ok.status_code, 200)
        cases = {
            "tartib buzilgan": [dict(s[0], sec=400), s[1], s[2]],
            "teng vaqt": [s[0], dict(s[1], sec=120), s[2]],
            "manfiy vaqt": [dict(s[0], sec=-5), s[1], s[2]],
            "demo 0": [dict(s[0], demo_sec=0), s[1], s[2]],
            "noma'lum rol": [dict(s[0], to=["boss"]), s[1], s[2]],
            "rol yo'q": [dict(s[0], to=[]), s[1], s[2]],
            "2 ta bosqich": [s[0], s[1]],
            "4 ta bosqich": s + [s[0]],
        }
        for name, st in cases.items():
            with self.subTest(name):
                r = await self.http.put("/api/settings", json={"stages": {"stages": st, "remind": rm}})
                self.assertEqual(r.status_code, 422)
        r = await self.http.put("/api/settings", json={"stages": {"stages": s, "remind": dict(rm, sec=-1)}})
        self.assertEqual(r.status_code, 422)
        r = await self.http.put("/api/settings", json={"telegram_chats": {"staff": ["abc"]}})
        self.assertEqual(r.status_code, 422)


# ==========================================================================================
# 5. Kassa dasturi va ombor: chek yo'q, ombor kam qoldi
# ==========================================================================================
class _FailPos(PosAdapter):
    name = "fail"

    def __init__(self, check=True, orders=None, stock=None):
        self.c, self.o, self.s = check, orders, stock

    async def check(self):
        if isinstance(self.c, Exception):
            raise self.c
        return self.c

    async def orders(self, since_ts):
        if isinstance(self.o, Exception):
            raise self.o
        return self.o or []

    async def stock(self):
        if isinstance(self.s, Exception):
            raise self.s
        return self.s or []


class PosEdge(TmpMixin, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp_setup()
        p = mock.patch.object(inv_mod, "RECEIPT_GRACE_SEC", 0)
        p.start()
        self.addCleanup(p.stop)
        self.hub, self.sent = Hub(), []
        outer = self

        class Tg:
            fail = False

            async def send_event(self, e, clip, snap, roles=None):
                if Tg.fail:
                    raise RuntimeError("telegram yiqildi")
                outer.sent.append(e)
                return []
        self.Tg = Tg
        self.pos = MockPos(str(self.tmp / "pos.json"))
        self.svc = InventoryService(self.db, self.pos, Tg(), self.hub)
        self.zone = self.db.zone_save({"name": "Stol 4", "kind": "table", "polygon": SQUARE, "pos_table": "4"})

    def use(self, adapter):
        self.svc.pos = adapter

    async def test_empty_pos(self):
        self.pos._save({"orders": [], "stock": []})
        st = await self.svc.sync()
        self.assertEqual((st["connected"], st["orders_today"], st["low_count"], st["last_error"]), (True, 0, 0, None))
        now = time.time()
        await self.svc.check_receipt(self.zone, now - 1800, now - 60, demo=False)
        self.assertEqual(len(self.db.events(kind="no_receipt")), 1)       # chek umuman yo'q: signal

    async def test_pos_not_connected_module(self):
        self.use(PosAdapter())
        st = await self.svc.sync()
        self.assertEqual((st["enabled"], st["connected"]), (False, False))
        now = time.time()
        await self.svc.check_receipt(self.zone, now - 1800, now - 60, demo=False)
        self.assertEqual(self.db.events(), [])

    async def test_pos_unreachable_variants_no_false_alarm(self):
        now = time.time()
        for name, adapter, msg in (
            ("check False", _FailPos(check=False), "POS javob bermadi"),
            ("check xato", _FailPos(check=ConnectionError("uzildi")), "Kassadan ma'lumot o'qilmadi"),
            ("orders xato", _FailPos(orders=TimeoutError("sekin")), "Kassadan ma'lumot o'qilmadi"),
            ("stock xato", _FailPos(stock=ValueError("buzuq")), "Kassadan ma'lumot o'qilmadi"),
        ):
            with self.subTest(name):
                self.use(adapter)
                st = await self.svc.sync()
                self.assertEqual((st["connected"], st["last_error"]), (False, msg))
                await self.svc.check_receipt(self.zone, now - 1800, now - 60, demo=False)
        self.assertEqual(self.db.events(), [])
        self.assertEqual(self.db.stock(), [])                             # yarim ma'lumot yozilmagan

    async def test_pos_recovers_after_outage(self):
        self.use(_FailPos(check=ConnectionError("uzildi")))
        await self.svc.sync()
        self.use(self.pos)
        st = await self.svc.sync()
        self.assertEqual((st["connected"], st["last_error"]), (True, None))

    async def test_receipt_rules(self):
        now = time.time()
        self.pos.add_order("4", 100000, closed=True, ts=now - 30)
        self.pos._save({**self.pos._load(), "orders": [dict(o, status="canceled") for o in self.pos._load()["orders"]]})
        await self.svc.check_receipt(self.zone, now - 1800, now - 60, demo=False)
        self.assertEqual(len(self.db.events(kind="no_receipt")), 1)       # bekor qilingan chek hisobga olinmaydi
        self.pos.add_order("4", 0, closed=False, ts=now - 30)             # ochiq chek (hali yopilmagan)
        await self.svc.check_receipt(self.zone, now - 1800, now - 60, demo=False)
        self.assertEqual(len(self.db.events(kind="no_receipt")), 1)

    async def test_session_length_boundaries(self):
        now = time.time()
        await self.svc.check_receipt(self.zone, now, now - 500, demo=False)      # chiqish o'tirishdan oldin (manfiy)
        await self.svc.check_receipt(self.zone, now - 100, now, demo=False)      # 100 s < 120 s
        self.assertEqual(self.db.events(kind="no_receipt"), [])
        await self.svc.check_receipt(self.zone, now - 120, now, demo=False)      # aynan chegara
        self.assertEqual(len(self.db.events(kind="no_receipt")), 1)
        z = self.db.zone_save({"name": "Stol 9", "kind": "table", "polygon": SQUARE, "pos_table": ""})
        await self.svc.check_receipt(z, now - 1800, now, demo=False)             # pos_table bo'sh
        self.assertEqual(len(self.db.events(kind="no_receipt")), 1)

    async def test_5000_stock_items_and_orders(self):
        now = time.time()
        self.pos._save({"stock": [{"external_id": f"i{i}", "name": f"Tovar {i}", "unit": "kg", "qty": i} for i in range(5000)],
                        "orders": [{"external_id": f"o{i}", "table_ref": str(i % 30), "opened_at": iso(now - 600), "closed_at": iso(now),
                                    "total": 1000.0, "status": "closed", "ts": now} for i in range(5000)]})
        t0 = time.time()
        st = await self.svc.sync()
        self.assertLess(time.time() - t0, 30)
        self.assertEqual((st["connected"], len(self.db.stock()), st["orders_today"]), (True, 5000, 200))   # ro'yxat 200 bilan cheklangan
        self.assertEqual(self.db._all("SELECT COUNT(*) c FROM pos_orders")[0]["c"], 5000)

    async def test_low_stock_boundaries(self):
        self.pos._save({"orders": [], "stock": [
            {"external_id": "a", "name": "A", "unit": "kg", "qty": 5}, {"external_id": "b", "name": "B", "unit": "kg", "qty": 5.1},
            {"external_id": "c", "name": "C", "unit": "kg", "qty": 0}, {"external_id": "d", "name": "D", "unit": "kg", "qty": 1},
            {"external_id": "e", "name": "E", "unit": "kg", "qty": -3}]})
        await self.svc.sync()
        ids = {s["external_id"]: s["id"] for s in self.db.stock()}
        for k, mn in (("a", 5), ("b", 5), ("c", 0), ("e", 0)):             # d: chegara qo'yilmagan
            self.db.stock_set_min(ids[k], mn)
        await self.svc.sync()
        names = sorted(e["note"].split(":")[0] for e in self.db.events(kind="low_stock"))
        self.assertEqual(names, ["A", "C", "E"])                          # qoldiq == chegara ham "kam"

    async def test_concurrent_syncs_one_low_stock_alert(self):
        await self.svc.sync()
        pom = next(s for s in self.db.stock() if s["external_id"] == "pomidor")
        self.db.stock_set_min(pom["id"], 5)
        await asyncio.gather(*[self.svc.sync() for _ in range(6)])
        self.assertEqual((len(self.db.events(kind="low_stock")), len(self.sent)), (1, 1))

    async def test_very_long_item_name(self):
        self.pos._save({"orders": [], "stock": [{"external_id": "u", "name": "Z" * 50_000, "unit": "kg", "qty": 1}]})
        await self.svc.sync()
        self.db.stock_set_min(self.db.stock()[0]["id"], 2)
        await self.svc.sync()
        e = self.db.events(kind="low_stock")[0]
        self.assertGreater(len(e["note"]), 50_000)
        self.assertIn("Ombor: kam qoldi", _caption(e))

    # Kamchilik (yashirin): Telegram yuborishdagi xato _check_low_stock dan sync() ga chiqadi va kassani
    # "uzildi" deb belgilaydi ("Kassadan ma'lumot o'qilmadi"), garchi kassa ishlayotgan bo'lsa ham. Bunda
    # stock_mark_alert allaqachon chaqirilgan, ya'ni signal 6 soatgacha qayta yuborilmaydi. Hozirgi Notifier
    # xatoni ichida yutadi, shuning uchun amalda faqat boshqa istisnolar (masalan baza) bu yo'lga tushadi.
    async def test_telegram_failure_does_not_mark_pos_disconnected(self):
        await self.svc.sync()
        pom = next(s for s in self.db.stock() if s["external_id"] == "pomidor")
        self.db.stock_set_min(pom["id"], 5)
        self.Tg.fail = True
        st = await self.svc.sync()
        self.assertTrue(st["connected"], st["last_error"])

    # Kamchilik: parse_payload() yaroqsiz sonni jimgina 0 ga aylantiradi (_num). Ombor qoldig'i "abc" kelsa
    # tovar "0 kg qoldi" bo'lib qoladi va chegara qo'yilgan bo'lsa SOXTA "kam qoldi" signali ketadi.
    def test_webhook_garbage_stock_qty_is_not_zero(self):
        _, stock = parse_payload({"stock": [{"external_id": "un", "name": "Un", "qty": "abc"}]})
        self.assertTrue(stock == [] or stock[0].qty is None)

    # Kamchilik: "nan" summa/qoldiq float('nan') bo'ladi, SQLite uni NULL deb yozadi va NOT NULL cheklovi
    # sync() ni yiqitadi. Webhook tomonidagi chek _pushed_orders da (oxirgi 1000 ta) qolgani uchun HAR
    # keyingi sync shu xato bilan tugaydi: butun kassa ma'lumoti to'xtaydi.
    async def test_webhook_nan_total_does_not_poison_sync(self):
        wh = WebhookPos("", "")
        self.use(wh)
        wh.push({"orders": [{"external_id": "X", "table_ref": "4", "closed_at": "2026-12-20T09:00:00Z", "total": "nan"}]})
        st = await self.svc.sync()
        self.assertTrue(st["connected"], st["last_error"])
        wh.push({"orders": [{"external_id": "Y", "table_ref": "4", "closed_at": "2026-12-20T09:05:00Z", "total": 5}]})
        self.assertEqual((await self.svc.sync())["last_error"], None)

    # Kamchilik: {"orders": 5} yoki {"stock": 7} (ro'yxat emas) parse_payload ichida TypeError beradi
    # (`for o in data.get("orders") or []`), webhook 422 o'rniga 500 qaytaradi.
    def test_webhook_payload_lists_wrong_type(self):
        for data in ({"orders": 5}, {"stock": 7}, {"orders": True}):
            with self.subTest(data):
                self.assertEqual(parse_payload(data), ([], []))

    def test_webhook_payload_messy_but_survivable(self):
        orders, stock = parse_payload({"orders": [
            {"external_id": "a", "table_ref": None, "total": "abc", "opened_at": "kecha", "closed_at": "2026-99-99"},
            {"external_id": "b", "table_ref": "", "total": None, "status": "weird"},
            {"external_id": ["x"], "total": "1 000,5"}, "matn", 5, None, {"table_ref": "1"}],
            "stock": [{"external_id": "s", "qty": None}, {"name": "ID yo'q"}, "x"]})
        self.assertEqual([o.external_id for o in orders], ["a", "b", "['x']"])
        self.assertEqual((orders[0].table_ref, orders[0].opened_at, orders[0].closed_at, orders[0].total), (None, None, None, 0.0))
        self.assertEqual((orders[1].table_ref, orders[1].status, orders[2].total), (None, "weird", 1000.5))
        self.assertEqual(stock, [])                     # qoldig'i yo'q tovar 0 deb olinmaydi (soxta "kam qoldi" bo'lmasin)
        self.assertEqual([(s.external_id, s.qty) for s in parse_payload({"stock": [{"external_id": "s", "qty": 0}, {"external_id": "t", "qty": ""}]})[1]],
                         [("s", 0.0)])                  # haqiqiy 0 esa saqlanadi
        self.assertEqual(parse_payload({}), ([], []))
        self.assertEqual(parse_payload({"orders": None, "stock": None}), ([], []))

    async def test_webhook_pull_failure(self):
        wh = WebhookPos("http://127.0.0.1:9/x", "t")
        wh._pull = mock.AsyncMock(side_effect=httpx.ConnectError("uzildi"))
        self.assertFalse(await wh.check())
        self.use(wh)
        st = await self.svc.sync()
        self.assertEqual((st["connected"], st["last_error"]), (False, "POS javob bermadi"))
        wh._pull = mock.AsyncMock(return_value=None)                      # javob bo'sh
        self.assertEqual((await wh.orders(0), await wh.stock()), ([], []))
        wh._pull = mock.AsyncMock(return_value={"orders": "yo'q", "stock": {"a": 1}})
        self.assertEqual((await wh.orders(0), await wh.stock()), ([], []))

    async def test_poster_unreachable_and_garbage(self):
        p = PosterPos("demo", "tok")
        with mock.patch.object(PosterPos, "_get", mock.AsyncMock(side_effect=httpx.ConnectError("uzildi"))):
            self.assertFalse(await p.check())
            with self.assertRaises(httpx.ConnectError):
                await p.orders(time.time())
            self.use(p)
            st = await self.svc.sync()
            self.assertEqual((st["connected"], st["last_error"]), (False, "POS javob bermadi"))
        with mock.patch.object(PosterPos, "_get", mock.AsyncMock(return_value={"x": 1})):    # ro'yxat o'rniga lug'at
            self.assertEqual((await p.orders(time.time()), await p.stock()), ([], []))
        rows = [{"transaction_id": 1, "date_start": "kecha", "date_close": "0000-00-00 00:00:00", "payed_sum": "-5", "status": "9"}]
        with mock.patch.object(PosterPos, "_get", mock.AsyncMock(return_value=rows)):
            o = (await p.orders(time.time()))[0]
            self.assertEqual((o.opened_at, o.closed_at, o.status, o.total), (None, None, "closed", -0.05))

    def test_mock_pos_adjust_stock_clamps_and_corrupt_file(self):
        self.assertEqual(self.pos.adjust_stock("pomidor", -1000), 0.0)    # manfiy qoldiq bo'lmaydi
        self.assertIsNone(self.pos.adjust_stock("yo'q", 1))
        (self.tmp / "pos.json").write_text("{buzuq json", encoding="utf-8")
        self.assertEqual(self.pos._load(), {"orders": [], "stock": []})   # buzilgan fayl: yiqilmaydi


class PosApi(TmpMixin, ApiMixin, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp_setup()
        self.pos = MockPos(str(self.tmp / "pos.json"))
        self.svc = InventoryService(self.db, self.pos, NS(send_event=mock.AsyncMock(return_value=[])), Hub())
        self.api_setup(inv=self.svc)

    async def test_mock_endpoints_bad_input(self):
        for url, body in (("/api/pos/mock/order", {"table_ref": "", "total": 1}), ("/api/pos/mock/order", {"table_ref": "4", "total": -5}),
                          ("/api/pos/mock/order", {"table_ref": "x" * 41}), ("/api/pos/mock/order", {}),
                          ("/api/pos/mock/stock", {"external_id": "", "delta": 1}), ("/api/pos/mock/stock", {"external_id": "un"}),
                          ("/api/pos/mock/stock", {"external_id": "un", "delta": "ko'p"})):
            with self.subTest(url=url, body=body):
                self.assertEqual((await self.http.post(url, json=body)).status_code, 422)
        self.assertEqual((await self.raw(self.http, "POST", "/api/pos/mock/order", b"{xato")).status_code, 422)
        self.assertEqual((await self.http.post("/api/pos/mock/stock", json={"external_id": "yo'q", "delta": 1})).status_code, 404)
        r = await self.http.post("/api/pos/mock/stock", json={"external_id": "pomidor", "delta": -9999})
        self.assertEqual((r.status_code, r.json()["qty"]), (200, 0.0))
        r = await self.http.post("/api/pos/mock/order", json={"table_ref": "4", "total": 0})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len((await self.http.get("/api/pos/orders")).json()), 1)

    async def test_mock_endpoints_refused_when_not_simulator(self):
        self.svc.use(PosAdapter())
        for url, body in (("/api/pos/mock/order", {"table_ref": "4", "total": 1}), ("/api/pos/mock/stock", {"external_id": "un", "delta": 1})):
            self.assertEqual((await self.http.post(url, json=body)).status_code, 409)

    async def test_min_qty_bad_input(self):
        await self.svc.sync()
        item = self.db.stock()[0]["id"]
        for name, resp in (("manfiy", await self.http.put(f"/api/stock/{item}", json={"min_qty": -1})),
                           ("matn", await self.http.put(f"/api/stock/{item}", json={"min_qty": "ko'p"})),
                           ("buzuq JSON", await self.raw(self.http, "PUT", f"/api/stock/{item}", b"{"))):
            with self.subTest(name):
                self.assertEqual(resp.status_code, 422)
        self.assertEqual((await self.http.put("/api/stock/99999", json={"min_qty": 1})).status_code, 404)
        r = await self.http.put(f"/api/stock/{item}", json={"min_qty": None})        # chegarani olib tashlash
        self.assertEqual((r.status_code, r.json()["low"]), (200, False))
        r = await self.http.put(f"/api/stock/{item}", json={"min_qty": 1e12})
        self.assertEqual((r.status_code, r.json()["low"]), (200, True))

    # Kamchilik: {"min_qty": NaN} da ham 422 javobini yasash ValueError bilan yiqiladi (500). Yuqoridagi zona testi bilan bir sabab.
    async def test_min_qty_nan_gives_422_not_500(self):
        await self.svc.sync()
        r = await self.raw(self.http, "PUT", f"/api/stock/{self.db.stock()[0]['id']}", b'{"min_qty": NaN}')
        self.assertEqual(r.status_code, 422)

    async def test_pos_config_bad_input(self):
        for name, body in (("provider noma'lum", {"provider": "1c"}), ("akkaunt belgi", {"provider": "poster", "account": "a b", "token": "t"}),
                           ("akkaunt uzun", {"provider": "poster", "account": "a" * 61, "token": "t"}),
                           ("url ftp", {"provider": "webhook", "url": "ftp://x"}), ("url bo'sh joy", {"provider": "webhook", "url": "http://a b"}),
                           ("token uzun", {"provider": "poster", "account": "a", "token": "t" * 301})):
            with self.subTest(name):
                self.assertEqual((await self.http.put("/api/pos/config", json=body)).status_code, 422)
        self.assertEqual((await self.http.put("/api/pos/config", json={"provider": "poster", "account": "demo"})).status_code, 422)
        self.assertEqual((await self.http.put("/api/pos/config", json={"provider": "webhook"})).status_code, 422)
        self.assertEqual(self.conf["provider"], "none")                               # hech narsa saqlanmadi

    async def test_webhook_auth_and_bad_json(self):
        self.svc.use(WebhookPos("", ""))
        good = {"orders": [{"external_id": "A1", "table_ref": "4", "closed_at": "2026-12-20T09:40:00Z", "total": 1000}],
                "stock": [{"external_id": "un", "name": "Un", "unit": "kg", "qty": 3}]}
        url = "/api/pos/webhook"
        self.assertEqual((await self.anon.post(url, json=good)).status_code, 401)
        self.assertEqual((await self.anon.post(url, json=good, headers={"X-Camora-Secret": "noto'g'ri"})).status_code, 401)
        self.assertEqual((await self.anon.post(url, json=good, headers={"X-Camora-Secret": ""})).status_code, 401)
        ok = {"X-Camora-Secret": "sec"}
        self.assertEqual((await self.raw(self.anon, "POST", url, b"{xato", headers=ok)).status_code, 422)
        self.assertEqual((await self.raw(self.anon, "POST", url, b"[1,2]", headers=ok)).status_code, 422)
        self.assertEqual((await self.raw(self.anon, "POST", url, b"", headers=ok)).status_code, 422)
        r = await self.anon.post(url, json=good, headers=ok)
        self.assertEqual((r.status_code, r.json()["orders"], r.json()["stock"]), (200, 1, 1))
        r = await self.anon.post(url, json=good, headers=ok)                          # bir xil chek ikkinchi marta: ikkilanmaydi
        self.assertEqual(self.db._all("SELECT COUNT(*) c FROM pos_orders")[0]["c"], 1)

    async def test_webhook_refused_when_provider_is_not_webhook(self):
        r = await self.anon.post("/api/pos/webhook", json={}, headers={"X-Camora-Secret": "sec"})
        self.assertEqual(r.status_code, 409)

    # Kamchilik: sarlavhada ASCII bo'lmagan belgi bo'lsa hmac.compare_digest(str, str) TypeError tashlaydi
    # va 401 o'rniga 500 chiqadi (api.py pos_webhook). Parolsiz so'rov ham shu yo'lga kirishi mumkin.
    async def test_webhook_non_ascii_secret_gives_401(self):
        self.svc.use(WebhookPos("", ""))
        r = await self.anon.post("/api/pos/webhook", json={}, headers={"X-Camora-Secret": b"\xe9\xff"})
        self.assertEqual(r.status_code, 401)

    # Kamchilik: yuqoridagi parse_payload xatosining API ko'rinishi: {"orders": 5} 422 emas, 500.
    async def test_webhook_orders_not_a_list_gives_422_not_crash(self):
        self.svc.use(WebhookPos("", ""))
        r = await self.anon.post("/api/pos/webhook", json={"orders": 5}, headers={"X-Camora-Secret": "sec"})
        self.assertIn(r.status_code, (200, 422))


if __name__ == "__main__":
    unittest.main()
