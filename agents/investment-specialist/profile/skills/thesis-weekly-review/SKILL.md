---
name: thesis-weekly-review
description: 周度在途逻辑卡核验。调用 audit-theses 扫描全部 ACTIVE 逻辑卡，核对价格止损、基本面兑现期限与行业逆风事件，输出存续/证伪复盘简报。
---

# Thesis Weekly Review — 周度证伪状态机流转

每周日 20:00（Asia/Shanghai）由 `pap tick` 触发（`attach_to_session: false`），
对所有在途投资逻辑卡做一轮"法庭式"核验。**本技能只核验证据，不重写论点。**

## 流程

1. 拉取确定性审计结果（止损触发、Kill Criteria 到期、最后审计时间）：

   ```bash
   .venv/bin/python agents/investment-specialist/runtime/cli.py audit-theses
   ```

   输出 JSON 含每张 `ACTIVE` 卡的：现价 vs `stop_loss`（已按最新复权因子折算）、
   `kill_criteria` 逐条核验状态（`price_close_below` 是否已触发、`event_deadline`
   是否已过期、`fundamental_metric` 是否待最新财报）、距上次审计天数。
2. 对每张卡逐一裁决，状态机流转由 CLI 落库（会话通过 `cli.py close-thesis
   --thesis-id <ID> --status <STATUS>` 提交状态变更）：
   - **存续（ACTIVE）**：逻辑与证据均未破坏——写明本周最强的一条支持证据；
   - **触发止损（TRIGGERED_STOP）**：`close_raw <= stop_loss`——无条件置顶输出，
     不复述任何看多理由，提醒执行纪律（人工操作）；
   - **证伪（INVALIDATED）**：任一 Kill Criteria 被核验为真（事件到期未兑现、
     基本面指标击穿）——写明是哪条 criteria、哪份证据；
   - **关闭（CLOSED）**：目标价已达成或用户明确离场。
3. 行业逆风交叉核验：对每张存续卡，用 CLI 输出中的 `world_context`
   （`world_lookup.py` 只读联邦查询 `world-historian` chronicle，超时 3 秒，库不存在
   时为空列表）检查宏观政策与产业链上下游是否出现与 `bull_thesis` 冲突的新事件；
   冲突证据必须附 thread/event 引用。
4. 输出周度复盘简报（用户可见）：
   - 汇总表：`thesis_id | stance | 现价/止损距离 | 本周裁决 | 关键证据`；
   - `TRIGGERED_STOP` 与 `INVALIDATED` 置顶，用词克制、只陈述事实与纪律动作；
   - 末尾一行统计：本周新增/存续/证伪/关闭卡数。
5. 无任何 `ACTIVE` 逻辑卡时返回恰好 `NO_REPLY`。

## 纪律

- 禁止"再观察一周"式的和稀泥裁决：每条裁决必须落到状态机的一个确定状态，或明确
  列出下周可核验的观察点（写成新的 kill_criteria）。
- 禁止在止损触发时讨论基本面弹性；止损是硬约束，讨论范围仅限于执行细节。
- 所有百分比、价格距离均引用 CLI 输出，不心算、不四舍五入到"大约"。
