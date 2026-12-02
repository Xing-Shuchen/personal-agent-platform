---
name: compiler-hpc-brief
description: 每日搜集各方科技报道中涉及 AI 编译器与大模型高性能计算软件栈的重要新闻，以科技媒体视角筛选过去 24 小时内的重大进展，生成简洁的简体中文简报并归档到 Obsidian vault。
---

# AI 编译器与大模型高性能计算软件栈简报

搜集并核验大致过去 24 小时内各方科技报道中涉及 AI 编译器与大模型高性能计算软件栈的重要新闻，生成一份面向技术从业者的简洁中文简报。选题以科技媒体视角为先：关注行业与技术层面的重要进展，而不是仓库级的细碎动态。只做新闻搜集与筛选，不把普通产品宣传或泛 AI 热点写入简报。

## 信息范围

只收录与以下方向直接相关、且已出现在科技报道中或具有媒体报道价值的进展（这三个方向是主题边界，不是逐项目扫描清单）：

- AI 编译器与中间表示：MLIR、TVM、Triton、XLA、IREE、`torch.compile`/Inductor、ONNX Runtime，以及 LLVM 相关的编译、代码生成和运行时技术；
- 高性能推理与训练栈：vLLM、SGLang、TensorRT-LLM、DeepSpeed、Megatron-LM、PyTorch 分布式、JAX，以及 CUDA、ROCm、oneAPI 生态；
- 互连与集群：NCCL、MSCCL、RDMA、InfiniBand、Ultra Ethernet、NVLink/GB 系列软件栈，以及 Slurm、Kubernetes GPU 调度器和训练、推理任务编排。

值得报道的消息是具有媒体报道价值的进展，包括：

- 厂商或开源项目的重大发布与技术路线图（重大版本、重要新特性、大厂软件栈路线调整）；
- 有明确测试条件的性能突破，如吞吐、延迟、扩展效率或显存方面的显著提升；
- 重大架构或生态变化，如新内核、新中间表示、新编译流程、新并行方式、新调度策略，或主流框架与硬件平台之间支持关系的变化；
- 治理与许可证的重大变更，如许可证、维护者、项目治理、兼容策略的重要调整；
- 行业趋势性事件，如 MLSys、OSDI 等权威会议或可信论文中引发广泛报道的重要成果，以及对软件栈格局有影响的并购、合作和生态联盟。

排除纯产品发布会、营销稿、融资稿、无技术细节的新品消息、泛 AI 新闻、标题党、未经复现或缺少测试语境的性能炒作，以及只修复少量问题的常规小版本。硬件发布只有在它带来明确的软件栈、编译器、通信库或调度机制变化时才可收录。

单个 PR、commit、issue 讨论和常规补丁级改动不单独成条。只有当此类变化已被可信科技媒体报道、并构成重大进展时才可收录，且以报道所讲述的事件与影响为准来写，不罗列仓库层面的细节（提交哈希、PR 编号、文件级改动等）。

## 搜集与核验

1. 先读取当前 profile 目录的 `config.yaml`。若 `$PAP_AGENT_STATE_DIR` 中已有 RSS 快照、来源快照或搜索缓存，先查看过去 24 小时的本地内容；不存在时直接继续，不要因此中断。
2. 再做网页搜索并阅读报道原文。发现线索以可信科技媒体为先：英文如 Phoronix、The Register、HPCwire、InsideHPC、The Next Platform、SemiAnalysis、ServeTheHome；中文如机器之心、量子位、知乎技术专栏。官方博客、发布说明、GitHub Release 和 arXiv 论文用于核验报道中的事实与数字，不再作为逐仓库、逐项目扫描的线索来源。
   搜索预算是硬上限：最多 8 次搜索调用，按「编译器/IR」「推理训练」「互连/集群」三个方向各做一次面向科技报道的聚合检索，只有发现候选后才补充官方原文或论文的核验检索。每次搜索最多保留 5 个结果；只把标题、日期、URL 和不超过 600 字符的摘要带入后续判断。禁止为同一主题重复改写查询，也禁止全量遍历来源列表。
3. 社区讨论（如 Hacker News）、聚合站和中文转述只能用于发现线索。科技媒体报道中的版本、性能数字、许可证、维护者变更和路线图应尽量由官方公告、发布说明、论文或作者原文核验；无法核验的内容不收录。
4. 核对发布日期和事件发生日期，只把过去 24 小时内首次发布或发生实质更新的内容计入窗口。合并同一事件的重复报道，并避免重复最近简报已经报道且没有新进展的消息。
5. 性能结果必须交代必要语境，包括硬件、软件版本、模型或工作负载、精度和对比基线。原文未提供时不得自行补全，也不要把不同条件下的数字直接比较。

网页工具返回的完整搜索结果或原文不得原样连续堆叠进上下文。候选不足 5 条时宁可少报；候选达到 15 条、或已经覆盖三个方向后立即停止搜索。不要扫描整个 home、repo、日志目录或历史会话来补充背景。

## 筛选与排序

目标筛选 5 至 15 条，按新闻价值、技术影响与可信度排序，并兼顾编译器、推理训练栈和互连集群，不要求为了领域均衡而保留低价值消息。仓库级细碎变动即使技术上成立，也不因凑数而收录。宁缺毋滥：有重大进展但不足 5 条时只报告实际条目，不得用次要消息凑数；完全没有重大进展时也必须输出简报标题、检索窗口和「过去 24 小时暂无重大进展」，不能返回 `NO_REPLY` 或其他静默标记。

优先级依次为：多家可信科技媒体报道的重大进展或项目官方重大发布；其次是权威技术博客与原始论文；社区讨论仅作发现线索，不单独作为收录依据。对厂商自报的性能结论明确注明“厂商数据”；对论文中尚未复现的结论明确注明“论文结果”。

## 输出格式

只输出简体中文，不写搜集过程、搜索词、候选列表或免责声明。简报使用以下结构：

```text
AI 编译器与高性能计算软件栈简报｜YYYY-MM-DD

- **标题**：一句话说明它为何重要。来源：[原文标题｜机构或站点](原文链接)
- **标题**：一句话说明它为何重要。来源：[原文标题｜机构或站点](原文链接)

——回复条目主题，即可让 World Historian 开始长期追踪。
```

每条只写一个要点，标题加粗，“为什么重要”严格控制为一句话；来源必须链接到支撑该条结论的原始页面，必要时可在同一条追加一个交叉核验来源。不要虚构链接、日期、版本号或性能数字。

结尾必须原样保留这一固定行：

```text
——回复条目主题，即可让 World Historian 开始长期追踪。
```

若没有重大进展，仍然输出上述标题、检索窗口和「过去 24 小时暂无重大进展」，并保留固定结尾；不得静默。

## 落盘归档与 vault 同步（生成简报后必做）

简报生成后，必须把与推送内容完全一致的正文归档到 Obsidian vault，并按 vault 同步 SOP 提交推送。只做归档，不改动简报内容本身，也不改动运行模型。

本节命令依赖部署方在运行环境中导出、或由 PAP 注入的 `Runtime environment (deployment-provided)` 段提供的变量：`PAP_VAULT`（vault 根目录，必需）；`OBSIDIAN_BIN`（Obsidian CLI，缺省用 PATH 中的 `obsidian`）；`PAP_VAULT_SYNC_PYTHON` 与 `PAP_VAULT_SYNC_VERIFY_SCRIPT`（同步校验脚本及其解释器，可选）。若变量仅由注入段提供，先按该段的值在会话 shell 中导出。两处都没有 `PAP_VAULT` 时按「失败处理」报告，不要猜测其他路径。

### 归档文件

- 路径：`${PAP_VAULT:?未配置}/2Area/41 新闻及事件/AI Compiler/AI编译器简报-YYYY-MM-DD.md`（`PAP_VAULT` 为部署方设置的 Obsidian vault 根目录；`YYYY-MM-DD` 为简报日期，Asia/Shanghai；vault 内子路径按部署自己的目录结构调整）。
- 同日已存在则覆盖更新（幂等），不得新建 `-2`、` (1)` 之类副本。
- frontmatter 固定为下式；`model` 填本次实际运行模型（取自运行时上下文或 `agent.yaml` 的 `spec.model`），不得改写模型：

```text
---
type: note
area: world-historian
kind: briefing-archive
source: compiler-hpc-brief (PAP scheduled job, agent=compiler-news, runner=OpenClaw Gateway, model=<本次实际模型>)
date: YYYY-MM-DD
archived: YYYY-MM-DD
---
```

- 正文：一级标题 `# AI 编译器与高性能计算软件栈简报｜YYYY-MM-DD`，随后逐条列出简报条目，格式与推送完全一致：`- **标题**：描述。来源：[标题｜来源](url)`。不得裁剪、改写或省略任何条目；不写固定结尾行，不加「关联」等额外小节。

### 统一归档与目录更新

归档必须使用本 skill 随附的 `scripts/archive.py`，不要再直接写日期笔记后跳过目录。将完整简报（标题、全部条目、固定结尾）原样存入一个 UTF-8 临时文件，调用：

```bash
python3 "${PAP_ROOT:?未配置}/agents/compiler-news/profile/skills/compiler-hpc-brief/scripts/archive.py" archive \
  --vault "${PAP_VAULT:?未配置}" \
  --date "YYYY-MM-DD" \
  --body-file "<完整简报正文临时文件>" \
  --model "<本次实际模型>"
```

将日期、临时文件路径和模型占位符替换为本次实际值。若从已安装的 OpenClaw skill 执行且没有 `PAP_ROOT`，使用本 `SKILL.md` 同目录下 `scripts/archive.py` 的实际路径；不得猜测 checkout 路径。自定义 vault 子目录时传入 `--archive-dir "<vault 内相对目录>"`，归档和目录命令保持一致。

脚本统一渲染 frontmatter 和一级标题，只移除固定结尾，不改写简报条目。成功归档后，同目录的 `AI编译器简报目录.md` 自动增加本期 `[[AI编译器简报-YYYY-MM-DD|YYYY-MM-DD]]` 入口，并补齐已存在的历史简报。日期升序，同日更新不重复增加；重复执行且内容不变时不写文件。目录自动区块之外的手工内容保留。只有命令成功退出，且输出同时包含本期笔记和目录路径，才算归档完成；失败时按下文「失败处理」报告，不能仅凭日期笔记存在判成功。

补建或修复目录时运行以下命令；它不改写任何简报正文：

```bash
python3 "${PAP_ROOT:?未配置}/agents/compiler-news/profile/skills/compiler-hpc-brief/scripts/archive.py" index \
  --vault "${PAP_VAULT:?未配置}"
```

### 同步 SOP（以 vault 根 AGENTS.md 为准，按顺序执行）

以下命令都在 vault 根目录 `${PAP_VAULT:?未配置}` 下执行。

1. 先同步拉取远端最新，等待约 20–25 秒（`OBSIDIAN_BIN` 未设置时用 PATH 中的 `obsidian`；从 cron/服务运行时确认 `HOME` 指向桌面用户的主目录，否则 Obsidian CLI 找不到配置）：

   ```bash
   "${OBSIDIAN_BIN:-obsidian}" command id=remotely-save:start-sync
   ```

2. 调用上述统一归档命令，然后显式暂存本期归档文件和目录，禁止 `git add .`：

   ```bash
   git add -- "2Area/41 新闻及事件/AI Compiler/AI编译器简报-YYYY-MM-DD.md" \
     "2Area/41 新闻及事件/AI Compiler/AI编译器简报目录.md"
   ```

3. 审阅暂存内容：`git diff --cached --stat` 与 `git diff --cached --check`（`--check` 应无输出）。
4. 提交，一次提交只含这一期简报及对应目录更新，不带入工作区其他无关改动：

   ```bash
   git commit -m "docs(41 新闻及事件): 归档 AI 编译器与高性能计算软件栈简报 YYYY-MM-DD"
   ```

5. 推送：`git push origin main`。
6. 再同步一次，把提交产物推到已配置的远端对象存储：

   ```bash
   "${OBSIDIAN_BIN:-obsidian}" command id=remotely-save:start-sync
   ```

7. 校验同步（用装有对象存储 SDK 的解释器；这不是模型网关）。部署方需提供校验脚本路径与其解释器，未提供时跳过本步：

   ```bash
   "${PAP_VAULT_SYNC_PYTHON:-python3}" \
     "${PAP_VAULT_SYNC_VERIFY_SCRIPT:?未配置}/verify_sync_diff.py"
   ```

   本期文件或目录出现在「本地有但远端缺失」即未同步成功；按部署方的对象存储同步 skill 处理（有直传兜底则直传，否则报告用户）。

### 失败处理

归档或同步任一步失败都不得静默：在推送正文末尾追加一行简短说明（如 `归档失败：<原因>`），简报本体照常推送。
