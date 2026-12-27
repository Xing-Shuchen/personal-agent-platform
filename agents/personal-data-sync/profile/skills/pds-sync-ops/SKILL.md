---
name: pds-sync-ops
description: PDS 同步运维、历史回填（Backfill）、记录擦除（Forget/Purge）、便携导出与应急止血操作指南。
---

# PDS Sync Ops

## 常用确定性命令

- 初始化底座：`.venv/bin/python agents/personal-data-sync/runtime/cli.py init`
- 增量同步入库：`.venv/bin/python agents/personal-data-sync/runtime/cli.py ingest --source all`
- 历史冷启动回填：`.venv/bin/python agents/personal-data-sync/runtime/cli.py ingest --source all --backfill-mode`
- 编译全景快照：`.venv/bin/python agents/personal-data-sync/runtime/cli.py compile-snapshot`
- 查看同步状态与断流告警：`.venv/bin/python agents/personal-data-sync/runtime/cli.py status --pretty`
- 精准撤销/硬销毁：`.venv/bin/python agents/personal-data-sync/runtime/cli.py forget --record-id <id> [--purge-bronze]`
- 全量便携导出：`.venv/bin/python agents/personal-data-sync/runtime/cli.py export --bundle var/personal-data-sync/pds_portable.tar.gz`
- 校验回复引用准确性：`.venv/bin/python agents/personal-data-sync/runtime/cli.py verify-citations <file>`

## 原件清除

`forget` 默认只撤销记录。指定 `--purge-bronze` 时，JSONL 按条目、CSV 按含引号和跨行字段的逻辑记录、ICS 按完整的 VEVENT 清除。只有经验证且由单条记录独占的 Maildir 邮件才会整件移除。

遇到原件内容已变、身份不明、聚合记录或无法拆分的共享文件，命令返回错误。请核对原件与导入记录的对应关系，保留有冲突的文件，避免手动按旧行号清除。不要把软撤销或清除失败报告为原件已经销毁。


同一记录软撤销后仍可加 `--purge-bronze` 清除原件。返回 `tombstoned` 表示已隐藏，`purged` 表示已清除，`not_matched` 表示未匹配。外部归档等不归 Bronze 管理的来源会返回 `error`，命令以非零状态退出。

若清除已提交但数据库整理或快照编译失败，修复故障后用相同参数重试。返回 `resumed: true` 表示仅继续上批收尾，不会把期间新增的记录纳入清除。


## 邮件补抓

同步按账号和文件夹分别记录进度。邮件和账单附件都完整写入后才确认 UID。遇到空响应或写入错误，查看 `failed_uid` 和该文件夹的 `error`。下一轮搜索从缺口前继续，其他文件夹可以独立完成。

旧版游标第一次升级时会在 `initial_lookback_days` 配置的范围内分批回查，保留旧原件。需要覆盖更早的缺口时，在首次升级前扩大相应账号的回查天数。账号名应保持稳定且唯一。邮箱目录标识、UIDVALIDITY 和 UID 共同标识一份邮件原件，账单还区分附件序号。


## 日历和步数更新

CalDAV 每个日历集合使用独立目录。同步按目录、UID 和 RECURRENCE-ID 识别事件，以 SEQUENCE 和 LAST-MODIFIED 或 DTSTAMP 决定新旧。更正和取消请保留相同身份并递增 SEQUENCE。忙闲工具和快照按查询窗口展开周期，快照显示实例时间，引用指向实际入库的主记录或例外记录。无效时间和规则计入 `quarantined`。

步数在同一 15 分钟内按设备优先级选取一项，补录后重算每日总数。通过 `pds_get_record_lineage` 的 `source_refs` 可查到所有参与汇总的时间桶。
