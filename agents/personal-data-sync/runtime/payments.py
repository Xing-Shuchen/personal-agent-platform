"""Unique, amount-balanced order groups for settled debits."""

from __future__ import annotations

import json
import re
import sqlite3
from bisect import bisect_left, bisect_right
from collections import Counter
from contextlib import nullcontext
from datetime import datetime, timezone
from difflib import SequenceMatcher
from typing import Any

try:
    from .schema import generate_ulid, normalize_merchant
except ImportError:  # standalone CLI
    from schema import generate_ulid, normalize_merchant


_SETTLED = {"", "paid", "success", "successful", "settled", "completed", "cleared", "posted",
            "已支付", "已付款", "交易成功", "已完成", "支付成功"}


def _eligible(data: dict, *, order: bool) -> bool:
    return (data.get("direction", "expense" if order else None) == "expense"
            and str(data.get("payment_status") or data.get("status") or "").strip().lower() in _SETTLED
            and bool(data.get("currency")) and int(data.get("amount_minor") or 0) > 0)


def _confidence(order: dict, payment: dict, aliases: dict | None) -> float:
    digits = order.get("card_last4")
    if digits and re.fullmatch(r"\d{4}", digits) and re.search(
            rf"(?<!\d){digits}(?!\d)", str(payment.get("account_alias") or "")):
        return 1.0
    a, b = (p.get("normalized_merchant") or normalize_merchant(p.get("counterparty", ""), aliases)
            for p in (order, payment))
    return SequenceMatcher(None, a, b).ratio() if a and b else 0.0


def _unique_group(candidates: dict, balance: int) -> tuple[str, ...] | None:
    """Return () for no match, None for ambiguous or excessively dense batches."""
    sums: dict[int, tuple[str, ...] | None] = {0: ()}
    for oid, (order, _) in candidates.items():
        amount = int(order["amount_minor"])
        for subtotal, group in list(sums.items()):
            total = subtotal + amount
            if total <= balance:
                sums[total] = None if total in sums or group is None else (*group, oid)
        if len(sums) > 4096 or (balance in sums and sums[balance] is None):
            return None  # bound memory and leave the group for review
    return sums.get(balance, ())


def refresh_items(conn: sqlite3.Connection, primary_id: str) -> None:
    """Materialize the compatibility field exclusively from active linked rows."""
    rows = conn.execute(
        """SELECT r.record_id, r.payload_json FROM record_links l JOIN records r
           ON l.linked_record_id=r.record_id WHERE l.primary_record_id=?
           AND l.link_type='enrichment_item' AND r.status='active' ORDER BY r.record_id""", (primary_id,))
    items = []
    for rid, payload in rows:
        data = json.loads(payload)
        items.append(dict(order_record_id=rid, sku_name=data.get("sku_name"), amount_minor=data["amount_minor"]))
    conn.execute("""UPDATE records SET payload_json=json_set(payload_json, '$.enrichment_items', json(?))
                    WHERE record_id=?""", (json.dumps(items, ensure_ascii=False), primary_id))


def match(conn: sqlite3.Connection, aliases: dict[str, str] | None, window_seconds: int = 300) -> dict[str, int]:
    """Claim all orders in a unique group together, accounting for earlier allocations."""
    with nullcontext() if conn.in_transaction else conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        orders = []
        for oid, at, raw in conn.execute(
            """SELECT record_id, occurred_at_utc_ms, payload_json FROM records r
               WHERE status='active' AND entity_type='ecommerce_order'
               AND NOT EXISTS (SELECT 1 FROM record_links l WHERE l.linked_record_id=r.record_id
                               AND l.link_type='enrichment_item') ORDER BY occurred_at_utc_ms"""):
            data = json.loads(raw)
            if _eligible(data, order=True):
                orders.append((at, oid, data))
        times = [o[0] for o in orders]
        allocated = dict(conn.execute(
            """SELECT l.primary_record_id, SUM(json_extract(o.payload_json,'$.amount_minor'))
               FROM record_links l JOIN records o ON l.linked_record_id=o.record_id
               WHERE link_type='enrichment_item' GROUP BY l.primary_record_id"""))
        uses: Counter[str] = Counter()
        review: set[str] = set()
        plans = []
        for tid, at, raw in conn.execute(
            """SELECT record_id, occurred_at_utc_ms, payload_json FROM records
               WHERE status='active' AND entity_type IN ('transaction','payment_tx')
               AND COALESCE(json_extract(payload_json,'$.is_financial_ledger_entry'),1)=1"""):
            payment = json.loads(raw)
            if not _eligible(payment, order=False):
                continue
            remaining = int(payment["amount_minor"]) - (allocated.get(tid) or 0)
            if remaining <= 0:
                continue
            lower = bisect_left(times, at - window_seconds * 1000)
            upper = bisect_right(times, at + window_seconds * 1000)
            candidates = {}
            for _, oid, order in orders[lower:upper]:
                if order["currency"] != payment["currency"] or int(order["amount_minor"]) > remaining:
                    continue
                confidence = _confidence(order, payment, aliases)
                if confidence >= 0.8:
                    candidates[oid] = (order, confidence)
            group = _unique_group(candidates, remaining)
            if group is None:
                review.update(candidates)
            elif group:
                uses.update(group)
                plans.append((tid, {oid: candidates[oid] for oid in group}))

        linked = 0
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        for tid, group in plans:
            if any(uses[oid] > 1 or oid in review for oid in group):
                review.update(group)
                continue
            for oid, (order, confidence) in group.items():
                metadata = {key: order.get(key) for key in ("sku_name", "order_id")}
                conn.execute(
                    """INSERT INTO record_links (link_id, primary_record_id, linked_record_id, link_type,
                       match_confidence, metadata_json, created_at) VALUES (?, ?, ?, 'enrichment_item', ?, ?, ?)""",
                    (f"lnk_{generate_ulid()}", tid, oid, confidence, json.dumps(metadata, ensure_ascii=False), now))
                linked += 1
            refresh_items(conn, tid)
    return {"linked": linked, "needs_review": len(review)}
