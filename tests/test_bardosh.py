"""Bardoshlik: tahlil oqimi jim o'lmaydi (xato, model yuklanmasa) va Telegram-bot qayta ishga tushadi.

Kamera, model va Telegram soxta; tarmoqqa chiqilmaydi.
"""
import asyncio
import time
import unittest
from types import SimpleNamespace as NS
from unittest import mock

import numpy as np

from app import bot as bot_mod
from app import pipeline
from app.bot import Notifier
from app.pipeline import Analyzer


class _Cap:
    """Har chaqiruvda yangi kadr beradi."""
    def __init__(self):
        self.n, self.frame = 0, np.zeros((120, 160, 3), np.uint8)

    def get(self):
        self.n += 1
        time.sleep(0.01)
        return self.frame, time.time(), self.n


class _Det:
    def detect(self, frame):
        return []


def wait_for(cond, sec=5.0):
    end = time.time() + sec
    while time.time() < end and not cond():
        time.sleep(0.01)
    return cond()


class AnalyzerResilience(unittest.TestCase):
    def make(self, make_detector=_Det):
        an = Analyzer(_Cap(), make_detector, [], False, 100.0, on_event=lambda e: None)
        self.addCleanup(lambda: (an.stop(), an._thread.join(5)))
        return an

    def test_loop_survives_unexpected_error(self):
        """engine.update bir marta xato tashlasa ham oqim tirik qoladi va keyingi kadrni ishlaydi."""
        an = self.make()
        calls = []

        def update(tracks, ts, w, h):
            calls.append(ts)
            if len(calls) == 1:
                raise RuntimeError("kutilmagan xato")
            return []
        an.engine.update = update
        with mock.patch("builtins.print") as pr:
            an.start()
            self.assertTrue(wait_for(lambda: len(calls) >= 3 and an.latest_jpeg is not None))
        self.assertTrue(an._thread.is_alive())
        self.assertEqual(sum("kadrni tahlil qilishda xato" in str(c) for c in pr.call_args_list), 1)

    def test_loop_survives_on_event_error_and_log_is_throttled(self):
        an = self.make()
        seen = []
        an.on_event = lambda ev: (_ for _ in ()).throw(RuntimeError("on_event yiqildi"))
        an.engine.update = lambda tracks, ts, w, h: seen.append(ts) or [{"type": "x", "zone_id": 1}]
        with mock.patch("builtins.print") as pr:
            an.start()
            self.assertTrue(wait_for(lambda: len(seen) >= 3))
        self.assertTrue(an._thread.is_alive())
        self.assertEqual(sum("kadrni tahlil qilishda xato" in str(c) for c in pr.call_args_list), 1)   # 10 s ichida bitta

    def test_one_bad_event_does_not_drop_the_rest(self):
        """Bir kadrda ikki hodisa: birinchisida on_event yiqilsa ham ikkinchisi yetib boradi; xato panelga ko'rinadi."""
        an = self.make()
        got, calls = [], []

        def update(tracks, ts, w, h):
            calls.append(ts)
            return [{"type": "x", "zone_id": 1}, {"type": "y", "zone_id": 2}] if len(calls) == 1 else []

        def on_event(ev):
            if ev["type"] == "x":
                raise RuntimeError("birinchi hodisa yiqildi")
            got.append(ev["type"])
        an.engine.update, an.on_event = update, on_event
        errors = []
        orig = time.sleep
        with mock.patch("builtins.print"), mock.patch.object(pipeline.time, "sleep", lambda s: (errors.append(an.loop_error), orig(s))):
            an.start()
            self.assertTrue(wait_for(lambda: len(calls) >= 3))
        self.assertEqual(got, ["y"])
        self.assertTrue(any(e and "birinchi hodisa" in e for e in errors))      # xato paytida loop_error to'lgan
        self.assertTrue(wait_for(lambda: an.loop_error is None))                # toza kadrdan keyin tozalanadi

    def test_events_survive_draw_error(self):
        """Chizish yiqilsa ham qoidalar chiqargan hodisa yo'qolmaydi (qoida uni qayta chiqarmaydi)."""
        an = self.make()
        got, calls = [], []

        def update(tracks, ts, w, h):
            calls.append(ts)
            return [{"type": "y", "zone_id": 2}] if len(calls) == 1 else []
        an.engine.update, an.on_event = update, lambda ev: got.append(ev["type"])
        an._draw = mock.Mock(side_effect=[RuntimeError("chizish yiqildi")] + [np.zeros((120, 160, 3), np.uint8)] * 1000)
        with mock.patch("builtins.print"):
            an.start()
            self.assertTrue(wait_for(lambda: len(calls) >= 3 and an.latest_jpeg is not None))
        self.assertEqual(got, ["y"])

    def test_model_retried_after_failure(self):
        """Model birinchi urinishda yuklanmasa, keyingisida yuklanadi va model_error tozalanadi."""
        tries = []

        def make():
            tries.append(1)
            if len(tries) == 1:
                raise RuntimeError("model yo'q")
            return _Det()
        an = self.make(make)
        with mock.patch.object(pipeline, "MODEL_RETRY_SEC", 0.05), mock.patch("builtins.print"):
            an.start()
            self.assertTrue(wait_for(lambda: an.detector is not None))
            self.assertEqual((len(tries), an.model_error), (2, None))
            self.assertTrue(wait_for(lambda: an.latest_jpeg is not None))

    def test_stop_is_fast_while_waiting_for_model(self):
        an = self.make(mock.Mock(side_effect=RuntimeError("model yo'q")))
        with mock.patch("builtins.print"):
            an.start()
            self.assertTrue(wait_for(lambda: an.model_error is not None))
            t0 = time.time()
            an.stop()
            an._thread.join(5)
        self.assertFalse(an._thread.is_alive())
        self.assertLess(time.time() - t0, 3)       # MODEL_RETRY_SEC (60 s) to'liq kutilmaydi


class BotResilience(unittest.IsolatedAsyncioTestCase):
    def make(self, chats=None):
        n = Notifier("tok", lambda: chats or {"staff": [], "manager": [5], "owner": []},
                     mock.AsyncMock(return_value={"id": 1}), mock.AsyncMock(return_value={}))
        n._stopped = asyncio.Event()
        return n

    async def test_start_text_has_no_dashboard(self):
        msg = NS(chat=NS(id=77), answer=mock.AsyncMock())
        await self.make()._cmd_start(msg)
        self.assertEqual(msg.answer.await_args.args[0],
                         "Camora boti. Chat raqamingiz: 77. Shu raqamni Camora'ni o'rnatgan odamga yuboring: u sizni ro'yxatga qo'shadi.")

    async def test_callback_from_unknown_chat_gets_alert(self):
        n = self.make()
        cb = NS(message=NS(chat=NS(id=999)), data="fb:1:ok", from_user=NS(full_name="X"), answer=mock.AsyncMock())
        await n._on_callback(cb)
        cb.answer.assert_awaited_once_with("Bu chat Camora'ga ulanmagan", show_alert=True)
        n.on_feedback.assert_not_awaited()

    async def test_callback_without_message_is_answered(self):
        cb = NS(message=None, data="fb:1:ok", from_user=NS(full_name="X"), answer=mock.AsyncMock())
        await self.make()._on_callback(cb)
        cb.answer.assert_awaited_once_with()

    async def test_poll_restarts_after_failure(self):
        n = self.make()
        n.bot = object()
        n.dp = NS(start_polling=mock.AsyncMock(side_effect=[RuntimeError("tarmoq"), RuntimeError("yana"), None]))
        with mock.patch.object(bot_mod, "POLL_DELAYS", (0.01, 0.02)), self.assertLogs(level="WARNING"):
            await asyncio.wait_for(n._poll(), 5)
        self.assertEqual(n.dp.start_polling.await_count, 3)

    async def test_poll_stops_retrying_after_stop(self):
        n = self.make()
        n.bot = object()
        n.dp = NS(start_polling=mock.AsyncMock(side_effect=RuntimeError("tarmoq")))
        with mock.patch.object(bot_mod, "POLL_DELAYS", (30,)), self.assertLogs(level="WARNING"):
            task = asyncio.create_task(n._poll())
            await asyncio.sleep(0.1)
            n._stopped.set()
            await asyncio.wait_for(task, 2)         # 30 s kutilmaydi
        self.assertEqual(n.dp.start_polling.await_count, 1)


if __name__ == "__main__":
    unittest.main()
