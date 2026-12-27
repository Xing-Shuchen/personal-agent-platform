#!/usr/bin/env python3
"""面向 command runner 与 SKILL.md 的统一确定性 CLI 入口。

两段式契约的确定性一半：文本/表格提取、指标预算、预期差对齐、赔率校验、
分层门控与落库全部在此完成；语义拆解由 OpenClaw/Codex 会话读取结构化
上下文后以严格 JSON Bundle 交回本 CLI 校验落库。运行时不持有任何大模型
API Key。

所有命令输出单个 JSON 对象（stdout），供技能会话与 ``pap tick`` 审计。
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

try:
    from . import consensus_delta, db, pdf_ingest, quant_engine, signal_gate
    from . import thesis_auditor, world_lookup
    from .adapters import get_adapter
except ImportError:  # script mode: runtime dir is sys.path[0]
    import consensus_delta  # type: ignore[no-redef]
    import db  # type: ignore[no-redef]
    import pdf_ingest  # type: ignore[no-redef]
    import quant_engine  # type: ignore[no-redef]
    import signal_gate  # type: ignore[no-redef]
    import thesis_auditor  # type: ignore[no-redef]
    import world_lookup  # type: ignore[no-redef]
    from adapters import get_adapter  # type: ignore[no-redef]

PROFILE_DIR = Path(__file__).resolve().parents[1] / "profile"

RATING_MAP = {
    "买入": "BUY", "buy": "BUY", "强烈推荐": "BUY", "strong buy": "BUY",
    "推荐": "BUY", "增持": "OVERWEIGHT", "overweight": "OVERWEIGHT",
    "outperform": "OVERWEIGHT", "跑赢行业": "OVERWEIGHT", "谨慎推荐": "OVERWEIGHT",
    "中性": "NEUTRAL", "neutral": "NEUTRAL", "持有": "NEUTRAL", "hold": "NEUTRAL",
    "观望": "NEUTRAL", "market perform": "NEUTRAL", "同步大市": "NEUTRAL",
    "减持": "UNDERWEIGHT", "underweight": "UNDERWEIGHT",
    "underperform": "UNDERWEIGHT", "跑输行业": "UNDERWEIGHT",
    "卖出": "SELL", "sell": "SELL",
}


def _emit_paplog(command: str, attributes: dict[str, Any]) -> None:
    """Best-effort paplog telemetry; never fails a CLI command."""
    try:
        from paplog import observe

        observe.event(
            f"investment_specialist.{command}",
            agent={"id": db.AGENT_NAME},
            attributes=attributes,
        )
    except Exception:
        pass


def _print_json(data: Any, *, pretty: bool) -> None:
    if pretty:
        print(json.dumps(data, ensure_ascii=False, indent=2, default=str))
    else:
        print(json.dumps(data, ensure_ascii=False, default=str))


def _read_bundle(path: str) -> Any:
    if path == "-":
        return json.load(sys.stdin)
    return json.loads(Path(path).read_text(encoding="utf-8"))


def load_profile_config() -> dict[str, Any]:
    path = PROFILE_DIR / "config.yaml"
    if not path.is_file():
        return {}
    import yaml

    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def normalize_rating(raw: Any) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    key = raw.strip().casefold()
    if key in RATING_MAP:
        return RATING_MAP[key]
    upper = raw.strip().upper()
    return RATING_MAP.get(upper) or (upper if upper in RATING_MAP.values() else None)


def _resolve_state(args: argparse.Namespace) -> tuple[Path, Path]:
    state_dir = Path(args.state_dir) if args.state_dir else db.default_state_dir()
    db_path = Path(args.db) if args.db else db.default_db_path(state_dir)
    return state_dir, db_path


# ---------------------------------------------------------------------------
# migrate / snapshot
# ---------------------------------------------------------------------------

def cmd_migrate(args: argparse.Namespace) -> int:
    state_dir, db_path = _resolve_state(args)
    state, conn = db.initialize(state_dir, db_path)
    result = {"state_dir": str(state), "db_path": str(db_path), "stats": db.stats(conn)}
    conn.close()
    _emit_paplog("migrate", {"stats": result["stats"]})
    _print_json(result, pretty=args.pretty)
    return 0


def cmd_snapshot(args: argparse.Namespace) -> int:
    state_dir, db_path = _resolve_state(args)
    if not db_path.is_file():
        _print_json({"error": f"ledger not found: {db_path}"}, pretty=args.pretty)
        return 1
    dest_dir = Path(args.dest) if args.dest else state_dir / "snapshots"
    dest = db.snapshot_backup(db_path, dest_dir)
    result = {"backup": str(dest), "bytes": dest.stat().st_size}
    _emit_paplog("snapshot", result)
    _print_json(result, pretty=args.pretty)
    return 0


# ---------------------------------------------------------------------------
# scan-inbox / poll-feeds（阶段一：零 Token 确定性预处理）
# ---------------------------------------------------------------------------

def cmd_scan_inbox(args: argparse.Namespace) -> int:
    state_dir, db_path = _resolve_state(args)
    db.ensure_state_dirs(state_dir)
    conn = db.connect(db_path, state_dir=state_dir)
    ocr = None
    if not args.no_ocr:
        ocr = pdf_ingest.default_ocr(state_dir)
    summary = pdf_ingest.scan_inbox(conn, state_dir, ocr=ocr)
    conn.close()
    _emit_paplog("scan_inbox", {"new_pending": summary["new_pending"],
                                "duplicates": summary["skipped_duplicates"]})
    _print_json(summary, pretty=args.pretty)
    return 0


def cmd_poll_feeds(args: argparse.Namespace) -> int:
    state_dir, db_path = _resolve_state(args)
    db.ensure_state_dirs(state_dir)
    conn = db.connect(db_path, state_dir=state_dir)
    summary = pdf_ingest.poll_feeds(conn, state_dir)
    # 高优公告候选走 P0 门控；常规条目静默落库。
    candidates: list[signal_gate.SignalCandidate] = []
    today = date.today().isoformat()
    for document in summary["documents"]:
        if document.get("priority") != "high":
            continue
        canonical_id = document.get("canonical_id")
        if not canonical_id:
            continue
        instrument = db.get_instrument(conn, canonical_id) or {"canonical_id": canonical_id}
        candidates.append(signal_gate.candidate_from_disclosure(
            canonical_id, document["title"], today,
            watch_tier=str(instrument.get("watch_tier") or "watch"),
        ))
    if candidates:
        summary["gate"] = signal_gate.evaluate(conn, candidates)
    conn.close()
    _emit_paplog("poll_feeds", {"new_pending": summary["new_pending"]})
    _print_json(summary, pretty=args.pretty)
    return 0


# ---------------------------------------------------------------------------
# ingest-claims（阶段二回传：同财年对齐预期差落库）
# ---------------------------------------------------------------------------

def _forecasts_to_fy_columns(forecasts: list[dict[str, Any]]) -> dict[str, Any]:
    pairs = sorted(
        ((int(item["year"]), float(item["eps"]), item)
         for item in forecasts
         if item.get("year") is not None and item.get("eps") is not None),
        key=lambda pair: pair[0],
    )
    if not pairs:
        raise consensus_delta.ConsensusError("claims[].forecasts needs at least one {year, eps}")
    if len(pairs) > 3:
        pairs = pairs[:3]
    columns: dict[str, Any] = {}
    for index, (year, eps, item) in enumerate(pairs, start=1):
        columns[f"fy{index}_year"] = year
        columns[f"fy{index}_eps_est"] = eps
        if index == 1:
            columns["fy1_rev_yoy_pct"] = item.get("revenue_yoy_pct")
            columns["gross_margin_est"] = item.get("gross_margin_pct")
    return columns


def cmd_ingest_claims(args: argparse.Namespace) -> int:
    state_dir, db_path = _resolve_state(args)
    conn = db.connect(db_path, state_dir=state_dir)
    try:
        bundle = _read_bundle(args.bundle)
        if not isinstance(bundle, dict) or not bundle.get("doc_id"):
            raise db.LedgerError("bundle must be a JSON object with doc_id")
        doc_id = str(bundle["doc_id"])
        document = db.get_document(conn, doc_id)
        if document is None:
            raise db.LedgerError(f"unknown doc_id {doc_id!r}; run scan-inbox/poll-feeds first")
        config = load_profile_config()
        consensus_config = config.get("consensus") or {}
        watchlist = db.load_watchlist(state_dir)
        now = datetime.now().astimezone()
        results: list[dict[str, Any]] = []
        candidates: list[signal_gate.SignalCandidate] = []
        for raw_claim in bundle.get("claims") or []:
            if not isinstance(raw_claim, dict):
                raise db.LedgerError("claims must be a list of objects")
            canonical_id = _normalize_any(raw_claim.get("canonical_id"))
            instrument = db.upsert_instrument(
                conn, canonical_id,
                name=raw_claim.get("name"),
                sector=raw_claim.get("sector"),
                benchmark_id=(watchlist["benchmarks"].get(canonical_id.split(":")[0].upper())),
            )
            columns = _forecasts_to_fy_columns(raw_claim.get("forecasts") or [])
            new_claim = {
                "doc_id": doc_id,
                "canonical_id": canonical_id,
                "institution": document.get("institution") or "",
                "published_at": document.get("published_at"),
                "catalyst_tags": raw_claim.get("catalyst_tags") or [],
                "catalysts": raw_claim.get("catalysts") or [],
                **columns,
            }
            since = (now - timedelta(
                days=int(consensus_config.get("lookback_days") or consensus_delta.LOOKBACK_DAYS_DEFAULT)
            )).isoformat()
            priors = db.recent_claims(conn, canonical_id, since_iso=since, exclude_doc_id=doc_id)
            verdict = consensus_delta.judge(
                new_claim, priors,
                upgrade_pct=float(consensus_config.get("upgrade_pct") or consensus_delta.UPGRADE_PCT),
                downgrade_pct=float(consensus_config.get("downgrade_pct") or consensus_delta.DOWNGRADE_PCT),
                inline_band_pct=float(consensus_config.get("inline_band_pct") or consensus_delta.INLINE_BAND_PCT),
                jaccard_floor=float(consensus_config.get("narrative_jaccard_floor")
                                    or consensus_delta.NARRATIVE_JACCARD_FLOOR),
            )
            provenance = raw_claim.get("provenance")
            if not isinstance(provenance, list) or not provenance:
                raise db.LedgerError(
                    f"{canonical_id}: provenance requires at least one {{page, quote}} entry"
                )
            record = {
                "doc_id": doc_id,
                "canonical_id": canonical_id,
                "instrument_name": raw_claim.get("name"),
                "rating_norm": normalize_rating(raw_claim.get("rating")),
                "target_price": raw_claim.get("target_price"),
                **columns,
                "catalyst_tags": raw_claim.get("catalyst_tags") or [],
                "catalysts": raw_claim.get("catalysts") or [],
                "assumptions": raw_claim.get("assumptions") or [],
                "risks": raw_claim.get("risks") or [],
                "provenance": provenance,
                "compared_fy_year": verdict["compared_fy_year"],
                "eps_delta_pct": verdict["eps_delta_pct"],
                "delta_verdict": verdict["delta_verdict"],
            }
            claim_id = db.insert_claim(conn, record)
            claim_result = {
                "claim_id": claim_id,
                "canonical_id": canonical_id,
                "compared_fy_year": verdict["compared_fy_year"],
                "baseline_eps": verdict["baseline_eps"],
                "baseline_kind": verdict["baseline_kind"],
                "eps_delta_pct": verdict["eps_delta_pct"],
                "narrative_jaccard": verdict["narrative_jaccard"],
                "delta_verdict": verdict["delta_verdict"],
                "created_at": db.now_iso(),
            }
            results.append(claim_result)
            candidates.append(signal_gate.candidate_from_claim(instrument, claim_result))
        # 阶段二完成：归档 pending 文档并标记 ingested。
        _finalize_document(conn, state_dir, doc_id)
        gate_result = signal_gate.evaluate(conn, candidates) if candidates else None
        output = {
            "doc_id": doc_id,
            "claims": results,
            "gate": gate_result,
            "inbox_p0": bool(document.get("source_channel") == "pdf_inbox"
                             and gate_result and gate_result.get("allowed")),
        }
        # inbox 手动投递的新研报完成拆解 → P0（SPEC §6.3 第二层）。
        if document.get("source_channel") == "pdf_inbox":
            canonical_ids = sorted({item["canonical_id"] for item in results})
            p0 = signal_gate.candidate_from_inbox_report(canonical_ids, date.today().isoformat())
            output["inbox_gate"] = signal_gate.evaluate(conn, p0)
        _emit_paplog("ingest_claims", {"doc_id": doc_id, "claims": len(results)})
        _print_json(output, pretty=args.pretty)
        return 0
    except (db.LedgerError, consensus_delta.ConsensusError, json.JSONDecodeError) as exc:
        _print_json({"error": str(exc)}, pretty=args.pretty)
        return 1
    finally:
        conn.close()


def _finalize_document(conn: Any, state_dir: Path, doc_id: str) -> None:
    document = db.get_document(conn, doc_id)
    if document is None:
        return
    extracted = document.get("extracted_path")
    new_extracted = extracted
    if extracted:
        source = state_dir / extracted
        if source.is_file():
            new_extracted = pdf_ingest.move_to_archive(state_dir, source)
    db.update_document(conn, doc_id, ingest_status="ingested",
                       extracted_path=new_extracted, ingested_at=db.now_iso())


def _normalize_any(raw: Any) -> str:
    """Normalize '<MARKET>:<SYM>' or bare symbols (600519.SH / sh600519 / NVDA)."""
    if not isinstance(raw, str) or not raw.strip():
        raise db.LedgerError(f"canonical_id must be '<MARKET>:<SYMBOL>', got {raw!r}")
    value = raw.strip()
    if ":" in value:
        market = value.split(":", 1)[0].upper()
        try:
            adapter = get_adapter(market)
        except (ValueError, NotImplementedError):
            # HK 等预留市场：仅做形状校验，不实例化适配器。
            symbol = value.split(":", 1)[1].strip().upper()
            if not symbol:
                raise db.LedgerError(f"invalid canonical_id {raw!r}") from None
            return f"{market}:{symbol}"
        return adapter.normalize_symbol(value)
    for market in ("CN", "US"):
        try:
            return get_adapter(market).normalize_symbol(value)
        except ValueError:
            continue
    raise db.LedgerError(f"cannot normalize symbol {raw!r}")


# ---------------------------------------------------------------------------
# ingest-thesis / close-thesis
# ---------------------------------------------------------------------------

def cmd_ingest_thesis(args: argparse.Namespace) -> int:
    state_dir, db_path = _resolve_state(args)
    conn = db.connect(db_path, state_dir=state_dir)
    try:
        bundle = _read_bundle(args.bundle)
        watchlist = db.load_watchlist(state_dir)
        rules = watchlist["portfolio_rules"] or {}
        min_rr = float(rules.get("min_rr_ratio") or thesis_auditor.DEFAULT_MIN_RR_RATIO)
        audited = thesis_auditor.audit_thesis(bundle, min_rr_ratio=min_rr)
        record = audited["record"]
        with db.transaction(conn):
            snapshot = db.latest_snapshot(conn, record["canonical_id"])
            if snapshot and snapshot.get("adj_factor"):
                factor = float(snapshot["adj_factor"])
                if bundle.get("basis_adj_factor") is None:
                    record["basis_adj_factor"] = factor
                else:
                    ratio = quant_engine.detect_adj_factor_jump(record["basis_adj_factor"], factor)
                    if ratio is not None:
                        record = quant_engine.rescale_thesis_prices(record, ratio, factor)
            stored = db.upsert_thesis(conn, record)
        output = {
            "thesis_id": stored["thesis_id"],
            "canonical_id": stored["canonical_id"],
            "stance": stored["stance"],
            "status": stored["status"],
            "rr_ratio": stored["rr_ratio"],
            "stop_loss": stored["stop_loss"],
            "target_price": stored["target_price"],
        }
        if audited.get("downgraded_reason"):
            output["downgraded_reason"] = audited["downgraded_reason"]
        _emit_paplog("ingest_thesis", {"thesis_id": output["thesis_id"],
                                       "stance": output["stance"]})
        _print_json(output, pretty=args.pretty)
        return 0
    except (thesis_auditor.ThesisAuditError, quant_engine.QuantError, db.LedgerError, json.JSONDecodeError) as exc:
        _print_json({"error": str(exc)}, pretty=args.pretty)
        return 1
    finally:
        conn.close()


def cmd_close_thesis(args: argparse.Namespace) -> int:
    state_dir, db_path = _resolve_state(args)
    conn = db.connect(db_path, state_dir=state_dir)
    try:
        if args.status not in ("TRIGGERED_STOP", "INVALIDATED", "CLOSED", "ACTIVE"):
            raise db.LedgerError(f"invalid target status {args.status!r}")
        db.update_thesis(conn, args.thesis_id, status=args.status,
                         last_audited_at=db.now_iso())
        _print_json({"thesis_id": args.thesis_id, "status": args.status}, pretty=args.pretty)
        return 0
    except db.LedgerError as exc:
        _print_json({"error": str(exc)}, pretty=args.pretty)
        return 1
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# close-scan（收盘确定性量价扫描）
# ---------------------------------------------------------------------------

def cmd_close_scan(args: argparse.Namespace) -> int:
    state_dir, db_path = _resolve_state(args)
    db.ensure_state_dirs(state_dir)
    with closing(db.connect(db_path, state_dir=state_dir)) as conn:
        return _scan_market(args, state_dir, conn)


def _scan_market(args: argparse.Namespace, state_dir: Path, conn: sqlite3.Connection) -> int:
    market = args.market.upper()
    config = load_profile_config()
    params = quant_engine.QuantParams.from_config(config)
    cooldown_days = int((config.get("gate") or {}).get("cooldown_trading_days")
                        or signal_gate.DEFAULT_COOLDOWN_TRADING_DAYS)
    try:
        adapter = get_adapter(market)
    except (ValueError, NotImplementedError) as exc:
        _print_json({"error": str(exc)}, pretty=args.pretty)
        return 1

    scan_date = date.fromisoformat(args.date) if args.date else None
    if scan_date is not None and not adapter.is_trading_day(scan_date):
        _print_json({"market": market, "skipped": True,
                     "reason": f"{scan_date} is not a trading day"}, pretty=args.pretty)
        return 0

    sync = db.sync_watchlist(conn, state_dir)
    benchmarks = sync["benchmarks"]
    instruments = db.list_instruments(conn, market=market)
    benchmark_id = benchmarks.get(market)
    bench_bars: list[Any] = []
    errors: list[dict[str, Any]] = []
    if benchmark_id and any(i["canonical_id"] != benchmark_id for i in instruments):
        try:
            bench_bars = _fetch_bars(adapter, benchmark_id, scan_date, params, as_index=True)
        except Exception as exc:
            errors.append({"canonical_id": benchmark_id, "error": str(exc)})
            bench_bars = []

    scanned: list[dict[str, Any]] = []
    adjustments: list[dict[str, Any]] = []
    candidates: list[signal_gate.SignalCandidate] = []
    for instrument in instruments:
        canonical_id = instrument["canonical_id"]
        try:
            # 基准指数也被 upsert 成 instrument，按指数代码映射拉取，避免被当作个股。
            bars = _fetch_bars(adapter, canonical_id, scan_date, params,
                               as_index=(canonical_id == benchmark_id))
        except Exception as exc:
            errors.append({"canonical_id": canonical_id, "error": str(exc)})
            continue
        if len(bars) < params.min_bars:
            errors.append({"canonical_id": canonical_id,
                           "error": f"only {len(bars)} bars (< {params.min_bars})"})
            continue
        # 除权除息防误报：把前收折算到当日价格尺度（prev_hfq / curr_factor）再判定涨跌停，
        # 否则 10 转 10 之类的除权会被算成 LIMIT_DOWN。
        prev_bar = bars[-2] if len(bars) >= 2 else bars[-1]
        curr_bar = bars[-1]
        curr_adj = float(curr_bar.adj_factor or 1.0) or 1.0
        prev_adj = float(getattr(prev_bar, "adj_factor", 1.0) or 1.0) or 1.0
        prev_close_raw = float(prev_bar.close_raw) * (prev_adj / curr_adj)
        limit_status = adapter.detect_limit_status(
            canonical_id, instrument.get("name") or "", prev_close_raw, curr_bar.close_raw,
        )
        try:
            snapshot, changes, historical = _record_close(
                conn, canonical_id, bars, bench_bars, params, limit_status,
            )
        except (sqlite3.Error, ValueError, TypeError, KeyError) as exc:
            errors.append({"canonical_id": canonical_id, "stage": "record_close", "error": str(exc)})
            continue
        adjustments.extend(changes)
        flags = snapshot["signal_flags"]
        scanned.append({
            "canonical_id": canonical_id, "trade_date": snapshot["trade_date"],
            "close_raw": snapshot["close_raw"], "pct_chg": round(snapshot["pct_chg"], 4),
            "ma_regime": snapshot["ma_regime"], "limit_status": limit_status,
            "signal_flags": flags, "historical": historical,
        })
        if not historical:
            candidates.extend(signal_gate.candidates_from_snapshot(instrument, snapshot))

    # 公告巡检（离线/未配置源时优雅为空）。
    since = datetime.now(timezone.utc) - timedelta(days=1)
    try:
        disclosures = adapter.fetch_public_disclosures(
            [i["canonical_id"] for i in instruments], since)
    except Exception as exc:
        disclosures = []
        errors.append({"canonical_id": None, "error": f"disclosures: {exc}"})
    disclosure_summary = pdf_ingest.register_disclosures(conn, state_dir, disclosures)
    today = date.today().isoformat()
    for document in disclosure_summary["documents"]:
        if document.get("canonical_id"):
            instrument = db.get_instrument(conn, document["canonical_id"]) or {}
            candidates.append(signal_gate.candidate_from_disclosure(
                document["canonical_id"], document["title"], today,
                watch_tier=str(instrument.get("watch_tier") or "watch"),
            ))

    gate_result = signal_gate.evaluate(conn, candidates, cooldown_days=cooldown_days)
    output = {
        "market": market,
        "trade_date": scanned[-1]["trade_date"] if scanned else None,
        "synced_instruments": sync["synced"],
        "scanned": scanned,
        "corporate_action_adjustments": adjustments,
        "disclosures": {"new_pending": disclosure_summary["new_pending"],
                        "skipped_duplicates": disclosure_summary["skipped_duplicates"]},
        "gate": gate_result,
        "errors": errors,
    }
    _emit_paplog("close_scan", {"market": market, "scanned": len(scanned),
                                "allowed": len(gate_result["allowed"])})
    _print_json(output, pretty=args.pretty)
    return 1 if any(err.get("stage") == "record_close" for err in errors) else 0


def _fetch_bars(adapter: Any, canonical_id: str, scan_date: date | None,
                params: quant_engine.QuantParams, *, as_index: bool = False) -> list[Any]:
    lookback = int(params.min_bars * 4.5)
    if lookback < 260:
        lookback = 260
    bars = adapter.fetch_daily_bars(canonical_id, lookback_days=lookback, as_index=as_index)
    if scan_date is not None:
        bars = [bar for bar in bars if bar.trade_date <= scan_date]
        if not bars or bars[-1].trade_date != scan_date:
            raise RuntimeError(f"no bar for {scan_date} ({canonical_id})")
    return bars


def _record_close(
    conn: sqlite3.Connection, canonical_id: str, bars: list[Any], bench_bars: list[Any],
    params: quant_engine.QuantParams, limit_status: str,
) -> tuple[dict[str, Any], list[dict[str, Any]], bool]:
    """Read each card's current basis under the same write lock as the snapshot."""
    curr_factor = float(bars[-1].adj_factor)
    if not math.isfinite(curr_factor) or curr_factor <= 0:
        raise quant_engine.QuantError("invalid adj_factor")
    changes = []
    stops = []
    with db.transaction(conn):
        latest = db.latest_snapshot(conn, canonical_id)
        historical = latest is not None and latest["trade_date"] > bars[-1].trade_date.isoformat()
        # A historical bar cannot tell us which theses were active on that date.
        # Record market data only and do not generate live alerts from backfills.
        if not historical:
            for thesis in db.active_theses(conn, canonical_id):
                basis = float(thesis["basis_adj_factor"])
                if not math.isfinite(basis) or basis <= 0:
                    raise db.LedgerError(f"invalid basis_adj_factor on {thesis['thesis_id']}")
                ratio = quant_engine.detect_adj_factor_jump(basis, curr_factor)
                if ratio is not None:
                    thesis = quant_engine.rescale_thesis_prices(thesis, ratio, curr_factor)
                    db.update_thesis(
                        conn, thesis["thesis_id"],
                        **{field: thesis[field] for field in quant_engine.PRICE_FIELDS},
                        rr_ratio=thesis["rr_ratio"], basis_adj_factor=curr_factor,
                        kill_criteria=thesis["kill_criteria"],
                    )
                    changes.append({
                        "thesis_id": thesis["thesis_id"], "canonical_id": canonical_id,
                        "ratio": ratio, "stop_loss": thesis["stop_loss"],
                        "basis_adj_factor": curr_factor,
                    })
                if thesis.get("stop_loss"):
                    stops.append(float(thesis["stop_loss"]))
        evaluated = quant_engine.evaluate(
            bars, benchmark_bars=bench_bars or None, params=params, limit_status=limit_status,
            active_thesis_stop=max(stops, default=None),
        )
        snapshot = dict(evaluated["snapshot"], canonical_id=canonical_id)
        db.upsert_snapshot(conn, snapshot)
    return snapshot, changes, historical


# ---------------------------------------------------------------------------
# context / audit-theses
# ---------------------------------------------------------------------------

def cmd_context(args: argparse.Namespace) -> int:
    state_dir, db_path = _resolve_state(args)
    conn = db.connect(db_path, state_dir=state_dir)
    try:
        canonical_id = _normalize_any(args.symbol)
        instrument = db.get_instrument(conn, canonical_id)
        snapshot = db.latest_snapshot(conn, canonical_id)
        rows = conn.execute(
            """SELECT trade_date, close_raw, close_qfq, pct_chg, ma_regime, rsi_14,
                      atr_14, rs_vs_bench_20d, drawdown_52w_high, limit_status,
                      signal_flags_json
               FROM market_snapshots WHERE canonical_id = ?
               ORDER BY trade_date DESC LIMIT ?""",
            (canonical_id, args.days),
        ).fetchall()
        history = []
        for row in rows:
            item = dict(row)
            item["signal_flags"] = json.loads(item.pop("signal_flags_json") or "[]")
            history.append(item)
        claims = db.recent_claims(conn, canonical_id)
        theses = db.active_theses(conn, canonical_id)
        world_context = world_lookup.industry_context(
            sector=(instrument or {}).get("sector"),
            name=(instrument or {}).get("name"),
        )
        output = {
            "instrument": instrument,
            "latest_snapshot": snapshot,
            "snapshot_history": history,
            "claims": [
                {key: claim.get(key) for key in (
                    "doc_id", "created_at", "institution", "rating_norm", "target_price",
                    "fy1_year", "fy1_eps_est", "fy2_year", "fy2_eps_est",
                    "fy3_year", "fy3_eps_est", "compared_fy_year", "eps_delta_pct",
                    "delta_verdict", "catalyst_tags")}
                for claim in claims
            ],
            "active_theses": theses,
            "world_context": world_context,
        }
        _emit_paplog("context", {"canonical_id": canonical_id,
                                 "claims": len(claims), "theses": len(theses)})
        _print_json(output, pretty=args.pretty)
        return 0
    except db.LedgerError as exc:
        _print_json({"error": str(exc)}, pretty=args.pretty)
        return 1
    finally:
        conn.close()


def cmd_audit_theses(args: argparse.Namespace) -> int:
    state_dir, db_path = _resolve_state(args)
    conn = db.connect(db_path, state_dir=state_dir)
    try:
        today = date.fromisoformat(args.today) if args.today else date.today()
        theses = db.active_theses(conn)
        snapshots = {
            thesis["canonical_id"]: db.latest_snapshot(conn, thesis["canonical_id"]) or {}
            for thesis in theses
        }
        findings = thesis_auditor.audit_active_theses(
            theses, latest_snapshots=snapshots, today=today)
        now = db.now_iso()
        for thesis in theses:
            db.update_thesis(conn, thesis["thesis_id"], last_audited_at=now)
        output = {
            "audited_at": now,
            "today": today.isoformat(),
            "active_count": len(theses),
            "stop_breached": [f["thesis_id"] for f in findings if f.get("stop_breached")],
            "deadline_passed": [
                f["thesis_id"] for f in findings
                if any(c.get("verdict") == "DEADLINE_PASSED" for c in f["criteria"])
            ],
            "findings": findings,
        }
        _emit_paplog("audit_theses", {"active": len(theses),
                                      "stop_breached": len(output["stop_breached"])})
        _print_json(output, pretty=args.pretty)
        return 0
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# argparse
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="investment-specialist-cli",
        description="Investment Specialist deterministic runtime CLI",
    )
    parser.add_argument("--db", default=None, help="override ledger.sqlite path")
    parser.add_argument("--state-dir", default=None,
                        help="override var/investment-specialist state directory")
    parser.add_argument("--pretty", action="store_true", help="pretty-print JSON output")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("migrate", help="create state dirs and apply SQLite migrations")

    p_scan = sub.add_parser("scan-inbox", help="deterministic PDF inbox pass (zero token)")
    p_scan.add_argument("--no-ocr", action="store_true",
                        help="skip the bookscan OCR fallback for scanned PDFs")

    sub.add_parser("poll-feeds", help="poll configured public RSS/CNINFO feeds")

    p_claims = sub.add_parser("ingest-claims", help="validate & store a claim bundle")
    p_claims.add_argument("bundle", help="path to claim bundle JSON, or '-' for stdin")

    p_thesis = sub.add_parser("ingest-thesis", help="audit & store a thesis bundle")
    p_thesis.add_argument("bundle", help="path to thesis bundle JSON, or '-' for stdin")

    p_close = sub.add_parser("close-thesis", help="transition one thesis status")
    p_close.add_argument("--thesis-id", required=True)
    p_close.add_argument("--status", required=True,
                         choices=("TRIGGERED_STOP", "INVALIDATED", "CLOSED", "ACTIVE"))

    p_scan_mkt = sub.add_parser("close-scan", help="deterministic close-of-day quant scan")
    p_scan_mkt.add_argument("--market", required=True, choices=("CN", "US", "cn", "us"))
    p_scan_mkt.add_argument("--date", default=None, help="scan a specific trade date YYYY-MM-DD")

    p_ctx = sub.add_parser("context", help="assemble structured per-symbol context for skills")
    p_ctx.add_argument("--symbol", required=True, help="canonical id, e.g. CN:600519 / US:NVDA")
    p_ctx.add_argument("--days", type=int, default=20, help="snapshot history depth")

    p_audit = sub.add_parser("audit-theses", help="weekly deterministic audit of ACTIVE theses")
    p_audit.add_argument("--today", default=None, help="audit as-of date YYYY-MM-DD")

    snap_p = sub.add_parser("snapshot", help="cold-backup ledger.sqlite into snapshots/")
    snap_p.add_argument("--dest", default=None, help="override backup destination directory")

    return parser


_COMMANDS = {
    "migrate": cmd_migrate,
    "scan-inbox": cmd_scan_inbox,
    "poll-feeds": cmd_poll_feeds,
    "ingest-claims": cmd_ingest_claims,
    "ingest-thesis": cmd_ingest_thesis,
    "close-thesis": cmd_close_thesis,
    "close-scan": cmd_close_scan,
    "context": cmd_context,
    "audit-theses": cmd_audit_theses,
    "snapshot": cmd_snapshot,
}


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "pretty", None) is None:
        args.pretty = False
    handler = _COMMANDS[args.command]
    return handler(args)


if __name__ == "__main__":
    sys.exit(main())
