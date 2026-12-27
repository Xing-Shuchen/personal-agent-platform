# Personal Historian

## 恢复周报副本

周报正文保存在本地状态目录的 `literary/` 下。旁边的 JSON 记录摘要版本、正文校验值和最近一次导出的路径及校验值。定时任务发现同一版本的 Obsidian 副本缺失时会报告 `missing`，保留用户的删除操作。

确认要恢复某周的副本或首次配置了笔记库后，在仓库根目录使用与任务相同的 Historian 环境变量执行以下命令。

```bash
python agents/personal-historian/runtime/historian.py repair-literary --period 2026-W42
```

命令使用 `PAP_AGENT_STATE_DIR`，默认读 `var/personal-historian`。它只补写缺失的副本，无需模型。摘要已过期、正文被改动、已有手工笔记或目标路径发生冲突时，命令会停止并返回非零退出码。

本地渲染也丢失时，可以显式重新生成。操作前请确认当前周报版本和手工编辑已留存。

```bash
pap job run personal-historian historian-weekly-literary-render --arg period=2026-W42 --arg rerender=true
```

重新生成会调用模型。已有笔记与上次导出记录不一致时，新稿保留在状态目录中，供手动核对。
