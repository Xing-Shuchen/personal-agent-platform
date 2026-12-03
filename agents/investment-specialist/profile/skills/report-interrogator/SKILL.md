---
name: report-interrogator
description: 手动/定时研报脱水拷问。先跑确定性抽取（scan-inbox / poll-feeds），无 pending 文档立即 NO_REPLY 零空转；有新研报则抽取跨财年盈利预测交 CLI 落库并输出预期差拷问。
---

# Report Interrogator — 研报脱水与假设挑刺

两段式契约：**第一阶段是纯确定性 CLI（零 Token），只有存在 `pending` 文档时才进入
第二阶段会话拆解。**

## 阶段一：确定性预处理

按调度参数 `mode` 执行其一：

```bash
# mode: inbox —— 用户手动投递到 var/investment-specialist/inbox/ 的 PDF
.venv/bin/python agents/investment-specialist/runtime/cli.py scan-inbox

# mode: feeds —— var/investment-specialist/feeds.yaml 配置的公开 RSS / 巨潮关注
.venv/bin/python agents/investment-specialist/runtime/cli.py poll-feeds
```

CLI 完成 SHA-256 去重、pdfplumber 原生表格提取（扫描件走 pypdfium2 + bookscan
RemoteOCR 降级）、产物写入 `pending/<doc_id>.md` 并登记 `ingest_status='pending'`。

**输出 JSON 中 `pending == 0` 时，本次运行立即返回恰好 `NO_REPLY`，不做任何模型工作。**
重复投递的文档在 CLI 层零 Token 跳过，与本会话无关。

## 阶段二：脱水拷问（仅当存在 pending 文档）

对每个 `pending` 文档：

1. 读取 `var/investment-specialist/pending/<doc_id>.md`（含逐页文本与财务预测表格）。
2. 脱水：跳过一切套话、行业综述与评级复述，只留**边际变化**。
3. 按 `profile/references/claim-bundle.md` 契约输出严格 JSON（跨财年
   `forecasts[{year, eps, ...}]`、`catalyst_tags`、逐字页码证据 `provenance`），交回：

   ```bash
   .venv/bin/python agents/investment-specialist/runtime/cli.py ingest-claims <bundle.json>
   ```

   同财年对齐 EPS Delta 与 `delta_verdict` 由 `consensus_delta.py` 确定性计算，
   会话侧严禁自行给出百分比或改判。
4. CLI 返回的每条 claim 结果中，围绕以下三项组织用户可见输出（仅对
   `delta_verdict != INLINE` 或用户手动投递的文档投递消息）：
   - 【3 个最脆弱的盈利假设】——从 `assumptions` 中挑出最可能证伪的三条，说明验证信号；
   - 【同财年共识预期差】——引用 CLI 计算的 `eps_delta_pct` 与 `delta_verdict`
     （`UPGRADE` / `DOWNGRADE` / `NARRATIVE_SHIFT`），`NARRATIVE_SHIFT` 必须点名
     新旧叙事差异并提示"老逻辑是否未兑现"；
   - 【上下游可交叉验证的先行指标】——给出 2~3 个可跟踪的公开先行指标。

## 投递纪律

- 分层门控由 `signal_gate.py` 在 CLI 内完成：`INLINE` 维持评级研报与常规文档只落库，
  绝不调用 `pap/gate.py`；CLI 输出 JSON 的 `gate` 字段给出每条结论的放行状态。
- 仅当 CLI 标记 P0（inbox 新研报拆解完成 / 高优风险公告）或 P1（预期差实质变动）且
  `gate.allowed == true` 时向用户投递消息；否则返回恰好 `NO_REPLY`。
- 命令失败（解析错误、schema 违约）时如实报错供 PAP 运行日志审计，不要假称完成，
  也不要向用户投递半成品。
