from __future__ import annotations

import json
import sqlite3
import subprocess
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Optional

from ..models import BalanceSnapshot, NormalizedTx
from .base import AdapterSyncOutput, BaseAdapter


DEFAULT_QIANJI_DB = (
    Path.home()
    / "Library"
    / "Containers"
    / "com.mutangtech.qianji.fltios"
    / "Data"
    / "Documents"
    / "qianjiapp.db"
)


def _to_decimal(val: Any) -> Decimal:
    if val is None or val == "":
        return Decimal("0.00")
    try:
        return Decimal(str(val)).quantize(Decimal("0.01"))
    except InvalidOperation:
        return Decimal("0.00")


def _parse_json(raw: Any) -> dict[str, Any]:
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def _effective_from_id(bill_type: int, asset_id: Optional[str], from_id: Optional[str]) -> str:
    if bill_type in (2, 3) and from_id and from_id != "-1":
        return from_id
    if asset_id and asset_id != "-1":
        return asset_id
    if from_id and from_id != "-1":
        return from_id
    return "-1"


def _kind_from_bill_type(bill_type: int) -> str:
    if bill_type in (0, 5):
        return "expense"
    if bill_type == 1:
        return "income"
    if bill_type == 2:
        return "transfer_out"
    if bill_type == 3:
        return "repay"
    if bill_type == 20:
        return "refund"
    return f"other_{bill_type}"


class QianjiAdapter(BaseAdapter):
    """Read-only adapter for Qianji (local SQLite DB or live qianji-cli)."""

    name = "qianji"
    default_cadence = "daily"

    def sync(self) -> AdapterSyncOutput:
        source = self.config.get("source", "db")
        if source == "cli":
            try:
                return self._sync_cli()
            except Exception as e:
                out = self._sync_local_db()
                out.warnings.append(f"云端 CLI 同步失败，已回退至本地库: {e}")
                return out
        return self._sync_local_db()

    def _resolve_cli_path(self) -> Optional[Path]:
        cli_raw = self.config.get("cli_path")
        if not cli_raw:
            return None
        p = Path(cli_raw).expanduser()
        if not p.is_absolute() and self.root_dir:
            p = Path(self.root_dir) / p
        return p

    def _fetch_cloud_balances(self) -> tuple[list[BalanceSnapshot], Optional[str]]:
        """Read live cloud asset balances via qianji-cli (read-only); returns ([], err) if unavailable."""
        cli_path = self._resolve_cli_path()
        if not cli_path:
            return [], "cli_path not configured"
        if not cli_path.exists():
            return [], f"cli not found: {cli_path}"
        try:
            proc = subprocess.run(
                [str(cli_path), "assets", "--all", "--json"],
                capture_output=True,
                text=True,
                check=True,
                timeout=15,
            )
            items = json.loads(proc.stdout)
        except Exception as e:
            return [], str(e)

        now = datetime.now()
        today = now.date()
        snaps: list[BalanceSnapshot] = []
        for item in items:
            sid = str(item.get("id", ""))
            if not sid:
                continue
            credit = item.get("credit") or {}
            if isinstance(credit, str):
                credit = _parse_json(credit)
            limit_val = _to_decimal(credit.get("limit")) if credit.get("limit") else None
            snaps.append(
                BalanceSnapshot(
                    adapter=self.name,
                    account_key=sid,
                    as_of_date=today,
                    as_of_time=now,
                    balance=_to_decimal(item.get("money")),
                    credit_limit=limit_val,
                    source_detail="qianji_cloud",
                    raw_ref=f"cloud_asset:{sid}",
                )
            )
        return snaps, None

    def _sync_local_db(self) -> AdapterSyncOutput:
        db_raw = self.config.get("db_path")
        db_path = Path(db_raw).expanduser() if db_raw else DEFAULT_QIANJI_DB
        if not db_path.exists():
            raise FileNotFoundError(f"Qianji local DB not found: {db_path}")

        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            asset_rows = conn.execute("SELECT id, name, money, credit FROM user_asset").fetchall()
            assets = {str(aid): (name or "") for aid, name, _, _ in asset_rows}
            cats = {
                str(cid): (name or "")
                for cid, name in conn.execute("SELECT id, name FROM category").fetchall()
            }
            rows = conn.execute(
                """
                SELECT id, type, money, time, cateid, assetid, fromid, targetid,
                       fromact, targetact, remark, extra, packid
                FROM user_bill
                WHERE status = 1
                ORDER BY time ASC
                """
            ).fetchall()
        finally:
            conn.close()

        txs: list[NormalizedTx] = []
        for (
            bid,
            btype,
            money,
            ts,
            cateid,
            assetid,
            fromid,
            targetid,
            fromact,
            targetact,
            remark,
            extra_raw,
            packid,
        ) in rows:
            bt = int(btype or 0)
            aid_s = str(assetid) if assetid is not None else None
            fid_s = str(fromid) if fromid is not None else None
            tid_s = str(targetid) if targetid is not None and str(targetid) != "-1" else None
            eff_aid = _effective_from_id(bt, aid_s, fid_s)
            acct_name = fromact or assets.get(eff_aid, "")
            tgt_name = targetact or (assets.get(tid_s, "") if tid_s else "")
            cat_name = cats.get(str(cateid), "")
            dt = datetime.fromtimestamp(int(ts or 0))
            amt = abs(_to_decimal(money))
            kind = _kind_from_bill_type(bt)
            signed = amt if kind in ("expense", "transfer_out") else -amt
            extra = _parse_json(extra_raw)
            extra["bill_type"] = bt
            if packid not in (None, -1, "-1"):
                extra["pack_id"] = str(packid)

            txs.append(
                NormalizedTx(
                    uid=f"qianji:{bid}",
                    adapter=self.name,
                    source_detail="sqlite",
                    account_key=eff_aid,
                    kind=kind,
                    trans_date=dt.date(),
                    post_date=dt.date(),
                    trans_time=dt,
                    amount=amt,
                    signed_amount=signed,
                    merchant=(remark or "").strip(),
                    description=" / ".join(p for p in [cat_name, (remark or "").strip()] if p),
                    category=cat_name,
                    target_account_key=tid_s,
                    target_account_name=tgt_name,
                    account_name=acct_name,
                    raw_ref=str(bid),
                    extra=extra,
                )
            )
        # Prefer live cloud asset balances (local sqlite user_asset.money can lag behind cloud)
        balances, err = self._fetch_cloud_balances()
        warnings: list[str] = []
        if not balances:
            now = datetime.now()
            today = now.date()
            if err:
                warnings.append(f"云端实时余额拉取失败，回退至本地缓存余额: {err}")
            for aid, _name, money, credit_raw in asset_rows:
                credit = _parse_json(credit_raw)
                limit_val = _to_decimal(credit.get("limit")) if credit.get("limit") else None
                balances.append(
                    BalanceSnapshot(
                        adapter=self.name,
                        account_key=str(aid),
                        as_of_date=today,
                        as_of_time=now,
                        balance=_to_decimal(money),
                        credit_limit=limit_val,
                        source_detail="qianji_sqlite_cached",
                        raw_ref=f"sqlite_asset:{aid}",
                    )
                )

        return AdapterSyncOutput(
            adapter=self.name,
            transactions=txs,
            balances=balances,
            notes=f"local sqlite: {db_path}, balances={len(balances)} ({balances[0].source_detail if balances else 'none'})",
            warnings=warnings,
        )

    def _sync_cli(self) -> AdapterSyncOutput:
        cli_path = self._resolve_cli_path()
        if not cli_path or not cli_path.exists():
            raise FileNotFoundError(f"qianji CLI not found: {cli_path}")

        assets_raw = json.loads(
            subprocess.run([str(cli_path), "assets", "--all", "--json"], capture_output=True, text=True, check=True).stdout
        )
        assets = {str(a.get("id", "")): (a.get("name") or "") for a in assets_raw}

        bills_resp = json.loads(
            subprocess.run(
                [str(cli_path), "bills", "--limit", "0", "--cache", "--json"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout
        )
        raw_list = bills_resp.get("list", []) if isinstance(bills_resp, dict) else bills_resp
        txs: list[NormalizedTx] = []
        for item in raw_list:
            bt = int(item.get("type") or 0)
            bid = str(item.get("id", ""))
            aid_s = str(item["assetid"]) if item.get("assetid") is not None else None
            fid_s = str(item["fromid"]) if item.get("fromid") is not None else None
            tid_raw = item.get("targetid")
            tid_s = str(tid_raw) if tid_raw not in (None, -1, "-1") else None
            eff_aid = _effective_from_id(bt, aid_s, fid_s)
            acct_name = item.get("fromact") or assets.get(eff_aid, "")
            tgt_name = item.get("targetact") or (assets.get(tid_s, "") if tid_s else "")
            cat_name = item.get("category_name") or ""
            remark = (item.get("remark") or "").strip()
            dt = datetime.fromtimestamp(int(item.get("time") or 0))
            amt = abs(_to_decimal(item.get("money")))
            kind = _kind_from_bill_type(bt)
            signed = amt if kind in ("expense", "transfer_out") else -amt
            extra = _parse_json(item.get("extra"))
            extra["bill_type"] = bt

            txs.append(
                NormalizedTx(
                    uid=f"qianji:{bid}",
                    adapter=self.name,
                    source_detail="cli",
                    account_key=eff_aid,
                    kind=kind,
                    trans_date=dt.date(),
                    post_date=dt.date(),
                    trans_time=dt,
                    amount=amt,
                    signed_amount=signed,
                    merchant=remark,
                    description=" / ".join(p for p in [cat_name, remark] if p),
                    category=cat_name,
                    target_account_key=tid_s,
                    target_account_name=tgt_name,
                    account_name=acct_name,
                    raw_ref=bid,
                    extra=extra,
                )
            )
        now = datetime.now()
        today = now.date()
        balances = [
            BalanceSnapshot(
                adapter=self.name,
                account_key=str(a.get("id", "")),
                as_of_date=today,
                as_of_time=now,
                balance=_to_decimal(a.get("money")),
                credit_limit=_to_decimal((a.get("credit") or {}).get("limit")) if isinstance(a.get("credit"), dict) and a["credit"].get("limit") else None,
                source_detail="qianji_cloud",
                raw_ref=f"cloud_asset:{a.get('id', '')}",
            )
            for a in assets_raw
            if a.get("id")
        ]
        return AdapterSyncOutput(adapter=self.name, transactions=txs, balances=balances, notes=f"qianji cli: {cli_path}")
