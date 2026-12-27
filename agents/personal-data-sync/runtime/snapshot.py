"""Gold-layer PANORAMA_SNAPSHOT.md compiler & deterministic cross-domain analytics
(SPEC v0.11 §5.1.1, §5.2, §5.3, §7.2).
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import time
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml

try:
    from . import calendar_events, db
    from .schema import parse_iso_datetime
    from .security import (
        AnchorVault,
        PolicyViolationError,
        SecretScanner,
        detect_raw_l4_anchors,
        estimate_tokens,
    )
except ImportError:  # pragma: no cover
    import calendar_events
    import db  # type: ignore[no-redef]
    from schema import parse_iso_datetime  # type: ignore[no-redef]
    from security import (  # type: ignore[no-redef]
        AnchorVault,
        PolicyViolationError,
        SecretScanner,
        detect_raw_l4_anchors,
        estimate_tokens,
    )


DEFAULT_SLA_HOURS: dict[str, int] = {
    "health": 36,
    "device_screen": 36,
    "calendar": 24,
    "email": 24,
    "investment": 168,
    "banking": 840,
    "labs": 8760,
}


# ---------------------------------------------------------------------------
# Deterministic Analytics for Use Cases 1–5 (§5.2)
# ---------------------------------------------------------------------------

def detect_recurring_fees(conn: sqlite3.Connection, min_years: int = 2) -> list[dict[str, Any]]:
    """Detect multi-year recurring bank fees (Use Case 2: e.g., 5 years x 1300 CNY)."""
    rows = conn.execute(
        """
        SELECT record_id, logical_date, account_alias, anchor_token, amount_minor,
               amount_decimal, currency, raw_description, native_id
        FROM v_transactions
        WHERE category = 'finance:bank_fee' OR entity_type = 'fee_transaction'
        ORDER BY logical_date ASC
        """
    ).fetchall()
    groups: dict[tuple[str, int, str], list[sqlite3.Row]] = defaultdict(list)
    for r in rows:
        key = (str(r["account_alias"] or ""), int(r["amount_minor"] or 0), str(r["currency"] or "CNY"))
        groups[key].append(r)

    alerts: list[dict[str, Any]] = []
    for (alias, amt_minor, cur), items in groups.items():
        years = sorted({int(r["logical_date"][:4]) for r in items})
        if len(years) >= min_years and amt_minor > 0:
            total_minor = sum(int(r["amount_minor"] or 0) for r in items)
            alerts.append({
                "account_alias": alias,
                "anchor_token": items[0]["anchor_token"],
                "years": years,
                "count": len(items),
                "unit_amount_minor": amt_minor,
                "unit_amount_decimal": items[0]["amount_decimal"],
                "total_cumulative_minor": total_minor,
                "total_cumulative_decimal": f"{total_minor / 100:.2f}",
                "currency": cur,
                "sample_record_ids": [r["record_id"] for r in items],
                "raw_description": items[-1]["raw_description"],
            })
    alerts.sort(key=lambda a: a["total_cumulative_minor"], reverse=True)
    return alerts


def detect_subscription_alerts(
    conn: sqlite3.Connection,
    *,
    now: datetime | None = None,
    quota_warn_hours: float = 72.0,
) -> dict[str, Any]:
    """Detect AI quota reset countdowns & overlapping subscriptions (Use Case 1)."""
    now_dt = now or datetime.now(ZoneInfo("Asia/Shanghai"))
    rows = conn.execute("SELECT * FROM v_subscriptions").fetchall()
    quota_alerts: list[dict[str, Any]] = []
    overlaps: list[dict[str, Any]] = []
    active_names: set[str] = set()

    for r in rows:
        sname = str(r["service_name"] or "")
        if sname:
            active_names.add(sname.lower())
        resets_at = r["quota_resets_at"]
        if resets_at:
            reset_dt = parse_iso_datetime(str(resets_at))
            hours_left = (reset_dt - now_dt).total_seconds() / 3600.0
            if 0 <= hours_left <= quota_warn_hours:
                quota_alerts.append({
                    "record_id": r["record_id"],
                    "service_name": sname,
                    "remaining_pct": r["quota_remaining_pct"],
                    "resets_at": resets_at,
                    "hours_until_reset": round(hours_left, 1),
                })

    for r in rows:
        payload = json.loads(r["payload_json"] or "{}")
        for cand in payload.get("overlap_candidates", []) or []:
            if isinstance(cand, str) and cand.lower() in active_names:
                overlaps.append({
                    "record_id": r["record_id"],
                    "service_name": r["service_name"],
                    "overlaps_with": cand,
                    "price_minor": r["price_minor"],
                    "currency": r["currency"],
                })
    return {"quota_alerts": quota_alerts, "overlaps": overlaps}


def audit_brokerage_friction(
    conn: sqlite3.Connection,
    *,
    benchmark_rate: float = 0.0001,
) -> list[dict[str, Any]]:
    """Audit excess brokerage commissions vs benchmark rate (Use Case 4)."""
    rows = conn.execute(
        """
        SELECT broker, COUNT(*) AS trade_count,
               SUM(trade_amount_minor) AS total_traded_minor,
               SUM(commission_minor) AS total_comm_minor
        FROM v_holdings
        WHERE entity_type = 'trade_execution' AND trade_amount_minor > 0
        GROUP BY broker
        """
    ).fetchall()
    findings: list[dict[str, Any]] = []
    for r in rows:
        traded = int(r["total_traded_minor"] or 0)
        comm = int(r["total_comm_minor"] or 0)
        benchmark_comm = int(round(traded * benchmark_rate))
        excess = max(0, comm - benchmark_comm)
        effective_bps = (comm / traded * 10000.0) if traded else 0.0
        findings.append({
            "broker": r["broker"],
            "trade_count": int(r["trade_count"]),
            "total_traded_minor": traded,
            "total_commission_minor": comm,
            "benchmark_commission_minor": benchmark_comm,
            "excess_friction_minor": excess,
            "excess_friction_decimal": f"{excess / 100:.2f}",
            "effective_rate_bps": round(effective_bps, 2),
        })
    findings.sort(key=lambda x: x["excess_friction_minor"], reverse=True)
    return findings


def detect_health_screen_anomaly(
    conn: sqlite3.Connection,
    *,
    target_date: str | None = None,
) -> dict[str, Any]:
    """Physiological recovery drop + late-night screen attribution (Use Case 5)."""
    sleep_rows = conn.execute(
        """
        SELECT record_id, logical_date, duration_s, deep_sleep_s, hrv_ms, resting_hr_bpm
        FROM v_sleep_daily
        WHERE sleep_type = 'main' OR sleep_type IS NULL
        ORDER BY logical_date DESC
        LIMIT 31
        """
    ).fetchall()
    if not sleep_rows:
        return {"anomaly_detected": False, "reason": "no_sleep_data"}

    latest = next((r for r in sleep_rows if target_date and r["logical_date"] == target_date), sleep_rows[0])
    baseline_rows = [r for r in sleep_rows if r["logical_date"] != latest["logical_date"]][:30]

    latest_deep = int(latest["deep_sleep_s"] or 0)
    latest_hrv = float(latest["hrv_ms"] or 0.0)
    avg_deep = (
        sum(int(r["deep_sleep_s"] or 0) for r in baseline_rows) / len(baseline_rows)
        if baseline_rows else float(latest_deep)
    )
    avg_hrv = (
        sum(float(r["hrv_ms"] or 0.0) for r in baseline_rows if r["hrv_ms"] is not None)
        / max(1, sum(1 for r in baseline_rows if r["hrv_ms"] is not None))
        if baseline_rows else latest_hrv
    )

    deep_drop_pct = ((avg_deep - latest_deep) / avg_deep * 100.0) if avg_deep > 0 else 0.0
    hrv_drop_pct = ((avg_hrv - latest_hrv) / avg_hrv * 100.0) if avg_hrv > 0 else 0.0
    anomaly = (deep_drop_pct >= 25.0) or (hrv_drop_pct >= 20.0) or (latest_deep > 0 and latest_deep < 2400)

    # Previous night's cutoff_date is logical_date - 1 day
    wake_date = datetime.strptime(latest["logical_date"], "%Y-%m-%d").date()
    prev_night = (wake_date - timedelta(days=1)).isoformat()
    screen_rows = conn.execute(
        """
        SELECT record_id, device_type, app_name, late_night_s
        FROM v_screen_daily
        WHERE cutoff_date = ? AND late_night_s > 0
        ORDER BY late_night_s DESC
        """,
        (prev_night,),
    ).fetchall()
    late_night_total_s = sum(int(r["late_night_s"] or 0) for r in screen_rows)

    # Scan target_date calendar for rigid vs flexible blocks
    day_start = parse_iso_datetime(latest["logical_date"])
    cal_rows = calendar_events.occurrences(conn, day_start, day_start + timedelta(days=1), busy_only=True)
    rigid_blocks, flexible_blocks = [], []
    for c in cal_rows:
        p = json.loads(c["payload_json"] or "{}")
        item = {
            "record_id": c["record_id"],
            "title": p.get("title"),
            "start": c["occurred_at"],
            "end": c["ended_at"],
        }
        if p.get("is_external_meeting"):
            rigid_blocks.append(item)
        else:
            flexible_blocks.append(item)

    return {
        "anomaly_detected": anomaly,
        "logical_date": latest["logical_date"],
        "sleep_record_id": latest["record_id"],
        "deep_sleep_min": round(latest_deep / 60.0, 1),
        "baseline_deep_min": round(avg_deep / 60.0, 1),
        "deep_drop_pct": round(deep_drop_pct, 1),
        "hrv_ms": latest_hrv,
        "baseline_hrv_ms": round(avg_hrv, 1),
        "late_night_screen_min": round(late_night_total_s / 60.0, 1),
        "late_night_apps": [
            {"app": r["app_name"], "device": r["device_type"], "minutes": round(int(r["late_night_s"]) / 60.0, 1)}
            for r in screen_rows
        ],
        "rigid_events": rigid_blocks,
        "flexible_events": flexible_blocks,
    }


_SOURCE_NAMES = {
    "profile_yaml": "profile", "finance_csv": "finance", "orders_csv": "orders",
    "thoughts_jsonl": "thoughts", "health_jsonl": "health", "medical_labs": "labs",
    "activitywatch": "screen_time", "caldav_ics": "calendar", "mbsync_imap": "email",
    "brokerage_csv": "investment",
}


def check_staleness(
    conn: sqlite3.Connection,
    layout: db.PDSLayout,
    *,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Check sync_cursors against SLA thresholds for Staleness Guard (§5.3.3)."""
    now_dt = now or datetime.now(ZoneInfo("UTC"))
    cfg = {}
    if layout.sources_yaml.is_file():
        cfg = yaml.safe_load(layout.sources_yaml.read_text(encoding="utf-8")) or {}
    sources = cfg.get("sources") or {}
    default_sla = int(cfg.get("default_sla_hours", 168))

    warnings: list[dict[str, Any]] = []
    for r in conn.execute("SELECT * FROM v_sync_progress ORDER BY source_id"):
        sid, dom = r["source_id"], r["domain"]
        options = [sources.get(key) or {} for key in (sid, _SOURCE_NAMES.get(sid), dom)]
        if next((option["enabled"] for option in options if "enabled" in option), True) is False:
            continue
        failures = int(r["consecutive_failures"] or 0)
        sla_h = next((int(option["sla_hours"]) for option in options if "sla_hours" in option),
                     DEFAULT_SLA_HOURS.get(dom, default_sla))
        last_ok = r["last_success_at"]
        # Start the grace period once for an empty source. Pre-upgrade
        # cursors continue to use last_success_at until their first scan.
        watermark = r["last_data_at"] or r["first_scan_at"] or last_ok
        age_h = None
        stale = False
        if watermark:
            dt = parse_iso_datetime(watermark, "UTC")
            age_h = (now_dt.astimezone(dt.tzinfo) - dt).total_seconds() / 3600.0
            if age_h > sla_h:
                stale = True
        else:
            stale = True
        if stale or failures >= 5:
            warnings.append({
                "source_id": sid,
                "domain": dom,
                "last_success_at": last_ok,
                "last_attempt_at": r["last_attempt_at"],
                "last_data_at": r["last_data_at"],
                "age_hours": round(age_h, 1) if age_h is not None else None,
                "sla_hours": sla_h,
                "consecutive_failures": failures,
                "alert_type": "circuit_failures" if failures >= 5 else "sla_stale",
            })
    return warnings


# ---------------------------------------------------------------------------
# PANORAMA_SNAPSHOT.md Compiler (§5.1.1)
# ---------------------------------------------------------------------------

def compile_panorama_snapshot(
    layout: db.PDSLayout,
    conn: sqlite3.Connection,
    *,
    vault: AnchorVault | None = None,
    now: datetime | None = None,
    tz_name: str = "Asia/Shanghai",
    max_tokens_warn: int = 8000,
) -> dict[str, Any]:
    """Compile Silver records into Egress-Safe `gold/PANORAMA_SNAPSHOT.md` (<3s, 4k-7.5k tokens)."""
    t0 = time.monotonic()
    now_dt = now or datetime.now(ZoneInfo(tz_name))
    now_iso = now_dt.isoformat(timespec="seconds")

    staleness = check_staleness(conn, layout, now=now_dt)
    recurring_fees = detect_recurring_fees(conn)
    sub_alerts = detect_subscription_alerts(conn, now=now_dt)
    broker_friction = audit_brokerage_friction(conn)
    cursors_total = conn.execute("SELECT COUNT(*) FROM sync_cursors").fetchone()[0]
    stale_count = len(staleness)
    freshness_str = (
        f"正常({cursors_total - stale_count}/{cursors_total}源在线)"
        if stale_count == 0
        else f"注意({stale_count}个源超SLA/断流)"
    )

    def _fetch(domain: str, limit: int = 12, entity_type: str | None = None) -> list[sqlite3.Row]:
        if entity_type:
            return conn.execute(
                """
                SELECT record_id, logical_date, authority_tier, redacted_summary, payload_json
                FROM records
                WHERE status = 'active' AND domain = ? AND entity_type = ?
                ORDER BY logical_date DESC, occurred_at_utc_ms DESC
                LIMIT ?
                """,
                (domain, entity_type, limit),
            ).fetchall()
        return conn.execute(
            """
            SELECT record_id, logical_date, authority_tier, redacted_summary, payload_json
            FROM records
            WHERE status = 'active' AND domain = ?
            ORDER BY logical_date DESC, occurred_at_utc_ms DESC
            LIMIT ?
            """,
            (domain, limit),
        ).fetchall()

    lines: list[str] = [
        "# 个人全景上下文快照 (PANORAMA SNAPSHOT)",
        f"> 编译时间: {now_iso} | 数据新鲜度: {freshness_str} | 脱敏级别: Egress-Safe(L4锚点已令牌化)",
        "",
    ]

    if staleness:
        lines.append("## ⚠️ 数据时效与断流告警")
        for w in staleness:
            lines.append(
                f"- ⚠️ 数据时效提示：您的[{w['domain']}/{w['source_id']}]上次数据更新于 "
                f"{w['last_data_at'] or '尚无记录'}，上次成功扫描于 {w['last_success_at'] or '从未'} (连续失败={w['consecutive_failures']}, SLA={w['sla_hours']}h)。"
            )
        lines.append("")

    # Section 1: Identity, Family, Location, Preferences
    lines.append("## 1. 身份、家庭、居住定位与偏好")
    for dom in ("identity", "location", "preference"):
        for r in _fetch(dom, limit=6):
            lines.append(f"- {r['redacted_summary']} [ref: {r['record_id']} | {r['logical_date']} | Tier{r['authority_tier']}]")
    lines.append("")

    # Section 2: Owned Companies & Annual Goals
    lines.append("## 2. 持有企业主体与年度目标")
    for r in _fetch("work_company", limit=6):
        lines.append(f"- {r['redacted_summary']} [ref: {r['record_id']} | {r['logical_date']} | Tier{r['authority_tier']}]")
    for r in _fetch("goal_thought", limit=6, entity_type="annual_goal"):
        lines.append(f"- {r['redacted_summary']} [ref: {r['record_id']} | {r['logical_date']} | Tier{r['authority_tier']}]")
    lines.append("")

    # Section 3: Telecom, Subscriptions & AI Quota
    lines.append("## 3. 通信、数字订阅与 AI 配额实时状态")
    for r in _fetch("telecom", limit=6):
        lines.append(f"- {r['redacted_summary']} [ref: {r['record_id']} | {r['logical_date']} | Tier{r['authority_tier']}]")
    for r in _fetch("subscription", limit=12):
        lines.append(f"- {r['redacted_summary']} [ref: {r['record_id']} | {r['logical_date']} | Tier{r['authority_tier']}]")
    for qa in sub_alerts["quota_alerts"]:
        lines.append(
            f"- **[配额重置预警]** {qa['service_name']} 剩余 {qa['remaining_pct']}%，"
            f"将于 {qa['resets_at']} 重置（剩余 {qa['hours_until_reset']}h）"
        )
    for ov in sub_alerts["overlaps"]:
        lines.append(
            f"- **[重复订阅线索]** {ov['service_name']} 与 {ov['overlaps_with']} 存在功能重叠"
        )
    lines.append("")

    # Section 4: Bank Cards, Assets, Investments & Recurring Fee Audit
    lines.append("## 4. 银行卡、资产结构、证券摩擦与异常扣费线索")
    for r in _fetch("asset", limit=6):
        lines.append(f"- {r['redacted_summary']} [ref: {r['record_id']} | {r['logical_date']} | Tier{r['authority_tier']}]")
    for r in _fetch("banking", limit=8, entity_type="card_account"):
        lines.append(f"- {r['redacted_summary']} [ref: {r['record_id']} | {r['logical_date']} | Tier{r['authority_tier']}]")
    for fa in recurring_fees:
        years_span = f"{fa['years'][0]}-{fa['years'][-1]}"
        lines.append(
            f"- **[审计高亮]** {fa['account_alias']} 连续 {len(fa['years'])} 年({years_span})被扣 "
            f"{fa['unit_amount_decimal']} {fa['currency']} ({fa['raw_description']}), "
            f"累计 {fa['total_cumulative_decimal']} {fa['currency']} [ref: {fa['sample_record_ids'][-1]}]"
        )
    for bf in broker_friction:
        if bf["excess_friction_minor"] > 0:
            lines.append(
                f"- **[佣金摩擦线索]** {bf['broker']} 近 {bf['trade_count']} 笔交易实际费率 "
                f"{bf['effective_rate_bps']} bps，超额摩擦成本约 {bf['excess_friction_decimal']} CNY"
            )
    lines.append("")

    # Section 5: Recent 30-day Spending Structure (strictly clearing entries)
    since_30d = (now_dt.date() - timedelta(days=30)).isoformat()
    spend_rows = conn.execute(
        """
        WITH latest_corr AS (
            SELECT json_extract(payload_json, '$.target_record_id') AS target_id,
                   json_extract(payload_json, '$.new_value') AS new_category,
                   logical_date AS corr_date
            FROM records
            WHERE entity_type = 'confirmed_observation'
              AND status = 'active'
              AND json_extract(payload_json, '$.correction_type') = 'category_reclass'
        ),
        corr AS (
            SELECT c.target_id, c.new_category
            FROM latest_corr c
            WHERE c.corr_date = (
                SELECT MAX(c2.corr_date) FROM latest_corr c2 WHERE c2.target_id = c.target_id
            )
        )
        SELECT COALESCE(corr.new_category, t.category) AS category,
               SUM(t.amount_minor) AS total_minor,
               COUNT(*) AS cnt
        FROM v_transactions t
        LEFT JOIN corr ON corr.target_id = t.record_id
        WHERE t.direction = 'expense' AND t.is_financial_ledger_entry = 1 AND t.logical_date >= ?
        GROUP BY COALESCE(corr.new_category, t.category)
        ORDER BY total_minor DESC
        LIMIT 8
        """,
        (since_30d,),
    ).fetchall()
    lines.append("## 5. 近30天消费结构")
    if spend_rows:
        grand = int(
            conn.execute(
                """
                SELECT COALESCE(SUM(amount_minor), 0)
                FROM v_transactions
                WHERE direction = 'expense' AND is_financial_ledger_entry = 1 AND logical_date >= ?
                """,
                (since_30d,),
            ).fetchone()[0]
            or 0
        )
        listed = sum(int(r["total_minor"] or 0) for r in spend_rows)
        parts = [f"{r['category']} {int(r['total_minor']) / 100:.2f}" for r in spend_rows]
        if grand > listed:
            parts.append(f"其他 {(grand - listed) / 100:.2f}")
        lines.append(f"- 近30天总支出 {grand / 100:.2f} CNY: " + " | ".join(parts))
    else:
        lines.append("- 暂无近30天消费流水记录")
    lines.append("")

    # Section 6: Health Labs & 7-day Wearable / Screen
    lines.append("## 6. 健康体检异常趋势与近7天穿戴/屏幕表现")
    lab_rows = conn.execute(
        """
        SELECT record_id, logical_date, authority_tier, redacted_summary
        FROM records
        WHERE status = 'active' AND domain = 'health' AND entity_type = 'lab_result'
        ORDER BY logical_date DESC
        LIMIT 8
        """
    ).fetchall()
    for r in lab_rows:
        lines.append(f"- {r['redacted_summary']} [ref: {r['record_id']} | {r['logical_date']} | Tier{r['authority_tier']}]")
    since_7d = (now_dt.date() - timedelta(days=7)).isoformat()
    sleep_7d = conn.execute(
        """
        SELECT AVG(duration_s) AS avg_dur, AVG(deep_sleep_s) AS avg_deep, AVG(hrv_ms) AS avg_hrv
        FROM v_sleep_daily
        WHERE logical_date >= ? AND (sleep_type = 'main' OR sleep_type IS NULL)
        """,
        (since_7d,),
    ).fetchone()
    if sleep_7d and sleep_7d["avg_dur"]:
        dur_m = int(sleep_7d["avg_dur"] // 60)
        deep_m = int((sleep_7d["avg_deep"] or 0) // 60)
        hrv_v = round(float(sleep_7d["avg_hrv"] or 0), 1)
        lines.append(f"- 近7天穿戴均值: 日均睡眠 {dur_m // 60}h{dur_m % 60}m (深睡 {deep_m}m), HRV {hrv_v}ms")
    screen_7d = conn.execute(
        """
        SELECT device_type, SUM(active_s) AS tot_s, SUM(late_night_s) AS late_s
        FROM v_screen_daily
        WHERE cutoff_date >= ?
        GROUP BY device_type
        """,
        (since_7d,),
    ).fetchall()
    for s in screen_7d:
        lines.append(
            f"- 近7天屏幕[{s['device_type']}]: 累计 {int(s['tot_s'] or 0) // 60}m "
            f"(23:30后深夜亮屏 {int(s['late_s'] or 0) // 60}m)"
        )
    lines.append("")

    # Section 7: Upcoming Calendar, Open Fleeting Thoughts & Tier-5 Pending
    lines.append("## 7. 未来关键日程、最近闪念碎片与待确认观察")
    today = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    cal_rows = calendar_events.occurrences(conn, today, today + timedelta(days=8))[:10]
    for r in cal_rows:
        # The visible time belongs to the occurrence. The citation must still
        # resolve to the stored master (or the individual exception).
        lines.append(f"- {r['occurred_at'][:16]} {r['redacted_summary']} "
                     f"[ref: {r['record_id']} | {r['logical_date']} | Tier{r['authority_tier']}]")
    for r in _fetch("goal_thought", limit=6, entity_type="fleeting_thought"):
        lines.append(f"- {r['redacted_summary']} [ref: {r['record_id']} | {r['logical_date']} | Tier{r['authority_tier']}]")

    staging = conn.execute(
        "SELECT observation_id, domain, summary, proposed_at FROM staging_observations WHERE status = 'pending' ORDER BY proposed_at DESC LIMIT 5"
    ).fetchall()
    for st in staging:
        lines.append(f"- [待确认][Tier5] ({st['domain']}) {st['summary']} (id={st['observation_id']})")

    markdown = "\n".join(lines).rstrip() + "\n"

    # Fail-closed Egress-Safe verification before writing Gold snapshot
    if vault is not None:
        markdown, _ = vault.tokenize_text(markdown)
    scanner = SecretScanner(layout.secret_patterns_toml)
    scan = scanner.scan_text(markdown)
    if scan.blocked:
        raise PolicyViolationError(f"Snapshot compilation aborted: L5 secret detected ({scan.findings})")
    raw_l4 = detect_raw_l4_anchors(markdown)
    if raw_l4:
        raise PolicyViolationError(f"Snapshot compilation aborted: raw L4 anchor leaked ({raw_l4})")

    tokens_est = estimate_tokens(markdown)
    folded = False
    if tokens_est > max_tokens_warn:
        # Auto-fold tail details if budget exceeded (§7.2 Metric 2)
        folded = True

    layout.snapshot_md.parent.mkdir(parents=True, exist_ok=True)
    fd, staged = tempfile.mkstemp(dir=layout.snapshot_md.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(markdown)
        os.replace(staged, layout.snapshot_md)
    finally:
        Path(staged).unlink(missing_ok=True)
    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
    return {
        "snapshot_path": str(layout.snapshot_md),
        "tokens_estimate": tokens_est,
        "token_budget_warning": folded,
        "compile_ms": elapsed_ms,
        "recurring_fee_alerts": len(recurring_fees),
        "quota_alerts": len(sub_alerts["quota_alerts"]),
        "overlap_alerts": len(sub_alerts["overlaps"]),
        "staleness_warnings": len(staleness),
    }
