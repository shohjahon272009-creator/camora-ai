"""Poster POS (joinposter.com) adapteri. Token: Poster'da Sozlamalar -> Integratsiyalar -> API."""
from __future__ import annotations

import logging
import time
from datetime import datetime, timezone

import httpx

from .base import Order, PosAdapter, StockItem

log = logging.getLogger("camora.pos.poster")
STATUS = {"1": "open", "2": "closed", "3": "canceled"}


def _local_to_iso(s: str | None) -> str | None:
    """Poster vaqti akkaunt soat mintaqasida (mahalliy deb olinadi) -> ISO UTC."""
    if not s or s.startswith("0000"):
        return None
    try:
        d = datetime.strptime(s, "%Y-%m-%d %H:%M:%S").astimezone(timezone.utc)
        return d.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    except ValueError:
        return None


class PosterPos(PosAdapter):
    name = "poster"

    def __init__(self, account: str, token: str):
        self.base = f"https://{account.strip()}.joinposter.com/api/"
        self.token = token.strip()

    async def _get(self, method: str, **params) -> list | dict:
        params["token"] = self.token
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.get(self.base + method, params=params)
            r.raise_for_status()
            data = r.json()
        if "error" in data:
            raise RuntimeError(f"Poster xatosi {data.get('error')}: {data.get('message')}")
        return data.get("response", [])

    async def check(self) -> bool:
        try:
            await self._get("settings.getAllSettings")
            return True
        except Exception as e:  # noqa: BLE001
            log.warning("Poster ulanmadi: %s", type(e).__name__)  # manzilda token bor, yozilmaydi
            return False

    async def orders(self, since_ts: float) -> list[Order]:
        d_from = time.strftime("%Y%m%d", time.localtime(since_ts))
        d_to = time.strftime("%Y%m%d", time.localtime())
        rows = await self._get("dash.getTransactions", dateFrom=d_from, dateTo=d_to)
        out = []
        for r in rows if isinstance(rows, list) else []:
            # Poster summalarni tiyin (so'm x 100) ko'rinishida beradi
            total = float(r.get("payed_sum") or r.get("sum") or 0) / 100.0
            out.append(Order(str(r.get("transaction_id")), str(r.get("table_id") or "") or None,
                             _local_to_iso(r.get("date_start")), _local_to_iso(r.get("date_close")),
                             total, STATUS.get(str(r.get("status")), "closed"), r))
        return out

    async def stock(self) -> list[StockItem]:
        rows = await self._get("storage.getStorageLeftovers")
        return [StockItem(str(r.get("ingredient_id")), str(r.get("ingredient_name", "")),
                          str(r.get("ingredient_unit", "")), float(r.get("storage_ingredient_left") or 0))
                for r in (rows if isinstance(rows, list) else [])]
