from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from itertools import combinations
from typing import Any, Optional

from ..models import AuditIssue, NormalizedTx, compute_issue_id
from .enricher import lookup_enrichment
from .fix_planner import generate_dry_run_fix_cmd


ANOMALY_STATUSES = {"cmb_only", "qianji_only", "amount_mismatch", "wrong_account"}


@dataclass
class AuditSectionResult:
    account_id: str
    account_label: str
    period_label: str
    external_account_key: str
    qianji_asset_id: str
    qianji_asset_name: str
    start_date: date
    end_date: date
    items: list[AuditIssue] = field(default_factory=list)
    ext_expense_total: Decimal = Decimal("0.00")
    qj_expense_total: Decimal = Decimal("0.00")
    ext_refund_total: Decimal = Decimal("0.00")
    qj_refund_total: Decimal = Decimal("0.00")
    ext_repay_total: Decimal = Decimal("0.00")
    qj_repay_total: Decimal = Decimal("0.00")
    ext_income_total: Decimal = Decimal("0.00")
    qj_income_total: Decimal = Decimal("0.00")

    def by_status(self, status: str) -> list[AuditIssue]:
        return [it for it in self.items if it.status == status]

    def open_anomalies(self) -> list[AuditIssue]:
        return [
            it
            for it in self.items
            if it.status in ANOMALY_STATUSES and it.resolution_status == "open"
        ]

    def silenced_anomalies(self) -> list[AuditIssue]:
        return [
            it
            for it in self.items
            if it.status in ANOMALY_STATUSES and it.resolution_status != "open"
        ]


def _direction_group_ext(tx: NormalizedTx) -> str:
    if tx.kind in ("expense", "installment", "transfer_out"):
        return "expense"
    if tx.kind == "refund":
        return "refund"
    if tx.kind == "repay":
        return "repay"
    if tx.kind in ("income", "transfer_in"):
        return "income"
    if tx.kind == "fx":
        return "expense" if tx.signed_amount > 0 else "income"
    return "expense"


def _direction_group_qj(tx: NormalizedTx, target_asset_id: str, is_credit: bool) -> Optional[str]:
    is_from = tx.account_key == target_asset_id
    is_to = tx.target_account_key == target_asset_id
    if not (is_from or is_to):
        return None
    bt = int(tx.extra.get("bill_type", 0))
    if bt in (0, 5):
        return "expense" if is_from else None
    if bt == 20:
        return "refund" if is_from else None
    if bt == 1:
        return "income" if is_from else None
    if bt == 3:
        if is_credit and is_to:
            return "repay"
        if not is_credit and is_from:
            return "repay"
        return None
    if bt == 2:
        if is_from:
            return "expense"
        if is_to:
            return "income"
    return None


def _global_direction_qj(tx: NormalizedTx) -> str:
    bt = int(tx.extra.get("bill_type", 0))
    if bt in (0, 5):
        return "expense"
    if bt == 20:
        return "refund"
    if bt == 3:
        return "repay"
    if bt == 1:
        return "income"
    return "transfer"


def _text_similarity(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    for prefix in ("支付宝-", "财付通-", "京东支付-", "拼多多支付-", "微信支付-"):
        a = a.replace(prefix, "")
    a_l, b_l = a.lower(), b.lower()
    if a_l in b_l or b_l in a_l:
        return 1.0
    sa = {ch for ch in a_l if ch.isalnum() or "\u4e00" <= ch <= "\u9fff"}
    sb = {ch for ch in b_l if ch.isalnum() or "\u4e00" <= ch <= "\u9fff"}
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / max(len(sa), len(sb))


def _best_date_diff(ext: NormalizedTx, qj: NormalizedTx) -> int:
    diffs = [abs((ext.trans_date - qj.trans_date).days)]
    if ext.post_date and ext.post_date != ext.trans_date:
        diffs.append(abs((ext.post_date - qj.trans_date).days))
    return min(diffs)


def _match_score(ext: NormalizedTx, qj: NormalizedTx) -> tuple[int, float, float]:
    ddiff = _best_date_diff(ext, qj)
    tsec = abs((ext.trans_time - qj.trans_time).total_seconds()) if (ext.trans_time and qj.trans_time) else 43200.0
    sim = _text_similarity(ext.description, qj.description)
    return (ddiff, -sim, tsec)


def _evaluate_ignore_rules(issue: AuditIssue, rules_cfg: dict[str, Any]) -> tuple[bool, str]:
    """Deterministically test configured ignore rules against an anomaly issue."""
    if issue.status not in ANOMALY_STATUSES:
        return False, ""
    for rule in rules_cfg.get("ignore_rules", []):
        if not rule.get("enabled", True):
            continue
        side = rule.get("side")
        if side and issue.status != side:
            continue
        tx = issue.external_tx or issue.qianji_tx
        if not tx:
            continue
        kinds = rule.get("kinds")
        if kinds and tx.kind not in kinds:
            continue
        max_amt = rule.get("max_amount")
        if max_amt is not None and tx.amount > Decimal(str(max_amt)):
            continue
        kw_any = rule.get("keyword_any")
        if kw_any:
            hay = f"{tx.description} {tx.category} {tx.merchant}".lower()
            if not any(str(k).lower() in hay for k in kw_any):
                continue
        return True, f"命中自动忽略规则 [{rule.get('id', 'rule')}]: {rule.get('description', '')}"
    return False, ""


def audit_account_period(
    account_id: str,
    account_label: str,
    period_label: str,
    external_account_key: str,
    qianji_asset_id: str,
    qianji_asset_name: str,
    is_credit: bool,
    ext_txs: list[NormalizedTx],
    all_qianji_txs: list[NormalizedTx],
    start_date: date,
    end_date: date,
    rules_cfg: dict[str, Any],
    resolutions: dict[str, dict[str, str]],
    include_kinds: Optional[set[str]] = None,
    next_cycle_ext_txs: Optional[list[NormalizedTx]] = None,
    enrichment_index: Optional[dict[tuple[date, Decimal], list[NormalizedTx]]] = None,
    exclude_qianji_uids: Optional[set[str]] = None,
) -> AuditSectionResult:
    """Pure hardcoded deterministic reconciliation for one account over [start_date, end_date]."""
    allowed = include_kinds or {"expense", "refund", "repay", "income"}
    date_window = int(rules_cfg.get("date_window_days", 3))
    amt_tol = Decimal(str(rules_cfg.get("amount_tolerance", "0.01")))
    mis_max_diff = Decimal(str(rules_cfg.get("amount_mismatch_max_diff", "5.00")))
    mis_max_ratio = Decimal(str(rules_cfg.get("amount_mismatch_max_ratio", "0.15")))
    self_ref_days = int(rules_cfg.get("self_refund_window_days", 14))
    enrich_idx = enrichment_index or {}

    filtered_ext: list[tuple[NormalizedTx, str]] = []
    for tx in ext_txs:
        if tx.account_key != external_account_key:
            continue
        if not (start_date <= tx.trans_date <= end_date):
            continue
        grp = _direction_group_ext(tx)
        if grp not in allowed:
            continue
        filtered_ext.append((tx, grp))

    pad_start = start_date - timedelta(days=date_window)
    pad_end = end_date + timedelta(days=date_window)
    qj_in_range: list[tuple[NormalizedTx, str]] = []
    qj_buffer: list[tuple[NormalizedTx, str]] = []
    qj_other: list[tuple[NormalizedTx, str]] = []

    excluded_qj = exclude_qianji_uids or set()
    for qtx in all_qianji_txs:
        if qtx.uid in excluded_qj:
            continue
        if not (pad_start <= qtx.trans_date <= pad_end):
            continue
        grp = _direction_group_qj(qtx, qianji_asset_id, is_credit)
        if grp is not None:
            if grp not in allowed:
                continue
            if start_date <= qtx.trans_date <= end_date:
                qj_in_range.append((qtx, grp))
            else:
                qj_buffer.append((qtx, grp))
        else:
            ogrp = _global_direction_qj(qtx)
            if ogrp in allowed or ogrp == "transfer":
                qj_other.append((qtx, ogrp))

    res = AuditSectionResult(
        account_id=account_id,
        account_label=account_label,
        period_label=period_label,
        external_account_key=external_account_key,
        qianji_asset_id=qianji_asset_id,
        qianji_asset_name=qianji_asset_name,
        start_date=start_date,
        end_date=end_date,
    )

    for tx, grp in filtered_ext:
        if grp == "expense":
            res.ext_expense_total += tx.amount
        elif grp == "refund":
            res.ext_refund_total += tx.amount
        elif grp == "repay":
            res.ext_repay_total += tx.amount
        elif grp == "income":
            res.ext_income_total += tx.amount

    for qtx, grp in qj_in_range:
        if grp == "expense":
            res.qj_expense_total += qtx.amount
        elif grp == "refund":
            res.qj_refund_total += qtx.amount
        elif grp == "repay":
            res.qj_repay_total += qtx.amount
        elif grp == "income":
            res.qj_income_total += qtx.amount

    used_ext: set[int] = set()
    used_qj: set[str] = set()
    used_other: set[str] = set()
    all_target_qj = qj_in_range + qj_buffer

    def _emit(
        status: str,
        ext_tx: Optional[NormalizedTx] = None,
        qj_tx: Optional[NormalizedTx] = None,
        qj_txs: Optional[list[NormalizedTx]] = None,
        ddiff: Optional[int] = None,
        note: str = "",
    ) -> None:
        ref_tx = ext_tx or qj_tx or (qj_txs[0] if qj_txs else None)
        assert ref_tx is not None
        iid = compute_issue_id(
            account_id=account_id,
            status=status,
            tx_date=ref_tx.trans_date,
            amount=ref_tx.amount,
            kind=ref_tx.kind,
            desc=ref_tx.description,
            raw_ref=ref_tx.raw_ref,
        )
        enriched = lookup_enrichment(ext_tx, enrich_idx) if ext_tx else ""
        item = AuditIssue(
            issue_id=iid,
            account_id=account_id,
            account_label=account_label,
            period_label=period_label,
            status=status,
            external_tx=ext_tx,
            qianji_tx=qj_tx,
            qianji_txs=qj_txs or [],
            date_diff_days=ddiff,
            note=note,
            enriched_detail=enriched,
        )
        # Apply persistent user resolution first, then hardcoded ignore rules
        if iid in resolutions:
            rinfo = resolutions[iid]
            item.resolution_status = "ignored" if rinfo["action"] == "ignore" else "resolved"
            item.resolution_reason = f"[{rinfo['action']}] {rinfo.get('reason', '')}".strip()
        else:
            ignored, ireason = _evaluate_ignore_rules(item, rules_cfg)
            if ignored:
                item.resolution_status = "auto_ignored"
                item.resolution_reason = ireason

        if item.status in ANOMALY_STATUSES:
            item.suggested_fix_cmd = generate_dry_run_fix_cmd(item, qianji_asset_name)
        res.items.append(item)

    # Pass 1 (ddiff=0) & Pass 2 (ddiff<=date_window)
    for max_diff in (0, date_window):
        cands: list[tuple[tuple[int, int, float, float], int, NormalizedTx]] = []
        for ei, (etx, grp) in enumerate(filtered_ext):
            if ei in used_ext:
                continue
            for qtx, qgrp in all_target_qj:
                if qtx.uid in used_qj:
                    continue
                # Allow exact direction match, OR income<->refund cross-match (e.g. 小荷包转出 recorded as refund)
                kind_penalty = 0
                if qgrp != grp:
                    if {grp, qgrp} == {"income", "refund"}:
                        kind_penalty = 1
                    else:
                        continue
                if abs(etx.amount - qtx.amount) > amt_tol:
                    continue
                ddiff = _best_date_diff(etx, qtx)
                if ddiff <= max_diff:
                    sc = _match_score(etx, qtx)
                    cands.append(((sc[0], kind_penalty, sc[1], sc[2]), ei, qtx))
        cands.sort(key=lambda x: x[0])
        for score, ei, qtx in cands:
            if ei in used_ext or qtx.uid in used_qj:
                continue
            used_ext.add(ei)
            used_qj.add(qtx.uid)
            etx = filtered_ext[ei][0]
            ddiff = score[0]
            in_buf = not (start_date <= qtx.trans_date <= end_date)
            note = f"日期相差 {ddiff} 天" + ("（跨周期边界）" if in_buf else "") if ddiff > 0 else ""
            _emit("matched" if ddiff == 0 else "date_shift", ext_tx=etx, qj_tx=qtx, ddiff=ddiff, note=note)

    # Pass 3: Split match (2 or 3 Qianji bills summing to 1 bank tx within ±1d)
    for ei, (etx, grp) in enumerate(filtered_ext):
        if ei in used_ext:
            continue
        nearby = [
            qtx
            for qtx, qgrp in qj_in_range
            if qtx.uid not in used_qj and qgrp == grp and _best_date_diff(etx, qtx) <= 1 and qtx.amount < etx.amount
        ]
        combo_hit: Optional[tuple[NormalizedTx, ...]] = None
        if 2 <= len(nearby) <= 12:
            for k in (2, 3):
                for combo in combinations(nearby, k):
                    if abs(sum((b.amount for b in combo), Decimal("0")) - etx.amount) <= amt_tol:
                        combo_hit = combo
                        break
                if combo_hit:
                    break
        if combo_hit:
            used_ext.add(ei)
            for b in combo_hit:
                used_qj.add(b.uid)
            parts = " + ".join(f"¥{b.amount:.2f}({b.description})" for b in combo_hit)
            _emit("split_match", ext_tx=etx, qj_txs=list(combo_hit), ddiff=0, note=f"钱迹拆分为 {len(combo_hit)} 笔：{parts}")

    # Pass 4: Wrong account (±2d, exact amount on a different Qianji account)
    wrong_cands: list[tuple[tuple[int, float, float], int, NormalizedTx]] = []
    for ei, (etx, grp) in enumerate(filtered_ext):
        if ei in used_ext:
            continue
        for qtx, ogrp in qj_other:
            if qtx.uid in used_other:
                continue
            if grp == "expense" and ogrp not in ("expense", "transfer"):
                continue
            if grp == "refund" and ogrp != "refund":
                continue
            if grp == "income" and ogrp not in ("income", "transfer"):
                continue
            if grp == "repay" and ogrp not in ("repay", "transfer"):
                continue
            if abs(etx.amount - qtx.amount) > amt_tol:
                continue
            ddiff = _best_date_diff(etx, qtx)
            if ddiff <= 2:
                wrong_cands.append((_match_score(etx, qtx), ei, qtx))
    wrong_cands.sort(key=lambda x: x[0])
    for score, ei, qtx in wrong_cands:
        if ei in used_ext or qtx.uid in used_other:
            continue
        used_ext.add(ei)
        used_other.add(qtx.uid)
        etx = filtered_ext[ei][0]
        acct_str = qtx.account_name + (f"→{qtx.target_account_name}" if qtx.target_account_name else "")
        _emit("wrong_account", ext_tx=etx, qj_tx=qtx, ddiff=score[0], note=f"疑似记错账户：钱迹记在【{acct_str}】")

    # Pass 5: Self-refunded pairs inside external bank feed
    sr_cands: list[tuple[tuple[int, float], int, int]] = []
    for ei_e, (tx_e, grp_e) in enumerate(filtered_ext):
        if ei_e in used_ext or grp_e != "expense":
            continue
        for ei_r, (tx_r, grp_r) in enumerate(filtered_ext):
            if ei_r in used_ext or grp_r != "refund":
                continue
            if abs(tx_e.amount - tx_r.amount) > amt_tol:
                continue
            gap = (tx_r.trans_date - tx_e.trans_date).days
            if -1 <= gap <= self_ref_days:
                sim = _text_similarity(tx_e.description, tx_r.description)
                if sim >= 0.4 or gap <= 2:
                    sr_cands.append(((abs(gap), -sim), ei_e, ei_r))
    sr_cands.sort(key=lambda x: x[0])
    for _, ei_e, ei_r in sr_cands:
        if ei_e in used_ext or ei_r in used_ext:
            continue
        used_ext.add(ei_e)
        used_ext.add(ei_r)
        tx_e, tx_r = filtered_ext[ei_e][0], filtered_ext[ei_r][0]
        _emit("self_refunded", ext_tx=tx_e, note=f"全额退货自抵消（{tx_r.trans_date} 原路退款 ¥{tx_r.amount:.2f}）")

    # Pass 6: Amount mismatch suspects (same day / ±1d with small diff)
    mis_cands: list[tuple[tuple[int, float, Decimal], int, NormalizedTx]] = []
    for ei, (etx, grp) in enumerate(filtered_ext):
        if ei in used_ext:
            continue
        for qtx, qgrp in qj_in_range:
            if qtx.uid in used_qj or qgrp != grp:
                continue
            ddiff = _best_date_diff(etx, qtx)
            if ddiff > 1:
                continue
            diff = abs(etx.amount - qtx.amount)
            max_tol = max(mis_max_diff, etx.amount * mis_max_ratio)
            if amt_tol < diff <= max_tol:
                sim = _text_similarity(etx.description, qtx.description)
                if ddiff == 0 or sim >= 0.2:
                    mis_cands.append(((ddiff, -sim, diff), ei, qtx))
    mis_cands.sort(key=lambda x: x[0])
    for (ddiff, _, _), ei, qtx in mis_cands:
        if ei in used_ext or qtx.uid in used_qj:
            continue
        used_ext.add(ei)
        used_qj.add(qtx.uid)
        etx = filtered_ext[ei][0]
        sdiff = etx.amount - qtx.amount
        _emit("amount_mismatch", ext_tx=etx, qj_tx=qtx, ddiff=ddiff, note=f"金额相差 ¥{sdiff:+.2f}（可能为满减优惠或手续费差异）")

    # Pass 7: Cutoff-date spillover check
    next_pool = next_cycle_ext_txs or []
    used_next: set[str] = set()
    for qtx, qgrp in qj_in_range:
        if qtx.uid in used_qj:
            continue
        if abs((end_date - qtx.trans_date).days) <= 1 and next_pool:
            for ntx in next_pool:
                if ntx.uid in used_next or ntx.account_key != external_account_key:
                    continue
                if _direction_group_ext(ntx) != qgrp:
                    continue
                if abs(ntx.amount - qtx.amount) <= amt_tol and _best_date_diff(ntx, qtx) <= 2:
                    used_qj.add(qtx.uid)
                    used_next.add(ntx.uid)
                    _emit("next_cycle", ext_tx=ntx, qj_tx=qtx, ddiff=_best_date_diff(ntx, qtx), note="账单日交易跨期入账，已计入下期")
                    break

    # Remaining external-only (漏记)
    for ei, (etx, _) in enumerate(filtered_ext):
        if ei in used_ext:
            continue
        note_map = {
            "installment": "银行分期入账，钱迹未找到对应分期账单",
            "refund": "银行有退款入账，钱迹未记录退款",
            "repay": "银行有还款记录，钱迹未记录对应还款",
            "income": "银行有入账收入，钱迹未记录",
        }
        _emit("cmb_only", ext_tx=etx, note=note_map.get(etx.kind, "银行有支出记录，钱迹未找到对应账单"))

    # Remaining Qianji-only (多记)
    for qtx, _ in qj_in_range:
        if qtx.uid in used_qj:
            continue
        _emit("qianji_only", qj_tx=qtx, note="钱迹记在该账户，但银行数据源未找到对应记录")

    def _sort_key(it: AuditIssue):
        tx = it.external_tx or it.qianji_tx or (it.qianji_txs[0] if it.qianji_txs else None)
        return (tx.trans_date if tx else date.min, tx.amount if tx else Decimal("0"))

    res.items.sort(key=_sort_key, reverse=True)
    return res
