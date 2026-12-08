"""LeagueService：联赛后端的事务化应用服务。

所有写操作都经过本服务并写 audit_log；评分历史只作废不删除；签章只追加。
"""

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from .assignment import solve_assignment
from .cup import CupMixin, score_fingerprint
from .settlement import SettlementMixin
from .venue import VenueMixin
from .errors import (
    AssignmentImpossible,
    ConflictError,
    NotFoundError,
    SigningBlocked,
    ValidationError,
)
from .recusal import build_closure, party_node
from .schema import init_schema
from .scoring import canonical_digest
from .status import compute_status, StatusReport


def default_clock() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class LeagueService(SettlementMixin, VenueMixin, CupMixin):
    def __init__(self, db_path: str = ":memory:", clock: Optional[Callable[[], str]] = None):
        self.db_path = str(db_path)
        self.clock = clock or default_clock
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        # 30s 忙等：赛务与场务用独立连接并发办理时，写锁竞争由 SQLite 串行化重试，
        # 而不是立刻抛 database is locked。
        self.conn = sqlite3.connect(self.db_path, timeout=30.0)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.execute("PRAGMA busy_timeout = 30000")
        if self.db_path != ":memory:":
            try:
                # WAL 让多连接“一边查一边写”更平滑；写事务仍由 BEGIN IMMEDIATE 串行化。
                self.conn.execute("PRAGMA journal_mode = WAL")
            except sqlite3.DatabaseError:
                pass
        init_schema(self.conn)

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "LeagueService":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    # ------------------------------------------------------------------ 审计
    def _audit(
        self,
        action: str,
        detail: Optional[dict] = None,
        debate_id: Optional[int] = None,
        actor: Optional[str] = None,
    ) -> int:
        cur = self.conn.execute(
            "INSERT INTO audit_log(debate_id, at, actor, action, detail_json) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                debate_id,
                self.clock(),
                actor,
                action,
                json.dumps(detail, ensure_ascii=False, default=str) if detail is not None else None,
            ),
        )
        return int(cur.lastrowid)

    def audit_trail(self, debate_id: int) -> List[dict]:
        rows = self.conn.execute(
            "SELECT * FROM audit_log WHERE debate_id = ? ORDER BY id", (debate_id,)
        ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------- 引用解析
    def _get_debate(self, debate_id: int) -> sqlite3.Row:
        row = self.conn.execute("SELECT * FROM debates WHERE id = ?", (debate_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"比赛 {debate_id} 不存在")
        return row

    def _resolve_school(self, ref: Any) -> sqlite3.Row:
        if isinstance(ref, int):
            row = self.conn.execute("SELECT * FROM schools WHERE id = ?", (ref,)).fetchone()
        else:
            text = str(ref)
            row = self.conn.execute(
                "SELECT * FROM schools WHERE code = ? OR name = ?", (text, text)
            ).fetchone()
        if row is None:
            raise NotFoundError(f"学校引用不存在: {ref!r}")
        return row

    def _resolve_team(self, debate_id: int, ref: Any) -> sqlite3.Row:
        if isinstance(ref, int):
            row = self.conn.execute(
                "SELECT * FROM teams WHERE id = ? AND debate_id = ?", (ref, debate_id)
            ).fetchone()
        elif str(ref) in ("A", "B"):
            row = self.conn.execute(
                "SELECT * FROM teams WHERE debate_id = ? AND side = ?",
                (debate_id, str(ref)),
            ).fetchone()
        else:
            row = self.conn.execute(
                "SELECT * FROM teams WHERE debate_id = ? AND name = ?",
                (debate_id, str(ref)),
            ).fetchone()
        if row is None:
            raise NotFoundError(f"比赛 {debate_id} 中找不到队伍: {ref!r}")
        return row

    def _resolve_item(self, debate_id: int, ref: Any) -> sqlite3.Row:
        if isinstance(ref, int):
            row = self.conn.execute(
                "SELECT * FROM items WHERE id = ? AND debate_id = ?", (ref, debate_id)
            ).fetchone()
        else:
            row = self.conn.execute(
                "SELECT * FROM items WHERE debate_id = ? AND code = ?",
                (debate_id, str(ref)),
            ).fetchone()
        if row is None:
            raise NotFoundError(f"比赛 {debate_id} 中找不到分项: {ref!r}")
        return row

    def _resolve_judge(self, debate_id: int, ref: Any) -> sqlite3.Row:
        if isinstance(ref, int):
            row = self.conn.execute(
                "SELECT * FROM judges WHERE id = ? AND debate_id = ?", (ref, debate_id)
            ).fetchone()
        else:
            text = str(ref)
            if text.startswith("judge:"):
                return self._resolve_judge(debate_id, int(text.split(":", 1)[1]))
            row = self.conn.execute(
                "SELECT * FROM judges WHERE debate_id = ? AND name = ?",
                (debate_id, text),
            ).fetchone()
        if row is None:
            raise NotFoundError(f"比赛 {debate_id} 中找不到评委: {ref!r}")
        return row

    def _resolve_party(self, debate_id: int, ref: Tuple[str, Any]) -> Tuple[str, int]:
        """解析回避图当事人引用，返回规范化的 (kind, id)。"""
        if isinstance(ref, str):
            kind, raw = ref.split(":", 1)
            pid = int(raw)
        else:
            kind, pid = ref
            pid = int(pid)
        if kind == "judge":
            row = self.conn.execute(
                "SELECT debate_id FROM judges WHERE id = ?", (pid,)
            ).fetchone()
            if row is None or row["debate_id"] != debate_id:
                raise NotFoundError(f"回避当事人评委 {pid} 不属于比赛 {debate_id}")
        elif kind == "debater":
            row = self.conn.execute(
                """SELECT t.debate_id AS d FROM debaters d
                   JOIN teams t ON t.id = d.team_id WHERE d.id = ?""",
                (pid,),
            ).fetchone()
            if row is None or row["d"] != debate_id:
                raise NotFoundError(f"回避当事人辩手 {pid} 不属于比赛 {debate_id}")
        elif kind == "school":
            if self.conn.execute("SELECT 1 FROM schools WHERE id = ?", (pid,)).fetchone() is None:
                raise NotFoundError(f"回避当事人学校 {pid} 不存在")
        else:
            raise ValidationError(f"未知回避当事人类型: {kind!r}")
        return kind, pid

    # ------------------------------------------------------------- 预登记
    def create_school(self, code: str, name: str) -> int:
        try:
            cur = self.conn.execute(
                "INSERT INTO schools(code, name) VALUES (?, ?)", (code, name)
            )
            self.conn.commit()
        except sqlite3.IntegrityError as exc:
            raise ConflictError(f"学校代码 {code} 已存在") from exc
        return int(cur.lastrowid)

    def create_debate(
        self,
        code: str,
        title: str,
        scheduled_at: Optional[str] = None,
        quorum: int = 3,
        paired_quorum: Optional[int] = None,
        max_items_per_judge: Optional[int] = None,
    ) -> int:
        if not isinstance(quorum, int) or isinstance(quorum, bool) or quorum < 1:
            raise ValidationError("quorum 必须为正整数")
        paired_quorum = quorum if paired_quorum is None else paired_quorum
        max_items_per_judge = quorum if max_items_per_judge is None else max_items_per_judge
        if paired_quorum < 1 or max_items_per_judge < 1:
            raise ValidationError("成对人数与评委项数上限必须为正整数")
        if paired_quorum > quorum:
            raise ValidationError("成对评委配置数不应超过每队每项配额")
        try:
            cur = self.conn.execute(
                """INSERT INTO debates(code, title, scheduled_at, quorum,
                                      paired_quorum, max_items_per_judge, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    code,
                    title,
                    scheduled_at or self.clock(),
                    quorum,
                    paired_quorum,
                    max_items_per_judge,
                    self.clock(),
                ),
            )
            self.conn.commit()
        except sqlite3.IntegrityError as exc:
            raise ConflictError(f"比赛代码 {code} 已存在") from exc
        return int(cur.lastrowid)

    def add_team(
        self,
        debate_id: int,
        side: str,
        school_ref: Any,
        name: Optional[str] = None,
    ) -> int:
        self._get_debate(debate_id)
        if side not in ("A", "B"):
            raise ValidationError("队伍方位 side 必须是 'A' 或 'B'")
        school = self._resolve_school(school_ref)
        team_name = name or f"{school['name']}辩论队"
        try:
            cur = self.conn.execute(
                "INSERT INTO teams(debate_id, side, school_id, name) VALUES (?, ?, ?, ?)",
                (debate_id, side, school["id"], team_name),
            )
            self.conn.commit()
        except sqlite3.IntegrityError as exc:
            raise ConflictError(
                f"比赛 {debate_id} 的 {side} 队或学校 {school['code']} 已登记"
            ) from exc
        return int(cur.lastrowid)

    def add_debater(self, team_id: int, name: str) -> int:
        if not name or not name.strip():
            raise ValidationError("辩手姓名不能为空")
        try:
            cur = self.conn.execute(
                "INSERT INTO debaters(team_id, name, registered_at) VALUES (?, ?, ?)",
                (team_id, name.strip(), self.clock()),
            )
            self.conn.commit()
        except sqlite3.IntegrityError as exc:
            raise ConflictError(f"队伍 {team_id} 已登记辩手 {name}") from exc
        return int(cur.lastrowid)

    def add_judge(
        self,
        debate_id: int,
        name: str,
        school_ref: Any = None,
    ) -> int:
        self._get_debate(debate_id)
        if not name or not name.strip():
            raise ValidationError("评委姓名不能为空")
        school_id = None
        if school_ref is not None:
            school_id = self._resolve_school(school_ref)["id"]
        try:
            cur = self.conn.execute(
                "INSERT INTO judges(debate_id, name, school_id, registered_at) "
                "VALUES (?, ?, ?, ?)",
                (debate_id, name.strip(), school_id, self.clock()),
            )
            self.conn.commit()
        except sqlite3.IntegrityError as exc:
            raise ConflictError(f"比赛 {debate_id} 已登记评委 {name}") from exc
        return int(cur.lastrowid)

    def add_item(
        self,
        debate_id: int,
        code: str,
        name: str,
        max_score: int = 100,
        sort_order: Optional[int] = None,
    ) -> int:
        self._get_debate(debate_id)
        if not isinstance(max_score, int) or isinstance(max_score, bool) or max_score <= 0:
            raise ValidationError("分项满分必须为正整数")
        if sort_order is None:
            row = self.conn.execute(
                "SELECT COALESCE(MAX(sort_order), 0) + 1 AS n FROM items WHERE debate_id=?",
                (debate_id,),
            ).fetchone()
            sort_order = row["n"]
        try:
            cur = self.conn.execute(
                "INSERT INTO items(debate_id, code, name, sort_order, max_score) "
                "VALUES (?, ?, ?, ?, ?)",
                (debate_id, code, name, sort_order, max_score),
            )
            self.conn.commit()
        except sqlite3.IntegrityError as exc:
            raise ConflictError(f"比赛 {debate_id} 已存在分项代码 {code}") from exc
        return int(cur.lastrowid)

    # ------------------------------------------------------------- 回避登记
    def current_barred_judge_ids(self, debate_id: int) -> set:
        """整场禁评评委：所属学校是本场任一参赛队学校（含迟到补报隶属边）。"""
        team_school_ids = {
            r["school_id"]
            for r in self.conn.execute(
                "SELECT school_id FROM teams WHERE debate_id = ?", (debate_id,)
            )
        }
        barred = set()
        for r in self.conn.execute(
            "SELECT id, school_id FROM judges WHERE debate_id = ?", (debate_id,)
        ):
            if r["school_id"] is not None and r["school_id"] in team_school_ids:
                barred.add(r["id"])
        for link in self.conn.execute(
            "SELECT * FROM recusal_links WHERE debate_id = ?", (debate_id,)
        ):
            if link["relation"] != "affiliation":
                continue
            parties = {
                link["party_a_kind"]: link["party_a_id"],
                link["party_b_kind"]: link["party_b_id"],
            }
            if "judge" in parties and "school" in parties:
                if parties["school"] in team_school_ids:
                    barred.add(parties["judge"])
        return barred

    def closure_groups(self, debate_id: int) -> List[List[str]]:
        from .recusal import closure_components

        return closure_components(self.conn, debate_id)

    def register_recusal(
        self,
        debate_id: int,
        party_a: Tuple[str, Any],
        party_b: Tuple[str, Any],
        *,
        relation: str = "association",
        effective_from: str = "pre_match",
        note: Optional[str] = None,
        actor: str = "回避登记",
    ) -> dict:
        """登记单条回避关系（迟到申报可 ``effective_from='pre_match'``）。"""
        return self.register_recusal_declaration(
            debate_id,
            [(party_a, party_b, relation)],
            effective_from=effective_from,
            note=note,
            actor=actor,
        )

    def register_recusal_declaration(
        self,
        debate_id: int,
        edges: Iterable[Any],
        *,
        effective_from: str = "pre_match",
        note: Optional[str] = None,
        actor: str = "回避登记",
    ) -> dict:
        """批量登记一份回避申报中的多条边，再按传递闭包一次性处置。

        edges 元素可为 ``(a_ref, b_ref)`` 或
        ``{"a": a_ref, "b": b_ref, "relation": "association|affiliation"}``。
        """
        self._get_debate(debate_id)
        if effective_from not in ("pre_match", "declaration"):
            raise ValidationError("effective_from 只能是 pre_match 或 declaration")

        normalized: List[Tuple[str, int, str, str, int, str]] = []
        for edge in edges:
            if isinstance(edge, dict):
                a_ref, b_ref = edge["a"], edge["b"]
                relation = edge.get("relation", "association")
            else:
                a_ref, b_ref = edge[0], edge[1]
                relation = edge[2] if len(edge) > 2 else "association"
            if relation not in ("association", "affiliation"):
                raise ValidationError(f"未知回避关系类型: {relation}")
            ka, ia = self._resolve_party(debate_id, a_ref)
            kb, ib = self._resolve_party(debate_id, b_ref)
            if (ka, ia) == (kb, ib):
                raise ValidationError("回避关系的两端不能是同一当事人")
            # 规范化无向边的存储顺序，保证唯一约束去重
            if (ka, ia) > (kb, ib):
                ka, kb = kb, ka
                ia, ib = ib, ia
            normalized.append((ka, ia, relation, kb, ib, relation))

        now = self.clock()
        new_link_ids: List[int] = []
        duplicate = 0
        for ka, ia, rel_a, kb, ib, _rel in normalized:
            relation = rel_a
            try:
                cur = self.conn.execute(
                    """INSERT INTO recusal_links(
                           debate_id, party_a_kind, party_a_id,
                           party_b_kind, party_b_id, relation,
                           declared_at, effective_from, note)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        debate_id, ka, ia, kb, ib, relation,
                        now, effective_from, note,
                    ),
                )
                new_link_ids.append(int(cur.lastrowid))
            except sqlite3.IntegrityError:
                duplicate += 1

        effects = self._apply_recusal_effects(debate_id)

        for lid in new_link_ids:
            self.conn.execute(
                "UPDATE recusal_links SET processed_at = ? WHERE id = ?", (now, lid)
            )

        self._audit(
            "recusal_declaration_registered",
            {
                "new_links": new_link_ids,
                "duplicate_links": duplicate,
                "effective_from": effective_from,
                "note": note,
                "edges": [
                    {"a": f"{ka}:{ia}", "b": f"{kb}:{ib}", "relation": rel}
                    for ka, ia, rel, kb, ib, _ in normalized
                ],
                "effects": effects,
            },
            debate_id,
            actor,
        )
        # 回避级联可能作废已采用裁决依据的有效分 → 触发杯赛暂停；
        # 若有效分集合实际未变（指纹不变），杯赛晋级状态原样保留。
        self.refresh_cup_after_score_change(
            debate_id,
            trigger={"action": "recusal_declaration",
                     "new_link_ids": new_link_ids,
                     "voided_score_ids": effects["voided_score_ids"]},
        )
        self.conn.commit()
        return {
            "new_link_ids": new_link_ids,
            "duplicate_links": duplicate,
            "effects": effects,
            "closure_groups": self.closure_groups(debate_id),
        }

    def _void_score(
        self, score_id: int, at: str, reason: str, group_key: str
    ) -> None:
        self.conn.execute(
            """UPDATE scores
                  SET status = 'voided', voided_at = ?, void_reason = ?,
                      void_group_id = ?
                WHERE id = ? AND status = 'valid'""",
            (at, reason, group_key, score_id),
        )

    def _apply_recusal_effects(self, debate_id: int) -> dict:
        """按当前闭包执行回避处置（幂等；只作废有效分，不删除任何行）。

        1. 同队学校评委：本场全部有效分作废；
        2. 同一闭包关联组在同一分项有 ≥2 名评委交分：该组在该分项的
           现有有效分全部作废；其他分项不受连带影响。
        """
        now = self.clock()
        voided_ids: List[int] = []

        # 1) 同学校整场禁评
        barred = self.current_barred_judge_ids(debate_id)
        barred_detail = []
        for jid in sorted(barred):
            school_row = self.conn.execute(
                "SELECT school_id FROM judges WHERE id=?", (jid,)
            ).fetchone()
            sid = school_row["school_id"] if school_row else None
            key = f"same-school:judge-{jid}:school-{sid}"
            rows = self.conn.execute(
                "SELECT id FROM scores WHERE debate_id=? AND judge_id=? AND status='valid'",
                (debate_id, jid),
            ).fetchall()
            for r in rows:
                self._void_score(r["id"], now, "same_school_recusal", key)
                voided_ids.append(r["id"])
            if rows:
                barred_detail.append({"judge_id": jid, "voided_score_ids": [r["id"] for r in rows]})

        # 2) 关联组 × 分项碰撞
        uf = build_closure(self.conn, debate_id)
        collisions = []
        for item in self.conn.execute(
            "SELECT id, code FROM items WHERE debate_id = ? ORDER BY sort_order, id",
            (debate_id,),
        ):
            rows = self.conn.execute(
                """SELECT s.id AS score_id, s.judge_id AS judge_id
                     FROM scores s
                    WHERE s.debate_id = ? AND s.item_id = ? AND s.status = 'valid'""",
                (debate_id, item["id"]),
            ).fetchall()
            by_group: Dict[str, List[sqlite3.Row]] = {}
            for r in rows:
                root = uf.find(party_node("judge", r["judge_id"]))
                by_group.setdefault(root, []).append(r)
            for root, grows in by_group.items():
                judge_ids = sorted({r["judge_id"] for r in grows})
                if len(judge_ids) >= 2:
                    score_ids = sorted(r["score_id"] for r in grows)
                    collisions.append(
                        {
                            "item_id": item["id"],
                            "item_code": item["code"],
                            "recusal_group": root,
                            "judge_ids": judge_ids,
                            "score_ids": score_ids,
                        }
                    )
                    for r in grows:
                        self._void_score(
                            r["score_id"], now,
                            "recusal_group_collision", f"closure:{root}",
                        )
                        voided_ids.append(r["score_id"])

        return {
            "voided_score_ids": sorted(set(voided_ids)),
            "barred_judges": barred_detail,
            "collisions": collisions,
            "voided_count": len(set(voided_ids)),
        }

    # ------------------------------------------------------------- 分项指派
    def _group_map(self, debate_id: int, judge_ids: Iterable[int]) -> Dict[int, str]:
        uf = build_closure(self.conn, debate_id)
        return {jid: uf.find(party_node("judge", jid)) for jid in judge_ids}

    def list_assignments(self, debate_id: int, active_only: bool = False) -> List[dict]:
        sql = """
            SELECT a.id, a.item_id, i.code AS item_code, i.name AS item_name,
                   i.sort_order, a.judge_id, j.name AS judge_name,
                   a.source, a.status, a.assigned_at, a.replaced_at,
                   a.replace_reason
              FROM assignments a
              JOIN items i ON i.id = a.item_id
              JOIN judges j ON j.id = a.judge_id
             WHERE a.debate_id = ?
        """
        if active_only:
            sql += " AND a.status = 'active'"
        sql += " ORDER BY i.sort_order, i.id, a.id"
        return [dict(r) for r in self.conn.execute(sql, (debate_id,)).fetchall()]

    def auto_assign(self, debate_id: int, actor: str = "系统分配") -> dict:
        """调用回溯求解器生成并落库一份可落地分配。"""
        debate = self._get_debate(debate_id)
        existed = self.conn.execute(
            "SELECT COUNT(*) AS c FROM assignments WHERE debate_id = ?", (debate_id,)
        ).fetchone()["c"]
        if existed:
            raise ConflictError(
                "该场已有分配记录；个别调整请用 change_assignment，补评请用 arrange_makeup"
            )

        items = self.conn.execute(
            "SELECT id, code, name FROM items WHERE debate_id = ? ORDER BY sort_order, id",
            (debate_id,),
        ).fetchall()
        if not items:
            raise ValidationError("比赛还没有登记分项，无法分配")

        barred = self.current_barred_judge_ids(debate_id)
        judges = [
            r
            for r in self.conn.execute(
                "SELECT id, name FROM judges WHERE debate_id = ? ORDER BY id", (debate_id,)
            ).fetchall()
            if r["id"] not in barred
        ]
        if not judges:
            raise AssignmentImpossible("没有可指派的合格评委（全部评委均被学校回避）")
        judge_ids = [r["id"] for r in judges]
        group_of = self._group_map(debate_id, judge_ids)

        plan = solve_assignment(
            item_ids=[r["id"] for r in items],
            judge_ids=judge_ids,
            group_of=group_of,
            quorum=debate["quorum"],
            max_items_per_judge=debate["max_items_per_judge"],
        )

        now = self.clock()
        for item in items:
            for jid in plan[item["id"]]:
                self.conn.execute(
                    """INSERT INTO assignments(
                           debate_id, item_id, judge_id, source, status, assigned_at)
                       VALUES (?, ?, ?, 'regular', 'active', ?)""",
                    (debate_id, item["id"], jid, now),
                )

        table = self.list_assignments(debate_id)
        self._audit(
            "assignment_auto",
            {
                "config": {
                    "quorum": debate["quorum"],
                    "paired_quorum": debate["paired_quorum"],
                    "max_items_per_judge": debate["max_items_per_judge"],
                },
                "plan": {
                    next(i["code"] for i in items if i["id"] == iid): [
                        next(j["name"] for j in judges if j["id"] == jid)
                        for jid in jids
                    ]
                    for iid, jids in plan.items()
                },
            },
            debate_id,
            actor,
        )
        self.conn.commit()
        return {"plan": plan, "assignments": table}

    def _validate_new_slots(
        self,
        item_id: int,
        judge_ids: List[int],
        *,
        source: str,
        ignore_assignment_id: Optional[int] = None,
    ) -> Dict[int, str]:
        """校验待插入席位：学校回避、同项独立组互异、评委容量。返回 group map。"""
        item = self.conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
        if item is None:
            raise NotFoundError(f"分项 {item_id} 不存在")
        debate_id = item["debate_id"]
        debate = self._get_debate(debate_id)
        barred = self.current_barred_judge_ids(debate_id)

        group_of = self._group_map(debate_id, judge_ids)
        for jid in judge_ids:
            j = self.conn.execute("SELECT * FROM judges WHERE id=?", (jid,)).fetchone()
            if j is None or j["debate_id"] != debate_id:
                raise NotFoundError(f"评委 {jid} 不属于比赛 {debate_id}")
            if jid in barred:
                raise ValidationError(f"评委 {j['name']} 属参赛队学校，按规则整场不得评该场")

        # 该分项当前 active 席位的组集合（改派时可忽略被替换的旧席位）
        existing_rows = self.conn.execute(
            "SELECT a.judge_id AS jid FROM assignments a "
            "WHERE a.item_id=? AND a.status='active' AND a.id IS NOT ?",
            (item_id, ignore_assignment_id),
        ).fetchall()
        existing_judge_ids = [r["jid"] for r in existing_rows]
        existing_groups = set(self._group_map(debate_id, existing_judge_ids).values())

        used_groups = set(existing_groups)
        for jid in judge_ids:
            g = group_of[jid]
            if g in used_groups:
                raise ValidationError(
                    f"评委 {jid} 的回避关联组 {g} 已在分项「{item['name']}」占有独立席位，"
                    "同项同组只可计一人"
                )
            used_groups.add(g)

        # 容量：统计每名评委当前 active 席位数 + 本次新增数
        load: Dict[int, int] = {}
        for jid in judge_ids:
            row = self.conn.execute(
                "SELECT COUNT(*) AS c FROM assignments WHERE judge_id=? AND status='active'",
                (jid,),
            ).fetchone()
            load[jid] = row["c"]
        add_count: Dict[int, int] = {}
        for jid in judge_ids:
            add_count[jid] = add_count.get(jid, 0) + 1
        for jid, n in add_count.items():
            if load[jid] + n > debate["max_items_per_judge"]:
                j = self.conn.execute("SELECT name FROM judges WHERE id=?", (jid,)).fetchone()
                raise ValidationError(
                    f"评委 {j['name']} 已承担 {load[jid]} 项，再加 {n} 项将超过上限 "
                    f"{debate['max_items_per_judge']}"
                )
        return group_of

    def add_assignments(
        self,
        debate_id: int,
        item_ref: Any,
        judge_refs: List[Any],
        *,
        source: str = "regular",
        actor: str = "分项指派",
    ) -> List[dict]:
        """为某分项追加指派（补评/手工席位），全部约束校验后落库。"""
        if source not in ("regular", "makeup", "onsite"):
            raise ValidationError(f"未知指派来源 {source}")
        item = self._resolve_item(debate_id, item_ref)
        judge_ids = [self._resolve_judge(debate_id, ref)["id"] for ref in judge_refs]
        if not judge_ids:
            raise ValidationError("至少指定一名评委")
        self._validate_new_slots(item["id"], judge_ids, source=source)

        now = self.clock()
        created = []
        for jid in judge_ids:
            try:
                cur = self.conn.execute(
                    """INSERT INTO assignments(
                           debate_id, item_id, judge_id, source, status, assigned_at)
                       VALUES (?, ?, ?, ?, 'active', ?)""",
                    (debate_id, item["id"], jid, source, now),
                )
            except sqlite3.IntegrityError as exc:
                raise ConflictError(
                    f"评委 {jid} 与分项 {item['code']} 已有指派记录"
                ) from exc
            created.append({"assignment_id": int(cur.lastrowid), "item_id": item["id"], "judge_id": jid})
        self._audit(
            "assignment_added",
            {"item_code": item["code"], "judge_ids": judge_ids, "source": source, "created": created},
            debate_id,
            actor,
        )
        self.conn.commit()
        return self.list_assignments(debate_id)

    def change_assignment(
        self,
        debate_id: int,
        item_ref: Any,
        old_judge_ref: Any,
        new_judge_ref: Any,
        *,
        actor: str = "现场改派",
        reason: Optional[str] = None,
    ) -> dict:
        """现场改派：把某分项中一名尚未提交的评委换成另一名评委。

        旧评委在该分项已有任何评分行（历史提交不回绝）时禁止改派；
        已提交且健康的其他分项不受影响。
        """
        item = self._resolve_item(debate_id, item_ref)
        old_judge = self._resolve_judge(debate_id, old_judge_ref)
        new_judge = self._resolve_judge(debate_id, new_judge_ref)
        if old_judge["id"] == new_judge["id"]:
            raise ValidationError("改派前后是同一名评委")

        old_assignment = self.conn.execute(
            "SELECT * FROM assignments WHERE item_id=? AND judge_id=? AND status='active'",
            (item["id"], old_judge["id"]),
        ).fetchone()
        if old_assignment is None:
            raise NotFoundError(
                f"评委 {old_judge['name']} 在分项「{item['name']}」没有 active 指派"
            )

        submitted = self.conn.execute(
            "SELECT COUNT(*) AS c FROM scores WHERE item_id=? AND judge_id=?",
            (item["id"], old_judge["id"]),
        ).fetchone()["c"]
        if submitted:
            raise ValidationError(
                f"评委 {old_judge['name']} 已在分项「{item['name']}」提交过评分"
                "（历史实际提交保留）；不能改派已提交项，回避问题请走作废与补评"
            )

        existing_new = self.conn.execute(
            "SELECT id FROM assignments WHERE item_id=? AND judge_id=?",
            (item["id"], new_judge["id"]),
        ).fetchone()
        if existing_new is not None:
            raise ConflictError(
                f"评委 {new_judge['name']} 已在分项「{item['name']}」有指派记录"
            )

        # 用旧席位 id 作为忽略项做约束校验（旧席位随即被替换）
        self._validate_new_slots(
            item["id"], [new_judge["id"]], source="onsite",
            ignore_assignment_id=old_assignment["id"],
        )

        now = self.clock()
        self.conn.execute(
            "UPDATE assignments SET status='replaced', replaced_at=?, replace_reason=? "
            "WHERE id=?",
            (now, reason or "现场改派：该分项尚未提交", old_assignment["id"]),
        )
        cur = self.conn.execute(
            """INSERT INTO assignments(
                   debate_id, item_id, judge_id, source, status, assigned_at)
               VALUES (?, ?, ?, 'onsite', 'active', ?)""",
            (debate_id, item["id"], new_judge["id"], now),
        )
        new_assignment_id = int(cur.lastrowid)
        self._audit(
            "assignment_changed",
            {
                "item_code": item["code"],
                "old_judge_id": old_judge["id"],
                "old_judge_name": old_judge["name"],
                "new_judge_id": new_judge["id"],
                "new_judge_name": new_judge["name"],
                "old_assignment_id": old_assignment["id"],
                "new_assignment_id": new_assignment_id,
                "reason": reason,
            },
            debate_id,
            actor,
        )
        self.conn.commit()
        return {
            "old_assignment_id": old_assignment["id"],
            "new_assignment_id": new_assignment_id,
            "item_code": item["code"],
            "old_judge": old_judge["name"],
            "new_judge": new_judge["name"],
        }

    def replacement_candidates(
        self, debate_id: int, item_ref: Any, old_judge_ref: Any
    ) -> List[dict]:
        """列出可替换某未提交席位的评委（不做任何修改）。"""
        item = self._resolve_item(debate_id, item_ref)
        old_judge = self._resolve_judge(debate_id, old_judge_ref)
        old_assignment = self.conn.execute(
            "SELECT * FROM assignments WHERE item_id=? AND judge_id=? AND status='active'",
            (item["id"], old_judge["id"]),
        ).fetchone()
        if old_assignment is None:
            raise NotFoundError("旧席位不是 active 指派")
        submitted = self.conn.execute(
            "SELECT COUNT(*) AS c FROM scores WHERE item_id=? AND judge_id=?",
            (item["id"], old_judge["id"]),
        ).fetchone()["c"]
        if submitted:
            return []  # 已提交项不允许改派
        debate = self._get_debate(debate_id)
        barred = self.current_barred_judge_ids(debate_id)
        existing_rows = self.conn.execute(
            "SELECT judge_id AS jid FROM assignments WHERE item_id=? AND status='active' "
            "AND id IS NOT ?",
            (item["id"], old_assignment["id"]),
        ).fetchall()
        existing_groups = set(self._group_map(debate_id, [r["jid"] for r in existing_rows]).values())
        group_of = self._group_map(debate_id, [
            r["id"] for r in self.conn.execute(
                "SELECT id FROM judges WHERE debate_id=?", (debate_id,)
            ).fetchall()
        ])
        load = {
            r["id"]: r["c"]
            for r in self.conn.execute(
                "SELECT judge_id AS id, COUNT(*) AS c FROM assignments "
                "WHERE status='active' GROUP BY judge_id"
            ).fetchall()
        }
        used_item_judges = {
            r["judge_id"]
            for r in self.conn.execute(
                "SELECT judge_id FROM assignments WHERE item_id=?", (item["id"],)
            ).fetchall()
        }
        result = []
        for j in self.conn.execute(
            "SELECT id, name FROM judges WHERE debate_id=? ORDER BY id", (debate_id,)
        ).fetchall():
            jid = j["id"]
            if jid == old_judge["id"] or jid in used_item_judges or jid in barred:
                continue
            g = group_of[jid]
            if g in existing_groups:
                continue
            if load.get(jid, 0) >= debate["max_items_per_judge"]:
                continue
            result.append({"judge_id": jid, "judge_name": j["name"], "recusal_group": g,
                           "current_items": load.get(jid, 0)})
        return result

    # ------------------------------------------------------------- 双队评分
    def submit_score(
        self,
        debate_id: int,
        item_ref: Any,
        judge_ref: Any,
        team_ref: Any,
        score: int,
        *,
        source: str = "original",
        actor: Optional[str] = None,
    ) -> int:
        """评委按指派提交“某队某分项”的一个整数分。

        同一评委在同一分项为 A、B 两队各交一条有效分后，才构成一份成对评分。
        """
        if source not in ("original", "makeup"):
            raise ValidationError(f"未知评分来源 {source}")
        if isinstance(score, bool) or not isinstance(score, int):
            raise ValidationError("评分必须是整数")
        self._get_debate(debate_id)
        # 杯赛闸门：受上游暂停的下游实辩暂停收分（起源实辩仍可补评）
        self._guard_cup_paused(debate_id, "提交分数")
        item = self._resolve_item(debate_id, item_ref)
        judge = self._resolve_judge(debate_id, judge_ref)
        team = self._resolve_team(debate_id, team_ref)
        if score < 0 or score > item["max_score"]:
            raise ValidationError(
                f"分数 {score} 超出分项「{item['name']}」允许范围 0..{item['max_score']}"
            )

        assignment = self.conn.execute(
            "SELECT id FROM assignments WHERE item_id=? AND judge_id=? AND status='active'",
            (item["id"], judge["id"]),
        ).fetchone()
        if assignment is None:
            raise ValidationError(
                f"评委 {judge['name']} 在分项「{item['name']}」没有有效指派，不能提交"
            )

        dup = self.conn.execute(
            """SELECT id FROM scores
                WHERE item_id=? AND team_id=? AND judge_id=? AND status='valid'""",
            (item["id"], team["id"], judge["id"]),
        ).fetchone()
        if dup is not None:
            raise ConflictError(
                f"评委 {judge['name']} 已为 {team['name']} 在分项「{item['name']}」"
                "提交有效分；历史提交不重复写入"
            )

        now = self.clock()
        cur = self.conn.execute(
            """INSERT INTO scores(
                   debate_id, item_id, team_id, judge_id, score, source,
                   submitted_at, status)
               VALUES (?, ?, ?, ?, ?, ?, ?, 'valid')""",
            (debate_id, item["id"], team["id"], judge["id"], score, source, now),
        )
        score_id = int(cur.lastrowid)
        self._audit(
            "score_submitted",
            {
                "score_id": score_id,
                "item_code": item["code"],
                "judge_id": judge["id"],
                "judge_name": judge["name"],
                "team_side": team["side"],
                "team_name": team["name"],
                "score": score,
                "source": source,
            },
            debate_id,
            actor or judge["name"],
        )
        # 新增有效分可能使已采用的杯赛裁决进入暂停
        self.refresh_cup_after_score_change(
            debate_id,
            trigger={"action": "score_submitted", "score_id": score_id,
                     "item_code": item["code"], "judge_id": judge["id"],
                     "team_side": team["side"]},
        )
        self.conn.commit()
        return score_id

    # ------------------------------------------------------------- 现行状态
    def current_status(self, debate_id: int) -> StatusReport:
        return compute_status(self.conn, debate_id)

    def verdict_overview(self, debate_id: int) -> dict:
        """现行状态 + 与最新签章的对照。

        返回值明确回答题目要求的追溯问题：哪些分项作废、当前能否形成比分、
        与最近一份已送出签章相比是同一胜负、胜负改变还是尚需补评/补分。
        """
        report = compute_status(self.conn, debate_id)
        seals = self.list_seals(debate_id)
        latest = seals[-1] if seals else None

        voided_items = [
            {"item_code": it.code, "item_name": it.name,
             "voided_score_count": len(it.voided_scores),
             "complete": it.complete}
            for it in report.items if it.voided_scores
        ]

        if not report.formable:
            if any(b["type"] in ("quota", "paired", "group_collision_pending")
                   for b in report.blockers) and voided_items:
                comparison = "needs_makeup"
                action = "makeup"
            else:
                comparison = "needs_scoring"
                action = "collect_scores"
        elif latest is None:
            comparison = "no_seal_yet"
            action = "can_seal"
        else:
            comparison = "same_winner" if report.winner_side == latest["winner_side"] else "winner_changed"
            action = "can_seal_new_version"

        return {
            "debate_id": debate_id,
            "formable": report.formable,
            "current_winner_side": report.winner_side,
            "current_totals_rational": (
                {side: f"{f.numerator}/{f.denominator}" for side, f in report.totals.items()}
                if report.totals else None
            ),
            "voided_items": voided_items,
            "blockers": report.blockers,
            "latest_seal_no": latest["seal_no"] if latest else None,
            "latest_seal_winner_side": latest["winner_side"] if latest else None,
            "seal_comparison": comparison,
            "action_required": action,
            "snapshot": report.to_snapshot(),
        }

    # ------------------------------------------------------------- 签章
    def chair_sign(
        self,
        debate_id: int,
        chair_name: str,
        note: Optional[str] = None,
        actor: Optional[str] = None,
    ) -> dict:
        """主持人签章：两队每项达配额且成对评委数达标才允许。

        签章行只追加；快照含各项有理数平均、总分与胜负，供永久追溯。
        """
        if not chair_name or not chair_name.strip():
            raise ValidationError("主持人姓名不能为空")

        # 杯赛闸门：受上游暂停的下游实辩暂停签章
        self._guard_cup_paused(debate_id, "主持人签章")

        # 签章前再跑一次回避闭包处置，确保迟到关系已落实。
        effects = self._apply_recusal_effects(debate_id)
        if effects["voided_score_ids"]:
            self._audit(
                "recusal_void_effects", effects, debate_id,
                actor or f"{chair_name}（签章前复核）",
            )

        report = compute_status(self.conn, debate_id)
        if not report.formable:
            self.refresh_cup_after_score_change(
                debate_id, trigger={"action": "chair_sign_blocked"})
            self.conn.commit()  # 保留本次级联作废结果
            raise SigningBlocked(
                "当前配额/成对人数未满足，不能签章；请按 blockers 补评",
                blockers=report.blockers,
            )

        now = self.clock()
        snapshot = report.to_snapshot()
        snapshot["seal_meta"] = {
            "chair_name": chair_name.strip(),
            "note": note,
            "signed_at": now,
        }
        # 把签章时刻的有效分指纹写入快照：杯赛采用据此确认“签章基于当前分数”
        snapshot["score_fingerprint"] = score_fingerprint(self.conn, debate_id)
        digest = canonical_digest(snapshot)

        seal_no_row = self.conn.execute(
            "SELECT COALESCE(MAX(seal_no), 0) + 1 AS n FROM seals WHERE debate_id=?",
            (debate_id,),
        ).fetchone()
        seal_no = int(seal_no_row["n"])
        winner_team_id = None
        if report.winner_side in ("A", "B"):
            winner_team_id = self._resolve_team(debate_id, report.winner_side)["id"]

        cur = self.conn.execute(
            """INSERT INTO seals(
                   debate_id, seal_no, sealed_at, chair_name, winner_side,
                   winner_team_id, snapshot_json, content_digest, note)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                debate_id, seal_no, now, chair_name.strip(), report.winner_side,
                winner_team_id,
                json.dumps(snapshot, ensure_ascii=False), digest, note,
            ),
        )
        seal_id = int(cur.lastrowid)
        self._audit(
            "seal_signed",
            {
                "seal_id": seal_id,
                "seal_no": seal_no,
                "chair": chair_name,
                "winner_side": report.winner_side,
                "totals_rational": snapshot["totals_rational"],
                "content_digest": digest,
            },
            debate_id,
            actor or chair_name,
        )
        # 签章前复核若发生过级联作废，同样要驱动杯赛暂停状态
        self.refresh_cup_after_score_change(
            debate_id, trigger={"action": "chair_sign", "seal_id": seal_id})
        self.conn.commit()
        return {
            "seal_id": seal_id,
            "seal_no": seal_no,
            "sealed_at": now,
            "chair_name": chair_name.strip(),
            "winner_side": report.winner_side,
            "winner_team_id": winner_team_id,
            "snapshot": snapshot,
            "content_digest": digest,
        }

    def list_seals(self, debate_id: int) -> List[dict]:
        rows = self.conn.execute(
            "SELECT id, seal_no, sealed_at, chair_name, winner_side, "
            "winner_team_id, content_digest, note FROM seals "
            "WHERE debate_id=? ORDER BY seal_no",
            (debate_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_seal(self, seal_ref: Any) -> dict:
        if isinstance(seal_ref, int):
            row = self.conn.execute("SELECT * FROM seals WHERE id=?", (seal_ref,)).fetchone()
        else:
            row = self.conn.execute(
                "SELECT * FROM seals WHERE seal_no=?", (int(seal_ref),)
            ).fetchone()
        if row is None:
            raise NotFoundError(f"签章 {seal_ref!r} 不存在")
        result = dict(row)
        result["snapshot"] = json.loads(row["snapshot_json"])
        result["digest_verified"] = canonical_digest(result["snapshot"]) == row["content_digest"]
        return result

    def _resolve_seal_no(self, debate_id: int, seal_ref: Any) -> dict:
        """按“本场比赛 + 签章序号 seal_no”解析签章（seal_no 每场从 1 开始）。"""
        seal_no = seal_ref if isinstance(seal_ref, int) else int(str(seal_ref))
        row = self.conn.execute(
            "SELECT * FROM seals WHERE debate_id=? AND seal_no=?",
            (debate_id, seal_no),
        ).fetchone()
        if row is None:
            raise NotFoundError(f"比赛 {debate_id} 没有签章 #{seal_no}")
        result = dict(row)
        result["snapshot"] = json.loads(row["snapshot_json"])
        result["digest_verified"] = canonical_digest(result["snapshot"]) == row["content_digest"]
        return result

    # ------------------------------------------------------------- 学校确认
    def confirm_verdict(
        self,
        debate_id: int,
        school_ref: Any,
        viewer_name: str,
        seal_ref: Any = None,
        *,
        note: Optional[str] = None,
        actor: Optional[str] = None,
    ) -> dict:
        """参赛队所属学校分别确认“本队已看到的当前裁决”。"""
        if not viewer_name or not viewer_name.strip():
            raise ValidationError("确认人姓名不能为空")
        school = self._resolve_school(school_ref)
        team_school_ids = {
            r["school_id"]
            for r in self.conn.execute(
                "SELECT school_id FROM teams WHERE debate_id=?", (debate_id,)
            )
        }
        if school["id"] not in team_school_ids:
            raise ValidationError(
                f"学校「{school['name']}」不是本场参赛队学校，"
                "只能由两队所属学校分别确认本队裁决"
            )

        seal = None
        if seal_ref is not None:
            seal = self._resolve_seal_no(debate_id, seal_ref)
        else:
            row = self.conn.execute(
                "SELECT * FROM seals WHERE debate_id=? ORDER BY seal_no DESC LIMIT 1",
                (debate_id,),
            ).fetchone()
            if row is not None:
                seal = dict(row)
                seal["snapshot"] = json.loads(seal["snapshot_json"])

        if seal is not None:
            seal_id = seal["id"]
            seen_digest = seal["content_digest"]
            seen_ref = f"seal#{seal['seal_no']}"
        else:
            report = compute_status(self.conn, debate_id)
            snapshot = report.to_snapshot()
            seal_id = None
            seen_digest = canonical_digest(snapshot)
            seen_ref = "current-unsealed"

        now = self.clock()
        try:
            cur = self.conn.execute(
                """INSERT INTO verdict_confirmations(
                       debate_id, school_id, seal_id, seen_digest,
                       viewer_name, confirmed_at, note)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (debate_id, school["id"], seal_id, seen_digest,
                 viewer_name.strip(), now, note),
            )
            confirmation_id = int(cur.lastrowid)
            already = False
        except sqlite3.IntegrityError:
            row = self.conn.execute(
                """SELECT * FROM verdict_confirmations
                    WHERE debate_id=? AND school_id=?
                      AND (seal_id IS ? OR seal_id = ?)""",
                (debate_id, school["id"], seal_id, seal_id),
            ).fetchone()
            confirmation_id = int(row["id"])
            already = True

        self._audit(
            "school_verdict_confirmed",
            {
                "confirmation_id": confirmation_id,
                "school_id": school["id"],
                "school_name": school["name"],
                "viewer": viewer_name,
                "seen": seen_ref,
                "seen_digest": seen_digest,
                "already_confirmed": already,
            },
            debate_id,
            actor or viewer_name,
        )
        self.conn.commit()
        return {
            "confirmation_id": confirmation_id,
            "school": school["name"],
            "seal_id": seal_id,
            "seen_ref": seen_ref,
            "seen_digest": seen_digest,
            "confirmed_at": now,
            "already_confirmed": already,
        }

    def list_confirmations(self, debate_id: int) -> List[dict]:
        rows = self.conn.execute(
            """
            SELECT c.id, c.school_id, s.name AS school_name, c.seal_id,
                   se.seal_no, c.seen_digest, c.viewer_name,
                   c.confirmed_at, c.note
              FROM verdict_confirmations c
              JOIN schools s ON s.id = c.school_id
              LEFT JOIN seals se ON se.id = c.seal_id
             WHERE c.debate_id = ?
             ORDER BY c.id
            """,
            (debate_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------- 补评安排
    def arrange_makeup(
        self,
        debate_id: int,
        item_ref: Any,
        needed: Optional[int] = None,
        *,
        actor: str = "补评安排",
    ) -> dict:
        """为受影响分项从“其他独立组”挑选补齐评委并创建 makeup 指派。

        * 避开整场禁评学校评委；
        * 避开本项所有已出现过分数（含已作废）的评委所在闭包组；
        * 新评委之间、与现有健康评委之间组互异；
        * 受评委项数上限约束；
        * 只创建指派，不代交分数——未回执不会被当零分。
        """
        report = compute_status(self.conn, debate_id)
        item_status = report.item_by_ref(item_ref)
        if item_status is None:
            raise NotFoundError(f"分项 {item_ref!r} 不存在")
        debate = self._get_debate(debate_id)

        n_a = item_status.teams["A"].independent_count
        n_b = item_status.teams["B"].independent_count
        need = max(
            debate["quorum"] - n_a,
            debate["quorum"] - n_b,
            debate["paired_quorum"] - item_status.paired_count,
            0,
        )
        if needed is not None:
            if not isinstance(needed, int) or isinstance(needed, bool) or needed < 0:
                raise ValidationError("needed 必须是非负整数")
            need = max(need, needed)
        if need == 0:
            return {"item_code": item_status.code, "need": 0, "slots": [],
                    "message": "该分项配额与成对人数均已满足，无需补评"}

        uf = build_closure(self.conn, debate_id)
        forbidden_roots = set()
        # 本项任何已交分（含作废）评委的闭包组都不得再作为补评来源
        touched = self.conn.execute(
            "SELECT DISTINCT judge_id FROM scores WHERE item_id=?",
            (item_status.item_id,),
        ).fetchall()
        for r in touched:
            forbidden_roots.add(uf.find(party_node("judge", r["judge_id"])))
        # 已有健康有效分的组同样占用
        for side in ("A", "B"):
            for e in item_status.teams[side].entries:
                forbidden_roots.add(e.group)
        assigned_judge_ids = {
            r["judge_id"]
            for r in self.conn.execute(
                "SELECT judge_id FROM assignments WHERE item_id=?",
                (item_status.item_id,),
            ).fetchall()
        }
        barred = self.current_barred_judge_ids(debate_id)
        loads = {
            r["id"]: r["c"]
            for r in self.conn.execute(
                "SELECT judge_id AS id, COUNT(*) AS c FROM assignments "
                "WHERE status='active' GROUP BY judge_id"
            ).fetchall()
        }

        candidates = []
        for j in self.conn.execute(
            "SELECT id, name FROM judges WHERE debate_id=? ORDER BY id", (debate_id,)
        ).fetchall():
            jid = j["id"]
            if jid in barred or jid in assigned_judge_ids:
                continue
            g = uf.find(party_node("judge", jid))
            if g in forbidden_roots:
                continue
            if loads.get(jid, 0) >= debate["max_items_per_judge"]:
                continue
            candidates.append((j, g, loads.get(jid, 0)))
        candidates.sort(key=lambda x: (x[2], x[0]["id"]))

        picked: List[Tuple[sqlite3.Row, str]] = []
        used_groups = set(forbidden_roots)
        extra_load: Dict[int, int] = {}
        for j, g, base_load in candidates:
            if len(picked) >= need:
                break
            if g in used_groups:
                continue
            if base_load + extra_load.get(j["id"], 0) >= debate["max_items_per_judge"]:
                continue
            picked.append((j, g))
            used_groups.add(g)
            extra_load[j["id"]] = extra_load.get(j["id"], 0) + 1

        if len(picked) < need:
            raise AssignmentImpossible(
                f"分项「{item_status.name}」补评需要 {need} 名来自其他独立组的评委，"
                f"只找到 {len(picked)} 名合格候选",
                {
                    "item_code": item_status.code,
                    "need": need,
                    "eligible_candidates": [
                        {"judge_id": j["id"], "name": j["name"], "group": g}
                        for j, g, _ in candidates
                    ],
                    "forbidden_groups": sorted(forbidden_roots),
                },
            )

        now = self.clock()
        slots = []
        for j, g in picked:
            cur = self.conn.execute(
                """INSERT INTO assignments(
                       debate_id, item_id, judge_id, source, status, assigned_at)
                   VALUES (?, ?, ?, 'makeup', 'active', ?)""",
                (debate_id, item_status.item_id, j["id"], now),
            )
            slots.append(
                {
                    "assignment_id": int(cur.lastrowid),
                    "judge_id": j["id"],
                    "judge_name": j["name"],
                    "recusal_group": g,
                }
            )
        self._audit(
            "makeup_arranged",
            {"item_code": item_status.code, "need": need, "slots": slots},
            debate_id,
            actor,
        )
        self.conn.commit()
        return {"item_code": item_status.code, "need": need, "slots": slots}
