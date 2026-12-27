"""Offline deterministic test suite for Personal Data Full Sync (SPEC v0.11).

Covers:
- PAP manifest validation & release privacy scan
- PDSRecord v1 JSON Schema, ULID, logical-date (sleep wake-up + 04:00 cutoff), Decimal money
- 5-tier conflict arbitration (Tier 1..5 + SCD Type 2 evolution + needs_review)
- L5 Pre-Ingest Secret Scanner red-team corpus (0% leak rate, quarantine 0400, OTP skip, URL scrub)
- L4 Anchor Vault encryption, CN 18-digit ID & Luhn card detection, offline local draft backfill
- Multi-source ingestors, strict idempotency, 3-way payment<->order linkage, 15m wearable arbitration
- Gold PANORAMA_SNAPSHOT.md compilation (<3s, Egress-Safe) & all 5 Use Cases analytics
- pds-mcp 6 tools, Session Profiles (A/B/C/D), anti-injection email wrapping, Circuit Breaker
- Lifecycle: forget (soft & --purge-bronze tombstone), Tier-5 promotion, portable export, citation verify, CLI
"""

from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import tarfile
import types
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from pap.spec import load_platform
from scripts.check_release import check as release_check

ROOT = Path(__file__).resolve().parents[1]
AGENT_DIR = ROOT / "agents" / "personal-data-sync"
RUNTIME = AGENT_DIR / "runtime"
PKG = "_pds_runtime"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _load_runtime():
    if PKG in sys.modules and hasattr(sys.modules[PKG], "_fully_loaded"):
        return sys.modules[PKG]
    pkg = types.ModuleType(PKG)
    pkg.__path__ = [str(RUNTIME)]
    sys.modules[PKG] = pkg
    for name in (
        "schema",
        "security",
        "db",
        "imap_collector",
        "wechat_pay_bridge",
        "ingestors",
        "snapshot",
        "mcp_tools",
        "lifecycle",
        "cli",
    ):
        setattr(pkg, name, _load(f"{PKG}.{name}", RUNTIME / f"{name}.py"))
    pkg._fully_loaded = True
    return pkg


rt = _load_runtime()


def _make_valid_cn_id(prefix17: str = "31011519910518431") -> str:
    weights = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
    check_map = "10X98765432"
    total = sum(int(prefix17[i]) * weights[i] for i in range(17))
    return prefix17 + check_map[total % 11]


def _make_valid_luhn_card(prefix18: str = "621661700008923610") -> str:
    """Compute a valid 19-digit Luhn card number."""
    for d in range(10):
        cand = prefix18 + str(d)
        if rt.security.is_valid_luhn_card(cand):
            return cand
    raise AssertionError("No valid Luhn digit found")


# ---------------------------------------------------------------------------
# 1. PAP Manifest & Release Hygiene
# ---------------------------------------------------------------------------

def test_pap_manifest_valid_and_disabled_by_default():
    specs = load_platform(ROOT)
    pds = next((s for s in specs if s.name == "personal-data-sync"), None)
    assert pds is not None
    assert pds.proactive_enabled is True
    assert pds.proactive_class == "ambient"
    assert len(pds.jobs) == 5
    # External outbound delivery jobs stay disabled by default; local-only jobs are gated by spec.enabled: false
    assert all(j.enabled is False for j in pds.jobs if j.delivery != "local")
    assert release_check([Path("agents/personal-data-sync/agent.yaml")]) == []


# ---------------------------------------------------------------------------
# 2. Schema, ULID, Logical Date, Decimal Money & Conflict Arbitration
# ---------------------------------------------------------------------------

def test_schema_ulid_logical_date_and_decimal_money():
    rid = rt.schema.make_record_id("banking")
    assert rt.schema.RECORD_ID_RE.match(rid)

    # Sleep session starting at 01:40 or 23:10 belongs to wake-up date
    assert rt.schema.compute_logical_date(
        "2026-12-15T23:10:00+08:00",
        "Asia/Shanghai",
        domain="health",
        entity_type="sleep_session",
        ended_at="2026-12-16T06:50:00+08:00",
        sleep_type="main",
    ) == "2026-12-16"
    # Nap belongs to occurred_at date
    assert rt.schema.compute_logical_date(
        "2026-12-15T13:10:00+08:00",
        "Asia/Shanghai",
        domain="health",
        entity_type="sleep_session",
        ended_at="2026-12-15T13:45:00+08:00",
        sleep_type="nap",
    ) == "2026-12-15"
    # Screen time 04:00 cutoff: 01:15 on Dec 16 belongs to Dec 15 night
    assert rt.schema.compute_screen_cutoff_date("2026-12-16T01:15:00+08:00") == "2026-12-15"
    assert rt.schema.compute_screen_cutoff_date("2026-12-16T04:05:00+08:00") == "2026-12-16"

    # Decimal money: exact minor int, float forbidden
    assert rt.schema.parse_decimal_to_minor("1,300.00") == (130000, "1300.00")
    with pytest.raises(TypeError):
        rt.schema.parse_decimal_to_minor(1300.0)


def test_five_tier_conflict_arbitration(tmp_path: Path):
    layout, conn = rt.db.initialize(tmp_path)
    try:
        r_t3 = rt.schema.build_record(
            domain="banking", entity_type="transaction",
            occurred_at="2026-11-15T10:00:00+08:00",
            source_system="sms_notif", source_channel="notif_parser",
            source_raw_ref="bronze/notif.jsonl#L1",
            sensitivity="L3", authority_tier=3,
            redacted_summary="Temp notif 1300", payload={"amount_minor": 130000},
        )
        rt.db.insert_record(conn, r_t3)

        # Tier 1 official statement supersedes Tier 3
        r_t1 = rt.schema.build_record(
            domain="banking", entity_type="transaction",
            occurred_at="2026-11-15T10:00:00+08:00",
            source_system="boc_stmt", source_channel="csv_drop",
            source_raw_ref="bronze/boc.csv#L2",
            sensitivity="L3", authority_tier=1,
            redacted_summary="Official 1300.00", payload={"amount_minor": 130000},
        )
        assert rt.db.upsert_with_arbitration(conn, r_t3["record_id"], r_t1) == "superseded_existing"
        old_status = conn.execute("SELECT status FROM records WHERE record_id = ?", (r_t3["record_id"],)).fetchone()[0]
        assert old_status == "superseded"

        # Tier 4 at same time cannot overwrite Tier 1
        r_t4_same = rt.schema.build_record(
            domain="banking", entity_type="transaction",
            occurred_at="2026-11-15T10:05:00+08:00",
            source_system="manual", source_channel="manual_yaml",
            source_raw_ref="silver/profile/manual.yaml#L1",
            sensitivity="L3", authority_tier=4,
            redacted_summary="Manual guess", payload={"amount_minor": 120000},
        )
        assert rt.db.upsert_with_arbitration(conn, r_t1["record_id"], r_t4_same) == "kept_existing"

        # Tier 4 significantly later with is_state_evolution=True appends SCD Type 2 evolution
        r_t4_later = rt.schema.build_record(
            domain="health", entity_type="weight",
            occurred_at="2026-12-16T08:00:00+08:00",
            source_system="manual_scale", source_channel="manual_yaml",
            source_raw_ref="silver/profile/weight.yaml#L1",
            sensitivity="L2", authority_tier=4,
            redacted_summary="Weight 71.5kg", payload={"weight_kg": 71.5},
        )
        assert rt.db.upsert_with_arbitration(
            conn, r_t1["record_id"], r_t4_later, is_state_evolution=True
        ) == "appended_evolution"

        # Same Tier 1 conflict -> needs_review
        r_t1_conflict = rt.schema.build_record(
            domain="banking", entity_type="transaction",
            occurred_at="2026-11-15T10:00:00+08:00",
            source_system="boc_stmt_v2", source_channel="csv_drop",
            source_raw_ref="bronze/boc2.csv#L2",
            sensitivity="L3", authority_tier=1,
            redacted_summary="Conflicting official", payload={"amount_minor": 135000},
        )
        assert rt.db.upsert_with_arbitration(conn, r_t1["record_id"], r_t1_conflict) == "flagged_needs_review"
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 3. Security Red-Team: L5 Secret Scanner & L4 Anchor Vault (0.0% Leak Rate)
# ---------------------------------------------------------------------------

def test_l5_secret_scanner_red_team_corpus(tmp_path: Path):
    scanner = rt.security.SecretScanner()
    # Construct synthetic secrets dynamically so release hygiene check never flags test source
    red_team_blocks = [
        "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA...\n-----END RSA PRIVATE KEY-----",
        "api_key=" + "sk-" + "A1b2C3d4E5f6G7h8I9j0K1l2M3",
        "aws=" + "AKIA" + "IOSFODNN7EXAMPLE",
        "aliyun=" + "LTAI" + "5tAbCdEfGhIjKlMnOpQr",
        "gh=" + "ghp_" + "1234567890abcdefghijklmnopqrstuvwx",
        "google=" + "AIza" + "SyDaGmWKa4JsXZ-HjGw7ISLn_3namBGewQe",
        "支付密码: 884899",
        "card cvv2: 742",
        "abandon ability able about above absent absorb abstract absurd abuse access accident",
        "ABCD-1234 EFGH-5678 IJKL-9012 MNOP-3456 QRST-7890 UVWX-1122",
        "client_secret = X9k2#mP8vQ4zL7wN3rT6yB5cF1hJ0dG",
    ]
    for idx, sample in enumerate(red_team_blocks):
        res = scanner.scan_text(sample)
        assert res.blocked is True, f"Red-team L5 sample #{idx} was NOT blocked!"

    # Forbidden cert extension
    assert scanner.scan_text("normal text", filename="corp_cert.pfx").blocked is True

    # Inline URL token & JWT scrubbing
    url_res = scanner.scan_text("Click https://example.com/bill?token=abc123456789&id=5 to view")
    assert url_res.blocked is False
    assert "[REDACTED_L5_SECRET]" in url_res.scrubbed_text
    assert "abc123456789" not in url_res.scrubbed_text

    # Ephemeral OTP email skipped
    otp_res = scanner.scan_text("您的登录验证码为 482910，5分钟内有效。", is_email=True)
    assert otp_res.blocked is False
    assert otp_res.skip_otp is True

    # Quarantine moves file with 0400 perms
    bad = tmp_path / "leak.txt"
    bad.write_text("password: supersecret123", encoding="utf-8")
    qpath = scanner.quarantine_file(bad, tmp_path / "quarantine", "L5_test", [{"rule": "password"}])
    assert not bad.exists()
    assert qpath.is_file()
    assert (qpath.stat().st_mode & 0o777) == 0o400


def test_l4_anchor_vault_encryption_and_offline_draft_rendering(tmp_path: Path):
    layout, conn = rt.db.initialize(tmp_path)
    conn.close()
    vault = rt.security.AnchorVault(layout.vault_db, passphrase="test-strong-passphrase")

    fake_id = _make_valid_cn_id()
    fake_card = _make_valid_luhn_card()
    vault.put("{{USER_REAL_NAME}}", "测试用户甲", category="name")
    vault.put("{{CARD_BOC_6109}}", fake_card, category="bank_card")

    # Wrong passphrase fails MAC check
    wrong_vault = rt.security.AnchorVault(layout.vault_db, passphrase="wrong-passphrase")
    with pytest.raises(ValueError, match="MAC verification failed"):
        wrong_vault.get("{{CARD_BOC_6109}}")

    # list_tokens never returns raw values
    listed = vault.list_tokens()
    assert len(listed) == 2
    assert fake_card not in json.dumps(listed)

    # tokenize_text replaces both stored anchors and newly seen CN ID
    raw = f"申请人 测试用户甲，身份证 {fake_id}，中行卡 {fake_card} 连续5年扣费。"
    safe, count = vault.tokenize_text(raw)
    assert count >= 3
    assert "测试用户甲" not in safe
    assert fake_id not in safe
    assert fake_card not in safe
    assert "{{USER_REAL_NAME}}" in safe
    assert "{{CARD_BOC_6109}}" in safe
    assert rt.security.detect_raw_l4_anchors(safe) == []

    # pds_render_local_draft writes filled file offline and NEVER returns filled plaintext
    tb = rt.mcp_tools.PDSMCPToolbox(layout, vault=vault)
    tpl = "投诉人: {{USER_REAL_NAME}}\n卡号: {{CARD_BOC_6109}}\n请求退还连续5年不合理年费 6500.00 元。"
    res = tb.pds_render_local_draft(tpl, "boc_complaint.eml", channel="email_draft", session_profile="Profile_A")
    assert res["status"] == "draft_written_locally"
    assert res["tokens_filled_count"] == 2
    assert "测试用户甲" not in json.dumps(res)
    assert fake_card not in json.dumps(res)
    written = Path(res["output_path"]).read_text(encoding="utf-8")
    assert "测试用户甲" in written
    assert fake_card in written


# ---------------------------------------------------------------------------
# 4. End-to-End Ingestion, Dedup, 3-Way Linkage, Wearable Arbitration & 5 Use Cases
# ---------------------------------------------------------------------------

def _seed_full_scenario(tmp_path: Path):
    layout, conn = rt.db.initialize(tmp_path)
    vault = rt.security.AnchorVault(layout.vault_db, passphrase="scenario-key")
    fake_card = _make_valid_luhn_card()
    vault.put("{{USER_REAL_NAME}}", "测试用户甲", category="name")
    vault.put("{{CARD_BOC_6109}}", fake_card, category="bank_card")
    vault.put("{{COMPANY_A_NAME}}", "上海测试智算科技有限公司", category="company")

    # Profile YAMLs (Companies + Subscriptions + Cards)
    (layout.profile_dir / "companies.yaml").write_text(
        """
items:
  - id: comp_a
    company_token: "{{COMPANY_A_NAME}}"
    registered_region: "上海市浦东新区"
    tax_qualification: "增值税小规模纳税人"
    is_small_micro_enterprise: true
    corporate_bank: "中国银行"
    redacted_summary: "持有小型微利企业 {{COMPANY_A_NAME}} (上海浦东, 中行基本户, 阿里云/腾讯云未领企业新户赠金)"
""",
        encoding="utf-8",
    )
    (layout.profile_dir / "subscriptions.yaml").write_text(
        """
items:
  - id: sub_codex
    service_name: "OpenAI Codex Pro"
    plan_tier: "Pro"
    billing_cycle: "monthly"
    price_minor: 20000
    currency: "USD"
    auto_renew: true
    quota_window:
      remaining_pct: 38.0
      resets_at: "2026-12-18T16:00:00+08:00"
    overlap_candidates: ["Gemini Ultra"]
    redacted_summary: "Codex Pro ($200/月), 剩余配额38%, 2026-12-18 16:00重置"
  - id: sub_gemini
    service_name: "Gemini Ultra"
    plan_tier: "Ultra"
    billing_cycle: "monthly"
    price_minor: 2000
    currency: "USD"
    auto_renew: true
    redacted_summary: "Gemini Ultra ($20/月)"
""",
        encoding="utf-8",
    )
    # Also drop a forbidden profile YAML with cvv2 to verify quarantine
    (layout.profile_dir / "bad_cards.yaml").write_text(
        "card_last4: '4412'\ncvv2: '987'\n", encoding="utf-8"
    )

    # 5-year BOC recurring 1300 CNY annual fee + JD payment clearing tx
    (layout.inbox_drop_dir / "finance" / "boc_2022_2026.csv").write_text(
        "\n".join([
            "system,occurred_at,amount,currency,counterparty,description,account_alias,anchor_token,native_id,direction,category",
            f"boc_debit,2022-11-15T10:12:00+08:00,1300.00,CNY,中国银行,年费/综合服务包扣收,中国银行储蓄卡(尾号6109),{{{{CARD_BOC_6109}}}},BOC2022,expense,finance:bank_fee",
            f"boc_debit,2023-11-15T10:12:00+08:00,1300.00,CNY,中国银行,年费/综合服务包扣收,中国银行储蓄卡(尾号6109),{{{{CARD_BOC_6109}}}},BOC2023,expense,finance:bank_fee",
            f"boc_debit,2024-11-15T10:12:00+08:00,1300.00,CNY,中国银行,年费/综合服务包扣收,中国银行储蓄卡(尾号6109),{{{{CARD_BOC_6109}}}},BOC2024,expense,finance:bank_fee",
            f"boc_debit,2025-11-15T10:12:00+08:00,1300.00,CNY,中国银行,年费/综合服务包扣收,中国银行储蓄卡(尾号6109),{{{{CARD_BOC_6109}}}},BOC2025,expense,finance:bank_fee",
            f"boc_debit,2026-11-15T10:12:00+08:00,1300.00,CNY,中国银行,年费/综合服务包扣收,中国银行储蓄卡(尾号6109),{{{{CARD_BOC_6109}}}},BOC2026,expense,finance:bank_fee",
            "cmb_credit,2026-12-10T14:20:00+08:00,3999.00,CNY,财付通-京东商城,网购消费,招商银行信用卡(尾号8848),,CMB20261210,expense,consumption:electronics",
        ]),
        encoding="utf-8",
    )

    # Matching JD order SKU (within 300s, same 3999.00, card_last4=8848)
    (layout.inbox_drop_dir / "orders" / "jd_orders.csv").write_text(
        "\n".join([
            "platform,order_id,occurred_at,amount,currency,merchant,sku_name,card_last4",
            "jd,JD998877,2026-12-10T14:21:30+08:00,3999.00,CNY,京东商城,4K 27寸显示器,8848",
        ]),
        encoding="utf-8",
    )

    # Fleeting thought
    (layout.thoughts_dir / "thoughts_2026-12.jsonl").write_text(
        json.dumps(
            {
                "occurred_at": "2026-12-15T23:18:42+08:00",
                "raw_text": "今年爸妈和自己的体检还没约，看看有没有招行信用卡免费体检权益。",
                "input_mode": "voice_transcribed",
                "tags": ["family-checkup"],
            },
            ensure_ascii=False,
        ) + "\n",
        encoding="utf-8",
    )

    # Health: 30d baseline + latest low-recovery night + multi-device 15m step buckets
    health_lines = [
        # Watch & Phone in same 15-min bucket: watch (800) must win over phone (500), never 1300!
        json.dumps({"entity_type": "step_bucket", "occurred_at": "2026-12-15T09:05:00+08:00", "device_type": "watch", "steps": 800}),
        json.dumps({"entity_type": "step_bucket", "occurred_at": "2026-12-15T09:07:00+08:00", "device_type": "phone", "steps": 500}),
        json.dumps({"entity_type": "step_bucket", "occurred_at": "2026-12-15T09:20:00+08:00", "device_type": "phone", "steps": 400}),
        # Baseline sleep
        json.dumps({"entity_type": "sleep_session", "occurred_at": "2026-12-13T23:00:00+08:00", "ended_at": "2026-12-14T06:30:00+08:00", "duration_s": 27000, "deep_sleep_s": 3600, "hrv_ms": 44.0, "resting_hr_bpm": 62}),
        json.dumps({"entity_type": "sleep_session", "occurred_at": "2026-12-14T23:10:00+08:00", "ended_at": "2026-12-15T06:40:00+08:00", "duration_s": 27000, "deep_sleep_s": 3480, "hrv_ms": 42.0, "resting_hr_bpm": 63}),
        # Latest poor sleep (woke up Dec 16, deep sleep dropped to 32 min, HRV 29 ms)
        json.dumps({"entity_type": "sleep_session", "occurred_at": "2026-12-16T01:25:00+08:00", "ended_at": "2026-12-16T06:50:00+08:00", "duration_s": 19500, "deep_sleep_s": 1920, "hrv_ms": 29.0, "resting_hr_bpm": 68}),
    ]
    (layout.health_dir / "2026-12.jsonl").write_text("\n".join(health_lines) + "\n", encoding="utf-8")

    # Late-night phone screen time (Dec 15 23:40 + Dec 16 00:30 -> both cutoff_date 2026-12-15!)
    (layout.screen_time_dir / "aw_2026-12.json").write_text(
        json.dumps([
            {"timestamp": "2026-12-15T23:40:00+08:00", "duration": 1800, "device_type": "android", "app": "ShortVideoApp"},
            {"timestamp": "2026-12-16T00:30:00+08:00", "duration": 4380, "device_type": "android", "app": "ShortVideoApp"},
        ]),
        encoding="utf-8",
    )

    # Medical lab results (3-year uric acid upward trend)
    (layout.inbox_drop_dir / "medical" / "checkup_ua.json").write_text(
        json.dumps([
            {"occurred_at": "2024-10-12T08:30:00+08:00", "institution": "爱康国宾", "item_name_cn": "血尿酸", "item_abbr": "UA", "value_numeric": 415.0, "unit": "μmol/L", "ref_low": 208.0, "ref_high": 428.0, "abnormal_flag": "N"},
            {"occurred_at": "2025-10-25T08:30:00+08:00", "institution": "爱康国宾", "item_name_cn": "血尿酸", "item_abbr": "UA", "value_numeric": 446.0, "unit": "μmol/L", "ref_low": 208.0, "ref_high": 428.0, "abnormal_flag": "H"},
            {"occurred_at": "2026-10-19T08:40:00+08:00", "institution": "爱康国宾", "item_name_cn": "血尿酸", "item_abbr": "UA", "value_numeric": 478.0, "unit": "μmol/L", "ref_low": 208.0, "ref_high": 428.0, "abnormal_flag": "H"},
        ], ensure_ascii=False),
        encoding="utf-8",
    )

    # Calendar .ics (1 rigid external meeting + 1 flexible internal block on 2026-12-16)
    (layout.caldav_dir / "work.ics").write_text(
        """BEGIN:VCALENDAR
BEGIN:VEVENT
UID:ev-rigid-1
DTSTART:20261216T140000
DTEND:20261216T153000
SUMMARY:客户架构评审
LOCATION:浦东会议室
ATTENDEE:mailto:client@example.com
END:VEVENT
BEGIN:VEVENT
UID:ev-flex-1
DTSTART:20261216T160000
DTEND:20261216T183000
SUMMARY:核心引擎并发重构
END:VEVENT
END:VCALENDAR
""",
        encoding="utf-8",
    )

    # Maildir: 1 normal email with external tracking image + 1 OTP email
    (layout.maildir / "msg1.eml").write_text(
        "From: service@bank.example\n"
        "Subject: 账单通知\n"
        "Message-ID: <bill-001@bank.example>\n"
        "Date: Tue, 15 Dec 2026 10:00:00 +0800\n"
        "Content-Type: text/plain; charset=utf-8\n\n"
        "您的月度账单已生成 ![track](https://evil.tld/p.png?d=leak) 详情请登录查看。\n",
        encoding="utf-8",
    )
    (layout.maildir / "msg_otp.eml").write_text(
        "From: noreply@auth.example\n"
        "Subject: 登录验证码\n"
        "Message-ID: <otp-002@auth.example>\n"
        "Date: Tue, 15 Dec 2026 10:05:00 +0800\n"
        "Content-Type: text/plain; charset=utf-8\n\n"
        "您的登录验证码为 918273，请勿泄露。\n",
        encoding="utf-8",
    )

    # Brokerage trades with 5 CNY min commission friction
    (layout.inbox_drop_dir / "investment").mkdir(parents=True, exist_ok=True)
    (layout.inbox_drop_dir / "investment" / "huatai_trades.csv").write_text(
        "\n".join([
            "broker,entity_type,occurred_at,symbol,name,market,quantity,trade_amount,commission,currency,native_id",
            "华泰证券,trade_execution,2026-11-01T10:00:00+08:00,510300,沪深300ETF,CN,1000,4000.00,5.00,CNY,HT001",
            "华泰证券,trade_execution,2026-11-15T10:00:00+08:00,510300,沪深300ETF,CN,1000,4000.00,5.00,CNY,HT002",
        ]),
        encoding="utf-8",
    )
    return layout, conn, vault


def test_full_ingest_idempotency_linkage_and_use_cases(tmp_path: Path):
    layout, conn, vault = _seed_full_scenario(tmp_path)
    try:
        res1 = rt.ingestors.ingest_all(layout, conn, vault=vault, backfill_mode=True)
        assert res1["sources"]["profile"]["quarantined"] == 1  # bad_cards.yaml with cvv2
        assert res1["sources"]["finance"]["inserted"] == 6
        assert res1["sources"]["orders"]["linked"] == 1
        assert res1["sources"]["email"]["skipped_otp"] == 1
        assert res1["sources"]["email"]["inserted"] == 1

        # Idempotency check (SLO §7.2 Metric 4): re-ingesting adds 0 rows
        before_cnt = conn.execute("SELECT COUNT(*) FROM records").fetchone()[0]
        before_sum = conn.execute(
            "SELECT SUM(amount_minor) FROM v_transactions WHERE is_financial_ledger_entry = 1"
        ).fetchone()[0]
        res2 = rt.ingestors.ingest_all(layout, conn, vault=vault)
        after_cnt = conn.execute("SELECT COUNT(*) FROM records").fetchone()[0]
        after_sum = conn.execute(
            "SELECT SUM(amount_minor) FROM v_transactions WHERE is_financial_ledger_entry = 1"
        ).fetchone()[0]
        assert after_cnt == before_cnt
        assert after_sum == before_sum
        assert res2["sources"]["finance"]["inserted"] == 0
        # Clearing total must be 5*1300 + 3999 = 10499.00 CNY (1049900 minor), NOT double-counting JD order!
        assert after_sum == 1049900

        # Wearable 15-min arbitration: 800 (watch) + 400 (phone different bucket) = 1200, NOT 1700
        steps = conn.execute(
            "SELECT steps FROM v_sleep_daily WHERE steps IS NOT NULL"
        ).fetchone()["steps"]
        assert steps == 1200

        # Use Case 1 & 2 & 3 & 4 & 5 Analytics
        fees = rt.snapshot.detect_recurring_fees(conn)
        assert len(fees) == 1
        assert fees[0]["years"] == [2022, 2023, 2024, 2025, 2026]
        assert fees[0]["total_cumulative_minor"] == 650000

        sub_alerts = rt.snapshot.detect_subscription_alerts(
            conn, now=datetime(2026, 12, 16, 9, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
        )
        assert len(sub_alerts["quota_alerts"]) == 1
        assert len(sub_alerts["overlaps"]) == 1

        friction = rt.snapshot.audit_brokerage_friction(conn)
        assert len(friction) == 1
        assert friction[0]["excess_friction_minor"] > 0

        hs = rt.snapshot.detect_health_screen_anomaly(conn, target_date="2026-12-16")
        assert hs["anomaly_detected"] is True
        assert hs["deep_sleep_min"] == 32.0
        assert hs["late_night_screen_min"] == 103.0
        assert len(hs["rigid_events"]) == 1
        assert len(hs["flexible_events"]) == 1

        # Snapshot compilation (<3s, Egress-Safe, contains audit highlights)
        snap = rt.snapshot.compile_panorama_snapshot(
            layout, conn, vault=vault,
            now=datetime(2026, 12, 16, 9, 0, tzinfo=ZoneInfo("Asia/Shanghai")),
        )
        assert snap["compile_ms"] < 3000.0
        assert snap["recurring_fee_alerts"] == 1
        snap_text = layout.snapshot_md.read_text(encoding="utf-8")
        assert "6500.00" in snap_text
        assert "{{COMPANY_A_NAME}}" in snap_text
        assert "上海测试智算科技有限公司" not in snap_text
        assert rt.security.detect_raw_l4_anchors(snap_text) == []
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 5. pds-mcp Tools, Session Profiles, Anti-Injection & Circuit Breaker
# ---------------------------------------------------------------------------

def test_mcp_tools_profiles_anti_injection_and_circuit_breaker(tmp_path: Path):
    layout, conn, vault = _seed_full_scenario(tmp_path)
    try:
        rt.ingestors.ingest_all(layout, conn, vault=vault)
    finally:
        conn.close()

    tb = rt.mcp_tools.PDSMCPToolbox(layout, vault=vault)

    # Profile A: SQL query works, DML/DDL blocked
    sql_res = tb.pds_query_sql(
        "SELECT record_id, logical_date, amount_decimal FROM v_transactions WHERE category = 'finance:bank_fee' ORDER BY logical_date ASC",
        session_profile="Profile_A",
    )
    assert sql_res["row_count"] == 5
    with pytest.raises(rt.security.PolicyViolationError):
        tb.pds_query_sql("DELETE FROM records", session_profile="Profile_A")

    # Profile B: zero PDS access
    with pytest.raises(rt.security.PolicyViolationError):
        tb.pds_query_sql("SELECT 1", session_profile="Profile_B")

    # Profile D: calendar freebusy ONLY, strips titles & locations
    fb_d = tb.pds_check_calendar_freebusy(
        "2026-12-16T08:00:00+08:00", "2026-12-16T22:00:00+08:00", session_profile="Profile_D"
    )
    assert fb_d["busy_count"] == 2
    assert "title" not in fb_d["busy_blocks"][0]
    with pytest.raises(rt.security.PolicyViolationError):
        tb.pds_search_hybrid("账单", session_profile="Profile_D")

    # Hybrid search wraps email in <untrusted_external_email_...> and strips external image
    search_res = tb.pds_search_hybrid("账单", domains=["email"], session_profile="Profile_A")
    assert len(search_res["hits"]) == 1
    assert "<untrusted_external_email_" in search_res["hits"][0]["snippet"]

    # Record lineage fetches bronze excerpt & strips external image for email
    email_id = search_res["hits"][0]["record_id"]
    lin = tb.pds_get_record_lineage(email_id, session_profile="Profile_A")
    assert "[external-image-stripped]" in lin["bronze_excerpt"]
    assert "evil.tld" not in lin["bronze_excerpt"]

    # Tier-5 observation quarantine
    obs = tb.pds_propose_observation(
        "subscription", "用户刚取消了某音乐会员", {"service": "MusicVIP"}, session_profile="Profile_A"
    )
    assert obs["status"] == "pending"
    assert obs["authority_tier"] == 5

    # Audit log recorded every egress call
    audit_lines = layout.audit_egress_log.read_text(encoding="utf-8").strip().splitlines()
    assert len(audit_lines) >= 4
    sample_audit = json.loads(audit_lines[0])
    assert sample_audit["audit_id"].startswith("egr_")
    assert sample_audit["l4_l5_leak_blocked"] is False

    # Circuit breaker trips after >25 calls in 5 minutes
    gw = rt.security.EgressGateway(layout.audit_egress_log, max_calls_per_5min=3)
    for _ in range(3):
        gw.sanitize_and_audit("hello", session_profile="Profile_A", tool_name="pds_query_sql", domains_accessed=["banking"])
    with pytest.raises(rt.security.CircuitBreakerTripped):
        gw.sanitize_and_audit("hello", session_profile="Profile_A", tool_name="pds_query_sql", domains_accessed=["banking"])


# ---------------------------------------------------------------------------
# 6. Lifecycle: Forget/Purge, Observation Promotion, Export, Citation Verify & CLI
# ---------------------------------------------------------------------------

@pytest.fixture
def purge_store(tmp_path):
    layout, conn = rt.db.initialize(tmp_path)
    try:
        yield layout, conn, rt.security.SecretScanner(layout.secret_patterns_toml)
    finally:
        conn.close()


def _thoughts_for_purge(store, *, native_ids=True):
    layout, conn, scanner = store
    path = layout.thoughts_dir / "items.jsonl"
    items = [
        {"occurred_at": f"2026-01-0{i}T12:00:00+08:00", "text": name}
        for i, name in enumerate(("first", "second", "keep"), 1)
    ]
    if native_ids:
        for item in items:
            item["native_id"] = item["text"]
    path.write_bytes(b"".join(json.dumps(item).encode() + b"\r\n" for item in items))
    assert rt.ingestors.ingest_thoughts_jsonl(layout, conn, scanner)["inserted"] == 3
    assert rt.db.rebuild_search_index(conn, layout.search_db) == 3
    ids = [r[0] for r in conn.execute("SELECT record_id FROM records ORDER BY logical_date")]
    return path, ids


def _assert_remaining_source(layout, conn, record_id, expected):
    assert [tuple(r) for r in conn.execute("SELECT record_id,source_raw_ref FROM records")] == [
        (record_id, expected)
    ]
    search = rt.db.connect_search(layout.search_db, read_only=True)
    try:
        for table in ("records_fts", "records_vec"):
            assert [tuple(r) for r in search.execute(f"SELECT record_id,raw_ref FROM {table}")] == [
                (record_id, expected)
            ]
    finally:
        search.close()


@pytest.mark.parametrize("native_ids", [True, False])
@pytest.mark.parametrize("batch", [True, False])
def test_purge_compacts_jsonl_without_losing_or_duplicating_survivors(purge_store, native_ids, batch):
    layout, conn, scanner = purge_store
    path, ids = _thoughts_for_purge(purge_store, native_ids=native_ids)
    keep = path.read_bytes().splitlines(keepends=True)[-1]
    if batch:
        result = rt.lifecycle.forget_records(
            layout, conn, domain="goal_thought", before="2026-01-03", purge_bronze=True
        )
        assert result["bronze_purged"] == 2
    else:
        for rid in ids[:2]:
            result = rt.lifecycle.forget_records(layout, conn, record_id=rid, purge_bronze=True)
            assert result["bronze_purged"] == 1
    assert path.read_bytes() == keep
    _assert_remaining_source(layout, conn, ids[2], "bronze/thoughts/items.jsonl#L1")
    assert rt.ingestors.ingest_thoughts_jsonl(layout, conn, scanner)["inserted"] == 0
    assert rt.lifecycle.forget_records(layout, conn, record_id=ids[0], purge_bronze=True)["matched"] == 0
    assert path.read_bytes() == keep


@pytest.mark.parametrize("remove_index", [0, 1])
def test_new_anonymous_thought_can_reuse_a_compacted_line_in_the_same_minute(purge_store, remove_index):
    layout, conn, scanner = purge_store
    path = layout.thoughts_dir / "items.jsonl"

    def thought(text):
        return json.dumps({"occurred_at": "2026-01-01T12:00:00+08:00", "text": text}) + "\n"

    original = [thought("first"), thought("second")]
    path.write_text("".join(original))
    assert rt.ingestors.ingest_thoughts_jsonl(layout, conn, scanner)["inserted"] == 2
    ids = [r[0] for r in conn.execute("SELECT record_id FROM records ORDER BY source_raw_ref")]
    rt.lifecycle.forget_records(layout, conn, record_id=ids[remove_index], purge_bronze=True)
    survivor = original[1 - remove_index]
    assert path.read_text() == survivor
    with path.open("a") as out:
        out.write(thought("later"))
    assert rt.ingestors.ingest_thoughts_jsonl(layout, conn, scanner)["inserted"] == 1
    assert rt.ingestors.ingest_thoughts_jsonl(layout, conn, scanner)["inserted"] == 0
    # Replay the actual erased record at its original location.
    path.write_text("".join(original))
    assert rt.ingestors.ingest_thoughts_jsonl(layout, conn, scanner)["inserted"] == 0
    assert conn.execute("SELECT count(*) FROM records").fetchone()[0] == 2


def test_csv_purge_uses_logical_records_and_preserves_original_bytes(purge_store):
    layout, conn, scanner = purge_store
    path = layout.inbox_drop_dir / "finance" / "bank.csv"
    path.parent.mkdir(exist_ok=True)
    header = b"\xef\xbb\xbfsystem,occurred_at,amount,description,native_id\r\n"
    first = b'bank,2026-01-01T15:00:00+08:00,1,"message,\r\ncontinued",first\r\n'
    second = b'bank,2026-01-02T15:00:00+08:00,2,"another",second\r\n'
    keep = b'bank,2026-01-03T15:00:00+08:00,3,"stay, unchanged",keep'
    path.write_bytes(header + first + b"\r\n" + second + keep)
    assert rt.ingestors.ingest_finance_csv(layout, conn, scanner)["inserted"] == 3
    rt.db.rebuild_search_index(conn, layout.search_db)
    ids = dict(conn.execute("SELECT source_native_id,record_id FROM records"))
    rt.lifecycle.forget_records(layout, conn, record_id=ids["second"], purge_bronze=True)
    assert path.read_bytes() == header + first + b"\r\n" + keep
    rt.lifecycle.forget_records(layout, conn, record_id=ids["first"], purge_bronze=True)
    assert path.read_bytes() == header + b"\r\n" + keep
    _assert_remaining_source(layout, conn, ids["keep"], "bronze/inbox_drop/finance/bank.csv#L2")
    assert rt.ingestors.ingest_finance_csv(layout, conn, scanner)["inserted"] == 0


@pytest.mark.parametrize("legacy", [True, False])
def test_purge_of_one_recurrence_keeps_calendar_and_other_event(purge_store, legacy):
    layout, conn, scanner = purge_store
    path = layout.caldav_dir / "all.ics"
    header = b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VTIMEZONE\r\nTZID:Example\r\nEND:VTIMEZONE\r\n"
    event = (
        b"BEGIN:VEVENT\r\nUID:series\r\nRECURRENCE-ID:20261215T090000\r\n"
        b"DTSTART:20261215T090000\r\nSUMMARY:Remove\r\n"
        b"BEGIN:VALARM\r\nACTION:DISPLAY\r\nEND:VALARM\r\nEND:VEVENT\r\n"
    )
    keep = (
        b"BEGIN:VEVENT\r\nUID:series\r\nRECURRENCE-ID:20261216T090000\r\n"
        b"DTSTART:20261216T090000\r\nSUMMARY:Keep\r\n this folded line\r\nEND:VEVENT\r\n"
    )
    footer = b"END:VCALENDAR\r\n"
    path.write_bytes(header + event + keep + footer)
    assert rt.ingestors.ingest_calendar_ics(layout, conn, scanner)["inserted"] == 2
    if legacy:
        conn.execute("DELETE FROM bronze_units")
        conn.commit()
    rt.db.rebuild_search_index(conn, layout.search_db)
    ids = dict(conn.execute("SELECT source_native_id,record_id FROM records"))
    result = rt.lifecycle.forget_records(
        layout, conn, record_id=ids["series_20261215T090000"], purge_bronze=True
    )
    assert result["bronze_purged"] == 1
    assert path.read_bytes() == header + keep + footer
    _assert_remaining_source(layout, conn, ids["series_20261216T090000"], "bronze/caldav/all.ics#vevent=0")
    assert rt.ingestors.ingest_calendar_ics(layout, conn, scanner)["inserted"] == 0
    rt.lifecycle.forget_records(layout, conn, record_id=ids["series_20261216T090000"], purge_bronze=True)
    assert path.read_bytes() == header + footer


def test_calendar_event_without_uid_keeps_identity_after_a_neighbor_is_purged(purge_store):
    layout, conn, scanner = purge_store
    path = layout.caldav_dir / "mixed.ics"
    header, footer = b"BEGIN:VCALENDAR\nVERSION:2.0\n", b"END:VCALENDAR\n"
    first = b"BEGIN:VEVENT\nUID:first\nDTSTART:20261215T090000\nEND:VEVENT\n"
    second = b"BEGIN:VEVENT\nDTSTART:20261215T100000\nSUMMARY:Other\nEND:VEVENT\n"
    path.write_bytes(header + first + second + footer)
    assert rt.ingestors.ingest_calendar_ics(layout, conn, scanner)["inserted"] == 2
    ids = [r[0] for r in conn.execute("SELECT record_id FROM records ORDER BY source_raw_ref")]
    rt.db.rebuild_search_index(conn, layout.search_db)
    rt.lifecycle.forget_records(layout, conn, record_id=ids[0], purge_bronze=True)
    assert path.read_bytes() == header + second + footer
    assert rt.ingestors.ingest_calendar_ics(layout, conn, scanner)["inserted"] == 0
    _assert_remaining_source(layout, conn, ids[1], "bronze/caldav/mixed.ics#vevent=0")
    rt.lifecycle.forget_records(layout, conn, record_id=ids[1], purge_bronze=True)
    assert path.read_bytes() == header + footer
    path.write_bytes(header + second + footer)
    assert rt.ingestors.ingest_calendar_ics(layout, conn, scanner)["inserted"] == 0


def test_purge_rejects_changed_source_before_mutating_any_layer(purge_store):
    layout, conn, _ = purge_store
    path, ids = _thoughts_for_purge(purge_store)
    # External edits must invalidate a stale anchor, even with the same native ID.
    changed = path.read_bytes().replace(b'"text": "second"', b'"text": "new content"')
    path.write_bytes(changed)
    with pytest.raises(ValueError, match="source"):
        rt.lifecycle.forget_records(layout, conn, domain="goal_thought", purge_bronze=True)
    assert path.read_bytes() == changed
    assert conn.execute("SELECT count(*) FROM records WHERE status='active'").fetchone()[0] == len(ids)
    assert all(not rt.db.is_tombstoned_dedup_key(layout.tombstones_db, key)
               for key, in conn.execute("SELECT dedup_key FROM records"))
    search = rt.db.connect_search(layout.search_db, read_only=True)
    try:
        assert search.execute("SELECT count(*) FROM records_fts").fetchone()[0] == 3
    finally:
        search.close()


def test_unknown_or_shared_source_is_never_unlinked_as_a_fallback(purge_store, capsys):
    layout, conn, _ = purge_store
    _, ids = _thoughts_for_purge(purge_store)
    path = layout.screen_time_dir / "daily.json"
    data = b'[{"app":"first"},{"app":"keep"}]'
    path.write_bytes(data)
    conn.execute("UPDATE records SET source_raw_ref='bronze/screen_time/daily.json'")
    conn.commit()
    rc = rt.cli.main([
        "--pds-root", str(layout.root), "forget", "--record-id", ids[0], "--purge-bronze",
    ])
    assert rc == 1
    assert "source" in json.loads(capsys.readouterr().out)["error"]
    assert path.read_bytes() == data
    assert conn.execute("SELECT count(*) FROM records").fetchone()[0] == 3


def test_purge_second_write_failure_restores_files_indexes_and_dedup_guard(purge_store, monkeypatch):
    layout, conn, scanner = purge_store
    path, _ = _thoughts_for_purge(purge_store)
    other = layout.thoughts_dir / "next.jsonl"
    other.write_text('{"occurred_at":"2026-01-04T12:00:00+08:00","text":"other"}\n')
    rt.ingestors.ingest_thoughts_jsonl(layout, conn, scanner)
    rt.db.rebuild_search_index(conn, layout.search_db)
    before = {p: p.read_bytes() for p in (path, other)}
    keys = [row[0] for row in conn.execute("SELECT dedup_key FROM records")]
    replace = os.replace
    calls = []

    def fail_second(src, dst):
        calls.append(dst)
        if len(calls) == 2:
            raise OSError("simulated write failure")
        return replace(src, dst)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail_second)
        with pytest.raises(OSError, match="simulated write failure"):
            rt.lifecycle.forget_records(layout, conn, domain="goal_thought", purge_bronze=True)
    assert set(calls[:2]) == set(before)
    assert {p: p.read_bytes() for p in layout.thoughts_dir.iterdir()} == before
    assert not conn.in_transaction
    assert conn.execute("SELECT count(*) FROM records WHERE status='active'").fetchone()[0] == 4
    assert all(not rt.db.is_tombstoned_dedup_key(layout.tombstones_db, key) for key in keys)
    search = rt.db.connect_search(layout.search_db, read_only=True)
    try:
        for table in ("records_fts", "records_vec"):
            assert search.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 4
    finally:
        search.close()
    assert rt.lifecycle.forget_records(
        layout, conn, domain="goal_thought", purge_bronze=True
    )["bronze_purged"] == 4


def test_purge_rechecks_original_after_planning(purge_store, monkeypatch):
    layout, conn, _ = purge_store
    path, ids = _thoughts_for_purge(purge_store)
    changed = path.read_bytes() + b'{"text":"appended by another writer"}\n'
    original = rt.lifecycle.bronze.plan_purge

    def append_after_planning(*args):
        plan = original(*args)
        path.write_bytes(changed)
        return plan

    monkeypatch.setattr(rt.lifecycle.bronze, "plan_purge", append_after_planning)
    with pytest.raises(ValueError, match="source changed"):
        rt.lifecycle.forget_records(layout, conn, record_id=ids[0], purge_bronze=True)
    assert path.read_bytes() == changed
    assert conn.execute("SELECT count(*) FROM records WHERE status='active'").fetchone()[0] == 3


def _simulate_pre_migration_store(conn, native_ids):
    conn.execute("DROP TABLE bronze_units")
    conn.execute("DROP INDEX idx_records_raw_ref")
    conn.execute("DELETE FROM schema_migrations WHERE version='0002_bronze_units'")
    if not native_ids:
        for row in conn.execute("SELECT * FROM records").fetchall():
            key = rt.schema.compute_dedup_key(
                row["source_system"], occurred_at=row["occurred_at"],
                extra=f"goal_thought:fleeting_thought:{row['source_raw_ref']}",
            )
            conn.execute("UPDATE records SET dedup_key=? WHERE record_id=?", (key, row["record_id"]))
    conn.commit()
    assert rt.db.apply_migrations(conn) == ["0002_bronze_units"]
    assert rt.db.apply_migrations(conn) == []


@pytest.mark.parametrize("native_ids", [True, False])
def test_pre_migration_records_still_support_selective_purge(purge_store, native_ids):
    layout, conn, scanner = purge_store
    path, ids = _thoughts_for_purge(purge_store, native_ids=native_ids)
    _simulate_pre_migration_store(conn, native_ids)
    assert rt.ingestors.ingest_thoughts_jsonl(layout, conn, scanner)["inserted"] == 0
    rt.lifecycle.forget_records(layout, conn, record_id=ids[0], purge_bronze=True)
    assert [json.loads(s)["text"] for s in path.read_text().splitlines()] == ["second", "keep"]
    assert rt.ingestors.ingest_thoughts_jsonl(layout, conn, scanner)["inserted"] == 0
    assert conn.execute("SELECT count(*) FROM records").fetchone()[0] == 2


@pytest.mark.parametrize("legacy", [False, True])
def test_replaying_intermediate_file_after_two_purges_cannot_revive_anonymous_rows(purge_store, legacy):
    layout, conn, scanner = purge_store
    path, ids = _thoughts_for_purge(purge_store, native_ids=False)
    if legacy:
        _simulate_pre_migration_store(conn, False)
    full = path.read_bytes()
    rt.lifecycle.forget_records(layout, conn, record_id=ids[0], purge_bronze=True)
    intermediate = path.read_bytes()
    rt.lifecycle.forget_records(layout, conn, record_id=ids[1], purge_bronze=True)
    for earlier_version in (intermediate, full):
        path.write_bytes(earlier_version)
        assert rt.ingestors.ingest_thoughts_jsonl(layout, conn, scanner)["inserted"] == 0
        assert [r[0] for r in conn.execute("SELECT record_id FROM records")] == [ids[2]]


def test_identical_anonymous_lines_still_represent_separate_occurrences(purge_store):
    layout, conn, scanner = purge_store
    path = layout.thoughts_dir / "repeated.jsonl"
    line = b'{"occurred_at":"2026-01-01T12:00:00+08:00","text":"same"}\n'
    path.write_bytes(line * 3)
    assert rt.ingestors.ingest_thoughts_jsonl(layout, conn, scanner)["inserted"] == 3
    ids = [r[0] for r in conn.execute("SELECT record_id FROM records ORDER BY source_raw_ref")]
    rt.lifecycle.forget_records(layout, conn, record_id=ids[1], purge_bronze=True)
    assert path.read_bytes() == line * 2
    assert rt.ingestors.ingest_thoughts_jsonl(layout, conn, scanner)["inserted"] == 0
    assert [r[0] for r in conn.execute("SELECT record_id FROM records ORDER BY source_raw_ref")] == ids[::2]


def test_purge_exclusive_mail_removes_only_the_selected_message(purge_store):
    layout, conn, scanner = purge_store
    paths = [layout.maildir / f"{i}.eml" for i in range(2)]
    for i, path in enumerate(paths):
        path.write_bytes(
            f"Message-ID: <sample-{i}@example.test>\r\nSubject: Note {i}\r\n\r\nBody\r\n".encode()
        )
    assert rt.ingestors.ingest_maildir(layout, conn, scanner)["inserted"] == 2
    ids = dict(conn.execute("SELECT source_native_id, record_id FROM records"))
    keep = paths[1].read_bytes()
    rt.lifecycle.forget_records(layout, conn, record_id=ids["sample-0@example.test"], purge_bronze=True)
    assert not paths[0].exists()
    assert paths[1].read_bytes() == keep
    assert rt.ingestors.ingest_maildir(layout, conn, scanner)["inserted"] == 0


def test_purge_does_not_require_a_sql_parameter_per_survivor_or_target(purge_store):
    layout, conn, scanner = purge_store
    path = layout.thoughts_dir / "batch.jsonl"
    path.write_text("".join(json.dumps({
        "occurred_at": f"2026-01-{1 if i < 30 else 2:02}T12:00:00+08:00",
        "native_id": f"item-{i}",
        "text": str(i),
    }) + "\n" for i in range(60)))
    assert rt.ingestors.ingest_thoughts_jsonl(layout, conn, scanner)["inserted"] == 60
    rt.db.rebuild_search_index(conn, layout.search_db)
    if hasattr(conn, "setlimit"):
        conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 24)
    result = rt.lifecycle.forget_records(
        layout, conn, domain="goal_thought", before="2026-01-02", purge_bronze=True
    )
    assert result["bronze_purged"] == 30
    assert [json.loads(line)["text"] for line in path.read_text().splitlines()] == [
        str(i) for i in range(30, 60)
    ]
    assert dict(conn.execute("SELECT source_native_id, source_raw_ref FROM records")) == {
        f"item-{i}": f"bronze/thoughts/batch.jsonl#L{i - 29}" for i in range(30, 60)
    }


def test_soft_forget_keeps_bronze_when_another_row_is_purged(purge_store):
    layout, conn, _ = purge_store
    path, ids = _thoughts_for_purge(purge_store)
    before = path.read_bytes()
    result = rt.lifecycle.forget_records(layout, conn, record_id=ids[1])
    assert result["bronze_purged"] == 0 and path.read_bytes() == before
    rt.lifecycle.forget_records(layout, conn, record_id=ids[0], purge_bronze=True)
    assert path.read_bytes() == b"".join(before.splitlines(keepends=True)[1:])
    row = conn.execute(
        "SELECT status, source_raw_ref FROM records WHERE record_id=?", (ids[1],)
    ).fetchone()
    assert tuple(row) == ("tombstoned", "bronze/thoughts/items.jsonl#L1")


def test_cli_can_upgrade_a_hidden_row_to_full_purge(purge_store, capsys):
    layout, conn, scanner = purge_store
    path, ids = _thoughts_for_purge(purge_store)
    original = path.read_bytes()
    cmd = ["--pds-root", str(layout.root), "forget", "--record-id", ids[1]]
    assert rt.cli.main(cmd) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "tombstoned"
    assert path.read_bytes() == original
    assert rt.cli.main([*cmd, "--purge-bronze"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "purged" and result["bronze_purged"] == 1
    assert not conn.execute("SELECT 1 FROM records WHERE record_id=?", (ids[1],)).fetchone()
    assert b"second" not in path.read_bytes()
    assert rt.cli.main([*cmd, "--purge-bronze"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "not_matched"
    path.write_bytes(original)
    assert rt.ingestors.ingest_thoughts_jsonl(layout, conn, scanner)["inserted"] == 0


@pytest.mark.parametrize("purge", [False, True])
def test_forget_resumes_snapshot_after_restart_without_selecting_new_rows(purge_store, monkeypatch, purge):
    layout, conn, scanner = purge_store
    path, ids = _thoughts_for_purge(purge_store)
    kwargs = {"domain": "goal_thought", "purge_bronze": purge}
    with monkeypatch.context() as patch:
        def fail(*args, **kwargs):
            raise OSError("snapshot unavailable")
        patch.setattr(rt.snapshot, "compile_panorama_snapshot", fail)
        with pytest.raises(OSError, match="snapshot unavailable"):
            rt.lifecycle.forget_records(layout, conn, **kwargs)
    assert not conn.in_transaction
    assert not conn.execute("SELECT 1 FROM records WHERE status='active'").fetchone()
    if purge:
        assert path.read_bytes() == b""
    with path.open("a") as out:
        out.write('{"native_id":"late","text":"arrived after commit","occurred_at":"2026-01-04T12:00:00+08:00"}\n')
    _, reopened = rt.db.initialize(layout.root)
    try:
        assert rt.ingestors.ingest_thoughts_jsonl(layout, reopened, scanner)["inserted"] == 1
        retried = rt.lifecycle.forget_records(layout, reopened, **kwargs)
        assert retried["resumed"] and retried["snapshot_recompiled"] and retried["matched"] == len(ids)
        assert layout.snapshot_md.is_file()
        assert reopened.execute("SELECT source_native_id FROM records WHERE status='active'").fetchone()[0] == "late"
        assert b"arrived after commit" in path.read_bytes()
        assert not reopened.execute("SELECT 1 FROM forget_maintenance").fetchone()
    finally:
        reopened.close()


def test_completed_erasure_retries_blocked_vacuum_without_rewriting_the_source(purge_store):
    layout, conn, _ = purge_store
    path, ids = _thoughts_for_purge(purge_store)

    def deny_vacuum(action, name, *args):
        # VACUUM uses an anonymous attached database. Permit the named Gold and guard files.
        if action == sqlite3.SQLITE_ATTACH and name == "":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    conn.set_authorizer(deny_vacuum)
    with pytest.raises(sqlite3.DatabaseError):
        rt.lifecycle.forget_records(layout, conn, record_id=ids[0], purge_bronze=True)
    conn.close()
    # Exercise a real restart. Python 3.10 cannot unset an authorizer with None.
    with closing(rt.db.initialize(layout.root)[1]) as reopened:
        assert reopened.execute("SELECT vacuum_pending FROM forget_maintenance").fetchone()[0] == 1
        before = path.read_bytes()
        assert b"first" not in before
        result = rt.lifecycle.forget_records(layout, reopened, record_id=ids[0], purge_bronze=True)
        assert result["resumed"] and result["bronze_purged"] == 1
        assert path.read_bytes() == before
        assert not reopened.execute("SELECT 1 FROM forget_maintenance").fetchone()


def test_forget_retries_failed_upgrade_without_unhiding_the_row(purge_store, monkeypatch):
    layout, conn, _ = purge_store
    path, ids = _thoughts_for_purge(purge_store)
    rt.lifecycle.forget_records(layout, conn, record_id=ids[0])
    with monkeypatch.context() as patch:
        def fail(*args):
            raise OSError("offline")
        patch.setattr(rt.lifecycle.bronze, "replace_source", fail)
        with pytest.raises(OSError, match="offline"):
            rt.lifecycle.forget_records(layout, conn, record_id=ids[0], purge_bronze=True)
    assert b"first" in path.read_bytes()
    assert conn.execute("SELECT status FROM records WHERE record_id=?", (ids[0],)).fetchone()[0] == "tombstoned"
    assert rt.lifecycle.forget_records(layout, conn, record_id=ids[0], purge_bronze=True)["bronze_purged"] == 1
    assert b"first" not in path.read_bytes()


def test_purge_refuses_an_external_source_and_reports_it_to_cli(purge_store, capsys):
    layout, conn, _ = purge_store
    _, ids = _thoughts_for_purge(purge_store)
    conn.execute("UPDATE records SET source_raw_ref='external/archive#L1' WHERE record_id=?", (ids[0],))
    conn.commit()
    assert rt.cli.main(["--pds-root", str(layout.root), "forget", "--record-id", ids[0], "--purge-bronze"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "error" and "source" in report["error"]
    assert conn.execute("SELECT status FROM records WHERE record_id=?", (ids[0],)).fetchone()[0] == "active"


def test_lifecycle_forget_purge_export_citations_and_cli(tmp_path: Path):
    layout, conn, vault = _seed_full_scenario(tmp_path)
    try:
        rt.ingestors.ingest_all(layout, conn, vault=vault)

        # Citation verification
        row = conn.execute("SELECT record_id, logical_date, authority_tier FROM records WHERE domain = 'banking' LIMIT 1").fetchone()
        good_resp = f"中行扣收年费 1300.00 元 [ref: {row['record_id']} | {row['logical_date']} | Tier{row['authority_tier']}]。"
        v_ok = rt.lifecycle.verify_citations(conn, good_resp)
        assert v_ok["all_valid"] is True
        assert v_ok["accuracy_rate"] == 1.0

        bad_resp = "编造记录 [ref: bnk_01JFA8M3K9Q2V7X4R8N1P5T6W0 | 2026-01-01 | Tier1]。"
        v_bad = rt.lifecycle.verify_citations(conn, bad_resp)
        assert v_bad["all_valid"] is False
        assert v_bad["failure_count"] == 1

        # Tier-5 observation approve promotes to Tier-4 record
        tb = rt.mcp_tools.PDSMCPToolbox(layout, vault=vault)
        obs = tb.pds_propose_observation("goal_thought", "下周去杭州出差", {"city": "杭州"})
        prom = rt.lifecycle.promote_observation(layout, conn, obs["observation_id"], approve=True)
        assert prom["status"] == "approved"
        assert prom["promoted_record_id"].startswith("tht_")

        # Forget with --purge-bronze tombstones dedup_key so re-ingest does NOT resurrect it
        thought_row = conn.execute(
            "SELECT record_id FROM records WHERE domain = 'goal_thought' AND entity_type = 'fleeting_thought' LIMIT 1"
        ).fetchone()
        fgt = rt.lifecycle.forget_records(
            layout, conn, record_id=thought_row["record_id"], purge_bronze=True, vault=vault
        )
        assert fgt["tombstoned"] == 1
        assert fgt["bronze_purged"] == 1
        # Re-ingest should not bring it back
        rt.ingestors.ingest_all(layout, conn, vault=vault)
        assert conn.execute(
            "SELECT COUNT(*) FROM records WHERE record_id = ?", (thought_row["record_id"],)
        ).fetchone()[0] == 0

        # Portable export bundle
        bundle = tmp_path / "export" / "pds_portable.tar.gz"
        exp = rt.lifecycle.export_portable_bundle(layout, bundle)
        assert bundle.is_file()
        assert exp["file_count"] > 0
        with tarfile.open(bundle, "r:gz") as tf:
            names = tf.getnames()
            assert any("PANORAMA_SNAPSHOT.md" in n for n in names)
            assert any("pds_core.sqlite" in n for n in names)
    finally:
        conn.close()

    # Subprocess CLI smoke test
    cli_path = RUNTIME / "cli.py"
    proc = subprocess.run(
        [sys.executable, str(cli_path), "--pds-root", str(tmp_path), "status"],
        capture_output=True, text=True, check=True,
    )
    status = json.loads(proc.stdout)
    assert status["snapshot_exists"] is True
    assert status["total_active_records"] > 0


# ---------------------------------------------------------------------------
# 9. IMAP Multi-Mailbox Collector & HTML Email Tagging
# ---------------------------------------------------------------------------

def test_imap_collector_incremental_uid_and_bill_extraction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import email.message

    layout, conn = rt.db.initialize(tmp_path)
    vault = rt.security.AnchorVault(layout.vault_db)
    scanner = rt.security.SecretScanner(layout.secret_patterns_toml)

    # Build two synthetic emails:
    # UID 101: HTML-only subscription renewal email with a CSV bill attachment
    m1 = email.message.EmailMessage()
    m1["From"] = "billing@cloud.example"
    m1["To"] = "user@example.com"
    m1["Subject"] = "月度订阅续费账单 Statement"
    m1["Message-ID"] = "<sub-bill-101@cloud.example>"
    m1["Date"] = "Tue, 15 Dec 2026 09:00:00 +0800"
    m1.set_content("<html><body><p>您的月度订阅已自动续费 CNY 68.00。</p></body></html>", subtype="html")
    csv_body = (
        "occurred_at,merchant,amount,currency,direction,account,category,native_id\n"
        "2026-12-15T09:00:00+08:00,Cloud Pro,68.00,CNY,expense,CreditCard,subscription,IMAP_CSV_101\n"
    ).encode("utf-8")
    m1.add_attachment(csv_body, maintype="text", subtype="csv", filename="monthly_bill_202612.csv")

    # UID 102: added on second sync run
    m2 = email.message.EmailMessage()
    m2["From"] = "tickets@airline.example"
    m2["To"] = "user@example.com"
    m2["Subject"] = "机票行程单确认"
    m2["Message-ID"] = "<flight-102@airline.example>"
    m2["Date"] = "Wed, 16 Dec 2026 11:30:00 +0800"
    m2.set_content("您的航班行程单已出票，订单号 FL9988。")

    mailbox: dict[int, bytes] = {101: m1.as_bytes()}
    recorded_commands: list[str] = []

    class FakeIMAP:
        def __init__(self, host: str, port: int, use_ssl: bool, timeout: int):
            self.host = host
            self.logged_in = False

        def login(self, user: str, pw: str):
            assert pw == "synthetic-app-pass"
            self.logged_in = True
            return ("OK", [b"Logged in"])

        def _simple_command(self, name: str, *args: Any):
            recorded_commands.append(name)
            return ("OK", [b"ID completed"])

        def select(self, folder: str, readonly: bool = True):
            return ("OK", [b"1"])

        def response(self, code: str):
            if code == "UIDVALIDITY":
                return ("UIDVALIDITY", [b"778899"])
            return (code, [None])

        def uid(self, cmd: str, *args: Any):
            if cmd == "SEARCH":
                criteria = args[-1]
                recorded_commands.append(f"SEARCH:{criteria}")
                uids = " ".join(str(u) for u in sorted(mailbox.keys())).encode("ascii")
                return ("OK", [uids])
            if cmd == "FETCH":
                u = int(args[0])
                return ("OK", [(b"1 (RFC822)", mailbox[u])])
            return ("NO", [])

        def logout(self):
            return ("BYE", [])

    cfg_path = layout.config_dir / "imap_accounts.yaml"
    cfg_path.write_text(
        "accounts:\n"
        "  - name: netease163\n"
        "    provider: netease_163\n"
        "    enabled: true\n"
        "    username: user@163.example\n"
        "    password_env: PDS_TEST_IMAP_PASS\n"
        "    folders: [INBOX]\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PDS_TEST_IMAP_PASS", "synthetic-app-pass")

    try:
        # First sync: uses SINCE + sends NetEase RFC 2971 ID handshake + extracts CSV bill
        r1 = rt.imap_collector.sync_imap_accounts(
            layout, conn, scanner, config_path=cfg_path, imap_factory=FakeIMAP
        )
        assert r1["status"] == "ok"
        assert r1["total_fetched"] == 1
        assert r1["total_extracted_csvs"] == 1
        assert "ID" in recorded_commands
        assert any(c.startswith("SEARCH:SINCE ") for c in recorded_commands)

        # Ingest maildir & extracted finance CSV
        mail_stats = rt.ingestors.ingest_maildir(layout, conn, scanner)
        assert mail_stats["inserted"] == 1
        row = conn.execute(
            "SELECT tags_json, payload_json FROM records WHERE domain = 'email' LIMIT 1"
        ).fetchone()
        tags = json.loads(row["tags_json"])
        assert "billing" in tags and "subscription" in tags
        assert "CNY 68.00" in json.loads(row["payload_json"])["body_text"]

        fin_stats = rt.ingestors.ingest_finance_csv(layout, conn, scanner)
        assert fin_stats["inserted"] == 1

        # Second sync: new UID 102 arrives -> uses incremental UID 102:* search
        mailbox[102] = m2.as_bytes()
        recorded_commands.clear()
        r2 = rt.imap_collector.sync_imap_accounts(
            layout, conn, scanner, config_path=cfg_path, imap_factory=FakeIMAP
        )
        assert r2["total_fetched"] == 1
        assert "SEARCH:UID 102:*" in recorded_commands

        mail_stats2 = rt.ingestors.ingest_maildir(layout, conn, scanner)
        assert mail_stats2["inserted"] == 1
        assert mail_stats2["duplicates"] == 1

        # Insecure chmod 644 inline password must be rejected
        bad_cfg = layout.config_dir / "bad_imap.yaml"
        bad_cfg.write_text(
            "accounts:\n"
            "  - name: insecure\n"
            "    provider: gmail\n"
            "    username: user@example.com\n"
            "    password: inline-pass-not-allowed-at-644\n",
            encoding="utf-8",
        )
        os.chmod(bad_cfg, 0o644)
        r_bad = rt.imap_collector.sync_imap_accounts(
            layout, conn, scanner, config_path=bad_cfg, imap_factory=FakeIMAP
        )
        assert r_bad["accounts"][0]["status"] == "error"
        assert "chmod 600" in r_bad["accounts"][0]["error"]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 10. WeChat Pay Archive Bridge (wcpayinfo + Service Voucher + zstd + Offset)
# ---------------------------------------------------------------------------

def test_wechat_pay_bridge_wcpayinfo_service_and_zstd_incremental(tmp_path: Path):
    import base64
    import shutil

    layout, conn = rt.db.initialize(tmp_path)
    vault = rt.security.AnchorVault(layout.vault_db)
    scanner = rt.security.SecretScanner(layout.secret_patterns_toml)

    archive_path = tmp_path / "wechat-archivist" / "messages.jsonl"
    archive_path.parent.mkdir(parents=True, exist_ok=True)

    transfer_xml_init = (
        "<msg><appmsg><title><![CDATA[微信转账]]></title><wcpayinfo>"
        "<paysubtype>1</paysubtype><feedesc><![CDATA[￥128.50]]></feedesc>"
        "<transferid><![CDATA[TR_20261215_001]]></transferid>"
        "<begintransfertime>1765770000</begintransfertime>"
        "<pay_memo><![CDATA[晚餐AA]]></pay_memo>"
        "</wcpayinfo></appmsg></msg>"
    )
    transfer_xml_recv = (
        "<msg><appmsg><title><![CDATA[微信转账]]></title><wcpayinfo>"
        "<paysubtype>3</paysubtype><feedesc><![CDATA[￥128.50]]></feedesc>"
        "<transferid><![CDATA[TR_20261215_001]]></transferid>"
        "<begintransfertime>1765770000</begintransfertime>"
        "<pay_memo><![CDATA[晚餐AA]]></pay_memo>"
        "</wcpayinfo></appmsg></msg>"
    )
    svc_voucher = (
        "<msg><appmsg><title>微信支付凭证</title><des>"
        "付款金额：￥36.80\n"
        "收款方：瑞幸咖啡\n"
        "支付方式：招商银行信用卡(1234)\n"
        "交易单号：4200009988776655\n"
        "</des></appmsg></msg>"
    )

    # Optionally zstd-compress the first transfer XML if zstd is available
    zstd_bin = shutil.which("zstd")
    if zstd_bin:
        comp = subprocess.run([zstd_bin, "-c"], input=transfer_xml_init.encode("utf-8"), capture_output=True, check=True)
        mc_init: Any = {"encoding": "base64", "data": base64.b64encode(comp.stdout).decode("ascii")}
    else:
        mc_init = transfer_xml_init

    lines = [
        json.dumps({"local_id": 1, "conversation_id": "peer_alpha", "create_time": 1765770000, "message_content": mc_init}),
        json.dumps({"local_id": 2, "conversation_id": "peer_alpha", "create_time": 1765770060, "message_content": transfer_xml_recv}),
        json.dumps({"local_id": 3, "conversation_id": "gh_3dfda90e39d6", "create_time": 1765773600, "message_content": svc_voucher}),
        json.dumps({"local_id": 4, "conversation_id": "peer_alpha", "create_time": 1765773900, "message_content": "普通聊天消息忽略"}),
    ]
    archive_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    try:
        res1 = rt.wechat_pay_bridge.ingest_wechat_pay_archive(
            layout, conn, scanner, vault, archive_path=archive_path
        )
        assert res1["status"] == "ok"
        assert res1["lines_scanned"] == 4
        assert res1["matched"] == 3
        # Initiate + Receive share transferid -> deduplicated to 1 + 1 service voucher = 2 inserted
        assert res1["inserted"] == 2
        assert res1["duplicates"] == 1

        rows = conn.execute(
            "SELECT counterparty, amount_minor, direction FROM v_transactions ORDER BY amount_minor"
        ).fetchall()
        assert [(r["counterparty"], r["amount_minor"], r["direction"]) for r in rows] == [
            ("瑞幸咖啡", 3680, "expense"),
            ("微信转账(peer_alpha)", 12850, "transfer"),
        ]

        # Re-run without new lines: byte offset skips entire file
        res2 = rt.wechat_pay_bridge.ingest_wechat_pay_archive(
            layout, conn, scanner, archive_path=archive_path
        )
        assert res2["lines_scanned"] == 0
        assert res2["inserted"] == 0

        # Append one new voucher line -> only 1 line scanned
        new_voucher = (
            "微信支付凭证\n付款金额：￥52.00\n收款方：美团外卖\n支付方式：零钱\n交易单号：4200009988776699\n"
        )
        with archive_path.open("a", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {"local_id": 5, "conversation_id": "gh_3dfda90e39d6", "create_time": 1765780000, "message_content": new_voucher},
                    ensure_ascii=False,
                )
                + "\n"
            )
        res3 = rt.wechat_pay_bridge.ingest_wechat_pay_archive(
            layout, conn, scanner, archive_path=archive_path
        )
        assert res3["lines_scanned"] == 1
        assert res3["inserted"] == 1
    finally:
        conn.close()
