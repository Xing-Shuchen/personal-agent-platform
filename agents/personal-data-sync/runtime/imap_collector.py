"""Incremental multi-mailbox IMAP collector for Personal Data Full Sync (SPEC v0.11).

Supports Gmail, QQ Mail, NetEase 163/126 (with RFC 2971 ID handshake),
Tencent Exmail, iCloud, and generic IMAP-over-SSL servers using stdlib `imaplib`.

Security invariants:
- Never hardcode credentials or store app passwords in tracked files.
- Prefer `password_env` or `password_cmd` (e.g., `secret-tool`); inline `password`
  is only accepted when the config file has strict `0600` permissions.
- Every fetched `.eml` is stored at `0600` under `bronze/maildir/<account>/`.
- CSV bill attachments are safely extracted into `bronze/inbox_drop/finance/`
  after L5 scanning; certificate/key attachments (`.pfx`, `.p12`, `.pem`, `.key`)
  are never extracted and trigger quarantine during Maildir ingest.
"""

from __future__ import annotations

import email
import email.policy
import imaplib
import json
import os
import re
import shlex
import sqlite3
import ssl
import stat
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import yaml

try:
    from . import db
    from .security import SecretScanner
except ImportError:  # pragma: no cover
    import db  # type: ignore[no-redef]
    from security import SecretScanner  # type: ignore[no-redef]


PROVIDER_PRESETS: dict[str, dict[str, Any]] = {
    "gmail": {"host": "imap.gmail.com", "port": 993, "ssl": True, "send_imap_id": False},
    "qq": {"host": "imap.qq.com", "port": 993, "ssl": True, "send_imap_id": False},
    "netease_163": {"host": "imap.163.com", "port": 993, "ssl": True, "send_imap_id": True},
    "netease_126": {"host": "imap.126.com", "port": 993, "ssl": True, "send_imap_id": True},
    "exmail": {"host": "imap.exmail.qq.com", "port": 993, "ssl": True, "send_imap_id": False},
    "icloud": {"host": "imap.mail.me.com", "port": 993, "ssl": True, "send_imap_id": False},
}

_FORBIDDEN_ATTACHMENT_EXTS = frozenset({".pfx", ".p12", ".key", ".pem", ".p8", ".jks"})
_BILL_CSV_HINT_RE = re.compile(
    r"(bill|statement|账单|流水|明细|alipay|支付宝|wechat|微信|bank|credit|card)",
    re.IGNORECASE,
)

# Register RFC 2971 ID command on imaplib so NetEase 163/126 accepts logins.
if "ID" not in imaplib.Commands:
    imaplib.Commands["ID"] = ("NONAUTH", "AUTH", "SELECTED")


def default_imap_config_path(layout: db.PDSLayout) -> Path:
    env_path = os.environ.get("PDS_IMAP_CONFIG", "").strip()
    if env_path:
        return Path(env_path).expanduser()
    return layout.config_dir / "imap_accounts.yaml"


def _resolve_password(account: dict[str, Any], config_path: Path) -> str:
    env_key = str(account.get("password_env") or "").strip()
    if env_key:
        val = os.environ.get(env_key, "")
        if val:
            return val
        raise RuntimeError(f"Environment variable {env_key} is not set for IMAP account '{account.get('name')}'")

    cmd = str(account.get("password_cmd") or "").strip()
    if cmd:
        env = dict(os.environ)
        if "DBUS_SESSION_BUS_ADDRESS" not in env and hasattr(os, "getuid"):
            bus_path = Path(f"/run/user/{os.getuid()}/bus")
            if bus_path.exists():
                env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus_path}"
        proc = subprocess.run(
            shlex.split(cmd),
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
            check=True,
        )
        pw = proc.stdout.strip()
        if not pw:
            raise RuntimeError(f"password_cmd returned empty output for IMAP account '{account.get('name')}'")
        return pw

    inline = str(account.get("password") or "").strip()
    if inline:
        try:
            mode = stat.S_IMODE(config_path.stat().st_mode)
            if mode & 0o077:
                raise PermissionError(
                    f"Refusing inline password in {config_path} with insecure mode {oct(mode)}; "
                    f"run `chmod 600 {config_path}` or use `password_env` / `password_cmd`."
                )
        except FileNotFoundError:
            pass
        return inline

    raise RuntimeError(
        f"No credential source configured for IMAP account '{account.get('name')}'; "
        "set password_env, password_cmd, or chmod-600 password."
    )


def load_imap_accounts(config_path: Path) -> list[dict[str, Any]]:
    if not config_path.is_file():
        return []
    doc = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    accounts = doc.get("accounts") or []
    result: list[dict[str, Any]] = []
    for raw in accounts:
        if not isinstance(raw, dict):
            continue
        if raw.get("enabled", True) is False:
            continue
        provider = str(raw.get("provider") or "custom").strip().lower()
        preset = PROVIDER_PRESETS.get(provider, {})
        item = {
            "name": str(raw.get("name") or provider).strip(),
            "provider": provider,
            "host": str(raw.get("host") or preset.get("host") or "").strip(),
            "port": int(raw.get("port") or preset.get("port") or 993),
            "ssl": bool(raw.get("ssl", preset.get("ssl", True))),
            "send_imap_id": bool(raw.get("send_imap_id", preset.get("send_imap_id", False))),
            "username": str(raw.get("username") or "").strip(),
            "password_env": raw.get("password_env"),
            "password_cmd": raw.get("password_cmd"),
            "password": raw.get("password"),
            "folders": list(raw.get("folders") or ["INBOX"]),
            "initial_lookback_days": int(raw.get("initial_lookback_days", 30)),
            "max_messages_per_run": int(raw.get("max_messages_per_run", 200)),
            "extract_csv_bills": bool(raw.get("extract_csv_bills", True)),
            "timeout_seconds": int(raw.get("timeout_seconds", 30)),
        }
        if not item["host"] or not item["username"]:
            continue
        result.append(item)
    return result


def _default_imap_factory(host: str, port: int, use_ssl: bool, timeout: int) -> Any:
    if use_ssl:
        ctx = ssl.create_default_context()
        return imaplib.IMAP4_SSL(host, port, ssl_context=ctx, timeout=timeout)
    return imaplib.IMAP4(host, port, timeout=timeout)


def _send_rfc2971_id(client: Any) -> None:
    """Send IMAP ID required by NetEase 163/126 servers before SELECT."""
    args = '("name" "personal-data-sync" "version" "0.11" "vendor" "pap")'
    try:
        client._simple_command("ID", args)
    except Exception:
        # Best-effort; some non-NetEase servers or mocks may not implement _simple_command("ID").
        pass


def _extract_uidvalidity(client: Any, select_data: Any) -> str:
    try:
        resp_type, resp_vals = client.response("UIDVALIDITY")
        if resp_vals and resp_vals[0]:
            val = resp_vals[0]
            return val.decode("ascii", errors="ignore") if isinstance(val, bytes) else str(val)
    except Exception:
        pass
    if isinstance(select_data, (list, tuple)):
        for item in select_data:
            text = item.decode("ascii", errors="ignore") if isinstance(item, bytes) else str(item)
            m = re.search(r"UIDVALIDITY\s+(\d+)", text, re.IGNORECASE)
            if m:
                return m.group(1)
    return "0"


def _parse_uid_list(search_data: list[Any]) -> list[int]:
    if not search_data or not search_data[0]:
        return []
    raw = search_data[0]
    text = raw.decode("ascii", errors="ignore") if isinstance(raw, bytes) else str(raw)
    uids: list[int] = []
    for tok in text.split():
        if tok.isdigit():
            uids.append(int(tok))
    return sorted(set(uids))


def _maybe_extract_csv_attachments(
    raw_bytes: bytes,
    *,
    account_name: str,
    uid: int,
    layout: db.PDSLayout,
    scanner: SecretScanner,
) -> int:
    """Extract safe CSV bill attachments into `bronze/inbox_drop/finance/`."""
    extracted = 0
    try:
        msg = email.message_from_bytes(raw_bytes, policy=email.policy.default)
    except Exception:
        return 0

    subject = str(msg.get("Subject") or "")
    for idx, part in enumerate(msg.walk()):
        fname = part.get_filename()
        if not fname:
            continue
        ext = Path(fname).suffix.lower()
        if ext in _FORBIDDEN_ATTACHMENT_EXTS:
            return 0
        if ext != ".csv":
            continue
        if not (_BILL_CSV_HINT_RE.search(fname) or _BILL_CSV_HINT_RE.search(subject)):
            continue
        payload = part.get_payload(decode=True)
        if not payload:
            continue
        text = payload.decode("utf-8-sig", errors="replace")
        scan = scanner.scan_text(text, filename=fname)
        if scan.blocked:
            continue
        safe_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(fname).stem)[:48] or "bill"
        out_dir = layout.inbox_drop_dir / "finance"
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / f"imap_{account_name}_{uid}_{idx}_{safe_stem}.csv"
        if not out_path.exists():
            out_path.write_text(text, encoding="utf-8")
            try:
                os.chmod(out_path, 0o600)
            except OSError:
                pass
            extracted += 1
    return extracted


def _sync_single_folder(
    client: Any,
    *,
    account: dict[str, Any],
    folder: str,
    layout: db.PDSLayout,
    conn: sqlite3.Connection,
    scanner: SecretScanner,
    dry_run: bool = False,
) -> dict[str, Any]:
    source_id = f"imap:{account['name']}:{folder}"
    cursor_row = db.get_sync_cursor(conn, source_id)
    if db.is_in_backoff(cursor_row):
        return {
            "folder": folder,
            "status": "skipped_backoff",
            "backoff_until": cursor_row.get("backoff_until") if cursor_row else None,
        }

    saved_cursor: dict[str, Any] = {}
    if cursor_row and cursor_row.get("cursor_value"):
        try:
            saved_cursor = json.loads(str(cursor_row["cursor_value"]))
        except json.JSONDecodeError:
            saved_cursor = {}

    status, select_data = client.select(folder, readonly=True)
    if status != "OK":
        raise RuntimeError(f"IMAP SELECT {folder!r} failed: {status} {select_data}")

    uidvalidity = _extract_uidvalidity(client, select_data)
    last_uid = int(saved_cursor.get("last_uid", 0)) if saved_cursor.get("uidvalidity") == uidvalidity else 0

    if last_uid > 0:
        search_status, search_data = client.uid("SEARCH", None, f"UID {last_uid + 1}:*")
    else:
        since_dt = datetime.now(timezone.utc) - timedelta(days=int(account["initial_lookback_days"]))
        since_str = since_dt.strftime("%d-%b-%Y")
        search_status, search_data = client.uid("SEARCH", None, f"SINCE {since_str}")

    if search_status != "OK":
        raise RuntimeError(f"IMAP UID SEARCH failed in {folder!r}: {search_status}")

    uids = [u for u in _parse_uid_list(search_data) if u > last_uid]
    max_per_run = max(1, int(account["max_messages_per_run"]))
    truncated = len(uids) > max_per_run
    target_uids = uids[:max_per_run]

    if dry_run:
        return {
            "folder": folder,
            "status": "dry_run",
            "uidvalidity": uidvalidity,
            "last_uid": last_uid,
            "pending_count": len(uids),
            "would_fetch": len(target_uids),
        }

    acct_dir = layout.maildir / re.sub(r"[^A-Za-z0-9._-]+", "_", account["name"])
    acct_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(acct_dir, 0o700)
    except OSError:
        pass

    fetched = 0
    skipped_existing = 0
    extracted_csvs = 0
    highest_uid = last_uid

    for uid in target_uids:
        eml_path = acct_dir / f"{uidvalidity}_{uid}.eml"
        if eml_path.exists():
            skipped_existing += 1
            highest_uid = max(highest_uid, uid)
            continue

        fetch_status, fetch_data = client.uid("FETCH", str(uid), "(RFC822)")
        if fetch_status != "OK" or not fetch_data:
            continue

        raw_bytes: bytes | None = None
        for item in fetch_data:
            if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], (bytes, bytearray)):
                raw_bytes = bytes(item[1])
                break
        if not raw_bytes:
            continue

        eml_path.write_bytes(raw_bytes)
        try:
            os.chmod(eml_path, 0o600)
        except OSError:
            pass
        fetched += 1
        highest_uid = max(highest_uid, uid)

        if account.get("extract_csv_bills", True):
            extracted_csvs += _maybe_extract_csv_attachments(
                raw_bytes,
                account_name=account["name"],
                uid=uid,
                layout=layout,
                scanner=scanner,
            )

    new_cursor = json.dumps({"uidvalidity": uidvalidity, "last_uid": highest_uid}, ensure_ascii=False)
    db.record_sync_success(conn, source_id, "email", cursor_value=new_cursor)

    return {
        "folder": folder,
        "status": "ok",
        "uidvalidity": uidvalidity,
        "last_uid": highest_uid,
        "fetched": fetched,
        "skipped_existing": skipped_existing,
        "extracted_csvs": extracted_csvs,
        "more_pending": truncated,
    }


def sync_imap_accounts(
    layout: db.PDSLayout,
    conn: sqlite3.Connection,
    scanner: SecretScanner,
    *,
    config_path: Path | None = None,
    account_filter: str | None = None,
    dry_run: bool = False,
    imap_factory: Callable[[str, int, bool, int], Any] = _default_imap_factory,
) -> dict[str, Any]:
    """Pull incremental `.eml` files from all enabled IMAP accounts into `bronze/maildir/`."""
    cfg_path = config_path or default_imap_config_path(layout)
    if not cfg_path.is_file():
        return {
            "status": "unconfigured",
            "config_path": str(cfg_path),
            "accounts": [],
            "total_fetched": 0,
            "total_extracted_csvs": 0,
        }

    accounts = load_imap_accounts(cfg_path)
    if account_filter:
        accounts = [a for a in accounts if a["name"] == account_filter]

    results: list[dict[str, Any]] = []
    total_fetched = 0
    total_extracted_csvs = 0

    for account in accounts:
        acct_res: dict[str, Any] = {
            "account": account["name"],
            "provider": account["provider"],
            "host": account["host"],
            "folders": [],
        }
        client = None
        try:
            password = _resolve_password(account, cfg_path)
            if account["provider"] == "gmail":
                password = password.replace(" ", "")
            client = imap_factory(
                account["host"],
                int(account["port"]),
                bool(account["ssl"]),
                int(account["timeout_seconds"]),
            )
            client.login(account["username"], password)
            if account.get("send_imap_id"):
                _send_rfc2971_id(client)

            for folder in account["folders"]:
                f_res = _sync_single_folder(
                    client,
                    account=account,
                    folder=str(folder),
                    layout=layout,
                    conn=conn,
                    scanner=scanner,
                    dry_run=dry_run,
                )
                acct_res["folders"].append(f_res)
                total_fetched += int(f_res.get("fetched", 0))
                total_extracted_csvs += int(f_res.get("extracted_csvs", 0))
            acct_res["status"] = "ok"
        except Exception as exc:
            acct_res["status"] = "error"
            acct_res["error"] = str(exc)[:300]
            for folder in account["folders"]:
                db.record_sync_failure(conn, f"imap:{account['name']}:{folder}", "email", str(exc))
        finally:
            if client is not None:
                try:
                    client.logout()
                except Exception:
                    pass
        results.append(acct_res)

    return {
        "status": "ok",
        "config_path": str(cfg_path),
        "accounts": results,
        "total_fetched": total_fetched,
        "total_extracted_csvs": total_extracted_csvs,
    }
