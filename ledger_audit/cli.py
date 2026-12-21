from __future__ import annotations

import argparse
import getpass
import json
import sys
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Optional

from .adapters import ADAPTER_REGISTRY
from .adapters.alipay_mail import extract_alipay_zip_to_inbox, list_mail_alipay_zips
from .adapters.alipay_web import run_alipay_web_export
from .adapters.wechat_mail import extract_wechat_entry_to_inbox, list_mail_wechat_zips
from .engine.balance_checker import check_account_balance
from .engine.enricher import build_enrichment_index
from .engine.reconciler import AuditSectionResult, audit_account_period
from .keychain import (
    SERVICE_ALIPAY_WEB,
    SERVICE_ALIPAY_ZIP,
    check_status as keychain_check_status,
    delete_secret,
    get_secret,
    set_secret,
)
from .models import BalanceCheckResult, NormalizedTx, SyncStatus
from .reporters.html_dashboard import KIND_LABELS, render_html_dashboard, serialize_audit_payload
from .reporters.markdown_brief import render_markdown_brief
from .store import LedgerStore


DEFAULT_ROOT = Path(__file__).resolve().parent.parent


def _load_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        if path.name == "accounts.json":
            raise FileNotFoundError(
                f"未找到配置文件 {path}。请先运行 `ledger-audit init` 自动生成，"
                f"或复制 `config/accounts.example.json` 为 `config/accounts.json`。"
            )
        raise FileNotFoundError(f"未找到配置文件: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def _parse_date(s: str) -> date:
    return datetime.strptime(s, "%Y-%m-%d").date()


def _compute_sync_statuses(cfg: dict[str, Any], store: LedgerStore) -> list[SyncStatus]:
    watermarks = store.load_watermarks()
    today = date.today()
    statuses: list[SyncStatus] = []
    for name, acfg in cfg.get("adapters", {}).items():
        if not acfg.get("enabled", False):
            continue
        wm = watermarks.get(name)
        cadence = acfg.get("cadence", "daily")
        max_stale = int(acfg.get("max_stale_days", 2 if cadence == "daily" else 8))
        if not wm:
            statuses.append(
                SyncStatus(
                    adapter=name,
                    cadence=cadence,
                    last_sync_at=None,
                    min_tx_date=None,
                    max_tx_date=None,
                    record_count=0,
                    max_stale_days=max_stale,
                    is_stale=True,
                    stale_reason="从未同步",
                )
            )
            continue
        max_d = wm.get("max_tx_date")
        is_stale = False
        reason = ""
        if max_d:
            age = (today - date.fromisoformat(max_d)).days
            if age > max_stale:
                is_stale = True
                reason = f"最新流水距今 {age} 天（阈值 {max_stale} 天）"
        statuses.append(
            SyncStatus(
                adapter=name,
                cadence=cadence,
                last_sync_at=wm.get("last_sync_at"),
                min_tx_date=wm.get("min_tx_date"),
                max_tx_date=max_d,
                record_count=int(wm.get("record_count", 0)),
                max_stale_days=max_stale,
                is_stale=is_stale,
                stale_reason=reason,
            )
        )
    return statuses


def cmd_sync(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    cfg = _load_json(root / "config" / "accounts.json")
    store = LedgerStore(root / "state" / "ledger.db")

    target_adapters: list[str] = []
    if args.adapter:
        target_adapters = [args.adapter]
    else:
        for name, acfg in cfg.get("adapters", {}).items():
            if not acfg.get("enabled", False):
                continue
            if args.cadence == "all" or acfg.get("cadence") == args.cadence:
                target_adapters.append(name)

    results = []
    for name in target_adapters:
        cls = ADAPTER_REGISTRY.get(name)
        if not cls:
            print(f"[ERROR] 未知适配器: {name}", file=sys.stderr)
            return 1
        acfg = dict(cfg.get("adapters", {}).get(name, {}))
        if name == "qianji":
            acfg.update(cfg.get("qianji", {}))
            if args.qianji_live:
                acfg["source"] = "cli"
        adapter = cls(acfg, root_dir=root)
        out = adapter.sync()
        st = store.replace_adapter_transactions(
            adapter=name,
            cadence=acfg.get("cadence", adapter.default_cadence),
            txs=out.transactions,
            cycles=out.cycles,
            balances=out.balances,
            notes=out.notes,
        )
        results.append(
            {
                "adapter": name,
                "record_count": st.record_count,
                "min_tx_date": st.min_tx_date,
                "max_tx_date": st.max_tx_date,
                "notes": out.notes,
                "warnings": out.warnings,
            }
        )
        if not args.json_out:
            print(
                f"[SYNC] {name:<10} -> {st.record_count:>5} 条  "
                f"({st.min_tx_date or '-'} ~ {st.max_tx_date or '-'})  {out.notes}"
            )
            for w in out.warnings:
                print(f"       ⚠️ {w}")

    if args.json_out and not getattr(args, "quiet", False):
        print(json.dumps({"synced": results}, ensure_ascii=False, indent=2))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    cfg = _load_json(root / "config" / "accounts.json")
    store = LedgerStore(root / "state" / "ledger.db")
    statuses = _compute_sync_statuses(cfg, store)
    runs = store.load_recent_runs(limit=5)
    resolutions = store.load_resolutions()

    if args.json_out:
        print(
            json.dumps(
                {
                    "adapters": [s.__dict__ for s in statuses],
                    "resolution_count": len(resolutions),
                    "recent_runs": runs,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    print("=== 已启用适配器状态 ===")
    for s in statuses:
        flag = f"⚠️ {s.stale_reason}" if s.is_stale else "OK"
        print(
            f"  {s.adapter:<10} [{s.cadence:<6}]  {s.record_count:>5} 条  "
            f"覆盖 {s.min_tx_date or '-'} ~ {s.max_tx_date or '-'}  "
            f"上次同步 {s.last_sync_at or '-'}  [{flag}]"
        )
    print(f"\n已持久化解决/忽略记录: {len(resolutions)} 条")
    if runs:
        print("\n=== 最近校验记录 ===")
        for r in runs:
            print(
                f"  #{r['run_id']}  {r['run_at']}  {r['status']:<20}  "
                f"待处理={r['open_issue_count']}  自动忽略={r['auto_ignored_count']}  已解决={r['resolved_count']}"
            )
    return 0


def cmd_cycles(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    store = LedgerStore(root / "state" / "ledger.db")
    cycles = store.load_statement_cycles()
    if not cycles:
        print("尚无月结单记录，请先运行 `ledger-audit sync`。")
        return 0
    print(f"招行信用卡月结单 ({len(cycles)} 期):")
    for c in cycles:
        bal = f"¥{c.new_balance:,.2f}" if c.new_balance is not None else "-"
        print(
            f"  {c.cycle_name}  {c.start_date} ~ {c.end_date}  "
            f"应还 {bal:>11}  消费/分期 ¥{c.expense_total:>9,.2f}  退款 ¥{c.refund_total:>8,.2f}  ({c.tx_count} 笔)"
        )
    return 0


def _build_cmb_credit_unbilled(
    stmt_txs: list[NormalizedTx],
    daily_txs: list[NormalizedTx],
    latest_stmt_end: Optional[date],
) -> list[NormalizedTx]:
    cutoff_keys: set[tuple[date, Decimal, str]] = set()
    if latest_stmt_end:
        for st in stmt_txs:
            if st.trans_date == latest_stmt_end:
                cutoff_keys.add((st.trans_date, st.amount, st.account_key))
    out: list[NormalizedTx] = []
    for dtx in daily_txs:
        if latest_stmt_end is None or dtx.trans_date > latest_stmt_end:
            out.append(dtx)
        elif dtx.trans_date == latest_stmt_end and (dtx.trans_date, dtx.amount, dtx.account_key) not in cutoff_keys:
            out.append(dtx)
    return out


def cmd_check(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    cfg = _load_json(root / "config" / "accounts.json")
    rules = _load_json(root / "config" / "rules.json")
    store = LedgerStore(root / "state" / "ledger.db")

    if args.sync_first:
        sync_ns = argparse.Namespace(
            root=root,
            cadence="daily",
            adapter=None,
            qianji_live=False,
            json_out=args.json_out,
            quiet=args.json_out,
        )
        cmd_sync(sync_ns)

    sync_statuses = _compute_sync_statuses(cfg, store)
    all_qianji = store.load_transactions(adapter="qianji")
    resolutions = store.load_resolutions()

    # Cross-channel enrichment pool (Alipay + WeChat if present)
    enrich_pool = store.load_transactions(adapter="alipay") + store.load_transactions(adapter="wechat")
    enrich_idx = build_enrichment_index(enrich_pool)

    include_kinds = {"expense", "refund"} if args.expense_only else {"expense", "refund", "repay", "income"}
    sections: list[AuditSectionResult] = []
    balance_checks: list[BalanceCheckResult] = []

    for acct in cfg.get("accounts", []):
        if not acct.get("enabled", False):
            continue
        if args.account and acct["id"] != args.account:
            continue

        adapter_name = acct["adapter"]
        ext_key = acct["external_account_key"]
        is_credit = bool(acct.get("is_credit", False))

        # Hardcoded balance check (bank snapshot vs Qianji same-day reconstructed balance)
        bank_snap = store.load_latest_balance(adapter_name, ext_key)
        qj_snap = store.load_latest_balance("qianji", acct["qianji_asset_id"])
        bcheck = check_account_balance(
            account_id=acct["id"],
            account_label=acct["label"],
            qianji_asset_id=acct["qianji_asset_id"],
            qianji_asset_name=acct["qianji_asset_name"],
            bank_snap=bank_snap,
            qianji_snap=qj_snap,
            all_qianji_txs=all_qianji,
        )
        if bcheck:
            balance_checks.append(bcheck)

        if adapter_name == "cmb_mail" and is_credit:
            cycles = store.load_statement_cycles(adapter="cmb_mail", account_key=ext_key)
            stmt_txs = store.load_transactions(adapter="cmb_mail", account_key=ext_key, source_detail="statement")
            daily_txs = store.load_transactions(adapter="cmb_mail", account_key=ext_key, source_detail="daily")
            latest_end = cycles[-1].end_date if cycles else None

            if args.cycle:
                hit = [c for c in cycles if c.cycle_name == args.cycle]
                if not hit:
                    print(f"未找到账单周期 {args.cycle}", file=sys.stderr)
                    return 1
                c = hit[0]
                c_idx = cycles.index(c)
                c_txs = [t for t in stmt_txs if t.statement_cycle == c.cycle_name]
                if c_idx + 1 < len(cycles):
                    next_pool = [t for t in stmt_txs if t.statement_cycle == cycles[c_idx + 1].cycle_name]
                else:
                    next_pool = _build_cmb_credit_unbilled(stmt_txs, daily_txs, latest_end)
                sections.append(
                    audit_account_period(
                        account_id=acct["id"],
                        account_label=acct["label"],
                        period_label=f"{c.cycle_name}期月结单",
                        external_account_key=ext_key,
                        qianji_asset_id=acct["qianji_asset_id"],
                        qianji_asset_name=acct["qianji_asset_name"],
                        is_credit=True,
                        ext_txs=c_txs,
                        all_qianji_txs=all_qianji,
                        start_date=c.start_date,
                        end_date=c.end_date,
                        rules_cfg=rules,
                        resolutions=resolutions,
                        include_kinds=include_kinds,
                        next_cycle_ext_txs=next_pool,
                        enrichment_index=enrich_idx,
                    )
                )
            elif args.from_date or args.to_date:
                unbilled = _build_cmb_credit_unbilled(stmt_txs, daily_txs, latest_end)
                combined = stmt_txs + unbilled
                s_dt = _parse_date(args.from_date) if args.from_date else (cycles[-1].start_date if cycles else date.today() - timedelta(days=30))
                e_dt = _parse_date(args.to_date) if args.to_date else max((t.trans_date for t in combined), default=date.today())
                sections.append(
                    audit_account_period(
                        account_id=acct["id"],
                        account_label=acct["label"],
                        period_label=f"自定义区间",
                        external_account_key=ext_key,
                        qianji_asset_id=acct["qianji_asset_id"],
                        qianji_asset_name=acct["qianji_asset_name"],
                        is_credit=True,
                        ext_txs=combined,
                        all_qianji_txs=all_qianji,
                        start_date=s_dt,
                        end_date=e_dt,
                        rules_cfg=rules,
                        resolutions=resolutions,
                        include_kinds=include_kinds,
                        enrichment_index=enrich_idx,
                    )
                )
            else:
                # Default: latest billed monthly statement + current unbilled daily period
                unbilled = _build_cmb_credit_unbilled(stmt_txs, daily_txs, latest_end)
                matched_qj_in_stmt: set[str] = set()
                if cycles:
                    c = cycles[-1]
                    c_txs = [t for t in stmt_txs if t.statement_cycle == c.cycle_name]
                    stmt_sec = audit_account_period(
                        account_id=acct["id"],
                        account_label=acct["label"],
                        period_label=f"{c.cycle_name}期月结单",
                        external_account_key=ext_key,
                        qianji_asset_id=acct["qianji_asset_id"],
                        qianji_asset_name=acct["qianji_asset_name"],
                        is_credit=True,
                        ext_txs=c_txs,
                        all_qianji_txs=all_qianji,
                        start_date=c.start_date,
                        end_date=c.end_date,
                        rules_cfg=rules,
                        resolutions=resolutions,
                        include_kinds=include_kinds,
                        next_cycle_ext_txs=unbilled,
                        enrichment_index=enrich_idx,
                    )
                    sections.append(stmt_sec)
                    for it in stmt_sec.items:
                        if it.status in ("matched", "date_shift", "split_match"):
                            if it.qianji_tx:
                                matched_qj_in_stmt.add(it.qianji_tx.uid)
                            for b in it.qianji_txs:
                                matched_qj_in_stmt.add(b.uid)
                if unbilled:
                    u_start = min(t.trans_date for t in unbilled)
                    u_end = max(t.trans_date for t in unbilled)
                    if u_end >= u_start:
                        sections.append(
                            audit_account_period(
                                account_id=acct["id"],
                                account_label=acct["label"],
                                period_label="未出账期(每日信用管家)",
                                external_account_key=ext_key,
                                qianji_asset_id=acct["qianji_asset_id"],
                                qianji_asset_name=acct["qianji_asset_name"],
                                is_credit=True,
                                ext_txs=unbilled,
                                all_qianji_txs=all_qianji,
                                start_date=u_start,
                                end_date=u_end,
                                rules_cfg=rules,
                                resolutions=resolutions,
                                include_kinds={"expense", "refund"},
                                enrichment_index=enrich_idx,
                                exclude_qianji_uids=matched_qj_in_stmt,
                            )
                        )
        else:
            ext_txs = store.load_transactions(adapter=adapter_name, account_key=ext_key)
            if not ext_txs:
                continue
            max_ext = max(t.trans_date for t in ext_txs)
            min_ext = min(t.trans_date for t in ext_txs)
            if args.from_date:
                s_dt = _parse_date(args.from_date)
            else:
                lookback = int(rules.get("default_lookback_days", 60))
                s_dt = max(min_ext, max_ext - timedelta(days=lookback))
            e_dt = _parse_date(args.to_date) if args.to_date else max_ext
            sections.append(
                audit_account_period(
                    account_id=acct["id"],
                    account_label=acct["label"],
                    period_label="近期流水",
                    external_account_key=ext_key,
                    qianji_asset_id=acct["qianji_asset_id"],
                    qianji_asset_name=acct["qianji_asset_name"],
                    is_credit=is_credit,
                    ext_txs=ext_txs,
                    all_qianji_txs=all_qianji,
                    start_date=s_dt,
                    end_date=e_dt,
                    rules_cfg=rules,
                    resolutions=resolutions,
                    include_kinds=include_kinds,
                    enrichment_index=enrich_idx,
                )
            )

    open_total = sum(len(s.open_anomalies()) for s in sections)
    auto_ignored_total = sum(
        sum(1 for it in s.silenced_anomalies() if it.resolution_status == "auto_ignored") for s in sections
    )
    resolved_total = sum(
        sum(1 for it in s.silenced_anomalies() if it.resolution_status in ("ignored", "resolved")) for s in sections
    )
    stale_names = [s.adapter for s in sync_statuses if s.is_stale]
    run_status = "ALL_CLEAR" if open_total == 0 else "NEEDS_INVESTIGATION"

    payload = serialize_audit_payload(sections, sync_statuses, run_status, balance_checks=balance_checks)
    store.record_audit_run(
        status=run_status,
        open_issue_count=open_total,
        auto_ignored_count=auto_ignored_total,
        resolved_count=resolved_total,
        stale_adapters=stale_names,
        summary={
            "sections": [
                {"account": s.account_id, "period": s.period_label, "open": len(s.open_anomalies())}
                for s in sections
            ]
        },
    )

    # Always refresh latest artifacts
    html_path = Path(args.html) if args.html else (root / "reports" / "latest_dashboard.html")
    if not html_path.is_absolute():
        html_path = root / html_path
    render_html_dashboard(payload, html_path)

    brief_path = Path(args.brief) if args.brief else (root / "reports" / "daily" / f"{date.today().isoformat()}.md")
    if not brief_path.is_absolute():
        brief_path = root / brief_path
    render_markdown_brief(payload, brief_path)

    latest_json = root / "reports" / "latest_audit.json"
    latest_json.parent.mkdir(parents=True, exist_ok=True)
    latest_json.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    if args.json_out:
        compact = {
            "status": run_status,
            "total_open_anomalies": open_total,
            "total_silenced_anomalies": auto_ignored_total + resolved_total,
            "balance_checks": payload["balance_checks"],
            "stale_adapters": [s.__dict__ for s in sync_statuses if s.is_stale],
            "dashboard_html": str(html_path),
            "daily_brief_md": str(brief_path),
            "audit_json": str(latest_json),
            "open_issues": [
                {
                    "account": sec["account_label"],
                    "period": sec["period_label"],
                    **r,
                }
                for sec in payload["sections"]
                for r in sec["rows"]
                if r["is_open_anomaly"]
            ],
        }
        print(json.dumps(compact, ensure_ascii=False, indent=2))
    else:
        print(f"校验结论: {run_status}  (待处理异常: {open_total} 笔 | 自动/人工静默: {auto_ignored_total + resolved_total} 笔)")
        if stale_names:
            print(f"⚠️ 数据源超期未更新: {', '.join(stale_names)}")
        if payload["balance_checks"]:
            print("\n=== 总账余额勾稽（银行真实余额 vs 钱迹同日推算）===")
            for b in payload["balance_checks"]:
                tag = "✅ 平账" if b["is_balanced"] else f"⚠️ 差额 {b['gap_fmt']}"
                print(
                    f"  {b['account_label']:<28} 截至 {b['as_of_date']}  "
                    f"银行 {b['bank_balance_fmt']:>11} vs 钱迹同日 {b['qianji_as_of_fmt']:>11} "
                    f"(钱迹当前 {b['qianji_current_fmt']})  [{tag}]"
                )
        for sec in payload["sections"]:
            print(
                f"\n--- {sec['account_label']} · {sec['period_label']} ({sec['period']}) ---\n"
                f"支出: 银行 {sec['ext_expense_total']} vs 钱迹 {sec['qj_expense_total']} (差额 {sec['expense_diff']}) | "
                f"待处理 {sec['open_count']} 笔 | 静默 {sec['silenced_count']} 笔"
            )
            for r in sec["rows"]:
                if not r["is_open_anomaly"]:
                    continue
                dt = r["ext_date"] or r["qj_date"]
                amt = r["ext_amt"] or r["qj_amt"]
                desc = " / ".join(p for p in [r["ext_desc"], r["qj_desc"]] if p)
                print(f"  [{r['issue_id']}] {r['status_label']:<10} {dt:<16} ¥{amt:>9}  {desc}  | {r['note']}")
        print(f"\nHTML 仪表盘: {html_path}")
        print(f"每日简报   : {brief_path}")

    if args.strict_exit and open_total > 0:
        return 2
    return 0


def cmd_resolve(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    store = LedgerStore(root / "state" / "ledger.db")
    store.upsert_resolution(args.issue_id, args.action, args.reason, created_by=args.by)
    print(f"已记录处理结果: {args.issue_id} -> {args.action} ({args.reason})")
    return 0


def cmd_unresolve(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    store = LedgerStore(root / "state" / "ledger.db")
    ok = store.delete_resolution(args.issue_id)
    print(f"已撤销处理记录: {args.issue_id}" if ok else f"未找到记录: {args.issue_id}")
    return 0


def cmd_resolutions(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    store = LedgerStore(root / "state" / "ledger.db")
    res = store.load_resolutions()
    if not res:
        print("暂无已解决/忽略记录。")
        return 0
    for iid, info in res.items():
        print(f"  {iid}  [{info['action']:<9}]  {info['created_at']}  {info['reason']}")
    return 0


def cmd_context(args: argparse.Namespace) -> int:
    """Read-only context lookup for Agent investigation around a date/amount across all accounts."""
    root = Path(args.root).resolve()
    store = LedgerStore(root / "state" / "ledger.db")
    center = _parse_date(args.date)
    start_dt = center - timedelta(days=args.days)
    end_dt = center + timedelta(days=args.days)
    txs = store.load_transactions(start_date=start_dt, end_date=end_dt)

    if args.amount is not None:
        target = Decimal(str(args.amount))
        tol = Decimal(str(args.tolerance))
        txs = [t for t in txs if abs(t.amount - target) <= tol]

    items = [
        {
            "adapter": t.adapter,
            "source": t.source_detail,
            "account": t.account_name or t.account_key,
            "target_account": t.target_account_name,
            "date": t.trans_date.isoformat(),
            "time": t.trans_time.strftime("%H:%M:%S") if t.trans_time else "",
            "kind": KIND_LABELS.get(t.kind, t.kind),
            "amount": f"{t.amount:.2f}",
            "description": t.description,
            "raw_ref": t.raw_ref,
        }
        for t in txs
    ]
    print(json.dumps({"window": f"{start_dt}~{end_dt}", "count": len(items), "transactions": items}, ensure_ascii=False, indent=2))
    return 0


def _discover_environment(root: Path) -> dict[str, Any]:
    """Read-only discovery of Qianji assets and Apple Mail bill sources for zero-friction setup."""
    import sqlite3
    import subprocess

    from .adapters.cmb_mail import CmbMailAdapter
    from .adapters.qianji import DEFAULT_QIANJI_DB

    cli_bin = root / ".venv" / "bin" / "qianji"
    qianji_assets: list[dict[str, Any]] = []
    qianji_mode = "unavailable"
    qianji_error = ""

    if cli_bin.exists():
        try:
            proc = subprocess.run(
                [str(cli_bin), "assets", "--all", "--json"],
                capture_output=True,
                text=True,
                check=True,
                timeout=15,
            )
            raw_assets = json.loads(proc.stdout)
            qianji_mode = "cli"
            for a in raw_assets:
                if int(a.get("status") or 0) != 0:
                    continue
                extra = a.get("extra") or {}
                if isinstance(extra, str):
                    try:
                        extra = json.loads(extra)
                    except Exception:
                        extra = {}
                credit = a.get("credit") or {}
                if isinstance(credit, str):
                    try:
                        credit = json.loads(credit)
                    except Exception:
                        credit = {}
                qianji_assets.append(
                    {
                        "id": str(a.get("id", "")),
                        "name": a.get("name") or "",
                        "type": int(a.get("type") or 0),
                        "bank": str(extra.get("bank", "")),
                        "statedate": credit.get("statedate") if isinstance(credit, dict) else None,
                    }
                )
        except Exception as e:
            qianji_error = str(e)

    if not qianji_assets and DEFAULT_QIANJI_DB.exists():
        try:
            conn = sqlite3.connect(f"file:{DEFAULT_QIANJI_DB}?mode=ro", uri=True)
            rows = conn.execute("SELECT id, name, type, extra, credit, status FROM user_asset WHERE status = 0").fetchall()
            conn.close()
            qianji_mode = "sqlite"
            for aid, name, atype, extra_raw, credit_raw, _ in rows:
                extra = json.loads(extra_raw) if extra_raw else {}
                credit = json.loads(credit_raw) if credit_raw else {}
                qianji_assets.append(
                    {
                        "id": str(aid),
                        "name": name or "",
                        "type": int(atype or 0),
                        "bank": str(extra.get("bank", "")),
                        "statedate": credit.get("statedate") if isinstance(credit, dict) else None,
                    }
                )
        except Exception as e:
            qianji_error = f"{qianji_error}; sqlite: {e}".strip("; ")

    cmb_credit_tails: list[str] = []
    cmb_debit_tails: list[str] = []
    cmb_error = ""
    cmb_stmt_count = 0
    try:
        cmb_out = CmbMailAdapter({"auto_fetch_mail": False}, root_dir=root).sync()
        cmb_stmt_count = len(cmb_out.cycles or [])
        cmb_credit_tails = sorted(
            {t.account_key.split("_")[-1] for t in cmb_out.transactions if t.account_key.startswith("credit_") and t.account_key != "credit_0000"}
        )
        cmb_debit_tails = sorted(
            {t.account_key.split("_")[-1] for t in cmb_out.transactions if t.account_key.startswith("debit_")}
        )
    except Exception as e:
        cmb_error = str(e)

    alipay_zips = 0
    wechat_entries = 0
    try:
        alipay_zips = len(list_mail_alipay_zips(trigger_fetch=False))
    except Exception:
        pass
    try:
        wechat_entries = len(list_mail_wechat_zips(trigger_fetch=False))
    except Exception:
        pass

    return {
        "qianji": {
            "mode": qianji_mode,
            "cli_exists": cli_bin.exists(),
            "local_db_exists": DEFAULT_QIANJI_DB.exists(),
            "assets": qianji_assets,
            "error": qianji_error,
        },
        "mail": {
            "cmb_statement_count": cmb_stmt_count,
            "cmb_credit_tails": cmb_credit_tails,
            "cmb_debit_tails": cmb_debit_tails,
            "cmb_error": cmb_error,
            "alipay_mail_zips": alipay_zips,
            "wechat_mail_entries": wechat_entries,
        },
    }


def cmd_discover(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    info = _discover_environment(root)
    if args.json_out:
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0

    qj = info["qianji"]
    ml = info["mail"]
    print(f"=== 钱迹环境 (mode={qj['mode']}) ===")
    if qj["assets"]:
        for a in qj["assets"]:
            bank_tag = f" · {a['bank']}" if a["bank"] else ""
            print(f"  id={a['id']:<16} {a['name']}{bank_tag} (type={a['type']})")
    else:
        print(f"  未读取到钱迹资产（{qj['error'] or '请先确认已登录 qianji-cli 或已开启完全磁盘访问权限'}）")

    print("\n=== Apple Mail 账单检测 ===")
    if ml["cmb_error"]:
        print(f"  招行邮件读取失败: {ml['cmb_error']}")
    else:
        print(f"  招行信用卡电子账单: {ml['cmb_statement_count']} 期 | 信用卡尾号: {ml['cmb_credit_tails'] or '未检出'}")
        print(f"  招行一卡通通知尾号: {ml['cmb_debit_tails'] or '未检出'}")
    print(f"  支付宝账单邮件附件: {ml['alipay_mail_zips']} 封")
    print(f"  微信支付账单邮件  : {ml['wechat_mail_entries']} 封")
    return 0


def cmd_init(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    target = root / "config" / "accounts.json"
    if target.exists() and not args.force:
        print(f"配置文件已存在: {target}（如需重新自动生成请加 --force）")
        return 0

    info = _discover_environment(root)
    assets = info["qianji"]["assets"]
    ml = info["mail"]

    def _find_asset(predicate):
        for a in assets:
            if predicate(a):
                return a
        return None

    accounts: list[dict[str, Any]] = []

    # 1. CMB Credit Cards
    cmb_credit_asset = _find_asset(lambda a: ("招商" in a["name"] or "招商" in a["bank"]) and a["type"] == 2)
    for tail in ml["cmb_credit_tails"]:
        if cmb_credit_asset:
            accounts.append(
                {
                    "id": f"cmb_credit_{tail}",
                    "label": f"招行信用卡 (尾号{tail})",
                    "adapter": "cmb_mail",
                    "external_account_key": f"credit_{tail}",
                    "is_credit": True,
                    "qianji_asset_id": cmb_credit_asset["id"],
                    "qianji_asset_name": cmb_credit_asset["name"],
                    "billing_day": int(cmb_credit_asset["statedate"]) if cmb_credit_asset.get("statedate") else 15,
                    "enabled": True,
                }
            )

    # 2. CMB Debit Cards
    cmb_debit_asset = _find_asset(
        lambda a: ("招商" in a["bank"] or "招商" in a["name"]) and a["type"] == 1 and "工资" in a["name"]
    ) or _find_asset(lambda a: ("招商" in a["bank"] or "招商" in a["name"]) and a["type"] == 1)
    for tail in ml["cmb_debit_tails"]:
        if cmb_debit_asset:
            accounts.append(
                {
                    "id": f"cmb_debit_{tail}",
                    "label": f"招行储蓄卡 (尾号{tail} / {cmb_debit_asset['name']})",
                    "adapter": "cmb_mail",
                    "external_account_key": f"debit_{tail}",
                    "is_credit": False,
                    "qianji_asset_id": cmb_debit_asset["id"],
                    "qianji_asset_name": cmb_debit_asset["name"],
                    "enabled": True,
                }
            )

    # 3. Alipay / Yu'eBao
    yeb_asset = _find_asset(lambda a: "余额宝" in a["name"] or "支付宝" in a["name"])
    has_alipay_inbox = any((root / "inbox" / "alipay").glob("*.csv"))
    if yeb_asset:
        accounts.append(
            {
                "id": "alipay_yeb",
                "label": f"支付宝 / {yeb_asset['name']}",
                "adapter": "alipay",
                "external_account_key": "alipay_yeb",
                "is_credit": False,
                "qianji_asset_id": yeb_asset["id"],
                "qianji_asset_name": yeb_asset["name"],
                "enabled": has_alipay_inbox,
            }
        )

    # 4. WeChat Wallet
    wx_asset = _find_asset(lambda a: "微信" in a["name"])
    has_wx_inbox = any((root / "inbox" / "wechat").glob("*"))
    if wx_asset:
        accounts.append(
            {
                "id": "wechat_wallet",
                "label": wx_asset["name"],
                "adapter": "wechat",
                "external_account_key": "wechat_wallet",
                "is_credit": False,
                "qianji_asset_id": wx_asset["id"],
                "qianji_asset_name": wx_asset["name"],
                "enabled": has_wx_inbox,
            }
        )

    cfg = {
        "version": 1,
        "timezone": "Asia/Shanghai",
        "qianji": {
            "source": "cli" if info["qianji"]["cli_exists"] else "db",
            "db_path": "~/Library/Containers/com.mutangtech.qianji.fltios/Data/Documents/qianjiapp.db",
            "cli_path": ".venv/bin/qianji",
        },
        "adapters": {
            "qianji": {"enabled": True, "cadence": "daily", "max_stale_days": 2},
            "cmb_mail": {
                "enabled": bool(ml["cmb_credit_tails"] or ml["cmb_debit_tails"]),
                "cadence": "daily",
                "max_stale_days": 2,
                "mail_root": "~/Library/Mail/V10",
                "auto_fetch_mail": True,
                "fetch_wait_seconds": 5,
            },
            "alipay": {"enabled": has_alipay_inbox, "cadence": "weekly", "max_stale_days": 8, "inbox_dir": "inbox/alipay"},
            "wechat": {"enabled": has_wx_inbox, "cadence": "weekly", "max_stale_days": 8, "inbox_dir": "inbox/wechat"},
        },
        "accounts": accounts,
    }
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"已自动生成本地配置（已 gitignore）: {target}")
    print(f"已自动映射 {len(accounts)} 个账户：")
    for a in accounts:
        print(f"  - {a['id']:<18} -> 钱迹【{a['qianji_asset_name']}】({'已启用' if a['enabled'] else '待导入账单后启用'})")
    return 0


def cmd_keychain(args: argparse.Namespace) -> int:
    if args.kc_action == "status":
        entries = keychain_check_status([SERVICE_ALIPAY_WEB, SERVICE_ALIPAY_ZIP])
        print("=== macOS 本地钥匙串凭据状态（密码不回显）===")
        for e in entries:
            st = f"已配置 (账号: {e.account})" if e.exists else "未配置"
            print(f"  {e.service:<28} {st}")
        return 0
    if args.kc_action == "set":
        secret = getpass.getpass(f"请输入存入 macOS 钥匙串 [{args.service}] ({args.account}) 的密码（隐藏输入）: ")
        if not secret:
            print("密码为空，已取消。", file=sys.stderr)
            return 1
        set_secret(args.service, args.account, secret)
        print(f"已加密存入 macOS 登录钥匙串: service={args.service}, account={args.account}")
        return 0
    if args.kc_action == "delete":
        ok = delete_secret(args.service, args.account)
        print(f"已删除钥匙串条目: {args.service}" if ok else f"未找到钥匙串条目: {args.service}")
        return 0
    return 1


def cmd_alipay_mail(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    zips = list_mail_alipay_zips(trigger_fetch=args.fetch)
    if not zips:
        print("Apple Mail 中未找到支付宝交易流水 ZIP 附件。")
        return 0

    if args.list_only:
        print(f"Apple Mail 中找到 {len(zips)} 份支付宝账单 ZIP 附件：")
        for z in zips:
            print(f"  ROWID={z.rowid:<6} {z.sent_time}  {z.filename}")
        return 0

    target = zips[0]
    if args.rowid is not None:
        hits = [z for z in zips if z.rowid == args.rowid]
        if not hits:
            print(f"未找到 ROWID={args.rowid} 的支付宝邮件附件。", file=sys.stderr)
            return 1
        target = hits[0]

    pwd = args.password
    if not pwd:
        saved = get_secret(SERVICE_ALIPAY_ZIP)
        if saved:
            pwd = saved[1]
    if not pwd:
        pwd = getpass.getpass(f"请输入 {target.filename} 的 6 位解压密码（隐藏输入，直接回车尝试无密码）: ") or None

    inbox = root / "inbox" / "alipay"
    try:
        extracted = extract_alipay_zip_to_inbox(target.zip_path, inbox, password=pwd)
    except RuntimeError as e:
        print(f"解压失败（密码可能不正确）: {e}", file=sys.stderr)
        return 1

    if not extracted:
        print(f"ZIP 中未发现 CSV 文件: {target.filename}", file=sys.stderr)
        return 1

    if pwd and args.save_password:
        set_secret(SERVICE_ALIPAY_ZIP, "default", pwd)

    for f in extracted:
        print(f"已解压到: {f}")

    if not args.no_sync:
        sync_ns = argparse.Namespace(
            root=root, cadence="weekly", adapter="alipay", qianji_live=False, json_out=False, quiet=False
        )
        cmd_sync(sync_ns)
    return 0


def cmd_wechat_mail(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    zips = list_mail_wechat_zips(trigger_fetch=args.fetch)
    if not zips:
        print("Apple Mail 中未找到微信支付账单附件。")
        return 0

    if args.list_only:
        print(f"Apple Mail 中找到 {len(zips)} 份微信支付账单附件：")
        for z in zips:
            print(f"  ROWID={z.rowid:<6} {z.sent_time}  {z.filename}")
        return 0

    target = zips[0]
    if args.rowid is not None:
        hits = [z for z in zips if z.rowid == args.rowid]
        if not hits:
            print(f"未找到 ROWID={args.rowid} 的微信支付邮件附件。", file=sys.stderr)
            return 1
        target = hits[0]

    pwd = args.password
    if not pwd and (target.download_url or (target.zip_path and target.zip_path.suffix.lower() == ".zip")):
        pwd = getpass.getpass(f"请输入 {target.filename} 的 6 位解压密码（隐藏输入）: ") or None

    inbox = root / "inbox" / "wechat"
    try:
        extracted = extract_wechat_entry_to_inbox(target, inbox, password=pwd)
    except Exception as e:
        print(f"下载或解压失败（密码可能不正确或链接已过期）: {e}", file=sys.stderr)
        return 1

    if not extracted:
        print(f"附件中未发现 CSV/XLSX 文件: {target.filename}", file=sys.stderr)
        return 1

    for f in extracted:
        print(f"已解压到: {f}")

    if not args.no_sync:
        sync_ns = argparse.Namespace(
            root=root, cadence="weekly", adapter="wechat", qianji_live=False, json_out=False, quiet=False
        )
        cmd_sync(sync_ns)
    return 0


def cmd_alipay_web(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    inbox = root / "inbox" / "alipay"
    saved = run_alipay_web_export(
        root_dir=root,
        inbox_dir=inbox,
        use_keychain=not args.no_keychain,
        timeout_seconds=args.timeout,
    )
    if saved:
        print(f"共下载 {len(saved)} 个支付宝账单文件至 {inbox}")
        if not args.no_sync:
            sync_ns = argparse.Namespace(
                root=root, cadence="weekly", adapter="alipay", qianji_live=False, json_out=False, quiet=False
            )
            cmd_sync(sync_ns)
    else:
        print("本次未捕获到新的下载文件。")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ledger-audit", description="个人多源账本自动对账套件 (Hardcoded Audit Engine)")
    p.add_argument("--root", type=Path, default=DEFAULT_ROOT, help="项目根目录")
    sub = p.add_subparsers(dest="cmd", required=True)

    pdis = sub.add_parser("discover", help="只读探测本机钱迹资产与 Apple Mail 账单来源（便于 AI/人工初始化）")
    pdis.add_argument("--json", dest="json_out", action="store_true")
    pdis.set_defaults(func=cmd_discover)

    pini = sub.add_parser("init", help="根据本机探测结果自动生成本地 config/accounts.json")
    pini.add_argument("--force", action="store_true", help="覆盖已有的 config/accounts.json")
    pini.set_defaults(func=cmd_init)

    ps = sub.add_parser("sync", help="同步数据源到本地统一事实库 state/ledger.db")
    ps.add_argument("--cadence", choices=["daily", "weekly", "all"], default="daily", help="同步频率组")
    ps.add_argument("--adapter", type=str, default=None, help="仅同步指定适配器")
    ps.add_argument("--qianji-live", action="store_true", help="强制使用 qianji-cli 云端拉取（默认只读本地库）")
    ps.add_argument("--json", dest="json_out", action="store_true", help="输出 JSON")
    ps.set_defaults(func=cmd_sync)

    pst = sub.add_parser("status", help="查看各适配器新鲜度、同步状态与最近校验记录")
    pst.add_argument("--json", dest="json_out", action="store_true")
    pst.set_defaults(func=cmd_status)

    pcy = sub.add_parser("cycles", help="查看已同步的信用卡月结单周期")
    pcy.set_defaults(func=cmd_cycles)

    pc = sub.add_parser("check", help="执行硬编码确定性对账并生成仪表盘与简报")
    pc.add_argument("--sync", dest="sync_first", action="store_true", help="校验前先同步 daily 适配器")
    pc.add_argument("--account", type=str, default=None, help="仅校验指定账户 ID")
    pc.add_argument("--cycle", type=str, default=None, help="指定信用卡账单周期（如 2026-11）")
    pc.add_argument("--from", dest="from_date", type=str, default=None)
    pc.add_argument("--to", dest="to_date", type=str, default=None)
    pc.add_argument("--expense-only", action="store_true", help="仅核对支出/分期/退款")
    pc.add_argument("--html", type=str, default=None, help="HTML 仪表盘输出路径")
    pc.add_argument("--brief", type=str, default=None, help="Markdown 简报输出路径")
    pc.add_argument("--json", dest="json_out", action="store_true", help="输出供 Agent 消费的结构化 JSON")
    pc.add_argument("--strict-exit", action="store_true", help="存在待处理异常时返回退出码 2")
    pc.set_defaults(func=cmd_check)

    pr = sub.add_parser("resolve", help="标记某条差异为已忽略/已修复/已解释（后续校验自动静默）")
    pr.add_argument("issue_id", type=str)
    pr.add_argument("--action", choices=["ignore", "fixed", "explained"], default="ignore")
    pr.add_argument("--reason", type=str, default="")
    pr.add_argument("--by", type=str, default="user")
    pr.set_defaults(func=cmd_resolve)

    pu = sub.add_parser("unresolve", help="撤销某条差异的已解决/忽略状态")
    pu.add_argument("issue_id", type=str)
    pu.set_defaults(func=cmd_unresolve)

    pl = sub.add_parser("resolutions", help="列出所有已解决/忽略记录")
    pl.set_defaults(func=cmd_resolutions)

    px = sub.add_parser("context", help="查询某日期前后全渠道流水上下文（供异常调查用）")
    px.add_argument("--date", required=True, type=str, help="中心日期 YYYY-MM-DD")
    px.add_argument("--days", type=int, default=3, help="前后窗口天数")
    px.add_argument("--amount", type=str, default=None, help="可选：按金额筛选")
    px.add_argument("--tolerance", type=str, default="10.00", help="金额筛选容差")
    px.set_defaults(func=cmd_context)

    pk = sub.add_parser("keychain", help="管理 macOS 本地钥匙串凭据（加密存储，不落明文）")
    pk.add_argument("kc_action", choices=["status", "set", "delete"])
    pk.add_argument("--service", type=str, default=SERVICE_ALIPAY_WEB, help=f"服务名（默认 {SERVICE_ALIPAY_WEB}）")
    pk.add_argument("--account", type=str, default="default", help="账号名（如手机号/邮箱）")
    pk.set_defaults(func=cmd_keychain)

    pam = sub.add_parser("alipay-mail", help="从 Apple Mail 提取支付宝加密 ZIP 账单并入库")
    pam.add_argument("--list", dest="list_only", action="store_true", help="列出邮箱中所有支付宝账单 ZIP 附件")
    pam.add_argument("--fetch", action="store_true", help="先触发 Apple Mail 收信")
    pam.add_argument("--rowid", type=int, default=None, help="指定邮件 ROWID（默认最新一封）")
    pam.add_argument("--password", type=str, default=None, help="6 位解压密码（建议省略改为交互隐藏输入）")
    pam.add_argument("--save-password", action="store_true", help="将解压密码保存到 macOS 钥匙串")
    pam.add_argument("--no-sync", action="store_true", help="仅解压，不立即入库")
    pam.set_defaults(func=cmd_alipay_mail)

    paw = sub.add_parser("alipay-web", help="启动有头 Chrome（Playwright）半自动导出支付宝网页账单")
    paw.add_argument("--no-keychain", action="store_true", help="不读取 macOS 钥匙串，直接扫码登录")
    paw.add_argument("--timeout", type=int, default=300, help="等待下载超时秒数（默认 300）")
    paw.add_argument("--no-sync", action="store_true", help="仅下载到 inbox/alipay/，不立即入库")
    paw.set_defaults(func=cmd_alipay_web)

    pwm = sub.add_parser("wechat-mail", help="从 Apple Mail 提取微信支付加密 ZIP 账单并入库")
    pwm.add_argument("--list", dest="list_only", action="store_true", help="列出邮箱中所有微信支付账单附件")
    pwm.add_argument("--fetch", action="store_true", help="先触发 Apple Mail 收信")
    pwm.add_argument("--rowid", type=int, default=None, help="指定邮件 ROWID（默认最新一封）")
    pwm.add_argument("--password", type=str, default=None, help="6 位解压密码（建议省略改为交互隐藏输入）")
    pwm.add_argument("--no-sync", action="store_true", help="仅解压，不立即入库")
    pwm.set_defaults(func=cmd_wechat_mail)

    return p


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
