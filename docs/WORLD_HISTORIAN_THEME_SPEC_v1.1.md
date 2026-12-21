# Chronicle 新栏目规格说明书：「脉络 / 长期议题」（Theme / Dossier）

- **状态**：Draft v1.1（2026-12-20 用户部分拍板：命名「脉络」/`theme` 定案；vault 目录定为 `2Area/42 社会观察脉络`，与 41 并列；首个试点选题已点名，见 9.2；其余决策点待拍板）
- **起草日期**：2026-12-20
- **目标系统**：Chronicle（PAP / `world-historian`）
- **关联简报**：`/home/xingzeng/.openclaw/workspace-feishu4/specs/theme-column-brief.md`
- **事实标注约定**：本文严格区分 **[现有事实]**（经只读勘查核实的代码/文档状态，附路径）、**[设计提案]**（本规格建议的新增或扩展方案）与 **[待核实/猜测]**（未读文件但在实施前需确认的细节）。

---

## 1. 定位与命名

### 1.1 命名选择：中文「脉络」+ 英文标识符 `theme`（主键前缀 `thm_`）

**[设计提案]** 在候选命名（议题 / 脉络 / 母题 / 案卷；`theme` / `dossier`）中，推荐组合为**中文栏目名「脉络」**（日常也可通称「长期议题」）、**代码与数据库标识符 `theme`（复数 `themes`，稳定 ID 前缀 `thm_`）**：

| 候选 | 评估结论 | 取舍理由 |
| :--- | :--- | :--- |
| **脉络**（推荐中文名） | **首选** | 直接取自用户原话「作为一个**脉络**或一个背后动因，解释很多事情，把不同 Threads 编织成一张网」；兼具**长时段纵深**与**多线编织**意象，与下层「线程（Thread）」形成「单线追踪 → 脉络织网」的直观层级。 |
| 议题 | 次选（可作口语指代） | 偏公共讨论分类，日常容易退化为泛话题标签（Topic/Tag），弱化了「背后动因与因果解释力」的硬门槛。 |
| 案卷 / `dossier` | 备选（见第 9 章决策点） | 强调查记者与报告文学素材袋气质，但中文「案卷」略偏行政/司法档案；本设计将其「案头素材箱 + 写作工作台」内核完整吸收进 `theme` 的笔记结构中。 |
| 母题 | 不采用 | 偏文艺批评与隐喻复现，容易诱导词汇/意象层面的松散联想，违背严格证据锚点纪律。 |
| **`theme` / `thm_`**（推荐英文名） | **首选** | **[现有事实]** `runtime/db.py`（L154–157、L333–748）全库采用 3 字母稳定哈希前缀（`src_` / `thr_` / `evt_` / `clm_` / `qte_` / `qst_` / `qry_` / `rel_` / `int_` / `plk_` / `can_` / `rpt_`）；`theme` → `thm_` 与既有命名规范零摩擦对齐。 |

### 1.2 一句话定位

**[设计提案]** **「脉络（`theme`）」是架设在 Chronicle 新闻线程（Thread）之上的、以一年为尺度的「报告文学式研究与写作工作台」**——它围绕一个具有跨事件解释力的深层问题或背后动因，通过「有意定向追问 + 无意偶遇吸收」持续汇聚多条新闻 Thread 与非新闻一手素材（剪藏、实地见闻、面对面交谈、访谈、数据、旧文重读），将孤立事件编织成带证据锚点的因果解释网络，并在水到渠成时结题为一篇立足证据、观点犀利的人类可读深度长文。

### 1.3 与 Thread 的核心对照

| 维度 | 现有栏目：新闻线程（`Thread` / `thr_`） **[现有事实]** | 新栏目：长期脉络（`Theme` / `thm_`） **[设计提案]** |
| :--- | :--- | :--- |
| **追踪对象** | 单一具体新闻事件及其直接后续、余波、涟漪（主线单一） | 跨事件的问题、结构性张力或背后动因（把多条 Thread 与一手见闻织成网的解释层） |
| **核心隐喻** | **新闻脉冲追踪器**（紧盯一条新闻线有没有新进展） | **一年期报告文学写作项目**（素材箱 + 提纲假设 + 采访待问单 + 成文草稿台） |
| **素材来源** | 以公开新闻报道、官方通报、媒体源（`sources`/`events`/`claims`）为主 | **全源一等公民**：多条活跃/已关闭 Thread + 用户剪藏、实地观察、面对面交谈、访谈记录、数据集、旧文重读 |
| **收集方式** | 周期性轮值主动检索（`watch_queries` 5–7 条） | **双轨并行**：「有意」定向检索/追问 + 「无意」日常阅读或对话中偶遇即收（低摩擦随手入箱） |
| **时间跨度** | 周至双月尺度（随新闻热度衰减） | **月、季至年尺度**（默认按 6–18 个月的慢周期持有与沉淀） |
| **更新驱动** | 外部新闻发生频率驱动（`last_event_ingested_at` / `quiet_count`） | **认知与解释生长驱动**（新成员线接入、关键一手素材入箱、出现反例/新张力、动因假设修正） |
| **生命周期** | 3/7/14 天无新事件逐档降级；**60 天无新事件自动关闭**（向用户见光） | **不设无新闻倒计时**；按「活跃积累 → 休眠持有 → 结题成文 / 归档 / 证伪关闭」演进 |
| **准入与保留判据** | 事件真实、有后续追踪价值、主线清晰 | **硬解释力门槛**：动因假设必须能用具体证据解释 **≥2 条表面不相关**的线索/材料，拒绝泛话题归类 |
| **阶段与终态产出** | 过程态为单线时间线与 `current_state`；终态为 `closed_threads/` 收尾总结 | 过程态为**持续生长的素材箱与解释网络笔记**（及低频脉络综述）；成熟终态可产出**报告文学/深度评论长文** |
| **沉默条件** | 当轮检索无新事实增量则不打扰；日/周报无 delta 则 `NO_REPLY` | 经 PAP gate 投递；无新解释边、无假设修正、无反例冲击、无成文节点时**严格 `NO_REPLY` / `[SILENT]`**（纯素材静默入箱不触发主动推送） |

### 1.4 根本差异：「无新闻也持有」vs「60 天无事件关闭」

**[现有事实]** 在 `runtime/db.py`（L350–370、L501–506）与 `news-follow` 机制中，Thread 的生命线绑定在新闻入库时钟 `last_event_ingested_at` 与静默计数 `quiet_count` 上：连续 3/7/14 天无新事件即降级轮值优先级，满 60 天无新事件即判定该新闻涟漪平息并关闭。这套机制对「单一新闻追踪」是必要的防膨胀阀门。

**[设计提案]** 但对于「脉络（`theme`）」，**新闻沉寂不等于问题消失，反而常常是结构性动因在水下潜行、等待写作者做田野积累的阶段**：
1. **潜伏与跨界显现特征**：深层动因很少在同一个新闻标题下连续 60 天天天见报；它往往以「A 行业某起风波（Thread 1，已关闭）→ 三个月无新闻 → 用户一次面对面交谈听到一线实情（一手素材）→ 半年后 B 地区另一桩看似无关的争议（Thread 2，新开）」的方式跨时空浮现。如果套用 60 天无新闻关闭，脉络在第二块拼图出现前就已经死了。
2. **报告文学的慢工逻辑**：写作者立下一个一年期报告文学选题后，哪怕连续两个月没有任何相关热搜，只要手头的待问清单还没问完、核心假设还没被回答或推翻，这个素材箱就应当稳稳摆在案头。积累与等待本身就是研究的一部分。
3. **关闭判据的根本置换**：脉络的生死只问**认知状态**（这套解释框架是否还在生长？核心问题是否已水落石出并写成文章，或被反例彻底证伪？），绝不问**媒体热度**。

---

## 2. 概念模型

### 2.1 核心构成：报告文学工作台的五大构件

**[设计提案]** 一个脉络（`theme`）不是装链接的收藏夹，而是一座围绕「深层动因」运转的**一年期报告文学工作台**。它在概念上由五个相互咬合的构件组成：

```
                     ┌──────────────────────────────────────────┐
                     │  1. 核心问题与动因假设 (Thesis & Outline) │
                     │     可检验/可修正/可证伪的机制陈述 + 提纲 │
                     └────────────────────┬─────────────────────┘
                                          │ 统摄 / 被修正
        ┌─────────────────────────────────┼─────────────────────────────────┐
        ▼                                 ▼                                 ▼
┌───────────────────┐           ┌───────────────────┐             ┌───────────────────┐
│ 2. 解释网络       │           │ 3. 子问题与采访单 │             │ 4. 未决张力与反例 │
│ 节点: Thread/Event│◄─────────►│ • 二阶子问题分支  │◄───────────►│ • 解释不了的异常  │
│   Claim/一手Quote │ 生长新追问 │ • 检索核实问题    │ 暴露假设边界 │ • 反面证据锚点    │
│ 边: 因果/结构/动因│           │ • 线下访谈/交谈单 │             │ • 竞争性替代解释  │
└─────────▲─────────┘           └───────────────────┘             └─────────▲─────────┘
          │ 提炼升格                                                        │ 冲击/校准
          └───────────────────────┬───────────────┬─────────────────────────┘
                                  │               │
                     ┌────────────┴───────────────┴─────────────┐
                     │ 5. 素材箱与成文草稿台 (Raw Box & Drafts) │
                     │ • 有意搜集 + 无意偶遇（剪藏/见闻/访谈/旧文）│
                     │ • 过程态卡片库 → 成熟期报告文学长文草稿  │
                     └──────────────────────────────────────────┘
```

#### （1）核心问题与动因假设（Core Question & Thesis）
- **核心问题（Core Question）**：写作者真正想搞明白的那个长周期追问（如：「为什么某项看似降本增效的技术普及，在一线却同时引发了中层管理膨胀与外包零工化？」）。
- **动因假设（Working Thesis）**：当前对背后机制的最佳解释陈述，兼具报告文学的**立意主线与演进提纲**功能。
- **反标签纪律**：动因假设**必须是带主谓宾机制判断的完整命题**，严禁退化为名词短语（如「半导体行业观察」「AI 商业化」）。假设自带版本号（`thesis_revision`），允许在一年积累期内经历「初立假说 → 被一手访谈修正 → 收敛定型」的演进，并保留演进轨迹。

#### （2）解释网络（Explanatory Network）
- **异构一等节点（Nodes）**：
  - `thread`：活跃跟进中的新闻线程，**以及已按 60 天规则关闭（`closed`）的历史新闻线程**（单条新闻结束了，但它在长脉络网中仍是关键历史桩点）；
  - `event` / `claim`：某条 Thread 内部的具体事件或关键断言，或尚未单独立线的独立事实记录；
  - `quote` / `source`（**非新闻外部与一手素材**）：用户日常阅读剪藏、实地观察笔记、面对面交谈纪要、访谈逐字摘录、统计报表切片、旧文重读批注——在网络中与公开新闻享有完全平等的一等证据地位（衔接个人经历时亦可关联 **[现有事实]** `runtime/db.py` L700–723 的 `personal_links`）。
- **带类型的关系边（Typed Edges）**：
  - `causal`（因果传导）：A 的发生直接促成、阻塞、加速或放大了 B；
  - `structural`（共同结构约束）：A 与 B 看似分处不同领域，实则受同一制度规则、财政/成本约束或物理瓶颈支配；
  - `driver`（背后动因显影）：深层动因假设在具体节点 A 上的机制投射（说明该动因如何具体作用于 A）；
  - `analogy`（受控机制类比）：跨行业或跨时期的同构博弈结构（仅作启发与参照，严禁当成直接因果证据）；
  - `counterexample`（反例/边界摩擦）：某节点事实与当前动因假设预测相反，用于划定解释边界。
- **每条边的四项强制属性**：
  1. **证据锚点（Evidence Anchors）**：必须绑定具体 Chronicle 实体 ID（`evt_*` / `clm_*` / `qte_*` / `src_*`）及原始 URL 或一手笔记标识；
  2. **置信度（Confidence ∈ `[0, 1]`）**：衡量「这条解释/关联被现有证据支撑的强度」（沿用 **[现有事实]** `profile/skills/news-thread-relations/SKILL.md` L31 纪律：置信度评判关联本身，不等于背书原始传闻已获证实）；
  3. **认识论标签（Epistemic Tag）**：显式标注 `fact`（有直接交互/引用/共同记录证实的事实关联）、`inference`（多点证据支撑的机制推断）、`analogy`（结构类比）、`speculation`（早期猜测——仅允许停留在素材箱备忘或 `candidate` 待验态，不得充当正式网络骨干）；
  4. **推断边界（Inference Boundary）**：凡非 `fact` 的边，必须写明「现有证据最多推到哪一步、尚不能推出什么结论」。

#### （3）子问题分支与采访/待问清单（Sub-questions & Fieldwork Prompts）
- 支撑脉络的**延展性**：随着素材增多，主问题裂变出具有层次关系的子问题树（`parent_id` 支持两级分支）。
- 适配**报告文学实地采写工作流**，把待问项显式分为三类：
  - `desk_research`（案头/检索追问：可通过公开财报、政策文本、历史报道核实）；
  - `field_interview`（**采访/交谈追问**：公开报道里找不到、留待用户下次遇到业内人士面对面交谈、实地探访或私下请教时抛出的问题）；
  - `prediction_check`（可观测推论检验：「如果我的动因假设对，未来半年在 X 处应该能看到 Y 迹象」——用未来事实检验当下逻辑）。

#### （4）未决张力与反证据（Unresolved Tensions & Counter-evidence）
- 专设「反例与竞争性解释席位」：任何与当前 `thesis` 冲突的可信新闻、或是「媒体宏大叙事说 A，但用户面对面聊到的一线从业者却说 B」的温差，都不得被过滤抹平，必须作为**未决张力**高亮挂载。
- 在最终成文时，这些张力恰恰是报告文学避免沦为先验命题图解、展现现实褶皱与犀利批判力的核心支点。

#### （5）素材箱与成文草稿台（Raw Inbox & Manuscript Stage）
- **素材箱（Raw Box）**：承接「无意偶遇」的低摩擦缓冲区。日常随手丢入的一段话、一条剪藏、一次聊天印象，允许先只挂在脉络素材箱中（状态 `inbox`），不必在录入瞬间强行编织进正式因果网，待重访时再鉴别提炼。
- **成文草稿台（Manuscript Stage）**：当解释网络骨架合拢、关键追问获答、张力边界清晰时，承接从「提纲 → 报告文学/深度评论草稿 → 定稿」的写作产出。

### 2.2 硬准入与保留标准：「跨线解释力准则」

**[设计提案]** 为防止新栏目退化为无所不包的「万能话题垃圾桶」，立项与每次周期重访均执行**解释力硬门槛**：

> **跨线解释力准则（≥2 异质节点法则）**：一个正式活跃的脉络（`active`），其动因假设必须能够通过具体机制（`causal` / `structural` / `driver`）把 **至少 2 条表面上不直接隶属同一事件** 的线索（例如两条独立的新闻 Thread，或一条新闻 Thread + 一份独立的一手访谈/异地观察素材）编织起来，并给出非同义反复的解释。

- **反面判例（拒绝立项或退回素材碎片）**：
  - 仅靠**词汇共现/同一实体**聚拢（如「某公司的所有动态」「2027 年所有芯片新闻」）→ 这是 `entities` 表（**[现有事实]** `runtime/db.py` L23–27 已含 `company` / `concept` 等 `ENTITY_KINDS`）已覆盖的实体索引，不是脉络；
  - 仅追踪**单一事件后续**（无论多重要、持续多久）→ 只要主线单一，仍归属 `Thread`（必要时由用户豁免 60 天关闭或重开），不升格为脉络；
  - 处于萌芽期、暂时只有 1 条线索 + 用户直觉假设 → 允许以 **`seed`（萌芽/立项观察态）** 暂存建箱接纳偶遇素材，但必须在后续重访中长出第 2 条异质证据支点方可转正为 `active` 解释网络。

---

## 3. 数据模型与写入路径

### 3.1 既有表复用评估（先复用、后最小新增）

基于对 `runtime/db.py` 与 `runtime/daily_thread_relations.py` 的只读勘查，现有 Chronicle 数据库已具备极强的多态关联与非新闻原文承载能力。逐表复用决策如下：

| 既有表 **[现有事实]** | 勘查核实的关键特征（`runtime/db.py`） | 在「脉络」栏目中的复用定位 **[设计提案]** | 是否需改表结构 |
| :--- | :--- | :--- | :--- |
| **`relations`** | L655–678：列含 `(id, src_type, src_id, dst_type, dst_id, relation_type, confidence, evidence_json, status)`；Python 层对 `src_type`/`dst_type` **无硬编码枚举限制**，现网已混存 `event↔event` 与 `thread↔thread`；`status` 已支持 `active`/`candidate`/`rejected`。 | **直接复用为「节点间解释边」唯一事实源**：脉络内 `thread↔thread`、`event↔event`、`quote↔event` 乃至跨脉络 `theme↔theme` 的因果/结构/类比边全部继续写 `relations`，实现单点入库、Thread 与 Theme 双端同步可见。 | **否**（仅在 `db.py` 增加 `theme` 端点触发 `touched_themes`） |
| **`interpretations`** | L679–699：`earlier_event_id` + `later_event_id` + `statement` + `confidence` + `evidence_json`。 | **直接复用**：承载脉络长周期中「新近事件/访谈改读数月前旧事件」的纵向后见解释。 | **否** |
| **`sources` + `quotes`** | L301–322、L564–620：`quotes` 仅校验 `event_ref` **或** `source_ref` 至少其一（L573），**不强制依赖 `thread` 或 `event`**；原生支持 `quote_format`（`text`/`markdown`）及 `slug`+`summary` 投影至 `原文素材/`。 | **直接复用为「非新闻一手素材」标准入库通道**：用户剪藏、实地观察、面对面交谈、访谈逐字稿、旧文重读均作 `source`（`source_kind` 设为 `clipping`/`field_note`/`interview`/`conversation`/`dataset`/`retrospective`）+ `quote` 入库。 | **否** |
| **`discovery_candidates`** | L725–741：`candidate_type` + `title` + `relation_score` + `payload_json` + `status`。 | **直接复用为「新脉络提案队列」**：Agent 拟议新脉络时写 `candidate_type='theme_proposal'`，待用户拍板后升格入 `themes`。 | **否** |
| **`personal_links`** | L16–20、L700–723：支持 `experienced`/`worked_on`/`discussed`/`read_about`/`social_context` 等 11 类个人连接。 | **直接复用**：将用户亲历、线下交谈背景与具体世界事件锚定。 | **否** |
| **`entities`** | L23–28：`ENTITY_KINDS` 含 `concept`/`company`/`government` 等 13 类。 | **复用做主体/概念索引**，但**不够替代 `themes` 主表**（`entities` 仅是名词词条，无核心问题、动因假设演进、重访周期与草稿工作台）。 | **否** |
| **`open_questions` / `watch_queries`** | L622–653：强校验 `thread_ref` 必填，且被 `daily_thread_relations.py`（L37）直接 `SELECT thread_id` 聚合。 | **不混用**（若放宽 `thread_id` 可空会破坏既有查询非空不变量，且缺少子问题层级 `parent_id` 与线下采访分类）。改为新增独立 `theme_questions`。 | **不动原表** |
| **`thread_relations`** | L406–436：仅限 `thread_id_a ↔ thread_id_b` 的无向简单注解，无置信度与结构化证据。 | **不动**，仅作 Thread 间轻量人工互链参考。 | **否** |

### 3.2 最小新增表结构草案（Migration `000X_themes.sql`）

**[设计提案]** 仅新增 **4 张职责正交的轻量表**：`themes`（脉络主表与工作台状态）、`theme_links`（素材箱与成员节点在脉络中的角色挂载）、`theme_questions`（子问题分支与采访/核实清单）、`theme_revisits`（长周期重访与假设演进日志，保证追加幂等不丢历史）。

> **职责边界澄清（`theme_links` vs `relations`）**：`relations` 描述两个事实/线程节点之间的**横向机制关系**（如「线程 A 制约线程 B」）；`theme_links` 描述某个节点（Thread / Event / Claim / 一手 Quote）**归属于哪个脉络工作台、处于什么加工阶段（如刚随手丢进 `inbox` 素材箱，还是已确认为 `core_evidence` 或 `counterexample`）以及它如何支撑/挑战该脉络的动因假设**。两者配合，无需重复造边表。

```sql
-- 1. 脉络主表（一年期报告文学项目工作台）
CREATE TABLE themes (
    id                    TEXT PRIMARY KEY,           -- 稳定 ID: thm_<sha256[:20]>（推荐基于 slug 生成，允许标题润色不换 ID）
    slug                  TEXT NOT NULL UNIQUE,       -- 文件名与引用友好标识，如 'compute-capex-to-inference-squeeze'
    title                 TEXT NOT NULL,              -- 中文标题，如 '算力资本开支向推理兑现的结构挤压'
    core_question         TEXT NOT NULL,              -- 核心追问（长周期研究问题）
    thesis                TEXT NOT NULL,              -- 当前动因假设（完整机制命题，禁止仅填名词标签）
    thesis_provenance     TEXT NOT NULL DEFAULT 'manual'
                          CHECK (thesis_provenance IN ('manual', 'historian_generated')),
    thesis_revision       INTEGER NOT NULL DEFAULT 1, -- 假设演进版本号（模仿 thread_current_states.revision 范式）
    status                TEXT NOT NULL DEFAULT 'seed'
                          CHECK (status IN ('seed', 'active', 'dormant', 'published', 'archived', 'falsified')),
    horizon_months        INTEGER NOT NULL DEFAULT 12,-- 预期研究/积累跨度（月），默认 12 个月（一年期）
    revisit_interval_days INTEGER NOT NULL DEFAULT 30,-- 定期重访间隔（天），active 默认 30，dormant 默认 90
    outline_md            TEXT,                       -- 报告文学写作提纲 / 结构草图（Markdown）
    manuscript_path       TEXT,                       -- 成文草稿或定稿在 vault 中的相对路径（结题时填充）
    seed_source           TEXT NOT NULL DEFAULT 'user_named'
                          CHECK (seed_source IN ('user_named', 'agent_proposed')),
    last_revisited_at     TEXT,                       -- 最近一次实质重访时间（ISO-8601）
    next_revisit_at       TEXT,                       -- 下次计划重访时间（仅驱动重访任务，绝不触发自动降级/关闭）
    created_at            TEXT NOT NULL,
    updated_at            TEXT NOT NULL
);

-- 2. 脉络成员与素材箱挂载表（连接异构节点与工作台角色）
CREATE TABLE theme_links (
    id              TEXT PRIMARY KEY,                 -- thl_<sha256(theme_id, item_type, item_id)[:20]>
    theme_id        TEXT NOT NULL REFERENCES themes(id) ON DELETE CASCADE,
    item_type       TEXT NOT NULL
                    CHECK (item_type IN ('thread', 'event', 'claim', 'quote', 'source', 'interpretation', 'entity', 'theme')),
    item_id         TEXT NOT NULL,                    -- 指向对应表的真实 ID（运行时由 store_bundle 校验存在性）
    role            TEXT NOT NULL DEFAULT 'inbox'
                    CHECK (role IN (
                        'inbox',          -- 随手丢入素材箱（待重访鉴别，低摩擦入口）
                        'core_evidence',  -- 支撑动因假设的骨干证据/核心成员线
                        'supporting',     -- 辅助印证或侧面肌理素材（如人物细节、现场白描）
                        'counterexample', -- 反例（事实走向与动因假设相悖）
                        'tension',        -- 未决张力 / 竞争性解释材料
                        'background',     -- 历史纵深背景 / 旧文重读参照
                        'sub_theme'       -- 裂变出的子脉络或相邻桥接脉络（配合 item_type='theme'）
                    )),
    added_via       TEXT NOT NULL DEFAULT 'intentional'
                    CHECK (added_via IN ('intentional', 'serendipity', 'nightly_weave', 'reflect')),
    epistemic_tag   TEXT NOT NULL DEFAULT 'inference'
                    CHECK (epistemic_tag IN ('fact', 'inference', 'analogy', 'speculation')),
    confidence      REAL NOT NULL DEFAULT 0.5 CHECK (confidence >= 0.0 AND confidence <= 1.0),
    mechanism_note  TEXT,                             -- 该节点在脉络中的解释说明与推断边界（role='inbox' 时允许仅写一句随手批注）
    status          TEXT NOT NULL DEFAULT 'active'
                    CHECK (status IN ('active', 'candidate', 'dismissed')),
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    UNIQUE (theme_id, item_type, item_id)
);
CREATE INDEX idx_theme_links_theme ON theme_links(theme_id, status, role);
CREATE INDEX idx_theme_links_item  ON theme_links(item_type, item_id);

-- 3. 子问题树与采访/待问清单表
CREATE TABLE theme_questions (
    id               TEXT PRIMARY KEY,                -- thq_<sha256(theme_id, question)[:20]>
    theme_id         TEXT NOT NULL REFERENCES themes(id) ON DELETE CASCADE,
    parent_id        TEXT REFERENCES theme_questions(id), -- 支持子问题分支生长
    question         TEXT NOT NULL,
    question_kind    TEXT NOT NULL DEFAULT 'sub_question'
                     CHECK (question_kind IN (
                         'sub_question',     -- 理论/机制拆解子问题
                         'desk_research',    -- 案头可检索核实的待查项（可选触发低频定向检索）
                         'field_interview',  -- 线下采访 / 面对面交谈待问项（不喂给搜索引擎，留给真人交谈）
                         'prediction_check'  -- 可观测推论检验（未来观察哨）
                     )),
    priority         TEXT NOT NULL DEFAULT 'normal' CHECK (priority IN ('high', 'normal', 'low')),
    status           TEXT NOT NULL DEFAULT 'open'
                     CHECK (status IN ('open', 'answered', 'partially_answered', 'superseded', 'parked')),
    resolution_note  TEXT,                            -- 阶段性回答或实地交谈收获摘要
    answer_item_type TEXT,                            -- 回答锚点类型（event / quote / claim）
    answer_item_id   TEXT,                            -- 回答锚点 ID
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);
CREATE INDEX idx_theme_questions_theme ON theme_questions(theme_id, status, question_kind);

-- 4. 历次重访与动因假设演进记录表（只增幂等，保留一年期思想演进史）
CREATE TABLE theme_revisits (
    id                 TEXT PRIMARY KEY,              -- thrv_<sha256(theme_id, revisit_kind, created_window_or_rev)[:20]>
    theme_id           TEXT NOT NULL REFERENCES themes(id) ON DELETE CASCADE,
    revisit_kind       TEXT NOT NULL
                       CHECK (revisit_kind IN ('scheduled', 'triggered', 'thesis_update', 'manuscript_milestone')),
    thesis_revision    INTEGER NOT NULL,              -- 对应本次重访后的 thesis_revision
    previous_thesis    TEXT,                          -- 若本次修正了动因假设，保留修改前文本以便对照
    summary            TEXT NOT NULL,                 -- 本次重访发现了什么新编织、消化了哪些素材箱条目、留下了什么新张力
    evidence_json      TEXT NOT NULL DEFAULT '[]',    -- 本次重访依据的节点/边 ID 列表
    delta_significance REAL NOT NULL DEFAULT 0.3 CHECK (delta_significance >= 0.0 AND delta_significance <= 1.0),
    created_at         TEXT NOT NULL
);
CREATE INDEX idx_theme_revisits_theme ON theme_revisits(theme_id, created_at);
```

### 3.3 唯一写入路径：`cli.py store-bundle` 顶层键扩展草案

**[设计提案]** 严格遵守「**唯一写入路径是 `cli.py store-bundle`，禁止直接 SQL 写库**」铁律（**[现有事实]** `runtime/db.py` L298–763 在单个 `BEGIN IMMEDIATE` 事务中原子落库并返回受影响对象，再由 `cli.py` 同步 Obsidian 投影）。扩展以下 4 个顶层可选数组键（支持同包 `ref` 前向引用，例如同一次 bundle 先入库一条面谈 `source` + `quote`，立刻在 `theme_links` 中引用其 `ref` 丢入脉络素材箱）：

```json
{
  "sources": [
    {
      "ref": "s_chat_01",
      "canonical_url": "chronicle://field/2026-12-20/shenzhen-factory-owner-dinner",
      "title": "与深圳宝安某精密模具厂负责人的晚间交谈记录",
      "publisher": "用户一手田野记录",
      "source_kind": "conversation",
      "published_at": "2026-12-20T21:30:00+08:00"
    }
  ],
  "quotes": [
    {
      "ref": "q_chat_01",
      "source_ref": "s_chat_01",
      "speaker": "宝安某模具厂负责人陈总（化名）",
      "title": "设备更新补贴与东南亚分厂接单倒挂实情",
      "slug": "2026-12-20-baoan-mold-factory-conversation",
      "summary": "一线订单并未消失，但国内母厂只留打样与高难修模，走量订单利润已被账期与合规成本吃穿。",
      "quote_format": "markdown",
      "quote_text": "（逐字或详实交谈笔录全文，自动渲染至 原文素材/ 目录……）"
    }
  ],
  "themes": [
    {
      "ref": "t_mfg",
      "slug": "coastal-manufacturing-sample-vs-volume-split",
      "title": "沿海制造业「母厂研发打样化、量产离岸化」的微观裂变",
      "core_question": "当统计面上的工业投资仍在增长，沿海中小制造企业内部的利润池、用工结构与接单逻辑正在发生怎样的真实重组？",
      "thesis": "账期拉长与海外关税规避正在迫使珠三角/长三角腰部制造企业拆分为『境内极小编制高技工打样母厂 + 境外低毛利组装节点』，这同时解释了工业设备投资坚挺与普通技工招聘体感降温的背离。",
      "thesis_provenance": "manual",
      "status": "active",
      "horizon_months": 12,
      "revisit_interval_days": 30,
      "outline_md": "一、车间里的悖论：新买的五轴机床与空了一半的宿舍\n二、两本账：打样费与走量单\n三、未解之问：技工断代在五年后如何反噬母厂？"
    }
  ],
  "theme_links": [
    {
      "theme_ref": "t_mfg",
      "item_type": "quote",
      "item_ref": "q_chat_01",
      "role": "inbox",
      "added_via": "serendipity",
      "epistemic_tag": "fact",
      "confidence": 0.85,
      "mechanism_note": "晚饭偶遇交谈所得一手微观证据；待月底重访时与海关机电出口 Thread 对照后升格为 core_evidence。"
    },
    {
      "theme_ref": "t_mfg",
      "item_type": "thread",
      "item_ref": "thr_8f3a1c2d9e0b4a7c6d5e",
      "role": "core_evidence",
      "added_via": "intentional",
      "epistemic_tag": "inference",
      "confidence": 0.75,
      "mechanism_note": "公开宏观设备出口激增线；推断边界：仅凭海关中间品出口尚不能区分自建海外仓与真实代工转移比例。"
    }
  ],
  "theme_questions": [
    {
      "theme_ref": "t_mfg",
      "question": "母厂只留 15 名老师傅做打样后，学徒培养链条断裂是否已经导致高难模具交付周期拉长？",
      "question_kind": "field_interview",
      "priority": "high"
    }
  ],
  "theme_revisits": [
    {
      "theme_ref": "t_mfg",
      "revisit_kind": "scheduled",
      "thesis_revision": 1,
      "summary": "立项建箱，接入 2 条制造业外迁与设备补贴 Thread 及 1 份深圳面谈一手记录。",
      "evidence": ["thr_8f3a1c2d9e0b4a7c6d5e", "q_chat_01"],
      "delta_significance": 0.6
    }
  ]
}
```

**`store_bundle` 校验与携带规则（对齐 `db.py` 现有 carry-through 纪律）**：
1. **状态携带不意外重置**：沿用 **[现有事实]** `runtime/db.py` L336–354 对 `threads` 的保护模式——当 bundle 部分更新已有 `theme` 而省略 `status`、`thesis_revision`、`outline_md`、`manuscript_path`、`revisit_interval_days` 时，保留库内现值而非回退默认值；若 `thesis` 文本发生实质变更且未显式传入 `thesis_revision`，自动 `+1`。
2. **多态目标存在性校验**：`theme_links` 写入时，根据 `item_type` 在事务内执行 `SELECT 1 FROM <target_table> WHERE id = ?` 强校验（彻底杜绝悬空幽灵引用）。
3. **跨层重渲染联动**：`store_bundle()` 返回字典扩充为 `{"refs": refs, "counts": counts, "touched_threads": sorted(touched), "touched_themes": sorted(touched_themes)}`；当某条 `relations` 的两端同时属于某一 `theme`、或某成员 Thread 状态发生 `active → closed` 切换时，一并将所属 `theme_id` 纳入 `touched_themes` 刷新脉络笔记。

### 3.4 与现有 Thread 生命周期字段的硬隔离

**[设计提案]** 架构上通过**物理分表 + 查询域隔离**确保脉络完全免疫 Thread 的「3/7/14 天降级、60 天静默关闭」机制：

1. **物理列隔离**：`themes` 表**不设** `quiet_count`、`last_event_ingested_at`、`last_checked_at`、`next_check_at` 与 `high/normal/low/background` 轮值档位列；其 `next_revisit_at` 仅供月/季度重访任务筛选「到期该拿出来翻一翻素材箱的脉络」，即使逾期未重访或连续 180 天零新闻，也**绝不触发任何自动状态降级或关闭**。
2. **成员 Thread 独立生死、脉络持久保留**：
   - 脉络挂接了一条 `active` Thread 后，**不干预**该 Thread 自身的 3/7/14/60 天生命周期（单一新闻确实没后续了，就该正常在 60 天后关闭归入 `closed_threads/`，避免浪费 `news-follow` 每日联网检索配额）；
   - 反过来，成员 Thread 变为 `closed` 时，`theme_links` 中的关联**保持 `active` 不脱钩**，在脉络笔记中自动渲染为「`[已结案线程]` [[closed_threads/...|标题]]」，成为报告文学长卷里一块已经尘埃落定的历史基石。

---

## 4. 生命周期

### 4.1 立项创建：双通道准入与用户拍板制

**[设计提案]** 脉络立项严格实行**「用户拥有最终命名与开箱权」**，杜绝 Agent 后台静默批量造脉络稀释注意力：

1. **用户点名立项（`seed_source='user_named'`）**：用户在对话、阅读或线下交谈后直接指定议题/追问。若当场已有 ≥2 条异质线索支撑机制命题，直接以 `active` 入库；若仅有 1 条线索或直觉问题，先以 `seed`（萌芽态）建箱，接纳日常偶遇素材。
2. **Agent 提案立项（`seed_source='agent_proposed'`）**：Agent 在执行 `news-reflect`、审视 `news-thread-relations` 高置信跨线簇、或复盘 `closed_threads/` 历史结案线时，若识别出某深层机制可同时解释 ≥2 条表面独立线索，先写入 **[现有事实]** `discovery_candidates` 表（`candidate_type='theme_proposal'`，`payload_json` 附拟议 `core_question`、`thesis`、初始锚点 ID 与推断边界），经 PAP gate 向用户提案；**用户明确拍板后**才调用 `store-bundle` 正式创建 `themes` 记录，被拒则标 `status='rejected'` 留痕防重复打扰。

### 4.2 状态机：以认知生长与假设检验为唯一判据

**[设计提案]** 对齐 `themes.status` 枚举，生命周期由 **3 个过程态** 与 **3 个终态** 构成，全程**不设无新闻倒计时**，每次跨态跃迁均须写入 `theme_revisits` 并向用户见光：

```
[用户点名 / 提案拍板]
         │
         ▼ (仅1条线索/待孵化)        (满足≥2异质节点解释力准则)
      ┌──────┐ ──────────────────────────► ┌────────┐ ◄────────────┐
      │ seed │                             │ active │ (新证据/反例唤醒) │
      └──┬───┘                             └─┬──┬───┘              │
         │(长期未长出第2支点)                 │  │(解释框架稳定/田野静默期)
         │                                   │  └────────────► ┌─────────┐
         │                                   │                 │ dormant │
         │                                   │  ┌────────────► └────┬────┘
         ▼                                   ▼  │                   │
   ┌──────────┐                        ┌────────┴──┐         ┌──────┴────┐
   │ archived │◄───(问题失焦/主动搁置)───│ published │         │ falsified │
   └──────────┘                        └───────────┘         └───────────┘
    (封存备查)                         (结题长文定稿)         (动因假设被推翻)
```

| 状态 | 类型 | 认知判据（非新闻频率判据） | 默认重访间隔 | 允许的操作 |
| :--- | :--- | :--- | :--- | :--- |
| **`seed`** | 过程态 | 核心追问已立，但正式骨干证据 `<2` 条异质线索，动因假设尚在成型。 | `30` 天 | 吸收 `inbox` 偶遇素材；凑齐 ≥2 异质支点后升格 `active`，若连续 2 次重访仍退化为单线新闻则归并回 Thread 或转 `archived`。 |
| **`active`** | 过程态 | 解释网络持续生长，`theme_questions` 有活跃追问或待采访项，处于一年期主力采写阶段。 | `30` 天（月度） | 全功能开放：日常 `inbox` 收件、夜间关系吸收、月度重访、提纲与 `thesis_revision` 迭代。 |
| **`dormant`** | 过程态 | 动因假设阶段性收敛，近期无新结构性变量，但现实博弈尚未落幕，转入低功耗长期观察。 | `90` 天（季度） | 保持低摩擦 `inbox` 投递通道；暂停月度主动检索，仅按季度重访或被重大事件/反例触发唤醒回 `active`。 |
| **`published`** | **终态** | 核心追问获得扎实机制解答，证据链与张力边界完整，已结题产出报告文学/深度评论长文。 | 不设自动重访 | 锁定 `manuscript_path` 定稿；**结题不等同于物理切断**——后续若出现极具回响的新证据，允许触发式追加「成文后记」或重开二期子脉络。 |
| **`archived`** | **终态** | 外部语境变迁导致原问题失去研究价值，或用户决定永久搁置该选题。 | 不重访 | 移入归档视图，保留全部素材箱与关系边供历史检索，不再参与任何轮值与编织。 |
| **`falsified`** | **终态** | 出现决定性 `counterexample` 证据，证明原 `thesis` 因果方向错误或系伪相关。 | 不重访 | 强制写一条复盘 `theme_revisits` 记录「假设为何失败」后封存——证伪是一等认知成果，不删库销毁。 |

### 4.3 一年期慢积累与「定期 + 触发」双轨重访节奏

**[设计提案]** 围绕 `horizon_months=12` 的报告文学尺度，用「平时静默攒素材、节点集中做编织」替代高频轮询：

1. **年—季—月节奏分工**：
   - **日常（零打扰积累期）**：用户随手丢入剪藏/面谈记录（`added_via='serendipity'`，`role='inbox'`），或夜间任务静默挂入候选边（`status='candidate'`），**只落库更新工作台笔记，不推送消息**；
   - **月度重访（`active` 默认 `revisit_interval_days=30`）**：开箱清点本月 `inbox` 素材与 `candidate` 关系边，鉴别升格为 `core_evidence` / `counterexample` 或剔除（`dismissed`），检查 `desk_research` / `prediction_check` 问题进展，必要时修订 `thesis`（`thesis_revision + 1`）；
   - **季度审视（每 3 个月 / `dormant` 默认 `90` 天）**：审视 `outline_md` 写作提纲完成度，评估是否具备进入成文草稿台条件，或是否应转入 `dormant` / 裂变子脉络。
2. **四类触发式重访（`revisit_kind='triggered'`，无需苦等月底）**：
   - **成员线重大跃迁**：核心成员 Thread 发生高显著度状态转折，或满 60 天转入 `closed` 结案（趁单线收官将其历史定论提炼进脉络）；
   - **强反例冲击**：新入库事件或一手访谈被标为 `role='counterexample'` 且 `confidence ≥ 0.7`，直接威胁现行 `thesis`；
   - **素材箱满溢**：该脉络下未消化的 `role='inbox'` 条目累积达 **≥5 条**；
   - **用户点名追问**：用户主动提问该脉络进展，或现场录入高权重一手田野访谈并要求立刻对表。

### 4.4 结题终态与现有 `closed_threads/` 收尾的衔接与差异

**[现有事实]** Thread 在 60 天无新事件转 `closed` 时，产出的是一份面向**单一新闻始末**的结案摘要（交代事件起因、经过、最终定格状态，归档至 vault `closed_threads/`）。

**[设计提案]** 脉络的 `published` 结题借鉴其「必有收官交付物、必向用户见光」的闭环纪律，但在体量、逻辑结构与文体上完全升维：它不是单线新闻的句号，而是把数条已归入 `closed_threads/` 的历史线程、仍在推进的 `active` 线程与一年间散落在 `原文素材/` 的田野交谈、数据切片熔铸成一篇**立论鲜明、现场感与机制推演兼备的报告文学/深度评论作品**（具体成文流水线见第 6.4 节）。

---

## 5. 编织机制（逻辑性的落地）

### 5.1 从孤立线索识别「背后动因」的三步判别法

**[设计提案]** 为确保「逻辑性」真正落在因果与结构机制上而非同义词归类，Agent（在 `news-reflect` 或脉络重访中）提炼或扩编动因假设时须通过三道筛子：

1. **异质表象检验**：两条线索在表面行业、地域或新闻当事主体上并不重合（若完全重合，仅是同一 Thread 的延续）。
2. **共同约束/传导机制定位**：追问二者是否共享同一底层变量——例如同一笔财政/资本开支约束、同一套监管合规激励扭曲、同一条供应链瓶颈或同一代际人口/用工结构变化。
3. **可证伪推论构造**：将该动因写成完整机制句（`thesis`），并至少推导出一项「若此机制成立，则应能观察到 X；若观察到 ¬X 则假设受损」的检验项，同步落入 `theme_questions`（`question_kind='prediction_check'`）。

### 5.2 边的类型学与硬证据纪律（双锚点铁律）

**[设计提案]** 脉络网络的所有横向解释边统一写入 **[现有事实]** `relations` 表，并与 `theme_links` 的角色挂载协同遵守以下硬门槛：

| 边类型 (`relation_type`) | 逻辑含义 | 准入证据硬门槛（写入 `relations.evidence_json`） | 允许的 `epistemic_tag` |
| :--- | :--- | :--- | :--- |
| **`causal`** | A 的发生直接引发、阻塞或加速 B | **≥2 个具体锚点**（两侧各至少 1 个 `evt_*`/`clm_*`/`qte_*`）+ 明确时间先后与传导媒介记录 | `fact` / `inference` |
| **`structural`** | A 与 B 受同一制度、成本或物理结构支配 | **≥2 个具体锚点** + 指明共同约束源（具体法规条款、财务指标、产线/账期参数等） | `fact` / `inference` |
| **`driver`** | 脉络动因假设在具体节点上的机制显影 | 节点侧 **≥1 个一手或核心事件锚点** + 脉络侧 **≥1 个参照节点锚点**（合计 ≥2 锚点） | `inference` |
| **`analogy`** | 跨时期/跨领域的同构博弈或机制参照 | **≥2 个具体锚点** + 显式列出「结构同构点」与**至少 1 项关键边界差异**（防过度附会） | `analogy`（严禁标 `fact`） |
| **`counterexample`** | 节点事实走向与脉络动因假设预测相反 | **≥2 个锚点**（含原假设依据锚点 + 反常事实锚点），强制保留不得静默降权 | `fact` / `inference` |

**三条红线（违反即标 `status='rejected'`）**：
1. **双锚点下限**：任何正式入网（`status='active'`）的解释边，其 `evidence_json` 必须包含 **至少 2 个真实存在的 Chronicle 实体 ID**（`evt_*` / `clm_*` / `qte_*` / `src_*`）；单锚点感想只能暂存 `theme_links(role='inbox')`。
2. **禁止词汇巧合与泛隐喻**：严禁因两条新闻都出现「内卷」「洗牌」「寒冬」「转型」等泛修辞词而建边；无具体传导主体与资源流向说明的一律拒收。
3. **强制推断边界声明**：沿用 **[现有事实]** `profile/skills/news-thread-relations/SKILL.md` 纪律，凡 `epistemic_tag != 'fact'` 的边，必须在 `evidence_json` 的 `inference_boundary`（及 `theme_links.mechanism_note`）中写明「当前证据尚不足以排除哪种替代解释」。

### 5.3 与 `world-thread-relations-nightly` 的双向协同及改动量评估

**[现有事实]** 现行每晚 23:50 的 `world-thread-relations-nightly`（调用 `runtime/daily_thread_relations.py`）不联网，**仅选取当天双方均有新事件入库的 Thread 对**做两两比较并写入 `relations` 表。这一设计在单线追踪时代有效控制了 $O(N^2)$ 组合爆炸，但天然漏掉了**「A 线今天刚更新，而能解释它的 B 线早在两个月前就已沉寂或 `closed`」**的长时段跨日连接。

**[设计提案]** 建立「夜任务产边 ↔ 脉络层供网」的双向闭环，且对夜任务的改造保持极小半径：

1. **自下而上（夜任务 → 脉络吸收）**：夜任务照常产出 `thread↔thread` 的 `relations`；若其中一端已属于某个 `active` 脉络的 `core_evidence`，另一端自动作为 `theme_links(status='candidate', added_via='nightly_weave')` 推荐挂入该脉络待下次重访核验。
2. **自上而下（脉络 → 夜任务跨日候选池扩展）**：修改 `runtime/daily_thread_relations.py` 的候选配对选择器，在「当日更新 × 当日更新」集合之外，额外增加一类受控配对——**「当日有实质更新的 Thread × 所有 `active` 脉络的骨干成员线（`role='core_evidence'`，含已 `closed` 线程）」**。
3. **改动量与算力边界评估**：
   - **代码改动量**：**极小（约 25–40 行 Python）**。仅需在 `daily_thread_relations.py` 读取候选集时增补一条 `JOIN theme_links ON ... WHERE themes.status = 'active' AND theme_links.role = 'core_evidence'` 查询，无需改动下游 prompt 契约与 `relations` 写入逻辑。
   - **复杂度封顶**：设硬配额阀门——每晚跨日候选对最多追加 **12 对**（按当日更新事件的显著度及脉络 `priority` 截断，已存在 `active`/`rejected` 关系的配对跳过），保证夜间不联网推理的 token 消耗增幅受控在单轮可承受范围内。

### 5.4 反例、竞争性解释与网络延展性

**[设计提案]** 真正有深度的报告文学不怕反例，怕的是把反例剪掉：

- **反例与竞争性解释双席位**：
  - 当事实直接违背 `thesis` 时，以 `role='counterexample'` 挂入 `theme_links`，并在 `relations` 中建立指向核心证据或脉络本身的 `counterexample` 边；
  - 当同一组事实存在「解释 A（当前 `thesis`）vs 解释 B（另一套自洽逻辑，如周期性波动而非结构性裂变）」尚难定夺时，将支撑解释 B 的材料以 `role='tension'` 挂载，在重访时专门设计 `desk_research` 或 `field_interview` 问题去甄别二者。
- **延展性的三种生长算子**：
  1. **纵向追问裂变**：`theme_questions.parent_id` 将一个大追问拆成可落地的二级案头核查与线下访谈提纲；
  2. **子脉络分裂（Sub-theme Split）**：当某个二级分支自身聚拢了 ≥4 条异质核心节点且形成了独立动因命题时，独立建新 `themes` 记录，原脉络通过 `theme_links(item_type='theme', role='sub_theme')` 保持父子索引；
  3. **跨脉络桥接（Cross-theme Bridge）**：两个独立脉络之间发生深层机制耦合（例如「地方化债结构挤压」脉络与「沿海制造业母厂打样化」脉络在补贴退坡节点交汇），直接在 `relations` 表写入 `src_type='theme', dst_type='theme'` 的结构边，织成更高维的解释网。

---

## 6. 产出与渲染：素材箱、写作工作台与成文流程

### 6.1 Vault 目录布局与工作台笔记结构草案

**[现有事实]** Chronicle 当前将 Thread 笔记投影至 `/home/xingzeng/文档/Obsidian/Second_Brain/2Area/41 新闻及事件/`，下辖 `原文素材/`（存放 `quotes` 投影）与 `closed_threads/`（存放已关闭线程）。

**[用户拍板 2026-12-20]** 不在 41 目录下新增子树，而是在 `2Area/` 下新建与「41 新闻及事件」**并列**的独立目录 **`42 社会观察脉络`**，作为脉络层的专属区域；一手素材原文仍复用 41 下的既有通道，跨目录双链互通：
- `/home/xingzeng/文档/Obsidian/Second_Brain/2Area/42 社会观察脉络/<title>.md`：`seed` / `active` / `dormant` / `published` 态的脉络主工作台笔记（文件名用人类可读中文标题，重命名通过 `theme_id` 追踪）；
- `42 社会观察脉络/长文成稿/<YYYY-MM>-<title>.md`：结题成文（`published`）产出的报告文学/深度评论定稿（回填 `themes.manuscript_path`）；
- `42 社会观察脉络/归档/<title>.md`：`archived` / `falsified` 态封存笔记；
- `41 新闻及事件/原文素材/<slug>.md`：**完全复用既有目录**承载所有一手访谈、交谈、剪藏的 `quotes` 逐字/详实原文（Obsidian 双链按文件名解析，跨目录引用无障碍）。

**脉络工作台笔记标准模板（由 `cli.py` 确定性渲染）**：

```markdown
---
type: theme
theme_id: thm_9c4e2a1b8f7d6e5c4a3b
slug: coastal-manufacturing-sample-vs-volume-split
status: active
thesis_revision: 3
horizon_months: 12
last_revisited_at: 2026-12-20
next_revisit_at: 2027-01-19
manuscript: ""
---
# 沿海制造业「母厂研发打样化、量产离岸化」的微观裂变

## 1. 核心追问与动因假设（v3）
- **核心追问**：……
- **当前动因假设（Working Thesis）**：……（附 `[v2 → v3 修正说明]` 折叠块）
- **报告文学提纲草图（Outline）**：（渲染 `themes.outline_md`）

## 2. 解释网络（Explanatory Network）
（内嵌确定性生成的 Mermaid 骨干关系图 + 结构化边表：起点 ↔ 终点｜类型｜置信度｜认识论标签｜证据锚点｜推断边界）

## 3. 成员线与骨干证据（Core & Supporting）
- **活跃线程**：[[珠三角工业设备更新补贴落地追踪]]（`core_evidence`｜`inference 0.75`）
- **已结案历史线程**：[[closed_threads/2026Q3某头部代工厂越南扩产风波|某头部代工厂越南扩产风波]]（`core_evidence`｜`fact 0.90`）
- **一手田野与原文素材**：[[原文素材/2026-12-20-baoan-mold-factory-conversation|宝安模具厂陈总晚间交谈]]（`supporting`｜`fact 0.85`）

## 4. 反例与未决张力（Counterexamples & Tensions）
- `[反例 0.80]` [[长三角某注塑集群回流扩招线]] —— 与「量产单向离岸」预测相悖，提示自动化替代率高的标准件存在回流分支。

## 5. 子问题与实地采访清单（Fieldwork & Desk Prompts）
- **🎙️ 面对面交谈/采访待问（`field_interview`）**：（置顶高亮，供用户见人前手机速览）
- **🔎 案头核实（`desk_research`）** 与 **🔭 推论观察哨（`prediction_check`）**

## 6. 素材箱（Raw Inbox —— 待下次重访鉴别）
- `[2026-12-20 偶遇入箱]` [[原文素材/...|某货运代理朋友圈运价截图]] —— 随手批注：……

## 7. 时间纵深与重访演进志（Chronology & Revisits）
（融合 `interpretations` 后见改读与倒序 `theme_revisits` 日志，完整留存一年期思想生长轨迹）
```

### 6.2 低摩擦素材箱：「有意追问」与「无意偶遇」双通道

**[设计提案]** 紧扣用户「花一年时间有意无意搜集素材、实地采访、面对面交谈」的工作方式，打通两条零阻力入库路径，且**全部复用 `sources` + `quotes` + `原文素材/` 既有纪律**：

1. **「无意」偶遇吸收通道（`added_via='serendipity'`）**：
   - 用户在飞书随手发来一段聊天回忆（「刚跟做模具的朋友吃完饭，他说……」）、一段网页剪藏或旧文重读感悟，只需附一句「丢进制造业那个脉络」；
   - Agent 立即构造最小 bundle：写 1 条 `source`（`source_kind` 取 `conversation`/`field_note`/`clipping`/`retrospective`，无公开 URL 时使用 `chronicle://field/<date>/<slug>` 规范 URI）+ 1 条 `quote`（含 `slug` + `summary` + 详实原文，自动落盘 `原文素材/<slug>.md`）+ 1 条 `theme_links(role='inbox', added_via='serendipity')`；
   - **低摩擦豁免**：入 `inbox` 时不强制要求凑齐双锚点或立刻修改 `thesis`，给一句 `mechanism_note` 备忘即可静默落袋，绝不让格式门槛打断用户的记录兴致。
2. **「有意」定向搜集通道（`added_via='intentional'`）**：
   - **案头定向**：月度重访任务读取 `theme_questions(question_kind='desk_research', status='open')`，针对具体缺口派子代理做定向检索核实，命中的硬证据直接以 `core_evidence` / `counterexample` 入网并勾选问题 `answered`；
   - **田野定向**：`field_interview` 清单绝不喂给搜索引擎空转，而是在用户告知「周末要去见某行业朋友」或定期综述时提炼为 3 条以内口语化追问提示，采回后再由 `quotes` 通道闭环。

### 6.3 网络视图取舍：内嵌受控 Mermaid + 原生双链（弃用自动覆盖 Canvas）

**[设计提案]** 在可视化呈现上采取**「确定性 Mermaid 为主、Obsidian 双链 Graph 为辅、不自动写 `.canvas`」**策略：
- **主笔记内嵌 `mermaid`（`flowchart LR`）**：由渲染器仅抽取 `core_evidence` / `counterexample` / `sub_theme` 骨干节点（上限 **15 个节点**，超出按置信度截断）生成流程图，实线表 `causal`/`structural`/`driver`、虚线表 `analogy`、粗框高亮 `counterexample`。优势是纯文本确定性渲染、Git/同步零冲突、手机端直读。
- **原生 `[[WikiLinks]]`**：成员线与 `原文素材/` 全部使用标准双链，自动点亮 Obsidian 局部关系图谱（Local Graph depth=2）。
- **为何不自动维护 Obsidian `.canvas`**：Canvas 依赖手调二维像素坐标，脚本重渲染极易覆盖用户手工排布的卡片位置；仅在进入长文成稿期、用户主动要求时支持一次性导出 `.canvas` 供手动排篇布局。

### 6.4 周期综述文体与成熟期「报告文学长文」成文流水线

**[设计提案]** 产出严格区分**过程态综述**与**终态长文**两档文体，并严守投递边界：

1. **过程态：低频「脉络综述」（人类可读随笔体）**
   - 仅在月度/季度重访产出**实质认知增量**（如 `thesis` 发生修正、新织入跨领域成员线、出现高置信反例，`delta_significance ≥ 0.5`）时生成；采用短小犀利的研究札记体（而非数据库字段流水账），交代「本月哪块新拼图改变了原有判断、还缺哪块田野拼图」。
   - **投递与沉默铁律**：所有主动投递必经 **PAP gate**；若当期仅是几条 `inbox` 素材静默入箱或重访未改变解释结构，**严格返回 `NO_REPLY` / `[SILENT]`**，把安静留给慢思考。
2. **成熟期：报告文学/深度评论结题成文四步流（`active → published`）**
   - **Step 1 提纲合拢**：当核心追问已获多源交叉印证且主要反例边界清晰时，Agent 基于 `thesis`、`core_evidence`、`quotes` 现场细节与 `counterexample` 张力起草结构化章节提纲（更新 `themes.outline_md`），交用户拍板立意与叙事切口；
   - **Step 2 立足证据的初稿撰写**：按报告文学/深度评论标准成文——**以 `原文素材/` 中的一手交谈细节、人物处境和具体案例做叙事血肉，以跨 Thread 的因果/结构网络做逻辑骨架**；观点可以犀利，但每一处核心论断必须脚注锚定 `evt_*`/`qte_*`/`src_*`，凡属机制推演处显式在行文中交代推断边界，不掩饰未决张力；
   - **Step 3 用户审读与共同打磨**：初稿写入工作台草稿区或临时审阅稿，由用户增删田野体感、校准分寸（报告文学的作者主体性归属用户）；
   - **Step 4 定稿归档与回响留口**：定稿落盘 `脉络/长文成稿/<YYYY-MM>-<title>.md`，通过 `store-bundle` 写入 `manuscript_path`、状态置 `published` 并记录 `manuscript_milestone`。相较现有 `closed-thread` 几百字的单事始末小结，脉络成文是**跨线织网、兼具田野温度与结构解释力的数千字独立作品**，且定稿后工作台仍保留只读索引与后续回响批注口。

---

## 7. 与现有 PAP 任务及技能的集成

### 7.1 技能与任务改动矩阵（不动 / 最小扩展 / 新建）

**[设计提案]** 遵循「能不碰就不碰、能增量挂钩就不重写」原则，将脉络层对现有 `world-historian` 体系的侵入面压到最低：

| 既有/新增模块 | 处置动作 | 集成职责与边界说明 |
| :--- | :--- | :--- |
| **`news-follow`** **[现有事实]** | **不动** | 继续专注 `active` Thread 的 5–7 条 `watch_queries` 轮值与 3/7/14/60 天单线生命周期；**不把脉络混入每日新闻轮询**，杜绝算力膨胀。 |
| **`closed-thread` 收尾流程** **[现有事实]** | **最小钩子扩展** | 单线满 60 天正常关闭并产出 `closed_threads/` 小结；若该 Thread 被 `theme_links` 引用，顺带将所属 `theme_id` 加入 `touched_themes` 刷新链接状态，必要时标记一次轻量触发重访候选。 |
| **`news-thread-relations`**（夜间 `23:50`）**[现有事实]** | **小幅扩展** | 按第 5.3 节方案，在 `runtime/daily_thread_relations.py` 追加 `≤12` 对「当日更新 Thread × 活跃脉络骨干线」跨日候选；命中的新边若触及脉络骨干，顺带写入 `theme_links(status='candidate', added_via='nightly_weave')`。 |
| **`news-reflect`** **[现有事实]** | **扩展输出分支** | 不联网重读事件图时，除继续产出 `interpretations` 外，若发现跨 ≥2 条异质线索的高解释力共同动因，允许生成 `discovery_candidates(candidate_type='theme_proposal')` 供后续向用户提案，或向已有脉络补充 `added_via='reflect'` 候选节点。 |
| **`news-synthesize`** **[现有事实]** | **最小衔接** | 日报**不掺杂**慢周期脉络；仅在**周报**末尾可选附带一段极简「本周脉络显著演进」（仅当本周有 `thesis_revision` 升级或高置信 `counterexample` 入库时才出现，无实质变化则零字不提）。 |
| **`theme-desk`（新技能）** **[设计提案]** | **新建 profile skill** | 封装脉络日常交互与工作台操作：立项建箱、日常「随手丢进素材箱」（`sources`+`quotes`+`theme_links` 组装）、采访前速览提纲提取、以及成熟期报告文学四步成文辅助。 |
| **`theme-revisit`（新技能 + PAP 任务）** **[设计提案]** | **新建任务/技能** | 负责执行到期（`next_revisit_at <= now`）或满足触发阈值脉络的开箱重访：消化 `inbox` 与 `candidate` 边、定向核查 `desk_research` 问题、评估 `thesis` 修订、写入 `theme_revisits` 并经 PAP gate 决定沉默或投递综述。 |

### 7.2 PAP 调度与错峰草案

**[设计提案]** 脉络重访任务以低频、错峰方式编排，避开晚间 `23:50` 的 `world-thread-relations-nightly` 及日间高频 `news-follow` 窗口：

| PAP 任务名（提案） | 调度频率与时段（Asia/Shanghai） | 联网策略 | 单轮配额上限 | 无增量出口 |
| :--- | :--- | :--- | :--- | :--- |
| `world-thread-relations-nightly`（既有） | 每日 `23:50`（保持不变） | **不联网** | 原有当日配对 + `≤12` 对跨日脉络配对 | 静默落库 |
| **`world-theme-revisit-weekly`**（新增） | **每周日 `15:30`**（午后闲时错峰扫描） | **按需受控联网**（仅针对到期脉络中 `open` 的 `desk_research` 问题做定向核实） | 单次最多处理 **2 个** 到期或高优触发的脉络（每个脉络默认 30/90 天才到期一次，实际多数周次 0–1 个） | 经 PAP gate，`delta_significance < 0.5` 一律 `NO_REPLY` / `[SILENT]` |

> **为什么用「每周一次扫描器 + `next_revisit_at` 到期过滤」而非固定每月 1 号批处理？** 若用户手头有 6 个活跃脉络，固定每月 1 号集中跑会导致单日长上下文拥堵与集中打扰；按各自 `next_revisit_at` 分散到每周日最多消化 2 个，既守住每个脉络 30 天（`active`）/ 90 天（`dormant`）的慢节奏，又把单次算力与阅读负担彻底摊平。

### 7.3 主会话 vs 隐藏子代理分工与载荷纪律

**[设计提案]** 严格沿用现行 Chronicle「**重活下沉子代理、主会话守门复核、小载荷分步写库**」的工程纪律：

1. **日常偶遇入箱（轻量直办或薄子代理）**：用户在主会话随手发来一段面谈笔记或剪藏时，若文本较短，直接组装 `/tmp/theme_inbox_<ts>.json` 调用 `cli.py store-bundle` 静默落盘并简短回执；若附带长篇访谈实录或长网页，派隐藏子代理提取 `quote` + `summary` 并执行落库，避免长原文撑爆主会话上下文。
2. **周期重访与成文初稿（强制派隐藏子代理 + 主会话复核）**：
   - `theme-revisit` 的案头检索、跨月素材对表、bundle JSON 组装与 `cli.py store-bundle` 执行全部交由隐藏子代理在独立上下文内完成（先落盘 `/tmp` JSON 再调 CLI，查询输出截断至必要摘要，严禁整表或整目录 dump）；
   - **主会话把关三件事**：① 复核新拟议的 `thesis` 修正或 `theme_proposal` 是否真有双锚点机制支撑（砍掉强行关联与泛隐喻）；② 复核报告文学提纲/初稿的推断边界与人类可读性；③ 决定最终是向用户投递还是执行 `[SILENT]`。

---

## 8. 分阶段实施路线

### 8.1 三阶段演进总览（先验手感、再固模型、后上调度）

**[设计提案]** 遵循「先在不改一行 Python 的前提下验证写作工作台手感，确认有真实认知增益后再动 schema 与自动化」的渐进路线，分三期推进：

| 阶段 | 核心目标 | 代码/库改动范围 | 持续验证窗口 |
| :--- | :--- | :--- | :--- |
| **Phase 0：纯手工工作台试点** | 验证「动因假设 + 偶遇素材箱 + 采访单」对用户的真实体感与摩擦度 | **零代码/零迁移**：不动 `db.py` 与调度；仅复用现有 `store-bundle`（写 `quotes`/`relations`）+ 手工维护 Vault `脉络/` 笔记 | 2–3 周（试织 1–2 个脉络） |
| **Phase 1：最小数据模型与渲染闭环** | 将脉络纳入 SQLite 单一事实源，跑通 `store-bundle` 唯一写路径与确定性渲染 | 新增 `000X_themes.sql`（4 张表）、扩展 `db.py`/`cli.py` 渲染器、上线 `theme-desk` 技能 | 1–2 周开发与迁移 |
| **Phase 2：跨日编织、重访调度与成文** | 打通夜间跨日候选编织、周日到期重访任务及成熟期长文辅助流水线 | 扩展 `daily_thread_relations.py`（~30 行）与 `news-reflect`、上线 `theme-revisit` 与 `world-theme-revisit-weekly` | 长期运行（按月/季调优） |

### 8.2 各阶段交付物与硬性验收标准

#### Phase 0：纯手工试点（Zero-Runtime Pilot）
- **实施动作**：由用户钦定 **1–2 个** 当前最关心的长周期脉络，在 `/home/xingzeng/文档/Obsidian/Second_Brain/2Area/42 社会观察脉络/` 下按第 6.1 节模板建好 Markdown 工作台；日常偶遇的剪藏与面谈先照常通过现有 `cli.py store-bundle` 写入 `sources` + `quotes`（生成 `原文素材/`）与 `relations`，再由 Agent 更新工作台双链（改动 Vault 后按 `obsidian-remotely-save-sync` SOP 同步核验）。
- **Phase 0 已知缺口（2026-12-20 首试点实测）**：不挂线程的 quote 不会触发渲染器（`touched_threads` 为空 → `skipped`），`原文素材/<slug>.md` 不产出。处置：主会话用 pap venv python 从库中 `quote_text` 零转写、按 `obsidian.py` 同款模板与 `_write_if_changed` 手工投影（thread_id/event_id 暂空，后续挂线后渲染器接管）；Phase 1 的 theme 渲染必须覆盖无事件挂载的 orphan quotes，并把「手工投影文件与渲染器输出逐字节一致」列入验收。
- **验收标准（进入 Phase 1 的前置门禁）**：
  1. 至少 1 个试点脉络成功串联起 **≥2 条表面不相关的既有 Thread（含至少 1 条 `closed` 线或 1 份非新闻一手 `quote`）**，且动因假设非泛话题标签；
  2. 用户实际走通 **≥2 次**「日常偶遇随手丢入素材箱」交互，确认录入摩擦足够低、生成的 `field_interview` 待问单在真实交谈前确实有用；
  3. 根据手工试跑体感，敲定最终栏目中文名、笔记章节顺序与 Mermaid 展示密度。

#### Phase 1：最小数据模型与确定性渲染（Schema & Projection）
- **实施动作**：合入 `000X_themes.sql`；在 `runtime/db.py` 实现 `themes` / `theme_links` / `theme_questions` / `theme_revisits` 的幂等写入、carry-through 状态保护与多态外键存在性校验；在 `cli.py` 实现 `touched_themes` 投影渲染；编写 `profile/skills/theme-desk/SKILL.md`；将 Phase 0 手工脉络通过一次标准 `store-bundle` 无损导入数据库并接管渲染。
- **验收标准**：
  1. **唯一写路径自证**：全流程无任何裸 SQL 写入；向同一脉络重复提交部分更新 bundle 时，`thesis_revision`、`status`、`outline_md` 不丢失、不回退；
  2. **生命周期隔离自证**：模拟或经历一次成员 Thread 满 60 天转 `closed`，验证该 Thread 正常移入 `closed_threads/`，而所属脉络状态保持 `active` 不降级、笔记双链自动平滑切换为历史结案引用；
  3. **低摩擦入箱耗时与载荷达标**：单条面谈/剪藏从用户发送消息到 `原文素材/` 与脉络 `inbox` 双端落盘一步完成，无大载荷 HTTP 400 报错。

#### Phase 2：跨日编织与周期重访自动化（Weaving & Scheduled Revisit）
- **实施动作**：上线 `daily_thread_relations.py` 的 `≤12` 对跨日脉络骨干配对扩展；在 `news-reflect` 接入 `theme_proposal` 候选生成；配置 PAP 定时任务 `world-theme-revisit-weekly`（每周日 `15:30`）与 `theme-revisit` 技能。
- **验收标准**：
  1. **跨日捕获验证**：当某条新近更新 Thread 与数周前已静默/`closed` 的脉络骨干线存在真实机制关联时，夜间任务能成功捕获并挂入 `theme_links(status='candidate')`，且夜间任务单轮耗时/token 增幅控制在合理配额内；
  2. **沉默纪律验证**：在无实质认知增量（`delta_significance < 0.5`）的周日重访中，任务更新 `last_revisited_at` 后经 PAP gate 严格输出 `NO_REPLY` / `[SILENT]`，零无效推送；
  3. **结题演练**：当任一试点脉络积累成熟时，完整走通一次「`outline_md` 提纲拍板 → 证据锚定长文初稿 → 用户审校 → `脉络/长文成稿/` 定稿归档（`published`）」闭环。

---

## 9. 风险与开放问题

### 9.1 核心风险识别与内置护栏

**[设计提案]** 针对长周期解释层最易踩的六类陷阱，本规格在机制层预埋如下硬约束：

| 风险项 | 典型失控症状 | 规格内置的硬护栏 |
| :--- | :--- | :--- |
| **1. 解释力主观性与确认偏误** | 先立一个宏大观点，随后只挑顺眼新闻往里塞，写成「命题作文」。 | 强制设立 `counterexample` 与 `tension` 专席；每次重访必须显式检查「本月有无与 `thesis` 相悖的事实」，证伪（`falsified`）作为一等成果保留而非失败删库。 |
| **2. 脉络膨胀与收纳过宽** | 标题写成「AI 产业变局」「宏观经济观察」，几十条线全挂进来失去焦点。 | 立项强制校验「主谓宾完整机制命题」；单脉络骨干节点（`core_evidence`）软上限 **12–15 个**，超限且出现独立机制分支时强制触发 `sub_theme` 子脉络分裂。 |
| **3. 与 Thread 边界模糊** | 把持续半年但主线单一的某桩收购案建成了脉络；或把有新闻后续的事件只丢 `inbox` 漏掉追踪。 | 坚守**「单事余波归 Thread，跨事动因归 Theme」**：单一事件需长期盯梢时通过豁免/重开 Thread 解决；丢入脉络 `inbox` 的若是正在发酵的新闻事件，仍先单独立 Thread 再以 `theme_links` 挂入脉络。 |
| **4. 证据不足的强行关联** | 靠词汇巧合或「下大棋」式脑补把两条无关线程硬扯成背后动因。 | 严守第 5.2 节**双锚点铁律** + `epistemic_tag` 分级 + `inference_boundary` 必填；单锚点灵感一律锁在 `inbox` 或 `speculation`，不得进入正式解释网与成文论据。 |
| **5. 长周期载荷与 Token 膨胀** | 积累一年后挂了 40 条 `quotes` 与 15 条 Thread，重访时一次性全读导致上下文爆表或 HTTP 400。 | **分层摘要读取纪律**：重访子代理默认只读 `themes` 元数据、`theme_links.mechanism_note`、`quotes.summary` 与本期新增 `inbox` 原文；仅在核对具体论据或成文写细节时按 `slug` 按需抽读单篇 `原文素材/`，严禁全量加载。 |
| **6. 一手交谈与田野隐私边界** | 面对面私下交谈的敏感细节与真名在成文时被不慎原样引用。 | 一手 `quotes` 入库默认支持化名/脱敏记录（`speaker` 注明化名状态），成文初稿引用私下交谈素材时显式标注 `[一手田野/需确认脱敏尺度]` 交用户终审。 |

### 9.2 待用户拍板的决策清单（启动 Phase 0 前确认）

以下 5 个决策点均已给出推荐默认值，请用户审阅拍板后即可启动 Phase 0 试点：

1. **栏目命名最终确认**：✅ **已拍板（2026-12-20）**——中文栏目名**「脉络」**、代码与表标识符 **`theme` / `thm_`**；vault 目录定为 **`2Area/42 社会观察脉络`**，与「41 新闻及事件」并列（用户原话：「Obsidian Vault 里的文件夹用“42 社会观察脉络”，和“41 新闻与事件”并列」）。
2. **Phase 0 首批试点选题（1–2 个）**：✅ **首个已点名（2026-12-20）**——「中国妇女劳动参与率持续下降、人力资本男女不均持续扩大」；初始素材：知乎回答《为什么现在送外卖的女性越来越多？背后成因可能是什么?》（赚灭是静）https://www.zhihu.com/question/1946978430248788629/answer/2049065946791388537 。第二个试点选题待用户后续点名。
3. **重访频率与同时在研容量**：是否认可默认节奏——`active` 每 **30 天**重访一次、`dormant` 每 **90 天**重访一次，且同时处于 `active` 态的脉络保持在 **5–8 个以内**（重质不重量）？
4. **Agent 自主提案权限**：是否允许 Agent 在 `news-reflect` 或复盘关联边时，将满足「≥2 异质节点解释力」的潜在脉络写入 `discovery_candidates` 向你低频提案（建议设限：**每两周最多见光 1 条最高分提案**，未经你拍板绝不自动建箱）？
5. **田野一手素材的录入约定**：日常你在飞书随手丢入面对面交谈、实地见闻或阅读感悟时，是否接受采用「自然语言口述 + 一句『丢进 XX 脉络』（未指名时由 Agent 匹配最相关脉络并回执确认）」作为默认零摩擦入口？
