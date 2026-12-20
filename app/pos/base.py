"""Umumiy interfeys: Camora POS tizimini faqat shu ikki ko'rinishda ko'radi."""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Order:
    external_id: str            # POS'dagi chek raqami
    table_ref: str | None       # POS'dagi stol belgisi (zona sozlamasida shu yoziladi)
    opened_at: str | None       # ISO UTC
    closed_at: str | None       # ISO UTC, ochiq chekda None
    total: float                # so'mda
    status: str                 # open | closed | canceled
    raw: dict = field(default_factory=dict)


@dataclass
class StockItem:
    external_id: str
    name: str
    unit: str
    qty: float


class PosAdapter:
    name = "none"
    supports_push = False       # chek yaratishni qo'llaydimi (faqat simulyator)

    async def check(self) -> bool:
        """Ulanish bormi."""
        return False

    async def orders(self, since_ts: float) -> list[Order]:
        """since_ts (unix) dan keyin ochilgan yoki yopilgan cheklar."""
        return []

    async def stock(self) -> list[StockItem]:
        """Ombor qoldiqlari."""
        return []


def make_adapter(cfg) -> PosAdapter:
    p = (cfg.pos_provider or "none").lower()
    if p == "mock":
        from .mock import MockPos
        return MockPos(cfg.pos_mock_path)
    if p == "poster":
        from .poster import PosterPos
        return PosterPos(cfg.pos_account, cfg.pos_token)
    if p in ("webhook", "rest"):
        from .webhook import WebhookPos
        return WebhookPos(cfg.pos_url, cfg.pos_token)
    return PosAdapter()
