from __future__ import annotations

from datetime import date
from decimal import Decimal

from ..models import NormalizedTx


def build_enrichment_index(
    enrichment_txs: list[NormalizedTx],
) -> dict[tuple[date, Decimal], list[NormalizedTx]]:
    """Index Alipay / WeChat transactions by (date, amount) for cross-channel product detail enrichment."""
    idx: dict[tuple[date, Decimal], list[NormalizedTx]] = {}
    for tx in enrichment_txs:
        idx.setdefault((tx.trans_date, tx.amount), []).append(tx)
    return idx


def lookup_enrichment(
    bank_tx: NormalizedTx,
    enrichment_index: dict[tuple[date, Decimal], list[NormalizedTx]],
) -> str:
    """Return enriched product description if an Alipay/WeChat record matches this bank tx."""
    if not enrichment_index:
        return ""
    candidates = [
        c for c in (enrichment_index.get((bank_tx.trans_date, bank_tx.amount)) or [])
        if c.adapter != bank_tx.adapter
    ]
    if not candidates:
        return ""
    tail = bank_tx.account_key.split("_")[-1] if "_" in bank_tx.account_key else ""
    for cand in candidates:
        if tail and tail in cand.pay_method:
            return f"[{cand.adapter}] {cand.description}"
    if len(candidates) == 1:
        c = candidates[0]
        return f"[{c.adapter}] {c.description}"
    return ""
