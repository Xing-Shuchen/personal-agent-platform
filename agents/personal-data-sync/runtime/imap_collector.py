"""Incremental multi-mailbox IMAP collector for Personal Data Full Sync (SPEC v0.11).

Supports Gmail, QQ Mail, NetEase 163/126 (with RFC 2971 ID handshake),
Tencent Exmail, iCloud, and generic IMAP-over-SSL servers using stdlib `imaplib`.

Security invariants:
- Never hardcode credentials or store app passwords in tracked files.
- Prefer `password_env` or `password_cmd` (e.g., `secret-tool`); inline `password`
  is only accepted when the config file has strict `0600` permissions.
- Every fetched `.eml` is stored at `0600` with an account and folder identity.
- CSV bill attachments are safely extracted into `bronze/inbox_drop/finance/`
  after L5 scanning; certificate/key attachments (`.pfx`, `.p12`, `.pem`, `.key`)
  are never extracted and trigger quarantine during Maildir ingest.
"""

from __future__ import annotations

import email
import email.parser
import email.policy
import hashlib
import imaplib
import json
import os
import re
import shlex
import sqlite3
import ssl
import stat
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import yaml

try:
    from . import db
    from .schema import compute_dedup_key
    from .security import SecretScanner
except ImportError:  # pragma: no cover
    import db  # type: ignore[no-redef]
    from schema import compute_dedup_key  # type: ignore[no-redef]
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


def _save_part(path: Path, data: bytes) -> bool:
    """Only publish complete objects. An interrupted run may already have written one."""
    if path.is_symlink():
        raise OSError("unexpected IMAP target")
    fd, staged = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        try:
            os.link(staged, path)
        except FileExistsError:
            if path.is_symlink() or path.read_bytes() != data:
                raise OSError("conflicting IMAP file at " + path.name)
            return False
        return True
    finally:
        Path(staged).unlink(missing_ok=True)


def _maybe_extract_csv_attachments(
    raw_bytes: bytes,
    *,
    message_key: str,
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
        out_path = out_dir / f"{message_key}_{idx}_{safe_stem}.csv"
        if _save_part(out_path, text.encode()):
            extracted += 1
    return extracted


def _folder_source(account: str, folder: str) -> str:
    # Keep conventional cursor keys compatible while escaping delimiter collisions.
    return "imap:" + account.replace("%", "%25").replace(":", "%3A") + ":" + folder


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
    source_id = _folder_source(account["name"], folder)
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
    if not uidvalidity.isdigit() or int(uidvalidity) <= 0:
        raise RuntimeError(f"IMAP SELECT {folder!r} did not identify UIDVALIDITY")
    # The old flat store could mistake another folder's file for this UID.
    # Replay the configured lookback once, in the usual bounded batches.
    if saved_cursor.get("layout") != 2 or saved_cursor.get("uidvalidity") != uidvalidity:
        saved_cursor = {}
    last_uid = int(saved_cursor.get("last_uid", 0))
    retry_uid = saved_cursor.get("retry_uid")

    if last_uid > 0 or retry_uid:
        start_uid = last_uid + 1 if last_uid else int(retry_uid)
        search_status, search_data = client.uid("SEARCH", None, f"UID {start_uid}:*")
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

    # Hash the original pair, not a lossy filename slug. The stem also serves
    # as the native ID for mail with no Message-ID.
    folder_id = hashlib.sha256(json.dumps([account["name"], folder]).encode()).hexdigest()[:24]
    account_label = re.sub(r"[^A-Za-z0-9_-]+", "_", account["name"])[:48] or "account"
    acct_dir = layout.maildir / account_label
    acct_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(acct_dir, 0o700)
    except OSError:
        pass

    fetched = 0
    skipped_existing = 0
    extracted_csvs = 0
    highest_uid = last_uid
    failed_uid = None
    error = None
    ignored_purged = 0

    for uid in target_uids:
        message_key = f"imap_{folder_id}_{uidvalidity}_{uid}"
        try:
            fetch_status, fetch_data = client.uid("FETCH", str(uid), "(RFC822)")
            raw = next((bytes(part[1]) for part in fetch_data or []
                        if isinstance(part, tuple) and len(part) >= 2
                        and isinstance(part[1], (bytes, bytearray)) and part[1]), None)
            if fetch_status != "OK" or not raw:
                raise RuntimeError(f"IMAP FETCH did not return a message for UID {uid}")
            header = email.parser.BytesHeaderParser(policy=email.policy.default).parsebytes(raw)
            native_id = str(header.get("Message-ID") or message_key).strip("<> ")
            if db.is_tombstoned_dedup_key(
                layout.tombstones_db, compute_dedup_key("mbsync_imap", native_id=native_id)
            ):
                ignored_purged += 1
            else:
                if _save_part(acct_dir / f"{message_key}.eml", raw):
                    fetched += 1
                else:
                    skipped_existing += 1
                if account.get("extract_csv_bills", True):
                    extracted_csvs += _maybe_extract_csv_attachments(
                        raw, message_key=message_key, layout=layout, scanner=scanner,
                    )
            highest_uid = uid
        except (OSError, RuntimeError, imaplib.IMAP4.error) as exc:
            # An empty FETCH may be transient. Only a later SEARCH can confirm
            # an expunge. Never acknowledge a later message across this gap.
            failed_uid, error = uid, str(exc)[:300]
            break

    new_cursor = json.dumps({"layout": 2, "uidvalidity": uidvalidity, "last_uid": highest_uid,
                             "retry_uid": failed_uid})
    if failed_uid is None:
        db.record_sync_success(conn, source_id, "email", cursor_value=new_cursor, advanced=fetched > 0)
    else:
        with conn:
            conn.execute(
                "INSERT INTO sync_cursors(source_id,domain,cursor_value,last_error,last_attempt_at) "
                "VALUES (?, 'email', ?, ?, ?) ON CONFLICT(source_id) DO UPDATE SET "
                "cursor_value=excluded.cursor_value,last_error=excluded.last_error,last_attempt_at=excluded.last_attempt_at",
                (source_id, new_cursor, error, datetime.now(timezone.utc).isoformat(timespec="seconds")),
            )

    return {
        "folder": folder,
        "status": "error" if failed_uid is not None else "ok",
        "failed_uid": failed_uid,
        "error": error,
        "ignored_purged": ignored_purged,
        "uidvalidity": uidvalidity,
        "last_uid": highest_uid,
        "fetched": fetched,
        "skipped_existing": skipped_existing,
        "extracted_csvs": extracted_csvs,
        "more_pending": truncated or failed_uid is not None,
    }


def _combined_status(parts: list[dict[str, Any]]) -> str:
    states = {part["status"] for part in parts}
    if not states:
        return "unconfigured"
    if states <= {"ok", "dry_run"}:
        return "ok"
    if states == {"skipped_backoff"}:
        return "skipped_backoff"
    return "partial" if states.intersection({"partial", "ok", "dry_run"}) else "error"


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
                try:
                    f_res = _sync_single_folder(
                        client, account=account, folder=str(folder), layout=layout,
                        conn=conn, scanner=scanner, dry_run=dry_run,
                    )
                except Exception as exc:
                    f_res = {"folder": folder, "status": "error", "error": str(exc)[:300]}
                if f_res["status"] == "error" and not dry_run:
                    db.record_sync_failure(conn, _folder_source(account["name"], str(folder)), "email", f_res["error"])
                acct_res["folders"].append(f_res)
                total_fetched += int(f_res.get("fetched", 0))
                total_extracted_csvs += int(f_res.get("extracted_csvs", 0))
            acct_res["status"] = _combined_status(acct_res["folders"])
        except Exception as exc:
            acct_res["status"] = "error"
            acct_res["error"] = str(exc)[:300]
            if not dry_run:
                for folder in account["folders"]:
                    db.record_sync_failure(conn, _folder_source(account["name"], str(folder)), "email", str(exc))
        finally:
            if client is not None:
                try:
                    client.logout()
                except Exception:
                    pass
        results.append(acct_res)

    return {
        "status": _combined_status(results),
        "config_path": str(cfg_path),
        "accounts": results,
        "total_fetched": total_fetched,
        "total_extracted_csvs": total_extracted_csvs,
    }
