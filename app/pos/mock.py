"""Simulyator: haqiqiy POS yo'q joyda demo uchun. Ma'lumot JSON faylda turadi."""
from __future__ import annotations

import json
import time
import uuid
from pathlib import Path

from .base import Order, PosAdapter, StockItem

SEED_STOCK = [
    ("mol-goshti", "Mol go'shti", "kg", 12.5),
    ("un", "Un", "kg", 40.0),
    ("guruch", "Guruch", "kg", 25.0),
    ("pomidor", "Pomidor", "kg", 3.0),
    ("piyoz", "Piyoz", "kg", 8.0),
    ("cola-05", "Coca-Cola 0,5", "dona", 48.0),
    ("non", "Non", "dona", 20.0),
    ("choy-qora", "Qora choy", "kg", 0.4),
]


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ts)) + ".000Z"


class MockPos(PosAdapter):
    name = "mock"
    supports_push = True

    def __init__(self, path: str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            self._save({"orders": [], "stock": [
                {"external_id": i, "name": n, "unit": u, "qty": q} for i, n, u, q in SEED_STOCK]})

    def _load(self) -> dict:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"orders": [], "stock": []}

    def _save(self, data: dict) -> None:
        self.path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")

    async def check(self) -> bool:
        return True

    async def orders(self, since_ts: float) -> list[Order]:
        out = []
        for o in self._load()["orders"]:
            if o.get("ts", 0) >= since_ts - 1:
                out.append(Order(o["external_id"], o.get("table_ref"), o.get("opened_at"), o.get("closed_at"),
                                 float(o.get("total", 0)), o.get("status", "closed"), o))
        return out

    async def stock(self) -> list[StockItem]:
        return [StockItem(s["external_id"], s["name"], s.get("unit", ""), float(s["qty"])) for s in self._load()["stock"]]

    # --- faqat simulyatorda bor
    def add_order(self, table_ref: str, total: float, closed: bool = True, ts: float | None = None) -> Order:
        ts = ts or time.time()
        d = self._load()
        o = {"external_id": uuid.uuid4().hex[:8], "table_ref": str(table_ref), "opened_at": _iso(ts - 600),
             "closed_at": _iso(ts) if closed else None, "total": float(total),
             "status": "closed" if closed else "open", "ts": ts}
        d["orders"].append(o)
        d["orders"] = d["orders"][-500:]
        self._save(d)
        return Order(o["external_id"], o["table_ref"], o["opened_at"], o["closed_at"], o["total"], o["status"], o)

    def adjust_stock(self, external_id: str, delta: float) -> float | None:
        d = self._load()
        for s in d["stock"]:
            if s["external_id"] == external_id:
                s["qty"] = round(max(0.0, float(s["qty"]) + delta), 3)
                self._save(d)
                return s["qty"]
        return None
