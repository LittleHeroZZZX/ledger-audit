from __future__ import annotations

import csv
import io
import zipfile
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Optional

from ..models import NormalizedTx
from .base import AdapterSyncOutput, BaseAdapter


def _decode_csv(raw: bytes) -> str:
    for enc in ("utf-8-sig", "gb18030", "gbk", "utf-8"):
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return raw.decode("utf-8", errors="replace")


def parse_alipay_csv_text(text: str, source_name: str = "alipay.csv") -> list[NormalizedTx]:
    """Parse standard Alipay exported CSV (supports both old and new Alipay bill headers)."""
    lines = text.splitlines()
    header_idx: Optional[int] = None
    for idx, line in enumerate(lines[:50]):
        if "交易时间" in line and ("金额" in line or "商品说明" in line):
            header_idx = idx
            break
    if header_idx is None:
        return []

    reader = csv.DictReader(io.StringIO("\n".join(lines[header_idx:])))
    raw_rows = [{(k or "").strip(): (v or "").strip() for k, v in r.items()} for r in reader]

    # Collect (date, amount, merchant) of closed orders so paired instant refunds don't create false anomalies
    closed_keys: set[tuple[str, str, str]] = set()
    for row in raw_rows:
        if any(s in row.get("交易状态", "") for s in ("关闭", "已取消")):
            closed_keys.add((row.get("交易时间", "")[:10], row.get("金额", ""), row.get("交易对方", "")))

    txs: list[NormalizedTx] = []
    for row_num, row in enumerate(raw_rows, start=header_idx + 2):
        ts_str = row.get("交易时间", "")
        if not ts_str or not ts_str[0].isdigit():
            continue
        status = row.get("交易状态", "")
        if any(s in status for s in ("关闭", "等待付款", "已取消")):
            continue

        try:
            dt = datetime.strptime(ts_str[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue

        amt_str = row.get("金额", "") or row.get("金额（元）", "")
        try:
            amt = abs(Decimal(amt_str.replace(",", "").replace("¥", "").strip()))
        except InvalidOperation:
            continue
        if amt <= Decimal("0.00"):
            continue

        direction = row.get("收/支", "")
        tx_type = row.get("交易分类", "")
        counterparty = row.get("交易对方", "")
        goods = row.get("商品说明", "") or row.get("商品名称", "")
        pay_method = row.get("收/付款方式", "")
        order_id = row.get("交易订单号", "") or f"{source_name}:{row_num}"

        # Skip internal Alipay<->Yu'eBao auto-sweeps and daily ¥0.05 Yu'eBao interest payouts
        if direction == "不计收支":
            if any(k in goods for k in ("余额宝-自动转入", "转账收款到余额宝", "收益发放")):
                continue
            # Skip refund row whose original order was closed/cancelled immediately
            if "退款" in status and (ts_str[:10], amt_str, counterparty) in closed_keys:
                continue

        if "退款" in status or "退款" in goods:
            kind, signed = "refund", -amt
        elif direction == "支出":
            kind, signed = "expense", amt
        elif direction == "收入":
            kind, signed = "income", -amt
        else:
            kind, signed = "transfer_out", amt

        acct_key = "alipay_yeb" if ("余额宝" in pay_method or "账户余额" in pay_method) else "alipay_external"
        desc = " - ".join(p for p in [counterparty, goods] if p)
        txs.append(
            NormalizedTx(
                uid=f"alipay:{order_id}",
                adapter="alipay",
                source_detail="csv",
                account_key=acct_key,
                kind=kind,
                trans_date=dt.date(),
                post_date=dt.date(),
                trans_time=dt,
                amount=amt,
                signed_amount=signed,
                merchant=counterparty,
                description=desc,
                pay_method=pay_method,
                category=tx_type,
                account_name=pay_method or "支付宝",
                raw_ref=f"{source_name}:{row_num}",
            )
        )
    return txs


class AlipayInboxAdapter(BaseAdapter):
    """Weekly inbox adapter for Alipay exported CSV/ZIP files (also enriches bank merchant names)."""

    name = "alipay"
    default_cadence = "weekly"

    def sync(self) -> AdapterSyncOutput:
        base = Path(self.root_dir) if self.root_dir else Path.cwd()
        inbox = Path(self.config.get("inbox_dir", "inbox/alipay"))
        if not inbox.is_absolute():
            inbox = base / inbox
        inbox.mkdir(parents=True, exist_ok=True)

        tx_by_uid: dict[str, NormalizedTx] = {}
        warnings: list[str] = []
        zip_pw = self.config.get("zip_password")

        for fpath in sorted(inbox.glob("*")):
            if fpath.suffix.lower() == ".csv":
                text = _decode_csv(fpath.read_bytes())
                for t in parse_alipay_csv_text(text, fpath.name):
                    tx_by_uid[t.uid] = t
            elif fpath.suffix.lower() == ".zip":
                try:
                    with zipfile.ZipFile(fpath) as zf:
                        for info in zf.infolist():
                            if info.filename.lower().endswith(".csv"):
                                raw = zf.read(info, pwd=zip_pw.encode("utf-8") if zip_pw else None)
                                text = _decode_csv(raw)
                                for t in parse_alipay_csv_text(text, f"{fpath.name}!{info.filename}"):
                                    tx_by_uid[t.uid] = t
                except RuntimeError as e:
                    warnings.append(f"支付宝加密 ZIP 需要密码或解压后放入 inbox/alipay/: {fpath.name} ({e})")

        txs = sorted(tx_by_uid.values(), key=lambda t: (t.trans_date, t.uid))
        return AdapterSyncOutput(
            adapter=self.name,
            transactions=txs,
            notes=f"inbox={inbox}, count={len(txs)}",
            warnings=warnings,
        )
