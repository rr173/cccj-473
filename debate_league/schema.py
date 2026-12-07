"""SQLite schema：登记、回避关系、分配、评分、追加签章、学校确认、审计。

设计要点
--------
1. 所有历史实际提交都保留在 ``scores`` 中，作废只改 ``status='voided'`` 并记录
   原因，绝不删除（"历史实际提交不回绝"）。
2. ``seals`` 为追加存证表，并用触发器禁止 UPDATE/DELETE，保证已送出签章的
   原值与时间可追溯。
3. 有效分上有部分唯一索引：同一分项同一队同一评委最多一条有效分；作废后
   允许补评新行。
"""

SCHEMA_SQL = r"""
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS schools (
    id      INTEGER PRIMARY KEY,
    code    TEXT NOT NULL UNIQUE,
    name    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS debates (
    id                    INTEGER PRIMARY KEY,
    code                  TEXT NOT NULL UNIQUE,
    title                 TEXT NOT NULL,
    scheduled_at          TEXT NOT NULL,
    -- 配置数 N：每队每项至少 N 名独立评委；每个分项至少 N 份成对评分
    quorum                INTEGER NOT NULL CHECK (quorum >= 1),
    paired_quorum         INTEGER NOT NULL CHECK (paired_quorum >= 1),
    -- 同一名评委最多评 N 个分项（可单独配置，默认等于 quorum）
    max_items_per_judge   INTEGER NOT NULL CHECK (max_items_per_judge >= 1),
    created_at            TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS teams (
    id          INTEGER PRIMARY KEY,
    debate_id   INTEGER NOT NULL REFERENCES debates(id) ON DELETE RESTRICT,
    side        TEXT NOT NULL CHECK (side IN ('A', 'B')),
    school_id   INTEGER NOT NULL REFERENCES schools(id),
    name        TEXT NOT NULL,
    UNIQUE (debate_id, side),
    UNIQUE (debate_id, school_id)
);

-- 预先登记的两队实际辩手（回避图中也可作为当事人节点）
CREATE TABLE IF NOT EXISTS debaters (
    id            INTEGER PRIMARY KEY,
    team_id       INTEGER NOT NULL REFERENCES teams(id) ON DELETE RESTRICT,
    name          TEXT NOT NULL,
    registered_at TEXT NOT NULL,
    UNIQUE (team_id, name)
);

CREATE TABLE IF NOT EXISTS judges (
    id            INTEGER PRIMARY KEY,
    debate_id     INTEGER NOT NULL REFERENCES debates(id) ON DELETE RESTRICT,
    name          TEXT NOT NULL,
    school_id     INTEGER REFERENCES schools(id),  -- 登记所属学校；NULL=暂未登记
    registered_at TEXT NOT NULL,
    UNIQUE (debate_id, name)
);

CREATE TABLE IF NOT EXISTS items (
    id         INTEGER PRIMARY KEY,
    debate_id  INTEGER NOT NULL REFERENCES debates(id) ON DELETE RESTRICT,
    code       TEXT NOT NULL,
    name       TEXT NOT NULL,
    sort_order INTEGER NOT NULL DEFAULT 0,
    max_score  INTEGER NOT NULL DEFAULT 100 CHECK (max_score > 0),
    UNIQUE (debate_id, code)
);

-- 回避关系边。当事人可以是评委/辩手/学校；
-- relation='association' 表示同回避关联组（传递闭包）；
-- relation='affiliation' 表示评委与学校的隶属（同校回避，整场失效）。
-- effective_from='pre_match' 表示迟到申报但明确自赛前生效。
CREATE TABLE IF NOT EXISTS recusal_links (
    id             INTEGER PRIMARY KEY,
    debate_id      INTEGER NOT NULL REFERENCES debates(id) ON DELETE RESTRICT,
    party_a_kind   TEXT NOT NULL CHECK (party_a_kind IN ('judge','debater','school')),
    party_a_id     INTEGER NOT NULL,
    party_b_kind   TEXT NOT NULL CHECK (party_b_kind IN ('judge','debater','school')),
    party_b_id     INTEGER NOT NULL,
    relation       TEXT NOT NULL DEFAULT 'association'
                   CHECK (relation IN ('association','affiliation')),
    declared_at    TEXT NOT NULL,
    effective_from TEXT NOT NULL DEFAULT 'pre_match'
                   CHECK (effective_from IN ('pre_match','declaration')),
    note           TEXT,
    processed_at   TEXT,
    UNIQUE (debate_id, party_a_kind, party_a_id, party_b_kind, party_b_id)
);

CREATE TABLE IF NOT EXISTS assignments (
    id            INTEGER PRIMARY KEY,
    debate_id     INTEGER NOT NULL REFERENCES debates(id) ON DELETE RESTRICT,
    item_id       INTEGER NOT NULL REFERENCES items(id) ON DELETE RESTRICT,
    judge_id      INTEGER NOT NULL REFERENCES judges(id) ON DELETE RESTRICT,
    source        TEXT NOT NULL DEFAULT 'regular'
                  CHECK (source IN ('regular','makeup','onsite')),
    status        TEXT NOT NULL DEFAULT 'active'
                  CHECK (status IN ('active','replaced')),
    assigned_at   TEXT NOT NULL,
    replaced_at   TEXT,
    replace_reason TEXT,
    UNIQUE (item_id, judge_id)
);

CREATE TABLE IF NOT EXISTS scores (
    id            INTEGER PRIMARY KEY,
    debate_id     INTEGER NOT NULL REFERENCES debates(id) ON DELETE RESTRICT,
    item_id       INTEGER NOT NULL REFERENCES items(id) ON DELETE RESTRICT,
    team_id       INTEGER NOT NULL REFERENCES teams(id) ON DELETE RESTRICT,
    judge_id      INTEGER NOT NULL REFERENCES judges(id) ON DELETE RESTRICT,
    score         INTEGER NOT NULL CHECK (score >= 0),
    source        TEXT NOT NULL DEFAULT 'original'
                  CHECK (source IN ('original','makeup')),
    submitted_at  TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'valid'
                  CHECK (status IN ('valid','voided')),
    voided_at     TEXT,
    void_reason   TEXT CHECK (void_reason IS NULL OR
                  void_reason IN ('same_school_recusal',
                                 'recusal_group_collision',
                                 'manual')),
    void_group_id TEXT
);

-- 同一分项同一队同一评委至多一条有效分；作废行保留，补评可另起新行。
CREATE UNIQUE INDEX IF NOT EXISTS ux_scores_active
    ON scores(item_id, team_id, judge_id) WHERE status = 'valid';

-- 已送出的签章：只追加，不可改、不可删。
CREATE TABLE IF NOT EXISTS seals (
    id               INTEGER PRIMARY KEY,
    debate_id        INTEGER NOT NULL REFERENCES debates(id) ON DELETE RESTRICT,
    seal_no          INTEGER NOT NULL,
    sealed_at        TEXT NOT NULL,
    chair_name       TEXT NOT NULL,
    winner_side      TEXT CHECK (winner_side IN ('A','B','tie')),
    winner_team_id   INTEGER REFERENCES teams(id),
    snapshot_json    TEXT NOT NULL,
    content_digest   TEXT NOT NULL,
    note             TEXT,
    UNIQUE (debate_id, seal_no)
);

CREATE TRIGGER IF NOT EXISTS trg_seals_no_update
BEFORE UPDATE ON seals
BEGIN
    SELECT RAISE(ABORT, 'seals are append-only: 已送出签章禁止修改');
END;

CREATE TRIGGER IF NOT EXISTS trg_seals_no_delete
BEFORE DELETE ON seals
BEGIN
    SELECT RAISE(ABORT, 'seals are append-only: 已送出签章禁止删除');
END;

-- 不同学校分别确认“本队已看到的当前裁决”。
CREATE TABLE IF NOT EXISTS verdict_confirmations (
    id            INTEGER PRIMARY KEY,
    debate_id     INTEGER NOT NULL REFERENCES debates(id) ON DELETE RESTRICT,
    school_id     INTEGER NOT NULL REFERENCES schools(id),
    seal_id       INTEGER REFERENCES seals(id),
    seen_digest   TEXT NOT NULL,
    viewer_name   TEXT NOT NULL,
    confirmed_at  TEXT NOT NULL,
    note          TEXT,
    UNIQUE (debate_id, school_id, seal_id)
);

CREATE TABLE IF NOT EXISTS audit_log (
    id          INTEGER PRIMARY KEY,
    debate_id   INTEGER,
    at          TEXT NOT NULL,
    actor       TEXT,
    action      TEXT NOT NULL,
    detail_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_scores_debate_item ON scores(debate_id, item_id);
CREATE INDEX IF NOT EXISTS idx_assign_item ON assignments(item_id);
CREATE INDEX IF NOT EXISTS idx_audit_debate ON audit_log(debate_id, id);
"""


def init_schema(conn) -> None:
    """在给定 sqlite3 连接上幂等建表/触发器。"""
    conn.executescript(SCHEMA_SQL)
    conn.commit()
