-- 展灯管理：灯况、时钟、照度账（SQLite）

-- 演练时钟：全馆唯一一行（id=1），单位为整数分钟
CREATE TABLE IF NOT EXISTS clock (
    id      INTEGER PRIMARY KEY CHECK (id = 1),
    now_min INTEGER NOT NULL DEFAULT 0
);

-- 展柜
CREATE TABLE IF NOT EXISTS display_case (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    name   TEXT NOT NULL UNIQUE
);

-- 展品：limit_lux_min 为累计曝光上限（勒克斯·分钟）
CREATE TABLE IF NOT EXISTS exhibit (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT NOT NULL UNIQUE,
    limit_lux_min INTEGER NOT NULL CHECK (limit_lux_min > 0),
    case_id       INTEGER REFERENCES display_case(id),
    used_total    INTEGER NOT NULL DEFAULT 0
);

-- 亮灯记录（一次开灯到熄灯为一段区间，区间永不被改写位移）
-- 进行中：settled = 0，end_min 存放“计划熄灯时刻”（空柜为 NULL）
-- 已结束：settled = 1，end_min 为实际熄灯时刻
CREATE TABLE IF NOT EXISTS light_session (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id       INTEGER NOT NULL REFERENCES display_case(id),
    lux           INTEGER NOT NULL CHECK (lux > 0),
    start_min     INTEGER NOT NULL,
    end_min       INTEGER,
    end_reason    TEXT,
    auto_ended    INTEGER NOT NULL DEFAULT 0,
    settled       INTEGER NOT NULL DEFAULT 0
);

-- 移柜流水：exhibit 在 at_min 时刻进入 case_id（case_id 为 NULL 表示移出）
CREATE TABLE IF NOT EXISTS movement (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    exhibit_id INTEGER NOT NULL REFERENCES exhibit(id),
    case_id    INTEGER REFERENCES display_case(id),
    at_min     INTEGER NOT NULL
);

-- 更正记录：只追加，原亮灯区间保持不变
CREATE TABLE IF NOT EXISTS correction (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL REFERENCES light_session(id),
    old_lux    INTEGER NOT NULL,
    new_lux    INTEGER NOT NULL,
    at_min     INTEGER NOT NULL
);

-- 照度账：每次结算/更正按展品整体用量追加一行，不逐分钟记账
CREATE TABLE IF NOT EXISTS usage_record (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id         INTEGER NOT NULL REFERENCES light_session(id),
    exhibit_id         INTEGER NOT NULL REFERENCES exhibit(id),
    present_minutes    INTEGER NOT NULL,
    lux                INTEGER NOT NULL,
    delta_lux_min      INTEGER NOT NULL,
    correction_id      INTEGER REFERENCES correction(id),
    at_min             INTEGER NOT NULL
);

-- ---------------------------------------------------------------- 盘点改位
-- 盘点单：一个时刻最多一张进行中（status = open）
CREATE TABLE IF NOT EXISTS inventory_round (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    opened_at_min    INTEGER NOT NULL,
    status           TEXT NOT NULL DEFAULT 'open',  -- open / confirmed / abandoned
    confirmed_at_min INTEGER,
    matched_count    INTEGER NOT NULL DEFAULT 0,
    relocated_count  INTEGER NOT NULL DEFAULT 0,
    pending_count    INTEGER NOT NULL DEFAULT 0
);

-- 本轮纳入盘点的展柜及该柜清点状态。
-- observed_move_seq：提交清点时的移柜流水最大 id；此后该柜有展品进出即失效。
CREATE TABLE IF NOT EXISTS inventory_case (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    round_id          INTEGER NOT NULL REFERENCES inventory_round(id),
    case_id           INTEGER NOT NULL REFERENCES display_case(id),
    observed          INTEGER NOT NULL DEFAULT 0,
    observed_at_min   INTEGER,
    observed_move_seq INTEGER NOT NULL DEFAULT 0,
    UNIQUE(round_id, case_id)
);

-- 逐柜提交的实见展品（空柜也以 observed=1 表示已确认，不产生本表行）
CREATE TABLE IF NOT EXISTS inventory_obs (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    round_id   INTEGER NOT NULL REFERENCES inventory_round(id),
    case_id    INTEGER NOT NULL REFERENCES display_case(id),
    exhibit_id INTEGER NOT NULL REFERENCES exhibit(id),
    UNIQUE(round_id, case_id, exhibit_id)
);

-- 确认结果：已改位的展品
CREATE TABLE IF NOT EXISTS inventory_relocation (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    round_id     INTEGER NOT NULL REFERENCES inventory_round(id),
    exhibit_id   INTEGER NOT NULL REFERENCES exhibit(id),
    from_case_id INTEGER REFERENCES display_case(id),
    to_case_id   INTEGER NOT NULL REFERENCES display_case(id),
    at_min       INTEGER NOT NULL
);

-- 确认结果：待核展品（保留原柜位）
CREATE TABLE IF NOT EXISTS inventory_pending (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    round_id     INTEGER NOT NULL REFERENCES inventory_round(id),
    exhibit_id   INTEGER NOT NULL REFERENCES exhibit(id),
    reason       TEXT NOT NULL,   -- unseen / multi_case / origin_outside
    kept_case_id INTEGER REFERENCES display_case(id),
    detail       TEXT
);

CREATE INDEX IF NOT EXISTS idx_session_case ON light_session(case_id, auto_ended);
CREATE INDEX IF NOT EXISTS idx_move_exhibit ON movement(exhibit_id, at_min);
CREATE INDEX IF NOT EXISTS idx_move_exhibit_id ON movement(exhibit_id, id);
CREATE INDEX IF NOT EXISTS idx_usage_exhibit ON usage_record(exhibit_id);
CREATE INDEX IF NOT EXISTS idx_inv_case_round ON inventory_case(round_id, case_id);
CREATE INDEX IF NOT EXISTS idx_inv_obs_round ON inventory_obs(round_id, exhibit_id);
CREATE INDEX IF NOT EXISTS idx_inv_round_status ON inventory_round(status);
