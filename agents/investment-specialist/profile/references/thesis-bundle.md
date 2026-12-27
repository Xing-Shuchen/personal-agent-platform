# Thesis Bundle 契约（投资逻辑卡与 Kill Criteria）

`equity-research` / `thesis-weekly-review` 技能生成投资逻辑卡时，必须产出**恰好一个**
符合本契约的严格 JSON 对象，并交回确定性校验器落库：

```bash
.venv/bin/python agents/investment-specialist/runtime/cli.py ingest-thesis <bundle.json>
# 或从 stdin 读入：
.venv/bin/python agents/investment-specialist/runtime/cli.py ingest-thesis -
```

`thesis_auditor.py` 是唯一裁判：几何合法性、盈亏比硬门槛、Red-Team 完整性与 Kill
Criteria 可核验性全部由代码强制，会话侧的任何"我觉得可以"都不算数。

## JSON 形状

```json
{
  "canonical_id": "CN:300750",
  "as_of": "2026-12-02",
  "stance": "LONG",
  "reference_price": 250.0,
  "entry_low": 235.0,
  "entry_high": 245.0,
  "target_price": 320.0,
  "stop_loss": 208.0,
  "basis_adj_factor": 1.0,
  "bull_thesis": "海外产能释放 + 储能第二曲线，市场仍按单一动力电池业务定价……",
  "red_team_premortem": [
    "死因1：欧美关税壁垒升级，海外产能爬坡不及预期，2027 出货指引被迫下修",
    "死因2：行业价格战复燃，毛利率跌破 18%，盈利预测整体塌陷",
    "死因3：大股东解禁洪峰叠加减持公告，筹码结构恶化压制估值"
  ],
  "kill_criteria": [
    {"type": "price_close_below", "value": 208.0, "note": "日线收盘有效跌破前波段起涨支撑"},
    {"type": "fundamental_metric", "metric": "gross_margin_pct", "op": "<", "value": 18.0, "window": "2027Q1"},
    {"type": "event_deadline", "by_date": "2027-03-31", "expected": "匈牙利二期投产公告落地"}
  ],
  "supporting_docs": ["doc_0f3a9c2b7d41e8a5c6b09d12"]
}
```

## 字段规则

| 字段 | 必填 | 规则 |
| --- | --- | --- |
| `canonical_id` | 是 | 规范化 `<MARKET>:<SYMBOL>` |
| `as_of` | 否 | 建卡日期 `YYYY-MM-DD`，缺省取当天；用于生成 `thesis_id = THESIS-<MARKET><SYMBOL>-<YYYYMMDD>` |
| `stance` | 是 | `LONG / WATCH_PULLBACK / HOLD / TRIM / AVOID` |
| `reference_price` | 是 | 建卡时基准现价；`entry_low/entry_high` 缺省时作为 MidEntry 回退 |
| `entry_low` / `entry_high` | 否 | 入场区间（原币）；MidEntry = `(entry_low + entry_high) / 2` |
| `target_price` | LONG/WATCH_PULLBACK 必填 | 目标价 |
| `stop_loss` | LONG/WATCH_PULLBACK/HOLD 必填 | 止损价，必须 `> 0` |
| `basis_adj_factor` | 否 | 卡片报价对应的复权因子。省略时采用最新快照因子（无快照时用 `1.0`）。显式基准不同则同步折算全部价位和 `price_close_below` 规则。早于最新快照的补扫只写历史行情，不修改在途卡片 |
| `bull_thesis` | 是 | 核心预期差逻辑；`AVOID` 时写核心看空/回避理由 |
| `red_team_premortem` | 是 | **不少于 3 条**独立反方死因推演（数组，或每条一行的文本）；空或不足 3 条直接拒绝入库 |
| `kill_criteria` | 是 | **至少 1 条**机器/周审可核验规则，类型见下 |
| `supporting_docs` | 否 | 支撑研报 `doc_id` 列表 |

## Kill Criteria 规则类型

```json
{"type": "price_close_below", "value": 168.5, "note": "日/周收盘有效跌破前波段起涨支撑位"}
{"type": "fundamental_metric", "metric": "gross_margin_pct", "op": "<", "value": 21.0, "window": "2027Q1"}
{"type": "event_deadline", "by_date": "2027-03-31", "expected": "海外大客户定点公告落地"}
```

## 硬约束（`thesis_auditor.py` 强制执行）

1. **价格几何**：`LONG` / `WATCH_PULLBACK` 必须满足 `Target > MidEntry > StopLoss > 0`，
   否则直接抛错拒绝入库。
2. **盈亏比硬门槛**：`RR = (Target - MidEntry) / (MidEntry - StopLoss)`。
   请求 `LONG` 但 `RR < min_rr_ratio`（`watchlist.yaml` 配置，默认 2.5）时，代码层
   强制降级为 `WATCH_PULLBACK`，并在结果中标记 `downgraded_reason = "rr_below_floor"`。
3. **Red-Team 完整性**：`red_team_premortem` 非空且不少于 3 条独立要点。
4. **可核验证伪**：`kill_criteria` 至少 1 条且类型/字段合法。

校验通过后 CLI 落库 `investment_theses`（`status = 'ACTIVE'`），周度复盘由
`cli.py audit-theses` 驱动状态机流转（`TRIGGERED_STOP / INVALIDATED / CLOSED`）。
