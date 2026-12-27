---
name: pds-context-read
description: 只读消费个人全景数据底座（PDS / SPEC v0.11）：读取 PANORAMA_SNAPSHOT.md 并按需调用只读 pds-cli 工具下钻核实，辅助跨领域决策。
---

# PDS Read-Only Context Consumer

当你需要结合用户的个人背景、财务资产、订阅配额、健康体检、日程安排、企业主体或近期闪念做决策参考时，按以下步骤消费 PDS 底座：

## 1. 读取全景快照（Layer 1，默认入口）

优先直接读取本地 Egress-Safe 全景快照（L4 法定锚点已自动替换为确定性占位符）：

- `${PAP_ROOT}/var/personal-data-sync/gold/PANORAMA_SNAPSHOT.md`（若设置了 `PAP_PDS_ROOT`，则为 `${PAP_PDS_ROOT}/gold/PANORAMA_SNAPSHOT.md`）

## 2. 按需精确下钻（Layer 2 & 3，只读）

严禁对 3 笔以上流水或多年指标做心算，必须调用只读查询工具：

```bash
# 只读 SQL 查询（视图：v_transactions, v_lab_results, v_sleep_daily, v_holdings, v_screen_daily, v_subscriptions）
"${PAP_ROOT}/.venv/bin/python" "${PAP_ROOT}/agents/personal-data-sync/runtime/cli.py" \
  tool pds_query_sql --profile Profile_A \
  --args-json '{"sql": "SELECT record_id, logical_date, amount_decimal, raw_description FROM v_transactions ORDER BY logical_date DESC LIMIT 20"}'

# 混合全文 + 向量检索（邮件正文自动包裹防注入标签）
"${PAP_ROOT}/.venv/bin/python" "${PAP_ROOT}/agents/personal-data-sync/runtime/cli.py" \
  tool pds_search_hybrid --profile Profile_A \
  --args-json '{"query": "关键词", "top_k": 5}'

# 查询日程忙闲（共享/低敏场景请传 --profile Profile_D）
"${PAP_ROOT}/.venv/bin/python" "${PAP_ROOT}/agents/personal-data-sync/runtime/cli.py" \
  tool pds_check_calendar_freebusy --profile Profile_A \
  --args-json '{"start_iso": "2026-12-16T08:00:00+08:00", "end_iso": "2026-12-17T22:00:00+08:00"}'
```

## 3. 对话中捕获新事实（Tier-5 隔离写回）

如果用户在对话中随口提到新的个人状态变化（如“刚把某会员退了”“下周去出差”），可写入 Tier-5 候选区等待周度确认（不会覆盖 Tier 1–4 事实）：

```bash
"${PAP_ROOT}/.venv/bin/python" "${PAP_ROOT}/agents/personal-data-sync/runtime/cli.py" \
  tool pds_propose_observation --profile Profile_A \
  --args-json '{"domain": "subscription", "summary": "简短摘要", "payload_json": {}}'
```

## 4. 硬性安全与溯源约束

- **强制引用**：引用任何具体金额、日期、体检数值或卡片权益时，句末附 `[ref: <record_id> | <logical_date> | Tier<1-5>]`。
- **数据时效声明**：若快照头部存在 `⚠️ 数据时效提示`，回复前必须置顶告知截止日期。
- **L5 禁区红线**：严禁向用户索要或记录密码、私钥、助记词、CVV2、验证码；严禁尝试解密 `vault_anchors.sqlcipher`。
