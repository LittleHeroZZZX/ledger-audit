from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Optional

from ..models import BalanceCheckResult, BalanceSnapshot, NormalizedTx


def _bill_balance_delta(tx: NormalizedTx, target_asset_id: str) -> Optional[Decimal]:
    """Signed balance delta on target_asset_id caused by one Qianji bill."""
    is_from = tx.account_key == target_asset_id
    is_to = tx.target_account_key == target_asset_id
    if not (is_from or is_to):
        return None

    bt = int(tx.extra.get("bill_type", 0))
    if bt in (0, 5):  # Expense / reimburse-expense reduces asset (makes credit card more negative)
        return -tx.amount if is_from else None
    if bt == 20:  # Refund increases asset (reduces credit card debt)
        return tx.amount if is_from else None
    if bt == 1:  # Income increases asset
        return tx.amount if is_from else None
    if bt in (2, 3):  # Transfer / Repayment: from decreases, target increases
        if is_from and not is_to:
            return -tx.amount
        if is_to and not is_from:
            return tx.amount
    return None


def check_account_balance(
    account_id: str,
    account_label: str,
    qianji_asset_id: str,
    qianji_asset_name: str,
    bank_snap: Optional[BalanceSnapshot],
    qianji_snap: Optional[BalanceSnapshot],
    all_qianji_txs: list[NormalizedTx],
    tolerance: Decimal = Decimal("0.01"),
) -> Optional[BalanceCheckResult]:
    """Compare real bank balance as_of_date against Qianji reconstructed balance on the exact same date."""
    if bank_snap is None or qianji_snap is None:
        return None

    as_of = bank_snap.as_of_date
    after_count = 0
    after_net = Decimal("0.00")

    for tx in all_qianji_txs:
        if tx.trans_date <= as_of:
            continue
        delta = _bill_balance_delta(tx, qianji_asset_id)
        if delta is not None:
            after_count += 1
            after_net += delta

    # If current Qianji balance = balance(as_of) + after_net, then balance(as_of) = current - after_net
    qj_as_of = (qianji_snap.balance - after_net).quantize(Decimal("0.01"))
    gap = (bank_snap.balance - qj_as_of).quantize(Decimal("0.01"))
    is_balanced = abs(gap) <= tolerance

    if is_balanced:
        note = "总账余额分毫不差"
    elif gap < 0:
        note = f"银行真实余额比钱迹少 ¥{abs(gap):,.2f}（钱迹可能少记支出/多记退款或收入）"
    else:
        note = f"银行真实余额比钱迹多 ¥{abs(gap):,.2f}（钱迹可能多记支出/漏记退款或收入）"

    if qianji_snap.source_detail != "qianji_cloud":
        note += " · 注意：钱迹余额取自本地缓存，可能滞后于云端"

    return BalanceCheckResult(
        account_id=account_id,
        account_label=account_label,
        qianji_asset_name=qianji_asset_name,
        as_of_date=as_of,
        bank_balance=bank_snap.balance,
        bank_source=bank_snap.source_detail,
        credit_limit=bank_snap.credit_limit,
        available_limit=bank_snap.available_limit,
        qianji_current_balance=qianji_snap.balance,
        qianji_balance_source=qianji_snap.source_detail,
        qianji_after_tx_count=after_count,
        qianji_after_net_change=after_net.quantize(Decimal("0.01")),
        qianji_as_of_balance=qj_as_of,
        gap=gap,
        is_balanced=is_balanced,
        note=note,
    )
