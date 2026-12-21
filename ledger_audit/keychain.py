from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from typing import Optional


SERVICE_ALIPAY_WEB = "ledger-audit-alipay-web"
SERVICE_ALIPAY_ZIP = "ledger-audit-alipay-zip"


@dataclass
class KeychainEntry:
    service: str
    account: str
    exists: bool


def set_secret(service: str, account: str, secret: str) -> None:
    """Store or update a secret in macOS Login Keychain (encrypted by macOS, never stored in plaintext)."""
    subprocess.run(
        [
            "/usr/bin/security",
            "add-generic-password",
            "-U",
            "-s",
            service,
            "-a",
            account,
            "-w",
            secret,
        ],
        check=True,
        capture_output=True,
        text=True,
    )


def get_account_for_service(service: str) -> Optional[str]:
    """Return the account name stored under a Keychain service, or None if not found."""
    proc = subprocess.run(
        ["/usr/bin/security", "find-generic-password", "-s", service],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return None
    m = re.search(r'"acct"<blob>="([^"]+)"', proc.stdout)
    return m.group(1) if m else None


def get_secret(service: str, account: Optional[str] = None) -> Optional[tuple[str, str]]:
    """Retrieve (account, secret) from macOS Login Keychain. Never prints secrets."""
    acct = account or get_account_for_service(service)
    if not acct:
        return None
    proc = subprocess.run(
        ["/usr/bin/security", "find-generic-password", "-s", service, "-a", acct, "-w"],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return None
    return acct, proc.stdout.rstrip("\r\n")


def delete_secret(service: str, account: Optional[str] = None) -> bool:
    cmd = ["/usr/bin/security", "delete-generic-password", "-s", service]
    if account:
        cmd.extend(["-a", account])
    proc = subprocess.run(cmd, capture_output=True, text=True)
    return proc.returncode == 0


def check_status(services: list[str]) -> list[KeychainEntry]:
    out: list[KeychainEntry] = []
    for svc in services:
        acct = get_account_for_service(svc)
        out.append(KeychainEntry(service=svc, account=acct or "", exists=bool(acct)))
    return out
