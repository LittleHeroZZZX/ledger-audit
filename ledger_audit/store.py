from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Optional

from .models import AuditIssue, BalanceSnapshot, NormalizedTx, StatementCycleMeta, SyncStatus


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS transactions (
    uid TEXT PRIMARY KEY,
    adapter TEXT NOT NULL,
    source_detail TEXT NOT NULL,
    account_key TEXT NOT NULL,
    kind TEXT NOT NULL,
    trans_date TEXT NOT NULL,
    post_date TEXT,
    trans_time TEXT,
    amount TEXT NOT NULL,
    signed_amount TEXT NOT NULL,
    merchant TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    currency TEXT NOT NULL DEFAULT 'CNY',
    orig_amount TEXT,
    statement_cycle TEXT,
    pay_method TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT '',
    target_account_key TEXT,
    target_account_name TEXT NOT NULL DEFAULT '',
    account_name TEXT NOT NULL DEFAULT '',
    balance_after TEXT,
    raw_ref TEXT NOT NULL DEFAULT '',
    extra_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tx_adapter_acct_date
    ON transactions (adapter, account_key, trans_date);
CREATE INDEX IF NOT EXISTS idx_tx_adapter_date
    ON transactions (adapter, trans_date);

CREATE TABLE IF NOT EXISTS statement_cycles (
    adapter TEXT NOT NULL,
    account_key TEXT NOT NULL,
    cycle_name TEXT NOT NULL,
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    due_date TEXT,
    new_balance TEXT,
    tx_count INTEGER NOT NULL DEFAULT 0,
    expense_total TEXT NOT NULL DEFAULT '0.00',
    refund_total TEXT NOT NULL DEFAULT '0.00',
    raw_ref TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (adapter, account_key, cycle_name)
);

CREATE TABLE IF NOT EXISTS balance_snapshots (
    adapter TEXT NOT NULL,
    account_key TEXT NOT NULL,
    as_of_date TEXT NOT NULL,
    as_of_time TEXT,
    balance TEXT NOT NULL,
    credit_limit TEXT,
    available_limit TEXT,
    source_detail TEXT NOT NULL DEFAULT '',
    raw_ref TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (adapter, account_key, as_of_date, raw_ref)
);

CREATE INDEX IF NOT EXISTS idx_bal_adapter_acct_date
    ON balance_snapshots (adapter, account_key, as_of_date);

CREATE TABLE IF NOT EXISTS sync_watermarks (
    adapter TEXT PRIMARY KEY,
    cadence TEXT NOT NULL,
    last_sync_at TEXT NOT NULL,
    min_tx_date TEXT,
    max_tx_date TEXT,
    record_count INTEGER NOT NULL DEFAULT 0,
    notes TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS resolutions (
    issue_id TEXT PRIMARY KEY,
    action TEXT NOT NULL, -- 'ignore' | 'fixed' | 'explained'
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    created_by TEXT NOT NULL DEFAULT 'user'
);

CREATE TABLE IF NOT EXISTS audit_runs (
    run_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_at TEXT NOT NULL,
    status TEXT NOT NULL, -- 'ALL_CLEAR' | 'NEEDS_INVESTIGATION'
    open_issue_count INTEGER NOT NULL DEFAULT 0,
    auto_ignored_count INTEGER NOT NULL DEFAULT 0,
    resolved_count INTEGER NOT NULL DEFAULT 0,
    stale_adapters_json TEXT NOT NULL DEFAULT '[]',
    summary_json TEXT NOT NULL DEFAULT '{}'
);
"""


class LedgerStore:
    """Persistent local SQLite fact store for normalized transactions, sync state, and resolutions."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)

    def replace_adapter_transactions(
        self,
        adapter: str,
        cadence: str,
        txs: list[NormalizedTx],
        cycles: Optional[list[StatementCycleMeta]] = None,
        balances: Optional[list[BalanceSnapshot]] = None,
        notes: str = "",
    ) -> SyncStatus:
        """Atomically upsert an adapter's snapshot and refresh its sync watermark."""
        now = datetime.now().isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute("DELETE FROM transactions WHERE adapter = ?", (adapter,))
            conn.executemany(
                """
                INSERT INTO transactions (
                    uid, adapter, source_detail, account_key, kind,
                    trans_date, post_date, trans_time, amount, signed_amount,
                    merchant, description, currency, orig_amount, statement_cycle,
                    pay_method, category, target_account_key, target_account_name,
                    account_name, balance_after, raw_ref, extra_json, updated_at
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                )
                """,
                [
                    (
                        t.uid,
                        t.adapter,
                        t.source_detail,
                        t.account_key,
                        t.kind,
                        t.trans_date.isoformat(),
                        t.post_date.isoformat() if t.post_date else None,
                        t.trans_time.isoformat(timespec="seconds") if t.trans_time else None,
                        f"{t.amount:.2f}",
                        f"{t.signed_amount:.2f}",
                        t.merchant,
                        t.description,
                        t.currency,
                        f"{t.orig_amount:.2f}" if t.orig_amount is not None else None,
                        t.statement_cycle,
                        t.pay_method,
                        t.category,
                        t.target_account_key,
                        t.target_account_name,
                        t.account_name,
                        f"{t.balance_after:.2f}" if t.balance_after is not None else None,
                        t.raw_ref,
                        json.dumps(t.extra, ensure_ascii=False),
                        now,
                    )
                    for t in txs
                ],
            )

            if cycles is not None:
                conn.execute("DELETE FROM statement_cycles WHERE adapter = ?", (adapter,))
                conn.executemany(
                    """
                    INSERT INTO statement_cycles (
                        adapter, account_key, cycle_name, start_date, end_date,
                        due_date, new_balance, tx_count, expense_total, refund_total,
                        raw_ref, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            c.adapter,
                            c.account_key,
                            c.cycle_name,
                            c.start_date.isoformat(),
                            c.end_date.isoformat(),
                            c.due_date.isoformat() if c.due_date else None,
                            f"{c.new_balance:.2f}" if c.new_balance is not None else None,
                            c.tx_count,
                            f"{c.expense_total:.2f}",
                            f"{c.refund_total:.2f}",
                            c.raw_ref,
                            now,
                        )
                        for c in cycles
                    ],
                )

            if balances is not None:
                conn.execute("DELETE FROM balance_snapshots WHERE adapter = ?", (adapter,))
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO balance_snapshots (
                        adapter, account_key, as_of_date, as_of_time, balance,
                        credit_limit, available_limit, source_detail, raw_ref, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            b.adapter,
                            b.account_key,
                            b.as_of_date.isoformat(),
                            b.as_of_time.isoformat(timespec="seconds") if b.as_of_time else None,
                            f"{b.balance:.2f}",
                            f"{b.credit_limit:.2f}" if b.credit_limit is not None else None,
                            f"{b.available_limit:.2f}" if b.available_limit is not None else None,
                            b.source_detail,
                            b.raw_ref,
                            now,
                        )
                        for b in balances
                    ],
                )

            min_d = min((t.trans_date for t in txs), default=None)
            max_d = max((t.trans_date for t in txs), default=None)
            conn.execute(
                """
                INSERT INTO sync_watermarks (adapter, cadence, last_sync_at, min_tx_date, max_tx_date, record_count, notes)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(adapter) DO UPDATE SET
                    cadence = excluded.cadence,
                    last_sync_at = excluded.last_sync_at,
                    min_tx_date = excluded.min_tx_date,
                    max_tx_date = excluded.max_tx_date,
                    record_count = excluded.record_count,
                    notes = excluded.notes
                """,
                (
                    adapter,
                    cadence,
                    now,
                    min_d.isoformat() if min_d else None,
                    max_d.isoformat() if max_d else None,
                    len(txs),
                    notes,
                ),
            )

        return SyncStatus(
            adapter=adapter,
            cadence=cadence,
            last_sync_at=now,
            min_tx_date=min_d.isoformat() if min_d else None,
            max_tx_date=max_d.isoformat() if max_d else None,
            record_count=len(txs),
            max_stale_days=0,
        )

    def load_transactions(
        self,
        adapter: Optional[str] = None,
        account_key: Optional[str] = None,
        source_detail: Optional[str] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
    ) -> list[NormalizedTx]:
        clauses: list[str] = []
        params: list[Any] = []
        if adapter:
            clauses.append("adapter = ?")
            params.append(adapter)
        if account_key:
            clauses.append("account_key = ?")
            params.append(account_key)
        if source_detail:
            clauses.append("source_detail = ?")
            params.append(source_detail)
        if start_date:
            clauses.append("trans_date >= ?")
            params.append(start_date.isoformat())
        if end_date:
            clauses.append("trans_date <= ?")
            params.append(end_date.isoformat())

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM transactions {where} ORDER BY trans_date ASC, uid ASC",
                params,
            ).fetchall()

        out: list[NormalizedTx] = []
        for r in rows:
            out.append(
                NormalizedTx(
                    uid=r["uid"],
                    adapter=r["adapter"],
                    source_detail=r["source_detail"],
                    account_key=r["account_key"],
                    kind=r["kind"],
                    trans_date=date.fromisoformat(r["trans_date"]),
                    post_date=date.fromisoformat(r["post_date"]) if r["post_date"] else None,
                    trans_time=datetime.fromisoformat(r["trans_time"]) if r["trans_time"] else None,
                    amount=Decimal(r["amount"]),
                    signed_amount=Decimal(r["signed_amount"]),
                    merchant=r["merchant"],
                    description=r["description"],
                    currency=r["currency"],
                    orig_amount=Decimal(r["orig_amount"]) if r["orig_amount"] is not None else None,
                    statement_cycle=r["statement_cycle"],
                    pay_method=r["pay_method"],
                    category=r["category"],
                    target_account_key=r["target_account_key"],
                    target_account_name=r["target_account_name"],
                    account_name=r["account_name"],
                    balance_after=Decimal(r["balance_after"]) if r["balance_after"] is not None else None,
                    raw_ref=r["raw_ref"],
                    extra=json.loads(r["extra_json"]) if r["extra_json"] else {},
                )
            )
        return out

    def load_statement_cycles(self, adapter: str = "cmb_mail", account_key: Optional[str] = None) -> list[StatementCycleMeta]:
        clauses = ["adapter = ?"]
        params: list[Any] = [adapter]
        if account_key:
            clauses.append("account_key = ?")
            params.append(account_key)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM statement_cycles WHERE {' AND '.join(clauses)} ORDER BY end_date ASC",
                params,
            ).fetchall()
        return [
            StatementCycleMeta(
                adapter=r["adapter"],
                account_key=r["account_key"],
                cycle_name=r["cycle_name"],
                start_date=date.fromisoformat(r["start_date"]),
                end_date=date.fromisoformat(r["end_date"]),
                due_date=date.fromisoformat(r["due_date"]) if r["due_date"] else None,
                new_balance=Decimal(r["new_balance"]) if r["new_balance"] is not None else None,
                tx_count=int(r["tx_count"]),
                expense_total=Decimal(r["expense_total"]),
                refund_total=Decimal(r["refund_total"]),
                raw_ref=r["raw_ref"],
            )
            for r in rows
        ]

    def load_latest_balance(self, adapter: str, account_key: str) -> Optional[BalanceSnapshot]:
        with self._connect() as conn:
            r = conn.execute(
                """
                SELECT * FROM balance_snapshots
                WHERE adapter = ? AND account_key = ?
                ORDER BY as_of_date DESC, COALESCE(as_of_time, '') DESC, raw_ref DESC
                LIMIT 1
                """,
                (adapter, account_key),
            ).fetchone()
        if not r:
            return None
        return BalanceSnapshot(
            adapter=r["adapter"],
            account_key=r["account_key"],
            as_of_date=date.fromisoformat(r["as_of_date"]),
            as_of_time=datetime.fromisoformat(r["as_of_time"]) if r["as_of_time"] else None,
            balance=Decimal(r["balance"]),
            credit_limit=Decimal(r["credit_limit"]) if r["credit_limit"] is not None else None,
            available_limit=Decimal(r["available_limit"]) if r["available_limit"] is not None else None,
            source_detail=r["source_detail"],
            raw_ref=r["raw_ref"],
        )

    def load_watermarks(self) -> dict[str, dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM sync_watermarks").fetchall()
        return {r["adapter"]: dict(r) for r in rows}

    def load_resolutions(self) -> dict[str, dict[str, str]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT issue_id, action, reason, created_at, created_by FROM resolutions").fetchall()
        return {r["issue_id"]: dict(r) for r in rows}

    def upsert_resolution(self, issue_id: str, action: str, reason: str = "", created_by: str = "user") -> None:
        now = datetime.now().isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO resolutions (issue_id, action, reason, created_at, created_by)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(issue_id) DO UPDATE SET
                    action = excluded.action,
                    reason = excluded.reason,
                    created_at = excluded.created_at,
                    created_by = excluded.created_by
                """,
                (issue_id, action, reason, now, created_by),
            )

    def delete_resolution(self, issue_id: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM resolutions WHERE issue_id = ?", (issue_id,))
            return cur.rowcount > 0

    def record_audit_run(
        self,
        status: str,
        open_issue_count: int,
        auto_ignored_count: int,
        resolved_count: int,
        stale_adapters: list[str],
        summary: dict[str, Any],
    ) -> int:
        now = datetime.now().isoformat(timespec="seconds")
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO audit_runs (
                    run_at, status, open_issue_count, auto_ignored_count,
                    resolved_count, stale_adapters_json, summary_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now,
                    status,
                    open_issue_count,
                    auto_ignored_count,
                    resolved_count,
                    json.dumps(stale_adapters, ensure_ascii=False),
                    json.dumps(summary, ensure_ascii=False),
                ),
            )
            return int(cur.lastrowid or 0)

    def load_recent_runs(self, limit: int = 10) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM audit_runs ORDER BY run_id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]
