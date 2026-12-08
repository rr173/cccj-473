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

-- ============================================================ 淘汰杯赛
-- 杯赛：每校一队、队数为 2 的整数次幂（>=4），按对阵位置建淘汰树。
-- 实辩（debates）通过 cup_fixture_debates 接入对阵；一场实辩一生只能
-- 接入一次（含退出后也不得再次用于杯赛）。

CREATE TABLE IF NOT EXISTS cups (
    id          INTEGER PRIMARY KEY,
    code        TEXT NOT NULL UNIQUE,
    name        TEXT NOT NULL,
    team_count  INTEGER NOT NULL CHECK (team_count >= 4),
    created_at  TEXT NOT NULL
);

-- 参赛席位：position 为首轮对阵位置（0-based），每校在同一杯赛中至多一队。
CREATE TABLE IF NOT EXISTS cup_entrants (
    id          INTEGER PRIMARY KEY,
    cup_id      INTEGER NOT NULL REFERENCES cups(id) ON DELETE RESTRICT,
    position    INTEGER NOT NULL,
    school_id   INTEGER NOT NULL REFERENCES schools(id),
    UNIQUE (cup_id, position),
    UNIQUE (cup_id, school_id)
);

-- 对阵：首轮席位直接指向 entrant position；之后轮次指向前置对阵。
CREATE TABLE IF NOT EXISTS cup_fixtures (
    id                        INTEGER PRIMARY KEY,
    cup_id                    INTEGER NOT NULL REFERENCES cups(id) ON DELETE RESTRICT,
    round_no                  INTEGER NOT NULL CHECK (round_no >= 1),
    position                  INTEGER NOT NULL CHECK (position >= 0),
    slot_a_entrant            INTEGER,
    slot_b_entrant            INTEGER,
    slot_a_predecessor_id     INTEGER REFERENCES cup_fixtures(id),
    slot_b_predecessor_id     INTEGER REFERENCES cup_fixtures(id),
    UNIQUE (cup_id, round_no, position)
);

CREATE INDEX IF NOT EXISTS idx_cup_fixtures_cup ON cup_fixtures(cup_id, round_no, position);

-- 对阵接入的实辩（当前在用 active / 因上游换胜者退出 withdrawn）。
-- UNIQUE(debate_id)：实辩一旦用于杯赛（哪怕已退出）不得再次接入。
CREATE TABLE IF NOT EXISTS cup_fixture_debates (
    id                 INTEGER PRIMARY KEY,
    cup_id             INTEGER NOT NULL REFERENCES cups(id) ON DELETE RESTRICT,
    fixture_id         INTEGER NOT NULL REFERENCES cup_fixtures(id) ON DELETE RESTRICT,
    debate_id          INTEGER NOT NULL REFERENCES debates(id) ON DELETE RESTRICT,
    slot_a_school_id   INTEGER NOT NULL REFERENCES schools(id),
    slot_b_school_id   INTEGER NOT NULL REFERENCES schools(id),
    status             TEXT NOT NULL CHECK (status IN ('active', 'withdrawn')),
    attached_at        TEXT NOT NULL,
    withdrawn_at       TEXT,
    withdraw_reason    TEXT,
    UNIQUE (debate_id)
);

-- 同一对阵同时只能有一场在用实辩。
CREATE UNIQUE INDEX IF NOT EXISTS ux_cup_fixture_active
    ON cup_fixture_debates(fixture_id) WHERE status = 'active';

-- 主持人明确采用的裁决（基于签章）。每次采用一行，状态机记录暂停/恢复/作废。
CREATE TABLE IF NOT EXISTS cup_adoptions (
    id                        INTEGER PRIMARY KEY,
    cup_id                    INTEGER NOT NULL REFERENCES cups(id) ON DELETE RESTRICT,
    fixture_id                INTEGER NOT NULL REFERENCES cup_fixtures(id) ON DELETE RESTRICT,
    debate_id                 INTEGER NOT NULL REFERENCES debates(id) ON DELETE RESTRICT,
    seal_id                   INTEGER NOT NULL REFERENCES seals(id) ON DELETE RESTRICT,
    seal_no                   INTEGER NOT NULL,
    winner_side               TEXT NOT NULL CHECK (winner_side IN ('A', 'B')),
    winner_school_id          INTEGER NOT NULL REFERENCES schools(id),
    winner_entrant_position   INTEGER NOT NULL,
    -- 采用时刻有效分集合的指纹；后续凭它判定“有效分作废/新增”。
    score_fingerprint         TEXT NOT NULL,
    adopted_at                TEXT NOT NULL,
    state                     TEXT NOT NULL CHECK (state IN (
                                  'effective',
                                  'self_suspended',
                                  'upstream_suspended',
                                  'restored_same_winner',
                                  'superseded_winner_changed',
                                  'invalidated_downstream')),
    replaced_by_adoption_id   INTEGER REFERENCES cup_adoptions(id)
);

CREATE INDEX IF NOT EXISTS idx_cup_adoptions_fixture ON cup_adoptions(fixture_id, id);

-- 暂停记录：origin 为分数变动的裁决本身，affected 为被暂停的裁决
-- （下游传播时 affected != origin）。多处暂停各自独立开合。
CREATE TABLE IF NOT EXISTS cup_suspensions (
    id                     INTEGER PRIMARY KEY,
    cup_id                 INTEGER NOT NULL REFERENCES cups(id) ON DELETE RESTRICT,
    origin_adoption_id     INTEGER NOT NULL REFERENCES cup_adoptions(id) ON DELETE RESTRICT,
    affected_adoption_id   INTEGER NOT NULL REFERENCES cup_adoptions(id) ON DELETE RESTRICT,
    affected_fixture_id    INTEGER NOT NULL REFERENCES cup_fixtures(id) ON DELETE RESTRICT,
    reason_code            TEXT NOT NULL,
    detail_json            TEXT,
    status                 TEXT NOT NULL CHECK (status IN ('open', 'restored', 'withdrawn')),
    opened_at              TEXT NOT NULL,
    resolved_at            TEXT,
    resolution_json        TEXT
);

-- 同一来源对同一裁决至多保留一条未结束暂停。
CREATE UNIQUE INDEX IF NOT EXISTS ux_cup_suspension_open
    ON cup_suspensions(origin_adoption_id, affected_adoption_id)
    WHERE status = 'open';

CREATE INDEX IF NOT EXISTS idx_cup_suspensions_affected
    ON cup_suspensions(affected_adoption_id, status);
CREATE INDEX IF NOT EXISTS idx_cup_suspensions_origin
    ON cup_suspensions(origin_adoption_id, status);

-- ============================================================ 场地管理与排场
-- 房间全局登记：同一房间统筹所有“启用场地管理”的杯赛（跨杯冲突在排场所见即所得）。
CREATE TABLE IF NOT EXISTS venue_rooms (
    id          INTEGER PRIMARY KEY,
    code        TEXT NOT NULL UNIQUE,
    name        TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    note        TEXT
);

-- 杯赛场地管理开关：只有显式启用的杯赛走预约/清场/现场放行闸门；
-- 未启用杯赛完全沿用原 open_cup_fixture 流程。
CREATE TABLE IF NOT EXISTS cup_venue_settings (
    cup_id       INTEGER PRIMARY KEY REFERENCES cups(id) ON DELETE RESTRICT,
    enabled_at   TEXT NOT NULL,
    enabled_by   TEXT,
    note         TEXT
);

-- 各对阵可录入的备选时段：一行 = 某房间在 UTC [start_utc, end_utc) 的一个可用窗口
-- （含起点、不含终点）。录入后只作为排场候选，不直接构成预约。
CREATE TABLE IF NOT EXISTS cup_fixture_slots (
    id         INTEGER PRIMARY KEY,
    cup_id     INTEGER NOT NULL REFERENCES cups(id) ON DELETE RESTRICT,
    fixture_id INTEGER NOT NULL REFERENCES cup_fixtures(id) ON DELETE RESTRICT,
    room_id    INTEGER NOT NULL REFERENCES venue_rooms(id) ON DELETE RESTRICT,
    start_utc  TEXT NOT NULL,
    end_utc    TEXT NOT NULL,
    created_at TEXT NOT NULL,
    note       TEXT,
    UNIQUE (fixture_id, room_id, start_utc, end_utc)
);

CREATE INDEX IF NOT EXISTS idx_cup_fixture_slots_fixture
    ON cup_fixture_slots(fixture_id);
CREATE INDEX IF NOT EXISTS idx_cup_fixture_slots_room_time
    ON cup_fixture_slots(room_id, start_utc);

-- 临时封场登记：房间在 [start_utc, end_utc) 封闭；登记本身追加保留。
CREATE TABLE IF NOT EXISTS venue_closures (
    id            INTEGER PRIMARY KEY,
    room_id       INTEGER NOT NULL REFERENCES venue_rooms(id) ON DELETE RESTRICT,
    start_utc     TEXT NOT NULL,
    end_utc       TEXT NOT NULL,
    reason        TEXT,
    actor         TEXT,
    registered_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_venue_closures_room_time
    ON venue_closures(room_id, start_utc);

-- 封场登记瞬间受影响的“封场前最后通知”预约快照，
-- 供修订时按封场前位置精确计算改动数（之后的修订不覆盖该基线）。
CREATE TABLE IF NOT EXISTS venue_closure_impacts (
    id              INTEGER PRIMARY KEY,
    closure_id      INTEGER NOT NULL REFERENCES venue_closures(id) ON DELETE RESTRICT,
    room_id         INTEGER NOT NULL REFERENCES venue_rooms(id) ON DELETE RESTRICT,
    cup_id          INTEGER NOT NULL REFERENCES cups(id) ON DELETE RESTRICT,
    fixture_id      INTEGER NOT NULL REFERENCES cup_fixtures(id) ON DELETE RESTRICT,
    reservation_id  INTEGER NOT NULL REFERENCES venue_reservations(id) ON DELETE RESTRICT,
    snapshot_json   TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    UNIQUE (closure_id, reservation_id)
);

-- 预约/占场台账（版本链只追加新版本，旧行只改状态与 is_current，不删除）：
--   notified   最新通知、尚未开赛（修订被新通知替换 → superseded；本次排不下 → retracted）
--   in_use     已现场开赛：已接入实辩并占用房间，锁定不可移动
--   cleared    场务按该场实际实辩确认清场（历史安排）
--   superseded 修订时被新通知替换的未开赛旧通知（历史安排）
--   retracted  本次修订未能排下而撤回的旧通知（对阵转为待排，历史仍可查）
CREATE TABLE IF NOT EXISTS venue_reservations (
    id                       INTEGER PRIMARY KEY,
    cup_id                   INTEGER NOT NULL REFERENCES cups(id) ON DELETE RESTRICT,
    fixture_id               INTEGER NOT NULL REFERENCES cup_fixtures(id) ON DELETE RESTRICT,
    slot_id                  INTEGER REFERENCES cup_fixture_slots(id) ON DELETE SET NULL,
    room_id                  INTEGER NOT NULL REFERENCES venue_rooms(id) ON DELETE RESTRICT,
    start_utc                TEXT NOT NULL,
    end_utc                  TEXT NOT NULL,
    version                  INTEGER NOT NULL,
    state                    TEXT NOT NULL CHECK (state IN (
                                 'notified', 'in_use', 'cleared',
                                 'superseded', 'retracted')),
    -- 每个对阵至多一条“最新通知”
    is_current               INTEGER NOT NULL DEFAULT 1 CHECK (is_current IN (0, 1)),
    notified_at              TEXT NOT NULL,
    notified_by              TEXT,
    plan_batch_id            TEXT,
    change_from_reservation_id INTEGER REFERENCES venue_reservations(id),
    -- 现场开赛：一次开赛同时接入实辩（cup_fixture_debates）并占用房间
    debate_id                INTEGER REFERENCES debates(id) ON DELETE RESTRICT,
    link_id                  INTEGER REFERENCES cup_fixture_debates(id) ON DELETE RESTRICT,
    opened_at                TEXT,
    opened_by                TEXT,
    -- 清场只认场务对“本预约对应的实际实辩”的确认；暂停/签章/退赛/时段结束均不写入
    cleared_at               TEXT,
    cleared_by               TEXT,
    clear_note               TEXT,
    UNIQUE (fixture_id, version)
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_venue_reservation_current
    ON venue_reservations(fixture_id) WHERE is_current = 1;
CREATE INDEX IF NOT EXISTS idx_venue_reservation_room_time
    ON venue_reservations(room_id, start_utc);
CREATE INDEX IF NOT EXISTS idx_venue_reservation_fixture
    ON venue_reservations(fixture_id, id);
CREATE INDEX IF NOT EXISTS idx_venue_reservation_debate
    ON venue_reservations(debate_id);
CREATE INDEX IF NOT EXISTS idx_venue_reservation_occupancy
    ON venue_reservations(room_id, cleared_at)
    WHERE opened_at IS NOT NULL AND cleared_at IS NULL;

-- ============================================================ 劳务费结算
-- 全部金额一律以整数分（cents）存储与计算，绝不使用浮点。
-- 业务链路：资助款（可追加拨付额度）→ 实辩结算配置（一笔资助款 + 每份成对
-- 评分费率）→ 评委登记行关联收款人编号 → 当前有效成对评分派生应得费用 →
-- 批次按资助款分别分配 → 同一收款人在同批合成一条指令并保留资助款分担 →
-- 本地模拟银行逐笔回执 → 对账（应得/待回执/实付/多付/可安排）。

-- 收款人（财务侧编号；同一自然人参加多场实辩时，各场评委行关联同一编号）。
CREATE TABLE IF NOT EXISTS payees (
    id           INTEGER PRIMARY KEY,
    payee_code   TEXT NOT NULL UNIQUE,   -- 收款人编号；比例分余数并列时按其字典序裁决
    name         TEXT NOT NULL,
    account_ref  TEXT,                   -- 银行模拟接口使用的账号/收款人参考（可选）
    created_at   TEXT NOT NULL,
    note         TEXT
);

-- 资助款：一笔经费来源；quota_cents 为累计拨付额度（分），追加只走台账。
CREATE TABLE IF NOT EXISTS funding_sources (
    id           INTEGER PRIMARY KEY,
    fund_code    TEXT NOT NULL UNIQUE,
    name         TEXT NOT NULL,
    quota_cents  INTEGER NOT NULL DEFAULT 0 CHECK (quota_cents >= 0),
    created_at   TEXT NOT NULL,
    note         TEXT
);

-- 拨付额度追加台账：初始额度与每次追加各一行，只追加不修改。
CREATE TABLE IF NOT EXISTS funding_quota_grants (
    id           INTEGER PRIMARY KEY,
    funding_id   INTEGER NOT NULL REFERENCES funding_sources(id) ON DELETE RESTRICT,
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    granted_at   TEXT NOT NULL,
    actor        TEXT,
    note         TEXT
);

CREATE INDEX IF NOT EXISTS idx_funding_grants_funding
    ON funding_quota_grants(funding_id);

-- 实辩结算配置：一场实辩至多一条；启用后资助款与费率保留不变（幂等重入或拒绝改选）。
-- rate_cents = 该场“每份成对评分”的劳务费费率（整数分）。
CREATE TABLE IF NOT EXISTS debate_settlements (
    debate_id   INTEGER PRIMARY KEY REFERENCES debates(id) ON DELETE RESTRICT,
    funding_id  INTEGER NOT NULL REFERENCES funding_sources(id) ON DELETE RESTRICT,
    rate_cents  INTEGER NOT NULL CHECK (rate_cents >= 0),
    enabled_at  TEXT NOT NULL,
    enabled_by  TEXT,
    note        TEXT
);

CREATE INDEX IF NOT EXISTS idx_debate_settlement_funding
    ON debate_settlements(funding_id);

-- 评委登记行 → 收款人编号关联。judges 行本身属于唯一实辩（同名评委按 judge id
-- 区分），故 UNIQUE(judge_id)：一名评委登记行至多关联一个收款人。
CREATE TABLE IF NOT EXISTS judge_payee_links (
    id         INTEGER PRIMARY KEY,
    debate_id  INTEGER NOT NULL REFERENCES debates(id) ON DELETE RESTRICT,
    judge_id   INTEGER NOT NULL REFERENCES judges(id) ON DELETE RESTRICT,
    payee_id   INTEGER NOT NULL REFERENCES payees(id) ON DELETE RESTRICT,
    linked_at  TEXT NOT NULL,
    linked_by  TEXT,
    note       TEXT,
    UNIQUE (judge_id)
);

CREATE INDEX IF NOT EXISTS idx_jpl_payee ON judge_payee_links(payee_id);
CREATE INDEX IF NOT EXISTS idx_jpl_debate ON judge_payee_links(debate_id);

-- 付款批次：批次号业务唯一；(批次号, 所选资助款集合) 相同的重送取回原批次
-- （含空批次），同号改选资助款由服务层拒绝。
CREATE TABLE IF NOT EXISTS payment_batches (
    id          INTEGER PRIMARY KEY,
    batch_no    TEXT NOT NULL UNIQUE,
    created_at  TEXT NOT NULL,
    created_by  TEXT,
    note        TEXT,
    is_empty    INTEGER NOT NULL DEFAULT 0 CHECK (is_empty IN (0, 1))
);

-- 批次所选资助款（一个批次可选一笔或多笔；逐款独立结算）。
CREATE TABLE IF NOT EXISTS payment_batch_fundings (
    id         INTEGER PRIMARY KEY,
    batch_id   INTEGER NOT NULL REFERENCES payment_batches(id) ON DELETE RESTRICT,
    funding_id INTEGER NOT NULL REFERENCES funding_sources(id) ON DELETE RESTRICT,
    UNIQUE (batch_id, funding_id)
);

CREATE INDEX IF NOT EXISTS idx_pbf_funding ON payment_batch_fundings(funding_id);

-- 转账指令：一个批次 × 一个收款人至多一条；amount_cents 为各资助款分担之和，
-- 恒为正整数分。指令与分担在生成后固定，待回执期间应得变化也不改写。
CREATE TABLE IF NOT EXISTS payment_instructions (
    id             INTEGER PRIMARY KEY,
    instruction_no TEXT NOT NULL UNIQUE,
    batch_id       INTEGER NOT NULL REFERENCES payment_batches(id) ON DELETE RESTRICT,
    payee_id       INTEGER NOT NULL REFERENCES payees(id) ON DELETE RESTRICT,
    amount_cents   INTEGER NOT NULL CHECK (amount_cents > 0),
    status         TEXT NOT NULL DEFAULT 'pending'
                   CHECK (status IN ('pending', 'succeeded', 'failed')),
    created_at     TEXT NOT NULL,
    submitted_at   TEXT,
    terminal_at    TEXT,
    note           TEXT,
    UNIQUE (batch_id, payee_id)
);

CREATE INDEX IF NOT EXISTS idx_pi_batch ON payment_instructions(batch_id);
CREATE INDEX IF NOT EXISTS idx_pi_payee ON payment_instructions(payee_id);
CREATE INDEX IF NOT EXISTS idx_pi_status ON payment_instructions(status);

-- 指令的资助款分担（一行 = 该指令由某笔资助款承担的整数分；只追加）。
CREATE TABLE IF NOT EXISTS payment_instruction_splits (
    id             INTEGER PRIMARY KEY,
    instruction_id INTEGER NOT NULL REFERENCES payment_instructions(id) ON DELETE RESTRICT,
    funding_id     INTEGER NOT NULL REFERENCES funding_sources(id) ON DELETE RESTRICT,
    amount_cents   INTEGER NOT NULL CHECK (amount_cents > 0),
    UNIQUE (instruction_id, funding_id)
);

CREATE INDEX IF NOT EXISTS idx_pis_funding ON payment_instruction_splits(funding_id);

-- 银行回执：一条指令至多一条终态回执；回执号全局唯一（同回执重送只记一次，
-- 同一回执号不得用于不同指令）。
CREATE TABLE IF NOT EXISTS bank_receipts (
    id                    INTEGER PRIMARY KEY,
    instruction_id        INTEGER NOT NULL UNIQUE
                          REFERENCES payment_instructions(id) ON DELETE RESTRICT,
    receipt_no            TEXT NOT NULL UNIQUE,
    outcome               TEXT NOT NULL CHECK (outcome IN ('success', 'failed')),
    reported_amount_cents INTEGER,
    bank_message          TEXT,
    raw_json              TEXT,
    received_at           TEXT NOT NULL,
    registered_at         TEXT NOT NULL,
    registered_by         TEXT
);

CREATE INDEX IF NOT EXISTS idx_br_receipt_no ON bank_receipts(receipt_no);

-- 结算台账防篡改：指令金额/编号与分担、回执一旦生成不得改写或删除；
-- 指令状态仅允许 pending -> succeeded/failed 的终态迁移（由服务层保证）。
CREATE TRIGGER IF NOT EXISTS trg_pi_no_delete
BEFORE DELETE ON payment_instructions
BEGIN
    SELECT RAISE(ABORT, '付款指令只可追加终态，禁止删除');
END;

CREATE TRIGGER IF NOT EXISTS trg_pi_protected_update
BEFORE UPDATE ON payment_instructions
WHEN NEW.instruction_no <> OLD.instruction_no
  OR NEW.batch_id <> OLD.batch_id
  OR NEW.payee_id <> OLD.payee_id
  OR NEW.amount_cents <> OLD.amount_cents
BEGIN
    SELECT RAISE(ABORT, '付款指令编号/收款人/金额/批次固定，禁止修改');
END;

CREATE TRIGGER IF NOT EXISTS trg_pis_no_update
BEFORE UPDATE ON payment_instruction_splits
BEGIN
    SELECT RAISE(ABORT, '资金分担生成后固定，禁止修改');
END;

CREATE TRIGGER IF NOT EXISTS trg_pis_no_delete
BEFORE DELETE ON payment_instruction_splits
BEGIN
    SELECT RAISE(ABORT, '资金分担只可追加，禁止删除');
END;

CREATE TRIGGER IF NOT EXISTS trg_br_no_update
BEFORE UPDATE ON bank_receipts
BEGIN
    SELECT RAISE(ABORT, '银行回执只追加，禁止修改');
END;

CREATE TRIGGER IF NOT EXISTS trg_br_no_delete
BEFORE DELETE ON bank_receipts
BEGIN
    SELECT RAISE(ABORT, '银行回执只追加，禁止删除');
END;
"""


def init_schema(conn) -> None:
    """在给定 sqlite3 连接上幂等建表/触发器。"""
    conn.executescript(SCHEMA_SQL)
    conn.commit()
