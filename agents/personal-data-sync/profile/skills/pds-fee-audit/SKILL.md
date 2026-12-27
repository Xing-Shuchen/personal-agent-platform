---
name: pds-fee-audit
description: 历史银行隐性收费审计与合规维权申诉函本地起草闭环（SPEC v0.11 Use Case 2）。
---

# PDS Hidden Bank Fee Audit & Draft (Profile A)

## 执行流程

1. 调用 `pds_query_sql` 在 `v_transactions` 上精确拉取全部 `category = 'finance:bank_fee'` 或周期性扣款证据（含 `record_id`, `logical_date`, `amount_decimal`, `raw_description`, `native_id`），并调用 `pds_get_record_lineage` 核对 Bronze 原件行。
2. 调用 `pds_search_hybrid(domains=["email", "document"])` 反向排除主动签约/书面告知证据。
3. 使用不含任何个人信息的纯课题查询现行监管法规依据（《商业银行服务价格管理办法》《金融消费者权益保护实施办法》）。
4. 起草含确定性占位符（`{{USER_REAL_NAME}}`, `{{CARD_...}}`, `{{PHONE_MAIN_MASKED}}`）的申诉函 Markdown。
5. 调用 `pds_render_local_draft(..., channel="email_draft")` 在本地离线回填真实 L4 锚点写入本地草稿目录；**严禁回读已回填明文**，仅向用户报告草稿路径与校验哈希，由用户审阅后自行发送。
