from __future__ import annotations

import email
import html
import os
import re
import sqlite3
import subprocess
import time
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from email import policy
from html.parser import HTMLParser
from pathlib import Path
from typing import Optional

from ..models import BalanceSnapshot, NormalizedTx, StatementCycleMeta
from .base import AdapterSyncOutput, BaseAdapter


DEFAULT_MAIL_ROOT = Path.home() / "Library" / "Mail" / "V10"


@dataclass
class _MailRecord:
    rowid: int
    sent_time: str
    sender: str
    subject: str
    emlx_path: Optional[Path] = None


class _LineExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._chunks: list[str] = []
        self._skip = False

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag in ("style", "script"):
            self._skip = True
        elif tag in ("tr", "p", "div", "br", "li", "td", "th"):
            self._chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("style", "script"):
            self._skip = False

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self._chunks.append(data)

    def lines(self) -> list[str]:
        raw = "".join(self._chunks)
        out: list[str] = []
        for line in raw.splitlines():
            cleaned = re.sub(r"[\s\u00a0]+", " ", line).strip()
            if cleaned:
                out.append(cleaned)
        return out


def extract_html_lines(content: str) -> list[str]:
    p = _LineExtractor()
    p.feed(content)
    return p.lines()


def _decode_bytes(payload: bytes, charset: Optional[str]) -> str:
    for cs in (charset, "utf-8", "gb18030", "gbk"):
        if not cs:
            continue
        try:
            return payload.decode(cs)
        except Exception:
            continue
    return payload.decode("utf-8", errors="replace")


def _parse_decimal(text: str) -> Optional[Decimal]:
    cleaned = re.sub(r"[¥￥,\s元人民币CNYUSDHKDJPYEURGBP]", "", text, flags=re.IGNORECASE)
    if not cleaned:
        return None
    try:
        return Decimal(cleaned)
    except InvalidOperation:
        return None


def _resolve_mmdd(mmdd: str, start: date, end: date, allow_older: bool = False) -> date:
    month, day = int(mmdd[:2]), int(mmdd[2:])
    candidates: list[date] = []
    for yr in sorted({start.year - 1, start.year, end.year}):
        try:
            candidates.append(date(yr, month, day))
        except ValueError:
            continue
    for d in candidates:
        if start <= d <= end:
            return d
    if allow_older:
        older = [d for d in candidates if d <= end]
        if older:
            return max(older)
    return min(candidates, key=lambda d: min(abs((d - start).days), abs((d - end).days)))


SECTION_KIND_MAP = {
    "还款": "repay",
    "分期": "installment",
    "退款": "refund",
    "消费": "expense",
    "费用": "expense",
    "取现": "expense",
    "调整": "refund",
}

MMDD_RE = re.compile(r"^\d{4}$")
RMB_RE = re.compile(r"^[¥￥]\s*([+-]?[\d,]+\.\d{2})$")
CARD_TAIL_RE = re.compile(r"^\d{4}$")
ORIG_AMT_RE = re.compile(r"^[+-]?[\d,]+\.\d{2}(?:\([A-Z]{2,3}\))?$")
PERIOD_RE = re.compile(r"(\d{4})/(\d{2})/(\d{2})\s*-\s*(\d{4})/(\d{2})/(\d{2})")
DATE_SLASH_RE = re.compile(r"^(\d{4})/(\d{2})/(\d{2})$")
DAILY_DATE_RE = re.compile(r"(\d{4})/(\d{2})/(\d{2})\s*您的消费明细如下")
TIME_RE = re.compile(r"^(\d{2}):(\d{2}):(\d{2})$")
CUR_AMT_RE = re.compile(r"^([A-Z]{3})\s*([+-]?[\d,]+\.\d{2})$")
DAILY_DESC_RE = re.compile(r"^尾号(\d{4})\s+(\S+)\s+(.+)$")
YKT_HEADER_RE = re.compile(r"您账户(\d{4})于(\d{2})月(\d{2})日(?:(\d{2}):(\d{2}))?(.+)")
BAL_RE = re.compile(r"余额(?:人民币)?([\d,]+\.\d{2})")


def parse_credit_statement_html(
    body: str, email_rowid: int, sent_time: str = ""
) -> Optional[tuple[StatementCycleMeta, list[NormalizedTx]]]:
    lines = extract_html_lines(body)
    if not lines:
        return None

    period_match = None
    for line in lines[:40]:
        m = PERIOD_RE.search(line)
        if m:
            period_match = m
            break
    if not period_match:
        return None

    start_dt = date(int(period_match.group(1)), int(period_match.group(2)), int(period_match.group(3)))
    end_dt = date(int(period_match.group(4)), int(period_match.group(5)), int(period_match.group(6)))
    cycle_name = f"{end_dt.year:04d}-{end_dt.month:02d}"

    due_dt: Optional[date] = None
    new_balance: Optional[Decimal] = None
    for idx, line in enumerate(lines[:30]):
        dm = DATE_SLASH_RE.match(line)
        if dm and idx > 0:
            due_dt = date(int(dm.group(1)), int(dm.group(2)), int(dm.group(3)))
            rmb_before = [_parse_decimal(l) for l in lines[max(0, idx - 4) : idx] if RMB_RE.match(l)]
            if len(rmb_before) >= 2:
                new_balance = rmb_before[-2]
            elif rmb_before:
                new_balance = rmb_before[0]
            break

    txs: list[NormalizedTx] = []
    current_section: Optional[str] = None
    i = 0
    n = len(lines)
    seq = 0
    primary_tail = ""

    while i < n:
        line = lines[i]
        if line in SECTION_KIND_MAP:
            current_section = line
            i += 1
            continue
        if line.startswith("★") or line.startswith("近3个月") or line.startswith("温馨提示"):
            break
        if current_section is None:
            i += 1
            continue

        kind = SECTION_KIND_MAP[current_section]
        if MMDD_RE.match(line):
            has_two_dates = i + 3 < n and MMDD_RE.match(lines[i + 1]) and RMB_RE.match(lines[i + 3])
            has_one_date = i + 2 < n and not MMDD_RE.match(lines[i + 1]) and RMB_RE.match(lines[i + 2])
            if has_two_dates:
                trans_mmdd, post_mmdd, desc = lines[i], lines[i + 1], lines[i + 2]
                amt_m = RMB_RE.match(lines[i + 3])
                signed_amt = Decimal(amt_m.group(1).replace(",", "")) if amt_m else Decimal("0")
                j = i + 4
            elif has_one_date:
                trans_mmdd = post_mmdd = lines[i]
                desc = lines[i + 1]
                amt_m = RMB_RE.match(lines[i + 2])
                signed_amt = Decimal(amt_m.group(1).replace(",", "")) if amt_m else Decimal("0")
                j = i + 3
            else:
                i += 1
                continue

            card_tail = ""
            if j < n and CARD_TAIL_RE.match(lines[j]):
                card_tail = lines[j]
                primary_tail = card_tail
                j += 1

            currency = "CNY"
            orig_amount: Optional[Decimal] = None
            if j < n and re.match(r"^[A-Z]{2}$", lines[j]):
                j += 1
            if j < n and ORIG_AMT_RE.match(lines[j]):
                m_cur = re.search(r"\(([A-Z]{2,3})\)", lines[j])
                if m_cur:
                    currency = m_cur.group(1)
                orig_amount = _parse_decimal(lines[j])
                j += 1

            post_date = _resolve_mmdd(post_mmdd, start_dt, end_dt)
            trans_date = post_date if kind == "installment" else _resolve_mmdd(trans_mmdd, start_dt, end_dt)
            eff_kind = "refund" if (kind == "expense" and signed_amt < 0) else kind

            seq += 1
            tail = card_tail or primary_tail or "0000"
            txs.append(
                NormalizedTx(
                    uid=f"cmb_stmt:{cycle_name}:{email_rowid}:{seq}",
                    adapter="cmb_mail",
                    source_detail="statement",
                    account_key=f"credit_{tail}",
                    kind=eff_kind,
                    trans_date=trans_date,
                    post_date=post_date,
                    trans_time=None,
                    amount=abs(signed_amt),
                    signed_amount=signed_amt,
                    merchant=desc,
                    description=desc,
                    currency=currency,
                    orig_amount=abs(orig_amount) if orig_amount is not None else abs(signed_amt),
                    statement_cycle=cycle_name,
                    account_name=f"招行信用卡({tail})",
                    raw_ref=f"mail:{email_rowid}",
                )
            )
            i = j
            continue
        i += 1

    exp_sum = sum((t.amount for t in txs if t.kind in ("expense", "installment")), Decimal("0.00"))
    ref_sum = sum((t.amount for t in txs if t.kind == "refund"), Decimal("0.00"))
    meta = StatementCycleMeta(
        adapter="cmb_mail",
        account_key=f"credit_{primary_tail or '0000'}",
        cycle_name=cycle_name,
        start_date=start_dt,
        end_date=end_dt,
        due_date=due_dt,
        new_balance=new_balance,
        tx_count=len(txs),
        expense_total=exp_sum,
        refund_total=ref_sum,
        raw_ref=f"mail:{email_rowid}|{sent_time}",
    )
    return meta, txs


def parse_daily_credit_balance(
    body: str,
    email_rowid: int,
    credit_limit: Decimal,
    card_tail: str = "",
    sent_time: str = "",
) -> Optional[BalanceSnapshot]:
    """Extract real available limit from '每日信用管家' header and derive signed credit card debt balance."""
    lines = extract_html_lines(body)
    if not lines:
        return None

    # Auto-detect card tail from transaction lines if not provided
    eff_tail = card_tail
    if not eff_tail:
        for line in lines:
            dm = DAILY_DESC_RE.match(line)
            if dm:
                eff_tail = dm.group(1)
                break
    eff_tail = eff_tail or "0000"

    tx_date: Optional[date] = None
    for line in lines[:20]:
        m = DAILY_DATE_RE.search(line)
        if m:
            tx_date = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            break
    if not tx_date and len(sent_time) >= 10:
        # Fallback: sent the day after transactions
        try:
            tx_date = date.fromisoformat(sent_time[:10])
        except ValueError:
            return None
    if not tx_date:
        return None

    avail: Optional[Decimal] = None
    for idx, line in enumerate(lines[:15]):
        if "可用额度" in line:
            m_inline = re.search(r"可用额度\s*[¥￥]?\s*([\d,]+\.\d{2})", line)
            if m_inline:
                avail = Decimal(m_inline.group(1).replace(",", ""))
                break
            if idx + 1 < len(lines):
                m_next = RMB_RE.match(lines[idx + 1])
                if m_next:
                    avail = Decimal(m_next.group(1).replace(",", ""))
                    break
    if avail is None:
        return None

    as_of_dt: Optional[datetime] = None
    if len(sent_time) >= 19:
        try:
            as_of_dt = datetime.strptime(sent_time[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            pass

    return BalanceSnapshot(
        adapter="cmb_mail",
        account_key=f"credit_{eff_tail}",
        as_of_date=tx_date,
        as_of_time=as_of_dt,
        balance=(avail - credit_limit).quantize(Decimal("0.01")),
        credit_limit=credit_limit.quantize(Decimal("0.01")),
        available_limit=avail.quantize(Decimal("0.01")),
        source_detail="daily_available_limit",
        raw_ref=f"mail:{email_rowid}",
    )


def parse_daily_credit_html(body: str, email_rowid: int) -> list[NormalizedTx]:
    lines = extract_html_lines(body)
    if not lines:
        return []

    tx_date: Optional[date] = None
    start_idx = 0
    for idx, line in enumerate(lines):
        m = DAILY_DATE_RE.search(line)
        if m:
            tx_date = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            start_idx = idx + 1
            break
    if not tx_date:
        return []

    txs: list[NormalizedTx] = []
    i = start_idx
    n = len(lines)
    seq = 0
    while i + 2 < n:
        tm = TIME_RE.match(lines[i])
        am = CUR_AMT_RE.match(lines[i + 1])
        dm = DAILY_DESC_RE.match(lines[i + 2])
        if tm and am and dm:
            hh, mm, ss = int(tm.group(1)), int(tm.group(2)), int(tm.group(3))
            currency = am.group(1)
            amt = Decimal(am.group(2).replace(",", ""))
            card_tail = dm.group(1)
            action = dm.group(2)
            merchant = dm.group(3).strip()
            if "退" in action:
                kind, signed = "refund", -abs(amt)
            elif "还款" in action:
                kind, signed = "repay", -abs(amt)
            else:
                kind, signed = "expense", abs(amt)

            seq += 1
            txs.append(
                NormalizedTx(
                    uid=f"cmb_daily:{tx_date.isoformat()}:{email_rowid}:{seq}",
                    adapter="cmb_mail",
                    source_detail="daily",
                    account_key=f"credit_{card_tail}",
                    kind=kind,
                    trans_date=tx_date,
                    post_date=tx_date,
                    trans_time=datetime(tx_date.year, tx_date.month, tx_date.day, hh, mm, ss),
                    amount=abs(amt),
                    signed_amount=signed,
                    merchant=merchant,
                    description=merchant,
                    currency=currency,
                    orig_amount=abs(amt),
                    account_name=f"招行信用卡({card_tail})",
                    raw_ref=f"mail:{email_rowid}",
                )
            )
            i += 3
        else:
            i += 1
    return txs


def parse_debit_text(body: str, email_rowid: int, sent_time: str = "") -> Optional[NormalizedTx]:
    text = re.sub(r"<[^>]+>", "", body)
    text = html.unescape(text)
    text = re.sub(r"[\s\u00a0]+", " ", text).strip()

    sent_year = int(sent_time[:4]) if len(sent_time) >= 4 else date.today().year
    sent_month = int(sent_time[5:7]) if len(sent_time) >= 7 else date.today().month

    m = YKT_HEADER_RE.search(text)
    if not m:
        m_bonus = re.search(
            r"(.+?)已于(\d{2})月(\d{2})日(?:(\d{2}):(\d{2}))?成功入账至您的招商银行储蓄卡(\d{4})，人民币([\d,]+\.\d{2})元",
            text,
        )
        if not m_bonus:
            return None
        desc_bonus = m_bonus.group(1).strip()
        month, day = int(m_bonus.group(2)), int(m_bonus.group(3))
        hh = int(m_bonus.group(4)) if m_bonus.group(4) else 0
        mm = int(m_bonus.group(5)) if m_bonus.group(5) else 0
        card_tail = m_bonus.group(6)
        amt_bonus = Decimal(m_bonus.group(7).replace(",", ""))
        year = sent_year - 1 if (month == 12 and sent_month == 1) else sent_year
        bal_m = BAL_RE.search(text)
        return NormalizedTx(
            uid=f"cmb_debit:{card_tail}:{email_rowid}",
            adapter="cmb_mail",
            source_detail="debit",
            account_key=f"debit_{card_tail}",
            kind="income",
            trans_date=date(year, month, day),
            post_date=date(year, month, day),
            trans_time=datetime(year, month, day, hh, mm, 0),
            amount=abs(amt_bonus),
            signed_amount=-abs(amt_bonus),
            merchant=desc_bonus,
            description=desc_bonus,
            account_name=f"招行一卡通({card_tail})",
            balance_after=Decimal(bal_m.group(1).replace(",", "")) if bal_m else None,
            raw_ref=f"mail:{email_rowid}",
        )

    card_tail = m.group(1)
    month, day = int(m.group(2)), int(m.group(3))
    hh = int(m.group(4)) if m.group(4) else 0
    mm = int(m.group(5)) if m.group(5) else 0
    rest = m.group(6)
    year = sent_year - 1 if (month == 12 and sent_month == 1) else sent_year
    tx_date = date(year, month, day)
    tx_time = datetime(year, month, day, hh, mm, 0)
    bal_m = BAL_RE.search(rest)
    bal = Decimal(bal_m.group(1).replace(",", "")) if bal_m else None

    kind: str
    amount: Optional[Decimal] = None
    desc: str = rest
    signed = Decimal("0")

    if (r := re.search(r"向尾号为(\d{4})的信用卡还款人民币([\d,]+\.\d{2})元", rest)):
        kind, amount, signed, desc = "repay", Decimal(r.group(2).replace(",", "")), Decimal(r.group(2).replace(",", "")), f"信用卡还款(尾号{r.group(1)})"
    elif (r := re.search(r"在(.+?)快捷支付([\d,]+\.\d{2})元", rest)):
        kind, amount, signed, desc = "expense", Decimal(r.group(2).replace(",", "")), Decimal(r.group(2).replace(",", "")), r.group(1).strip()
    elif (r := re.search(r"在(.+?)退款([\d,]+\.\d{2})元", rest)):
        amt = Decimal(r.group(2).replace(",", ""))
        kind, amount, signed, desc = "refund", amt, -amt, f"退款-{r.group(1).strip()}"
    elif (r := re.search(r"实时转至他行人民币([\d,]+\.\d{2})", rest)):
        amt = Decimal(r.group(1).replace(",", ""))
        payee = re.search(r"收款人([^，。,]+)", rest)
        kind, amount, signed = "transfer_out", amt, amt
        desc = f"转账至他行-{payee.group(1)}" if payee else "转账至他行"
    elif (r := re.search(r"入账([^，,0-9]*)，?人民币([\d,]+\.\d{2})", rest)):
        amt = Decimal(r.group(2).replace(",", ""))
        kind, amount, signed, desc = "income", amt, -amt, f"入账{r.group(1).strip() or ''}"
    elif (r := re.search(r"入账([\d,]+\.\d{2})元", rest)):
        amt = Decimal(r.group(1).replace(",", ""))
        extra = re.search(r"（(.+?)）", rest)
        kind, amount, signed = "income", amt, -amt
        desc = f"入账-{extra.group(1)}" if extra else "入账"
    elif (r := re.search(r"(?:收到本行转入|他行实时转入)人民币([\d,]+\.\d{2})", rest)):
        amt = Decimal(r.group(1).replace(",", ""))
        remark = re.search(r"备注：([^，。]+)", rest)
        payer = re.search(r"付方([^，。,]+)", rest)
        kind, amount, signed = "transfer_in", amt, -amt
        desc = remark.group(1) if remark else (f"转入-{payer.group(1)}" if payer else "银行转入")
    elif (r := re.search(r"收款([\d,]+\.\d{2})元", rest)):
        amt = Decimal(r.group(1).replace(",", ""))
        remark = re.search(r"备注：([^，。]+)", rest)
        kind, amount, signed = "transfer_in", amt, -amt
        desc = remark.group(1) if remark else "收款"
    elif (r := re.search(r"本次购汇人民币减少([\d,]+\.\d{2})", rest)):
        amt = Decimal(r.group(1).replace(",", ""))
        kind, amount, signed, desc = "fx", amt, amt, "自助购汇(人民币减少)"
    elif (r := re.search(r"本次结汇人民币增加([\d,]+\.\d{2})", rest)):
        amt = Decimal(r.group(1).replace(",", ""))
        kind, amount, signed, desc = "fx", amt, -amt, "自助结汇(人民币增加)"
    elif (r := re.search(r"(消费|扣款|支取|转出).*?([\d,]+\.\d{2})元?", rest)):
        amt = Decimal(r.group(2).replace(",", ""))
        kind, amount, signed, desc = "expense", amt, amt, rest[:60]
    else:
        return None

    return NormalizedTx(
        uid=f"cmb_debit:{card_tail}:{email_rowid}",
        adapter="cmb_mail",
        source_detail="debit",
        account_key=f"debit_{card_tail}",
        kind=kind,
        trans_date=tx_date,
        post_date=tx_date,
        trans_time=tx_time,
        amount=abs(amount),
        signed_amount=signed,
        merchant=desc,
        description=desc,
        account_name=f"招行一卡通({card_tail})",
        balance_after=bal,
        raw_ref=f"mail:{email_rowid}",
    )


class CmbMailAdapter(BaseAdapter):
    """Read-only Apple Mail adapter for China Merchants Bank statements, daily alerts, and debit notifications."""

    name = "cmb_mail"
    default_cadence = "daily"

    def _build_emlx_index(self, mail_root: Path) -> dict[int, Path]:
        index: dict[int, Path] = {}
        for root, _, files in os.walk(mail_root):
            for fname in files:
                if not fname.endswith(".emlx"):
                    continue
                stem = fname.split(".", 1)[0]
                if not stem.isdigit():
                    continue
                rid = int(stem)
                p = Path(root) / fname
                if rid not in index or not fname.endswith(".partial.emlx"):
                    index[rid] = p
        return index

    def _read_emlx_body(self, path: Optional[Path]) -> str:
        if not path or not path.exists():
            return ""
        with open(path, "rb") as f:
            first = f.readline().strip()
            if not first.isdigit():
                return ""
            raw = f.read(int(first))
        msg = email.message_from_bytes(raw, policy=policy.default)
        html_body = plain_body = ""
        if msg.is_multipart():
            for part in msg.walk():
                ct = part.get_content_type()
                if ct not in ("text/html", "text/plain"):
                    continue
                payload = part.get_payload(decode=True)
                if not payload:
                    continue
                text = _decode_bytes(payload, part.get_content_charset())
                if ct == "text/html" and not html_body:
                    html_body = text
                elif ct == "text/plain" and not plain_body:
                    plain_body = text
        else:
            payload = msg.get_payload(decode=True)
            if payload:
                text = _decode_bytes(payload, msg.get_content_charset())
                if msg.get_content_type() == "text/html":
                    html_body = text
                else:
                    plain_body = text
        return html_body or plain_body

    def _trigger_mail_fetch(self) -> Optional[str]:
        """Best-effort trigger Apple Mail to check for new mail before reading Envelope Index."""
        if not self.config.get("auto_fetch_mail", False):
            return None
        wait_sec = float(self.config.get("fetch_wait_seconds", 5))
        try:
            subprocess.run(
                ["osascript", "-e", 'tell application "Mail" to check for new mail'],
                capture_output=True,
                text=True,
                timeout=15,
            )
            if wait_sec > 0:
                time.sleep(wait_sec)
            return None
        except Exception as e:
            return f"触发 Apple Mail 收信失败（继续读取已有邮件）: {e}"

    def sync(self) -> AdapterSyncOutput:
        fetch_warn = self._trigger_mail_fetch()
        mail_root = Path(self.config.get("mail_root") or DEFAULT_MAIL_ROOT).expanduser()
        envelope_db = mail_root / "MailData" / "Envelope Index"
        if not envelope_db.exists():
            raise FileNotFoundError(f"Apple Mail Envelope Index not found: {envelope_db}")

        conn = sqlite3.connect(f"file:{envelope_db}?mode=ro", uri=True)
        try:
            rows = conn.execute(
                """
                SELECT m.ROWID,
                       datetime(m.date_sent, 'unixepoch', 'localtime') AS sent_time,
                       COALESCE(a.address, '') AS sender,
                       COALESCE(s.subject, '') AS subject
                FROM messages m
                LEFT JOIN addresses a ON m.sender = a.ROWID
                LEFT JOIN subjects s ON m.subject = s.ROWID
                WHERE a.address IN ('ccsvc@message.cmbchina.com', '95555@message.cmbchina.com')
                   OR (a.address LIKE '%cmbchina.com%' AND (
                        s.subject LIKE '%电子账单%'
                        OR s.subject LIKE '%每日信用管家%'
                        OR s.subject LIKE '%一卡通账户变动%'
                   ))
                ORDER BY m.date_sent ASC
                """
            ).fetchall()
        finally:
            conn.close()

        emlx_index = self._build_emlx_index(mail_root)
        cycles_map: dict[str, tuple[StatementCycleMeta, list[NormalizedTx]]] = {}
        daily_txs: list[NormalizedTx] = []
        debit_txs: list[NormalizedTx] = []
        daily_raw_records: list[tuple[int, str, str]] = []
        balances: list[BalanceSnapshot] = []
        credit_limit = Decimal(str(self.config.get("credit_limit", "25000.00")))
        warnings: list[str] = [fetch_warn] if fetch_warn else []

        for rowid, sent_time, sender, subject in rows:
            rid = int(rowid)
            body = self._read_emlx_body(emlx_index.get(rid))
            if not body:
                continue
            if "电子账单" in subject:
                parsed = parse_credit_statement_html(body, rid, sent_time or "")
                if parsed:
                    meta, stxs = parsed
                    # Try extracting credit_limit from statement header
                    hlines = extract_html_lines(body)[:30]
                    for idx, hl in enumerate(hlines):
                        if DATE_SLASH_RE.match(hl) and idx > 0:
                            rmbs = [_parse_decimal(l) for l in hlines[max(0, idx - 4) : idx] if RMB_RE.match(l)]
                            if len(rmbs) >= 3 and rmbs[0] is not None and rmbs[0] > 0:
                                credit_limit = rmbs[0]
                            break
                    prev = cycles_map.get(meta.cycle_name)
                    if prev is None or rid > int(prev[0].raw_ref.split(":")[1].split("|")[0]):
                        cycles_map[meta.cycle_name] = (meta, stxs)
            elif "每日信用管家" in subject:
                daily_txs.extend(parse_daily_credit_html(body, rid))
                daily_raw_records.append((rid, sent_time or "", body))
            elif "一卡通账户变动" in subject or sender.lower() == "95555@message.cmbchina.com":
                dtx = parse_debit_text(body, rid, sent_time or "")
                if dtx:
                    debit_txs.append(dtx)
                    if dtx.balance_after is not None:
                        balances.append(
                            BalanceSnapshot(
                                adapter="cmb_mail",
                                account_key=dtx.account_key,
                                as_of_date=dtx.trans_date,
                                as_of_time=dtx.trans_time,
                                balance=dtx.balance_after,
                                source_detail="debit_notice",
                                raw_ref=dtx.raw_ref,
                            )
                        )
                else:
                    warnings.append(f"未识别的一卡通邮件 ROWID={rid} ({sent_time})")

        cycles = [pair[0] for pair in sorted(cycles_map.values(), key=lambda x: x[0].end_date)]
        stmt_txs: list[NormalizedTx] = []
        for _, stxs in sorted(cycles_map.values(), key=lambda x: x[0].end_date):
            stmt_txs.extend(stxs)

        # Infer default credit card tail from parsed statements/daily txs for days with 0 txs
        inferred_tail = next(
            (c.account_key.split("_")[-1] for c in reversed(cycles) if c.account_key.startswith("credit_")),
            "",
        )
        for rid, sent_time, body in daily_raw_records:
            snap = parse_daily_credit_balance(
                body, rid, credit_limit=credit_limit, card_tail="", sent_time=sent_time
            )
            if snap:
                if snap.account_key == "credit_0000" and inferred_tail:
                    snap.account_key = f"credit_{inferred_tail}"
                balances.append(snap)

        # Enrich statement timestamps from daily_txs where unambiguous
        daily_lookup: dict[tuple[date, Decimal, str], list[NormalizedTx]] = {}
        for d in daily_txs:
            daily_lookup.setdefault((d.trans_date, d.amount, d.account_key), []).append(d)
        for st in stmt_txs:
            matches = daily_lookup.get((st.trans_date, st.amount, st.account_key))
            if matches and len(matches) == 1 and matches[0].trans_time:
                st.trans_time = matches[0].trans_time

        all_txs = stmt_txs + daily_txs + debit_txs
        notes = f"statements={len(cycles)}, stmt_txs={len(stmt_txs)}, daily_txs={len(daily_txs)}, debit_txs={len(debit_txs)}, balances={len(balances)}"
        return AdapterSyncOutput(
            adapter=self.name,
            transactions=all_txs,
            cycles=cycles,
            balances=balances,
            notes=notes,
            warnings=warnings,
        )
