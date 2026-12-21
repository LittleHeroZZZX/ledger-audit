from __future__ import annotations

import html
import json
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from ..engine.reconciler import ANOMALY_STATUSES, AuditSectionResult
from ..models import BalanceCheckResult, SyncStatus


STATUS_META = {
    "cmb_only": ("银行有 / 钱迹漏记", "badge-red", 1),
    "qianji_only": ("钱迹有 / 银行无", "badge-amber", 2),
    "amount_mismatch": ("金额疑似不符", "badge-orange", 3),
    "wrong_account": ("疑似记错账户", "badge-purple", 4),
    "self_refunded": ("全额退货自抵消", "badge-gray", 5),
    "next_cycle": ("账单日跨期入账", "badge-blue", 6),
    "date_shift": ("已匹配（日期偏差）", "badge-blue", 7),
    "split_match": ("已匹配（拆分记账）", "badge-teal", 8),
    "matched": ("完全匹配", "badge-green", 9),
}

KIND_LABELS = {
    "expense": "支出",
    "installment": "分期",
    "refund": "退款",
    "repay": "还款",
    "income": "收入",
    "transfer_in": "转入",
    "transfer_out": "转出",
    "fx": "结售汇",
}

SRC_LABELS = {
    "statement": "月结单",
    "daily": "每日信用管家",
    "debit": "一卡通通知",
    "csv": "导出CSV",
}


def _fmt_money(v: Decimal) -> str:
    return f"¥{v:,.2f}"


def serialize_audit_payload(
    sections: list[AuditSectionResult],
    sync_statuses: list[SyncStatus],
    run_status: str,
    balance_checks: list[BalanceCheckResult] | None = None,
) -> dict[str, Any]:
    out_sections: list[dict[str, Any]] = []
    total_open = 0
    total_silenced = 0

    for sec in sections:
        rows = []
        for it in sec.items:
            ext = it.external_tx
            qj = it.qianji_tx
            qjs = it.qianji_txs

            if ext:
                ext_date = ext.trans_date.isoformat()
                if ext.post_date and ext.post_date != ext.trans_date:
                    ext_date += f" (入账 {ext.post_date.strftime('%m-%d')})"
                ext_amt = f"{ext.amount:.2f}"
                ext_kind = KIND_LABELS.get(ext.kind, ext.kind)
                ext_desc = ext.description + (f" · {it.enriched_detail}" if it.enriched_detail else "")
                ext_src = SRC_LABELS.get(ext.source_detail, ext.source_detail)
            else:
                ext_date = ext_amt = ext_kind = ext_desc = ext_src = ""

            if qj:
                qj_date = qj.trans_time.strftime("%Y-%m-%d %H:%M") if qj.trans_time else qj.trans_date.isoformat()
                qj_amt = f"{qj.amount:.2f}"
                qj_kind = KIND_LABELS.get(qj.kind, qj.kind)
                qj_acct = qj.account_name + (f" → {qj.target_account_name}" if qj.target_account_name else "")
                qj_desc = qj.description
            elif qjs:
                qj_date = qjs[0].trans_date.isoformat()
                qj_amt = f"{sum((b.amount for b in qjs), Decimal('0')):.2f}"
                qj_kind = "拆分"
                qj_acct = qjs[0].account_name
                qj_desc = " + ".join(f"¥{b.amount:.2f}({b.description})" for b in qjs)
            else:
                qj_date = qj_amt = qj_kind = qj_acct = qj_desc = ""

            is_anomaly = it.status in ANOMALY_STATUSES
            is_open_anomaly = is_anomaly and it.resolution_status == "open"
            is_silenced = is_anomaly and it.resolution_status != "open"

            rows.append(
                {
                    "issue_id": it.issue_id,
                    "status": it.status,
                    "status_label": STATUS_META[it.status][0],
                    "badge": STATUS_META[it.status][1],
                    "is_anomaly": is_anomaly,
                    "is_open_anomaly": is_open_anomaly,
                    "is_silenced": is_silenced,
                    "resolution_status": it.resolution_status,
                    "resolution_reason": it.resolution_reason,
                    "ext_date": ext_date,
                    "ext_amt": ext_amt,
                    "ext_kind": ext_kind,
                    "ext_desc": ext_desc,
                    "ext_src": ext_src,
                    "qj_date": qj_date,
                    "qj_amt": qj_amt,
                    "qj_kind": qj_kind,
                    "qj_acct": qj_acct,
                    "qj_desc": qj_desc,
                    "note": it.note,
                    "suggested_fix_cmd": it.suggested_fix_cmd,
                }
            )

        open_list = sec.open_anomalies()
        silenced_list = sec.silenced_anomalies()
        total_open += len(open_list)
        total_silenced += len(silenced_list)

        counts = {k: len(sec.by_status(k)) for k in STATUS_META}
        open_counts = {k: sum(1 for it in open_list if it.status == k) for k in ANOMALY_STATUSES}
        open_cmb_exp_sum = sum(
            (it.external_tx.amount for it in open_list if it.status == "cmb_only" and it.external_tx and it.external_tx.kind in ("expense", "installment", "transfer_out")),
            Decimal("0.00"),
        )
        open_qj_exp_sum = sum(
            (it.qianji_tx.amount for it in open_list if it.status == "qianji_only" and it.qianji_tx and it.qianji_tx.kind == "expense"),
            Decimal("0.00"),
        )

        out_sections.append(
            {
                "account_id": sec.account_id,
                "account_label": sec.account_label,
                "period_label": sec.period_label,
                "period": f"{sec.start_date.isoformat()} ~ {sec.end_date.isoformat()}",
                "qianji_asset_name": sec.qianji_asset_name,
                "ext_expense_total": _fmt_money(sec.ext_expense_total),
                "qj_expense_total": _fmt_money(sec.qj_expense_total),
                "expense_diff": _fmt_money(sec.ext_expense_total - sec.qj_expense_total),
                "ext_refund_total": _fmt_money(sec.ext_refund_total),
                "qj_refund_total": _fmt_money(sec.qj_refund_total),
                "open_count": len(open_list),
                "silenced_count": len(silenced_list),
                "open_cmb_exp_sum": _fmt_money(open_cmb_exp_sum),
                "open_qj_exp_sum": _fmt_money(open_qj_exp_sum),
                "counts": counts,
                "open_counts": open_counts,
                "rows": rows,
            }
        )

    bal_payload = []
    for b in balance_checks or []:
        bal_payload.append(
            {
                "account_id": b.account_id,
                "account_label": b.account_label,
                "qianji_asset_name": b.qianji_asset_name,
                "as_of_date": b.as_of_date.isoformat(),
                "bank_balance": f"{b.bank_balance:.2f}",
                "bank_balance_fmt": _fmt_money(b.bank_balance),
                "bank_source": b.bank_source,
                "credit_limit": f"{b.credit_limit:.2f}" if b.credit_limit is not None else None,
                "available_limit": f"{b.available_limit:.2f}" if b.available_limit is not None else None,
                "qianji_current_balance": f"{b.qianji_current_balance:.2f}",
                "qianji_current_fmt": _fmt_money(b.qianji_current_balance),
                "qianji_balance_source": b.qianji_balance_source,
                "qianji_after_tx_count": b.qianji_after_tx_count,
                "qianji_after_net_change": f"{b.qianji_after_net_change:+.2f}",
                "qianji_as_of_balance": f"{b.qianji_as_of_balance:.2f}",
                "qianji_as_of_fmt": _fmt_money(b.qianji_as_of_balance),
                "gap": f"{b.gap:+.2f}",
                "gap_fmt": f"¥{b.gap:+,.2f}",
                "is_balanced": b.is_balanced,
                "note": b.note,
            }
        )

    return {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "status": run_status,
        "total_open_anomalies": total_open,
        "total_silenced_anomalies": total_silenced,
        "balance_checks": bal_payload,
        "sync_statuses": [
            {
                "adapter": s.adapter,
                "cadence": s.cadence,
                "last_sync_at": s.last_sync_at,
                "min_tx_date": s.min_tx_date,
                "max_tx_date": s.max_tx_date,
                "record_count": s.record_count,
                "is_stale": s.is_stale,
                "stale_reason": s.stale_reason,
            }
            for s in sync_statuses
        ],
        "sections": out_sections,
    }


def render_html_dashboard(
    payload: dict[str, Any],
    output_path: Path,
    title: str = "个人账本自动对账仪表盘 (Ledger Audit)",
) -> Path:
    data_json = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    html_doc = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>{html.escape(title)}</title>
<style>
  :root {{
    --bg: #f6f7fb; --card: #ffffff; --text: #181c25; --muted: #647087;
    --border: #e5e8f0; --primary: #2563eb;
    --red-bg: #fef2f2; --red-fg: #b91c1c;
    --amber-bg: #fffbeb; --amber-fg: #b45309;
    --orange-bg: #fff7ed; --orange-fg: #c2410c;
    --purple-bg: #f5f3ff; --purple-fg: #6d28d9;
    --blue-bg: #eff6ff; --blue-fg: #1d4ed8;
    --teal-bg: #f0fdfa; --teal-fg: #0f766e;
    --green-bg: #ecfdf5; --green-fg: #047857;
    --gray-bg: #f1f5f9; --gray-fg: #475569;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0; padding: 24px;
    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang SC", sans-serif;
    background: var(--bg); color: var(--text); font-size: 14px; line-height: 1.5;
  }}
  .container {{ max-width: 1420px; margin: 0 auto; }}
  .banner {{
    display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 12px;
    padding: 16px 20px; border-radius: 14px; margin-bottom: 16px; border: 1px solid var(--border);
    background: var(--card);
  }}
  .banner-ok {{ border-left: 5px solid #10b981; }}
  .banner-warn {{ border-left: 5px solid #ef4444; }}
  h1 {{ margin: 0; font-size: 20px; font-weight: 700; }}
  .meta {{ color: var(--muted); font-size: 12px; margin-top: 2px; }}
  .sync-bar {{ display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 16px; }}
  .sync-pill {{
    background: var(--card); border: 1px solid var(--border); border-radius: 999px;
    padding: 5px 12px; font-size: 12px; color: var(--text);
  }}
  .sync-stale {{ border-color: #f59e0b; background: #fffbeb; color: #92400e; }}
  .bal-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(360px, 1fr)); gap: 12px; margin-bottom: 18px; }}
  .bal-card {{ background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 14px 16px; }}
  .bal-ok {{ border-left: 4px solid #10b981; }}
  .bal-diff {{ border-left: 4px solid #f59e0b; }}
  .bal-head {{ display: flex; justify-content: space-between; align-items: center; gap: 8px; margin-bottom: 8px; }}
  .bal-title {{ font-weight: 700; font-size: 14px; }}
  .bal-nums {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; margin-bottom: 6px; }}
  .bal-num-label {{ font-size: 11px; color: var(--muted); }}
  .bal-num-val {{ font-size: 16px; font-weight: 700; font-variant-numeric: tabular-nums; }}
  .tabs {{ display: flex; gap: 8px; margin-bottom: 16px; flex-wrap: wrap; }}
  .tab {{
    padding: 8px 14px; border-radius: 10px; border: 1px solid var(--border);
    background: var(--card); cursor: pointer; font-weight: 600; color: var(--muted);
  }}
  .tab.active {{ background: var(--primary); color: #fff; border-color: var(--primary); }}
  .summary-grid {{
    display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
    gap: 12px; margin-bottom: 16px;
  }}
  .stat-card {{ background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 14px 16px; }}
  .stat-label {{ font-size: 12px; color: var(--muted); margin-bottom: 4px; }}
  .stat-val {{ font-size: 20px; font-weight: 700; font-variant-numeric: tabular-nums; }}
  .stat-sub {{ font-size: 12px; color: var(--muted); margin-top: 3px; }}
  .toolbar {{
    background: var(--card); border: 1px solid var(--border); border-radius: 12px;
    padding: 12px 16px; margin-bottom: 14px; display: flex; gap: 8px; align-items: center; flex-wrap: wrap;
  }}
  .filter-btn {{
    padding: 6px 11px; border-radius: 999px; border: 1px solid var(--border);
    background: #fff; cursor: pointer; font-size: 12px; font-weight: 600; color: var(--text);
  }}
  .filter-btn.active {{ background: #181c25; color: #fff; border-color: #181c25; }}
  .search-input {{ margin-left: auto; padding: 7px 12px; border-radius: 8px; border: 1px solid var(--border); min-width: 240px; font-size: 13px; }}
  .table-wrap {{ background: var(--card); border: 1px solid var(--border); border-radius: 12px; overflow: auto; }}
  table {{ width: 100%; border-collapse: collapse; min-width: 1080px; }}
  th, td {{ padding: 10px 12px; border-bottom: 1px solid var(--border); text-align: left; vertical-align: top; }}
  th {{ background: #f9fafc; font-size: 12px; color: var(--muted); font-weight: 600; position: sticky; top: 0; }}
  tr:hover td {{ background: #fafbff; }}
  .num {{ text-align: right; font-variant-numeric: tabular-nums; font-weight: 600; white-space: nowrap; }}
  .nowrap {{ white-space: nowrap; }}
  .badge {{ display: inline-block; padding: 3px 8px; border-radius: 6px; font-size: 12px; font-weight: 600; white-space: nowrap; }}
  .badge-red {{ background: var(--red-bg); color: var(--red-fg); }}
  .badge-amber {{ background: var(--amber-bg); color: var(--amber-fg); }}
  .badge-orange {{ background: var(--orange-bg); color: var(--orange-fg); }}
  .badge-purple {{ background: var(--purple-bg); color: var(--purple-fg); }}
  .badge-gray {{ background: var(--gray-bg); color: var(--gray-fg); }}
  .badge-blue {{ background: var(--blue-bg); color: var(--blue-fg); }}
  .badge-teal {{ background: var(--teal-bg); color: var(--teal-fg); }}
  .badge-green {{ background: var(--green-bg); color: var(--green-fg); }}
  .subtext {{ font-size: 12px; color: var(--muted); margin-top: 2px; }}
  .code-line {{
    margin-top: 5px; font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 11px; background: #f3f4f6; padding: 4px 6px; border-radius: 6px;
    color: #334155; word-break: break-all;
  }}
  .empty {{ padding: 36px; text-align: center; color: var(--muted); }}
</style>
</head>
<body>
<div class="container">
  <div id="banner"></div>
  <div id="sync-bar" class="sync-bar"></div>
  <div id="balance-grid" class="bal-grid"></div>
  <div id="tabs" class="tabs"></div>
  <div id="summary" class="summary-grid"></div>
  <div id="toolbar" class="toolbar"></div>
  <div class="table-wrap">
    <table>
      <thead>
        <tr>
          <th>核对状态 / ID</th>
          <th>银行日期 / 来源</th>
          <th>银行摘要</th>
          <th class="num">银行金额</th>
          <th>钱迹时间 / 账户</th>
          <th>钱迹分类与备注</th>
          <th class="num">钱迹金额</th>
          <th>说明 / dry-run 修复草稿</th>
        </tr>
      </thead>
      <tbody id="tbody"></tbody>
    </table>
  </div>
</div>
<script>
const PAYLOAD = {data_json};
let activeSec = 0;
let activeFilter = 'open';
let searchQuery = '';

function esc(s) {{
  return String(s ?? '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
}}

function render() {{
  const ok = PAYLOAD.status === 'ALL_CLEAR';
  document.getElementById('banner').innerHTML = `
    <div class="banner ${{ok ? 'banner-ok' : 'banner-warn'}}">
      <div>
        <h1>${{ok ? '✅ 账本已平 (ALL_CLEAR)' : '⚠️ 发现 ' + PAYLOAD.total_open_anomalies + ' 笔待调查异常'}}</h1>
        <div class="meta">生成时间：${{esc(PAYLOAD.generated_at)}} · 已自动静默/人工解决：${{PAYLOAD.total_silenced_anomalies}} 笔</div>
      </div>
    </div>
  `;

  document.getElementById('sync-bar').innerHTML = PAYLOAD.sync_statuses.map(s => `
    <div class="sync-pill ${{s.is_stale ? 'sync-stale' : ''}}">
      <strong>${{esc(s.adapter)}}</strong> (${{esc(s.cadence)}}) · ${{s.record_count}} 条 · 数据至 ${{esc(s.max_tx_date || '-')}}
      ${{s.is_stale ? ' · ⚠️ ' + esc(s.stale_reason) : ''}}
    </div>
  `).join('');

  document.getElementById('balance-grid').innerHTML = (PAYLOAD.balance_checks || []).map(b => `
    <div class="bal-card ${{b.is_balanced ? 'bal-ok' : 'bal-diff'}}">
      <div class="bal-head">
        <div class="bal-title">🏦 ${{esc(b.account_label)}} 总账余额勾稽（截至 ${{esc(b.as_of_date)}}）</div>
        <span class="badge ${{b.is_balanced ? 'badge-green' : 'badge-amber'}}">${{b.is_balanced ? '余额一致' : '差额 ' + esc(b.gap_fmt)}}</span>
      </div>
      <div class="bal-nums">
        <div>
          <div class="bal-num-label">银行真实余额</div>
          <div class="bal-num-val">${{esc(b.bank_balance_fmt)}}</div>
        </div>
        <div>
          <div class="bal-num-label">钱迹同日推算余额</div>
          <div class="bal-num-val">${{esc(b.qianji_as_of_fmt)}}</div>
        </div>
        <div>
          <div class="bal-num-label">钱迹当前余额</div>
          <div class="bal-num-val">${{esc(b.qianji_current_fmt)}}</div>
        </div>
      </div>
      <div class="subtext">
        ${{b.credit_limit ? `固定额度 ¥${{esc(b.credit_limit)}} − 可用额度 ¥${{esc(b.available_limit)}} · ` : ''}}
        后续 ${{b.qianji_after_tx_count}} 笔净变动 ¥${{esc(b.qianji_after_net_change)}} · ${{esc(b.note)}}
      </div>
    </div>
  `).join('');

  const sec = PAYLOAD.sections[activeSec];
  if (!sec) return;

  document.getElementById('tabs').innerHTML = PAYLOAD.sections.map((s, i) => `
    <button class="tab ${{i === activeSec ? 'active' : ''}}" onclick="setSec(${{i}})">
      ${{esc(s.account_label)}} · ${{esc(s.period_label)}} (待处理 ${{s.open_count}})
    </button>
  `).join('');

  const c = sec.counts;
  const oc = sec.open_counts;
  document.getElementById('summary').innerHTML = `
    <div class="stat-card">
      <div class="stat-label">支出合计（银行 / 钱迹）</div>
      <div class="stat-val">${{esc(sec.ext_expense_total)}}</div>
      <div class="stat-sub">钱迹：${{esc(sec.qj_expense_total)}}（差额 ${{esc(sec.expense_diff)}}）</div>
    </div>
    <div class="stat-card">
      <div class="stat-label">待处理：钱迹漏记</div>
      <div class="stat-val" style="color:var(--red-fg)">${{oc.cmb_only}} 笔</div>
      <div class="stat-sub">待补支出：${{esc(sec.open_cmb_exp_sum)}}（含已静默共 ${{c.cmb_only}} 笔）</div>
    </div>
    <div class="stat-card">
      <div class="stat-label">待处理：钱迹多记</div>
      <div class="stat-val" style="color:var(--amber-fg)">${{oc.qianji_only}} 笔</div>
      <div class="stat-sub">待核支出：${{esc(sec.open_qj_exp_sum)}}（含已静默共 ${{c.qianji_only}} 笔）</div>
    </div>
    <div class="stat-card">
      <div class="stat-label">待处理：金额不符 / 错账户</div>
      <div class="stat-val">${{oc.amount_mismatch + oc.wrong_account}} 笔</div>
      <div class="stat-sub">金额不符 ${{oc.amount_mismatch}} · 记错账户 ${{oc.wrong_account}}</div>
    </div>
    <div class="stat-card">
      <div class="stat-label">已核对通过（含跨期/自抵消）</div>
      <div class="stat-val">${{c.matched + c.date_shift + c.split_match + c.next_cycle + c.self_refunded}} 笔</div>
      <div class="stat-sub">完全 ${{c.matched}} · 偏差 ${{c.date_shift}} · 拆分 ${{c.split_match}} · 跨期 ${{c.next_cycle}} · 退货抵消 ${{c.self_refunded}}</div>
    </div>
    <div class="stat-card">
      <div class="stat-label">已静默（自动规则 / 人工解决）</div>
      <div class="stat-val">${{sec.silenced_count}} 笔</div>
      <div class="stat-sub">下次校验不再触发 Agent 调查</div>
    </div>
  `;

  const filters = [
    ['open', `待处理异常 (${{sec.open_count}})`],
    ['silenced', `已忽略/已解决 (${{sec.silenced_count}})`],
    ['cmb_only', `钱迹漏记 (${{c.cmb_only}})`],
    ['qianji_only', `钱迹多记 (${{c.qianji_only}})`],
    ['amount_mismatch', `金额不符 (${{c.amount_mismatch}})`],
    ['wrong_account', `记错账户 (${{c.wrong_account}})`],
    ['matched', `完全匹配 (${{c.matched}})`],
    ['all', `全部 (${{sec.rows.length}})`],
  ];
  document.getElementById('toolbar').innerHTML =
    filters.map(([k, l]) => `<button class="filter-btn ${{activeFilter === k ? 'active' : ''}}" onclick="setFilter('${{k}}')">${{esc(l)}}</button>`).join('') +
    `<input class="search-input" placeholder="搜索 ID / 商户 / 金额 / 日期..." value="${{esc(searchQuery)}}" oninput="setSearch(this.value)" />`;

  const q = searchQuery.trim().toLowerCase();
  const rows = sec.rows.filter(r => {{
    if (activeFilter === 'open' && !r.is_open_anomaly) return false;
    else if (activeFilter === 'silenced' && !r.is_silenced) return false;
    else if (!['open', 'silenced', 'all'].includes(activeFilter) && r.status !== activeFilter) return false;
    if (q) {{
      const hay = `${{r.issue_id}} ${{r.ext_date}} ${{r.ext_desc}} ${{r.ext_amt}} ${{r.qj_date}} ${{r.qj_acct}} ${{r.qj_desc}} ${{r.qj_amt}} ${{r.note}}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }}
    return true;
  }});

  if (!rows.length) {{
    document.getElementById('tbody').innerHTML = `<tr><td colspan="8" class="empty">当前筛选条件下没有记录</td></tr>`;
    return;
  }}

  document.getElementById('tbody').innerHTML = rows.map(r => `
    <tr>
      <td>
        <span class="badge ${{r.badge}}">${{esc(r.status_label)}}</span>
        <div class="subtext"><code>${{esc(r.issue_id)}}</code>${{r.is_silenced ? ' · ' + esc(r.resolution_status) : ''}}</div>
      </td>
      <td class="nowrap">
        <div>${{esc(r.ext_date || '-')}}</div>
        ${{r.ext_src ? `<div class="subtext">${{esc(r.ext_src)}} · ${{esc(r.ext_kind)}}</div>` : ''}}
      </td>
      <td>${{esc(r.ext_desc || '-')}}</td>
      <td class="num">${{r.ext_amt ? '¥' + esc(r.ext_amt) : '-'}}</td>
      <td class="nowrap">
        <div>${{esc(r.qj_date || '-')}}</div>
        ${{r.qj_acct ? `<div class="subtext">${{esc(r.qj_acct)}} · ${{esc(r.qj_kind)}}</div>` : ''}}
      </td>
      <td>${{esc(r.qj_desc || '-')}}</td>
      <td class="num">${{r.qj_amt ? '¥' + esc(r.qj_amt) : '-'}}</td>
      <td>
        <div>${{esc(r.note)}}</div>
        ${{r.resolution_reason ? `<div class="subtext">处理记录：${{esc(r.resolution_reason)}}</div>` : ''}}
        ${{r.is_open_anomaly && r.suggested_fix_cmd ? `<div class="code-line">${{esc(r.suggested_fix_cmd)}}</div>` : ''}}
        ${{r.is_open_anomaly ? `<div class="code-line">ledger-audit resolve ${{esc(r.issue_id)}} --action ignore --reason "已核实"</div>` : ''}}
      </td>
    </tr>
  `).join('');
}}
function setSec(i) {{ activeSec = i; render(); }}
function setFilter(f) {{ activeFilter = f; render(); }}
function setSearch(v) {{ searchQuery = v; render(); }}
render();
</script>
</body>
</html>
"""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(html_doc, encoding="utf-8")
    return output_path
