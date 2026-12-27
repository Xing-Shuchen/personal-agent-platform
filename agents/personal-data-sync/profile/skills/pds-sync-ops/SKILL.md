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
