"""劳务费结算：资助款、收款人关联、成对评分费用、付款批次与银行回执对账。

设计要点（与题目规则一一对应）
--------------------------------
1. **金额一律整数分**：所有金额列均为 ``INTEGER`` 分；比例分配用
   ``整数取整 + 最大余数法``，余数并列按收款人编号字典序升序裁决，全程无浮点。
2. **应得费用纯派生**：一份费用 = 某已关联评委在某分项对 A/B 两队各有一条
   ``valid`` 评分（常规 ``original`` 与补评 ``makeup`` 同规则），金额等于该实辩
   结算配置的每份成对费率。迟报回避把成对评分作废后，该单位自然从应得中消失；
   杯赛裁决/暂停/重打状态完全不参与计算。
3. **资助款额度**：``funding_sources.quota_cents`` 为累计拨付额度，追加只写
   ``funding_quota_grants`` 台账；某款的成功指令分担与待回执指令分担都占用额度，
   失败回执释放其全部占额。
4. **批次逐款独立分配**：批次号 + 所选资助款集合相同的重送取回原批次（含空批次）；
   同号改选资助款拒绝。每款下收款人的可安排额 =
   ``max(0, 当前应得 - 已成功转账 - 待回执)``；款余额足够则全额安排，不足则按
   可安排额比例分配整数分。同批同一收款人跨多款的分配合成**一条**正金额指令，
   并以 splits 保留各资助款承担金额；指令与分担生成后固定。
5. **银行回执**：本地 :mod:`debate_league.bank` 模拟；服务端按指令编号登记
   成功/失败回执，成功金额必须与指令一致；相同回执重送只记一次；回执号跨指令
   复用、终态指令收到不同回执一律拒绝。
6. **多付抵扣**：某收款人在某资助款下 ``实付 - 当前应得`` 的正差额列为多付；
   可安排额公式对 ``应得 - 实付 - 待回执`` 取零下限，因此只有该收款人在同一笔
   资助款下之后新挣得的费用会先抵补多付，再产生可安排额。
7. **并发等价逐笔**：所有写方法在 ``BEGIN IMMEDIATE`` 事务内完成“读当前态 →
   计算 → 落库 → 审计”，与其他连接的评分变动/回执按写锁串行化，结果等价于某种
   逐笔办理顺序；全部状态落库，重开数据库即可核对。
"""

import json
import sqlite3
import time
from contextlib import contextmanager
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from .bank import BankResult
from .errors import ConflictError, NotFoundError, ValidationError

# --------------------------------------------------------------------- 纯算法


def validate_cents(value: Any, label: str = "金额", *, positive: bool = False) -> int:
    """校验并返回整数分（拒绝 bool 与浮点）。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(f"{label}必须是整数分（int cents），收到 {value!r}")
    if value < 0 or (positive and value <= 0):
        raise ValidationError(f"{label}必须{'为正' if positive else '非负'}整数分，收到 {value}")
    return value


def allocate_proportional(
    avail_by_code: Mapping[str, int], balance_cents: int
) -> Dict[str, int]:
    """把某笔资助款的当前余额按各收款人的可安排额比例分到整数分。

    * 余额 ``balance`` ≥ 可安排额合计：每人安排全部可安排额；
    * 余额不足：``floor(avail_i * balance / total)`` 先取整，余下的分按
      小数余数（即 ``(avail_i*balance) mod total``）从大到小各补 1 分；
      余数相同时收款人编号（字典序）在前者优先。

    返回 ``{payee_code: allocated_cents}``，包含输入中的全部编号（零分配也列出）。
    """
    avail: Dict[str, int] = {
        str(code): validate_cents(amount, f"收款人 {code} 的可安排额")
        for code, amount in avail_by_code.items()
    }
    balance = validate_cents(balance_cents, "资助款余额")
    result: Dict[str, int] = {code: 0 for code in avail}
    positive = {code: amount for code, amount in avail.items() if amount > 0}
    if balance <= 0 or not positive:
        return result

    total_avail = sum(positive.values())
    if balance >= total_avail:
        for code, amount in positive.items():
            result[code] = amount
        return result

    floors: Dict[str, int] = {}
    remainders: Dict[str, int] = {}
    floor_sum = 0
    for code, amount in positive.items():
        numerator = amount * balance
        floor = numerator // total_avail
        remainder = numerator % total_avail
        floors[code] = floor
        remainders[code] = remainder
        result[code] = floor
        floor_sum += floor

    leftover = balance - floor_sum  # 需补出的整分数，必为 0..n-1
    # 余数降序；余数相同按收款人编号字典序升序。
    order = sorted(positive.keys(), key=lambda code: (-remainders[code], code))
    for code in order[:leftover]:
        result[code] += 1
    return result


def _is_locked_error(exc: sqlite3.OperationalError) -> bool:
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def _require_code(value: Any, label: str) -> str:
    if value is None:
        raise ValidationError(f"{label}不能为空")
    text = str(value).strip()
    if not text:
        raise ValidationError(f"{label}不能为空")
    return text


def _as_mapping(ref: Any) -> Optional[Mapping]:
    """把视图 dict 或 sqlite3.Row 规范化为 Mapping；其余引用返回 None。"""
    if isinstance(ref, sqlite3.Row):
        return dict(ref)
    if isinstance(ref, Mapping):
        return ref
    return None


# --------------------------------------------------------------------- 费用派生 SQL
# 同一评委同一分项对 A/B 两队各一条 valid 分才构成一份成对费用。
# ux_scores_active 部分唯一索引保证 (item, team, judge) 至多一条有效分，
# 因此两次 JOIN 对每个 (debate,item,judge) 恰好一行。
FEE_UNIT_SQL = r"""
SELECT
    d.id            AS debate_id,
    d.code          AS debate_code,
    d.title         AS debate_title,
    ds.funding_id   AS funding_id,
    f.fund_code     AS fund_code,
    f.name          AS fund_name,
    ds.rate_cents   AS rate_cents,
    i.id            AS item_id,
    i.code          AS item_code,
    i.name          AS item_name,
    i.sort_order    AS sort_order,
    j.id            AS judge_id,
    j.name          AS judge_name,
    l.id            AS link_id,
    l.payee_id      AS payee_id,
    p.payee_code    AS payee_code,
    p.name          AS payee_name,
    sa.id           AS score_a_id,
    sb.id           AS score_b_id,
    sa.source       AS source_a,
    sb.source       AS source_b
  FROM debate_settlements ds
  JOIN debates d        ON d.id = ds.debate_id
  JOIN funding_sources f ON f.id = ds.funding_id
  JOIN items i          ON i.debate_id = d.id
  JOIN judges j         ON j.debate_id = d.id
  JOIN teams ta         ON ta.debate_id = d.id AND ta.side = 'A'
  JOIN teams tb         ON tb.debate_id = d.id AND tb.side = 'B'
  JOIN scores sa        ON sa.debate_id = d.id AND sa.item_id = i.id
                       AND sa.judge_id = j.id AND sa.team_id = ta.id
                       AND sa.status = 'valid'
  JOIN scores sb        ON sb.debate_id = d.id AND sb.item_id = i.id
                       AND sb.judge_id = j.id AND sb.team_id = tb.id
                       AND sb.status = 'valid'
  LEFT JOIN judge_payee_links l ON l.judge_id = j.id
  LEFT JOIN payees p            ON p.id = l.payee_id
"""


class SettlementMixin:
    """LeagueService 的劳务费结算能力（依赖宿主 conn/clock/_audit/_get_debate）。"""

    # ---------------------------------------------------------- 并发事务
    @contextmanager
    def _settlement_tx(self):
        """立即取写锁的结算事务：并发批次/回执/评分变动在此串行化。

        正常退出提交；任何异常回滚。BEGIN 或 COMMIT 遇到锁等待时重试，
        最终仍失败则转成 :class:`ConflictError` 让调用方重试。
        """
        attempt = 0
        while True:
            try:
                self.conn.execute("BEGIN IMMEDIATE")
                break
            except sqlite3.OperationalError as exc:
                msg = str(exc).lower()
                if "within a transaction" in msg:
                    # 同一连接上此前某个传统写方法在约束错误后遗留了隐式事务；
                    # 结算写路径自身的失败均已回滚，这里清掉残留事务后重试。
                    try:
                        self.conn.rollback()
                    except sqlite3.Error:
                        pass
                    attempt += 1
                    if attempt < 12:
                        continue
                if _is_locked_error(exc) and attempt < 12:
                    attempt += 1
                    time.sleep(min(0.05 * attempt, 0.8))
                    continue
                raise ConflictError(
                    f"数据库被其他连接占用，结算操作未执行，请重试：{exc}"
                ) from exc
        try:
            yield
        except Exception:
            try:
                self.conn.rollback()
            except sqlite3.Error:
                pass
            raise
        else:
            try:
                self.conn.commit()
            except sqlite3.OperationalError as exc:
                try:
                    self.conn.rollback()
                except sqlite3.Error:
                    pass
                if _is_locked_error(exc):
                    raise ConflictError(
                        f"并发写入冲突，本次结算操作已回滚，请重试：{exc}"
                    ) from exc
                raise

    # ---------------------------------------------------------- 引用解析
    def _resolve_payee(self, ref: Any) -> sqlite3.Row:
        m = _as_mapping(ref)
        if m is not None:
            if m.get("payee_code"):
                return self._resolve_payee(m["payee_code"])
            if m.get("id") is not None:
                return self._resolve_payee(int(m["id"]))
        if isinstance(ref, int) and not isinstance(ref, bool):
            row = self.conn.execute(
                "SELECT * FROM payees WHERE id = ?", (ref,)
            ).fetchone()
        else:
            code = _require_code(ref, "收款人编号")
            row = self.conn.execute(
                "SELECT * FROM payees WHERE payee_code = ?", (code,)
            ).fetchone()
        if row is None:
            raise NotFoundError(f"收款人不存在: {ref!r}")
        return row

    def _resolve_funding(self, ref: Any) -> sqlite3.Row:
        m = _as_mapping(ref)
        if m is not None:
            if m.get("fund_code"):
                return self._resolve_funding(m["fund_code"])
            if m.get("id") is not None:
                return self._resolve_funding(int(m["id"]))
        if isinstance(ref, int) and not isinstance(ref, bool):
            row = self.conn.execute(
                "SELECT * FROM funding_sources WHERE id = ?", (ref,)
            ).fetchone()
        else:
            text = _require_code(ref, "资助款编号")
            row = self.conn.execute(
                "SELECT * FROM funding_sources WHERE fund_code = ? OR name = ?",
                (text, text),
            ).fetchone()
        if row is None:
            raise NotFoundError(f"资助款不存在: {ref!r}")
        return row

    def _resolve_instruction(self, ref: Any) -> sqlite3.Row:
        m = _as_mapping(ref)
        if m is not None:
            if m.get("instruction_no"):
                return self._resolve_instruction(m["instruction_no"])
            if m.get("id") is not None:
                return self._resolve_instruction(int(m["id"]))
        if isinstance(ref, int) and not isinstance(ref, bool):
            row = self.conn.execute(
                "SELECT * FROM payment_instructions WHERE id = ?", (ref,)
            ).fetchone()
        else:
            no = _require_code(ref, "指令编号")
            row = self.conn.execute(
                "SELECT * FROM payment_instructions WHERE instruction_no = ?", (no,)
            ).fetchone()
        if row is None:
            raise NotFoundError(f"付款指令不存在: {ref!r}")
        return row

    def _resolve_batch(self, ref: Any) -> sqlite3.Row:
        m = _as_mapping(ref)
        if m is not None:
            if m.get("batch_no"):
                return self._resolve_batch(m["batch_no"])
            if m.get("id") is not None:
                return self._resolve_batch(int(m["id"]))
        if isinstance(ref, int) and not isinstance(ref, bool):
            row = self.conn.execute(
                "SELECT * FROM payment_batches WHERE id = ?", (ref,)
            ).fetchone()
        else:
            no = _require_code(ref, "批次号")
            row = self.conn.execute(
                "SELECT * FROM payment_batches WHERE batch_no = ?", (no,)
            ).fetchone()
        if row is None:
            raise NotFoundError(f"付款批次不存在: {ref!r}")
        return row

    # ---------------------------------------------------------- 收款人登记
    def register_payee(
        self,
        payee_code: str,
        name: str,
        account_ref: Optional[str] = None,
        *,
        note: Optional[str] = None,
        actor: str = "财务",
    ) -> int:
        """登记一名收款人（编号全局唯一；同一自然人跨场复用同一编号）。"""
        code = _require_code(payee_code, "收款人编号")
        if not name or not str(name).strip():
            raise ValidationError("收款人姓名不能为空")
        now = self.clock()
        with self._settlement_tx():
            try:
                cur = self.conn.execute(
                    "INSERT INTO payees(payee_code, name, account_ref, created_at, note) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (code, str(name).strip(), account_ref, now, note),
                )
            except sqlite3.IntegrityError as exc:
                raise ConflictError(f"收款人编号 {code} 已存在") from exc
            payee_id = int(cur.lastrowid)
            self._audit(
                "payee_registered",
                {"payee_id": payee_id, "payee_code": code, "name": str(name).strip(),
                 "account_ref": account_ref, "note": note},
                actor=actor,
            )
        return payee_id

    def list_payees(self) -> List[dict]:
        rows = self.conn.execute(
            """
            SELECT p.*,
                   (SELECT COUNT(*) FROM judge_payee_links l
                     WHERE l.payee_id = p.id) AS link_count
              FROM payees p ORDER BY p.payee_code, p.id
            """
        ).fetchall()
        return [dict(r) for r in rows]

    def get_payee(self, payee_ref: Any) -> dict:
        return dict(self._resolve_payee(payee_ref))

    # ---------------------------------------------------------- 资助款与额度
    def register_funding(
        self,
        fund_code: str,
        name: str,
        quota_cents: int = 0,
        *,
        note: Optional[str] = None,
        actor: str = "财务",
    ) -> int:
        """登记一笔资助款及其初始拨付额度（整数分，可为 0；之后可追加）。"""
        code = _require_code(fund_code, "资助款编号")
        if not name or not str(name).strip():
            raise ValidationError("资助款名称不能为空")
        quota = validate_cents(quota_cents, "拨付额度")
        now = self.clock()
        with self._settlement_tx():
            try:
                cur = self.conn.execute(
                    "INSERT INTO funding_sources(fund_code, name, quota_cents, created_at, note) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (code, str(name).strip(), quota, now, note),
                )
            except sqlite3.IntegrityError as exc:
                raise ConflictError(f"资助款编号 {code} 已存在") from exc
            funding_id = int(cur.lastrowid)
            if quota > 0:
                self.conn.execute(
                    "INSERT INTO funding_quota_grants(funding_id, amount_cents, granted_at, actor, note) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (funding_id, quota, now, actor, "初始拨付额度"),
                )
            self._audit(
                "funding_registered",
                {"funding_id": funding_id, "fund_code": code, "name": str(name).strip(),
                 "initial_quota_cents": quota, "note": note},
                actor=actor,
            )
        return funding_id

    def add_funding_quota(
        self,
        funding_ref: Any,
        amount_cents: int,
        *,
        actor: str = "财务",
        note: Optional[str] = None,
    ) -> dict:
        """为资助款追加拨付额度（台账只追加；额度只增不减）。"""
        amount = validate_cents(amount_cents, "追加拨付额度", positive=True)
        with self._settlement_tx():
            row = self._resolve_funding(funding_ref)
            before = int(row["quota_cents"])
            now = self.clock()
            self.conn.execute(
                "UPDATE funding_sources SET quota_cents = ? WHERE id = ?",
                (before + amount, row["id"]),
            )
            self.conn.execute(
                "INSERT INTO funding_quota_grants(funding_id, amount_cents, granted_at, actor, note) "
                "VALUES (?, ?, ?, ?, ?)",
                (row["id"], amount, now, actor, note),
            )
            self._audit(
                "funding_quota_added",
                {"funding_id": row["id"], "fund_code": row["fund_code"],
                 "added_cents": amount, "quota_before_cents": before,
                 "quota_after_cents": before + amount, "note": note},
                actor=actor,
            )
            view = self._funding_view(row["id"])
        return view

    def _funding_view(self, funding_id: int) -> dict:
        row = self.conn.execute(
            "SELECT * FROM funding_sources WHERE id = ?", (funding_id,)
        ).fetchone()
        if row is None:  # pragma: no cover - 内部调用保证存在
            raise NotFoundError(f"资助款 {funding_id} 不存在")
        d = dict(row)
        agg = self._split_aggregates()
        pending = paid = 0
        for (pid, ffid, st), amt in agg.items():
            if ffid != funding_id:  # 聚合键顺序为 (payee_id, funding_id, status)
                continue
            if st == "pending":
                pending += amt
            elif st == "succeeded":
                paid += amt
        granted = self.conn.execute(
            "SELECT COALESCE(SUM(amount_cents), 0) AS s FROM funding_quota_grants "
            "WHERE funding_id = ?",
            (funding_id,),
        ).fetchone()["s"]
        d["granted_cents"] = int(granted)
        d["pending_cents"] = pending
        d["paid_cents"] = paid
        d["occupied_cents"] = pending + paid  # 成功 + 待回执都占额度；失败已释放
        d["remaining_cents"] = int(d["quota_cents"]) - d["occupied_cents"]
        # 当前应得（该款下全部已关联成对费用单位的费率合计，随评分/回避实时派生）。
        d["earned_cents"] = sum(
            r["rate_cents"] for r in self._fee_unit_rows(funding_id=funding_id,
                                                         link_filter="linked")
        )
        return d

    def list_funding_sources(self) -> List[dict]:
        rows = self.conn.execute(
            "SELECT id FROM funding_sources ORDER BY id"
        ).fetchall()
        return [self._funding_view(r["id"]) for r in rows]

    # ---------------------------------------------------------- 实辩结算启用
    def _settlement_config_view(self, row: sqlite3.Row) -> dict:
        d = dict(row)
        f = self.conn.execute(
            "SELECT fund_code, name FROM funding_sources WHERE id = ?",
            (row["funding_id"],),
        ).fetchone()
        d["fund_code"] = f["fund_code"] if f else None
        d["fund_name"] = f["name"] if f else None
        debate = self.conn.execute(
            "SELECT code, title FROM debates WHERE id = ?", (row["debate_id"],)
        ).fetchone()
        d["debate_code"] = debate["code"] if debate else None
        d["debate_title"] = debate["title"] if debate else None
        return d

    def enable_debate_settlement(
        self,
        debate_id: int,
        funding_ref: Any,
        rate_cents: int,
        *,
        actor: str = "财务",
        note: Optional[str] = None,
    ) -> dict:
        """为一场实辩启用劳务费结算：指定唯一资助款与每份成对评分费率（整数分）。

        已有配置的实辩保留原资助款与费率：相同参数重入幂等返回
        ``already_enabled=True``；改用不同资助款/费率一律拒绝。
        评分已完成的“已有实辩”也可随时启用，费用按当前有效成对分派生。
        """
        self._get_debate(debate_id)
        funding = self._resolve_funding(funding_ref)
        rate = validate_cents(rate_cents, "每份成对评分费率")
        with self._settlement_tx():
            existing = self.conn.execute(
                "SELECT * FROM debate_settlements WHERE debate_id = ?", (debate_id,)
            ).fetchone()
            if existing is not None:
                if (existing["funding_id"] == funding["id"]
                        and int(existing["rate_cents"]) == rate):
                    view = self._settlement_config_view(existing)
                    view["already_enabled"] = True
                    return view
                old_f = self.conn.execute(
                    "SELECT fund_code FROM funding_sources WHERE id = ?",
                    (existing["funding_id"],),
                ).fetchone()
                raise ConflictError(
                    f"实辩 {debate_id} 已启用结算并保留原配置"
                    f"（资助款 {old_f['fund_code']}、费率 {existing['rate_cents']} 分/份）；"
                    "同场不得改选资助款或费率"
                )
            now = self.clock()
            self.conn.execute(
                "INSERT INTO debate_settlements(debate_id, funding_id, rate_cents, "
                "enabled_at, enabled_by, note) VALUES (?, ?, ?, ?, ?, ?)",
                (debate_id, funding["id"], rate, now, actor, note),
            )
            self._audit(
                "debate_settlement_enabled",
                {"debate_id": debate_id, "funding_id": funding["id"],
                 "fund_code": funding["fund_code"], "rate_cents": rate, "note": note},
                debate_id, actor,
            )
            row = self.conn.execute(
                "SELECT * FROM debate_settlements WHERE debate_id = ?", (debate_id,)
            ).fetchone()
            view = self._settlement_config_view(row)
            view["already_enabled"] = False
        return view

    def get_debate_settlement(self, debate_id: int) -> Optional[dict]:
        row = self.conn.execute(
            "SELECT * FROM debate_settlements WHERE debate_id = ?", (debate_id,)
        ).fetchone()
        return self._settlement_config_view(row) if row else None

    def list_settled_debates(self) -> List[dict]:
        rows = self.conn.execute(
            "SELECT debate_id FROM debate_settlements ORDER BY debate_id"
        ).fetchall()
        return [self.get_debate_settlement(r["debate_id"]) for r in rows]  # type: ignore[return-value]

    # ---------------------------------------------------------- 评委-收款人关联
    def link_judge_payee(
        self,
        debate_id: int,
        judge_ref: Any,
        payee_ref: Any,
        *,
        actor: str = "财务",
        note: Optional[str] = None,
    ) -> dict:
        """用收款人编号关联该场的一名评委（按 judge 行编号，同名评委互不混淆）。

        同一评委登记行重复关联同一收款人幂等返回；已关联其他收款人则拒绝，
        已启用实辩的原有关联不会被任何重放/启用操作改动。
        """
        self._get_debate(debate_id)
        judge = self._resolve_judge(debate_id, judge_ref)
        payee = self._resolve_payee(payee_ref)
        now = self.clock()
        with self._settlement_tx():
            existing = self.conn.execute(
                "SELECT * FROM judge_payee_links WHERE judge_id = ?", (judge["id"],)
            ).fetchone()
            if existing is not None:
                if existing["payee_id"] == payee["id"]:
                    view = self._link_view(existing)
                    view["already_linked"] = True
                    return view
                old = self.conn.execute(
                    "SELECT payee_code FROM payees WHERE id = ?",
                    (existing["payee_id"],),
                ).fetchone()
                raise ConflictError(
                    f"评委 {judge['name']}（judge_id={judge['id']}）已关联收款人 "
                    f"{old['payee_code']}；一名评委登记行只能关联一个收款人，"
                    "未关联评委可补登记"
                )
            cur = self.conn.execute(
                "INSERT INTO judge_payee_links(debate_id, judge_id, payee_id, "
                "linked_at, linked_by, note) VALUES (?, ?, ?, ?, ?, ?)",
                (debate_id, judge["id"], payee["id"], now, actor, note),
            )
            link_id = int(cur.lastrowid)
            self._audit(
                "judge_payee_linked",
                {"link_id": link_id, "debate_id": debate_id,
                 "judge_id": judge["id"], "judge_name": judge["name"],
                 "payee_id": payee["id"], "payee_code": payee["payee_code"],
                 "payee_name": payee["name"], "note": note},
                debate_id, actor,
            )
            row = self.conn.execute(
                "SELECT * FROM judge_payee_links WHERE id = ?", (link_id,)
            ).fetchone()
            view = self._link_view(row)
            view["already_linked"] = False
        return view

    def _link_view(self, row: sqlite3.Row) -> dict:
        d = dict(row)
        j = self.conn.execute(
            "SELECT name FROM judges WHERE id = ?", (row["judge_id"],)
        ).fetchone()
        p = self.conn.execute(
            "SELECT payee_code, name FROM payees WHERE id = ?", (row["payee_id"],)
        ).fetchone()
        d["judge_name"] = j["name"] if j else None
        d["payee_code"] = p["payee_code"] if p else None
        d["payee_name"] = p["name"] if p else None
        return d

    def list_judge_links(
        self, debate_id: Optional[int] = None, payee_ref: Any = None
    ) -> List[dict]:
        sql = """
            SELECT l.*, j.name AS judge_name, j.debate_id AS judge_debate_id,
                   d.code AS debate_code, d.title AS debate_title,
                   p.payee_code AS payee_code, p.name AS payee_name
              FROM judge_payee_links l
              JOIN judges j ON j.id = l.judge_id
              JOIN debates d ON d.id = l.debate_id
              JOIN payees p ON p.id = l.payee_id
        """
        clauses, params = [], []
        if debate_id is not None:
            clauses.append("l.debate_id = ?")
            params.append(debate_id)
        if payee_ref is not None:
            payee = self._resolve_payee(payee_ref)
            clauses.append("l.payee_id = ?")
            params.append(payee["id"])
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY l.debate_id, l.judge_id"
        return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def list_unlinked_judges(self, debate_id: int) -> List[dict]:
        """该场尚未关联收款人的评委，附当前成对分项与按现费率估算的未关联费用。"""
        self._get_debate(debate_id)
        paired: Dict[int, List[dict]] = {}
        for u in self._fee_unit_rows(debate_id=debate_id, link_filter="unlinked"):
            paired.setdefault(u["judge_id"], []).append({
                "item_id": u["item_id"], "item_code": u["item_code"],
                "item_name": u["item_name"], "rate_cents": u["rate_cents"],
                "amount_cents": u["rate_cents"],
                "score_a_id": u["score_a_id"], "score_b_id": u["score_b_id"],
            })
        result = []
        for j in self.conn.execute(
            "SELECT * FROM judges WHERE debate_id = ? ORDER BY id", (debate_id,)
        ).fetchall():
            linked = self.conn.execute(
                "SELECT 1 FROM judge_payee_links WHERE judge_id = ?", (j["id"],)
            ).fetchone()
            if linked is not None:
                continue
            units = paired.get(j["id"], [])
            result.append({
                "judge_id": j["id"],
                "judge_name": j["name"],
                "school_id": j["school_id"],
                "debate_id": debate_id,
                "paired_item_count": len(units),
                "paired_items": units,
                "projected_cents": sum(u["amount_cents"] for u in units),
            })
        return result

    # ---------------------------------------------------------- 费用派生查询
    def _fee_unit_rows(
        self,
        *,
        debate_id: Optional[int] = None,
        funding_id: Optional[int] = None,
        payee_id: Optional[int] = None,
        link_filter: Optional[str] = "linked",
    ) -> List[sqlite3.Row]:
        """当前全部有效成对费用单位（纯派生，不看杯赛/暂停/重打状态）。

        link_filter: ``'linked'`` 仅已关联收款人（计入应得）；``'unlinked'``
        仅未关联（待补登记费用）；``None`` 全部。
        """
        sql = FEE_UNIT_SQL
        clauses: List[str] = []
        params: List[Any] = []
        if debate_id is not None:
            clauses.append("d.id = ?")
            params.append(debate_id)
        if funding_id is not None:
            clauses.append("ds.funding_id = ?")
            params.append(funding_id)
        if payee_id is not None:
            clauses.append("l.payee_id = ?")
            params.append(payee_id)
        if link_filter == "linked":
            clauses.append("l.id IS NOT NULL")
        elif link_filter == "unlinked":
            clauses.append("l.id IS NULL")
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY d.id, i.sort_order, i.id, j.id"
        return self.conn.execute(sql, params).fetchall()

    def list_fee_lines(
        self,
        *,
        debate_id: Optional[int] = None,
        funding_ref: Any = None,
        payee_ref: Any = None,
        linked_only: bool = True,
    ) -> List[dict]:
        """列出当前费用明细：每条对应一笔（实辩 × 分项 × 评委）成对费用。

        返回含实辩代码/标题、分项代码/名称、评委编号/姓名、收款人编号、
        资助款与费率、金额（分）及两侧有效分 id；可按实辩/资助款/收款人过滤。
        """
        funding_id = (self._resolve_funding(funding_ref)["id"]
                      if funding_ref is not None else None)
        payee_id = (self._resolve_payee(payee_ref)["id"]
                    if payee_ref is not None else None)
        rows = self._fee_unit_rows(
            debate_id=debate_id, funding_id=funding_id, payee_id=payee_id,
            link_filter="linked" if linked_only else None,
        )
        lines = []
        for r in rows:
            d = dict(r)
            d["amount_cents"] = int(r["rate_cents"])  # 一份成对评分 = 一个费率
            lines.append(d)
        return lines

    def unlinked_fee_units(self, debate_id: Optional[int] = None) -> List[dict]:
        """尚未关联收款人的成对费用（含其所属实辩/分项与按费率估算金额）。"""
        rows = self._fee_unit_rows(debate_id=debate_id, link_filter="unlinked")
        lines = []
        for r in rows:
            d = dict(r)
            d["amount_cents"] = int(r["rate_cents"])
            lines.append(d)
        return lines

    def debate_settlement_overview(self, debate_id: int) -> dict:
        """单场实辩结算全貌：配置、关联、每名评委的成对项与当前费用、未关联费用。"""
        debate = self._get_debate(debate_id)
        config = self.get_debate_settlement(debate_id)
        links = self.list_judge_links(debate_id=debate_id)
        link_by_judge = {l["judge_id"]: l for l in links}
        units_by_judge: Dict[int, List[sqlite3.Row]] = {}
        for u in self._fee_unit_rows(debate_id=debate_id, link_filter=None):
            units_by_judge.setdefault(u["judge_id"], []).append(u)

        judges_view = []
        total_earned = 0
        total_unlinked = 0
        for j in self.conn.execute(
            "SELECT * FROM judges WHERE debate_id = ? ORDER BY id", (debate_id,)
        ).fetchall():
            units = units_by_judge.get(j["id"], [])
            item_views = []
            fee = 0
            unlinked_projected = 0
            for u in units:
                item_views.append({
                    "item_id": u["item_id"], "item_code": u["item_code"],
                    "item_name": u["item_name"], "sort_order": u["sort_order"],
                    "rate_cents": u["rate_cents"], "amount_cents": u["rate_cents"],
                    "linked": u["payee_id"] is not None,
                    "payee_code": u["payee_code"],
                    "source_a": u["source_a"], "source_b": u["source_b"],
                    "score_a_id": u["score_a_id"], "score_b_id": u["score_b_id"],
                })
                if u["payee_id"] is not None:
                    fee += int(u["rate_cents"])
                    total_earned += int(u["rate_cents"])
                else:
                    unlinked_projected += int(u["rate_cents"])
                    total_unlinked += int(u["rate_cents"])
            link = link_by_judge.get(j["id"])
            judges_view.append({
                "judge_id": j["id"],
                "judge_name": j["name"],
                "school_id": j["school_id"],
                "registered_at": j["registered_at"],
                "linked": link is not None,
                "link_id": link["id"] if link else None,
                "payee_id": link["payee_id"] if link else None,
                "payee_code": link["payee_code"] if link else None,
                "payee_name": link["payee_name"] if link else None,
                "paired_item_count": len(units),
                "paired_items": item_views,
                "current_fee_cents": fee,
                "unlinked_projected_cents": unlinked_projected,
            })
        return {
            "debate_id": debate_id,
            "debate_code": debate["code"],
            "debate_title": debate["title"],
            "settlement_enabled": config is not None,
            "config": config,
            "links": links,
            "judges": judges_view,
            "fee_lines": self.list_fee_lines(debate_id=debate_id),
            "unlinked_fee_units": self.unlinked_fee_units(debate_id),
            "total_earned_cents": total_earned,
            "unlinked_fee_cents": total_unlinked,
        }

    # ---------------------------------------------------------- 资金分担聚合
    def _split_aggregates(self) -> Dict[Tuple[int, int, str], int]:
        """{(payee_id, funding_id, instruction_status): 分担金额合计（分）}。"""
        agg: Dict[Tuple[int, int, str], int] = {}
        rows = self.conn.execute(
            """
            SELECT pi.payee_id AS pid, pis.funding_id AS fid, pi.status AS st,
                   SUM(pis.amount_cents) AS amt
              FROM payment_instruction_splits pis
              JOIN payment_instructions pi ON pi.id = pis.instruction_id
             GROUP BY pi.payee_id, pis.funding_id, pi.status
            """
        ).fetchall()
        for r in rows:
            agg[(int(r["pid"]), int(r["fid"]), r["st"])] = int(r["amt"])
        return agg

    # ---------------------------------------------------------- 付款批次生成
    def create_payment_batch(
        self,
        batch_no: str,
        funding_refs: Any,
        *,
        actor: str = "财务",
        note: Optional[str] = None,
    ) -> dict:
        """按批次号选择一笔或多笔资助款生成付款批次。

        幂等规则：批次号已存在且所选资助款集合相同 → 取回原批次
        （包括没有任何指令的空批次，返回 ``idempotent_replay=True``）；
        同批次号改选不同资助款 → :class:`ConflictError`。

        每笔资助款独立按“当前应得 - 已成功 - 待回执（下限 0）”求各收款人
        可安排额，再按该款余额决定全额或比例整数分配；同一收款人在本批
        跨款的分配合成一条正金额指令，splits 保留各款承担金额。
        """
        batch_no = _require_code(batch_no, "批次号")
        if isinstance(funding_refs, (str, int)):
            refs: List[Any] = [funding_refs]
        elif isinstance(funding_refs, Iterable):
            refs = list(funding_refs)
        else:
            raise ValidationError("funding_refs 必须是资助款引用或其列表")
        if not refs:
            raise ValidationError("批次至少选择一笔资助款")
        funding_rows = [self._resolve_funding(ref) for ref in refs]
        funding_ids = sorted({int(r["id"]) for r in funding_rows})

        with self._settlement_tx():
            existing = self.conn.execute(
                "SELECT * FROM payment_batches WHERE batch_no = ?", (batch_no,)
            ).fetchone()
            if existing is not None:
                old_ids = sorted(
                    int(r["funding_id"]) for r in self.conn.execute(
                        "SELECT funding_id FROM payment_batch_fundings WHERE batch_id=?",
                        (existing["id"],),
                    ).fetchall()
                )
                if old_ids == funding_ids:
                    view = self.get_payment_batch(existing["id"])
                    view["idempotent_replay"] = True
                    return view
                old_codes = [
                    r["fund_code"] for r in self.conn.execute(
                        """SELECT f.fund_code FROM payment_batch_fundings b
                           JOIN funding_sources f ON f.id = b.funding_id
                           WHERE b.batch_id = ? ORDER BY f.id""",
                        (existing["id"],),
                    ).fetchall()
                ]
                new_codes = [r["fund_code"] for r in funding_rows
                             if int(r["id"]) in funding_ids]
                raise ConflictError(
                    f"批次号 {batch_no} 已选择资助款 {old_codes}；"
                    f"同批次号改选资助款 {new_codes} 被拒绝（请使用新批次号）"
                )

            # 当前应得（仅已关联费用单位）与在途/实付分担。
            earned: Dict[Tuple[int, int], int] = {}
            payee_codes: Dict[int, Tuple[str, str]] = {}
            for u in self._fee_unit_rows(link_filter="linked"):
                key = (int(u["payee_id"]), int(u["funding_id"]))
                earned[key] = earned.get(key, 0) + int(u["rate_cents"])
                payee_codes.setdefault(
                    int(u["payee_id"]), (u["payee_code"], u["payee_name"] or ""))
            agg = self._split_aggregates()

            # combined[payee_id] = {"code", "name", "splits": {fid: cents}}
            combined: Dict[int, dict] = {}
            allocation_report: List[dict] = []

            for fid in funding_ids:
                frow = self.conn.execute(
                    "SELECT * FROM funding_sources WHERE id = ?", (fid,)
                ).fetchone()
                quota = int(frow["quota_cents"])
                occupied = sum(
                    amt for (pid, ffid, st), amt in agg.items()
                    if ffid == fid and st in ("pending", "succeeded")
                )
                balance = quota - occupied

                avail_by_code: Dict[str, int] = {}
                code_to_pid: Dict[str, int] = {}
                for (pid, ffid), e in earned.items():
                    if ffid != fid:
                        continue
                    pending = agg.get((pid, fid, "pending"), 0)
                    paid = agg.get((pid, fid, "succeeded"), 0)
                    avail = max(0, e - paid - pending)
                    code = payee_codes[pid][0]
                    avail_by_code[code] = avail
                    code_to_pid[code] = pid

                alloc = allocate_proportional(avail_by_code, balance)
                total_avail = sum(avail_by_code.values())
                if total_avail <= 0:
                    mode = "no_payable"
                elif balance >= total_avail:
                    mode = "full"
                else:
                    mode = "proportional"

                alloc_items = []
                for code in sorted(avail_by_code):
                    avail = int(avail_by_code[code])
                    allocated = int(alloc.get(code, 0))
                    pid = code_to_pid[code]
                    alloc_items.append({
                        "payee_id": pid, "payee_code": code,
                        "available_cents": avail, "allocated_cents": allocated,
                    })
                    if allocated > 0:
                        bucket = combined.setdefault(pid, {
                            "code": code,
                            "name": payee_codes.get(pid, (code, ""))[1],
                            "splits": {},
                        })
                        bucket["splits"][fid] = allocated

                allocation_report.append({
                    "funding_id": fid,
                    "fund_code": frow["fund_code"],
                    "fund_name": frow["name"],
                    "quota_cents": quota,
                    "occupied_cents": occupied,
                    "balance_cents": balance,
                    "total_available_cents": total_avail,
                    "mode": mode,
                    "allocations": alloc_items,
                    "allocated_total_cents": sum(
                        i["allocated_cents"] for i in alloc_items),
                })

            now = self.clock()
            positive_payees = [
                pid for pid, b in combined.items()
                if sum(b["splits"].values()) > 0
            ]
            cur = self.conn.execute(
                "INSERT INTO payment_batches(batch_no, created_at, created_by, note, "
                "is_empty) VALUES (?, ?, ?, ?, ?)",
                (batch_no, now, actor, note, 0 if positive_payees else 1),
            )
            batch_id = int(cur.lastrowid)
            for fid in funding_ids:
                self.conn.execute(
                    "INSERT INTO payment_batch_fundings(batch_id, funding_id) "
                    "VALUES (?, ?)", (batch_id, fid),
                )

            instruction_summaries: List[dict] = []
            # 指令顺序按收款人编号字典序，指令号随之稠密编号，便于银行逐笔对账。
            for seq, pid in enumerate(
                sorted(positive_payees, key=lambda p: combined[p]["code"]), start=1
            ):
                splits = combined[pid]["splits"]
                total_amount = sum(splits.values())
                instruction_no = f"{batch_no}-I{seq:03d}"
                icur = self.conn.execute(
                    "INSERT INTO payment_instructions(instruction_no, batch_id, "
                    "payee_id, amount_cents, status, created_at) "
                    "VALUES (?, ?, ?, ?, 'pending', ?)",
                    (instruction_no, batch_id, pid, total_amount, now),
                )
                instruction_id = int(icur.lastrowid)
                for fid, amount in sorted(splits.items()):
                    self.conn.execute(
                        "INSERT INTO payment_instruction_splits("
                        "instruction_id, funding_id, amount_cents) VALUES (?, ?, ?)",
                        (instruction_id, fid, amount),
                    )
                instruction_summaries.append({
                    "instruction_id": instruction_id,
                    "instruction_no": instruction_no,
                    "payee_id": pid,
                    "payee_code": combined[pid]["code"],
                    "amount_cents": total_amount,
                    "splits": [{"funding_id": fid, "amount_cents": amt}
                               for fid, amt in sorted(splits.items())],
                })

            self._audit(
                "payment_batch_created",
                {"batch_id": batch_id, "batch_no": batch_no,
                 "funding_ids": funding_ids,
                 "is_empty": not positive_payees,
                 "instruction_count": len(instruction_summaries),
                 "total_amount_cents": sum(i["amount_cents"]
                                            for i in instruction_summaries),
                 "allocations": allocation_report,
                 "instructions": instruction_summaries,
                 "note": note},
                actor=actor,
            )
            view = self.get_payment_batch(batch_id)
            view["idempotent_replay"] = False
        return view

    # ---------------------------------------------------------- 批次/指令视图
    def _instruction_view(self, row: sqlite3.Row) -> dict:
        inst = dict(row)
        p = self.conn.execute(
            "SELECT payee_code, name FROM payees WHERE id = ?", (row["payee_id"],)
        ).fetchone()
        b = self.conn.execute(
            "SELECT batch_no FROM payment_batches WHERE id = ?", (row["batch_id"],)
        ).fetchone()
        inst["payee_code"] = p["payee_code"] if p else None
        inst["payee_name"] = p["name"] if p else None
        inst["batch_no"] = b["batch_no"] if b else None
        splits = []
        for s in self.conn.execute(
            """SELECT s.*, f.fund_code AS fund_code, f.name AS fund_name
                 FROM payment_instruction_splits s
                 JOIN funding_sources f ON f.id = s.funding_id
                WHERE s.instruction_id = ? ORDER BY s.funding_id""",
            (row["id"],),
        ).fetchall():
            splits.append(dict(s))
        inst["splits"] = splits
        receipt = self.conn.execute(
            "SELECT * FROM bank_receipts WHERE instruction_id = ?", (row["id"],)
        ).fetchone()
        inst["receipt"] = dict(receipt) if receipt else None
        return inst

    def _batch_view(self, batch_id: int) -> dict:
        batch = self._resolve_batch(batch_id)
        d = dict(batch)
        d["fundings"] = [
            self._funding_view(r["funding_id"])
            for r in self.conn.execute(
                "SELECT funding_id FROM payment_batch_fundings WHERE batch_id=? "
                "ORDER BY funding_id", (batch_id,)
            ).fetchall()
        ]
        instructions = [
            self._instruction_view(r)
            for r in self.conn.execute(
                "SELECT * FROM payment_instructions WHERE batch_id=? ORDER BY id",
                (batch_id,),
            ).fetchall()
        ]
        d["instructions"] = instructions
        d["instruction_count"] = len(instructions)
        d["total_amount_cents"] = sum(i["amount_cents"] for i in instructions)
        d["pending_count"] = sum(1 for i in instructions if i["status"] == "pending")
        d["succeeded_count"] = sum(1 for i in instructions if i["status"] == "succeeded")
        d["failed_count"] = sum(1 for i in instructions if i["status"] == "failed")
        d["all_terminal"] = all(i["status"] != "pending" for i in instructions)
        return d

    def get_payment_batch(self, batch_ref: Any) -> dict:
        return self._batch_view(self._resolve_batch(batch_ref)["id"])

    def list_payment_batches(self) -> List[dict]:
        return [
            self._batch_view(r["id"])
            for r in self.conn.execute(
                "SELECT id FROM payment_batches ORDER BY id"
            ).fetchall()
        ]

    def list_payment_instructions(
        self,
        *,
        batch_ref: Any = None,
        payee_ref: Any = None,
        status: Optional[str] = None,
    ) -> List[dict]:
        sql = "SELECT * FROM payment_instructions WHERE 1=1"
        params: List[Any] = []
        if batch_ref is not None:
            sql += " AND batch_id = ?"
            params.append(self._resolve_batch(batch_ref)["id"])
        if payee_ref is not None:
            sql += " AND payee_id = ?"
            params.append(self._resolve_payee(payee_ref)["id"])
        if status is not None:
            if status not in ("pending", "succeeded", "failed"):
                raise ValidationError(f"未知指令状态 {status!r}")
            sql += " AND status = ?"
            params.append(status)
        sql += " ORDER BY id"
        return [self._instruction_view(r)
                for r in self.conn.execute(sql, params).fetchall()]

    # ---------------------------------------------------------- 银行回执登记
    def register_bank_receipt(
        self,
        instruction_ref: Any,
        receipt_no: Optional[str] = None,
        success: bool = True,
        *,
        amount_cents: Optional[int] = None,
        result: Any = None,
        actor: str = "银行回单登记",
        note: Optional[str] = None,
    ) -> dict:
        """登记本地模拟银行按指令编号逐笔返回的回执。

        规则（事务内强制执行）：

        * 成功回执的金额必须与指令金额一致，否则拒绝且指令保持待回执；
        * 同一指令、同一回执号、同一结果的重送只记一次（``idempotent_repeat``）；
        * 同一回执号用于不同指令 → 拒绝；
        * 已有终态（成功/失败）的指令收到不同回执号或不同结果 → 拒绝；
        * 成功：指令转 ``succeeded``，实付按原 splits 归入各资助款；
          失败：指令转 ``failed``，其全部待占额释放。
        """
        if result is not None:
            if isinstance(result, BankResult):
                receipt_no = receipt_no or result.receipt_no
                amount_cents = amount_cents if amount_cents is not None else result.amount_cents
                success = result.success
                if note is None:
                    note = result.message or None
            elif isinstance(result, Mapping):
                receipt_no = receipt_no or result.get("receipt_no")
                if amount_cents is None and result.get("amount_cents") is not None:
                    amount_cents = int(result["amount_cents"])
                if "success" in result:
                    success = bool(result["success"])
                elif "outcome" in result:
                    success = str(result["outcome"]).strip().lower() == "success"
                if note is None:
                    note = result.get("message")
            else:
                raise ValidationError(f"无法识别的银行结果对象: {result!r}")

        rcpt_no = _require_code(receipt_no, "回执号")
        if not isinstance(success, bool):
            raise ValidationError("success 必须是布尔值")
        reported_amount: Optional[int] = None
        if amount_cents is not None:
            reported_amount = validate_cents(amount_cents, "银行回执金额")

        instruction = self._resolve_instruction(instruction_ref)
        outcome = "success" if success else "failed"  # bank_receipts.outcome 取值
        instr_status = "succeeded" if success else "failed"  # payment_instructions.status
        now = self.clock()

        with self._settlement_tx():
            existing = self.conn.execute(
                "SELECT * FROM bank_receipts WHERE instruction_id = ?",
                (instruction["id"],),
            ).fetchone()
            if existing is not None:
                if (existing["receipt_no"] == rcpt_no
                        and existing["outcome"] == outcome):
                    view = self._instruction_view(
                        self.conn.execute(
                            "SELECT * FROM payment_instructions WHERE id=?",
                            (instruction["id"],)).fetchone()
                    )
                    return {"idempotent_repeat": True, "instruction": view,
                            "receipt": dict(existing)}
                raise ConflictError(
                    f"指令 {instruction['instruction_no']} 已有终态回执 "
                    f"{existing['receipt_no']}（{existing['outcome']}）；"
                    f"收到不同回执 {rcpt_no}（{outcome}）须拒绝"
                )

            same_receipt = self.conn.execute(
                "SELECT instruction_id FROM bank_receipts WHERE receipt_no = ?",
                (rcpt_no,),
            ).fetchone()
            if same_receipt is not None and same_receipt["instruction_id"] != instruction["id"]:
                other = self.conn.execute(
                    "SELECT instruction_no FROM payment_instructions WHERE id = ?",
                    (same_receipt["instruction_id"],),
                ).fetchone()
                raise ConflictError(
                    f"回执号 {rcpt_no} 已用于指令 {other['instruction_no']}；"
                    "同一回执号不得用于不同指令"
                )

            if success:
                matched_amount = int(instruction["amount_cents"])
                if reported_amount is not None and reported_amount != matched_amount:
                    raise ValidationError(
                        f"指令 {instruction['instruction_no']} 成功金额 "
                        f"{reported_amount} 分与指令金额 {matched_amount} 分不一致，"
                        "拒绝登记（指令仍为待回执）"
                    )
                stored_amount = matched_amount
            else:
                stored_amount = reported_amount

            raw = None
            if result is not None:
                try:
                    raw = json.dumps(
                        result.to_dict() if isinstance(result, BankResult) else dict(result),
                        ensure_ascii=False, default=str)
                except Exception:  # noqa: BLE001 - 原始快照仅为备查
                    raw = None

            cur = self.conn.execute(
                """INSERT INTO bank_receipts(
                       instruction_id, receipt_no, outcome, reported_amount_cents,
                       bank_message, raw_json, received_at, registered_at, registered_by)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (instruction["id"], rcpt_no, outcome, stored_amount, note, raw,
                 now, now, actor),
            )
            receipt_id = int(cur.lastrowid)
            self.conn.execute(
                "UPDATE payment_instructions SET status = ?, terminal_at = ? WHERE id = ?",
                (instr_status, now, instruction["id"]),
            )
            split_summary = [
                dict(r) for r in self.conn.execute(
                    """SELECT pis.funding_id, f.fund_code, pis.amount_cents
                         FROM payment_instruction_splits pis
                         JOIN funding_sources f ON f.id = pis.funding_id
                        WHERE pis.instruction_id = ? ORDER BY pis.funding_id""",
                    (instruction["id"],)).fetchall()
            ]
            self._audit(
                "bank_receipt_registered",
                {"receipt_id": receipt_id,
                 "instruction_id": instruction["id"],
                 "instruction_no": instruction["instruction_no"],
                 "receipt_no": rcpt_no, "outcome": outcome,
                 "amount_cents": instruction["amount_cents"],
                 "reported_amount_cents": stored_amount,
                 "splits": split_summary, "note": note},
                actor=actor,
            )
            row = self.conn.execute(
                "SELECT * FROM payment_instructions WHERE id = ?",
                (instruction["id"],),
            ).fetchone()
            view = self._instruction_view(row)
            receipt_row = self.conn.execute(
                "SELECT * FROM bank_receipts WHERE id = ?", (receipt_id,)
            ).fetchone()
        return {
            "idempotent_repeat": False,
            "instruction": view,
            "receipt": dict(receipt_row),
            "released_occupation_cents": (
                int(instruction["amount_cents"]) if not success else 0
            ),
        }

    # ---------------------------------------------------------- 对账
    def settlement_reconciliation(
        self,
        *,
        payee_ref: Any = None,
        funding_ref: Any = None,
    ) -> dict:
        """重开库后仍可核对的结算对账报告。

        ``fundings``：每笔资助款的额度/已追加/待回执占额/实付占额/占用合计/
        剩余额度/当前应得；
        ``rows``：每个“收款人 × 资助款”组合的应得、待回执、实付、失败、
        多付（``max(0, 实付-应得)``）与可安排额
        （``max(0, 应得-实付-待回执)``）；
        ``payee_totals``：按收款人汇总（多付/可安排按同一资助款口径逐款计算后
        再加总，绝不跨款净额抵扣）。
        """
        payee = self._resolve_payee(payee_ref) if payee_ref is not None else None
        funding = self._resolve_funding(funding_ref) if funding_ref is not None else None

        fee_map: Dict[Tuple[int, int], int] = {}
        for u in self._fee_unit_rows(link_filter="linked"):
            if payee is not None and int(u["payee_id"]) != payee["id"]:
                continue
            if funding is not None and int(u["funding_id"]) != funding["id"]:
                continue
            key = (int(u["payee_id"]), int(u["funding_id"]))
            fee_map[key] = fee_map.get(key, 0) + int(u["rate_cents"])

        agg = self._split_aggregates()
        keys = set(fee_map.keys())
        for (pid, fid, st), _amt in agg.items():
            if payee is not None and pid != payee["id"]:
                continue
            if funding is not None and fid != funding["id"]:
                continue
            keys.add((pid, fid))
        # 已建立“评委→收款人”关联且该实辩已配置结算的 (收款人, 资助款) 组合
        # 即使当前应得为 0（费用全部被回避作废）且尚无任何指令，也在对账中列零行，
        # 保证财务能按收款人核对完整口径。
        for r in self.conn.execute(
            """SELECT DISTINCT l.payee_id AS pid, ds.funding_id AS fid
                 FROM judge_payee_links l
                 JOIN judges j ON j.id = l.judge_id
                 JOIN debate_settlements ds ON ds.debate_id = j.debate_id"""
        ).fetchall():
            pid, fid = int(r["pid"]), int(r["fid"])
            if payee is not None and pid != payee["id"]:
                continue
            if funding is not None and fid != funding["id"]:
                continue
            keys.add((pid, fid))

        payees = {
            r["id"]: dict(r) for r in self.conn.execute("SELECT * FROM payees").fetchall()
        }
        fundings = {
            r["id"]: dict(r) for r in self.conn.execute("SELECT * FROM funding_sources").fetchall()
        }

        rows: List[dict] = []
        for pid, fid in sorted(
            keys,
            key=lambda k: (payees.get(k[0], {}).get("payee_code", f"#{k[0]}"),
                           fundings.get(k[1], {}).get("fund_code", f"#{k[1]}")),
        ):
            earned = fee_map.get((pid, fid), 0)
            pending = agg.get((pid, fid, "pending"), 0)
            paid = agg.get((pid, fid, "succeeded"), 0)
            failed = agg.get((pid, fid, "failed"), 0)
            overpaid = max(0, paid - earned)
            available = max(0, earned - paid - pending)
            p = payees.get(pid, {})
            f = fundings.get(fid, {})
            rows.append({
                "payee_id": pid,
                "payee_code": p.get("payee_code"),
                "payee_name": p.get("name"),
                "funding_id": fid,
                "fund_code": f.get("fund_code"),
                "fund_name": f.get("name"),
                "earned_cents": earned,
                "pending_cents": pending,
                "paid_cents": paid,
                "failed_cents": failed,
                "overpaid_cents": overpaid,
                "available_cents": available,
            })

        payee_totals: Dict[int, dict] = {}
        for r in rows:
            t = payee_totals.setdefault(r["payee_id"], {
                "payee_id": r["payee_id"], "payee_code": r["payee_code"],
                "payee_name": r["payee_name"],
                "earned_cents": 0, "pending_cents": 0, "paid_cents": 0,
                "failed_cents": 0, "overpaid_cents": 0, "available_cents": 0,
            })
            for col in ("earned_cents", "pending_cents", "paid_cents",
                        "failed_cents", "overpaid_cents", "available_cents"):
                t[col] += r[col]
        payee_total_list = [payee_totals[pid]
                            for pid in sorted(payee_totals,
                                              key=lambda i: payee_totals[i]["payee_code"])]

        funding_ids = [funding["id"]] if funding is not None else sorted(fundings)
        funding_views = [self._funding_view(fid) for fid in funding_ids]

        batch_count = self.conn.execute(
            "SELECT COUNT(*) AS c FROM payment_batches").fetchone()["c"]
        instruction_counts = {
            st: self.conn.execute(
                "SELECT COUNT(*) AS c FROM payment_instructions WHERE status=?",
                (st,)).fetchone()["c"]
            for st in ("pending", "succeeded", "failed")
        }
        return {
            "currency": "CNY-cent",
            "generated_at": self.clock(),
            "fundings": funding_views,
            "rows": rows,
            "payee_totals": payee_total_list,
            "batch_count": int(batch_count),
            "instruction_counts": instruction_counts,
        }

    def payee_report(self, payee_ref: Any) -> dict:
        """单个收款人的完整结算卡：逐款对账行 + 当前费用明细 + 全部指令。"""
        payee = self._resolve_payee(payee_ref)
        return {
            "payee": dict(payee),
            "reconciliation": self.settlement_reconciliation(payee_ref=payee["payee_code"]),
            "fee_lines": self.list_fee_lines(payee_ref=payee["payee_code"]),
            "instructions": self.list_payment_instructions(payee_ref=payee["payee_code"]),
        }

    # ---------------------------------------------------------- 审计便捷查询
    def settlement_audit_trail(self, limit: Optional[int] = None) -> List[dict]:
        sql = ("SELECT * FROM audit_log WHERE action IN ("
               "'payee_registered','funding_registered','funding_quota_added',"
               "'debate_settlement_enabled','judge_payee_linked',"
               "'payment_batch_created','bank_receipt_registered') ORDER BY id")
        if limit is not None:
            sql += f" LIMIT {int(limit)}"  # limit 为内部 int，无注入面
        return [dict(r) for r in self.conn.execute(sql).fetchall()]


# 财务口径的语义别名（规范实现仍在上面的方法中，行为完全一致）。
SettlementMixin.register_funding_source = SettlementMixin.register_funding
SettlementMixin.create_funding = SettlementMixin.register_funding
SettlementMixin.add_quota = SettlementMixin.add_funding_quota
SettlementMixin.top_up_funding_quota = SettlementMixin.add_funding_quota
SettlementMixin.create_payee = SettlementMixin.register_payee
SettlementMixin.add_payee = SettlementMixin.register_payee
SettlementMixin.enable_settlement = SettlementMixin.enable_debate_settlement
SettlementMixin.configure_debate_settlement = SettlementMixin.enable_debate_settlement
SettlementMixin.setup_settlement = SettlementMixin.enable_debate_settlement
SettlementMixin.link_judge_to_payee = SettlementMixin.link_judge_payee
SettlementMixin.associate_judge_with_payee = SettlementMixin.link_judge_payee
SettlementMixin.create_settlement_batch = SettlementMixin.create_payment_batch
SettlementMixin.generate_payment_batch = SettlementMixin.create_payment_batch
SettlementMixin.generate_batch = SettlementMixin.create_payment_batch
SettlementMixin.create_batch = SettlementMixin.create_payment_batch
SettlementMixin.register_bank_result = SettlementMixin.register_bank_receipt
SettlementMixin.register_receipt = SettlementMixin.register_bank_receipt
SettlementMixin.record_bank_receipt = SettlementMixin.register_bank_receipt
SettlementMixin.settlement_report = SettlementMixin.settlement_reconciliation
SettlementMixin.finance_reconciliation = SettlementMixin.settlement_reconciliation
SettlementMixin.reconcile_settlement = SettlementMixin.settlement_reconciliation
SettlementMixin.list_batches = SettlementMixin.list_payment_batches
SettlementMixin.get_batch = SettlementMixin.get_payment_batch
SettlementMixin.list_settlement_fee_lines = SettlementMixin.list_fee_lines
SettlementMixin.list_unlinked_fees = SettlementMixin.unlinked_fee_units

