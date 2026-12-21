from __future__ import annotations

import os
import sqlite3
import subprocess
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from .cmb_mail import DEFAULT_MAIL_ROOT


@dataclass
class MailAlipayZip:
    rowid: int
    sent_time: str
    subject: str
    zip_path: Path
    filename: str


def list_mail_alipay_zips(
    mail_root: Optional[Path] = None,
    trigger_fetch: bool = False,
    wait_seconds: float = 5.0,
) -> list[MailAlipayZip]:
    """Locate Alipay exported ZIP attachments inside Apple Mail V10 (read-only)."""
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
            WHERE a.address = 'service@mail.alipay.com'
               OR s.subject LIKE '%支付宝交易流水%'
            ORDER BY m.date_sent DESC
            """
        ).fetchall()
    finally:
        conn.close()

    if not rows:
        return []

    target_rids = {int(r[0]): (r[1] or "", r[2] or "") for r in rows}
    found: list[MailAlipayZip] = []

    for dirpath, _, files in os.walk(root):
        if "/Attachments/" not in dirpath:
            continue
        parts = Path(dirpath).parts
        try:
            att_idx = parts.index("Attachments")
            rid_str = parts[att_idx + 1]
        except (ValueError, IndexError):
            continue
        if not rid_str.isdigit():
            continue
        rid = int(rid_str)
        if rid not in target_rids:
            continue
        for fname in files:
            if fname.lower().endswith(".zip"):
                sent_time, subj = target_rids[rid]
                found.append(
                    MailAlipayZip(
                        rowid=rid,
                        sent_time=sent_time,
                        subject=subj,
                        zip_path=Path(dirpath) / fname,
                        filename=fname,
                    )
                )

    found.sort(key=lambda x: x.sent_time, reverse=True)
    return found


def extract_alipay_zip_to_inbox(
    zip_path: Path,
    inbox_dir: Path,
    password: Optional[str] = None,
) -> list[Path]:
    """Decrypt an Alipay bill ZIP and write its CSV file(s) into inbox_dir."""
    inbox_dir.mkdir(parents=True, exist_ok=True)
    pwd_bytes = password.encode("utf-8") if password else None
    extracted: list[Path] = []

    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            # Decode CP437/GBK garbled filenames if needed
            raw_name = info.filename
            try:
                fixed_name = raw_name.encode("cp437").decode("gb18030")
            except Exception:
                fixed_name = raw_name
            base_name = Path(fixed_name).name
            if not base_name.lower().endswith(".csv"):
                continue
            data = zf.read(info, pwd=pwd_bytes)
            out_path = inbox_dir / base_name
            out_path.write_bytes(data)
            extracted.append(out_path)

    return extracted
