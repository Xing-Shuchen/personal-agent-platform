"""Read-only incremental WeChat Pay bridge ingestor for Personal Data Full Sync.

Reads the local JSONL archive produced by `wechat-archivist`
(configured via `PAP_WECHAT_ARCHIVE` or defaulting to
`<PAP_ROOT>/var/wechat-archivist/messages.jsonl`) using byte-offset + inode
checkpointing in `sync_cursors`.

Supports both:
1. WeChat Pay Official Account service notifications (`gh_3dfda90e39d6` or
   standard payment voucher templates: 付款金额/收款金额/扣费金额/商户/支付方式).
2. WeChat personal/group transfer cards (`<wcpayinfo>` XML with `<feedesc>`,
   `<paysubtype>`, `<transcationid>`, `<transferid>`, `<begintransfertime>`),
   deduplicating initiate + receive events by `transferid`/`transcationid`.

Handles both plain UTF-8 text and WCDB 4.x zstd-compressed base64 payloads
(`0x28 0xB5 0x2F 0xFD`) via stdlib `compression.zstd` (Python 3.14+),
`zstandard`, or `/usr/bin/zstd -dc` fallback.
"""

from __future__ import annotations

import base64
import html
import json
import os
import re
import shutil
import sqlite3
import subprocess
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

try:
    from . import db
    from .schema import build_record, normalize_merchant, parse_decimal_to_minor
    from .security import AnchorVault, SecretScanner
except ImportError:  # pragma: no cover
    import db  # type: ignore[no-redef]
    from schema import build_record, normalize_merchant, parse_decimal_to_minor  # type: ignore[no-redef]
    from security import AnchorVault, SecretScanner  # type: ignore[no-redef]


_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
_WECHAT_PAY_ACCOUNT_ID = "gh_3dfda90e39d6"

_AMOUNT_RE = re.compile(r"(?:[￥¥$]|RMB|CNY|USD)?\s*([0-9]+(?:,[0-9]{3})*(?:\.[0-9]{1,2})?)")
_SERVICE_PAY_HINT_RE = re.compile(
    r"(微信支付凭证|付款金额|支付金额|扣费金额|收款金额|付款成功|扣费成功|信用卡还款|零钱通)"
)
_LABEL_VALUE_RE = re.compile(
    r"(?:^|[\n\r\t>])(?:[\u4e00-\u9fffA-Za-z0-9]{2,10})[：:]\s*([^\n\r<]{1,120})"
)

_PAY_SUBTYPE_LABELS = {
    "1": "transfer_initiated",
    "3": "transfer_received",
    "4": "transfer_refunded",
    "5": "transfer_received",
    "7": "group_split_initiated",
}


def default_wechat_archive_path(layout: db.PDSLayout) -> Path:
    env_path = os.environ.get("PAP_WECHAT_ARCHIVE", "").strip()
    if env_path:
        return Path(env_path).expanduser()
    # Default sibling under `<PAP_ROOT>/var/wechat-archivist/messages.jsonl`
    return layout.root.parent / "wechat-archivist" / "messages.jsonl"


def _decompress_zstd(raw: bytes) -> bytes | None:
    try:
        from compression import zstd as std_zstd  # type: ignore[import-not-found]

        return std_zstd.decompress(raw)
    except Exception:
        pass
    try:
        import zstandard  # type: ignore[import-not-found]

        return zstandard.ZstdDecompressor().decompress(raw)
    except Exception:
        pass
    zstd_bin = shutil.which("zstd")
    if zstd_bin:
        try:
            proc = subprocess.run(
                [zstd_bin, "-dc"],
                input=raw,
                capture_output=True,
                timeout=5,
                check=True,
            )
            return proc.stdout
        except Exception:
            return None
    return None


def decode_message_content(mc: Any) -> str:
    """Decode plain string or WCDB base64/zstd message_content into UTF-8 text."""
    if isinstance(mc, str):
        return mc
    if isinstance(mc, dict) and mc.get("encoding") == "base64":
        data_b64 = mc.get("data")
        if not isinstance(data_b64, str) or not data_b64:
            return ""
        try:
            raw = base64.b64decode(data_b64)
        except Exception:
            return ""
        if raw.startswith(_ZSTD_MAGIC):
            uncompressed = _decompress_zstd(raw)
            if uncompressed is None:
                return ""
            return uncompressed.decode("utf-8", errors="replace")
        return raw.decode("utf-8", errors="replace")
    return ""


def _epoch_to_iso(ts: Any, tz_name: str) -> str:
    try:
        val = int(ts)
        if val > 10_000_000_000:  # milliseconds
            val = val // 1000
        if val > 0:
            return datetime.fromtimestamp(val, tz=timezone.utc).astimezone(ZoneInfo(tz_name)).isoformat(
                timespec="seconds"
            )
    except (TypeError, ValueError, OSError):
        pass
    return datetime.now(ZoneInfo(tz_name)).isoformat(timespec="seconds")


def _extract_currency_and_amount(raw_text: str) -> tuple[str, int, str] | None:
    if not raw_text:
        return None
    cleaned = html.unescape(raw_text).strip()
    currency = "CNY"
    if "$" in cleaned or "USD" in cleaned.upper():
        currency = "USD"
    m = _AMOUNT_RE.search(cleaned)
    if not m:
        return None
    num_str = m.group(1).replace(",", "")
    try:
        minor, dec = parse_decimal_to_minor(num_str)
    except ValueError:
        return None
    if minor <= 0:
        return None
    return currency, minor, str(dec)


def _xml_text(root: ET.Element, tag: str) -> str:
    elem = root.find(f".//{tag}")
    if elem is not None and elem.text:
        return elem.text.strip()
    return ""


def _parse_wcpayinfo(rec: dict[str, Any], text: str, tz_name: str) -> dict[str, Any] | None:
    """Parse `<wcpayinfo>` WeChat personal/group transfer XML cards."""
    if "<wcpayinfo" not in text:
        return None
    xml_start = text.find("<msg")
    if xml_start < 0:
        xml_start = text.find("<appmsg")
    if xml_start < 0:
        return None
    xml_snippet = text[xml_start:]
    try:
        root = ET.fromstring(xml_snippet)
    except ET.ParseError:
        # Regex fallback for malformed/partial XML
        feedesc_m = re.search(r"<feedesc>(?:<!\[CDATA\[)?([^<\]]+)", xml_snippet)
        subtype_m = re.search(r"<paysubtype>(\d+)</paysubtype>", xml_snippet)
        txid_m = re.search(r"<transcationid>(?:<!\[CDATA\[)?([^<\]]+)", xml_snippet)
        trid_m = re.search(r"<transferid>(?:<!\[CDATA\[)?([^<\]]+)", xml_snippet)
        memo_m = re.search(r"<pay_memo>(?:<!\[CDATA\[)?([^<\]]*)", xml_snippet)
        ts_m = re.search(r"<begintransfertime>(\d+)</begintransfertime>", xml_snippet)
        feedesc = feedesc_m.group(1).strip() if feedesc_m else ""
        subtype = subtype_m.group(1).strip() if subtype_m else ""
        tx_id = (trid_m.group(1).strip() if trid_m else "") or (txid_m.group(1).strip() if txid_m else "")
        memo = memo_m.group(1).strip() if memo_m else ""
        begin_ts = ts_m.group(1).strip() if ts_m else ""
    else:
        feedesc = _xml_text(root, "feedesc")
        subtype = _xml_text(root, "paysubtype")
        tx_id = _xml_text(root, "transferid") or _xml_text(root, "transcationid")
        memo = _xml_text(root, "pay_memo")
        begin_ts = _xml_text(root, "begintransfertime")

    parsed_amt = _extract_currency_and_amount(feedesc)
    if not parsed_amt:
        return None
    currency, amount_minor, amount_dec = parsed_amt

    # Skip refunded transfers to avoid false spending records; record as refund tag if needed.
    subtype_label = _PAY_SUBTYPE_LABELS.get(subtype, f"transfer_subtype_{subtype or 'unknown'}")
    # Determine direction from `is_send` / `status` / `paysubtype`
    # In WCDB: `local_type` + `paysubtype`:
    # - paysubtype == "4" -> refunded
    # - paysubtype == "3" or "5" -> transfer received (confirmation of an existing transfer)
    #   Deduplicating by transferid ensures initiate + receive map to ONE transaction.
    if subtype == "4":
        direction = "refund"
    elif subtype in {"3", "5"}:
        direction = "transfer"
    else:
        direction = "transfer"

    occ_iso = _epoch_to_iso(begin_ts or rec.get("create_time"), tz_name)
    conv_id = str(rec.get("conversation_id") or "wechat_contact")
    native_id = tx_id or f"wcpay:{conv_id}:{rec.get('local_id')}:{rec.get('create_time')}"

    return {
        "occurred_at": occ_iso,
        "native_id": native_id,
        "merchant_raw": f"微信转账({conv_id})",
        "amount_minor": amount_minor,
        "amount_decimal": amount_dec,
        "currency": currency,
        "direction": direction,
        "payment_method": "微信零钱/转账",
        "category": "transfer",
        "memo": memo,
        "event_kind": subtype_label,
        "tags": ["finance", "wechat-pay", "wechat-transfer", subtype_label],
    }


def _parse_service_notification(rec: dict[str, Any], text: str, tz_name: str) -> dict[str, Any] | None:
    """Parse WeChat Pay official account (`gh_3dfda90e39d6`) payment vouchers."""
    cid = str(rec.get("conversation_id") or "")
    if cid != _WECHAT_PAY_ACCOUNT_ID and not _SERVICE_PAY_HINT_RE.search(text):
        return None
    if "<wcpayinfo" in text:
        return None

    # Strip XML tags while preserving line breaks to parse key: value pairs cleanly.
    plain = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", text, flags=re.DOTALL)
    plain = re.sub(r"</?(?:br|p|div|line|item|value|key|word|des|title)[^>]*>", "\n", plain, flags=re.IGNORECASE)
    plain = re.sub(r"<[^>]+>", " ", plain)
    plain = html.unescape(plain)

    fields: dict[str, str] = {}
    for line in plain.splitlines():
        line = line.strip()
        if not line:
            continue
        m = re.match(r"^([\u4e00-\u9fffA-Za-z0-9]{2,12})[：:]\s*(.+)$", line)
        if m:
            fields[m.group(1).strip()] = m.group(2).strip()

    amt_raw = (
        fields.get("付款金额")
        or fields.get("支付金额")
        or fields.get("扣费金额")
        or fields.get("消费金额")
        or fields.get("收款金额")
        or fields.get("还款金额")
        or fields.get("金额")
        or ""
    )
    if not amt_raw:
        # Fallback: look for currency symbol amount right after a title
        m_amt = re.search(r"[￥¥]\s*([0-9]+(?:\.[0-9]{1,2})?)", plain)
        if m_amt:
            amt_raw = m_amt.group(0)
    parsed_amt = _extract_currency_and_amount(amt_raw)
    if not parsed_amt:
        return None
    currency, amount_minor, amount_dec = parsed_amt

    merchant = (
        fields.get("收款方")
        or fields.get("商户名称")
        or fields.get("收款商户")
        or fields.get("扣费项目")
        or fields.get("商品")
        or fields.get("服务名称")
        or "微信支付商户"
    )
    payment_method = fields.get("支付方式") or fields.get("付款方式") or fields.get("扣费方式") or "微信支付"
    native_id = (
        fields.get("交易单号")
        or fields.get("商户单号")
        or fields.get("支付单号")
        or f"wxpay_svc:{rec.get('local_id')}:{rec.get('create_time')}:{amount_minor}"
    )

    direction = "income" if ("收款金额" in fields or "收款到账" in plain) else "expense"
    if "退款" in plain:
        direction = "refund"

    occ_iso = _epoch_to_iso(rec.get("create_time"), tz_name)
    return {
        "occurred_at": occ_iso,
        "native_id": native_id,
        "merchant_raw": merchant,
        "amount_minor": amount_minor,
        "amount_decimal": amount_dec,
        "currency": currency,
        "direction": direction,
        "payment_method": payment_method,
        "category": "wechat_pay_service",
        "memo": fields.get("备注") or fields.get("商品") or "",
        "event_kind": "service_notification",
        "tags": ["finance", "wechat-pay", "service-notification"],
    }


def _load_aliases(layout: db.PDSLayout) -> dict[str, str]:
    if not layout.aliases_yaml.is_file():
        return {}
    import yaml

    doc = yaml.safe_load(layout.aliases_yaml.read_text(encoding="utf-8")) or {}
    return dict(doc.get("merchants", {}))


def ingest_wechat_pay_archive(
    layout: db.PDSLayout,
    conn: sqlite3.Connection,
    scanner: SecretScanner,
    vault: AnchorVault | None = None,
    *,
    archive_path: Path | None = None,
    tz_name: str = "Asia/Shanghai",
    reset_cursor: bool = False,
) -> dict[str, Any]:
    """Incrementally extract WeChat Pay vouchers & transfers from `wechat-archivist`."""
    src_path = archive_path or default_wechat_archive_path(layout)
    stats: dict[str, Any] = {
        "status": "ok",
        "archive_path": str(src_path),
        "lines_scanned": 0,
        "malformed_lines": 0,
        "partial_tail": False,
        "matched": 0,
        "inserted": 0,
        "duplicates": 0,
        "skipped_blocked": 0,
        "byte_offset": 0,
    }
    if not src_path.is_file():
        stats["status"] = "source_not_found"
        return stats

    source_id = "wechat_archivist_pay"
    aliases = _load_aliases(layout)

    with src_path.open("rb") as fh:
        st = os.fstat(fh.fileno())
        inode = st.st_ino
        cursor = None if reset_cursor else db.get_sync_cursor(conn, source_id)
        if cursor and cursor.get("cursor_value"):
            try:
                saved = json.loads(cursor["cursor_value"])
                offset = int(saved["byte_offset"])
                if int(saved["inode"]) == inode and 0 < offset <= st.st_size:
                    # Older collectors could leave the checkpoint in a partial
                    # record. Replay rather than starting in the middle of UTF-8.
                    fh.seek(offset - 1)
                    if fh.read(1) != b"\n":
                        fh.seek(0)
            except (KeyError, TypeError, ValueError):
                fh.seek(0)
        while True:
            end_offset = fh.tell()
            raw_line = fh.readline()
            if not raw_line:
                break
            if not raw_line.endswith(b"\n"):
                stats["partial_tail"] = True
                break
            stats["lines_scanned"] += 1
            try:
                rec = json.loads(raw_line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                stats["malformed_lines"] += 1
                continue
            if not isinstance(rec, dict):
                stats["malformed_lines"] += 1
                continue

            text = decode_message_content(rec.get("message_content"))
            if not text:
                continue

            parsed = _parse_wcpayinfo(rec, text, tz_name) or _parse_service_notification(rec, text, tz_name)
            if not parsed:
                continue
            stats["matched"] += 1

            summary_raw = (
                f"{parsed['merchant_raw']} {parsed['direction']} "
                f"{parsed['currency']} {parsed['amount_decimal']}"
            )
            if parsed["memo"]:
                summary_raw += f" ({parsed['memo'][:40]})"

            scan = scanner.scan_text(summary_raw)
            if scan.blocked:
                stats["skipped_blocked"] += 1
                continue
            safe_summary = vault.tokenize_text(scan.scrubbed_text)[0] if vault else scan.scrubbed_text

            merchant_norm = normalize_merchant(parsed["merchant_raw"], aliases)
            pds_rec = build_record(
                domain="consumption",
                entity_type="transaction",
                occurred_at=parsed["occurred_at"],
                source_system="wechat_pay_archive",
                source_channel="wechat_archivist_jsonl",
                native_id=parsed["native_id"],
                source_raw_ref=f"wechat-archivist/messages.jsonl#local_id={rec.get('local_id')}",
                ingestor_version="wechat-pay-bridge/1.0.0",
                sensitivity="L3",
                authority_tier=2,
                confidence=0.95,
                redacted_summary=safe_summary,
                payload={
                    "account_alias": parsed["payment_method"],
                    "counterparty": parsed["merchant_raw"],
                    "normalized_merchant": merchant_norm,
                    "amount_minor": parsed["amount_minor"],
                    "amount_decimal": parsed["amount_decimal"],
                    "currency": parsed["currency"],
                    "direction": parsed["direction"],
                    "category": parsed["category"],
                    "raw_description": parsed["memo"][:120],
                    "event_kind": parsed["event_kind"],
                    "is_financial_ledger_entry": True,
                },
                tags=parsed["tags"],
                tz_name=tz_name,
            )
            ok, _ = db.insert_record(conn, pds_rec, tombstones_db=layout.tombstones_db)
            if ok:
                stats["inserted"] += 1
            else:
                stats["duplicates"] += 1

    stats["byte_offset"] = end_offset
    new_cursor = json.dumps({"inode": inode, "byte_offset": end_offset}, ensure_ascii=False)
    db.record_sync_success(conn, source_id, "consumption", cursor_value=new_cursor, advanced=stats["inserted"] > 0)
    return stats
