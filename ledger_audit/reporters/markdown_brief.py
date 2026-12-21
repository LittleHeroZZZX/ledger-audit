from __future__ import annotations

from pathlib import Path
from typing import Any


def render_markdown_brief(payload: dict[str, Any], output_path: Path) -> Path:
    """Write a crisp Markdown audit summary suitable for human review or Agent investigation."""
    lines: list[str] = []
    status_emoji = "✅ ALL_CLEAR" if payload["status"] == "ALL_CLEAR" else f"⚠️ NEEDS_INVESTIGATION ({payload['total_open_anomalies']} 笔待处理)"
    lines.append(f"# 每日账本校验报告 · {payload['generated_at'][:10]}")
    lines.append("")
    lines.append(f"- **校验结论**：**{status_emoji}**")
    lines.append(f"- **生成时间**：{payload['generated_at']}")
    lines.append(f"- **自动规则/人工静默**：{payload['total_silenced_anomalies']} 笔")
    lines.append("")

    lines.append("## 数据源新鲜度")
    lines.append("| 适配器 | 周期 | 记录数 | 数据覆盖至 | 状态 |")
    lines.append("| :--- | :--- | ---: | :--- | :--- |")
    for s in payload["sync_statuses"]:
        st = f"⚠️ {s['stale_reason']}" if s["is_stale"] else "正常"
        lines.append(f"| `{s['adapter']}` | {s['cadence']} | {s['record_count']} | {s['max_tx_date'] or '-'} | {st} |")
    lines.append("")

    bal_checks = payload.get("balance_checks") or []
    if bal_checks:
        lines.append("## 总账余额勾稽（银行真实余额 vs 钱迹同日推算）")
        lines.append("| 账户 | 核对基准日 | 银行真实余额 | 钱迹同日余额 | 钱迹当前余额 | 差额 | 说明 |")
        lines.append("| :--- | :--- | ---: | ---: | ---: | ---: | :--- |")
        for b in bal_checks:
            gap_str = "✅ ¥0.00" if b["is_balanced"] else f"⚠️ {b['gap_fmt']}"
            lines.append(
                f"| {b['account_label']} | {b['as_of_date']} | {b['bank_balance_fmt']} | "
                f"{b['qianji_as_of_fmt']} | {b['qianji_current_fmt']} | {gap_str} | {b['note']} |"
            )
        lines.append("")

    for sec in payload["sections"]:
        lines.append(f"## {sec['account_label']} · {sec['period_label']}（{sec['period']}）")
        lines.append(
            f"- 支出总额：银行 **{sec['ext_expense_total']}** vs 钱迹 **{sec['qj_expense_total']}**（差额 {sec['expense_diff']}）"
        )
        lines.append(f"- 待处理异常：**{sec['open_count']} 笔**（已静默 {sec['silenced_count']} 笔）")
        lines.append("")

        open_rows = [r for r in sec["rows"] if r["is_open_anomaly"]]
        if not open_rows:
            lines.append("> 本区块无待处理异常。")
            lines.append("")
            continue

        lines.append("| Issue ID | 类型 | 日期 | 金额 | 银行摘要 / 钱迹记录 | 说明 |")
        lines.append("| :--- | :--- | :--- | ---: | :--- | :--- |")
        for r in open_rows:
            dt = r["ext_date"] or r["qj_date"]
            amt = f"¥{r['ext_amt']}" if r["ext_amt"] else f"¥{r['qj_amt']}"
            desc = " / ".join(p for p in [r["ext_desc"], r["qj_desc"]] if p)
            lines.append(f"| `{r['issue_id']}` | {r['status_label']} | {dt} | {amt} | {desc} | {r['note']} |")
        lines.append("")

        fix_cmds = [r for r in open_rows if r.get("suggested_fix_cmd")]
        if fix_cmds:
            lines.append("### 建议修正草稿（`dry-run`，绝不自动写入）")
            lines.append("```bash")
            for r in fix_cmds:
                lines.append(f"# [{r['issue_id']}] {r['status_label']}: {r['note']}")
                lines.append(r["suggested_fix_cmd"])
            lines.append("```")
            lines.append("")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text("\n".join(lines), encoding="utf-8")
    return output_path
