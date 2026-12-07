"""淘汰杯赛管理（杯赛树、开赛接入、裁决采用、暂停/恢复/重打）。

本模块以 mixin 形式挂在 :class:`~debate_league.service.LeagueService` 上，
复用同一 SQLite 连接与事务、同一套单场实辩入口（预登记/指派/评分/签章/回避/补评）。

核心模型
--------
- 杯赛 ``cups`` 与按对阵位置排列的参赛队 ``cup_entrants``；
- 淘汰树 ``cup_fixtures``：首轮席位直接是学校，后续轮次的席位来自前置对阵的胜者；
- 对阵与实辩（debate）通过 ``cup_fixture_debates`` 多对一挂接：同一对阵同时
  只有一场 active 实辩；一场实辩一生只能接入一次（退出后也不得复用）；
- 主持人通过签章明确“采用裁决”（``cup_adoptions``），平局签章不可采用；
- 已采用裁决所依据的**有效分集合**发生变化（有效分作废或新增有效分）即暂停，
  暂停（``cup_suspensions``）按对阵树向下游传播；多处暂停分别生效、分别解除；
- 重新采用时：胜者学校未变 → 原席位恢复、下游实辩沿用原分；胜者改变 →
  原席位及整棵下游子树的实辩退出杯赛（withdrawn，永不复用），由正确队伍另开。

所有写方法都在单一数据库事务内完成状态迁移并写 ``audit_log``，重开数据库后
全部状态可直接从表中重算，无需内存缓存。
"""

import json
import sqlite3
from typing import Any, Dict, List, Optional, Tuple

from .errors import ConflictError, NotFoundError, ValidationError


# --------------------------------------------------------------------- 工具函数
def is_power_of_two(n: int) -> bool:
    return n >= 4 and (n & (n - 1)) == 0


def score_fingerprint(conn, debate_id: int) -> str:
    """当前有效分集合的稳定指纹（含回避作废后的重算结果）。

    采用后的裁决只要出现“有效分作废”或“新增有效分”，指纹即变化；
    未交回执、指派改派等不产生有效分变化的动作不会改变指纹，因此
    “分数未变的回避申报保持原晋级状态”。
    """
    rows = conn.execute(
        """
        SELECT item_id, team_id, judge_id, score
          FROM scores
         WHERE debate_id = ? AND status = 'valid'
         ORDER BY item_id, team_id, judge_id
        """,
        (debate_id,),
    ).fetchall()
    lines = [f"{r['item_id']}:{r['team_id']}:{r['judge_id']}={r['score']}" for r in rows]
    return "|".join(lines)


class CupMixin:
    """LeagueService 的杯赛能力（依赖宿主类的连接、时钟与审计方法）。"""

    # ============================================================ 建杯赛
    def create_cup(self, code: str, name: str, school_refs: List[Any]) -> int:
        """按对阵位置排列的学校创建淘汰杯赛；每校一队，队数为 2 的幂且 >=4。"""
        if not isinstance(school_refs, (list, tuple)) or not school_refs:
            raise ValidationError("参赛学校列表不能为空")
        team_count = len(school_refs)
        if not is_power_of_two(team_count):
            raise ValidationError(
                f"参赛队数 {team_count} 必须是 2 的整数次幂且至少 4 队（4/8/16/…）"
            )

        # 先解析全部学校，再做重复校验，避免半成品入库
        schools = [self._resolve_school(ref) for ref in school_refs]
        school_ids = [r["id"] for r in schools]
        if len(set(school_ids)) != team_count:
            raise ValidationError("同一学校在一个杯赛中至多一支参赛队，列表存在重复学校")

        now = self.clock()
        try:
            cur = self.conn.execute(
                "INSERT INTO cups(code, name, team_count, created_at) VALUES (?, ?, ?, ?)",
                (code, name, team_count, now),
            )
        except sqlite3.IntegrityError as exc:
            raise ConflictError(f"杯赛代码 {code} 已存在") from exc
        cup_id = int(cur.lastrowid)

        for position, school in enumerate(school_ids):
            self.conn.execute(
                "INSERT INTO cup_entrants(cup_id, position, school_id) VALUES (?, ?, ?)",
                (cup_id, position, school),
            )

        # 首轮：相邻两队对阵（位置 0v1、2v3 …）
        first_round = team_count // 2
        for pos in range(first_round):
            self.conn.execute(
                """INSERT INTO cup_fixtures(
                       cup_id, round_no, position,
                       slot_a_entrant, slot_b_entrant,
                       slot_a_predecessor_id, slot_b_predecessor_id)
                   VALUES (?, 1, ?, ?, ?, NULL, NULL)""",
                (cup_id, pos, pos * 2, pos * 2 + 1),
            )

        # 之后每轮：相邻两场的胜者按原位置进入下一轮
        fixture_count = first_round
        round_no = 2
        while fixture_count > 1:
            prev_count = fixture_count
            fixture_count //= 2
            prev = self.conn.execute(
                "SELECT id, position FROM cup_fixtures WHERE cup_id=? AND round_no=? "
                "ORDER BY position",
                (cup_id, round_no - 1),
            ).fetchall()
            prev_by_pos = {r["position"]: r["id"] for r in prev}
            for pos in range(fixture_count):
                self.conn.execute(
                    """INSERT INTO cup_fixtures(
                           cup_id, round_no, position,
                           slot_a_entrant, slot_b_entrant,
                           slot_a_predecessor_id, slot_b_predecessor_id)
                       VALUES (?, ?, ?, NULL, NULL, ?, ?)""",
                    (
                        cup_id, round_no, pos,
                        prev_by_pos[pos * 2],
                        prev_by_pos[pos * 2 + 1],
                    ),
                )
            round_no += 1

        self._audit(
            "cup_created",
            {
                "cup_id": cup_id,
                "code": code,
                "team_count": team_count,
                "schools": [
                    {"position": i, "school_id": sid} for i, sid in enumerate(school_ids)
                ],
            },
            actor="杯赛管理",
        )
        self.conn.commit()
        return cup_id

    def list_cups(self) -> List[dict]:
        rows = self.conn.execute(
            "SELECT id, code, name, team_count, created_at FROM cups ORDER BY id"
        ).fetchall()
        result = []
        for r in rows:
            d = dict(r)
            d["champion"] = self._champion_of(r["id"])
            result.append(d)
        return result

    # ----------------------------------------------------------- 杯赛内部读取
    def _get_cup(self, cup_id: int) -> sqlite3.Row:
        row = self.conn.execute("SELECT * FROM cups WHERE id=?", (cup_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"杯赛 {cup_id} 不存在")
        return row

    def _get_fixture(self, fixture_id: int) -> sqlite3.Row:
        row = self.conn.execute(
            "SELECT * FROM cup_fixtures WHERE id=?", (fixture_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(f"对阵 {fixture_id} 不存在")
        return row

    def _fixtures(self, cup_id: int) -> List[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM cup_fixtures WHERE cup_id=? ORDER BY round_no, position",
            (cup_id,),
        ).fetchall()

    def _fixture_by_round_pos(self, cup_id: int, round_no: int, position: int) -> sqlite3.Row:
        row = self.conn.execute(
            "SELECT * FROM cup_fixtures WHERE cup_id=? AND round_no=? AND position=?",
            (cup_id, round_no, position),
        ).fetchone()
        if row is None:
            raise NotFoundError(f"杯赛 {cup_id} 不存在对阵 R{round_no}#{position}")
        return row

    def _entrants(self, cup_id: int) -> List[sqlite3.Row]:
        return self.conn.execute(
            """SELECT e.*, s.code AS school_code, s.name AS school_name
                 FROM cup_entrants e JOIN schools s ON s.id = e.school_id
                WHERE e.cup_id=? ORDER BY e.position""",
            (cup_id,),
        ).fetchall()

    def _entrant_school(self, cup_id: int, position: int) -> sqlite3.Row:
        row = self.conn.execute(
            """SELECT s.* FROM cup_entrants e
                 JOIN schools s ON s.id = e.school_id
                WHERE e.cup_id=? AND e.position=?""",
            (cup_id, position),
        ).fetchone()
        if row is None:
            raise NotFoundError(f"杯赛 {cup_id} 不存在参赛位置 {position}")
        return row

    def _latest_adoption(self, fixture_id: int) -> Optional[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM cup_adoptions WHERE fixture_id=? ORDER BY id DESC LIMIT 1",
            (fixture_id,),
        ).fetchone()

    def _open_suspension_ids(self, adoption_id: int) -> List[int]:
        rows = self.conn.execute(
            "SELECT id FROM cup_suspensions WHERE affected_adoption_id=? AND status='open' "
            "ORDER BY id",
            (adoption_id,),
        ).fetchall()
        return [r["id"] for r in rows]

    def _is_adoption_effective(self, adoption_id: int) -> bool:
        row = self.conn.execute(
            "SELECT state FROM cup_adoptions WHERE id=?", (adoption_id,)
        ).fetchone()
        if row is None or row["state"] != "effective":
            return False
        return not self._open_suspension_ids(adoption_id)

    def _fixture_blocker(self, fixture: sqlite3.Row) -> Optional[dict]:
        """返回对阵当前不能开赛的原因（含上游暂停/换胜者/席位未决），无阻塞返回 None。"""
        cup_id = fixture["cup_id"]
        for slot, pred_col in (("A", "slot_a_predecessor_id"),
                               ("B", "slot_b_predecessor_id")):
            pred_id = fixture[pred_col]
            if pred_id is None:
                continue
            pred = self._get_fixture(pred_id)
            adoption = self._latest_adoption(pred_id)
            if adoption is None:
                return {
                    "type": "upstream_not_decided",
                    "slot": slot,
                    "upstream_fixture_id": pred_id,
                    "upstream_round": pred["round_no"],
                    "upstream_position": pred["position"],
                    "message": f"{slot} 席上游对阵（第 {pred['round_no']} 轮 #{pred['position']}）"
                               "尚未采用裁决，席位未决",
                }
            if not self._is_adoption_effective(adoption["id"]):
                return {
                    "type": "upstream_suspended",
                    "slot": slot,
                    "upstream_fixture_id": pred_id,
                    "upstream_round": pred["round_no"],
                    "upstream_position": pred["position"],
                    "upstream_state": adoption["state"],
                    "message": f"{slot} 席上游对阵的晋级处于暂停"
                               f"（{adoption['state']}），本对阵不能开赛",
                }
        return None

    def _seat_schools(self, fixture: sqlite3.Row) -> Dict[str, Optional[dict]]:
        """对阵两个席位当前对应的学校；未决/暂停时对应席位为 None。"""
        cup_id = fixture["cup_id"]
        seats: Dict[str, Optional[dict]] = {"A": None, "B": None}
        for slot, entrant_col, pred_col in (
            ("A", "slot_a_entrant", "slot_a_predecessor_id"),
            ("B", "slot_b_entrant", "slot_b_predecessor_id"),
        ):
            entrant_pos = fixture[entrant_col]
            pred_id = fixture[pred_col]
            if entrant_pos is not None:
                school = self._entrant_school(cup_id, entrant_pos)
                seats[slot] = {
                    "source": "entrant",
                    "entrant_position": entrant_pos,
                    "school_id": school["id"],
                    "school_code": school["code"],
                    "school_name": school["name"],
                }
            elif pred_id is not None:
                pred = self._get_fixture(pred_id)
                adoption = self._latest_adoption(pred_id)
                if adoption is not None and self._is_adoption_effective(adoption["id"]):
                    school = self.conn.execute(
                        "SELECT * FROM schools WHERE id=?",
                        (adoption["winner_school_id"],),
                    ).fetchone()
                    seats[slot] = {
                        "source": "fixture_winner",
                        "from_fixture_id": pred_id,
                        "from_round": pred["round_no"],
                        "from_position": pred["position"],
                        "from_adoption_id": adoption["id"],
                        "school_id": school["id"],
                        "school_code": school["code"],
                        "school_name": school["name"],
                    }
                else:
                    seats[slot] = {
                        "source": "fixture_winner",
                        "from_fixture_id": pred_id,
                        "from_round": pred["round_no"],
                        "from_position": pred["position"],
                        "school_id": None,
                        "pending": True,
                        "state": adoption["state"] if adoption is not None else "no_adoption",
                    }
        return seats

    def _active_debate_link(self, fixture_id: int) -> Optional[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM cup_fixture_debates WHERE fixture_id=? AND status='active' "
            "ORDER BY id DESC LIMIT 1",
            (fixture_id,),
        ).fetchone()

    def _all_debate_links(self, fixture_id: int) -> List[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM cup_fixture_debates WHERE fixture_id=? ORDER BY id",
            (fixture_id,),
        ).fetchall()

    def _champion_of(self, cup_id: int) -> Optional[dict]:
        """冠军：决赛（最后一轮唯一对阵）当前存在生效裁决时为其胜者；否则暂缺。"""
        final = self.conn.execute(
            "SELECT * FROM cup_fixtures WHERE cup_id=? ORDER BY round_no DESC, position LIMIT 1",
            (cup_id,),
        ).fetchone()
        if final is None:
            return None
        adoption = self._latest_adoption(final["id"])
        if adoption is None or not self._is_adoption_effective(adoption["id"]):
            return None
        school = self.conn.execute(
            "SELECT id, code, name FROM schools WHERE id=?",
            (adoption["winner_school_id"],),
        ).fetchone()
        return {
            "school_id": school["id"],
            "school_code": school["code"],
            "school_name": school["name"],
            "adoption_id": adoption["id"],
            "seal_no": adoption["seal_no"],
            "final_fixture_id": final["id"],
        }

    # ============================================================ 开赛接入
    def open_cup_fixture(self, fixture_id: int, debate_id: int) -> dict:
        """为对阵开赛：接入一场预登记、未用于杯赛、未交分/签章的实辩。

        若该杯赛已启用场地管理，则开赛必须走现场放行闸门（现行预约时段、
        房间腾空、前序清场等），由 :meth:`VenueMixin.venue_open_fixture`
        在同一事务内完成“接入实辩 + 占用房间”；未启用场地管理的杯赛沿用原流程。
        """
        fixture = self._get_fixture(fixture_id)
        if self._cup_venue_enabled(fixture["cup_id"]):
            return self.venue_open_fixture(fixture_id, debate_id)
        attached = self._attach_cup_debate(fixture_id, debate_id, self.clock())
        self.conn.commit()
        return self.fixture_detail(fixture_id)

    def _attach_cup_debate(self, fixture_id: int, debate_id: int, now: str) -> dict:
        """开赛接入的全部校验与 ``cup_fixture_debates`` 写入（不提交事务）。

        供普通 :meth:`open_cup_fixture` 与场地现场放行在同一写事务内复用，
        保证“接入实辩”与“占用房间”原子完成；并发下由调用方的
        ``BEGIN IMMEDIATE`` 写事务串行化。
        """
        fixture = self._get_fixture(fixture_id)
        cup = self._get_cup(fixture["cup_id"])
        debate = self._get_debate(debate_id)

        # 1) 实辩此前未用于任何杯赛（含已退出的历史接入）
        prior = self.conn.execute(
            "SELECT id, status, fixture_id FROM cup_fixture_debates WHERE debate_id=?",
            (debate_id,),
        ).fetchone()
        if prior is not None:
            raise ConflictError(
                f"实辩 {debate_id} 已接入过杯赛对阵 {prior['fixture_id']}"
                f"（状态 {prior['status']}）；退出的实辩也不能再次用于杯赛"
            )

        # 2) 未交分且未签章
        score_count = self.conn.execute(
            "SELECT COUNT(*) AS c FROM scores WHERE debate_id=?", (debate_id,)
        ).fetchone()["c"]
        seal_count = self.conn.execute(
            "SELECT COUNT(*) AS c FROM seals WHERE debate_id=?", (debate_id,)
        ).fetchone()["c"]
        if score_count or seal_count:
            raise ValidationError(
                f"实辩 {debate_id} 已交分（{score_count} 条）或已签章（{seal_count} 份），"
                "开赛只接受未交分、未签章的预登记实辩"
            )

        # 3) 上游席位必须已决且未暂停（未决时无法比对席位学校，优先报阻塞）
        blocker = self._fixture_blocker(fixture)
        if blocker is not None:
            raise ConflictError(f"对阵 {fixture_id} 暂不能开赛：{blocker['message']}")

        # 4) 实辩 A、B 两队学校须分别与对阵两个可用席位一致
        teams = self.conn.execute(
            "SELECT side, school_id FROM teams WHERE debate_id=? ORDER BY side",
            (debate_id,),
        ).fetchall()
        side_school = {r["side"]: r["school_id"] for r in teams}
        if set(side_school) != {"A", "B"}:
            raise ValidationError(f"实辩 {debate_id} 必须同时登记 A、B 两队")
        seats = self._seat_schools(fixture)
        expected = {"A": seats["A"]["school_id"], "B": seats["B"]["school_id"]}
        if side_school["A"] != expected["A"] or side_school["B"] != expected["B"]:
            def _label(sid):
                if sid is None:
                    return "<未决>"
                r = self.conn.execute(
                    "SELECT code, name FROM schools WHERE id=?", (sid,)
                ).fetchone()
                return f"{r['code']}·{r['name']}"
            raise ValidationError(
                "实辩两队学校与对阵席位不一致："
                f"需要 A={_label(expected['A'])}、B={_label(expected['B'])}，"
                f"实辩为 A={_label(side_school['A'])}、B={_label(side_school['B'])}"
            )

        # 5) 同一对阵同时只能有一场在用实辩
        if self._active_debate_link(fixture_id) is not None:
            raise ConflictError(f"对阵 {fixture_id} 已有一场在用实辩，不能同时开赛两场")

        try:
            cur = self.conn.execute(
                """INSERT INTO cup_fixture_debates(
                       cup_id, fixture_id, debate_id,
                       slot_a_school_id, slot_b_school_id,
                       status, attached_at)
                   VALUES (?, ?, ?, ?, ?, 'active', ?)""",
                (
                    cup["id"], fixture_id, debate_id,
                    expected["A"], expected["B"], now,
                ),
            )
        except sqlite3.IntegrityError as exc:
            # 并发竞态下部分唯一索引/全局唯一索引兜底
            raise ConflictError(
                f"对阵 {fixture_id} 开赛冲突（实辩 {debate_id} 可能已被其他连接接入）：{exc}"
            ) from exc
        link_id = int(cur.lastrowid)
        self._audit(
            "cup_fixture_opened",
            {
                "cup_id": cup["id"],
                "fixture_id": fixture_id,
                "round": fixture["round_no"],
                "position": fixture["position"],
                "debate_id": debate_id,
                "link_id": link_id,
                "slot_a_school_id": expected["A"],
                "slot_b_school_id": expected["B"],
                "venue_managed": self._cup_venue_enabled(cup["id"]),
            },
            actor="杯赛管理",
        )
        return {
            "fixture": fixture,
            "cup": cup,
            "link_id": link_id,
            "expected": expected,
            "attached_at": now,
        }

    def _active_link_for_debate(self, debate_id: int) -> Optional[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM cup_fixture_debates WHERE debate_id=? AND status='active'",
            (debate_id,),
        ).fetchone()

    def _guard_cup_paused(self, debate_id: int, action: str) -> None:
        """收分/签章闸门：暂停中的下游杯赛实辩暂停收分、签章与产生晋级。

        起源实辩本身（自身裁决 self_suspended）不在此列——它仍须按现有规则
        补评、重新签章，主持人才能重新采用裁决；这里只拦“受上游影响”的实辩。
        """
        link = self._active_link_for_debate(debate_id)
        if link is None:
            return
        fixture = self._get_fixture(link["fixture_id"])
        blocker = self._fixture_blocker(fixture)
        if blocker is not None:
            raise ConflictError(
                f"对阵（第 {fixture['round_no']} 轮 #{fixture['position']}）的实辩 "
                f"{debate_id} 因上游席位未决/暂停（{blocker['type']}）"
                f"已暂停，不能{action}；待上游采用新裁决后恢复或重打"
            )
        adoption = self._latest_adoption(link["fixture_id"])
        if adoption is not None:
            upstream_open = self.conn.execute(
                "SELECT reason_code FROM cup_suspensions "
                "WHERE affected_adoption_id=? AND status='open' "
                "AND origin_adoption_id <> affected_adoption_id ORDER BY id",
                (adoption["id"],),
            ).fetchall()
            if upstream_open:
                reasons = [r["reason_code"] for r in upstream_open]
                raise ConflictError(
                    f"对阵（第 {fixture['round_no']} 轮 #{fixture['position']}）的实辩 "
                    f"{debate_id} 因上游暂停（{', '.join(reasons)}）已暂停，"
                    f"不能{action}；待上游恢复后继续，或按重打另开新实辩"
                )

    # ============================================================ 采用裁决
    def adopt_cup_verdict(self, fixture_id: int, chair_name: str,
                          seal_ref: Optional[int] = None) -> dict:
        """主持人明确采用本场实辩基于当前分数签出的裁决。

        - 平局（winner_side='tie'）签章只供追查，不能产生晋级；
        - 采用的必须是该场实辩最新一份、且与当前有效分一致的签章；
        - 已采用裁决后再采用（同场新签章）须先处于暂停，且必须使用新签章；
        - 胜者仍是原队 → 恢复；胜者改变 → 旧席位与下游子树全部退出重打。
        """
        if not chair_name or not chair_name.strip():
            raise ValidationError("主持人姓名不能为空")
        fixture = self._get_fixture(fixture_id)
        cup = self._get_cup(fixture["cup_id"])
        link = self._active_debate_link(fixture_id)
        if link is None:
            raise ConflictError(f"对阵 {fixture_id} 还没有在用实辩，无法采用裁决")
        debate_id = link["debate_id"]

        seals = self.list_seals(debate_id)
        if not seals:
            raise ValidationError(f"实辩 {debate_id} 尚无签章，主持人须先签章才能采用裁决")
        if seal_ref is None:
            seal = seals[-1]
        else:
            match = [s for s in seals if s["seal_no"] == int(seal_ref)]
            if not match:
                raise NotFoundError(f"实辩 {debate_id} 没有签章 #{seal_ref}")
            seal = match[0]
        if seal["id"] != seals[-1]["id"]:
            raise ValidationError(
                f"只能采用最新签章（#{seals[-1]['seal_no']}）；"
                f"#{seal['seal_no']} 之后已有新签章"
            )

        if seal["winner_side"] == "tie":
            raise ValidationError(
                f"签章 #{seal['seal_no']} 为平局（tie），平局签章只供追查，"
                "不能采用产生晋级；请按单场流程补评后重新签章"
            )

        current_fp = score_fingerprint(self.conn, debate_id)
        seal_row = self.conn.execute(
            "SELECT snapshot_json FROM seals WHERE id=?", (seal["id"],)
        ).fetchone()
        snapshot = json.loads(seal_row["snapshot_json"])
        seal_fp = snapshot.get("score_fingerprint")
        if seal_fp is None:
            # 兼容旧库签章：快照不含指纹时以现行重算结果为准
            seal_fp = current_fp
        if seal_fp != current_fp:
            raise ConflictError(
                f"签章 #{seal['seal_no']} 之后该场有效分已变化，"
                "该签章不再代表当前裁决；请基于当前分数重新签章后再采用"
            )

        winner_side = seal["winner_side"]
        winner_team = self.conn.execute(
            "SELECT * FROM teams WHERE debate_id=? AND side=?",
            (debate_id, winner_side),
        ).fetchone()
        winner_school_id = winner_team["school_id"]

        seats = self._seat_schools(fixture)
        winner_seat = seats[winner_side]
        if winner_seat.get("school_id") != winner_school_id:
            raise ValidationError(
                "签章胜队学校与对阵席位学校不一致，不能采用"
            )
        winner_entrant_position = self._entrant_position_of_school(cup["id"], winner_school_id)

        prior = self._latest_adoption(fixture_id)
        now = self.clock()

        if prior is not None and prior["debate_id"] == debate_id:
            # 同一场实辩上的再次采用：必须先因分数变动进入暂停，且使用新签章
            if self._is_adoption_effective(prior["id"]):
                raise ConflictError(
                    "该对阵的裁决已生效；只有已采用裁决的有效分发生变动并进入暂停后，"
                    "才能采用新签章"
                )
            if seal["id"] <= prior["seal_id"]:
                raise ValidationError(
                    f"暂停后重新采用必须使用本次分数变动之后新签的签章"
                    f"（需晚于原签章 #{prior['seal_no']}）"
                )
        elif prior is not None:
            # 历史裁决属于已退出的旧实辩（换胜者重打）：新实辩是全新的首次采用，
            # 不要求新签章序号，但旧裁决必须已失效，且当前不能还有在用的旧裁决
            if self._is_adoption_effective(prior["id"]):
                raise ConflictError(
                    "该对阵已有生效裁决且属于另一场实辩，状态异常；请先处理上游变更"
                )

        cur = self.conn.execute(
            """INSERT INTO cup_adoptions(
                   cup_id, fixture_id, debate_id, seal_id, seal_no,
                   winner_side, winner_school_id, winner_entrant_position,
                   score_fingerprint, adopted_at, state)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'effective')""",
            (
                cup["id"], fixture_id, debate_id, seal["id"], seal["seal_no"],
                winner_side, winner_school_id, winner_entrant_position,
                current_fp, now,
            ),
        )
        adoption_id = int(cur.lastrowid)

        outcome = {"kind": "first_adoption"}
        if prior is not None and prior["debate_id"] == debate_id:
            # 同场实辩的重新采用才走恢复/换胜者分支；
            # 重打新实辩的首次采用（prior 属已退出旧实辩）不重复处置下游
            same_winner = prior["winner_school_id"] == winner_school_id
            if same_winner:
                outcome = self._restore_same_winner(prior, adoption_id, now)
            else:
                outcome = self._apply_winner_change(prior, adoption_id, now)
        elif prior is not None:
            outcome = {
                "kind": "replay_first_adoption",
                "superseded_prior_adoption_id": prior["id"],
                "message": "重打实辩的首次采用；旧实辩的裁决已随上游换胜者失效",
            }

        self._audit(
            "cup_verdict_adopted",
            {
                "cup_id": cup["id"],
                "fixture_id": fixture_id,
                "round": fixture["round_no"],
                "position": fixture["position"],
                "debate_id": debate_id,
                "adoption_id": adoption_id,
                "seal_id": seal["id"],
                "seal_no": seal["seal_no"],
                "winner_side": winner_side,
                "winner_school_id": winner_school_id,
                "outcome": outcome,
            },
            actor=chair_name.strip(),
        )
        self.conn.commit()
        return self.fixture_detail(fixture_id)

    def _entrant_position_of_school(self, cup_id: int, school_id: int) -> int:
        row = self.conn.execute(
            "SELECT position FROM cup_entrants WHERE cup_id=? AND school_id=?",
            (cup_id, school_id),
        ).fetchone()
        if row is None:
            raise ValidationError(f"学校 {school_id} 不是杯赛 {cup_id} 参赛校")
        return row["position"]

    # ------------------------------------------------- 恢复：胜者仍是原队
    def _restore_same_winner(self, prior: sqlite3.Row, new_adoption_id: int,
                             now: str) -> dict:
        """原席位恢复；因这处暂停的下游实辩沿用原分数与晋级，逐场解封。"""
        self.conn.execute(
            "UPDATE cup_adoptions SET state='restored_same_winner', "
            "replaced_by_adoption_id=? WHERE id=?",
            (new_adoption_id, prior["id"]),
        )
        opened = self.conn.execute(
            "SELECT id, affected_adoption_id FROM cup_suspensions "
            "WHERE origin_adoption_id=? AND status='open' ORDER BY id",
            (prior["id"],),
        ).fetchall()
        restored_affected: List[int] = []
        for s in opened:
            self._resolve_suspension(s["id"], "restored", now,
                                     {"new_adoption_id": new_adoption_id,
                                      "reason": "same_winner_re_adopted"})
            if s["affected_adoption_id"] not in restored_affected:
                restored_affected.append(s["affected_adoption_id"])

        # 受影响的下游裁决：只有再无任何其他未结束暂停（多处暂停独立计数），
        # 才恢复为生效，原分、原晋级继续沿用；否则维持 upstream_suspended。
        restored_adoptions: List[int] = []
        for affected_id in restored_affected:
            if affected_id == prior["id"]:
                continue
            if not self._open_suspension_ids(affected_id):
                self.conn.execute(
                    "UPDATE cup_adoptions SET state='effective' WHERE id=? "
                    "AND state='upstream_suspended'",
                    (affected_id,),
                )
                restored_adoptions.append(affected_id)

        return {
            "kind": "restored_same_winner",
            "prior_adoption_id": prior["id"],
            "new_adoption_id": new_adoption_id,
            "restored_suspension_ids": [r["id"] for r in opened],
            "restored_downstream_adoption_ids": restored_adoptions,
            "message": "新裁决胜者仍是原队，原席位恢复；下游实辩沿用原分数与晋级",
        }

    # ------------------------------------------------- 换胜者：整棵子树退出
    def _apply_winner_change(self, prior: sqlite3.Row, new_adoption_id: int,
                             now: str) -> dict:
        """确认换胜者：旧裁决作废，沿原席位开赛的下游实辩整棵退出杯赛。"""
        self.conn.execute(
            "UPDATE cup_adoptions SET state='superseded_winner_changed', "
            "replaced_by_adoption_id=? WHERE id=?",
            (new_adoption_id, prior["id"]),
        )
        # 本处暂停全部以“换胜者退出”结案
        opened = self.conn.execute(
            "SELECT id FROM cup_suspensions WHERE origin_adoption_id=? AND status='open'",
            (prior["id"],),
        ).fetchall()
        for s in opened:
            self._resolve_suspension(s["id"], "withdrawn", now,
                                     {"new_adoption_id": new_adoption_id,
                                      "reason": "winner_changed"})

        withdrawn_debates: List[int] = []
        invalidated_adoptions: List[int] = []
        # 从原胜者所在的下游席位开始，沿对阵树向下走整棵子树
        child_fixture_id, child_slot = self._child_fixture_slot(prior["fixture_id"],
                                                                 prior["winner_school_id"])
        frontier = []
        if child_fixture_id is not None:
            frontier.append((child_fixture_id, child_slot))

        while frontier:
            fx_id, slot = frontier.pop(0)
            fx = self._get_fixture(fx_id)
            reason = (
                f"上游第 {self._get_fixture(prior['fixture_id'])['round_no']} 轮对阵"
                f"换胜者，{slot} 席原队伍的晋级失效，本对阵实辩须由正确队伍另开一场"
            )
            link = self._active_debate_link(fx_id)
            if link is not None:
                self.conn.execute(
                    "UPDATE cup_fixture_debates SET status='withdrawn', withdrawn_at=?, "
                    "withdraw_reason=? WHERE id=?",
                    (now, reason, link["id"]),
                )
                withdrawn_debates.append(link["debate_id"])
            child_adoption = self._latest_adoption(fx_id)
            if child_adoption is not None and child_adoption["id"] != new_adoption_id:
                # 该下游裁决由旧席位产生 → 无论此前是生效还是暂停，一律失效
                self.conn.execute(
                    "UPDATE cup_adoptions SET state='invalidated_downstream' WHERE id=?",
                    (child_adoption["id"],),
                )
                invalidated_adoptions.append(child_adoption["id"])
                # 其名下全部未结束暂停（含自身暂停与各上游传播暂停）一次性结案，
                # 避免旧裁决已失效却残留 open 暂停影响重打后的新裁决视图
                for s in self.conn.execute(
                    "SELECT id FROM cup_suspensions WHERE status='open' AND "
                    "(affected_adoption_id=? OR origin_adoption_id=?)",
                    (child_adoption["id"], child_adoption["id"]),
                ).fetchall():
                    self._resolve_suspension(s["id"], "withdrawn", now,
                                             {"reason": "upstream_winner_changed"})
                next_fx, next_slot = self._child_fixture_slot(
                    fx_id, child_adoption["winner_side"])
            else:
                # 尚未采用裁决：沿固定的同槽席位继续向下清理在用实辩
                next_fx, next_slot = self._child_fixture_slot(fx_id, slot)
            if next_fx is not None:
                frontier.append((next_fx, next_slot))

        return {
            "kind": "winner_changed",
            "prior_adoption_id": prior["id"],
            "new_adoption_id": new_adoption_id,
            "withdrawn_debate_ids": withdrawn_debates,
            "invalidated_adoption_ids": invalidated_adoptions,
            "message": "胜者改变：原席位下游实辩全部退出杯赛，每场须由正确队伍另开一场",
        }

    def _child_fixture_slot(self, fixture_id: int, winner_side: str
                            ) -> Tuple[Optional[int], Optional[str]]:
        """找到本对阵胜者进入的下游对阵及占据的槽位（A/B）；决赛无下游。"""
        row = self.conn.execute(
            "SELECT id, slot_a_predecessor_id, slot_b_predecessor_id FROM cup_fixtures "
            "WHERE slot_a_predecessor_id=? OR slot_b_predecessor_id=?",
            (fixture_id, fixture_id),
        ).fetchone()
        if row is None:
            return None, None
        if row["slot_a_predecessor_id"] == fixture_id:
            return row["id"], "A"
        return row["id"], "B"

    def _resolve_suspension(self, suspension_id: int, status: str, now: str,
                            resolution: dict) -> None:
        self.conn.execute(
            "UPDATE cup_suspensions SET status=?, resolved_at=?, resolution_json=? "
            "WHERE id=?",
            (status, now, json.dumps(resolution, ensure_ascii=False), suspension_id),
        )

    # ============================================================ 暂停引擎
    def refresh_cup_after_score_change(self, debate_id: int,
                                       trigger: Optional[dict] = None) -> dict:
        """在交分/回避处置等“可能改变有效分集合”的动作之后调用。

        幂等：只对指纹确实变化且当前生效（含已暂停但无同源未结暂停）的采用
        开暂停；分数未变（含未改动有效分的回避申报）不产生任何影响。
        """
        link = self._active_link_for_debate(debate_id)
        if link is None:
            return {"debate_id": debate_id, "cup_touched": False, "opened": []}

        fixture_id = link["fixture_id"]
        cup_id = link["cup_id"]
        now = self.clock()
        current_fp = score_fingerprint(self.conn, debate_id)
        opened: List[dict] = []

        origin = self._latest_adoption(fixture_id)
        # 尚无采用裁决：不产生晋级，自然没有暂停可开
        if origin is None:
            return {"debate_id": debate_id, "cup_touched": False, "opened": []}
        # 最新裁决已被上游换胜者作废（其实辩已退出杯赛）：它的分数变动不再代表
        # 任何现行晋级，不再为失效裁决累积新的暂停；重打走另一场新实辩
        if origin["state"] in (
            "invalidated_downstream",
            "superseded_winner_changed",
            "restored_same_winner",
        ):
            return {"debate_id": debate_id, "cup_touched": False, "opened": []}

        if origin["score_fingerprint"] != current_fp:
            existing_open = self.conn.execute(
                "SELECT id FROM cup_suspensions WHERE origin_adoption_id=? "
                "AND affected_adoption_id=? AND status='open'",
                (origin["id"], origin["id"]),
            ).fetchone()
            if existing_open is None:
                reason_code, detail = self._diff_score_change(origin, current_fp)
                detail["trigger"] = trigger
                sid = self._open_suspension(
                    cup_id, origin["id"], origin["id"], fixture_id,
                    reason_code, detail, now)
                self.conn.execute(
                    "UPDATE cup_adoptions SET state='self_suspended' WHERE id=? "
                    "AND state='effective'",
                    (origin["id"],),
                )
                opened.append({"suspension_id": sid, "fixture_id": fixture_id,
                               "adoption_id": origin["id"], "reason_code": reason_code,
                               "propagated": []})
                # 沿胜者席位向下游传播
                propagated = self._propagate_suspension(origin, reason_code, detail, now)
                opened[-1]["propagated"] = propagated
                self._audit(
                    "cup_suspension_opened",
                    {"cup_id": cup_id, "origin_adoption_id": origin["id"],
                     "debate_id": debate_id,
                     "reason_code": reason_code, "detail": detail,
                     "propagated": propagated},
                    debate_id=debate_id, actor="杯赛暂停引擎",
                )
        self.conn.commit()
        return {"debate_id": debate_id, "cup_touched": bool(opened), "opened": opened}

    def _diff_score_change(self, adoption: sqlite3.Row, current_fp: str
                           ) -> Tuple[str, dict]:
        old = {}
        for line in adoption["score_fingerprint"].split("|"):
            if not line:
                continue
            key, val = line.rsplit("=", 1)
            old[key] = int(val)
        new = {}
        for line in current_fp.split("|"):
            if not line:
                continue
            key, val = line.rsplit("=", 1)
            new[key] = int(val)
        voided = sorted(k for k in old if k not in new)
        added = sorted(k for k in new if k not in old)
        if voided and added:
            code = "valid_scores_voided_and_added"
        elif voided:
            code = "valid_score_voided"
        else:
            code = "valid_score_added"
        return code, {"voided_score_keys": voided, "added_score_keys": added,
                      "old_fingerprint": adoption["score_fingerprint"],
                      "new_fingerprint": current_fp}

    def _open_suspension(self, cup_id: int, origin_id: int, affected_id: int,
                         affected_fixture_id: int, reason_code: str,
                         detail: dict, now: str) -> int:
        cur = self.conn.execute(
            """INSERT INTO cup_suspensions(
                   cup_id, origin_adoption_id, affected_adoption_id,
                   affected_fixture_id, reason_code, detail_json,
                   status, opened_at)
               VALUES (?, ?, ?, ?, ?, ?, 'open', ?)""",
            (cup_id, origin_id, affected_id, affected_fixture_id,
             reason_code, json.dumps(detail, ensure_ascii=False), now),
        )
        return int(cur.lastrowid)

    def _propagate_suspension(self, origin: sqlite3.Row, reason_code: str,
                              detail: dict, now: str) -> List[dict]:
        """从起源裁决的胜者席位开始，向下游每个已有裁决传播一处独立暂停。"""
        propagated: List[dict] = []
        child_id, _slot = self._child_fixture_slot(origin["fixture_id"],
                                                    origin["winner_side"])
        guard = 0
        while child_id is not None:
            guard += 1
            if guard > 10000:
                raise RuntimeError("杯赛树传播异常：超出深度上限")
            child_adoption = self._latest_adoption(child_id)
            if child_adoption is None:
                break  # 下游尚未采用：其开赛阻塞由 _fixture_blocker 动态判定
            already = self.conn.execute(
                "SELECT id FROM cup_suspensions WHERE origin_adoption_id=? "
                "AND affected_adoption_id=? AND status='open'",
                (origin["id"], child_adoption["id"]),
            ).fetchone()
            if already is None:
                sid = self._open_suspension(
                    origin["cup_id"], origin["id"], child_adoption["id"],
                    child_id, f"upstream_{reason_code}",
                    {"origin_adoption_id": origin["id"], **detail}, now)
                self.conn.execute(
                    "UPDATE cup_adoptions SET state='upstream_suspended' WHERE id=? "
                    "AND state='effective'",
                    (child_adoption["id"],),
                )
                propagated.append({"suspension_id": sid,
                                   "fixture_id": child_id,
                                   "adoption_id": child_adoption["id"]})
            child_id, _ = self._child_fixture_slot(child_id,
                                                   child_adoption["winner_side"])
        return propagated

    # ============================================================ 查询接口
    def cup_bracket(self, cup_id: int) -> dict:
        """整杯视图：对阵树、席位来源、可用队伍、实辩、采用裁决、暂停与冠军。"""
        cup = self._get_cup(cup_id)
        entrants = [
            {"position": r["position"], "school_id": r["school_id"],
             "school_code": r["school_code"], "school_name": r["school_name"]}
            for r in self._entrants(cup_id)
        ]
        rounds: Dict[int, List[dict]] = {}
        for fx in self._fixtures(cup_id):
            rounds.setdefault(fx["round_no"], []).append(self._fixture_view(fx))
        return {
            "cup_id": cup_id,
            "code": cup["code"],
            "name": cup["name"],
            "team_count": cup["team_count"],
            "created_at": cup["created_at"],
            "entrants": entrants,
            "champion": self._champion_of(cup_id),
            "rounds": [
                {"round_no": rn,
                 "fixtures": sorted(rounds[rn], key=lambda f: f["position"])}
                for rn in sorted(rounds)
            ],
        }

    def cup_ready_fixtures(self, cup_id: int) -> List[dict]:
        """赛务视角：哪些对阵现在可以开赛、哪些在等裁决、哪些必须重打。"""
        self._get_cup(cup_id)
        result = []
        for fx in self._fixtures(cup_id):
            view = self._fixture_view(fx)
            result.append({
                "fixture_id": fx["id"],
                "round": fx["round_no"],
                "position": fx["position"],
                "state": view["state"],
                "can_open": view["can_open"],
                "blocker": view["blocker"],
                "available_schools": view["available_schools"],
                "active_debate_id": view["active_debate_id"],
                "replay_required": view["replay_required"],
            })
        return result

    def fixture_detail(self, fixture_id: int) -> dict:
        """单个对阵的完整台账：席位来源、可用队伍、当前/历史实辩、签章与暂停。"""
        return self._fixture_view(self._get_fixture(fixture_id), detailed=True)

    def _fixture_view(self, fixture: sqlite3.Row, detailed: bool = False) -> dict:
        cup_id = fixture["cup_id"]
        seats = self._seat_schools(fixture)
        blocker = self._fixture_blocker(fixture)
        links = self._all_debate_links(fixture["id"])
        active_link = next((l for l in links if l["status"] == "active"), None)
        adoption = self._latest_adoption(fixture["id"])

        debate_views = []
        for link in links:
            dv = {
                "link_id": link["id"],
                "debate_id": link["debate_id"],
                "status": link["status"],
                "attached_at": link["attached_at"],
                "withdrawn_at": link["withdrawn_at"],
                "withdraw_reason": link["withdraw_reason"],
                "slot_a_school_id": link["slot_a_school_id"],
                "slot_b_school_id": link["slot_b_school_id"],
            }
            drow = self.conn.execute(
                "SELECT code, title FROM debates WHERE id=?", (link["debate_id"],)
            ).fetchone()
            dv["debate_code"] = drow["code"] if drow else None
            dv["debate_title"] = drow["title"] if drow else None
            if detailed:
                dv["seals"] = self.list_seals(link["debate_id"])
                st = None
                try:
                    st = self.current_status(link["debate_id"])
                    dv["current_formable"] = st.formable
                    dv["current_winner_side"] = st.winner_side
                except Exception:
                    dv["current_formable"] = None
            debate_views.append(dv)

        adoption_view = None
        suspension_views = []
        if adoption is not None:
            adoption_view = self._adoption_view(adoption)
            susp_rows = self.conn.execute(
                "SELECT * FROM cup_suspensions WHERE affected_adoption_id=? ORDER BY id",
                (adoption["id"],),
            ).fetchall()
            for s in susp_rows:
                sv = dict(s)
                sv["detail"] = json.loads(s["detail_json"]) if s["detail_json"] else None
                sv["resolution"] = (
                    json.loads(s["resolution_json"]) if s["resolution_json"] else None)
                del sv["detail_json"]
                del sv["resolution_json"]
                suspension_views.append(sv)

        available = []
        for slot in ("A", "B"):
            seat = seats[slot]
            if seat and seat.get("school_id") is not None:
                available.append({"slot": slot, **{
                    k: v for k, v in seat.items() if k != "pending"}})

        # 状态机总判定（顺序敏感）：
        replay_required = any(l["status"] == "withdrawn" for l in links)
        # 1) 最新裁决生效 → decided；
        # 2) 无在用实辩且有退出历史 → 必须重打 replay_required；
        # 3) 有在用实辩但裁决未生效/被暂停 → suspended（实辩暂停收分签章）；
        # 4) 有在用实辩无裁决 → in_progress；
        # 5) 其余按上游阻塞/可开赛区分。
        if adoption_view is not None and self._is_adoption_effective(adoption["id"]):
            state = "decided"
        elif active_link is None and replay_required:
            state = "replay_required"
        elif active_link is not None:
            state = (
                "suspended"
                if (adoption is not None and not self._is_adoption_effective(adoption["id"]))
                or blocker is not None
                else "in_progress"
            )
        elif blocker is not None:
            state = "waiting_upstream"
        else:
            state = "ready_to_open"

        can_open = (
            blocker is None
            and active_link is None
            and all(s.get("school_id") is not None for s in seats.values())
        )

        view = {
            "fixture_id": fixture["id"],
            "cup_id": cup_id,
            "round": fixture["round_no"],
            "position": fixture["position"],
            "state": state,
            "can_open": can_open,
            "blocker": blocker,
            "slots": seats,
            "available_schools": available,
            "active_debate_id": active_link["debate_id"] if active_link else None,
            "debates": debate_views,
            "current_adoption": adoption_view,
            "adoption_history": self._adoption_history(fixture["id"], detailed),
            "suspensions": suspension_views,
            "replay_required": replay_required,
            "replay_reasons": [
                {"debate_id": l["debate_id"], "reason": l["withdraw_reason"],
                 "withdrawn_at": l["withdrawn_at"]}
                for l in links if l["status"] == "withdrawn"
            ],
            # 场地管理段：未启用杯赛为 None；启用后给出最新通知/历史预约/候选时段/闸门状态
            "venue": (
                self.venue_fixture_section(fixture)
                if self._cup_venue_enabled(cup_id)
                else None
            ),
        }
        return view

    def _adoption_view(self, adoption: sqlite3.Row) -> dict:
        school = self.conn.execute(
            "SELECT code, name FROM schools WHERE id=?",
            (adoption["winner_school_id"],),
        ).fetchone()
        return {
            "adoption_id": adoption["id"],
            "debate_id": adoption["debate_id"],
            "seal_id": adoption["seal_id"],
            "seal_no": adoption["seal_no"],
            "winner_side": adoption["winner_side"],
            "winner_school_id": adoption["winner_school_id"],
            "winner_school_code": school["code"] if school else None,
            "winner_school_name": school["name"] if school else None,
            "winner_entrant_position": adoption["winner_entrant_position"],
            "adopted_at": adoption["adopted_at"],
            "state": adoption["state"],
            "effective": self._is_adoption_effective(adoption["id"]),
            "open_suspension_ids": self._open_suspension_ids(adoption["id"]),
            "replaced_by_adoption_id": adoption["replaced_by_adoption_id"],
        }

    def _adoption_history(self, fixture_id: int, detailed: bool) -> List[dict]:
        rows = self.conn.execute(
            "SELECT * FROM cup_adoptions WHERE fixture_id=? ORDER BY id",
            (fixture_id,),
        ).fetchall()
        out = []
        for r in rows:
            item = self._adoption_view(r)
            if not detailed:
                # 摘要视图只留关键字段，避免整杯查询过重
                for k in ("open_suspension_ids", "replaced_by_adoption_id"):
                    del item[k]
            out.append(item)
        return out

    def cup_fixture_events(self, cup_id: int) -> List[dict]:
        """杯赛维度的完整操作先后顺序（审计轨迹中的杯赛事件，按时间/id 排序）。"""
        self._get_cup(cup_id)
        rows = self.conn.execute(
            "SELECT id, debate_id, at, actor, action, detail_json FROM audit_log "
            "WHERE action LIKE 'cup_%' ORDER BY id",
        ).fetchall()
        events = []
        for r in rows:
            detail = json.loads(r["detail_json"]) if r["detail_json"] else {}
            if detail.get("cup_id") != cup_id:
                continue
            events.append({
                "audit_id": r["id"],
                "at": r["at"],
                "actor": r["actor"],
                "action": r["action"],
                "debate_id": r["debate_id"],
                "detail": detail,
            })
        return events
