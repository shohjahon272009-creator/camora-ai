"""Umumiy adapter: istalgan CRM/ERP ikki yo'l bilan ulanadi.

1. Push: tizim Camora'ga `POST /api/pos/webhook` yuboradi (sarlavha `X-Camora-Secret`).
2. Pull: `POS_URL` manzili shu JSON'ni qaytaradi, Camora uni har `POS_SYNC_SEC` da o'qiydi.

JSON ko'rinishi:
{"orders": [{"external_id": "A-102", "table_ref": "4", "opened_at": "2026-12-20T09:00:00Z",
             "closed_at": "2026-12-20T09:40:00Z", "total": 185000, "status": "closed"}],
 "stock":  [{"external_id": "un", "name": "Un", "unit": "kg", "qty": 40}]}
"""
from __future__ import annotations

import logging
import math
from datetime import datetime, timezone

import httpx

from .base import Order, PosAdapter, StockItem

log = logging.getLogger("camora.pos.webhook")


def _utc(v) -> str | None:
    """Tizimlar vaqtni har xil yozadi (Z, +05:00, mintaqasiz). Baza bir xil UTC ISO ko'rinishida solishtiradi."""
    if not v:
        return None
    try:
        d = datetime.fromisoformat(str(v).strip().replace("Z", "+00:00"))
    except ValueError:
        log.warning("vaqt o'qilmadi: %r", v)
        return None
    return d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")  # mintaqasiz vaqt: mahalliy


def _num(v) -> float | None:
    """Son o'qilmasa (yoki nan/inf bo'lsa) None: 0 deb olinsa, soxta "kam qoldi" signali ketadi, nan esa bazani yiqitadi."""
    try:
        x = float(str(v or 0).replace("\u00a0", "").replace(" ", "").replace(",", "."))
    except ValueError:
        log.warning("son o'qilmadi: %r", v)
        return None
    if not math.isfinite(x):
        log.warning("son cheksiz yoki nan: %r", v)
        return None
    return x


def parse_payload(data: dict) -> tuple[list[Order], list[StockItem]]:
    orders, stock = [], []
    rows = lambda k: data.get(k) if isinstance(data.get(k), list) else []  # ro'yxat bo'lmasa bo'sh
    for o in rows("orders"):
        if not isinstance(o, dict) or "external_id" not in o:
            continue
        orders.append(Order(str(o["external_id"]), (str(o["table_ref"]) if o.get("table_ref") not in (None, "") else None),
                            _utc(o.get("opened_at")), _utc(o.get("closed_at")), _num(o.get("total")) or 0.0,
                            str(o.get("status") or ("closed" if o.get("closed_at") else "open")), o))
    for s in rows("stock"):
        if not isinstance(s, dict) or "external_id" not in s:
            continue
        qty = _num(s["qty"]) if s.get("qty") not in (None, "") else None
        if qty is None:
            continue  # qoldiq yo'q yoki o'qilmadi: 0 deb olinsa soxta "kam qoldi" signali ketadi
        stock.append(StockItem(str(s["external_id"]), str(s.get("name") or s["external_id"]),
                               str(s.get("unit") or ""), qty))
    return orders, stock


class WebhookPos(PosAdapter):
    name = "webhook"

    def __init__(self, url: str, token: str):
        self.url = (url or "").strip()
        self.token = (token or "").strip()
        self.pushed_orders: list[Order] = []
        self.pushed_stock: list[StockItem] = []

    def push(self, data: dict) -> tuple[int, int]:
        orders, stock = parse_payload(data)
        self.pushed_orders = (self.pushed_orders + orders)[-1000:]
        if stock:
            self.pushed_stock = stock
        return len(orders), len(stock)

    async def _pull(self) -> dict | None:
        if not self.url:
            return None
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.get(self.url, headers=headers)
            r.raise_for_status()
            return r.json()

    async def check(self) -> bool:
        if not self.url:
            return True  # push rejimi: biz kutamiz, ulanish talab qilinmaydi
        try:
            await self._pull()
            return True
        except Exception as e:  # noqa: BLE001
            log.warning("POS_URL o'qilmadi: %s", type(e).__name__)
            return False

    async def orders(self, since_ts: float) -> list[Order]:
        data = await self._pull()
        pulled = parse_payload(data)[0] if data else []
        # bitta chek bir necha marta kelishi mumkin (ochildi, yopildi, bekor qilindi): oxirgi holati olinadi
        return list({o.external_id: o for o in pulled + self.pushed_orders}.values())

    async def stock(self) -> list[StockItem]:
        data = await self._pull()
        pulled = parse_payload(data)[1] if data else []
        return pulled or self.pushed_stock
