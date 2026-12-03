---
name: portfolio-doctor
description: "组合体检。收盘扫描（runner: command 零 Token）与交互式持仓集中度、ATR 止损敞口、滞涨仓位诊断；分市场原币与折算本币双口径。"
---

# Portfolio Doctor — 组合体检

本技能承载两类运行：

## A. 定时收盘扫描（runner: command，确定性零 Token）

清单中 `invest-cn-close-quant` / `invest-us-close-quant` 通过 `runner: command` 执行，
argv 即：

```text
.venv/bin/python agents/investment-specialist/runtime/cli.py close-scan --market CN
.venv/bin/python agents/investment-specialist/runtime/cli.py close-scan --market US
```

CLI 完成：watchlist 同步 → 行情适配器拉取 260 日前复权日线 → `adj_factor` 除权跳变
核查与在途逻辑卡价位折算 → 纯 Python 指标计算（MA 排列 / ATR / RSI / vol Z / RS /
回撤）→ 写 `market_snapshots` → 信号分层门控（`signal_gate.py`）。P0/P1 之外的常规
交易日静默落库，**绝不调用 `pap/gate.py`**。本 SKILL.md 对 command 运行仅作审计凭证，
不供给模型。

`invest-ledger-snapshot`（`cli.py snapshot`）同理：每日 03:30 将 `ledger.sqlite`
冷备到 `var/investment-specialist/snapshots/`，纯本地，不投递。

## B. 交互式组合体检（模型会话）

用户主动询问组合状态时执行：

1. 读取 `var/investment-specialist/watchlist.yaml`：`holding` 持仓（shares、avg_cost、
   currency）、`fx_rates_to_cny` 参考汇率、`portfolio_rules`（单票仓位上限、ATR 止损
   倍数）与基准映射。
2. 拉取确定性上下文（禁止心算指标）：

   ```bash
   .venv/bin/python agents/investment-specialist/runtime/cli.py context --symbol CN:300750
   .venv/bin/python agents/investment-specialist/runtime/cli.py audit-theses
   ```

3. 按**单市场原币**与**折算本币（CNY）双口径**汇总：
   - 行业暴露集中度（申万/GICS 一级行业聚合），点名超过 `max_single_position_pct`
     预警线的单票与行业；
   - 单票 `2 * ATR(14)` 潜在组合回撤百分比：`shares * 2 * ATR * fx / 组合总市值`，
     给出全组合同口径压力合计；
   - 滞涨仓位识别：`RS_LAGGARD`（近 20 日跑输基准 ≤ -8%）且最近研报 `delta_verdict`
     为 `DOWNGRADE` / `NARRATIVE_SHIFT` 的持仓，列为"基本面预期下修的滞涨仓位"；
   - 在途逻辑卡止损距离：现价距 `stop_loss` 的百分比，最接近触发者置顶。
4. 输出以体检表格式呈现，每项结论必须能回溯到 CLI 输出的具体字段；无持仓或无快照时
   如实说明数据缺口，不要编造数字。

## 纪律

- 交互式体检不主动投递；仅收盘扫描的 P0/P1 信号经 `pap/gate.py` 放行后才打扰用户。
- 汇率仅作本地参考口径汇总，不做任何换汇建议 timing 判断。
- 不连接实盘柜台；发现的减仓/止损动作只作为纪律提醒输出，由人工执行。
