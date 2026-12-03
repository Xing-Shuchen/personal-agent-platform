-- 0001_initial_ledger.sql — investment-specialist 核心投研状态库初始 Schema。
-- PRAGMA 由 runtime/db.py 在连接层统一施加（WAL / synchronous=NORMAL / foreign_keys=ON）；
-- 迁移器会跳过脚本中的 PRAGMA 行，保证在事务内重复迁移幂等。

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
