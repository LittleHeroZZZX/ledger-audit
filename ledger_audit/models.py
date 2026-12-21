from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Optional


@dataclass
class NormalizedTx:
    """Unified normalized transaction persisted in state/ledger.db across all adapters."""

    uid: str  # Deterministic unique ID per source record
    adapter: str  # "cmb_mail" | "alipay" | "wechat" | "qianji"
    source_detail: str  # "statement" | "daily" | "debit" | "csv" | "sqlite"
    account_key: str  # e.g. "credit_1234", "debit_5678", "alipay_yeb", or qianji asset_id
    kind: str  # "expense" | "refund" | "repay" | "installment" | "income" | "transfer_in" | "transfer_out" | "fx"
    trans_date: date
    post_date: Optional[date]
    trans_time: Optional[datetime]
    amount: Decimal  # Positive magnitude in CNY
    signed_amount: Decimal
    merchant: str
    description: str
    currency: str = "CNY"
    orig_amount: Optional[Decimal] = None
    statement_cycle: Optional[str] = None
    pay_method: str = ""  # For Alipay/WeChat cross-channel enrichment (e.g. "招商银行信用卡(1234)")
    category: str = ""
    target_account_key: Optional[str] = None
    target_account_name: str = ""
    account_name: str = ""
    balance_after: Optional[Decimal] = None
    raw_ref: str = ""  # Email ROWID / CSV filename:line / Qianji bill_id
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class StatementCycleMeta:
    """Monthly statement metadata (primarily for credit cards)."""

    adapter: str
    account_key: str
    cycle_name: str  # e.g. "2026-11"
    start_date: date
    end_date: date
    due_date: Optional[date]
    new_balance: Optional[Decimal]
    tx_count: int
    expense_total: Decimal
    refund_total: Decimal
    raw_ref: str = ""


@dataclass
class SyncStatus:
    """Watermark & freshness metadata for each adapter."""

    adapter: str
    cadence: str  # "daily" | "weekly" | "manual"
    last_sync_at: Optional[str]
    min_tx_date: Optional[str]
    max_tx_date: Optional[str]
    record_count: int
    max_stale_days: int
    is_stale: bool = False
    stale_reason: str = ""


@dataclass
class BalanceSnapshot:
    """Point-in-time real balance snapshot from a bank email or Qianji asset."""

    adapter: str  # "cmb_mail" | "qianji"
    account_key: str  # e.g. "credit_1234", "debit_5678", or qianji asset_id
    as_of_date: date
    as_of_time: Optional[datetime]
    balance: Decimal  # Signed balance (negative for credit card debt, positive for debit/cash)
    credit_limit: Optional[Decimal] = None
    available_limit: Optional[Decimal] = None
    source_detail: str = ""  # "daily_available_limit" | "debit_notice" | "qianji_cloud" | "qianji_sqlite_cached"
    raw_ref: str = ""


@dataclass
class BalanceCheckResult:
    """Hardcoded comparison of real bank balance vs Qianji same-day reconstructed balance."""

    account_id: str
    account_label: str
    qianji_asset_name: str
    as_of_date: date
    bank_balance: Decimal
    bank_source: str
    credit_limit: Optional[Decimal]
    available_limit: Optional[Decimal]
    qianji_current_balance: Decimal
    qianji_balance_source: str
    qianji_after_tx_count: int
    qianji_after_net_change: Decimal
    qianji_as_of_balance: Decimal
    gap: Decimal  # bank_balance - qianji_as_of_balance
    is_balanced: bool
    note: str = ""


@dataclass
class AuditIssue:
    """Deterministic reconciliation result item with stable fingerprint."""

    issue_id: str
    account_id: str
    account_label: str
    period_label: str
    status: str  # "cmb_only"|"qianji_only"|"amount_mismatch"|"wrong_account"|"self_refunded"|"next_cycle"|"date_shift"|"split_match"|"matched"
    external_tx: Optional[NormalizedTx] = None
    qianji_tx: Optional[NormalizedTx] = None
    qianji_txs: list[NormalizedTx] = field(default_factory=list)
    date_diff_days: Optional[int] = None
    note: str = ""
    enriched_detail: str = ""  # Optional cross-channel enrichment (e.g. Alipay product title)
    resolution_status: str = "open"  # "open" | "ignored" | "resolved" | "auto_ignored"
    resolution_reason: str = ""
    suggested_fix_cmd: str = ""


def compute_issue_id(
    account_id: str,
    status: str,
    tx_date: date,
    amount: Decimal,
    kind: str,
    desc: str,
    raw_ref: str = "",
) -> str:
    """Generate a stable 12-char issue fingerprint so resolved/ignored items stay silenced across runs."""
    base = f"{account_id}|{status}|{tx_date.isoformat()}|{amount:.2f}|{kind}|{desc[:40]}|{raw_ref}"
    return hashlib.sha256(base.encode("utf-8")).hexdigest()[:12]
