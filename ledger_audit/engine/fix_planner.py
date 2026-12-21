from __future__ import annotations

import shlex
from typing import Optional

from ..models import AuditIssue


def generate_dry_run_fix_cmd(issue: AuditIssue, target_asset_name: str, cli_cmd: str = ".venv/bin/qianji") -> str:
    """Generate a strictly dry-run (no --confirm) qianji-cli command draft for manual review."""
    ext = issue.external_tx
    qj = issue.qianji_tx

    if issue.status == "cmb_only" and ext:
        remark = issue.enriched_detail or ext.description
        date_str = ext.trans_date.isoformat()
        if ext.kind in ("expense", "installment"):
            return (
                f"{cli_cmd} add --money {ext.amount:.2f} --date {shlex.quote(date_str)} "
                f"--asset {shlex.quote(target_asset_name)} --category 其它 --remark {shlex.quote(remark)}"
            )
        if ext.kind == "income":
            return (
                f"{cli_cmd} add --income --money {ext.amount:.2f} --date {shlex.quote(date_str)} "
                f"--asset {shlex.quote(target_asset_name)} --category 工资 --remark {shlex.quote(remark)}"
            )
        if ext.kind == "refund":
            return f"# 请在钱迹找到原消费账单 ID 后执行退款（dry-run）: {cli_cmd} refund --id <原账单ID> --money {ext.amount:.2f} --date {date_str} --to-asset {shlex.quote(target_asset_name)}"
        if ext.kind == "repay":
            return f"# 核对还款记录（金额 ¥{ext.amount:.2f}，日期 {date_str}）"

    if issue.status == "wrong_account" and qj:
        return f"{cli_cmd} edit --id {qj.raw_ref} --asset {shlex.quote(target_asset_name)}"

    if issue.status == "amount_mismatch" and ext and qj:
        return f"{cli_cmd} edit --id {qj.raw_ref} --money {ext.amount:.2f}"

    if issue.status == "qianji_only" and qj:
        return f"# 如确认为多记/重复，可预览删除（dry-run）: {cli_cmd} delete --id {qj.raw_ref}"

    return ""
