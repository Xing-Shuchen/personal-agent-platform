"""Offline deterministic test matrix for investment-specialist (SPEC v0.10 §9.2).

Runs fully offline: no network, no API keys, no heavy quote/PDF packages, no
real var/ configuration. Runtime modules are loaded by file path because the
agent directory contains a hyphen.
"""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import subprocess
import sys
import types
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
AGENT_DIR = ROOT / "agents" / "investment-specialist"
RUNTIME = AGENT_DIR / "runtime"


# ---------------------------------------------------------------------------
# Module loading (hyphenated directory -> load by path, keep relative imports)
# ---------------------------------------------------------------------------

PKG = "_invest_specialist_runtime"


def _load(name: str, path: Path, *, is_pkg: bool = False):
    if is_pkg:
        spec = importlib.util.spec_from_file_location(
            name, path / "__init__.py", submodule_search_locations=[str(path)])
    else:
        spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _load_runtime():
    if PKG in sys.modules and hasattr(sys.modules[PKG], "_fully_loaded"):
        return sys.modules[PKG]
    pkg = types.ModuleType(PKG)
    pkg.__path__ = [str(RUNTIME)]
    sys.modules[PKG] = pkg
    _load(f"{PKG}.adapters", RUNTIME / "adapters", is_pkg=True)
    for name in ("db", "quant_engine", "consensus_delta", "thesis_auditor",
                 "signal_gate", "world_lookup", "pdf_ingest", "cli"):
        setattr(pkg, name, _load(f"{PKG}.{name}", RUNTIME / f"{name}.py"))
    pkg.adapters = sys.modules[f"{PKG}.adapters"]
    pkg._fully_loaded = True
    return pkg


_rt = _load_runtime()
db_mod = _rt.db
quant_mod = _rt.quant_engine
cd_mod = _rt.consensus_delta
ta_mod = _rt.thesis_auditor
sg_mod = _rt.signal_gate
wl_mod = _rt.world_lookup
pdf_mod = _rt.pdf_ingest
cli_mod = _rt.cli
adapters_mod = _rt.adapters
base_mod = adapters_mod.base
cn_mod = adapters_mod.cn_market
us_mod = adapters_mod.us_market


# ---------------------------------------------------------------------------
# Helpers & fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def conn(tmp_path):
    connection = db_mod.connect(tmp_path / "ledger.sqlite")
    yield connection
    connection.close()


def trading_days(start: date, count: int) -> list[date]:
    days: list[date] = []
    cursor = start
    while len(days) < count:
        if cursor.weekday() < 5:
            days.append(cursor)
        cursor += timedelta(days=1)
    return days


def bars_from_closes(days, closes, volumes=None, factors=None):
    volumes = volumes or [100.0] * len(closes)
    factors = factors or [1.0] * len(closes)
    bars = []
    prev = closes[0]
    for day, close, volume, factor in zip(days, closes, volumes, factors):
        open_ = prev
        bars.append(base_mod.DailyBar(
            trade_date=day, open_raw=open_,
            high_raw=max(open_, close) + 0.05, low_raw=min(open_, close) - 0.05,
            close_raw=close, volume=volume, adj_factor=factor,
        ))
        prev = close
    return bars


def make_thesis_record(canonical_id="CN:300750", *, thesis_id="THESIS-CN300750-20261101",
                       stop=20.0, target=30.0, reference=25.0, basis=1.0,
                       entry_low=24.0, entry_high=26.0, status="ACTIVE"):
    return {
        "thesis_id": thesis_id, "canonical_id": canonical_id, "stance": "LONG",
        "status": status, "reference_price": reference,
        "entry_low": entry_low, "entry_high": entry_high,
        "target_price": target, "stop_loss": stop,
        "rr_ratio": (target - (entry_low + entry_high) / 2) / ((entry_low + entry_high) / 2 - stop),
        "basis_adj_factor": basis,
        "bull_thesis": "示例逻辑", "red_team_premortem": "死因1\n死因2\n死因3",
        "kill_criteria": [{"type": "price_close_below", "value": stop, "note": "破位"}],
    }


GOOD_RED_TEAM = ["死因一：周期见顶库存积压", "死因二：竞争恶化毛利塌陷", "死因三：大股东解禁洪峰"]
GOOD_KILL = [{"type": "price_close_below", "value": 90.0, "note": "跌破支撑"}]


def thesis_bundle(**overrides):
    bundle = {
        "canonical_id": "CN:300750",
        "stance": "LONG",
        "reference_price": 100.0,
        "entry_low": 95.0,
        "entry_high": 105.0,
        "target_price": 130.0,
        "stop_loss": 90.0,
        "bull_thesis": "预期差充分",
        "red_team_premortem": list(GOOD_RED_TEAM),
        "kill_criteria": list(GOOD_KILL),
    }
    bundle.update(overrides)
    return bundle


# ---------------------------------------------------------------------------
# §9.2-1 Schema 与幂等迁移、SHA-256 去重
# ---------------------------------------------------------------------------

def test_migration_is_idempotent(tmp_path):
    path = tmp_path / "ledger.sqlite"
    conn = db_mod.connect(path)
    # connect() already migrated; re-running applies nothing new.
    assert db_mod.migrate(conn) == []
    versions = [row[0] for row in conn.execute("SELECT version FROM schema_migrations")]
    assert versions == ["0001_initial_ledger", "0002_imports_and_watchlist"]
    tables = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {"instruments", "source_documents", "report_claims", "market_snapshots",
            "investment_theses", "signal_cooldowns", "schema_migrations"} <= tables
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    conn.close()
    # Reopening the same file never re-applies the migration.
    conn2 = db_mod.connect(path)
    assert db_mod.migrate(conn2) == []
    conn2.close()


def test_scan_inbox_dedupes_by_sha256(conn, tmp_path):
    state = db_mod.ensure_state_dirs(tmp_path / "state")
    inbox = state / "inbox"
    payload = b"%PDF-1.4 identical bytes"
    (inbox / "a.pdf").write_bytes(payload)
    (inbox / "b.pdf").write_bytes(payload)  # same hash -> duplicate

    calls: list[Path] = []

    def fake_extract(path):
        calls.append(path)
        return pdf_mod.Extraction(
            doc_id="", title="示例研报",
            pages=[pdf_mod.PageExtraction(page=1, text="盈利预测 " + "数" * 200)],
        )

    summary = pdf_mod.scan_inbox(conn, state, extract=fake_extract)
    assert summary["new_pending"] == 1
    assert summary["skipped_duplicates"] == 1
    assert len(calls) == 1  # extraction ran exactly once
    assert int(conn.execute("SELECT COUNT(*) FROM source_documents").fetchone()[0]) == 1

    # Re-dropping identical bytes: zero new rows, zero extraction work.
    (inbox / "c.pdf").write_bytes(payload)
    summary2 = pdf_mod.scan_inbox(conn, state, extract=fake_extract)
    assert summary2["new_pending"] == 0
    assert summary2["skipped_duplicates"] == 1
    assert len(calls) == 1
    assert int(conn.execute("SELECT COUNT(*) FROM source_documents").fetchone()[0]) == 1

    doc_id = summary["documents"][0]["doc_id"]
    assert doc_id.startswith("doc_") and len(doc_id) == 28
    assert (state / "pending" / f"{doc_id}.md").is_file()
    assert not (inbox / "a.pdf").exists()  # archived after ingest
    archive_files = list((state / "archive").rglob("*.pdf"))
    assert len(archive_files) == 3


def test_duplicate_source_document_insert_is_noop(conn):
    doc = {"doc_id": "doc_" + "a" * 24, "source_channel": "rss_feed",
           "title": "示例", "published_at": "2026-12-01T00:00:00+08:00"}
    assert db_mod.insert_source_document(conn, doc) is True
    assert db_mod.insert_source_document(conn, doc) is False
    assert int(conn.execute("SELECT COUNT(*) FROM source_documents").fetchone()[0]) == 1


# ---------------------------------------------------------------------------
# §9.2-2 A股/美股涨跌停判定与除权防误报
# ---------------------------------------------------------------------------

def test_normalize_symbols():
    cn = cn_mod.CNMarketAdapter()
    assert cn.normalize_symbol("600519.SH") == "CN:600519"
    assert cn.normalize_symbol("sh600519") == "CN:600519"
    assert cn.normalize_symbol("300750") == "CN:300750"
    assert cn.normalize_symbol("CN:688981") == "CN:688981"
    assert cn.normalize_symbol("000300.SZ") == "CN:000300"
    with pytest.raises(ValueError):
        cn.normalize_symbol("NVDA")
    us = us_mod.USMarketAdapter()
    assert us.normalize_symbol("nvda") == "US:NVDA"
    assert us.normalize_symbol("US:MSFT") == "US:MSFT"
    with pytest.raises(ValueError):
        us.normalize_symbol("600519")


def test_cn_index_code_mapping_avoids_stock_collision():
    # 000905 = 中证500指数（sh）与 厦门港务（sz）同码，基准必须显式走指数映射。
    assert cn_mod._baostock_index_code("000300") == "sh.000300"
    assert cn_mod._baostock_index_code("000905") == "sh.000905"
    assert cn_mod._baostock_index_code("399001") == "sz.399001"
    assert cn_mod._baostock_index_code("395") == "sz.395"
    assert cn_mod._akshare_index_symbol("000300") == "sh000300"
    assert cn_mod._akshare_index_symbol("399006") == "sz399006"


def test_fetch_daily_bars_forwards_as_index(monkeypatch):
    adapter = cn_mod.CNMarketAdapter()
    seen = {}

    def fake_online(canonical_id, lookback_days, *, as_index=False):
        seen.update(canonical_id=canonical_id, as_index=as_index)
        return []

    monkeypatch.setattr(adapter, "_fetch_online", fake_online)
    assert adapter.fetch_daily_bars("CN:000300", 260, as_index=True) == []
    assert seen == {"canonical_id": "CN:000300", "as_index": True}
    adapter.fetch_daily_bars("CN:600519", 260)
    assert seen == {"canonical_id": "CN:600519", "as_index": False}


def test_cn_limit_status_matrix():
    adapter = cn_mod.CNMarketAdapter()
    status = adapter.detect_limit_status
    # 主板普通股 10%
    assert status("CN:600519", "贵州茅台", 1700.00, 1870.00) == "LIMIT_UP"
    assert status("CN:600519", "贵州茅台", 1700.00, 1530.00) == "LIMIT_DOWN"
    assert status("CN:600519", "贵州茅台", 1700.00, 1869.99) == "NORMAL"
    # 主板 ST / *ST 5%
    assert status("CN:600001", "ST示例", 10.00, 10.50) == "LIMIT_UP"
    assert status("CN:600001", "*ST示例", 10.00, 10.49) == "NORMAL"
    assert status("CN:600001", "*ST示例", 10.00, 9.50) == "LIMIT_DOWN"
    # 创业板 / 科创板 ST 仍为 20%
    assert status("CN:300750", "ST创业", 100.00, 120.00) == "LIMIT_UP"
    assert status("CN:300750", "宁德时代", 100.00, 110.00) == "NORMAL"
    assert status("CN:688981", "ST科创", 50.00, 60.00) == "LIMIT_UP"
    assert status("CN:301001", "创业注册", 10.00, 11.99) == "NORMAL"
    assert status("CN:301001", "创业注册", 10.00, 12.00) == "LIMIT_UP"
    # 北交所 30%（8 / 4 / 920 开头）
    assert status("CN:832566", "北交所股", 10.00, 13.00) == "LIMIT_UP"
    assert status("CN:832566", "北交所股", 10.00, 12.99) == "NORMAL"
    assert status("CN:430139", "老三板迁", 10.00, 7.00) == "LIMIT_DOWN"
    assert status("CN:920001", "北交新段", 10.00, 13.00) == "LIMIT_UP"
    # 低价股 0.01 元分位 ROUND_HALF_UP：2.13 * 1.1 = 2.343 -> 2.34
    assert status("CN:601005", "低价股", 2.13, 2.34) == "LIMIT_UP"
    assert status("CN:601005", "低价股", 2.13, 2.33) == "NORMAL"
    # 2.13 * 0.9 = 1.917 -> 1.92
    assert status("CN:601005", "低价股", 2.13, 1.92) == "LIMIT_DOWN"
    assert status("CN:601005", "低价股", 2.13, 1.93) == "NORMAL"
    # 新股无涨跌幅限制期间
    assert status("CN:301999", "N新股", 10.00, 40.00,
                  is_unrestricted_new_listing=True) == "NORMAL"
    # 美股无涨跌停
    us = us_mod.USMarketAdapter()
    assert us.detect_limit_status("US:NVDA", "NVIDIA", 100.0, 130.0) == "NORMAL"
    assert us.detect_limit_status("US:NVDA", "NVIDIA", 100.0, 70.0) == "NORMAL"


def test_limit_pct_for():
    assert cn_mod.limit_pct_for("600519", "贵州茅台") == 10.0
    assert cn_mod.limit_pct_for("600519", "ST示例") == 5.0
    assert cn_mod.limit_pct_for("300750", "ST创业") == 20.0
    assert cn_mod.limit_pct_for("688981", "*ST科创") == 20.0
    assert cn_mod.limit_pct_for("832566", "北交所") == 30.0
    assert cn_mod.limit_pct_for("920001", "北交所新段") == 30.0


def test_trading_calendar():
    cn = cn_mod.CNMarketAdapter(holidays=[date(2026, 10, 1)])
    assert cn.is_trading_day(date(2026, 12, 2)) is True   # Wednesday
    assert cn.is_trading_day(date(2026, 12, 5)) is False  # Saturday
    assert cn.is_trading_day(date(2026, 10, 1)) is False  # holiday


def test_corporate_action_rescales_thesis_without_false_stop_breach(conn):
    """10 转 10 除权日：close_raw 减半、adj_factor 翻倍，止损同步折算，绝不误报。"""
    db_mod.upsert_instrument(conn, "CN:600000", name="测试股", watch_tier="holding")
    record = make_thesis_record("CN:600000", thesis_id="THESIS-CN600000-20261101",
                                stop=20.0, target=30.0, reference=25.0,
                                entry_low=24.0, entry_high=26.0, basis=1.0)
    db_mod.upsert_thesis(conn, record)

    days = trading_days(date(2026, 9, 1), 61)
    closes = [21.0] * 60 + [10.5]                     # 除权日收盘减半
    factors = [1.0] * 60 + [2.0]                      # adj_factor 翻倍
    bars = bars_from_closes(days, closes, factors=factors)

    # 上一交易日快照 adj_factor = 1.0
    prev_snapshot = db_mod.latest_snapshot(conn, "CN:600000")
    prev_factor = None if prev_snapshot is None else prev_snapshot["adj_factor"]
    ratio = quant_mod.detect_adj_factor_jump(1.0, float(bars[-1].adj_factor))
    assert ratio == pytest.approx(0.5)

    theses = db_mod.active_theses(conn, "CN:600000")
    stops = []
    for thesis in theses:
        scaled = quant_mod.rescale_thesis_prices(thesis, ratio, 2.0)
        db_mod.update_thesis(conn, thesis["thesis_id"],
                             entry_low=scaled["entry_low"], entry_high=scaled["entry_high"],
                             reference_price=scaled["reference_price"],
                             target_price=scaled["target_price"], stop_loss=scaled["stop_loss"],
                             rr_ratio=scaled["rr_ratio"], basis_adj_factor=2.0)
        stops.append(scaled["stop_loss"])

    stored = db_mod.active_theses(conn, "CN:600000")[0]
    assert stored["stop_loss"] == pytest.approx(10.0)
    assert stored["target_price"] == pytest.approx(15.0)
    assert stored["basis_adj_factor"] == 2.0
    # RR 在等比折算下不变
    assert stored["rr_ratio"] == pytest.approx(record["rr_ratio"])

    evaluated = quant_mod.evaluate(bars, active_thesis_stop=max(stops))
    assert "THESIS_STOP_BREACH" not in evaluated["signal_flags"]

    # 负对照：若不折算（仍用旧止损 20.0），除权缺口会误触发 P0 止损告警。
    naive = quant_mod.evaluate(bars, active_thesis_stop=20.0)
    assert "THESIS_STOP_BREACH" in naive["signal_flags"]


def test_detect_adj_factor_jump():
    assert quant_mod.detect_adj_factor_jump(1.0, 2.0) == pytest.approx(0.5)
    assert quant_mod.detect_adj_factor_jump(2.0, 2.0) is None
    assert quant_mod.detect_adj_factor_jump(None, 2.0) is None
    assert quant_mod.detect_adj_factor_jump(1.0, 1.0000001) is None


# ---------------------------------------------------------------------------
# §9.2-3 量化引擎精度
# ---------------------------------------------------------------------------

def _ref_rsi(closes, n=14):
    changes = [b - a for a, b in zip(closes, closes[1:])]
    gains = [max(c, 0.0) for c in changes]
    losses = [max(-c, 0.0) for c in changes]
    ag = sum(gains[:n]) / n
    al = sum(losses[:n]) / n
    for i in range(n, len(changes)):
        ag = (ag * (n - 1) + gains[i]) / n
        al = (al * (n - 1) + losses[i]) / n
    if al == 0:
        return 100.0 if ag > 0 else 50.0
    return 100.0 - 100.0 / (1.0 + ag / al)


def _ref_atr(bars, n=14):
    trs = []
    for i in range(1, len(bars)):
        high, low, prev_close = bars[i].high_raw, bars[i].low_raw, bars[i - 1].close_raw
        trs.append(max(high - low, abs(high - prev_close), abs(low - prev_close)))
    value = sum(trs[:n]) / n
    for tr in trs[n:]:
        value = (value * (n - 1) + tr) / n
    return value


def test_atr_and_rsi_match_reference_on_fixed_120d_series():
    # 确定性 LCG 伪随机序列（固定种子 -> 手工基准可复现）
    seed = 42
    closes = []
    value = 100.0
    for _ in range(120):
        seed = (seed * 1103515245 + 12345) % (2 ** 31)
        value *= 1.0 + ((seed % 2000) - 1000) / 50000.0
        closes.append(round(value, 4))
    days = trading_days(date(2026, 1, 1), 120)
    bars = bars_from_closes(days, closes)

    highs = [b.high_raw for b in bars]
    lows = [b.low_raw for b in bars]
    assert quant_mod.atr(highs, lows, closes, 14) == pytest.approx(_ref_atr(bars), rel=1e-9)

    rsi_values = quant_mod.rsi_series(closes, 14)
    assert rsi_values[13] is None
    assert rsi_values[14] is not None
    assert rsi_values[-1] == pytest.approx(_ref_rsi(closes), rel=1e-9)

    evaluated = quant_mod.evaluate(bars)
    snap = evaluated["snapshot"]
    assert snap["rsi_14"] == pytest.approx(_ref_rsi(closes), rel=1e-9)
    assert snap["atr_14"] == pytest.approx(_ref_atr(bars), rel=1e-9)
    assert 0.0 <= snap["rsi_14"] <= 100.0


def test_atr_constant_range():
    days = trading_days(date(2026, 1, 1), 30)
    bars = [base_mod.DailyBar(trade_date=d, open_raw=100.0, high_raw=100.5,
                              low_raw=99.5, close_raw=100.0, volume=10.0)
            for d in days]
    closes = [b.close_raw for b in bars]
    highs = [b.high_raw for b in bars]
    lows = [b.low_raw for b in bars]
    assert quant_mod.atr(highs, lows, closes, 14) == pytest.approx(1.0)


def test_rsi_extremes():
    up = [float(i) for i in range(100, 130)]
    assert quant_mod.rsi(up, 14) == pytest.approx(100.0)
    flat = [100.0] * 30
    assert quant_mod.rsi(flat, 14) == pytest.approx(50.0)


def test_vol_zscore_matches_statistics_formula():
    import statistics

    volumes = [100.0] * 19 + [400.0]
    window = volumes[-20:]
    expected = (window[-1] - statistics.fmean(window)) / statistics.pstdev(window)
    assert quant_mod.vol_zscore(volumes, 20) == pytest.approx(expected, rel=1e-9)
    assert quant_mod.vol_zscore([100.0] * 20, 20) == 0.0
    assert quant_mod.vol_zscore([100.0] * 10, 20) is None


def test_ma_regime_classification():
    assert quant_mod.ma_regime(11.0, 10.0, 9.0) == "BULL_ALIGN"
    assert quant_mod.ma_regime(9.0, 10.0, 11.0) == "BEAR_ALIGN"
    assert quant_mod.ma_regime(10.05, 10.0, 11.0) == "REVERSAL_WATCH"  # 交叉观察区
    assert quant_mod.ma_regime(10.5, 10.0, 11.0) == "CONSOLIDATION"
    assert quant_mod.ma_regime(None, 10.0, 11.0) is None


def test_vol_breakout_up_and_stop_breach_flags():
    days = trading_days(date(2026, 6, 1), 60)
    closes = [100.0 if i % 2 == 0 else 100.5 for i in range(59)] + [106.0]
    volumes = [90.0 if i % 2 == 0 else 110.0 for i in range(59)] + [2000.0]
    bars = bars_from_closes(days, closes, volumes=volumes)
    evaluated = quant_mod.evaluate(bars)
    flags = evaluated["signal_flags"]
    assert "VOL_BREAKOUT_UP" in flags
    assert "HIGH_VOL_STALL" not in flags  # 实体涨幅 6% > 1% 且无长上影
    snap = evaluated["snapshot"]
    assert snap["pct_chg"] == pytest.approx((106.0 / 100.0 - 1) * 100, rel=1e-9)
    assert snap["vol_zscore_20d"] >= 2.0
    assert snap["close_qfq"] == pytest.approx(106.0)

    breached = quant_mod.evaluate(bars, active_thesis_stop=110.0)
    assert breached["signal_flags"][0] == "THESIS_STOP_BREACH"  # 最高优先级置顶


def test_high_vol_stall_flag():
    days = trading_days(date(2026, 6, 1), 61)
    closes = [100.0 + 0.2 * i for i in range(60)]   # 缓涨至前 85% 分位以上
    volumes = [90.0 if i % 2 == 0 else 110.0 for i in range(60)]
    # 放量滞涨：开盘=收盘（零实体）、长上影、巨量
    bars = bars_from_closes(days[:-1], closes[:-1], volumes=volumes[:-1])
    last_open = closes[-1]
    bars.append(base_mod.DailyBar(
        trade_date=days[-1], open_raw=last_open, high_raw=last_open + 3.0,
        low_raw=last_open - 0.05, close_raw=last_open, volume=3000.0,
    ))
    flags = quant_mod.evaluate(bars)["signal_flags"]
    assert "HIGH_VOL_STALL" in flags


def test_rsi_divergence_flags():
    # 底背离夹具：急跌到低点(RSI=0) -> 反弹 -> 缓慢磨到略低的新低(RSI 显著更高)
    closes: list[float] = [100.0] * 60
    closes += [100.0 - 0.7 * k for k in range(1, 21)]        # i=79 低点 86.0
    closes += [86.0 + 0.7 * k for k in range(1, 21)]         # i=99 回到 100.0
    value = 100.0
    for _ in range(6):                                        # i=100..117 缓跌带反弹
        for change in (-1.0, -1.0, 0.7):
            value += change
            closes.append(round(value, 6))
    closes += [86.1, 85.9]                                    # i=118/119：85.9 < 前低 86.0
    assert len(closes) == 120
    days = trading_days(date(2026, 1, 1), 120)
    bars = bars_from_closes(days, closes)
    evaluated = quant_mod.evaluate(bars)
    assert "RSI_BULL_DIV" in evaluated["signal_flags"]
    rsis = quant_mod.rsi_series(closes, 14)
    assert rsis[79] == pytest.approx(0.0)
    assert rsis[119] - rsis[79] >= 3.0

    # 顶背离：镜像序列（RSI_mirror = 100 - RSI）
    mirrored = [200.0 - close for close in closes]
    mirror_bars = bars_from_closes(days, mirrored)
    mirror_flags = quant_mod.evaluate(mirror_bars)["signal_flags"]
    assert "RSI_BEAR_DIV" in mirror_flags


def test_rs_leader_flag_against_benchmark():
    days = trading_days(date(2026, 1, 1), 260)
    stock = [100.0] * 240
    stock += [100.0 + 0.5 * k for k in range(1, 21)]   # 近 20 日 +10%
    bench = [100.0] * 260                               # 基准横盘
    stock_bars = bars_from_closes(days, stock)
    bench_bars = bars_from_closes(days, bench)
    snap = quant_mod.evaluate(stock_bars, benchmark_bars=bench_bars)["snapshot"]
    assert snap["rs_vs_bench_20d"] == pytest.approx(10.0, rel=1e-9)
    assert "RS_LEADER" in snap["signal_flags"]
    lag = quant_mod.evaluate(bench_bars, benchmark_bars=stock_bars)["snapshot"]
    assert lag["rs_vs_bench_20d"] == pytest.approx(-10.0, rel=1e-9)
    assert "RS_LAGGARD" in lag["signal_flags"]


def test_drawdown_and_min_bars_guard():
    closes = [100.0 + i for i in range(50)] + [120.0]
    assert quant_mod.drawdown_from_high_pct(closes, 252) == pytest.approx(
        (120.0 / 149.0 - 1) * 100, rel=1e-9)
    days = trading_days(date(2026, 1, 1), 30)
    with pytest.raises(quant_mod.QuantError):
        quant_mod.evaluate(bars_from_closes(days, [100.0] * 30))


def test_qfq_series_normalization():
    days = trading_days(date(2026, 1, 1), 3)
    bars = [
        base_mod.DailyBar(trade_date=days[0], open_raw=10, high_raw=11, low_raw=9,
                          close_raw=10, volume=1, adj_factor=1.0),
        base_mod.DailyBar(trade_date=days[1], open_raw=10, high_raw=11, low_raw=9,
                          close_raw=10, volume=1, adj_factor=1.0),
        base_mod.DailyBar(trade_date=days[2], open_raw=5, high_raw=6, low_raw=4,
                          close_raw=5, volume=1, adj_factor=2.0),
    ]
    series = quant_mod.qfq_series(bars)
    assert series[0]["close"] == pytest.approx(5.0)   # 10 * 1.0 / 2.0
    assert series[2]["close"] == pytest.approx(5.0)   # 最新日 qfq == 不复权现价
    assert series[2]["close_raw"] == pytest.approx(5.0)


# ---------------------------------------------------------------------------
# §9.2-4 跨财年同口径预期差与盈亏比硬拦截
# ---------------------------------------------------------------------------

def _published(days_ago: int) -> str:
    return (datetime.now().astimezone() - timedelta(days=days_ago)).isoformat(timespec="seconds")


def test_fy_rollover_alignment_downgrade():
    """年报季基准年切换：新研报 fy1_year=2027 必须对齐旧研报的 2027E=2.80。"""
    old = {"doc_id": "doc_old", "institution": "券商A", "published_at": _published(30),
           "fy1_year": 2026, "fy1_eps_est": 2.00,
           "fy2_year": 2027, "fy2_eps_est": 2.80,
           "catalyst_tags": ["海外产能"], "catalysts": [{"text": "匈牙利工厂投产"}]}
    new = {"institution": "券商A", "published_at": _published(0),
           "fy1_year": 2027, "fy1_eps_est": 2.50,
           "catalyst_tags": ["海外产能"], "catalysts": [{"text": "匈牙利工厂投产"}]}
    result = cd_mod.judge(new, [old])
    assert result["compared_fy_year"] == 2027
    assert result["baseline_eps"] == pytest.approx(2.80)
    # (2.50 - 2.80) / 2.80 = -10.7143% —— 绝不错拿 2.50 vs 2.00 判 UPGRADE
    assert result["eps_delta_pct"] == pytest.approx(-10.7143, abs=1e-3)
    assert result["delta_verdict"] == "DOWNGRADE"
    assert result["baseline_kind"] == "same_institution"


def test_consensus_verdict_matrix():
    base_claim = {"doc_id": "doc_old", "institution": "券商B", "published_at": _published(20),
                  "fy1_year": 2027, "fy1_eps_est": 2.00,
                  "catalyst_tags": ["白酒动销"], "catalysts": [{"text": "春节旺季出货放量"}]}
    # INITIATION：无任何历史同年份基准
    new = {"institution": "券商A", "published_at": _published(0),
           "fy1_year": 2027, "fy1_eps_est": 2.50,
           "catalyst_tags": ["白酒动销"], "catalysts": [{"text": "春节旺季出货放量"}]}
    assert cd_mod.judge(new, [])["delta_verdict"] == "INITIATION"
    # UPGRADE：+25%
    result = cd_mod.judge(new, [base_claim])
    assert result["eps_delta_pct"] == pytest.approx(25.0)
    assert result["delta_verdict"] == "UPGRADE"
    assert result["baseline_kind"] == "market_median"  # 无同机构前值 -> 全市场中位数
    # INLINE：+2% 且叙事重合
    inline_new = dict(new, fy1_eps_est=2.04)
    assert cd_mod.judge(inline_new, [base_claim])["delta_verdict"] == "INLINE"
    # NARRATIVE_SHIFT：数字几乎没动，故事整个换了
    shift_new = dict(new, fy1_eps_est=2.04, catalyst_tags=["海外产能", "固态电池"],
                     catalysts=[{"text": "匈牙利工厂投产与固态电池中试线落地"}])
    shift = cd_mod.judge(shift_new, [base_claim])
    assert abs(shift["eps_delta_pct"]) <= 5.0
    assert shift["narrative_jaccard"] < 0.30
    assert shift["delta_verdict"] == "NARRATIVE_SHIFT"


def test_jaccard_and_bigrams():
    assert cd_mod.jaccard({"a", "b"}, {"a", "b"}) == 1.0
    assert cd_mod.jaccard({"a"}, {"b"}) == 0.0
    assert cd_mod.jaccard(set(), set()) == 1.0
    assert cd_mod.cjk_bigrams("固态电池") == {"固态", "态电", "电池"}
    assert cd_mod.cjk_bigrams("abc") == set()


def test_thesis_auditor_rr_floor_downgrades_long():
    """entry=100, target=115, stop=90 -> rr=1.5 < 2.5 -> 强制降级 WATCH_PULLBACK。"""
    bundle = thesis_bundle(target_price=115.0)
    result = ta_mod.audit_thesis(bundle, min_rr_ratio=2.5)
    assert result["record"]["stance"] == "WATCH_PULLBACK"
    assert result["downgraded_reason"] == "rr_below_floor"
    assert result["record"]["rr_ratio"] == pytest.approx(1.5)


def test_thesis_auditor_accepts_good_odds():
    result = ta_mod.audit_thesis(thesis_bundle(), min_rr_ratio=2.5)  # rr = 30/10 = 3.0
    assert result["record"]["stance"] == "LONG"
    assert "downgraded_reason" not in result
    assert result["record"]["rr_ratio"] == pytest.approx(3.0)
    assert result["record"]["thesis_id"].startswith("THESIS-CN300750-")


@pytest.mark.parametrize("override", [
    {"stop_loss": 100.0},           # stop >= mid entry
    {"stop_loss": 120.0},           # stop above entry
    {"target_price": 95.0},         # target below entry
    {"stop_loss": 0.0},             # non-positive stop
    {"target_price": None},         # LONG requires target
])
def test_thesis_auditor_geometry_hard_block(override):
    bundle = thesis_bundle(**override)
    if override.get("target_price") is None:
        bundle.pop("target_price")
    with pytest.raises(ta_mod.ThesisAuditError):
        ta_mod.audit_thesis(bundle)


def test_thesis_auditor_red_team_and_kill_criteria():
    with pytest.raises(ta_mod.ThesisAuditError):
        ta_mod.audit_thesis(thesis_bundle(red_team_premortem=["只有一条"]))
    with pytest.raises(ta_mod.ThesisAuditError):
        ta_mod.audit_thesis(thesis_bundle(red_team_premortem=""))
    with pytest.raises(ta_mod.ThesisAuditError):
        ta_mod.audit_thesis(thesis_bundle(kill_criteria=[]))
    with pytest.raises(ta_mod.ThesisAuditError):
        ta_mod.audit_thesis(thesis_bundle(kill_criteria=[{"type": "vibes"}]))
    with pytest.raises(ta_mod.ThesisAuditError):
        ta_mod.audit_thesis(thesis_bundle(
            kill_criteria=[{"type": "event_deadline", "expected": "定点落地"}]))
    # 文本形式的 3 条要点也接受
    text_form = ta_mod.audit_thesis(thesis_bundle(
        red_team_premortem="1. 周期见顶\n2. 竞争恶化\n3. 解禁洪峰"))
    assert len(text_form["record"]["red_team_premortem"]) == 3
    # AVOID 无需 target/stop，但依然要 red-team 与 kill criteria
    avoid = ta_mod.audit_thesis(thesis_bundle(
        stance="AVOID", target_price=None, stop_loss=None))
    assert avoid["record"]["stance"] == "AVOID"


def test_audit_active_theses_findings():
    theses = [make_thesis_record(stop=20.0)]
    theses[0]["kill_criteria"] = [
        {"type": "price_close_below", "value": 20.0},
        {"type": "event_deadline", "by_date": "2026-01-01", "expected": "已过期事件"},
        {"type": "fundamental_metric", "metric": "gross_margin_pct", "op": "<",
         "value": 21.0, "window": "2027Q1"},
    ]
    findings = ta_mod.audit_active_theses(
        theses, latest_snapshots={"CN:300750": {"close_raw": 19.0}},
        today=date(2026, 12, 2))
    assert findings[0]["stop_breached"] is True
    verdicts = {c["type"]: c["verdict"] for c in findings[0]["criteria"]}
    assert verdicts["price_close_below"] == "TRIGGERED"
    assert verdicts["event_deadline"] == "DEADLINE_PASSED"
    assert verdicts["fundamental_metric"] == "PENDING_FUNDAMENTALS"


# ---------------------------------------------------------------------------
# consensus_delta 与 ledger 的集成
# ---------------------------------------------------------------------------

def test_recent_claims_roundtrip(conn):
    db_mod.upsert_instrument(conn, "CN:300750", name="测试")
    db_mod.insert_source_document(conn, {
        "doc_id": "doc_" + "b" * 24, "source_channel": "pdf_inbox",
        "canonical_id": "CN:300750", "title": "旧研报", "institution": "券商A",
        "published_at": _published(30), "ingest_status": "ingested"})
    claim_id = db_mod.insert_claim(conn, {
        "doc_id": "doc_" + "b" * 24, "canonical_id": "CN:300750",
        "fy1_year": 2026, "fy1_eps_est": 2.0, "fy2_year": 2027, "fy2_eps_est": 2.8,
        "catalyst_tags": ["海外产能"], "catalysts": [], "assumptions": [], "risks": [],
        "provenance": [{"page": 4, "quote": "原文"}],
        "delta_verdict": "INITIATION", "compared_fy_year": 2026})
    assert isinstance(claim_id, int)
    priors = db_mod.recent_claims(conn, "CN:300750")
    assert len(priors) == 1
    assert priors[0]["institution"] == "券商A"
    assert cd_mod.fy_forecasts(priors[0]) == {2026: 2.0, 2027: 2.8}


# ---------------------------------------------------------------------------
# §9.2-5 分层门控与防退避污染
# ---------------------------------------------------------------------------

def _make_candidate(conn, canonical_id="CN:300750", signal="VOL_BREAKOUT_UP",
                    trade_date="2026-11-30", level="P1", tier="holding"):
    db_mod.upsert_instrument(conn, canonical_id, watch_tier=tier)
    return sg_mod.SignalCandidate(
        canonical_id=canonical_id, signal_name=signal, trade_date=trade_date,
        level=level, watch_tier=tier,
        dedupe_key=f"invest:{canonical_id}:{signal}:{trade_date}")


def test_quiet_days_and_inline_claims_never_touch_pap_gate(conn, tmp_path):
    """连续 5 个平淡交易日 + INLINE 研报：pap/gate.py 的 attempts 保持 0 新增。"""
    db_mod.upsert_instrument(conn, "CN:300750", watch_tier="holding")
    gate_db = tmp_path / "gate-state.json"
    days = trading_days(date(2026, 11, 23), 5)
    candidates = []
    for day in days:
        snapshot = {"trade_date": day.isoformat(), "signal_flags": ["MA_BULL_CROSS"],
                    "limit_status": "NORMAL", "close_raw": 100.0, "pct_chg": 0.1}
        candidates += sg_mod.candidates_from_snapshot(
            {"canonical_id": "CN:300750", "watch_tier": "holding"}, snapshot)
        claim_candidate = sg_mod.candidate_from_claim(
            {"canonical_id": "CN:300750", "watch_tier": "holding"},
            {"delta_verdict": "INLINE", "doc_id": f"doc_{day}", "created_at": day.isoformat()})
        assert claim_candidate.level is None
        candidates.append(claim_candidate)

    result = sg_mod.evaluate(conn, candidates, gate_db_path=gate_db)
    assert result["gate_calls"] == 0
    assert result["allowed"] == []
    assert len(result["silent"]) == len(candidates)
    # pap/gate.py 状态文件根本未被创建 —— 拒绝退避计数器零污染
    assert not gate_db.exists()


def test_cooldown_suppresses_repeat_within_three_trading_days(conn):
    _make_candidate(conn)  # ensures instrument exists
    calls: list[tuple[str, int]] = []

    def fake_decide(key, priority, *, now=None, db_path=None):
        calls.append((key, priority))
        return {"allowed": True, "reason": "passed"}

    day1 = _make_candidate(conn, trade_date="2026-11-30")   # Monday
    r1 = sg_mod.evaluate(conn, [day1], decide=fake_decide)
    assert len(r1["allowed"]) == 1 and len(calls) == 1

    day2 = _make_candidate(conn, trade_date="2026-12-01")   # +1 trading day
    r2 = sg_mod.evaluate(conn, [day2], decide=fake_decide)
    assert r2["allowed"] == []
    assert r2["suppressed"][0]["reason"] == "cooldown"
    assert len(calls) == 1  # 本地抑制，未触碰 pap.gate

    day3 = _make_candidate(conn, trade_date="2026-12-03")   # +3 trading days -> expired
    r3 = sg_mod.evaluate(conn, [day3], decide=fake_decide)
    assert len(r3["allowed"]) == 1 and len(calls) == 2


def test_hard_risk_signal_bypasses_cooldown_and_dismissal(conn):
    _make_candidate(conn, signal="RSI_BEAR_DIV")
    calls: list[str] = []

    def fake_decide(key, priority, *, now=None, db_path=None):
        calls.append(key)
        return {"allowed": True, "reason": "passed"}

    # 先让一个 P1 信号建立冷却记录
    sg_mod.evaluate(conn, [_make_candidate(conn, signal="RSI_BEAR_DIV")], decide=fake_decide)
    # dismiss 命中 + 冷却期内：普通 P1 被抑制
    suppressed = sg_mod.evaluate(
        conn, [_make_candidate(conn, signal="RSI_BEAR_DIV", trade_date="2026-12-01")],
        decide=fake_decide, dismissed_entries=[{"terms": ["CN:300750"]}])
    assert suppressed["allowed"] == []
    # THESIS_STOP_BREACH：dismiss 与冷却都压不住
    stop = _make_candidate(conn, signal="THESIS_STOP_BREACH", trade_date="2026-12-01",
                           level="P0")
    result = sg_mod.evaluate(conn, [stop], decide=fake_decide,
                             dismissed_entries=[{"terms": ["CN:300750"]}])
    assert len(result["allowed"]) == 1
    assert calls[-1].startswith("invest:CN:300750:THESIS_STOP_BREACH")


def test_stop_breach_pierces_quiet_hours_with_priority_95(conn, tmp_path):
    """真实 pap/gate.py：23:30 夜间静默窗内 P0 (95) 依然放行。"""
    _make_candidate(conn, signal="THESIS_STOP_BREACH", level="P0")
    gate_db = tmp_path / "gate-state.json"
    now = datetime(2026, 12, 2, 23, 30, tzinfo=timezone.utc)
    candidate = _make_candidate(conn, signal="THESIS_STOP_BREACH",
                                trade_date="2026-12-02", level="P0")
    result = sg_mod.evaluate(conn, [candidate], now=now, gate_db_path=gate_db)
    assert result["gate_calls"] == 1
    assert len(result["allowed"]) == 1
    assert result["allowed"][0]["priority"] == 95
    state = json.loads(gate_db.read_text(encoding="utf-8"))
    attempts = state["agents"]["investment-specialist"]["attempts"]
    assert len(attempts) == 1
    assert attempts[0]["priority"] == 95 and attempts[0]["allowed"] is True


def test_p1_respects_quiet_hours(conn, tmp_path):
    gate_db = tmp_path / "gate-state.json"
    now = datetime(2026, 12, 2, 23, 30, tzinfo=timezone.utc)
    candidate = _make_candidate(conn, signal="VOL_BREAKOUT_UP",
                                trade_date="2026-12-02", level="P1")
    result = sg_mod.evaluate(conn, [candidate], now=now, gate_db_path=gate_db)
    assert result["allowed"] == []
    assert "quiet-hours" in result["suppressed"][0]["reason"]


def test_candidate_classification_levels(conn):
    instrument = {"canonical_id": "CN:300750", "watch_tier": "holding"}
    snapshot = {"trade_date": "2026-12-02", "close_raw": 100.0, "pct_chg": 5.0,
                "vol_zscore_20d": 3.0, "limit_status": "LIMIT_UP",
                "signal_flags": ["THESIS_STOP_BREACH", "VOL_BREAKOUT_UP",
                                 "MA_BULL_CROSS", "RS_LEADER"]}
    levels = {c.signal_name: c.level
              for c in sg_mod.candidates_from_snapshot(instrument, snapshot)}
    assert levels["THESIS_STOP_BREACH"] == "P0"      # holding 止损 -> P0
    assert levels["VOL_BREAKOUT_UP"] == "P1"
    assert levels["LIMIT_UP"] == "P1"
    assert levels["MA_BULL_CROSS"] is None           # 常规信息静默落库
    assert levels["RS_LEADER"] is None
    # 非持仓的逻辑卡破位降级为 P1
    watch = {"canonical_id": "CN:300750", "watch_tier": "watch"}
    levels2 = {c.signal_name: c.level for c in sg_mod.candidates_from_snapshot(
        watch, {"trade_date": "2026-12-02", "limit_status": "NORMAL",
                "signal_flags": ["THESIS_STOP_BREACH"]})}
    assert levels2["THESIS_STOP_BREACH"] == "P1"
    # 研报预期差：holding + DOWNGRADE -> P1；watch 层级静默
    down = sg_mod.candidate_from_claim(instrument, {"delta_verdict": "DOWNGRADE",
                                                    "doc_id": "doc_x",
                                                    "created_at": "2026-12-02"})
    assert down.level == "P1"
    quiet = sg_mod.candidate_from_claim(watch, {"delta_verdict": "UPGRADE",
                                                "doc_id": "doc_y",
                                                "created_at": "2026-12-02"})
    assert quiet.level is None
    # 公告关键词
    assert sg_mod.candidate_from_disclosure(
        "CN:300750", "关于收到中国证监会立案告知书的公告", "2026-12-02").level == "P0"
    assert sg_mod.candidate_from_disclosure(
        "CN:300750", "关于召开股东大会的通知", "2026-12-02").level is None


def test_trading_days_between():
    assert sg_mod.trading_days_between(date(2026, 11, 30), date(2026, 12, 3)) == 3
    assert sg_mod.trading_days_between(date(2026, 12, 4), date(2026, 12, 7)) == 1  # weekend
    assert sg_mod.trading_days_between(date(2026, 12, 3), date(2026, 11, 30)) == 0


# ---------------------------------------------------------------------------
# world_lookup 联邦只读查询
# ---------------------------------------------------------------------------

def _make_chronicle(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, title TEXT, status TEXT,"
                 " priority TEXT, updated_at TEXT)")
    conn.execute("CREATE TABLE events (id TEXT PRIMARY KEY, title TEXT, summary TEXT,"
                 " occurred_at TEXT, reported_at TEXT, confidence REAL)")
    conn.execute("INSERT INTO threads VALUES ('thr_1', '电池产业链扩产潮', 'active',"
                 " 'high', '2026-11-30T00:00:00+08:00')")
    conn.execute("INSERT INTO events VALUES ('evt_1', '扩产', '某厂商宣布电池产能扩张',"
                 " '2026-11-01', '2026-11-02', 0.8)")
    conn.commit()
    conn.close()


def test_world_lookup_readonly_federation(tmp_path):
    chronicle = tmp_path / "chronicle.sqlite"
    _make_chronicle(chronicle)
    results = wl_mod.query(["电池"], db_path=chronicle)
    kinds = {row["kind"] for row in results}
    assert kinds == {"thread", "event"}
    # 库不存在：优雅返回空列表
    assert wl_mod.query(["电池"], db_path=tmp_path / "missing.sqlite") == []
    # 无检索词：空列表
    assert wl_mod.query([], db_path=chronicle) == []
    context = wl_mod.industry_context(sector="电力设备/电池", name="示例标的",
                                      db_path=chronicle)
    assert any(row["kind"] == "thread" for row in context)


# ---------------------------------------------------------------------------
# pdf_ingest 提取路由（原生 / OCR 降级 / feeds）
# ---------------------------------------------------------------------------

def test_extract_pdf_native_route(monkeypatch, tmp_path):
    pdf_file = tmp_path / "report.pdf"
    pdf_file.write_bytes(b"%PDF-1.4 native")
    pages = [pdf_mod.PageExtraction(page=i, text="盈利预测" + "字" * 100)
             for i in (1, 2, 3, 4)]
    monkeypatch.setattr(pdf_mod, "_extract_native_pdfplumber", lambda p: (pages, None))
    extraction = pdf_mod.extract_pdf(pdf_file)
    assert extraction.ocr_used is False
    assert len(extraction.pages) == 4
    assert not extraction.looks_scanned()


def test_extract_pdf_ocr_fallback(monkeypatch, tmp_path):
    pdf_file = tmp_path / "scanned.pdf"
    pdf_file.write_bytes(b"%PDF-1.4 scanned")
    monkeypatch.setattr(pdf_mod, "_extract_native_pdfplumber", lambda p: ([], None))
    monkeypatch.setattr(pdf_mod, "render_page_images",
                        lambda p, dpi=200: ["img-1", "img-2"])

    class FakeOCR:
        def detect(self, image):
            return []

        def recognize(self, image):
            return (f"识别文本-{image}", 0.99)

    extraction = pdf_mod.extract_pdf(pdf_file, ocr_factory=lambda: FakeOCR())
    assert extraction.ocr_used is True
    assert extraction.pages[0].text == "识别文本-img-1"
    markdown = pdf_mod.build_markdown(extraction, source_channel="pdf_inbox")
    assert "识别文本-img-1" in markdown and "ocr_used: 1" in markdown


def test_extract_pdf_without_ocr_config_degrades(monkeypatch, tmp_path):
    pdf_file = tmp_path / "scanned.pdf"
    pdf_file.write_bytes(b"%PDF-1.4 scanned")
    monkeypatch.setattr(pdf_mod, "_extract_native_pdfplumber", lambda p: ([], None))
    extraction = pdf_mod.extract_pdf(pdf_file, ocr_factory=lambda: None)
    assert "no OCR engine configured" in (extraction.error or "")
    assert pdf_mod.default_ocr(tmp_path) is None  # 未配置 ocr.yaml


def test_poll_feeds_filters_and_dedupes(conn, tmp_path):
    state = db_mod.ensure_state_dirs(tmp_path / "state")
    feeds = {
        "rss_feeds": [{"id": "macro", "url": "https://example.org/feed.xml"}],
        "cninfo_alert_keywords": {
            "high_priority": ["业绩预告"],
            "mute_keywords": ["章程修订"],
        },
    }

    def fake_fetch(feed):
        return [
            {"title": "某公司2026年度业绩预告", "link": "https://example.org/1",
             "summary": "净利润预增"},
            {"title": "公司章程修订公告", "link": "https://example.org/2", "summary": "..."},
            {"title": "某公司2026年度业绩预告", "link": "https://example.org/1",
             "summary": "净利润预增"},  # 重复条目
        ]

    summary = pdf_mod.poll_feeds(conn, state, feeds=feeds, fetch=fake_fetch)
    assert summary["new_pending"] == 1
    assert summary["muted"] == 1
    assert summary["skipped_duplicates"] == 1
    assert summary["documents"][0]["priority"] == "high"
    # 二次轮询：全部去重
    summary2 = pdf_mod.poll_feeds(conn, state, feeds=feeds, fetch=fake_fetch)
    assert summary2["new_pending"] == 0
    assert summary2["skipped_duplicates"] == 2


def test_table_to_markdown():
    md = pdf_mod.table_to_markdown([["年份", "EPS"], [2026, 8.1], [2027, None]])
    lines = md.splitlines()
    assert lines[0] == "| 年份 | EPS |"
    assert lines[1] == "| --- | --- |"
    assert lines[3] == "| 2027 |  |"


# ---------------------------------------------------------------------------
# CLI 端到端（离线）
# ---------------------------------------------------------------------------

@pytest.fixture
def cli_env(tmp_path, monkeypatch):
    state = tmp_path / "state"
    db_path = tmp_path / "state" / "ledger.sqlite"
    monkeypatch.setenv("PAP_OBSERVABILITY_DIR", str(tmp_path / "observability"))
    monkeypatch.setenv("PAP_INVEST_GATE_DB", str(tmp_path / "gate-state.json"))
    monkeypatch.setenv("PAP_DATA_DIR", str(tmp_path / "data"))
    return state, db_path, tmp_path


def run_cli(capsys, *argv) -> dict:
    rc = cli_mod.main(list(argv))
    captured = capsys.readouterr()
    payload = json.loads(captured.out) if captured.out.strip() else {}
    return {"rc": rc, "json": payload, "stdout": captured.out}


def test_cli_migrate_and_snapshot(capsys, cli_env):
    state, db_path, _ = cli_env
    result = run_cli(capsys, "--db", str(db_path), "--state-dir", str(state), "migrate")
    assert result["rc"] == 0
    assert (state / "inbox").is_dir() and (state / "pending").is_dir()
    result = run_cli(capsys, "--db", str(db_path), "--state-dir", str(state), "snapshot")
    assert result["rc"] == 0
    assert Path(result["json"]["backup"]).is_file()


def test_cli_ingest_claims_computes_fy_aligned_delta(capsys, cli_env):
    state, db_path, _ = cli_env
    db_mod.ensure_state_dirs(state)
    conn = db_mod.connect(db_path, state_dir=state)
    # 旧研报（同机构、30 天前）：2026E=2.00, 2027E=2.80
    db_mod.upsert_instrument(conn, "CN:300750", name="测试标的", watch_tier="holding")
    db_mod.insert_source_document(conn, {
        "doc_id": "doc_" + "1" * 24, "source_channel": "pdf_inbox",
        "canonical_id": "CN:300750", "title": "旧研报", "institution": "券商A",
        "published_at": _published(30), "ingest_status": "ingested"})
    db_mod.insert_claim(conn, {
        "doc_id": "doc_" + "1" * 24, "canonical_id": "CN:300750",
        "fy1_year": 2026, "fy1_eps_est": 2.00, "fy2_year": 2027, "fy2_eps_est": 2.80,
        "catalyst_tags": ["海外产能"], "catalysts": [{"text": "匈牙利工厂投产"}],
        "assumptions": [], "risks": [], "provenance": [{"page": 2, "quote": "旧证据"}],
        "compared_fy_year": 2026, "delta_verdict": "INITIATION"})
    # 新研报 pending 文档
    new_doc_id = "doc_" + "2" * 24
    (state / "pending" / f"{new_doc_id}.md").write_text("# 新研报\n", encoding="utf-8")
    db_mod.insert_source_document(conn, {
        "doc_id": new_doc_id, "source_channel": "pdf_inbox",
        "canonical_id": "CN:300750", "title": "新研报", "institution": "券商A",
        "published_at": _published(0),
        "extracted_path": f"pending/{new_doc_id}.md"})
    conn.close()

    bundle = {
        "doc_id": new_doc_id,
        "claims": [{
            "canonical_id": "CN:300750", "name": "测试标的", "rating": "买入",
            "target_price": 265.0,
            "forecasts": [{"year": 2027, "eps": 2.50, "revenue_yoy_pct": 12.0,
                           "gross_margin_pct": 22.0},
                          {"year": 2028, "eps": 3.10}],
            "catalyst_tags": ["海外产能"],
            "catalysts": [{"text": "匈牙利工厂投产", "window": "2027H1"}],
            "assumptions": ["出货 +18%"], "risks": ["价格战"],
            "provenance": [{"page": 4, "quote": "预计 2027 年 EPS 2.50 元"}],
        }],
    }
    bundle_path = state / "bundle.json"
    bundle_path.write_text(json.dumps(bundle, ensure_ascii=False), encoding="utf-8")
    result = run_cli(capsys, "--db", str(db_path), "--state-dir", str(state),
                     "ingest-claims", str(bundle_path))
    assert result["rc"] == 0, result["stdout"]
    claim = result["json"]["claims"][0]
    assert claim["compared_fy_year"] == 2027
    assert claim["eps_delta_pct"] == pytest.approx(-10.7143, abs=1e-3)
    assert claim["delta_verdict"] == "DOWNGRADE"
    # holding + DOWNGRADE -> P1 候选进入门控
    assert result["json"]["gate"]["gate_calls"] == 1
    calls = result["json"]["gate"]["allowed"] + result["json"]["gate"]["suppressed"]
    assert new_doc_id in calls[0]["dedupe_key"]

    conn = db_mod.connect(db_path, state_dir=state)
    doc = db_mod.get_document(conn, new_doc_id)
    assert doc["ingest_status"] == "ingested"
    assert doc["extracted_path"].startswith("archive/")
    assert not (state / "pending" / f"{new_doc_id}.md").exists()
    stored = next(claim for claim in db_mod.recent_claims(conn, "CN:300750")
                  if claim["doc_id"] == new_doc_id)
    assert stored["rating_norm"] == "BUY"
    assert stored["fy1_year"] == 2027 and stored["fy2_year"] == 2028
    conn.close()


def test_cli_ingest_claims_rejects_missing_provenance(capsys, cli_env):
    state, db_path, _ = cli_env
    db_mod.ensure_state_dirs(state)
    conn = db_mod.connect(db_path, state_dir=state)
    doc_id = "doc_" + "3" * 24
    db_mod.insert_source_document(conn, {
        "doc_id": doc_id, "source_channel": "pdf_inbox", "title": "x",
        "published_at": _published(0)})
    conn.close()
    bundle = {"doc_id": doc_id, "claims": [{
        "canonical_id": "CN:300750", "forecasts": [{"year": 2027, "eps": 1.0}],
        "catalysts": [], "assumptions": [], "risks": [], "provenance": []}]}
    path = state / "bad.json"
    path.write_text(json.dumps(bundle), encoding="utf-8")
    result = run_cli(capsys, "--db", str(db_path), "--state-dir", str(state),
                     "ingest-claims", str(path))
    assert result["rc"] == 1
    assert "provenance" in result["json"]["error"]


def test_cli_ingest_thesis_context_audit_close(capsys, cli_env):
    state, db_path, _ = cli_env
    db_mod.ensure_state_dirs(state)
    bundle = thesis_bundle(target_price=115.0)  # rr = 1.5 -> 强制降级
    path = state / "thesis.json"
    path.write_text(json.dumps(bundle, ensure_ascii=False), encoding="utf-8")
    result = run_cli(capsys, "--db", str(db_path), "--state-dir", str(state),
                     "ingest-thesis", str(path))
    assert result["rc"] == 0, result["stdout"]
    assert result["json"]["downgraded_reason"] == "rr_below_floor"
    assert result["json"]["stance"] == "WATCH_PULLBACK"
    thesis_id = result["json"]["thesis_id"]

    context = run_cli(capsys, "--db", str(db_path), "--state-dir", str(state),
                      "context", "--symbol", "300750.SZ")
    assert context["rc"] == 0
    assert context["json"]["instrument"]["canonical_id"] == "CN:300750"
    assert len(context["json"]["active_theses"]) == 1
    assert context["json"]["world_context"] == []  # PAP_DATA_DIR 隔离，无 chronicle

    audit = run_cli(capsys, "--db", str(db_path), "--state-dir", str(state),
                    "audit-theses", "--today", "2026-12-02")
    assert audit["rc"] == 0
    assert audit["json"]["active_count"] == 1
    assert audit["json"]["findings"][0]["thesis_id"] == thesis_id

    closed = run_cli(capsys, "--db", str(db_path), "--state-dir", str(state),
                     "close-thesis", "--thesis-id", thesis_id, "--status", "CLOSED")
    assert closed["rc"] == 0
    audit2 = run_cli(capsys, "--db", str(db_path), "--state-dir", str(state),
                     "audit-theses")
    assert audit2["json"]["active_count"] == 0


def test_cli_ingest_thesis_rejects_bad_geometry(capsys, cli_env):
    state, db_path, _ = cli_env
    bundle = thesis_bundle(stop_loss=100.0)  # stop >= mid entry
    path = state / "bad.json"
    state.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(bundle), encoding="utf-8")
    result = run_cli(capsys, "--db", str(db_path), "--state-dir", str(state),
                     "ingest-thesis", str(path))
    assert result["rc"] == 1
    assert "geometry" in result["json"]["error"] or "stop" in result["json"]["error"]


def _quiet_series(days, close=100.0):
    closes = [close + (0.1 if i % 2 else -0.1) for i in range(len(days))]
    return bars_from_closes(days, closes)


def test_cli_close_scan_end_to_end(capsys, cli_env, monkeypatch):
    state, db_path, tmp_path = cli_env
    db_mod.ensure_state_dirs(state)
    (state / "watchlist.yaml").write_text(yaml.safe_dump({
        "schema_version": 1,
        "portfolio_rules": {"min_rr_ratio": 2.5},
        "benchmarks": {"CN": "CN:000300"},
        "instruments": [{
            "canonical_id": "CN:600000", "name": "测试股", "watch_tier": "holding",
            "position": {"shares": 100, "avg_cost": 20.0, "currency": "CNY"},
        }],
    }, allow_unicode=True), encoding="utf-8")

    days = trading_days(date(2026, 9, 1), 62)
    day1, day2 = days[-2], days[-1]
    stock_closes = [21.0] * 61 + [10.5]      # day2: 10 转 10 除权
    stock_factors = [1.0] * 61 + [2.0]
    bars_by_symbol = {
        "CN:600000": bars_from_closes(days, stock_closes, factors=stock_factors),
        "CN:000300": _quiet_series(days, close=4000.0),
    }
    adapter = cn_mod.CNMarketAdapter(
        bar_fetcher=lambda cid, lookback: bars_by_symbol[cid])
    monkeypatch.setattr(cli_mod, "get_adapter", lambda market, **kw: adapter)

    # 在途 ACTIVE 逻辑卡：止损 20.0（除权前尺度）
    conn = db_mod.connect(db_path, state_dir=state)
    db_mod.upsert_instrument(conn, "CN:600000", name="测试股", watch_tier="holding")
    db_mod.upsert_thesis(conn, make_thesis_record(
        "CN:600000", thesis_id="THESIS-CN600000-20261101",
        stop=20.0, target=30.0, reference=25.0, entry_low=24.0, entry_high=26.0))
    conn.close()

    gate_db = tmp_path / "gate-state.json"
    # 第一次扫描（除权日 day2 之前的 day1）
    r1 = run_cli(capsys, "--db", str(db_path), "--state-dir", str(state),
                 "close-scan", "--market", "CN", "--date", day1.isoformat())
    assert r1["rc"] == 0, r1["stdout"]
    assert r1["json"]["gate"]["gate_calls"] == 0
    assert not gate_db.exists()  # 平淡交易日绝不触碰 pap/gate.py

    # 第二次扫描（除权日 day2）：止损折算，不误报 THESIS_STOP_BREACH
    r2 = run_cli(capsys, "--db", str(db_path), "--state-dir", str(state),
                 "close-scan", "--market", "CN", "--date", day2.isoformat())
    assert r2["rc"] == 0, r2["stdout"]
    adjustments = r2["json"]["corporate_action_adjustments"]
    assert adjustments and adjustments[0]["ratio"] == pytest.approx(0.5)
    assert adjustments[0]["stop_loss"] == pytest.approx(10.0)
    scanned = {row["canonical_id"]: row for row in r2["json"]["scanned"]}
    assert "THESIS_STOP_BREACH" not in scanned["CN:600000"]["signal_flags"]
    assert r2["json"]["gate"]["allowed"] == []

    conn = db_mod.connect(db_path, state_dir=state)
    thesis = db_mod.active_theses(conn, "CN:600000")[0]
    assert thesis["stop_loss"] == pytest.approx(10.0)
    assert thesis["basis_adj_factor"] == pytest.approx(2.0)
    snap = db_mod.latest_snapshot(conn, "CN:600000")
    assert snap["trade_date"] == day2.isoformat()
    assert snap["adj_factor"] == pytest.approx(2.0)
    conn.close()


def test_cli_close_scan_stop_breach_p0(capsys, cli_env, monkeypatch):
    state, db_path, tmp_path = cli_env
    db_mod.ensure_state_dirs(state)
    (state / "watchlist.yaml").write_text(yaml.safe_dump({
        "schema_version": 1,
        "benchmarks": {"CN": "CN:000300"},
        "instruments": [{
            "canonical_id": "CN:600000", "name": "测试股", "watch_tier": "holding",
        }],
    }, allow_unicode=True), encoding="utf-8")
    days = trading_days(date(2026, 9, 1), 61)
    closes = [11.0] * 60 + [10.2]   # 最后一日跌破止损 10.5
    bars_by_symbol = {
        "CN:600000": bars_from_closes(days, closes),
        "CN:000300": _quiet_series(days, close=4000.0),
    }
    adapter = cn_mod.CNMarketAdapter(bar_fetcher=lambda cid, lb: bars_by_symbol[cid])
    monkeypatch.setattr(cli_mod, "get_adapter", lambda market, **kw: adapter)

    conn = db_mod.connect(db_path, state_dir=state)
    db_mod.upsert_instrument(conn, "CN:600000", name="测试股", watch_tier="holding")
    db_mod.upsert_thesis(conn, make_thesis_record(
        "CN:600000", thesis_id="THESIS-CN600000-20261102",
        stop=10.5, target=14.0, reference=11.0, entry_low=10.8, entry_high=11.2))
    conn.close()

    result = run_cli(capsys, "--db", str(db_path), "--state-dir", str(state),
                     "close-scan", "--market", "CN", "--date", days[-1].isoformat())
    assert result["rc"] == 0, result["stdout"]
    gate = result["json"]["gate"]
    assert gate["gate_calls"] >= 1
    allowed = [entry for entry in gate["allowed"]
               if entry["signal_name"] == "THESIS_STOP_BREACH"]
    assert allowed and allowed[0]["level"] == "P0" and allowed[0]["priority"] == 95
    # pap/gate.py 留下了唯一一次 P0 attempt（拒绝退避计数器仅 +1 次 allowed）
    gate_state = json.loads((tmp_path / "gate-state.json").read_text(encoding="utf-8"))
    attempts = gate_state["agents"]["investment-specialist"]["attempts"]
    assert all(a["priority"] == 95 for a in attempts)


def test_cli_close_scan_skips_non_trading_day(capsys, cli_env, monkeypatch):
    state, db_path, _ = cli_env
    adapter = cn_mod.CNMarketAdapter(bar_fetcher=lambda cid, lb: [])
    monkeypatch.setattr(cli_mod, "get_adapter", lambda market, **kw: adapter)
    saturday = date(2026, 12, 5)
    result = run_cli(capsys, "--db", str(db_path), "--state-dir", str(state),
                     "close-scan", "--market", "CN", "--date", saturday.isoformat())
    assert result["rc"] == 0
    assert result["json"]["skipped"] is True


# ---------------------------------------------------------------------------
# §9.2-6 平台集成：清单、技能 frontmatter、隐私防线
# ---------------------------------------------------------------------------

def test_manifest_ships_disabled_without_routes():
    manifest = yaml.safe_load((AGENT_DIR / "agent.yaml").read_text(encoding="utf-8"))
    assert manifest["apiVersion"] == "pap/v1"
    assert manifest["spec"]["enabled"] is False
    jobs = manifest["spec"]["proactive"]["desired_jobs"]
    assert {job["name"] for job in jobs} == {
        "invest-inbox-scan", "invest-public-feeds", "invest-cn-close-quant",
        "invest-us-close-quant", "invest-weekly-thesis-review", "invest-ledger-snapshot"}
    for job in jobs:
        assert job["enabled"] is False
        assert "model" not in job
        assert "delivery_target" not in job
        assert "delivery_channel" not in job
        assert "delivery_account" not in job
        skill_dir = AGENT_DIR / "profile" / "skills" / job["skill"]
        assert (skill_dir / "SKILL.md").is_file()


def test_skill_frontmatter_valid():
    skills_dir = AGENT_DIR / "profile" / "skills"
    names = sorted(path.name for path in skills_dir.iterdir() if path.is_dir())
    assert names == ["equity-research", "portfolio-doctor",
                     "report-interrogator", "thesis-weekly-review"]
    for name in names:
        text = (skills_dir / name / "SKILL.md").read_text(encoding="utf-8")
        assert text.startswith("---\n")
        front = yaml.safe_load(text.split("---", 2)[1])
        assert front["name"] == name
        assert isinstance(front["description"], str) and front["description"].strip()


def test_privacy_scan_clean():
    from scripts.check_release import check

    files = [path.relative_to(ROOT)
             for path in sorted(AGENT_DIR.rglob("*")) if path.is_file()]
    files.append(Path("tests/test_investment_specialist.py"))
    assert files
    assert check(files) == []


def test_install_agents_lists_new_agent_and_jobs():
    result = subprocess.run(
        [sys.executable, "scripts/install_agents.py", "--list-only"],
        capture_output=True, text=True, cwd=ROOT)
    assert result.returncode == 0, result.stderr
    assert "agent: investment-specialist" in result.stdout
    for job in ("invest-inbox-scan", "invest-public-feeds", "invest-cn-close-quant",
                "invest-us-close-quant", "invest-weekly-thesis-review",
                "invest-ledger-snapshot"):
        assert f"platform job {job}" in result.stdout
    assert "cron create" not in result.stdout


def test_pap_validate_includes_investment_specialist():
    result = subprocess.run(
        [sys.executable, "-m", "pap.cli", "validate", "--root", str(ROOT), "--json"],
        capture_output=True, text=True, cwd=ROOT)
    assert result.returncode == 0, result.stderr
    names = {item["name"] for item in json.loads(result.stdout)}
    assert "investment-specialist" in names


@pytest.fixture
def split_scan(capsys, cli_env, monkeypatch):
    state, db_path, _ = cli_env
    db_mod.ensure_state_dirs(state)
    cid = "CN:600000"
    days = trading_days(date(2026, 1, 5), 96)
    factors = [1.0] * 94 + [2.0, 4.0]
    bars = bars_from_closes(days, [21.0 / f for f in factors], factors=factors)
    adapter = cn_mod.CNMarketAdapter(
        bar_fetcher=lambda *args: bars, disclosure_fetcher=lambda *args: [],
    )
    monkeypatch.setattr(cli_mod, "get_adapter", lambda *a, **kw: adapter)
    monkeypatch.setattr(sg_mod, "_default_decide", lambda *a, **kw: {"allowed": True, "reason": "test"})
    conn = db_mod.connect(db_path)
    db_mod.upsert_instrument(conn, cid, watch_tier="holding")
    card = make_thesis_record(cid, thesis_id="before")
    card["kill_criteria"].extend([
        {"type": "fundamental_metric", "metric": "growth", "op": "<", "value": 20},
        {"type": "event_deadline", "expected": "业绩预告", "by_date": "2030-01-01"},
    ])
    db_mod.upsert_thesis(conn, card)

    def scan(idx=-1):
        return run_cli(capsys, "--db", str(db_path), "--state-dir", str(state),
                       "close-scan", "--market", "CN", "--date", days[idx].isoformat())
    try:
        yield conn, cid, days, scan
    finally:
        conn.close()


def test_close_scan_replays_are_per_card_and_backfill_preserves_live_basis(split_scan):
    conn, cid, days, scan = split_scan
    assert scan(-3)["rc"] == 0
    db_mod.upsert_thesis(conn, make_thesis_record(
        cid, thesis_id="already_adjusted", basis=2, stop=10, target=15, reference=12.5,
        entry_low=12, entry_high=13,
    ))
    changed = scan(-2)["json"]["corporate_action_adjustments"]
    assert [adj["thesis_id"] for adj in changed] == ["before"]
    assert not scan(-2)["json"]["corporate_action_adjustments"]
    assert [c["stop_loss"] for c in db_mod.active_theses(conn, cid)] == [10, 10]
    assert len(scan()["json"]["corporate_action_adjustments"]) == 2
    before = db_mod.active_theses(conn, cid)
    assert [c["stop_loss"] for c in before] == [5, 5]
    for idx in (-3, -2, -1):
        result = scan(idx)["json"]
        assert not result["corporate_action_adjustments"] and not result["errors"]
        assert db_mod.active_theses(conn, cid) == before
    assert db_mod.latest_snapshot(conn, cid)["trade_date"] == days[-1].isoformat()


def test_split_prices_and_rules_survive_reload_and_first_scan_without_prior_snapshot(split_scan):
    conn, cid, _, scan = split_scan
    original = db_mod.active_theses(conn, cid)[0]
    assert scan(-2)["rc"] == 0
    stored = db_mod.active_theses(conn, cid)[0]
    assert stored["stop_loss"] == stored["kill_criteria"][0]["value"] == 10
    assert stored["kill_criteria"][0]["note"] == "破位"
    assert stored["kill_criteria"][1:] == original["kill_criteria"][1:]
    snapshot = db_mod.latest_snapshot(conn, cid)
    assert "THESIS_STOP_BREACH" not in snapshot["signal_flags"]
    audit = ta_mod.audit_active_theses([stored], latest_snapshots={cid: snapshot})[0]
    assert not audit["stop_breached"] and audit["criteria"][0]["verdict"] == "OK"


def test_snapshot_failure_rolls_back_all_theses_and_retry_scales_once(split_scan):
    conn, cid, days, scan = split_scan
    assert scan(-3)["rc"] == 0
    db_mod.upsert_thesis(conn, make_thesis_record(cid, thesis_id="parallel"))
    before = db_mod.active_theses(conn, cid)
    conn.execute("CREATE TRIGGER reject_snapshot BEFORE INSERT ON market_snapshots "
                 "WHEN NEW.canonical_id='CN:600000' BEGIN SELECT RAISE(ABORT,'test failure'); END")
    failed = scan(-2)
    assert failed["rc"] == 1 and "test failure" in failed["stdout"]
    assert not failed["json"]["corporate_action_adjustments"]
    assert db_mod.latest_snapshot(conn, cid)["trade_date"] == days[-3].isoformat()
    assert db_mod.active_theses(conn, cid) == before
    conn.execute("DROP TRIGGER reject_snapshot")
    assert scan(-2)["rc"] == 0
    assert [c["stop_loss"] for c in db_mod.active_theses(conn, cid)] == [10, 10]
    assert not scan(-2)["json"]["corporate_action_adjustments"]


@pytest.mark.parametrize(("basis", "stop"), [(1, 45), (None, 90)])
def test_explicit_basis_one_is_not_an_unset_basis(split_scan, capsys, cli_env, basis, stop):
    conn, cid, _, scan = split_scan
    state, db_path, _ = cli_env
    assert scan(-2)["rc"] == 0
    payload = thesis_bundle(canonical_id=cid)
    if basis is not None:
        payload["basis_adj_factor"] = basis
    path = state / "card.json"
    path.write_text(json.dumps(payload))
    result = run_cli(capsys, "--db", str(db_path), "--state-dir", str(state), "ingest-thesis", str(path))
    assert result["rc"] == 0 and result["json"]["stop_loss"] == stop
    assert not scan(-2)["json"]["corporate_action_adjustments"]


def _report_claim(cid, eps=1.25):
    return {"canonical_id": cid, "forecasts": [{"year": 2028, "eps": eps}],
            "provenance": [{"page": 2, "quote": "摘录"}]}


@pytest.fixture
def report_ledger(capsys, cli_env, monkeypatch):
    state, db_path, _ = cli_env
    db_mod.ensure_state_dirs(state)
    conn = db_mod.connect(db_path)
    monkeypatch.setattr(sg_mod, "_default_decide", lambda *a, **k: {"allowed": True, "reason": "test"})
    monkeypatch.setattr(sg_mod, "is_dismissed", lambda *a, **k: False)

    def publish(doc_id, claims, *, published=None, institution="机构甲"):
        pending = state / "pending" / f"{doc_id}.md"
        if db_mod.get_document(conn, doc_id) is None:
            pending.write_text(f"报告 {doc_id}")
            db_mod.insert_source_document(conn, {
                "doc_id": doc_id, "institution": institution, "source_channel": "pdf_inbox",
                "extracted_path": str(pending.relative_to(state)), "published_at": published,
            })
        path = state / "batch.json"
        path.write_text(json.dumps({"doc_id": doc_id, "claims": claims}))
        return run_cli(capsys, "--db", str(db_path), "--state-dir", str(state), "ingest-claims", str(path))

    try:
        yield conn, state, publish
    finally:
        conn.close()


@pytest.mark.parametrize("bad", [
    {"provenance": []}, {"provenance": [{"page": 1, "quote": " "}]},
    {"forecasts": [{"year": "bad", "eps": 3}]}, {"canonical_id": "CN:600000"},
])
def test_bad_report_second_claim_never_leaks_partial_records_or_signals(report_ledger, bad):
    conn, state, publish = report_ledger
    first, last = _report_claim("CN:600000"), _report_claim("CN:600001")
    result = publish("doc", [first, dict(last, **bad)])
    assert result["rc"] == 1 and result["json"]["error"]
    assert db_mod.get_document(conn, "doc")["ingest_status"] == "pending"
    assert (state / "pending/doc.md").exists()
    assert not db_mod.get_instrument(conn, "CN:600000")
    assert not db_mod.recent_claims(conn, "CN:600000")
    assert conn.execute("SELECT COUNT(*) FROM report_claims").fetchone()[0] == 0
    assert publish("doc", [first, last])["rc"] == 0
    assert len(db_mod.recent_claims(conn, "CN:600000")) == 1


def test_report_finalization_failure_preserves_pending_and_published_revisions(report_ledger):
    conn, state, publish = report_ledger
    def block_publish():
        conn.execute("CREATE TRIGGER block_publish BEFORE UPDATE OF ingest_status ON source_documents "
                     "BEGIN SELECT RAISE(ABORT, 'finalize failed'); END")

    first, last = _report_claim("CN:600000"), _report_claim("CN:600001")
    block_publish()
    assert publish("doc", [first, last])["rc"] == 1
    assert (state / "pending/doc.md").read_text() == "报告 doc"
    assert not list((state / "archive").rglob("*.md"))
    assert not conn.execute("SELECT * FROM report_claims").fetchall()
    conn.execute("DROP TRIGGER block_publish")
    assert publish("doc", [first, last])["rc"] == 0
    archived = state / db_mod.get_document(conn, "doc")["extracted_path"]
    assert archived.read_text() == "报告 doc"
    assert not (state / "pending/doc.md").exists()
    before = db_mod.recent_claims(conn, "CN:600000")
    revised = _report_claim("CN:600000", 2.0)
    assert publish("doc", [revised, dict(last, provenance=[])])["rc"] == 1
    block_publish()
    assert publish("doc", [revised])["rc"] == 1
    assert before == db_mod.recent_claims(conn, "CN:600000")
    assert len(db_mod.recent_claims(conn, "CN:600001")) == 1
    conn.execute("DROP TRIGGER block_publish")
    for _ in range(2):
        assert publish("doc", [revised])["rc"] == 0
        stored, = db_mod.recent_claims(conn, "CN:600000")
        assert stored["fy1_eps_est"] == 2.0 and stored["claim_id"] == before[0]["claim_id"]
        assert db_mod.recent_claims(conn, "CN:600001") == []
    assert list((state / "archive").rglob("*.md")) == [archived]


@pytest.mark.parametrize("status", ["pending", "failed", "skipped"])
def test_legacy_partial_claims_are_not_consensus_inputs(conn, status):
    db_mod.insert_source_document(conn, {"doc_id": "sample", "source_channel": "rss_feed", "ingest_status": status})
    db_mod.insert_claim(conn, {"doc_id": "sample", "canonical_id": "CN:600000", "fy1_year": 2028, "fy1_eps_est": 10})
    assert not db_mod.recent_claims(conn, "CN:600000")


@pytest.mark.parametrize("reverse", [False, True])
def test_backfilled_claims_match_chronological_consensus_and_revisions(report_ledger, reverse):
    conn, _, publish = report_ledger
    cid = "CN:600000"
    reports = [("first", 1, "2019-08-01T00:00:00Z"), ("middle", 2, "2019-08-04T00:00:00Z"),
               ("last", 1.5, "2019-08-11T00:00:00Z")]
    for doc_id, eps, stamp in reports[::-1] if reverse else reports:
        result = publish(doc_id, [_report_claim(cid, eps)], published=stamp)
        assert result["rc"] == 0
        if reverse and doc_id == "middle":
            assert result["json"]["claims"][0]["baseline_kind"] == "none"

    def stored():
        return {r["doc_id"]: (r["delta_verdict"], r["eps_delta_pct"]) for r in db_mod.recent_claims(conn, cid)}
    assert stored() == {"first": ("INITIATION", None), "middle": ("UPGRADE", 100.0),
                        "last": ("DOWNGRADE", -25.0)}
    result = publish("middle", [_report_claim(cid, 1.25)])
    assert result["json"]["claims"][0]["baseline_basis"] == "first"
    assert stored()["last"] == ("UPGRADE", 20.0)
    assert publish("middle", [_report_claim("CN:600001")])["rc"] == 0
    assert stored()["last"] == ("UPGRADE", 50.0)


def test_consensus_keeps_future_peers_out_of_median_and_narrative():
    now = datetime(2026, 8, 15, tzinfo=timezone.utc)
    focus = {"doc_id": "focus", "published_at": "2020-08-04T10:00:00+08:00",
             "fy1_year": 2028, "fy1_eps_est": 2, "catalyst_tags": ["旧主题"]}
    prior = dict(focus, doc_id="prior", published_at="2020-08-04T01:59:59Z")
    future = dict(focus, doc_id="future", published_at="2020-08-04T03:00:00Z",
                  fy1_eps_est=50, catalyst_tags=["未来主题"])
    equal = dict(future, doc_id="tie", published_at="2020-08-04T02:00:00")
    expired = dict(future, doc_id="expired", published_at="2020-08-02T01:59:59Z")
    unknown = dict(future, doc_id="unknown", published_at=None)
    for candidates in ([prior, future, equal, expired, unknown], [unknown, expired, equal, future, prior]):
        result = cd_mod.judge(focus, candidates, now=now, lookback_days=2)
        assert result["baseline_basis"] == "median-of-1"
        assert result["baseline_eps"] == 2 and result["narrative_jaccard"] == 1
        assert result["delta_verdict"] == "INLINE"


def test_consensus_orders_by_utc_and_handles_missing_publication_dates():
    now = datetime(2024, 9, 6)
    focus = {"institution": "甲", "created_at": "2024-09-04T00:00:00Z"}
    a = dict(institution="甲", fy1_year=2028, fy1_eps_est=3, doc_id="a",
             published_at="2024-09-04T06:10:00+08:00")
    b = dict(a, doc_id="b", published_at=None, created_at="2024-09-03T23:00:00")
    c = dict(a, doc_id="c", published_at="2024-09-04T01:30:00Z")
    assert cd_mod.pick_baseline(focus, [a, b, c], 2028, now=now)["basis"] == "b"
    assert cd_mod.pick_baseline({"institution": "甲"}, [a, b, c], 2028, now=now)["basis"] == "c"


def test_zulu_publication_wins_over_a_later_local_ingest_time():
    focus = {"published_at": "2024-09-04T00:00:00Z", "created_at": "2026-09-04T08:00:00+08:00"}
    assert cd_mod.effective_time(focus) == datetime(2024, 9, 4, tzinfo=timezone.utc)
    before = dict(doc_id="before", fy1_year=2027, fy1_eps_est=1,
                  published_at="2024-09-03T23:59:59Z")
    after = dict(before, doc_id="after", published_at="2026-09-03T10:00:00+00:00", fy1_eps_est=99)
    assert cd_mod.pick_baseline(focus, [before, after], 2027)["eps"] == 1


def test_denied_signal_only_enters_local_cooldown_after_permission(conn):
    candidate = _make_candidate(conn, signal="VOL_BREAKOUT_UP", trade_date="2026-12-02", level="P1")
    results = iter([False, True])
    def evaluate():
        return sg_mod.evaluate(conn, [candidate], dismissed_entries=[],
                               decide=lambda *a, **kw: {"allowed": next(results), "reason": "test"})
    assert evaluate()["suppressed"][0]["reason"] == "gate-denied: test"
    assert not conn.execute("SELECT 1 FROM signal_cooldowns").fetchone()
    assert evaluate()["allowed"]
    assert evaluate()["suppressed"][0]["reason"] == "cooldown"


def test_two_published_reports_same_direction_are_independent_but_replay_is_silent(report_ledger):
    conn, _, publish = report_ledger
    cid = "CN:600000"
    db_mod.upsert_instrument(conn, cid, watch_tier="holding")
    first = publish("base", [_report_claim(cid, 4)], published="2025-10-01T12:00:00Z")["json"]
    assert first["inbox_p0"] and not first["gate"]["allowed"]
    for n, (doc_id, eps) in enumerate([("second", 2), ("third", 1)], 2):
        out = publish(doc_id, [_report_claim(cid, eps)], published=f"2025-10-0{n}T12:00:00Z")["json"]
        assert out["claims"][0]["delta_verdict"] == "DOWNGRADE"
        for gate in ("gate", "inbox_gate"):
            entry, = out[gate]["allowed"]
            assert doc_id in entry["dedupe_key"]
        replay = publish(doc_id, [_report_claim(cid, eps)])["json"]
        assert not replay["inbox_p0"]
        for gate in ("gate", "inbox_gate"):
            assert replay[gate]["suppressed"][0]["reason"] == "cooldown"


def test_report_candidate_requires_real_document_identity():
    for value in (None, "", " "):
        with pytest.raises(ValueError, match="doc_id"):
            sg_mod.candidate_from_claim({"canonical_id": "CN:600000", "watch_tier": "holding"},
                                        {"doc_id": value, "delta_verdict": "UPGRADE"})


def test_inbox_flag_is_false_when_only_the_ordinary_gate_allows(report_ledger, monkeypatch):
    conn, _, publish = report_ledger
    cid = "CN:600000"
    db_mod.upsert_instrument(conn, cid, watch_tier="holding")
    monkeypatch.setattr(sg_mod, "_default_decide",
                        lambda key, *a, **kw: {"allowed": "inbox-report" not in key, "reason": "test"})
    publish("initial", [_report_claim(cid, 4)], published="2025-10-01T12:00:00Z")
    data = publish("next", [_report_claim(cid, 2)], published="2025-10-02T12:00:00Z")["json"]
    assert data["gate"]["allowed"] and not data["inbox_gate"]["allowed"]
    assert data["inbox_p0"] is False


@pytest.mark.parametrize("failure", ["error", "exception", "empty"])
def test_failed_pdf_is_archived_then_recovers_in_place_on_redelivery(conn, tmp_path, failure):
    state = db_mod.ensure_state_dirs(tmp_path / "ledger")
    path = state / "inbox/report.pdf"
    data = b"one document"
    def fail(_):
        if failure == "exception":
            raise OSError("interrupted")
        return pdf_mod.Extraction("", "report", error=None if failure == "empty" else "offline")
    for i in range(2):
        path.write_bytes(data)
        first = pdf_mod.scan_inbox(conn, state, extract=fail)
        assert first["failed"] == 1 and first["skipped_duplicates"] == 0
        doc_id = first["documents"][0]["doc_id"]
        row = db_mod.get_document(conn, doc_id)
        assert (state / row["archive_path"]).read_bytes() == data
        assert row["ingest_status"] == "failed" and row["last_error"] and row["retry_count"] == i
    path.write_bytes(data)
    result = pdf_mod.scan_inbox(conn, state, extract=lambda _: pdf_mod.Extraction(
        "", "recovered", [pdf_mod.PageExtraction(1, "full text")]))
    assert result["new_pending"] == 1 and result["pending_total"] == 1
    saved = db_mod.get_document(conn, doc_id)
    assert saved["retry_count"] == 2 and not saved["last_error"]
    assert "full text" in (state / saved["extracted_path"]).read_text()
    assert len(db_mod.list_documents(conn)) == 1
    path.write_bytes(data)
    assert pdf_mod.scan_inbox(conn, state, extract=lambda _: pytest.fail("duplicate"))["skipped_duplicates"] == 1


def test_explicit_watchlist_controls_position_and_scan_without_deleting_history(conn, tmp_path):
    state = db_mod.ensure_state_dirs(tmp_path / "ledger")
    cfg = state / "watchlist.yaml"
    cid, other = "CN:600000", "CN:600001"
    position = {"canonical_id": cid, "name": "manual", "watch_tier": "holding", "position": {"shares": 100}}
    def sync(*items):
        cfg.write_text(yaml.safe_dump({"instruments": list(items)}))
        db_mod.sync_watchlist(conn, state)
    def scanned():
        return {r["canonical_id"] for r in db_mod.list_instruments(conn, market="CN", active_only=True)}
    sync(position, {"canonical_id": other})
    db_mod.upsert_instrument(conn, cid, watch_tier="candidate", name="auto")
    assert db_mod.get_instrument(conn, cid)["watch_tier"] == "holding"
    assert db_mod.get_instrument(conn, cid)["name"] == "manual"
    sync(dict(position, watch_tier="watch", position={"shares": 0}))
    saved = db_mod.get_instrument(conn, cid)
    assert saved["watch_tier"] == "watch" and saved["shares"] == 0
    assert cid in scanned() and other not in scanned() and db_mod.get_instrument(conn, other)
    db_mod.upsert_instrument(conn, other, watch_tier="candidate")
    assert other not in scanned()
    sync(dict(position, enabled=False))
    assert cid not in scanned()
    sync(position)
    with pytest.raises(db_mod.LedgerError):
        sync(dict(position, watch_tier="watch"), {"canonical_id": "invalid"})
    assert db_mod.get_instrument(conn, cid)["watch_tier"] == "holding" and cid in scanned()
    sync()
    assert not scanned()
    assert db_mod.get_instrument(conn, cid) is not None


def test_pdf_attempt_write_failure_restores_the_inbox(conn, tmp_path):
    import sqlite3

    state = db_mod.ensure_state_dirs(tmp_path / "state")
    incoming = state / "inbox/original.pdf"
    incoming.write_bytes(b"synthetic sample")
    conn.execute("""CREATE TRIGGER interrupt BEFORE INSERT ON pdf_extraction_attempts
                    BEGIN SELECT RAISE(ABORT,'interrupt'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        pdf_mod.scan_inbox(conn, state, extract=lambda _: pdf_mod.Extraction(
            "", "sample", [pdf_mod.PageExtraction(1, "text")]))
    assert incoming.read_bytes() == b"synthetic sample" and not conn.in_transaction
    assert not db_mod.list_documents(conn) and not list((state / "pending").iterdir())
