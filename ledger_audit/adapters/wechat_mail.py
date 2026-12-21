from __future__ import annotations

import email
import html
import io
import os
import re
import sqlite3
import subprocess
import time
import urllib.request
import zipfile
from dataclasses import dataclass
from email import policy
from pathlib import Path
from typing import Optional

from .cmb_mail import DEFAULT_MAIL_ROOT


@dataclass
class MailWeChatEntry:
    rowid: int
    sent_time: str
    subject: str
    filename: str
    zip_path: Optional[Path] = None
    download_url: Optional[str] = None


def _extract_download_url_from_emlx(emlx_path: Path) -> Optional[str]:
    with open(emlx_path, "rb") as f:
        first = f.readline().strip()
        if not first.isdigit():
            return None
        raw = f.read(int(first))
    msg = email.message_from_bytes(raw, policy=policy.default)
    for part in msg.walk():
        if part.get_content_type() == "text/html":
            payload = part.get_payload(decode=True)
            if not payload:
                continue
            body = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
            # Match <a ... href="...">点击下载</a> or tenpay/weixin download URL
            m = re.search(r'href=["\'](https?://[^"\']+)["\'][^>]*>[^<]*点击下载', body, flags=re.IGNORECASE)
            if m:
                return html.unescape(m.group(1))
            m2 = re.search(r'href=["\'](https?://[^"\']*(?:tenpay|weixin|wechat|qq\.com)[^"\']*download[^"\']*)["\']', body, flags=re.IGNORECASE)
            if m2:
                return html.unescape(m2.group(1))
    return None


def list_mail_wechat_zips(
    mail_root: Optional[Path] = None,
    trigger_fetch: bool = False,
    wait_seconds: float = 5.0,
) -> list[MailWeChatEntry]:
    """Locate WeChat Pay bill emails (either direct attachments or download links) inside Apple Mail V10."""
    if trigger_fetch:
        try:
            subprocess.run(
                ["osascript", "-e", 'tell application "Mail" to check for new mail'],
                capture_output=True,
                text=True,
                timeout=15,
            )
            if wait_seconds > 0:
                time.sleep(wait_seconds)
        except Exception:
            pass

    root = Path(mail_root).expanduser() if mail_root else DEFAULT_MAIL_ROOT
    env_db = root / "MailData" / "Envelope Index"
    if not env_db.exists():
        raise FileNotFoundError(f"Apple Mail Envelope Index not found: {env_db}")

    conn = sqlite3.connect(f"file:{env_db}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            """
            SELECT m.ROWID,
                   datetime(m.date_sent, 'unixepoch', 'localtime') AS sent_time,
                   COALESCE(s.subject, '') AS subject
            FROM messages m
            LEFT JOIN addresses a ON m.sender = a.ROWID
            LEFT JOIN subjects s ON m.subject = s.ROWID
            WHERE a.address LIKE '%tenpay.com%'
               OR a.address LIKE '%wechat%'
               OR a.address LIKE '%weixin%'
               OR s.subject LIKE '%微信支付%'
            ORDER BY m.date_sent DESC
            """
        ).fetchall()
    finally:
        conn.close()

    if not rows:
        return []

    target_rids = {int(r[0]): (r[1] or "", r[2] or "") for r in rows}
    attachments_by_rid: dict[int, Path] = {}
    emlx_by_rid: dict[int, Path] = {}

    for dirpath, _, files in os.walk(root):
        if "/Attachments/" in dirpath:
            parts = Path(dirpath).parts
            try:
                rid_str = parts[parts.index("Attachments") + 1]
                if rid_str.isdigit() and int(rid_str) in target_rids:
                    for fname in files:
                        if fname.lower().endswith((".zip", ".xlsx", ".csv")):
                            attachments_by_rid[int(rid_str)] = Path(dirpath) / fname
            except (ValueError, IndexError):
                pass
        else:
            for fname in files:
                if fname.endswith(".emlx"):
                    stem = fname.split(".", 1)[0]
                    if stem.isdigit() and int(stem) in target_rids:
                        rid = int(stem)
                        if rid not in emlx_by_rid or not fname.endswith(".partial.emlx"):
                            emlx_by_rid[rid] = Path(dirpath) / fname

    found: list[MailWeChatEntry] = []
    for rid, (sent_time, subj) in target_rids.items():
        if rid in attachments_by_rid:
            ap = attachments_by_rid[rid]
            found.append(MailWeChatEntry(rowid=rid, sent_time=sent_time, subject=subj, filename=ap.name, zip_path=ap))
        elif rid in emlx_by_rid:
            url = _extract_download_url_from_emlx(emlx_by_rid[rid])
            if url:
                found.append(
                    MailWeChatEntry(
                        rowid=rid,
                        sent_time=sent_time,
                        subject=subj,
                        filename=f"{subj}.zip",
                        download_url=url,
                    )
                )

    found.sort(key=lambda x: x.sent_time, reverse=True)
    return found


def extract_wechat_entry_to_inbox(
    entry: MailWeChatEntry,
    inbox_dir: Path,
    password: Optional[str] = None,
) -> list[Path]:
    """Download/decrypt a WeChat Pay bill entry into inbox_dir (.xlsx or .csv)."""
    inbox_dir.mkdir(parents=True, exist_ok=True)
    raw_bytes: bytes
    if entry.zip_path and entry.zip_path.exists():
        if entry.zip_path.suffix.lower() in (".csv", ".xlsx"):
            dest = inbox_dir / entry.zip_path.name
            dest.write_bytes(entry.zip_path.read_bytes())
            return [dest]
        raw_bytes = entry.zip_path.read_bytes()
    elif entry.download_url:
        req = urllib.request.Request(entry.download_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw_bytes = resp.read()
    else:
        raise RuntimeError("微信账单邮件既无本地附件也无有效下载链接")

    pwd_bytes = password.encode("utf-8") if password else None
    extracted: list[Path] = []
    with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            raw_name = info.filename
            try:
                fixed_name = raw_name.encode("cp437").decode("gb18030")
            except Exception:
                fixed_name = raw_name
            base_name = Path(fixed_name).name
            if not base_name.lower().endswith((".csv", ".xlsx")):
                continue
            data = zf.read(info, pwd=pwd_bytes)
            out_path = inbox_dir / base_name
            out_path.write_bytes(data)
            extracted.append(out_path)
    return extracted
