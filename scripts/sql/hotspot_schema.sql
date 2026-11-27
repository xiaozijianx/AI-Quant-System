-- 题材识别 Agent 结果表
-- 维护: services/hotspot/
-- 说明:
--   dragon_daily_hotspot       每日热点主表 (一个热点一行)
--   dragon_daily_hotspot_stock 热点成分股 (一只股票可归多个题材, 主归属唯一)

CREATE TABLE IF NOT EXISTS dragon_daily_hotspot (
    trade_date      DATE            NOT NULL,
    topic_id        VARCHAR(32)     NOT NULL,
    topic_name      VARCHAR(64)     NOT NULL,
    parent_theme    VARCHAR(64)     NOT NULL DEFAULT '',
    narrative       TEXT            NOT NULL DEFAULT '',
    rank            INT             NOT NULL DEFAULT 0,
    stock_count     INT             NOT NULL DEFAULT 0,
    max_board       INT             NOT NULL DEFAULT 0,
    weighted_score  NUMERIC(10,2)   NOT NULL DEFAULT 0,
    confidence      NUMERIC(3,2)    NOT NULL DEFAULT 0,
    evidence        TEXT            NOT NULL DEFAULT '[]',
    status          VARCHAR(16)     NOT NULL DEFAULT 'draft',
    created_at      TIMESTAMP       NOT NULL DEFAULT NOW(),
    PRIMARY KEY (trade_date, topic_id)
);

COMMENT ON TABLE dragon_daily_hotspot IS '题材识别: 每日热点主线';
COMMENT ON COLUMN dragon_daily_hotspot.topic_id IS '当日编号, 如 20261022-01';
COMMENT ON COLUMN dragon_daily_hotspot.narrative IS '一句话驱动逻辑';
COMMENT ON COLUMN dragon_daily_hotspot.weighted_score IS '成分股板数价值之和';
COMMENT ON COLUMN dragon_daily_hotspot.evidence IS '当日新闻证据 JSON 数组';
COMMENT ON COLUMN dragon_daily_hotspot.status IS 'draft/confirmed/rejected';

CREATE TABLE IF NOT EXISTS dragon_daily_hotspot_stock (
    trade_date      DATE            NOT NULL,
    topic_id        VARCHAR(32)     NOT NULL,
    stock_code      VARCHAR(16)     NOT NULL,
    stock_name      VARCHAR(32)     NOT NULL DEFAULT '',
    sub_direction   VARCHAR(64)     NOT NULL DEFAULT '',
    board           INT             NOT NULL DEFAULT 1,
    confidence      NUMERIC(3,2)    NOT NULL DEFAULT 0,
    reason          TEXT            NOT NULL DEFAULT '',
    is_primary      BOOLEAN         NOT NULL DEFAULT TRUE,
    created_at      TIMESTAMP       NOT NULL DEFAULT NOW(),
    PRIMARY KEY (trade_date, stock_code, topic_id)
);

COMMENT ON TABLE dragon_daily_hotspot_stock IS '题材识别: 热点成分股归属 (一股可多题材, is_primary 标主归属)';
COMMENT ON COLUMN dragon_daily_hotspot_stock.sub_direction IS '子题材, 如 减速器/灵巧手/CPO';
COMMENT ON COLUMN dragon_daily_hotspot_stock.reason IS '归类理由';
COMMENT ON COLUMN dragon_daily_hotspot_stock.is_primary IS '是否该股的主归属题材';

CREATE INDEX IF NOT EXISTS idx_hotspot_date
    ON dragon_daily_hotspot (trade_date);
CREATE INDEX IF NOT EXISTS idx_hotspot_stock_topic
    ON dragon_daily_hotspot_stock (trade_date, topic_id);
