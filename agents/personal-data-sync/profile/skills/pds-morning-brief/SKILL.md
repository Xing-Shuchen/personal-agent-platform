---
name: pds-morning-brief
description: 每日 09:00 跨维薅羊毛、订阅平替、企业权益与 AI 配额重置早报（SPEC v0.11 Use Case 1）。
---

# PDS Morning Brief (Profile C)

## 执行流程

1. 检查 `${PAP_PDS_ROOT:-var/personal-data-sync}/gold/PANORAMA_SNAPSHOT.md`（若过期先执行 `compile-snapshot`）。
2. 提取**不含任何个人身份锚点**的公共检索主题（如所在行政区消费券、对应银行小微企业政策、云厂商企业新户赠金、运营商积分兑换活动）。
3. 将公共检索主题交由无 PDS 权限的隔离检索步骤（Profile B）获取最新公开活动规则。
4. 在主分析步骤中将全景快照与公开活动规则交叉匹配，并用 `pds_query_sql` 核验订阅金额与配额重置倒计时。
5. 按“预计净收益 / 紧迫度”排序输出 **Top 5** 可执行建议，每条附 `[ref: ...]` 溯源与操作入口；若存在数据源断流告警，置顶提示。
