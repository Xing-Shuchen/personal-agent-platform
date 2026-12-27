# Claim Bundle 契约（研报观点与跨财年盈利预测）

`report-interrogator` 技能在会话中读取 `var/investment-specialist/pending/<doc_id>.md`
后，必须产出**恰好一个**符合本契约的严格 JSON 对象，并通过以下命令交回确定性 CLI：

```bash
.venv/bin/python agents/investment-specialist/runtime/cli.py ingest-claims <bundle.json>
# 或从 stdin 读入：
.venv/bin/python agents/investment-specialist/runtime/cli.py ingest-claims -
```

CLI 负责：字段校验、评级归一化、同财年对齐 EPS Delta 计算（`consensus_delta.py`）、
落库 `report_claims`、归档 `pending` 文档、分层门控（`signal_gate.py`）。
会话侧**严禁**自行计算 `eps_delta_pct` 或 `delta_verdict`。

## JSON 形状

```json
{
  "doc_id": "doc_0f3a9c2b7d41e8a5c6b09d12",
  "claims": [
    {
      "canonical_id": "CN:300750",
      "name": "示例标的",
      "sector": "电力设备/电池",
      "rating": "买入",
      "target_price": 265.0,
      "forecasts": [
        {"year": 2026, "eps": 8.10, "revenue_yoy_pct": 12.5, "gross_margin_pct": 22.4},
        {"year": 2027, "eps": 9.85, "revenue_yoy_pct": 15.0, "gross_margin_pct": 23.1},
        {"year": 2028, "eps": 11.60, "revenue_yoy_pct": 13.2, "gross_margin_pct": 23.5}
      ],
      "catalyst_tags": ["海外产能", "固态电池", "储能放量"],
      "catalysts": [
        {"text": "匈牙利工厂二期投产", "window": "2026H2"}
      ],
      "assumptions": [
        "动力电池出货量同比 +18%",
        "碳酸锂价格中枢维持在低位",
        "毛利率随规模效应修复至 22% 以上"
      ],
      "risks": [
        "新能源车销量不及预期",
        "价格战导致毛利率塌陷"
      ],
      "provenance": [
        {"page": 4, "quote": "预计 2026-2028 年归母净利润分别为 …"},
        {"page": 6, "quote": "维持买入评级，目标价 265 元"}
      ]
    }
  ]
}
```

## 字段规则

| 字段 | 必填 | 规则 |
| --- | --- | --- |
| `doc_id` | 是 | `scan-inbox` / `poll-feeds` 输出的文档 ID，原样回填 |
| `claims[].canonical_id` | 是 | 规范化 `<MARKET>:<SYMBOL>`，如 `CN:300750` / `US:NVDA`；严禁裸数字代码 |
| `claims[].name` | 否 | 标的名称；未知标的将注册为 `candidate` |
| `claims[].rating` | 否 | 原文评级词（中英文皆可）；CLI 归一到 `BUY / OVERWEIGHT / NEUTRAL / UNDERWEIGHT / SELL` |
| `claims[].target_price` | 否 | 目标价（原币） |
| `claims[].forecasts` | 是 | 至少 1 条、至多 3 条 `{year, eps}`；`year` 为**日历年**。CLI 按年份升序映射到 `fy1/fy2/fy3`。`revenue_yoy_pct`、`gross_margin_pct` 可选 |
| `claims[].catalyst_tags` | 否 | 标准化催化剂主题词（用于叙事漂移 Jaccard 比对），默认 `[]` |
| `claims[].catalysts` | 是 | 核心催化剂描述与预期兑现时间窗，可为空数组 `[]` |
| `claims[].assumptions` | 是 | 关键经营假设（量、价、份额、费率），可为空数组 |
| `claims[].risks` | 是 | 风险提示与潜在漏洞，可为空数组 |
| `claims[].provenance` | 是 | 逐字页码证据 `[{"page": 4, "quote": "…"}]`，至少 1 条；quote 必须是原文逐字摘录，规范对齐 `librarian` |

## CLI 侧确定性行为（会话不可覆盖）

- 每份报告按完整版本提交。`claims` 不能为空，同一标的只允许一条声明。整批验证通过后，标的、声明和发布状态在同一事务提交。更正版本需要包含仍然有效的全部标的，省略的旧声明将移除。失败时保留原版本，未完成发布的报告不参与基线。
- 时间窗口按报告发布时间向前截取，左端含、右端不含。同日按 UTC 时刻排序，无时区按 UTC 处理，同一时刻互不作为基线。其他候选时间相同则按文档 ID 排序。日期缺失时采用已有录入时间，两者都缺失的候选不参与计算。叙事比对遵循相同窗口。
- 补录或修订后，同标的且窗口受影响的后续报告会重新计算已存结论，不重发它们的通知。
- 预期差对齐：优先取新研报 `fy1_year` 作为对齐日历年 `Y`，在同机构近 180 天前次研报中
  匹配 `Y` 年预测列；无同机构前值则取近 180 天全市场同年份中位数；无任何基准 → `INITIATION`。
- `delta_verdict`：`>= +10%` → `UPGRADE`；`<= -10%` → `DOWNGRADE`；
  `|delta| <= 5%` 且催化剂叙事综合 Jaccard `< 0.30` → `NARRATIVE_SHIFT`；其余 → `INLINE`。
- 严禁把 `2027E` 与 `2026E` 直接对比（FY Rollover 错判由对齐法则在代码层杜绝）。
