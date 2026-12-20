"""Ombor va POS xizmati: sinxronlash, kam qoldiq signali, 'mehmon ketdi, chek yo'q' tekshiruvi."""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone

import cv2

from .config import CLIPS
from .db import Db, iso
from .pos import PosAdapter

log = logging.getLogger("camora.inventory")
LOW_REPEAT_SEC = 6 * 3600       # bir tovar uchun signal 6 soatda bir marta
RECEIPT_GRACE_SEC = 120         # mehmon ketgach kassa chekni yopishi uchun kutish
RECEIPT_BEFORE_SEC = 300        # chek o'tirishdan 5 daqiqagacha oldin ochilgan bo'lishi mumkin
MIN_SESSION_SEC = 120           # qisqa o'tirishlar (o'tib ketgan odam) tekshirilmaydi


def _ts(s: str | None) -> float | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


class InventoryService:
    def __init__(self, db: Db, adapter: PosAdapter, notifier, hub, sync_sec: int = 60):
        self.db, self.pos, self.notifier, self.hub = db, adapter, notifier, hub
        self.sync_sec = max(10, sync_sec)
        self.connected = False
        self.last_sync: str | None = None
        self.last_error: str | None = None
        self.events = None                      # EventService, main.py bog'laydi
        self._lock = asyncio.Lock()

    @property
    def enabled(self) -> bool:
        return self.pos.name != "none"

    def use(self, adapter: PosAdapter):
        """Kassa dashboarddan almashtirildi: dastur qayta ishga tushirilmaydi."""
        if self.pos.name == "mock" and adapter.name != "mock":     # "Ulanmagan" tanlansa ham
            self.db.pos_clear()
        self.pos, self.connected, self.last_sync, self.last_error = adapter, False, None, None

    def status(self) -> dict:
        return {"provider": self.pos.name, "enabled": self.enabled, "connected": self.connected,
                "last_sync": self.last_sync, "last_error": self.last_error,
                "supports_push": self.pos.supports_push,
                "orders_today": self.db.pos_orders_count_today(),
                "low_count": sum(1 for s in self.db.stock() if s["low"])}

    # --- sinxronlash
    async def sync(self) -> dict:
        if not self.enabled:
            return self.status()
        async with self._lock:
            try:
                self.connected = await self.pos.check()
                if self.connected:
                    stock = await self.pos.stock()
                    orders = await self.pos.orders(time.time() - 36 * 3600)
                    self.db.stock_upsert([(s.external_id, s.name, s.unit, s.qty) for s in stock])
                    self.db.pos_orders_upsert([(o.external_id, o.table_ref, o.opened_at, o.closed_at, o.total, o.status)
                                               for o in orders])
                    self.last_sync, self.last_error = iso(), None
                    await self._check_low_stock()
                else:
                    self.last_error = "POS javob bermadi"
            except Exception as e:  # noqa: BLE001
                self.connected, self.last_error = False, "Kassadan ma'lumot o'qilmadi"
                log.warning("POS sinxronlash xatosi: %s", type(e).__name__)  # matnida token bo'lishi mumkin
        await self.hub.broadcast({"type": "pos", **self.status()})
        return self.status()

    async def loop(self):
        while True:
            await self.sync()
            await asyncio.sleep(self.sync_sec)

    async def _check_low_stock(self):
        now = time.time()
        for s in self.db.stock():
            if not s["low"]:
                continue
            last = _ts(s["low_alert_at"])
            if last and now - last < LOW_REPEAT_SEC:
                continue
            note = f"{s['name']}: {s['qty']:g} {s['unit']} qoldi, chegara {s['min_qty']:g} {s['unit']}."
            self.db.stock_mark_alert(s["id"], iso(now))
            await self._emit("low_stock", 0, "Ombor", note, people=None, value=s["qty"], demo=False)

    # --- chek tekshiruvi
    async def check_receipt(self, zone: dict, seated_at: float, left_at: float, demo: bool, frame=None):
        """session_end dan chaqiriladi. Kassa chekni kechroq yopishi mumkin, shuning uchun kutib tekshiriladi."""
        if not self.enabled or not zone.get("pos_table") or left_at - seated_at < MIN_SESSION_SEC:
            return
        await asyncio.sleep(RECEIPT_GRACE_SEC)
        await self.sync()
        if not self.connected:
            return  # POS ishlamasa soxta signal bermaymiz
        if self.db.pos_orders_for_table(str(zone["pos_table"]), seated_at - RECEIPT_BEFORE_SEC, left_at + RECEIPT_GRACE_SEC):
            return
        mins = int((left_at - seated_at) // 60)
        note = f"Kassada {zone['pos_table']}-stol uchun chek topilmadi. Mehmonlar {mins} daqiqa o'tirdi."
        await self._emit("no_receipt", zone["id"], zone["name"], note, people=None,
                         value=left_at - seated_at, demo=demo, frame=frame, ts=left_at)

    async def _emit(self, kind, zone_id, zone_name, note, people, value, demo, frame=None, ts=None):
        e = self.db.event_create(zone_id=zone_id, zone_name=zone_name, kind=kind, created_at=iso(ts),
                                 value_sec=round(float(value or 0), 1), people=people, note=note, demo=int(demo))
        snap = None
        if frame is not None and await asyncio.to_thread(cv2.imwrite, str(CLIPS / f"{e['id']}.jpg"), frame):
            snap = f"{e['id']}.jpg"
            e = self.db.event_update(e["id"], snapshot=snap)
        await self.hub.broadcast({"type": "event_new", "event": {k: v for k, v in e.items() if k != "tg_targets"}})
        try:
            targets = await self.notifier.send_event(e, None, str(CLIPS / snap) if snap else None)
        except Exception as ex:  # noqa: BLE001
            log.warning("Telegramga yuborilmadi: %s", type(ex).__name__)  # xabar xatosi sinxronlashga tegmaydi
            targets = []
        if targets:
            self.db.event_update(e["id"], tg_targets=[list(t) for t in targets])
        return e
