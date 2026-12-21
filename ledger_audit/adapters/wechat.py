from __future__ import annotations

import csv
import io
import re
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Optional

from ..models import NormalizedTx
from .base import AdapterSyncOutput, BaseAdapter


def _col_to_idx(col_ref: str) -> int:
    letters = re.match(r"([A-Z]+)", col_ref)
    if not letters:
        return 0
    idx = 0
    for ch in letters.group(1):
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def read_xlsx_rows(xlsx_bytes: bytes) -> list[list[str]]:
    """Zero-dependency pure-stdlib reader for the first worksheet of a .xlsx file."""
    ns = {"main": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    with zipfile.ZipFile(io.BytesIO(xlsx_bytes)) as zf:
        shared: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in root.findall("main:si", ns):
                parts = [t.text or "" for t in si.findall(".//main:t", ns)]
                shared.append("".join(parts))

        sheet_name = "xl/worksheets/sheet1.xml"
        if sheet_name not in zf.namelist():
            sheets = sorted(n for n in zf.namelist() if n.startswith("xl/worksheets/sheet") and n.endswith(".xml"))
            if not sheets:
                return []
            sheet_name = sheets[0]

        sroot = ET.fromstring(zf.read(sheet_name))
        rows: list[list[str]] = []
        for row_el in sroot.findall(".//main:sheetData/main:row", ns):
            cells: dict[int, str] = {}
            max_col = -1
            for c_el in row_el.findall("main:c", ns):
                ref = c_el.attrib.get("r", "")
                cidx = _col_to_idx(ref) if ref else (max_col + 1)
                max_col = max(max_col, cidx)
                ctype = c_el.attrib.get("t", "")
                if ctype == "s":
                    v = c_el.find("main:v", ns)
                    val = shared[int(v.text)] if (v is not None and v.text and int(v.text) < len(shared)) else ""
                elif ctype == "inlineStr":
                    val = "".join(t.text or "" for t in c_el.findall(".//main:t", ns))
                else:
                    v = c_el.find("main:v", ns)
                    val = (v.text or "") if v is not None else ""
                cells[cidx] = val.strip()
            if max_col >= 0:
                rows.append([cells.get(i, "") for i in range(max_col + 1)])
        return rows


def _parse_dt(ts_str: str) -> Optional[datetime]:
    s = ts_str.strip()
    if not s:
        return None
    try:
        return datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        pass
    # Handle Excel serial date numbers (e.g. 46366.992210648146 -> 2026-12-10 23:48:47)
    try:
        serial = float(s)
        if 20000 < serial < 80000:
            return datetime(1899, 12, 30) + timedelta(days=serial)
    except ValueError:
        pass
    return None


def _parse_wechat_dict_rows(dict_rows: list[dict[str, str]], source_name: str, row_offset: int) -> list[NormalizedTx]:
    txs: list[NormalizedTx] = []
    for i, row in enumerate(dict_rows, start=row_offset):
        dt = _parse_dt(row.get("交易时间", ""))
        if not dt:
            continue

        amt_str = row.get("金额(元)", "") or row.get("金额", "")
        try:
            amt = abs(Decimal(amt_str.replace("¥", "").replace("￥", "").replace(",", "").strip()))
        except InvalidOperation:
            continue
        if amt <= Decimal("0.00"):
            continue

        direction = row.get("收/支", "")
        status = row.get("当前状态", "")
        tx_type = row.get("交易类型", "")
        counterparty = row.get("交易对方", "")
        goods = row.get("商品", "").strip('"')
        pay_method = row.get("支付方式", "")
        order_id = row.get("交易单号", "").strip() or f"{source_name}:{i}"

        # Skip pure internal neutral entries (e.g. 零钱充值/提现 neutral duplicates) unless clearly wallet flow
        if direction == "/" and not any(k in tx_type for k in ("退款", "转入", "提现", "充值")):
            continue

        if "退款" in status or "退款" in tx_type:
            kind, signed = "refund", -amt
        elif direction == "支出":
            kind, signed = "expense", amt
        elif direction == "收入":
            kind, signed = "income", -amt
        elif "零钱提现" in tx_type:
            kind, signed = "transfer_out", amt
        elif "零钱充值" in tx_type:
            kind, signed = "transfer_in", -amt
        else:
            kind, signed = "transfer_out", amt

        is_wallet = ("零钱" in pay_method) or (pay_method in ("", "/"))
        acct_key = "wechat_wallet" if is_wallet else "wechat_external"
        desc = " - ".join(p for p in [counterparty, goods] if p and p != "/")
        txs.append(
            NormalizedTx(
                uid=f"wechat:{order_id}",
                adapter="wechat",
                source_detail="xlsx" if source_name.lower().endswith(".xlsx") else "csv",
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
                account_name=pay_method if pay_method not in ("", "/") else "微信钱包",
                raw_ref=f"{source_name}:{i}",
            )
        )
    return txs


def parse_wechat_csv_text(text: str, source_name: str = "wechat.csv") -> list[NormalizedTx]:
    """Parse official WeChat Pay exported CSV bills."""
    lines = text.splitlines()
    header_idx: Optional[int] = None
    for idx, line in enumerate(lines[:40]):
        if "交易时间" in line and "交易类型" in line and "交易对方" in line:
            header_idx = idx
            break
    if header_idx is None:
        return []
    reader = csv.DictReader(io.StringIO("\n".join(lines[header_idx:])))
    dict_rows = [{(k or "").strip(): (v or "").strip() for k, v in r.items()} for r in reader]
    return _parse_wechat_dict_rows(dict_rows, source_name, header_idx + 2)


def parse_wechat_xlsx_bytes(xlsx_bytes: bytes, source_name: str = "wechat.xlsx") -> list[NormalizedTx]:
    """Parse official WeChat Pay exported XLSX bills."""
    rows = read_xlsx_rows(xlsx_bytes)
    header_idx: Optional[int] = None
    for idx, row in enumerate(rows[:40]):
        joined = ",".join(row)
        if "交易时间" in joined and "交易类型" in joined and "交易对方" in joined:
            header_idx = idx
            break
    if header_idx is None:
        return []
    headers = [h.strip() for h in rows[header_idx]]
    dict_rows: list[dict[str, str]] = []
    for r in rows[header_idx + 1 :]:
        d = {headers[i]: (r[i].strip() if i < len(r) else "") for i in range(len(headers)) if headers[i]}
        dict_rows.append(d)
    return _parse_wechat_dict_rows(dict_rows, source_name, header_idx + 2)


class WeChatInboxAdapter(BaseAdapter):
    """Weekly inbox adapter for WeChat Pay exported CSV and XLSX files."""

    name = "wechat"
    default_cadence = "weekly"

    def sync(self) -> AdapterSyncOutput:
        base = Path(self.root_dir) if self.root_dir else Path.cwd()
        inbox = Path(self.config.get("inbox_dir", "inbox/wechat"))
        if not inbox.is_absolute():
            inbox = base / inbox
        inbox.mkdir(parents=True, exist_ok=True)

        tx_by_uid: dict[str, NormalizedTx] = {}
        for fpath in sorted(inbox.glob("*")):
            suf = fpath.suffix.lower()
            if suf == ".csv":
                text = fpath.read_bytes().decode("utf-8-sig", errors="replace")
                for t in parse_wechat_csv_text(text, fpath.name):
                    tx_by_uid[t.uid] = t
            elif suf == ".xlsx":
                for t in parse_wechat_xlsx_bytes(fpath.read_bytes(), fpath.name):
                    tx_by_uid[t.uid] = t

        txs = sorted(tx_by_uid.values(), key=lambda t: (t.trans_date, t.uid))
        return AdapterSyncOutput(adapter=self.name, transactions=txs, notes=f"inbox={inbox}, count={len(txs)}")
