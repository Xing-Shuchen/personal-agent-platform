# SPEC v0.10 — Investment Specialist (`agents/investment-specialist`)

- **Status**: Revised v1.1 (PAP `v1` Contract Aligned — Ready for Implementation)
- **Target Agent**: `agents/investment-specialist`
- **Runtime State Root**: `var/investment-specialist/` (git-ignored)
- **License Constraint**: Permissive MIT/BSD/Apache-2.0 dependencies only (strictly no AGPL/GPL packages such as `PyMuPDF`)

---

## 1. 背景与设计目标

`investment-specialist` 是构建在 Personal Agent Platform (PAP) 基座上的投研与决策辅助专员，面向 **“A股先行（Phase 1）、美股平滑接入（Phase 2）、预留港股扩展（Phase 3）”** 的跨市场个人投研场景，覆盖**研报深度拆解、确定性量价走势分析、带证伪闭环的投资建议生成**三大核心工作流。

### 1.1 核心设计原则
1. **代码模板与私人资产彻底隔离**：入库文件（`agents/investment-specialist/`）默认全部禁用（`enabled: false`），不包含任何真实持仓、自选股代码、券商账号、推送目标 ID、个人绝对家目录路径或作者私有的模型路由名称；所有个人配置与运行态数据严格限制在 `var/` 与 `.env` 下。
2. **算力与职责边界清晰（两段式解耦：Python 算数字，Skill 会话判逻辑）**：
   - 均线排列、ATR 波动率、成交量 Z-Score、相对基准超额收益、复权折算、止损触发与同财年一致预期变动幅度（EPS Delta）等指标**必须由纯 Python 确定性计算**，严禁交由大模型“心算”；
   - Python 运行时不持有任何大模型 API Key，也不误用纯本地检索模块 `pap/cognition.py` 当作推理客户端。所有需要大模型语义理解的环节均遵循 PAP 标准两段式契约：**先由确定性 CLI（`runtime/cli.py`）完成文本/表格提取与指标预算（无新增或无异动时零 Token 短路退出），再由 OpenClaw / Codex 的 `SKILL.md` 会话读取结构化上下文生成严格 JSON Bundle，交回 `cli.py` 校验落库**。
3. **重边际变化，轻日常噪音（精准门控防退避误杀）**：常规无异动的交易日与维持评级的套话研报在本地 `signal_gate.py` 直接静默拦截落库，**绝不送入 `pap/gate.py` 触发指数级拒绝退避（4h→32h）**；仅当命中 P0/P1 实质异动时才调用 `pap/gate.py` 申请外发配额。
4. **跨 Agent 底座协同**：
   - 扫描版 PDF 先经 `pypdfium2`（Apache-2.0/BSD）光栅化为图像切片，再复用 `bookscan` 的 `RemoteOCR` 管线完成识别；
   - 文档页码与逐字原文证据引用规范对齐 `librarian`，研报备忘录可按需投影供 `pap/cognition.py` 本地检索索引；
   - 宏观政策与产业链上下游事件检索联动 `world-historian`（通过 SQLite 只读 URI `file:...?mode=ro` 查询 `var/world-historian/chronicle.sqlite`，超时 3 秒，库不存在时优雅返回空列表）；
   - 建仓建议输出前强制引入 `red-team` 风格的逆向死因推演（Pre-mortem）。

### 1.2 明确不做（Non-Goals）
- **不连接实盘交易柜台自动下单**：本模块仅输出结构化研究产物（Artifact）与纪律提醒，任何买卖执行由人工完成。
- **不做高频/Tick 级日内量化**：调度粒度服从 PAP 分钟级 `pap tick` 单调度器，聚焦日线级（Daily）量价结构与中周期基本面共振。
- **不在 OpenClaw 中复制定时任务**：所有定时巡检统一由 `pap tick` 驱动，OpenClaw 仅承载按需交互式与调度触发的 Skills。

---

## 2. 目录结构与文件契约（对齐 `pap/spec.py` 与 `install_agents.py`）

> **注意**：目录名 `investment-specialist` 含连字符 `-`，不可作为 `python -m agents.investment_specialist...` 包路径导入；所有命令统一通过文件路径 `agents/investment-specialist/runtime/cli.py` 调用，技能统一置于 `profile/skills/*/SKILL.md` 下以便 `pap validate` 与 `scripts/install_agents.py` 识别。

```text
agents/investment-specialist/              # Tracked 模板代码（零隐私、默认 disabled）
├── agent.yaml                             # pap/v1 声明式 Agent 与 Desired Jobs 定义
├── profile/
│   ├── SOUL.md                            # 投研认识论：赔率优先、严守止损、拒绝叙事迎合
│   ├── config.yaml                        # 默认技术参数、阈值与非敏感运行配置
│   ├── distribution.yaml                  # P0/P1 告警路由级别声明（不含私人账号 ID）
│   ├── references/
│   │   ├── claim-bundle.md                # 研报观点与盈利预测 JSON Bundle 契约
│   │   └── thesis-bundle.md               # 投资逻辑卡与 Kill Criteria JSON Bundle 契约
│   └── skills/                            # 经 scripts/install_agents.py 同步至 OpenClaw
│       ├── equity-research/
│       │   └── SKILL.md                   # 单票穿透式诊断与 Thesis Card 生成
│       ├── report-interrogator/
│       │   └── SKILL.md                   # 手动/定时研报脱水、盈利预测抽取与假设挑刺
│       ├── portfolio-doctor/
│       │   └── SKILL.md                   # 分市场/汇率持仓集中度、ATR 止损敞口与滞涨体检
│       └── thesis-weekly-review/
│           └── SKILL.md                   # 周度在途逻辑卡核验与证伪状态机流转
└── runtime/
    ├── __init__.py
    ├── migrations/
    │   └── 0001_initial_ledger.sql        # 版本化 SQLite 表结构定义
    ├── adapters/
    │   ├── __init__.py
    │   ├── base.py                        # MarketAdapter 抽象基类与 DailyBar / RawDocument 数据类
    │   ├── cn_market.py                   # Phase 1: A股日线、复权因子、分板块/ST涨跌停与巨潮/RSS公开源
    │   └── us_market.py                   # Phase 2: 美股行情与 SEC EDGAR Atom/RSS 接口骨架
    ├── db.py                              # SQLite 连接器（WAL+FK）、自动迁移器与本地快照备份
    ├── pdf_ingest.py                      # SHA-256 去重、pdfplumber 表格提取、pypdfium2 + bookscan OCR 降级
    ├── quant_engine.py                    # 纯 Python 技术指标、复权联动折算与信号标记计算
    ├── consensus_delta.py                 # 跨财年同口径 EPS 对齐与预期差（Delta）/ 叙事漂移比对
    ├── thesis_auditor.py                  # 盈亏比硬约束校验、Red-Team 完整性与证伪指标核验
    ├── signal_gate.py                     # 本地 3 交易日冷却 + 衔接 pap/dismiss.py 与 pap/gate.py
    ├── world_lookup.py                    # 只读 URI 联邦查询 world-historian 宏观与行业线程
    └── cli.py                             # 面向 command runner 与 SKILL.md 的统一确定性 CLI 入口

var/investment-specialist/                 # Untracked 本地隔离状态（受 .gitignore 保护）
├── watchlist.yaml                         # 私人持仓成本、币种、核心观察池与基准指数映射
├── feeds.yaml                             # 公开 RSS 列表、巨潮/EDGAR 关注过滤规则
├── inbox/                                 # 用户手动投递的 PDF 研报/纪要待处理目录
├── pending/                               # 已完成纯文本/表格抽取、等待 Skill 结构化拆解的中间产物
├── archive/YYYY/MM/                       # 已解析归档的原始 PDF 与提取后的 Markdown/JSON
├── snapshots/                             # ledger.sqlite 本地定时冷备目录
└── ledger.sqlite                          # 核心投研状态库
```

### 2.1 第三方依赖选型（纯宽松许可证，隔离测试体积）
在 `pyproject.toml` 中通过独立可选依赖组 `[project.optional-dependencies] invest = [...]` 声明，保持 `make setup && make test` 核心离线单测对重型网络采集库零硬依赖：
- **PDF 解析与光栅化**：
  - `pdfplumber` (MIT) 用于提取原生 PDF 跨页财务预测三表；
  - `pypdf` (BSD-3-Clause) 用于快速纯文本与页数校验；
  - `pypdfium2` (Apache-2.0 / BSD-3-Clause) 用于在扫描版 PDF 场景下将页面渲染为 `numpy` 图像矩阵，再送入 `bookscan` 的 `RemoteOCR`（彻底规避 `PyMuPDF` AGPL 与外部 Ghostscript AGPL 依赖）。
- **公开订阅解析**：`feedparser` (BSD-2-Clause) + `httpx` (BSD-3-Clause)。
- **数值与行情处理**：`quant_engine.py` 核心指标计算仅依赖 Python 标准库（`math`、`statistics`）或项目已有 `numpy`，确保离线测试零额外安装即可运行；在线行情适配器在运行期按需动态导入 `baostock` / `akshare`（A股）与 `yfinance`（美股，Apache-2.0）。

---

## 3. 跨市场抽象契约（Market Adapter Protocol）

所有内部表、日志与 Artifact 统一采用 `<MARKET>:<SYMBOL>` 作为唯一规范化标的 ID（`canonical_id`），严禁裸奔纯数字代码：
- **A股示例**：`CN:600519`（沪市主板）、`CN:300750`（创业板）、`CN:688981`（科创板）、`CN:832566`（北交所）、`CN:000300`（沪深300基准）。
- **美股示例**：`US:NVDA`、`US:MSFT`、`US:QQQ`（纳指100基准）。
- **港股预留**：`HK:00700`（Phase 3 扩展预留）。

### 3.1 `MarketAdapter` 接口定义（`runtime/adapters/base.py`）
每个市场适配器必须实现以下确定性方法：
1. `normalize_symbol(raw: str) -> str`：将 `600519.SH` / `sh600519` 统一归一为 `CN:600519`。
2. `is_trading_day(day: datetime.date) -> bool`：基于市场交易日历判断当日是否开市（节假日直接跳过收盘扫描 Job）。
3. `detect_limit_status(canonical_id: str, name: str, prev_close_raw: float, close_raw: float, *, is_unrestricted_new_listing: bool = False) -> str`：
   - 返回 `'LIMIT_UP' | 'LIMIT_DOWN' | 'NORMAL'`；
   - **A股实盘精度规则**：
     - 美股或新股无涨跌幅限制期间（`is_unrestricted_new_listing=True`）直接返回 `'NORMAL'`；
     - 根据代码前缀与股票名称 `name` 联合判定涨跌幅比例：北交所（`8`/`4`/`920` 开头）为 `30%`；创业板（`300`/`301`）与科创板（`688`/`689`）无论是否带 `ST` 均为 `20%`；沪深主板名称含 `ST` / `*ST` 为 `5%`，普通主板为 `10%`；
     - 严格按 A 股最小报价单位 `0.01` 元对 `prev_close_raw * (1 ± pct)` 进行分位四舍五入（`Decimal(..., ROUND_HALF_UP)`）后与 `close_raw` 比对，避免低价股因百分比截断漏判涨跌停。
4. `fetch_daily_bars(canonical_id: str, lookback_days: int = 260) -> list[DailyBar]`：
   - **复权与除权安全契约**：每根 `DailyBar` 同时携带 `close_raw`（不复权真实收盘价）、`adj_factor`（累计复权因子）以及基于最新交易日归一的前复权 `ohlcv_qfq`；
   - `quant_engine.py` 每次在内存中基于最新拉取的完整 260 日连续 `ohlcv_qfq` 序列计算均线、ATR、RSI 与成交量分位，再将当日结果与 `adj_factor` 写入 `market_snapshots`；
   - **除权除息防误报机制**：当检测到标的今日 `adj_factor` 与上一交易日 `market_snapshots.adj_factor` 发生非零跳变（分红派息、送股转增、拆合股）时，按因子比值 `ratio = prev_adj_factor / curr_adj_factor`（或前复权连续价差比）同步折算该标的 `ACTIVE` 逻辑卡中的 `entry_low`、`entry_high`、`reference_price`、`target_price` 与 `stop_loss` 并记录审计事件，严防除权缺口误触发 P0 级 `THESIS_STOP_BREACH` 止损告警。
5. `fetch_public_disclosures(canonical_ids: list[str], since_utc: datetime) -> list[RawDocument]`：
   - `CNMarketAdapter`：拉取巨潮资讯网（CNINFO）指定标的公告元数据与正文链接 + 公开行业/个股 RSS。
   - `USMarketAdapter`（Phase 2）：拉取 SEC EDGAR Atom/RSS（过滤 `10-K`、`10-Q`、`8-K`）及配置的公开财经订阅源。

---

## 4. 本地配置契约（`var/` 隔离文件格式）

### 4.1 `var/investment-specialist/watchlist.yaml`（不入库示例格式）
```yaml
schema_version: 1
portfolio_rules:
  min_rr_ratio: 2.5                 # 低于 2.5 倍盈亏比禁止给出 LONG 建仓评级
  default_atr_stop_mult: 2.0        # 默认以 2.0 * ATR(14) 测算动态止损参考线
  max_single_position_pct: 20.0     # 单票仓位上限预警线 (%)
  fx_rates_to_cny:                  # 供 portfolio-doctor 跨市场汇总敞口使用的本地参考汇率
    CNY: 1.00
    USD: 7.20
    HKD: 0.92

benchmarks:
  CN: "CN:000300"
  US: "US:SPY"
  HK: "HK:HSI"

instruments:
  - canonical_id: "CN:000001"       # 仅在本地真实配置中填写具体标的
    name: "示例标的A"
    sector: "银行/示例行业"
    watch_tier: "holding"           # holding | core | watch
    position:
      shares: 1000
      avg_cost: 10.50
      currency: "CNY"
```

### 4.2 `var/investment-specialist/feeds.yaml`（公开订阅源配置）
```yaml
schema_version: 1
rss_feeds:
  - id: "macro-policy"
    url: "https://example.org/public-macro-rss.xml"
    market_scope: "CN"
    tags: ["macro", "policy"]

cninfo_alert_keywords:
  high_priority:
    - "业绩预告"
    - "业绩快报"
    - "减持"
    - "增持"
    - "回购"
    - "重大合同"
    - "定增"
    - "立案"
    - "问询函"
  mute_keywords:
    - "闲置募集资金现金管理"
    - "章程修订"
```

---

## 5. 数据库 Schema（`runtime/migrations/0001_initial_ledger.sql`）

SQLite 数据库默认路径为 `${PAP_DATA_DIR}/investment-specialist/ledger.sqlite`（未设置 `PAP_DATA_DIR` 时回退至 `var/investment-specialist/ledger.sqlite`），开启 `PRAGMA journal_mode = WAL;`、`PRAGMA synchronous = NORMAL;` 与 `PRAGMA foreign_keys = ON;`，并由 `runtime/db.py` 维护 `schema_migrations` 版本账本：

```sql
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;

-- 1. 标的注册表（由 watchlist.yaml 同步或研报提及自动注册为 candidate）
CREATE TABLE IF NOT EXISTS instruments (
    canonical_id    TEXT PRIMARY KEY,          -- 'CN:300750' | 'US:NVDA' | 'HK:00700'
    market          TEXT NOT NULL CHECK (market IN ('CN', 'US', 'HK')),
    symbol          TEXT NOT NULL,
    name            TEXT NOT NULL,
    sector          TEXT,
    benchmark_id    TEXT,
    currency        TEXT NOT NULL DEFAULT 'CNY' CHECK (currency IN ('CNY', 'USD', 'HKD')),
    watch_tier      TEXT NOT NULL DEFAULT 'watch'
                    CHECK (watch_tier IN ('holding', 'core', 'watch', 'candidate')),
    avg_cost        REAL,
    shares          REAL NOT NULL DEFAULT 0,
    updated_at      TEXT NOT NULL
);

-- 2. 原始信源归档与溯源表（手动上传 PDF + 公开 RSS + 交易所公告）
CREATE TABLE IF NOT EXISTS source_documents (
    doc_id          TEXT PRIMARY KEY,          -- 'doc_' || sha256_prefix24(raw_bytes_or_url_payload)
    source_channel  TEXT NOT NULL
                    CHECK (source_channel IN ('pdf_inbox', 'cninfo', 'rss_feed', 'sec_edgar')),
    canonical_id    TEXT REFERENCES instruments(canonical_id),
    title           TEXT NOT NULL,
    institution     TEXT,                      -- 发布机构/券商名称
    authors_json    TEXT NOT NULL DEFAULT '[]',-- JSON array: 分析师姓名列表
    published_at    TEXT NOT NULL,             -- ISO-8601
    source_url      TEXT,
    archive_path    TEXT,                      -- 相对 var/investment-specialist/ 的归档路径
    extracted_path  TEXT,                      -- 提取后的纯文本/表格 Markdown 相对路径
    ocr_used        INTEGER NOT NULL DEFAULT 0,
    ingest_status   TEXT NOT NULL DEFAULT 'pending'
                    CHECK (ingest_status IN ('pending', 'ingested', 'skipped', 'failed')),
    ingested_at     TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_docs_instrument_pub
    ON source_documents(canonical_id, published_at DESC);
CREATE INDEX IF NOT EXISTS idx_docs_ingest_status
    ON source_documents(ingest_status, ingested_at ASC);

-- 3. 研报结构化观点与跨财年盈利预测表（用于同日历年份对齐计算 EPS Delta）
CREATE TABLE IF NOT EXISTS report_claims (
    claim_id            INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id              TEXT NOT NULL REFERENCES source_documents(doc_id) ON DELETE CASCADE,
    canonical_id        TEXT NOT NULL REFERENCES instruments(canonical_id),
    rating_norm         TEXT CHECK (rating_norm IN ('BUY', 'OVERWEIGHT', 'NEUTRAL', 'UNDERWEIGHT', 'SELL')),
    target_price        REAL,
    fy1_year            INTEGER,               -- 预测第1财年（日历年，如 2026）
    fy1_eps_est         REAL,
    fy2_year            INTEGER,               -- 预测第2财年（如 2027，供跨年切换同口径对齐）
    fy2_eps_est         REAL,
    fy3_year            INTEGER,               -- 预测第3财年（如 2028）
    fy3_eps_est         REAL,
    fy1_rev_yoy_pct     REAL,
    gross_margin_est    REAL,
    catalyst_tags_json  TEXT NOT NULL DEFAULT '[]', -- 标准化催化剂主题词列表
    catalysts_json      TEXT NOT NULL,         -- JSON array: 核心催化剂描述与预期兑现时间窗
    assumptions_json    TEXT NOT NULL,         -- JSON array: 关键经营假设（量、价、份额、费率）
    risks_json          TEXT NOT NULL,         -- JSON array: 风险提示与潜在漏洞
    provenance_json     TEXT NOT NULL,         -- JSON array: [{"page": 4, "quote": "..."}]
    compared_fy_year    INTEGER,               -- 实际用于计算 eps_delta_pct 的对齐日历年份
    eps_delta_pct       REAL,                  -- 同日历财年相对前值或近180天中位数的 EPS 变动幅度 (%)
    delta_verdict       TEXT CHECK (delta_verdict IN ('UPGRADE', 'DOWNGRADE', 'NARRATIVE_SHIFT', 'INLINE', 'INITIATION')),
    created_at          TEXT NOT NULL,
    UNIQUE (doc_id, canonical_id)
);

CREATE INDEX IF NOT EXISTS idx_claims_instrument_created
    ON report_claims(canonical_id, created_at DESC);

-- 4. 确定性日线量化特征快照表
CREATE TABLE IF NOT EXISTS market_snapshots (
    canonical_id        TEXT NOT NULL REFERENCES instruments(canonical_id),
    trade_date          TEXT NOT NULL,         -- 'YYYY-MM-DD'
    close_raw           REAL NOT NULL,
    adj_factor          REAL NOT NULL DEFAULT 1.0, -- 累计复权因子，用于检测分红送转除权跳变
    close_qfq           REAL NOT NULL,
    pct_chg             REAL NOT NULL,
    turnover_pct        REAL,                  -- 换手率 (%)
    vol_zscore_20d      REAL,                  -- 20日成交量 Z-Score
    ma20_qfq            REAL,
    ma50_qfq            REAL,
    ma200_qfq           REAL,
    ma_regime           TEXT CHECK (ma_regime IN ('BULL_ALIGN', 'BEAR_ALIGN', 'CONSOLIDATION', 'REVERSAL_WATCH')),
    rsi_14              REAL,
    atr_14              REAL,                  -- 14日真实波幅（折算回当日不复权现价尺度）
    rs_vs_bench_20d     REAL,                  -- 近20日相对基准指数超额涨跌幅 (%)
    drawdown_52w_high   REAL,                  -- 距52周前复权高点回撤 (%)
    limit_status        TEXT NOT NULL DEFAULT 'NORMAL'
                        CHECK (limit_status IN ('LIMIT_UP', 'LIMIT_DOWN', 'NORMAL')),
    signal_flags_json   TEXT NOT NULL DEFAULT '[]',
    created_at          TEXT NOT NULL,
    PRIMARY KEY (canonical_id, trade_date)
);

-- 5. 投资逻辑卡与预设证伪追踪表（Thesis Lifecycle）
CREATE TABLE IF NOT EXISTS investment_theses (
    thesis_id           TEXT PRIMARY KEY,      -- 'THESIS-CN300750-20261202'
    canonical_id        TEXT NOT NULL REFERENCES instruments(canonical_id),
    stance              TEXT NOT NULL CHECK (stance IN ('LONG', 'WATCH_PULLBACK', 'HOLD', 'TRIM', 'AVOID')),
    status              TEXT NOT NULL DEFAULT 'ACTIVE'
                    CHECK (status IN ('DRAFT', 'ACTIVE', 'TRIGGERED_STOP', 'INVALIDATED', 'CLOSED')),
    reference_price     REAL NOT NULL,         -- 建卡时基准现价（entry 区间为空时作 mid_entry 回退）
    entry_low           REAL,
    entry_high          REAL,
    target_price        REAL,                  -- LONG / WATCH_PULLBACK 必填
    stop_loss           REAL,                  -- LONG / WATCH_PULLBACK / HOLD 必填
    rr_ratio            REAL,                  -- (target_price - mid_entry) / (mid_entry - stop_loss)
    basis_adj_factor    REAL NOT NULL DEFAULT 1.0, -- 建卡/最近一次除权折算时的复权因子
    bull_thesis         TEXT NOT NULL,         -- 核心预期差逻辑（AVOID 时记录核心看空/回避理由）
    red_team_premortem  TEXT NOT NULL,         -- 逆向拷问：假设半年亏损25%（或踏空）的最可能3个死因
    kill_criteria_json  TEXT NOT NULL,         -- JSON array: 机器/周审可核验的退出或证伪条件
    supporting_docs_json TEXT NOT NULL DEFAULT '[]',
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    last_audited_at     TEXT,
    CHECK (
        stance NOT IN ('LONG', 'WATCH_PULLBACK')
        OR (
            target_price IS NOT NULL
            AND stop_loss IS NOT NULL
            AND rr_ratio IS NOT NULL
            AND stop_loss > 0
            AND COALESCE((entry_low + entry_high) / 2.0, reference_price) > stop_loss
            AND target_price > COALESCE((entry_low + entry_high) / 2.0, reference_price)
        )
    )
);

-- 6. 本地技术信号冷却账本（避免频繁打扰且不污染 pap/gate.py 指数退避状态）
CREATE TABLE IF NOT EXISTS signal_cooldowns (
    signal_key          TEXT PRIMARY KEY,      -- 如 'invest:CN:300750:RSI_BEAR_DIV'
    canonical_id        TEXT NOT NULL REFERENCES instruments(canonical_id),
    signal_name         TEXT NOT NULL,
    triggered_trade_date TEXT NOT NULL,
    cooldown_trading_days INTEGER NOT NULL DEFAULT 3,
    expires_after_count INTEGER NOT NULL DEFAULT 3,
    updated_at          TEXT NOT NULL
);
```

---

## 6. 核心流水线模块规格

### 6.1 手动 PDF 与公开源摄入（`runtime/pdf_ingest.py` & `consensus_delta.py`）
1. **阶段一：零 Token 确定性预处理（`cli.py scan-inbox` / `cli.py poll-feeds`）**：
   - 计算文件原始字节或公告载荷 SHA-256；若 `source_documents.doc_id` 已存在，直接移入归档跳过，确保重复投递零 Token 消耗。
   - **原生解析与非 AGPL 扫描件 OCR 路由**：
     - 优先使用 `pdfplumber` 逐页提取文本与结构化表格（重点捕获含“盈利预测”、“资产负债”、“毛利率”、“EPS”、“归母净利润”字样的跨页表格并转为紧凑 Markdown Table）。
     - 若前 3 页平均每页可提取有效非空白字符数 `< 80`（判定为扫描件或图片拼接 PDF），使用 `pypdfium2` 将每页按 200 DPI 渲染为 `numpy` RGB/BGR 数组，调用 `bookscan` 的本地或 `RemoteOCR` 接口完成文字识别，并将 `ocr_used` 置为 `1`。
     - 提取产物写入 `var/investment-specialist/pending/<doc_id>.md`，登记 `ingest_status = 'pending'`。若本次无任何 `pending` 文档，直接静默结束。
2. **阶段二：同财年对齐预期差计算（`cli.py ingest-claims` -> `consensus_delta.py`）**：
   - `report-interrogator` 技能读取 `pending` 文档，按 `profile/references/claim-bundle.md` 输出严格 JSON（含 `fy1_year/fy1_eps_est`、`fy2_year/fy2_eps_est`、`fy3_year/fy3_eps_est`、`catalyst_tags` 与逐字页码证据 `provenance`）。
   - **跨年报季同日历年份对齐法则（防止 FY Rollover 错判）**：
     - `consensus_delta.py` 检索该标的近 180 天内同机构前次研报（无同机构前值则取近 180 天全市场同年份预测中位数）；
     - 必须在**相同预测日历年份 $Y$**（优先取新研报的 `fy1_year`）上匹配旧研报对应的预测列（例如 4 月年报季新研报 `fy1_year=2027` 时，自动对齐旧研报中 `fy2_year=2027` 的 `fy2_eps_est`，严禁拿 `2027E` 对比 `2026E`！）；若无任何历史同年份基准，标记为 `INITIATION`。
     - 确定性判定 `delta_verdict`：
       - `eps_delta_pct >= +10.0%` 标记 `UPGRADE`；
       - `eps_delta_pct <= -10.0%` 标记 `DOWNGRADE`；
       - `|eps_delta_pct| <= 5.0%`，但标准化 `catalyst_tags` 与催化剂文本中文双字切词（CJK 2-gram）综合 Jaccard 重合度 `< 0.30` 时，自动标记 `NARRATIVE_SHIFT`（提示重点核查是否“老逻辑未兑现、悄悄换故事”）；
       - 其余标记为 `INLINE`。

### 6.2 确定性量化走势引擎（`runtime/quant_engine.py`）
输入 `DailyBar` 序列（至少 60 根 K 线，标准 260 根），先执行 `adj_factor` 除权跳变核查与在途逻辑卡价位折算，再由纯 Python 计算并生成下列标准信号标签（写入 `signal_flags_json`）：
- `MA_BULL_CROSS` / `MA_BEAR_CROSS`：`MA20_qfq` 上穿/下穿 `MA50_qfq` 且近 5 日 `MA50_qfq` 斜率为正/负。
- `VOL_BREAKOUT_UP`：当日涨幅 `>= 4.0%`、`vol_zscore_20d >= 2.0` 且 `close_qfq` 创近 20 日收盘新高。
- `HIGH_VOL_STALL`（放量滞涨警示）：`vol_zscore_20d >= 2.5`、处于近 60 日前复权价格前 `85%` 分位，但实体涨幅 `< 1.0%` 或上影线长度超过实体 2 倍。
- `RSI_BULL_DIV` / `RSI_BEAR_DIV`：`close_qfq` 创 20 日新低而 `RSI(14)` 高于前低至少 `3.0` 点（底背离），或反之（顶背离）。
- `THESIS_STOP_BREACH`：当日 `close_raw <= active_thesis.stop_loss`（已按最新 `adj_factor` 同步除权后的有效止损价，最高优先级风控信号）。
- `RS_LEADER` / `RS_LAGGARD`：`rs_vs_bench_20d >= +8.0%`（显著跑赢对应市场基准）或 `<= -8.0%`（显著跑输基准）。

### 6.3 分层门控与防退避抑制机制（`runtime/signal_gate.py`）
严格区分**本地静默过滤**与 **PAP 全局主动打扰门控（`pap/gate.py`）**，杜绝低优信号污染全局退避计数器：
1. **第一层：本地永久屏蔽与交易日冷却过滤（不调用 `pap/gate.py`）**
   - 读取 `pap.dismiss.dismissed("investment-specialist")`：若标的或主题已被用户永久屏蔽，直接静默跳过（但 `THESIS_STOP_BREACH` 硬风控除外）。
   - 查询 `ledger.sqlite` 的 `signal_cooldowns` 表：若同一技术信号键（如 `invest:CN:300750:RSI_BEAR_DIV`）距上次触发未满 3 个交易日，本地直接抑制。
   - 不满足下述 P0 / P1 条件的常规波动日与 `INLINE` 维持评级研报，仅落盘 `ledger.sqlite` 并写入 `paplog` 事件，立即返回 `NO_REPLY`，**绝不调用 `pap.gate.decide()`**。
2. **第二层：P0 级紧急放行（映射 `pap.gate.decide(..., priority=95)`，穿透 `[22:00, 08:00)` 夜间静默窗）**
   - `inbox/` 下用户手动投递的新 PDF 研报完成拆解；
   - `holding` 持仓标的触发 `THESIS_STOP_BREACH` 或巨潮高优风险公告（`立案`、`业绩预亏`、`大股东减持`）。
3. **第三层：P1 级常规异动放行（映射 `pap.gate.decide(..., priority=80)`，服从夜间免打扰窗口）**
   - `holding` / `core` 池标的触发 `UPGRADE` / `DOWNGRADE` / `NARRATIVE_SHIFT`；
   - 收盘扫描命中 `VOL_BREAKOUT_UP`、`HIGH_VOL_STALL`、`RSI_BULL_DIV`、`RSI_BEAR_DIV` 或涨跌停（`LIMIT_UP` / `LIMIT_DOWN`）。

### 6.4 投资建议与证伪闭环（`runtime/thesis_auditor.py`）
任何经 `cli.py ingest-thesis` 入库的投资建议必须通过确定性校验器：
1. **价格几何合法性与盈亏比硬门槛**：
   - 取入场中枢 $\text{MidEntry} = \frac{\text{entry\_low} + \text{entry\_high}}{2}$（若未填区间则取 `reference_price`）；
   - 当请求评级为 `LONG` 或 `WATCH_PULLBACK` 时，必须满足 $\text{Target} > \text{MidEntry} > \text{StopLoss} > 0$，否则直接抛出校验错误拒绝入库；
   - 自动计算 $RR = \frac{\text{Target} - \text{MidEntry}}{\text{MidEntry} - \text{StopLoss}}$。若请求 `LONG` 但 $RR < \text{min\_rr\_ratio}$（默认 `2.5`），`thesis_auditor.py` **在代码层强制将其降级为 `WATCH_PULLBACK`**（等待回调改善赔率）并在返回结果中标记 `downgraded_reason = "rr_below_floor"`。
2. **强制对抗性字段（Red-Team Pre-mortem）**：校验 `red_team_premortem` 非空且包含不少于 3 条独立反方证伪推演要点（例如周期见顶库存积压、竞争格局恶化导致毛利塌陷、大股东解禁洪峰）。
3. **结构化可核验证伪指标（Kill Criteria）**：每张 `ACTIVE` 逻辑卡必须包含至少 1 条机器或周审可核验的 `kill_criteria_json` 规则：
   ```json
   [
     {"type": "price_close_below", "value": 168.5, "note": "日/周收盘有效跌破前波段起涨支撑位"},
     {"type": "fundamental_metric", "metric": "gross_margin_pct", "op": "<", "value": 21.0, "window": "2027Q1"},
     {"type": "event_deadline", "by_date": "2027-03-31", "expected": "海外大客户定点公告落地"}
   ]
   ```

---

## 7. 声明式清单定义（`agents/investment-specialist/agent.yaml`）

严格遵循 `pap/v1` 规范与 `AGENTS.md` 铁律：入库清单中 `spec.enabled: false`，所有定时任务显式声明有效 `skill`（对应 `profile/skills/<skill>/SKILL.md`），纯确定性后台任务使用 `runner: command`，不含任何 `model`、`delivery_target`、`delivery_channel` 或 `delivery_account`：

```yaml
apiVersion: pap/v1
kind: Agent
metadata:
  name: investment-specialist
  description: 跨市场（A股与美股）研报边际预期差拆解、确定性量价结构扫描与可证伪投资逻辑卡追踪专员。
spec:
  enabled: false  # 在本地忽略文件 var/config/agents.yaml 中按需开启
  profile:
    name: investment-specialist
    source: profile
  capabilities:
    - web.search
    - web.read
    - local_state.write
    - proactive_message.write
  proactive:
    enabled: true
    class: ambient
    desired_jobs:
      - name: invest-inbox-scan
        schedule: "*/10 * * * *"
        timezone: Asia/Shanghai
        skill: report-interrogator
        args:
          mode: inbox
        attach_to_session: false
        delivery: user-home
        enabled: false

      - name: invest-public-feeds
        schedule: "15 8,12,18,22 * * *"
        timezone: Asia/Shanghai
        skill: report-interrogator
        args:
          mode: feeds
        attach_to_session: false
        delivery: user-home
        enabled: false

      - name: invest-cn-close-quant
        # 设于 16:05，确保科创板/创业板 15:30 盘后固定价格交易及全口径换手率结算完毕
        schedule: "5 16 * * 1-5"
        timezone: Asia/Shanghai
        skill: portfolio-doctor
        args:
          market: CN
          mode: close_scan
        attach_to_session: false
        delivery: user-home
        runner: command
        command:
          - .venv/bin/python
          - agents/investment-specialist/runtime/cli.py
          - close-scan
          - --market
          - CN
        enabled: false

      - name: invest-us-close-quant
        schedule: "30 16 * * 1-5"
        timezone: America/New_York
        skill: portfolio-doctor
        args:
          market: US
          mode: close_scan
        attach_to_session: false
        delivery: user-home
        runner: command
        command:
          - .venv/bin/python
          - agents/investment-specialist/runtime/cli.py
          - close-scan
          - --market
          - US
        enabled: false

      - name: invest-weekly-thesis-review
        schedule: "0 20 * * 0"
        timezone: Asia/Shanghai
        skill: thesis-weekly-review
        args: {}
        attach_to_session: false
        delivery: user-home
        enabled: false

      - name: invest-ledger-snapshot
        schedule: "30 3 * * *"
        timezone: Asia/Shanghai
        skill: portfolio-doctor
        args: {}
        attach_to_session: false
        delivery: local
        runner: command
        command:
          - .venv/bin/python
          - agents/investment-specialist/runtime/cli.py
          - snapshot
        enabled: false
  state:
    private:
      - ledger.sqlite
      - watchlist.yaml
      - feeds.yaml
      - inbox
      - pending
      - archive
      - snapshots
```

---

## 8. OpenClaw 技能规范（`profile/skills/`）

当用户在 `var/config/agents.yaml` 启用 `investment-specialist` 并运行 `python3 scripts/install_agents.py --apply --openclaw-home "$HOME/.openclaw"` 时，自动同步以下四个带标准 YAML frontmatter（`name`、`description`）的技能：

1. **`equity-research`**：
   - **用途**：对话中指定任意标的（如 `CN:300750` 或 `US:NVDA`），调用 `cli.py context --symbol <ID>` 一键汇总本地 `ledger.sqlite` 历史研报同财年 EPS 演变 + 最新 `market_snapshots` 确定性量价指标 + `world_lookup.py` 只读检索 `world-historian` 行业线索，生成经 `cli.py ingest-thesis` 赔率校验通过的 `Thesis Card`。
2. **`report-interrogator`**：
   - **用途**：先执行 `cli.py scan-inbox`（或 `poll-feeds`）；若无 `pending` 文档立即输出 `NO_REPLY` 零空转退出；若有新研报/招股书，执行“脱水拷问”——抽取跨财年盈利预测写入 `cli.py ingest-claims`，列出【3 个最脆弱的盈利假设】、【同财年共识预期差（`UPGRADE` / `DOWNGRADE` / `NARRATIVE_SHIFT`）】以及【上下游可交叉验证的先行指标】。
3. **`portfolio-doctor`**：
   - **用途**：读取 `watchlist.yaml` 中的 `holding` 持仓、`fx_rates_to_cny` 参考汇率与最新 `market_snapshots`，按单市场原币与折算本币双口径计算申万/GICS 行业暴露集中度、单票 `2 * ATR` 潜在组合回撤百分比，识别长期跑输基准（`RS_LAGGARD`）且基本面预期下修的滞涨仓位。
4. **`thesis-weekly-review`**：
   - **用途**：周日调用 `cli.py audit-theses` 扫描所有 `ACTIVE` 逻辑卡，核对价格止损、基本面兑现期限（`event_deadline`）及 `world-historian` 行业逆风事件，输出周度逻辑存续/证伪复盘简报。

---

## 9. 安全防泄漏与测试验收标准（Acceptance Criteria）

### 9.1 发布与隐私防线（`scripts/check_release.py`）
在入库前必须确保 `python3 scripts/check_release.py` 零告警通过：
- `agents/investment-specialist/` 与 `tests/` 下不包含任何真实个人持仓账本、硬编码 `/home/<user>` 路径、推送目标 `ou_...` 或私有模型路由；
- `config/agents.example.yaml` 增补 `investment-specialist: {enabled: false}`，并在 `README.md` 与 `tests/test_cli.py`（`test_validate_json_output`）中同步登记 `investment-specialist`。

### 9.2 离线确定性测试矩阵（`tests/test_investment_specialist.py`）
`make test` 必须在**完全断网、无外部 API Key、未安装重型在线行情包、无真实 `var/` 配置**的干净环境下 100% 通过：
1. **Schema 与幂等迁移测试**：临时目录初始化 `ledger.sqlite`，验证 `0001_initial_ledger.sql` 重复迁移幂等、SHA-256 研报重复投递零新增跳过。
2. **A股/美股涨跌停与除权防误报测试**：
   - 验证主板普通股（`10%`）、主板 `*ST`（`5%`）、创业板 `ST`（仍为 `20%`）、北交所（`30%`）及低价股 `0.01` 元分位四舍五入涨跌停判定准确；
   - 构造持仓股 10 转 10 除权日场景（`close_raw` 减半、`adj_factor` 翻倍），断言在途 `ACTIVE` 逻辑卡止损价自动按复权比例折算，**绝不误触发 `THESIS_STOP_BREACH`**。
3. **量化引擎精度测试**：给定固定 120 日 OHLCV 数组，断言 `ATR(14)`、`RSI(14)`、`vol_zscore_20d`、`VOL_BREAKOUT_UP` 与真实破位场景下的 `THESIS_STOP_BREACH` 输出与手工基准值一致。
4. **跨财年同口径预期差与盈亏比硬拦截测试**：
   - 构造年报季基准年切换夹具：旧研报 `2026E=2.00, 2027E=2.80`，新研报切换基准年为 `fy1_year=2027, fy1_eps_est=2.50`，断言 `consensus_delta.py` 精准对齐 `2027E` 算出 `-10.71%` 并打标 `DOWNGRADE`（而非错拿 `2.50 vs 2.00` 判为 `UPGRADE`）；
   - 输入 `entry=100, target=115, stop=90`（`rr_ratio=1.5 < 2.5`），断言 `thesis_auditor` 强制将 `LONG` 降级为 `WATCH_PULLBACK`；输入 `stop >= entry` 时断言直接拦截报错。
5. **分层门控与防退避污染测试**：
   - 构造连续 5 个平淡交易日与 `INLINE` 研报，断言 `signal_gate` 本地静默拦截，且 `pap/gate.py` 的 `attempts` 拒绝退避计数保持 `0` 新增；
   - 构造同一技术信号 3 个交易日内重复出现被 `signal_cooldowns` 抑制，而持仓触发 `THESIS_STOP_BREACH` 时立即以 `priority=95` 穿透夜间静默窗放行。
6. **平台集成校验**：
   - `.venv/bin/pap validate`（含 `tests/test_cli.py`）通过；
   - `.venv/bin/pap tick --dry-run` 正常识别；
   - `python3 scripts/install_agents.py --list-only` 正确识别 4 个新增 Skills 且 frontmatter 合法。

---

## 10. 分阶段实施路线（Rollout Plan）

- **Milestone 1（底座与确定性引擎）**：落盘 `agent.yaml`、`0001_initial_ledger.sql`、`db.py`、`quant_engine.py`、`cn_market.py`（日线、复权因子与分板块涨跌停）及离线单测。
- **Milestone 2（双通道摄入与精准门控）**：实现 `pdf_ingest.py`（`pdfplumber` + `pypdfium2` + `bookscan` RemoteOCR fallback）、巨潮/RSS 采集、`consensus_delta.py`（跨财年同口径对齐）与 `signal_gate.py`。
- **Milestone 3（逻辑闭环与交互技能）**：实现 `thesis_auditor.py`、`world_lookup.py`、`cli.py` 与 `profile/skills/` 下全部 4 个 `SKILL.md` 及参考契约文档。
- **Milestone 4（Phase 2 美股激活）**：补齐 `us_market.py` 的 `yfinance` 行情与 SEC EDGAR `10-K`/`10-Q`/`8-K` 解析器，按需在本地 `var/config/agents.yaml` 开启对应任务。
