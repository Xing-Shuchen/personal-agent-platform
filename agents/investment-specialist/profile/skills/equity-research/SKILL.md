---
name: equity-research
description: 单票穿透式诊断。汇总 ledger 内同财年 EPS 演变、确定性量价指标与 world-historian 行业线索，生成经赔率硬校验的 Thesis Card。
---

# Equity Research — 单票穿透式诊断

对会话中指定的任意标的（如 `CN:300750` 或 `US:NVDA`）执行穿透式诊断，产出可证伪的
投资逻辑卡（Thesis Card）。**所有数字来自确定性 CLI，本会话禁止心算任何指标。**

## 流程

1. 规范化标的 ID。用户输入 `600519.SH` / `sh600519` / `NVDA` 等一律先归一为
   `<MARKET>:<SYMBOL>`（`CN:600519` / `US:NVDA`）。无法识别时向用户确认，不要猜。
2. 拉取一键结构化上下文（零 Token 预算，纯本地）：

   ```bash
   .venv/bin/python agents/investment-specialist/runtime/cli.py context --symbol CN:300750
   ```

   输出 JSON 含：`instrument`、`latest_snapshot`（MA 排列 / ATR / RSI / vol Z / RS /
   回撤 / 信号标签）、`claims`（历史研报同财年对齐 EPS 演变与 delta_verdict）、
   `theses`（在途逻辑卡）、`world_context`（world-historian 只读检索的宏观/行业线索）。
3. 若本地上下文不足（无快照、无研报），可用 `web.search` / `web.read` 补充公开信息，
   但任何盈利预测数字必须来自可溯源的研报页码引用（`provenance`），否则只能定性描述。
4. 在上下文中完成三段论诊断：
   - **预期差**：市场当前定价隐含了什么？近 180 天同财年 EPS 共识是上修还是下修？
     是否出现 `NARRATIVE_SHIFT`（老逻辑未兑现、悄悄换故事）？
   - **量价结构**：`ma_regime`、`RS_LEADER/RS_LAGGARD`、波动与量能状态支持哪种 stance？
   - **死因推演（Red-Team Pre-mortem）**：假设半年后亏损 25%（或踏空），写出最可能的
     3 个独立死因，并为每个死因配一条可核验的 Kill Criteria。
5. 按 `profile/references/thesis-bundle.md` 契约输出严格 JSON，交回 CLI 校验落库：

   ```bash
   .venv/bin/python agents/investment-specialist/runtime/cli.py ingest-thesis <bundle.json>
   ```

6. CLI 返回结果中若含 `downgraded_reason: "rr_below_floor"`，必须在回复中原样告知用户
   赔率不足、评级已被强制降级为 `WATCH_PULLBACK`，并给出改善赔率的回调入场参考价。

## 纪律

- `Target > MidEntry > StopLoss > 0` 与 `RR >= min_rr_ratio` 是代码硬约束；被拒绝入库时
  修正逻辑卡而不是绕开校验。
- 止损价优先用 `2 * ATR(14)`（`default_atr_stop_mult`）与关键支撑位两者取合理者，
  并在 `kill_criteria` 中写入 `price_close_below` 规则。
- 不连接实盘、不下单、不承诺收益。回复末尾附一句风险提示即可，不要堆砌免责声明。
- 交互式技能：本技能只在用户主动发起时输出内容，不主动打扰。
