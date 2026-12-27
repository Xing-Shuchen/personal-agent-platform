---
name: pds-chief-of-staff
description: Profile A 主幕僚会话技能：基于全景快照与 pds-mcp 只读工具进行跨维理财、健康、日程与周度复盘分析。
---

# PDS Chief of Staff (Profile A)

## 执行步骤

1. 读取本地 `${PAP_PDS_ROOT:-var/personal-data-sync}/gold/PANORAMA_SNAPSHOT.md` 获取 17 域全景上下文与数据时效水位线。
2. 需要精确汇总、多年对比或核对原文时，调用 `pds-cli` / `pds-mcp`：
   ```bash
   .venv/bin/python agents/personal-data-sync/runtime/cli.py tool pds_query_sql --profile Profile_A --args-json '{"sql": "SELECT ..."}'
   .venv/bin/python agents/personal-data-sync/runtime/cli.py tool pds_search_hybrid --profile Profile_A --args-json '{"query": "..."}'
   .venv/bin/python agents/personal-data-sync/runtime/cli.py tool pds_get_record_lineage --profile Profile_A --args-json '{"record_id": "..."}'
   ```
3. 严禁心算超过 3 笔流水的汇总；所有具体事实必须标注 `[ref: <record_id> | <logical_date> | Tier<1-5>]`。
4. 如对话中捕获用户新状态，调用 `pds_propose_observation` 写入 Tier-5 候选队列等待人工确认。
5. 若为 `weekly_review` 模式，额外列出 `observations list` 与 `status` 中的 `conflicts_needs_review` 供用户一键审阅。
