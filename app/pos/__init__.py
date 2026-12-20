"""POS / CRM / ERP adapterlari. Har adapter bir xil interfeysni beradi (base.py)."""
from .base import Order, PosAdapter, StockItem, make_adapter

__all__ = ["Order", "PosAdapter", "StockItem", "make_adapter"]
