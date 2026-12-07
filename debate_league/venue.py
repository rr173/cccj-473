"""场地管理、排场优化、封场修订与现场开赛放行（标准库 SQLite）。

本模块以 mixin 形式挂在 :class:`~debate_league.service.LeagueService` 上，
与淘汰杯赛引擎（:mod:`debate_league.cup`）共用同一连接、事务与审计。

业务模型
--------
- **房间** ``venue_rooms`` 全局登记，同一房间统筹所有启用场地管理的杯赛，
  因此跨杯预约在同一次排场中即互相避让。
- **备选时段** ``cup_fixture_slots`` 是赛务为每个对阵录入的候选
  ``(房间, UTC[start,end))``（含起点、不含终点）；候选本身不是预约。
- **预约版本链** ``venue_reservations``：每次发布/修订为可排对阵生成一条
  最新通知（``is_current=1``，每对阵至多一条）；被替换的未开赛通知转
  ``superseded``，排不下而撤回的转 ``retracted``，均保留在历史里。
  现场开赛后同一行转为 ``in_use`` 并绑定实辩（``debate_id/link_id``），
  锁定不可移动；场务按**该场实际实辩**确认清场后转 ``cleared``。
- **封场** ``venue_closures`` 是房间级时间封闭区间；登记时把当时受影响的
  最新通知快照进 ``venue_closure_impacts``，修订改动数始终相对
  “封场前最后通知的位置”计算。
- **排场优化**：在对阵树上按轮次拓扑处理，下游起点不得早于两个直接前序的
  边界——已清场前序取实际清场时间；已开赛未清场暂取其原定结束；未排定的
  前序会把下游一并留待排。一次排产同时避开封场、其他杯赛现行预约、仍在
  占房的历史实辩与批内重叠；目标按字典序
  ``(排上对阵数最大, 相对已通知位置改动数最小)`` 求精确最优（DFS 分支限界）。
- **现场放行** :meth:`venue_open_fixture` 在单个写事务内先过杯赛原有开赛
  条件，再过场地闸门（现行预约时间内、未被封场、房间已腾空、两个直接前序
  确已清场），然后“接入实辩 + 占用房间”原子完成。
- 所有状态落库、无内存缓存；独立连接 + ``BEGIN IMMEDIATE`` + busy_timeout
  使赛务/场务并发操作等价于逐笔办理，重开库后可从预约与占场状态继续。

未启用场地管理的杯赛不写入任何场地表，``open_cup_fixture`` 走原流程。
"""

import json
import sqlite3
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from .errors import ConflictError, NotFoundError, ValidationError

# 排场 DFS 按对阵拓扑深度递归；为超大杯赛（如 1024 队）留出栈空间。
sys.setrecursionlimit(max(sys.getrecursionlimit(), 20000))


# --------------------------------------------------------------------- 时间工具
def parse_utc(value: Any) -> datetime:
    """把 UTC 起止时间解析为 aware datetime；接受 ISO 字符串（``Z`` 后缀）或 datetime。

    朴素时间一律按 UTC 解释（题目约定时段均为 UTC）。
    """
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def normalize_utc(value: Any) -> str:
    return utc_iso(parse_utc(value))


def intervals_overlap(s1: datetime, e1: datetime,
                      s2: datetime, e2: datetime) -> bool:
    """半开区间 [s1,e1) 与 [s2,e2) 是否相交（端点相接不算重叠）。"""
    return s1 < e2 and s2 < e1


def _is_locked_error(exc: sqlite3.OperationalError) -> bool:
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


# --------------------------------------------------------------------- 排产候选
@dataclass(frozen=True)
class Choice:
    """一个可被选中的备选时段。"""

    slot_id: Optional[int]
    room_id: int
    room_code: str
    room_name: str
    start: datetime
    end: datetime
    start_utc: str
    end_utc: str

    @property
    def position(self) -> Tuple[int, str, str]:
        """已通知位置的可比三元组（房间 + UTC 起止）。"""
        return (self.room_id, self.start_utc, self.end_utc)


def optimize_schedule(
    *,
    targets: List[dict],
    choices_by_fixture: Dict[int, List[Choice]],
    baseline_pos: Dict[int, Optional[Tuple[int, str, str]]],
    obstacles: List[Tuple[int, datetime, datetime, str]],
    closures_by_room: Dict[int, List[Tuple[datetime, datetime, int]]],
    boundary_for: Callable[[int, Dict[int, Choice]], Optional[datetime]],
) -> Tuple[Dict[int, Optional[Choice]], dict]:
    """字典序精确优化：先最大化排上的对阵数，再最小化相对原通知位置的改动数。

    ``targets`` 已按对阵树拓扑序排列（轮次、位置）；``boundary_for`` 给出某
    对阵在当前已选路径下的前序时间边界，返回 None 表示前序待排（该对阵不可排）。
    返回 ``(assignment, stats)``，assignment 中每个 target 映射到选中的 Choice
    或 None（留待排）。
    """
    n = len(targets)
    best: Dict[str, Any] = {"placed": -1, "changes": 0, "assign": {}}
    nodes = 0
    candidate_checks = 0

    def feasible(cid_fx: int, c: Choice, assigned: Dict[int, Choice]
                 ) -> Tuple[bool, Optional[str]]:
        nonlocal candidate_checks
        candidate_checks += 1
        for cs, ce, _cid in closures_by_room.get(c.room_id, ()):
            if intervals_overlap(c.start, c.end, cs, ce):
                return False, "closure_overlap"
        for rid, os_, oe, _label in obstacles:
            if rid == c.room_id and intervals_overlap(c.start, c.end, os_, oe):
                return False, "locked_reservation_overlap"
        for _afid, ac in assigned.items():
            if ac.room_id == c.room_id and intervals_overlap(
                c.start, c.end, ac.start, ac.end
            ):
                return False, "plan_overlap"
        boundary = boundary_for(cid_fx, assigned)
        if boundary is None:
            return False, "predecessor_pending"
        if c.start < boundary:
            return False, "predecessor_time"
        return True, None

    def ordered_choices(fid: int, assigned: Dict[int, Choice]) -> List[Choice]:
        good: List[Choice] = []
        for c in choices_by_fixture.get(fid, ()):  # type: ignore[arg-type]
            ok, _reason = feasible(fid, c, assigned)
            if ok:
                good.append(c)
        base = baseline_pos.get(fid)
        # 同等可行时优先保留原先已通知的房间/时段（全局改动数由 DFS 目标保证）；
        # 从未通知过的对阵（base=None）不存在“改动”，所有候选代价相同。
        good.sort(key=lambda c: (base is not None and base != c.position,
                                 c.start, c.room_id,
                                 c.slot_id if c.slot_id is not None else 0))
        return good

    def step_change(fid: int, c: Choice) -> int:
        base = baseline_pos.get(fid)
        if base is None:
            return 0  # 首次通知：新增而非改动
        return 0 if base == c.position else 1

    def dfs(i: int, assigned: Dict[int, Choice], placed: int, changes: int) -> None:
        nonlocal nodes, best
        nodes += 1
        remaining = n - i
        upper = placed + remaining
        # 分支限界：本支最多只能追平当前最优数量；若改动数已不优于当前最优，剪枝
        if upper < best["placed"]:
            return
        if upper == best["placed"] and changes >= best["changes"] and best["placed"] >= 0:
            return
        if i == n:
            if (placed > best["placed"]
                    or (placed == best["placed"] and changes < best["changes"])):
                best = {"placed": placed, "changes": changes, "assign": dict(assigned)}
            return

        fx = targets[i]
        fid = fx["id"]
        for c in ordered_choices(fid, assigned):
            assigned[fid] = c
            dfs(i + 1, assigned, placed + 1, changes + step_change(fid, c))
            assigned.pop(fid, None)
            # 已达全局最优（全部排上且零改动），立即收工
            if best["placed"] == n and best["changes"] == 0:
                return
        if best["placed"] == n and best["changes"] == 0:
            return
        # 该对阵留待排
        dfs(i + 1, assigned, placed, changes)

    if n == 0:
        return {}, {"nodes": 0, "candidate_checks": 0, "placed": 0, "changes": 0}

    dfs(0, {}, 0, 0)
    assignment: Dict[int, Optional[Choice]] = {}
    for fx in targets:
        assignment[fx["id"]] = best["assign"].get(fx["id"])
    stats = {
        "nodes": nodes,
        "candidate_checks": candidate_checks,
        "placed": best["placed"],
        "changes": best["changes"],
    }
    return assignment, stats


class VenueMixin:
    """LeagueService 的场地管理能力（依赖宿主的 conn/clock/_audit/杯赛读取）。"""

    # ---------------------------------------------------------- 并发事务
    @contextmanager
    def _venue_tx(self):
        """立即取写锁的事务上下文：并发写在此串行化；异常一律回滚。"""
        attempt = 0
        while True:
            try:
                self.conn.execute("BEGIN IMMEDIATE")
                break
            except sqlite3.OperationalError as exc:
                if _is_locked_error(exc) and attempt < 8:
                    attempt += 1
                    time.sleep(min(0.05 * attempt, 0.8))
                    continue
                raise ConflictError(
                    f"数据库被其他连接占用，场地操作未执行，请重试：{exc}"
                ) from exc
        try:
            yield
        except sqlite3.OperationalError as exc:
            try:
                self.conn.rollback()
            except sqlite3.Error:
                pass
            if _is_locked_error(exc):
                raise ConflictError(
                    f"并发写入冲突，本次场地操作已回滚，请重试：{exc}"
                ) from exc
            raise
        except Exception:
            try:
                self.conn.rollback()
            except sqlite3.Error:
                pass
            raise

    # ---------------------------------------------------------- 基础解析
    def _cup_venue_enabled(self, cup_id: int) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM cup_venue_settings WHERE cup_id=?", (cup_id,)
        ).fetchone()
        return row is not None

    def _require_venue_enabled(self, cup_id: int) -> None:
        self._get_cup(cup_id)
        if not self._cup_venue_enabled(cup_id):
            raise ConflictError(
                f"杯赛 {cup_id} 尚未启用场地管理；请先调用 enable_venue_management"
            )

    def _resolve_room(self, ref: Any) -> sqlite3.Row:
        if isinstance(ref, int):
            row = self.conn.execute("SELECT * FROM venue_rooms WHERE id=?", (ref,)).fetchone()
        else:
            text = str(ref).strip()
            row = self.conn.execute(
                "SELECT * FROM venue_rooms WHERE code=? OR name=?", (text, text)
            ).fetchone()
        if row is None:
            raise NotFoundError(f"场地房间不存在: {ref!r}")
        return row

    def _current_reservation(self, fixture_id: int) -> Optional[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM venue_reservations WHERE fixture_id=? AND is_current=1",
            (fixture_id,),
        ).fetchone()

    def _reservation_by_debate(self, debate_id: int) -> Optional[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM venue_reservations WHERE debate_id=? "
            "AND opened_at IS NOT NULL ORDER BY id DESC LIMIT 1",
            (debate_id,),
        ).fetchone()

    # ============================================================ 房间登记
    def register_room(self, code: str, name: str, *, note: Optional[str] = None,
                       actor: str = "赛务") -> int:
        """登记一个全局房间（代码唯一）；同一房间统筹所有启用场地管理的杯赛。"""
        if not code or not str(code).strip():
            raise ValidationError("房间代码不能为空")
        if not name or not str(name).strip():
            raise ValidationError("房间名称不能为空")
        now = self.clock()
        try:
            cur = self.conn.execute(
                "INSERT INTO venue_rooms(code, name, created_at, note) VALUES (?, ?, ?, ?)",
                (str(code).strip(), str(name).strip(), now, note),
            )
            self.conn.commit()
        except sqlite3.IntegrityError as exc:
            raise ConflictError(f"房间代码 {code} 已存在") from exc
        room_id = int(cur.lastrowid)
        self._audit(
            "venue_room_registered",
            {"room_id": room_id, "code": str(code).strip(), "name": str(name).strip(),
             "note": note},
            actor=actor or "赛务",
        )
        self.conn.commit()
        return room_id

    # 别名
    create_venue_room = register_room
    add_room = register_room
    add_venue_room = register_room

    def list_rooms(self) -> List[dict]:
        rows = self.conn.execute(
            """SELECT r.*,
                      (SELECT COUNT(*) FROM venue_reservations v
                        WHERE v.room_id=r.id AND v.is_current=1) AS current_count,
                      (SELECT COUNT(*) FROM venue_reservations v
                        WHERE v.room_id=r.id AND v.opened_at IS NOT NULL
                          AND v.cleared_at IS NULL) AS occupied_count
                 FROM venue_rooms r ORDER BY r.id"""
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["vacant"] = d["occupied_count"] == 0
            out.append(d)
        return out

    def room_status(self, room_ref: Any = None) -> dict:
        """房间当前预约、未清场占场与封场情况；不传 room_ref 返回全部房间摘要。"""
        now_dt = parse_utc(self.clock())
        if room_ref is None:
            return {"at": self.clock(), "rooms": self.list_rooms()}
        room = self._resolve_room(room_ref)
        reservations = self.conn.execute(
            "SELECT * FROM venue_reservations WHERE room_id=? ORDER BY start_utc, id",
            (room["id"],),
        ).fetchall()
        closures = self.conn.execute(
            "SELECT * FROM venue_closures WHERE room_id=? ORDER BY start_utc, id",
            (room["id"],),
        ).fetchall()
        occupancies = [
            self._reservation_view(r, now_dt)
            for r in reservations
            if r["opened_at"] is not None and r["cleared_at"] is None
        ]
        return {
            "at": self.clock(),
            "room": dict(room),
            "vacant": not occupancies,
            "active_occupancies": occupancies,
            "current_reservations": [
                self._reservation_view(r, now_dt)
                for r in reservations if r["is_current"] == 1
            ],
            "closures": [dict(c) for c in closures],
        }

    venue_room_status = room_status

    # ============================================================ 启用杯赛场地管理
    def enable_venue_management(self, cup_id: int, *, actor: str = "赛务",
                                note: Optional[str] = None) -> dict:
        """为选定杯赛启用场地管理；启用后该杯赛开赛必须走场地放行闸门。"""
        cup = self._get_cup(cup_id)
        now = self.clock()
        with self._venue_tx():
            if self._cup_venue_enabled(cup_id):
                raise ConflictError(
                    f"杯赛 {cup_id}（{cup['code']}）已启用场地管理，不能重复启用"
                )
            self.conn.execute(
                "INSERT INTO cup_venue_settings(cup_id, enabled_at, enabled_by, note) "
                "VALUES (?, ?, ?, ?)",
                (cup_id, now, actor or "赛务", note),
            )
            self._audit(
                "venue_cup_enabled",
                {"cup_id": cup_id, "code": cup["code"], "name": cup["name"],
                 "enabled_by": actor, "note": note},
                actor=actor or "赛务",
            )
            self.conn.commit()
        return {"cup_id": cup_id, "code": cup["code"], "name": cup["name"],
                "venue_enabled": True, "enabled_at": now, "enabled_by": actor}

    enable_cup_venues = enable_venue_management
    activate_venue_management = enable_venue_management
    enable_venue = enable_venue_management

    # ============================================================ 录入备选时段
    @staticmethod
    def _normalize_slot_entry(entry: Any) -> Tuple[Any, str, str, Optional[str]]:
        if isinstance(entry, dict):
            room_ref = entry.get("room_id") or entry.get("room") or entry.get("room_code")
            if room_ref is None:
                raise ValidationError("时段条目缺少房间（room_id/room_code/room）")
            start = entry.get("start_utc") or entry.get("start")
            end = entry.get("end_utc") or entry.get("end")
            note = entry.get("note")
        elif isinstance(entry, (tuple, list)):
            if len(entry) < 3:
                raise ValidationError(
                    "时段条目须为 (房间, 起点UTC, 终点UTC) 或含 note 的四元组"
                )
            room_ref, start, end = entry[0], entry[1], entry[2]
            note = entry[3] if len(entry) > 3 else None
        else:
            raise ValidationError(f"无法识别的时段条目: {entry!r}")
        if start is None or end is None:
            raise ValidationError("时段必须同时给出 UTC 起点与终点")
        s = normalize_utc(start)
        e = normalize_utc(end)
        if parse_utc(e) <= parse_utc(s):
            raise ValidationError(f"时段终点 {e} 必须晚于起点 {s}（半开区间 [start,end)）")
        return room_ref, s, e, note

    def add_fixture_slots(self, fixture_id: int, slots: List[Any], *,
                           actor: str = "赛务") -> dict:
        """为某对阵录入若干可用房间时段（备选时段）。

        每条可为 ``{"room_code": "A厅", "start": "...UTC...", "end": "..."}``
        或 ``(房间引用, start, end)``；时间接受 ISO 字符串（UTC 或带偏移）。
        """
        fixture = self._get_fixture(fixture_id)
        if not isinstance(slots, (list, tuple)) or not slots:
            raise ValidationError("至少录入一个备选时段")
        normalized = [self._normalize_slot_entry(e) for e in slots]

        created: List[dict] = []
        with self._venue_tx():
            for room_ref, s, e, note in normalized:
                room = self._resolve_room(room_ref)
                now = self.clock()
                try:
                    cur = self.conn.execute(
                        """INSERT INTO cup_fixture_slots(
                               cup_id, fixture_id, room_id, start_utc, end_utc,
                               created_at, note)
                           VALUES (?, ?, ?, ?, ?, ?, ?)""",
                        (fixture["cup_id"], fixture_id, room["id"], s, e, now, note),
                    )
                except sqlite3.IntegrityError as exc:
                    raise ConflictError(
                        f"对阵 {fixture_id} 在房间 {room['code']} 的时段 "
                        f"[{s}, {e}) 已录入，不重复登记"
                    ) from exc
                sid = int(cur.lastrowid)
                created.append({
                    "slot_id": sid, "fixture_id": fixture_id,
                    "room_id": room["id"], "room_code": room["code"],
                    "room_name": room["name"], "start_utc": s, "end_utc": e,
                    "note": note,
                })
            self._audit(
                "venue_slots_recorded",
                {"cup_id": fixture["cup_id"], "fixture_id": fixture_id,
                 "round": fixture["round_no"], "position": fixture["position"],
                 "added": created},
                actor=actor or "赛务",
            )
            self.conn.commit()
        return {"fixture_id": fixture_id, "added_count": len(created), "slots": created}

    record_fixture_slots = add_fixture_slots
    add_fixture_available_slots = add_fixture_slots
    add_venue_slots = add_fixture_slots
    add_fixture_venue_slots = add_fixture_slots
    add_venue_slot = add_fixture_slots

    def list_fixture_slots(self, fixture_id: int) -> List[dict]:
        rows = self.conn.execute(
            """SELECT s.*, r.code AS room_code, r.name AS room_name
                 FROM cup_fixture_slots s JOIN venue_rooms r ON r.id=s.room_id
                WHERE s.fixture_id=? ORDER BY s.start_utc, r.code, s.id""",
            (fixture_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    # ============================================================ 封场登记
    def register_closure(self, room_ref: Any, start: Any, end: Any, *,
                          reason: Optional[str] = None, actor: str = "赛务") -> dict:
        """登记房间临时封场 [start,end)；快照当时受影响的未开赛最新通知。"""
        room = self._resolve_room(room_ref)
        s = normalize_utc(start)
        e = normalize_utc(end)
        if parse_utc(e) <= parse_utc(s):
            raise ValidationError(f"封场终点 {e} 必须晚于起点 {s}")
        now = self.clock()
        with self._venue_tx():
            cur = self.conn.execute(
                """INSERT INTO venue_closures(room_id, start_utc, end_utc, reason,
                                              actor, registered_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (room["id"], s, e, reason, actor or "赛务", now),
            )
            closure_id = int(cur.lastrowid)

            impacted: List[dict] = []
            current_rows = self.conn.execute(
                "SELECT * FROM venue_reservations WHERE room_id=? AND is_current=1",
                (room["id"],),
            ).fetchall()
            for r in current_rows:
                rs, re_ = parse_utc(r["start_utc"]), parse_utc(r["end_utc"])
                if not intervals_overlap(rs, re_, parse_utc(s), parse_utc(e)):
                    continue
                snapshot = {
                    "reservation_id": r["id"],
                    "cup_id": r["cup_id"],
                    "fixture_id": r["fixture_id"],
                    "room_id": r["room_id"],
                    "room_code": room["code"],
                    "start_utc": r["start_utc"],
                    "end_utc": r["end_utc"],
                    "version": r["version"],
                    "notified_at": r["notified_at"],
                }
                self.conn.execute(
                    """INSERT INTO venue_closure_impacts(
                           closure_id, room_id, cup_id, fixture_id,
                           reservation_id, snapshot_json, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (closure_id, room["id"], r["cup_id"], r["fixture_id"],
                     r["id"], json.dumps(snapshot, ensure_ascii=False), now),
                )
                impacted.append(snapshot)
            self._audit(
                "venue_closure_registered",
                {"closure_id": closure_id, "room_id": room["id"],
                 "room_code": room["code"], "start_utc": s, "end_utc": e,
                 "reason": reason, "impacted": impacted,
                 "cup_ids": sorted({snap["cup_id"] for snap in impacted})},
                actor=actor or "赛务",
            )
            self.conn.commit()
        return self.closure_detail(closure_id)

    add_closure = register_closure
    register_room_closure = register_closure
    register_venue_closure = register_closure
    add_venue_closure = register_closure
    report_closure = register_closure

    def list_closures(self, room_ref: Any = None) -> List[dict]:
        if room_ref is None:
            rows = self.conn.execute(
                """SELECT c.*, r.code AS room_code, r.name AS room_name
                     FROM venue_closures c JOIN venue_rooms r ON r.id=c.room_id
                    ORDER BY c.start_utc, c.id"""
            ).fetchall()
        else:
            room = self._resolve_room(room_ref)
            rows = self.conn.execute(
                """SELECT c.*, r.code AS room_code, r.name AS room_name
                     FROM venue_closures c JOIN venue_rooms r ON r.id=c.room_id
                    WHERE c.room_id=? ORDER BY c.start_utc, c.id""",
                (room["id"],),
            ).fetchall()
        return [dict(r) for r in rows]

    def closure_detail(self, closure_id: int) -> dict:
        crow = self.conn.execute(
            """SELECT c.*, r.code AS room_code, r.name AS room_name
                 FROM venue_closures c JOIN venue_rooms r ON r.id=c.room_id
                WHERE c.id=?""",
            (closure_id,),
        ).fetchone()
        if crow is None:
            raise NotFoundError(f"封场记录 {closure_id} 不存在")
        now_dt = parse_utc(self.clock())
        impacts = self.conn.execute(
            "SELECT * FROM venue_closure_impacts WHERE closure_id=? ORDER BY id",
            (closure_id,),
        ).fetchall()
        items = []
        changed_since_closure = 0
        for imp in impacts:
            snap = json.loads(imp["snapshot_json"])
            cur = self._current_reservation(imp["fixture_id"])
            if cur is None:
                current_view = None
                changed = True
            else:
                current_view = self._reservation_view(cur, now_dt)
                changed = (
                    cur["room_id"] != snap["room_id"]
                    or cur["start_utc"] != snap["start_utc"]
                    or cur["end_utc"] != snap["end_utc"]
                )
            if changed:
                changed_since_closure += 1
            items.append({
                "closure_impact_id": imp["id"],
                "cup_id": imp["cup_id"],
                "fixture_id": imp["fixture_id"],
                "pre_closure_notification": snap,
                "current_notification": current_view,
                "changed_since_closure": changed,
            })
        detail = dict(crow)
        detail["closure_id"] = crow["id"]
        detail["impacts"] = items
        detail["affected_count"] = len(items)
        detail["changed_since_closure"] = changed_since_closure
        detail["currently_blocking"] = self._closure_blocks_now(crow, now_dt)
        return detail

    def _closure_blocks_now(self, closure: sqlite3.Row, now_dt: datetime) -> bool:
        return parse_utc(closure["start_utc"]) <= now_dt < parse_utc(closure["end_utc"])

    # ============================================================ 排场 / 修订
    def schedule_cup_venues(self, cup_id: int, *, actor: str = "赛务",
                            reason: str = "publish") -> dict:
        """发布或修订某杯赛的场地赛程（同一引擎，幂等可重复调用）。

        为该杯赛“尚未开赛”与“因换胜者需重打”的对阵，从尚未结束的备选时段中
        做一次全局最优安排；已开赛预约锁定为历史，不移动、不复用。返回逐对阵
        决定、改动统计，以及相对各次封场前最后通知的改动数。
        """
        if reason not in ("publish", "revision"):
            raise ValidationError("reason 只能是 'publish' 或 'revision'")
        self._require_venue_enabled(cup_id)
        now_str = self.clock()
        now_dt = parse_utc(now_str)

        with self._venue_tx():
            report = self._run_scheduling_pass(
                cup_id, now_dt=now_dt, now_str=now_str, actor=actor or "赛务",
                reason=reason,
            )
            self.conn.commit()
        return report

    schedule_cup = schedule_cup_venues
    schedule_venues = schedule_cup_venues
    schedule_fixtures = schedule_cup_venues
    arrange_venues = schedule_cup_venues
    publish_cup_schedule = schedule_cup_venues
    arrange_cup_schedule = schedule_cup_venues
    run_scheduling_pass = schedule_cup_venues

    def replan_cup_schedule(self, cup_id: int, *, actor: str = "赛务") -> dict:
        """封场后赛务修订：重跑排场，改动数相对封场前最后通知计量。"""
        return self.schedule_cup_venues(cup_id, actor=actor, reason="revision")

    replan_cup = replan_cup_schedule
    revise_cup_schedule = replan_cup_schedule

    # ------------------------------------------------- 排产引擎（事务内）
    def _run_scheduling_pass(self, cup_id: int, *, now_dt: datetime, now_str: str,
                             actor: str, reason: str) -> dict:
        fixtures = self._fixtures(cup_id)
        fx_by_id = {f["id"]: f for f in fixtures}

        # 1) 确定本次可排对阵：无在用实辩者；其中有退出实辩的是换胜者重打。
        targets: List[dict] = []
        target_kind: Dict[int, str] = {}
        withdrawn_debate_ids: Dict[int, set] = {}
        for fx in fixtures:
            active_link = self._active_debate_link(fx["id"])
            links = self._all_debate_links(fx["id"])
            withdrawn = [l for l in links if l["status"] == "withdrawn"]
            withdrawn_debate_ids[fx["id"]] = {l["debate_id"] for l in withdrawn}
            if active_link is not None:
                continue  # 已开赛/已决：安排锁在历史，不参与本次排产
            targets.append(dict(fx))
            target_kind[fx["id"]] = "replay" if withdrawn else "initial"
        targets.sort(key=lambda f: (f["round_no"], f["position"], f["id"]))
        target_ids = {f["id"] for f in targets}

        # 2) 候选时段（仅尚未结束）
        choices_by_fixture: Dict[int, List[Choice]] = {}
        for fx in targets:
            rows = self.conn.execute(
                """SELECT s.*, r.code AS room_code, r.name AS room_name
                     FROM cup_fixture_slots s JOIN venue_rooms r ON r.id=s.room_id
                    WHERE s.fixture_id=? ORDER BY s.id""",
                (fx["id"],),
            ).fetchall()
            choices: List[Choice] = []
            for r in rows:
                s_dt, e_dt = parse_utc(r["start_utc"]), parse_utc(r["end_utc"])
                if e_dt <= now_dt:
                    continue  # 已结束的备选时段不再参与安排
                choices.append(Choice(
                    slot_id=r["id"], room_id=r["room_id"],
                    room_code=r["room_code"], room_name=r["room_name"],
                    start=s_dt, end=e_dt, start_utc=r["start_utc"], end_utc=r["end_utc"],
                ))
            choices_by_fixture[fx["id"]] = choices

        # 3) 固定避让物：封场 + 现行预约 + 仍占房的历史实辩
        closures_by_room: Dict[int, List[Tuple[datetime, datetime, int]]] = {}
        for c in self.conn.execute("SELECT * FROM venue_closures").fetchall():
            closures_by_room.setdefault(c["room_id"], []).append(
                (parse_utc(c["start_utc"]), parse_utc(c["end_utc"]), c["id"])
            )

        obstacles: List[Tuple[int, datetime, datetime, str]] = []
        # 每个目标对阵都有一个基线条目：None = 此前从未通知；否则为上一最新通知位置
        baseline_pos: Dict[int, Optional[Tuple[int, str, str]]] = {
            f["id"]: None for f in targets}
        current_rows = self.conn.execute(
            "SELECT * FROM venue_reservations WHERE is_current=1 ORDER BY id"
        ).fetchall()
        for r in current_rows:
            baseline_pos[r["fixture_id"]] = (
                r["room_id"], r["start_utc"], r["end_utc"]
            )
            if r["fixture_id"] in target_ids and r["opened_at"] is None:
                # 本 pass 可重排的未开赛锚点：旧位置仅作保留偏好，不作为冲突物
                continue
            obstacles.append((
                r["room_id"], parse_utc(r["start_utc"]), parse_utc(r["end_utc"]),
                f"current_reservation#{r['id']}",
            ))
        for r in self.conn.execute(
            """SELECT * FROM venue_reservations
                WHERE opened_at IS NOT NULL AND cleared_at IS NULL AND is_current=0"""
        ).fetchall():
            obstacles.append((
                r["room_id"], parse_utc(r["start_utc"]), parse_utc(r["end_utc"]),
                f"live_history_occupancy#{r['id']}",
            ))

        # 4) 前序时间边界
        def locked_boundary(pred_id: int) -> Optional[datetime]:
            link = self._active_debate_link(pred_id)
            if link is not None:
                res = self._reservation_by_debate(link["debate_id"])
                if res is not None:
                    if res["cleared_at"]:
                        return parse_utc(res["cleared_at"])  # 已清场：实际清场时间为准
                    if res["opened_at"] is not None:
                        return parse_utc(res["end_utc"])   # 已开赛未清场：暂用原定结束
                    return parse_utc(res["end_utc"])
            cur = self._current_reservation(pred_id)
            if cur is not None:
                return parse_utc(cur["end_utc"])
            return None  # 前序待排

        def boundary_for(fid: int, assigned: Dict[int, Choice]) -> Optional[datetime]:
            fx = fx_by_id[fid]
            bounds: List[datetime] = []
            for pred_col in ("slot_a_predecessor_id", "slot_b_predecessor_id"):
                pred_id = fx[pred_col]
                if pred_id is None:
                    continue
                if pred_id in target_ids:
                    pc = assigned.get(pred_id)
                    if pc is None:
                        return None  # 直接前序本次留待排
                    bounds.append(pc.end)
                else:
                    b = locked_boundary(pred_id)
                    if b is None:
                        return None
                    bounds.append(b)
            # 无直接前序（首轮）→ 没有时间下界，用 UTC 最小时间表示
            return max(bounds) if bounds else datetime.min.replace(tzinfo=timezone.utc)

        # 5) 精确优化
        assignment, stats = optimize_schedule(
            targets=targets,
            choices_by_fixture=choices_by_fixture,
            baseline_pos=baseline_pos,
            obstacles=obstacles,
            closures_by_room=closures_by_room,
            boundary_for=boundary_for,
        )

        # 6) 落库：生成新版本 / 保留原通知 / 撤回待排
        batch_id = f"venue-plan-cup{cup_id}-{now_str}"
        placements: List[dict] = []
        pending: List[dict] = []
        scheduled_count = changed_count = preserved_count = new_count = 0

        for fx in targets:
            fid = fx["id"]
            choice = assignment[fid]
            baseline = self._current_reservation(fid)
            base_pos = baseline_pos.get(fid)
            kind = target_kind[fid]

            if choice is None:
                reason_code = self._pending_reason(
                    fx, choices_by_fixture.get(fid, []), assignment,
                    obstacles, closures_by_room, boundary_for)
                if baseline is not None and baseline["opened_at"] is None:
                    self.conn.execute(
                        "UPDATE venue_reservations SET is_current=0, state='retracted' "
                        "WHERE id=? AND is_current=1",
                        (baseline["id"],),
                    )
                pending.append({
                    "fixture_id": fid, "round": fx["round_no"],
                    "position": fx["position"], "kind": kind,
                    "reason": reason_code,
                    "message": self._pending_message(reason_code),
                })
                continue

            same_position = base_pos == choice.position
            if (same_position and baseline is not None
                    and baseline["state"] == "notified"
                    and baseline["opened_at"] is None):
                # 原已通知位置不变：不新建版本、不重发通知
                preserved_count += 1
                placements.append({
                    "fixture_id": fid, "round": fx["round_no"],
                    "position": fx["position"], "action": "kept",
                    "kind": kind, "changed": False,
                    "reservation_id": baseline["id"], "version": baseline["version"],
                    "slot_id": choice.slot_id,
                    "room_id": choice.room_id, "room_code": choice.room_code,
                    "room_name": choice.room_name,
                    "start_utc": choice.start_utc, "end_utc": choice.end_utc,
                    "previous": self._position_snapshot(baseline),
                })
                continue

            # 先把旧的“最新通知”退位（部分唯一索引每对阵只允许一条 is_current=1），
            # 再插入新版本，保证同一事务内不出现两条现行通知。
            if baseline is not None:
                if baseline["opened_at"] is None:
                    # 未开赛旧通知被替换 → superseded 历史
                    self.conn.execute(
                        "UPDATE venue_reservations SET is_current=0, state='superseded' "
                        "WHERE id=? AND is_current=1",
                        (baseline["id"],),
                    )
                else:
                    # 已开赛安排锁在历史（可能是换胜者旧实辩的占房记录），
                    # 仅取消“最新通知”标记，占场/清场状态继续由该行承载
                    self.conn.execute(
                        "UPDATE venue_reservations SET is_current=0 WHERE id=? "
                        "AND is_current=1",
                        (baseline["id"],),
                    )
            version_row = self.conn.execute(
                "SELECT COALESCE(MAX(version), 0) AS mv FROM venue_reservations "
                "WHERE fixture_id=?", (fid,)
            ).fetchone()
            version = int(version_row["mv"]) + 1
            cur = self.conn.execute(
                """INSERT INTO venue_reservations(
                       cup_id, fixture_id, slot_id, room_id, start_utc, end_utc,
                       version, state, is_current, notified_at, notified_by,
                       plan_batch_id, change_from_reservation_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 'notified', 1, ?, ?, ?, ?)""",
                (cup_id, fid, choice.slot_id, choice.room_id,
                 choice.start_utc, choice.end_utc, version,
                 now_str, actor, batch_id,
                 baseline["id"] if baseline is not None else None),
            )
            new_id = int(cur.lastrowid)
            scheduled_count += 1
            if baseline is None:
                new_count += 1
            elif not same_position:
                changed_count += 1
            placements.append({
                "fixture_id": fid, "round": fx["round_no"],
                "position": fx["position"],
                "action": "created" if baseline is None else (
                    "replayed" if kind == "replay" else "moved"),
                "kind": kind, "changed": not same_position,
                "reservation_id": new_id, "version": version,
                "slot_id": choice.slot_id,
                "room_id": choice.room_id, "room_code": choice.room_code,
                "room_name": choice.room_name,
                "start_utc": choice.start_utc, "end_utc": choice.end_utc,
                "previous": self._position_snapshot(baseline) if baseline else None,
            })

        # 7) 相对各次封场前最后通知的改动数（修订计量的权威口径）
        closure_changes = self._closure_change_report(now_dt)
        closure_change_total = sum(c["changed_since_closure"] for c in closure_changes)

        report = {
            "cup_id": cup_id,
            "reason": reason,
            "at": now_str,
            "actor": actor,
            "batch_id": batch_id,
            "eligible_count": len(targets),
            "scheduled_count": scheduled_count + preserved_count,
            "new_notification_count": scheduled_count,
            "preserved_count": preserved_count,
            "changed_count": changed_count,
            "new_count": new_count,
            "pending_count": len(pending),
            "placements": placements,
            "pending": pending,
            "optimization": stats,
            "closure_changes": closure_changes,
            "changes_vs_pre_closure_total": closure_change_total,
        }
        self._audit(
            "venue_schedule_published",
            {
                "cup_id": cup_id, "reason": reason, "batch_id": batch_id,
                "eligible_count": report["eligible_count"],
                "scheduled_count": report["scheduled_count"],
                "changed_count": changed_count,
                "preserved_count": preserved_count,
                "pending_count": len(pending),
                "changes_vs_pre_closure_total": closure_change_total,
                "optimization": stats,
                "placements": [
                    {k: p[k] for k in (
                        "fixture_id", "round", "position", "action", "kind",
                        "changed", "reservation_id", "version", "room_code",
                        "start_utc", "end_utc")}
                    for p in placements
                ],
                "pending": pending,
                "closure_changes": [
                    {"closure_id": c["closure_id"], "room_code": c["room_code"],
                     "affected_count": c["affected_count"],
                     "changed_since_closure": c["changed_since_closure"]}
                    for c in closure_changes
                ],
            },
            actor=actor,
        )
        return report

    def _position_snapshot(self, r: Optional[sqlite3.Row]) -> Optional[dict]:
        if r is None:
            return None
        return {
            "reservation_id": r["id"], "version": r["version"],
            "room_id": r["room_id"],
            "start_utc": r["start_utc"], "end_utc": r["end_utc"],
            "state": r["state"],
        }

    def _pending_reason(self, fx: sqlite3.Row, choices: List[Choice],
                        assignment: Dict[int, Optional[Choice]],
                        obstacles, closures_by_room, boundary_for) -> str:
        if not choices:
            return "no_future_slot"
        # 用最终方案中的其他对阵选择复算阻塞原因
        assigned = {fid: c for fid, c in assignment.items() if c is not None}
        has_boundary_issue = False
        for c in choices:
            blocked = False
            for cs, ce, _ in closures_by_room.get(c.room_id, ()):
                if intervals_overlap(c.start, c.end, cs, ce):
                    blocked = True
            if not blocked:
                for rid, os_, oe, _ in obstacles:
                    if rid == c.room_id and intervals_overlap(c.start, c.end, os_, oe):
                        blocked = True
            if not blocked:
                for ac in assigned.values():
                    if ac.room_id == c.room_id and intervals_overlap(
                        c.start, c.end, ac.start, ac.end
                    ):
                        blocked = True
            boundary = boundary_for(fx["id"], assigned)
            if boundary is None:
                has_boundary_issue = True
                continue
            if c.start < boundary:
                has_boundary_issue = True
                continue
            if not blocked:
                return "capacity_conflict"  # 理论上优化器会排上；兜底分类
        if has_boundary_issue:
            return "upstream_pending"
        return "no_feasible_slot"

    @staticmethod
    def _pending_message(code: str) -> str:
        return {
            "no_future_slot": "没有尚未结束的备选时段可安排",
            "no_feasible_slot": "备选时段均与封场/现行预约/重叠预约或前序时间冲突",
            "upstream_pending": "两场直接前序中尚有未排定或未完成清场的对阵，下游不能排定",
            "capacity_conflict": "房间容量竞争下本次未能排上",
        }.get(code, "本次未能排定，留待后续修订")

    def _closure_change_report(self, now_dt: datetime) -> List[dict]:
        out = []
        closures = self.conn.execute(
            """SELECT c.*, r.code AS room_code, r.name AS room_name
                 FROM venue_closures c JOIN venue_rooms r ON r.id=c.room_id
                ORDER BY c.id"""
        ).fetchall()
        for c in closures:
            imps = self.conn.execute(
                "SELECT * FROM venue_closure_impacts WHERE closure_id=? ORDER BY id",
                (c["id"],),
            ).fetchall()
            items = []
            changed_n = 0
            for imp in imps:
                snap = json.loads(imp["snapshot_json"])
                cur = self._current_reservation(imp["fixture_id"])
                if cur is None:
                    cur_view = None
                    changed = True
                else:
                    cur_view = self._reservation_view(cur, now_dt)
                    changed = (
                        cur["room_id"] != snap["room_id"]
                        or cur["start_utc"] != snap["start_utc"]
                        or cur["end_utc"] != snap["end_utc"]
                    )
                changed_n += int(changed)
                items.append({
                    "fixture_id": imp["fixture_id"],
                    "pre_closure_notification": snap,
                    "current_notification": cur_view,
                    "changed_since_closure": changed,
                })
            out.append({
                "closure_id": c["id"], "room_id": c["room_id"],
                "room_code": c["room_code"], "room_name": c["room_name"],
                "start_utc": c["start_utc"], "end_utc": c["end_utc"],
                "reason": c["reason"],
                "affected_count": len(imps),
                "changed_since_closure": changed_n,
                "items": items,
            })
        return out

    # ============================================================ 现场开赛放行
    def venue_open_fixture(self, fixture_id: int, debate_id: int, *,
                           actor: str = "现场放行") -> dict:
        """现场开赛放行：杯赛原开赛条件 + 场地闸门全部满足后，一次完成接入与占房。

        场地闸门：
        1. 对阵有现行预约且仍为未开赛通知；
        2. 当前 UTC 时间落在预约半开区间 [start,end) 内；
        3. 预约时段不与任何封场区间重叠（封场后受影响预约立即不可开赛）；
        4. 预约房间没有“已开赛未清场”的占场（房间已经腾空）；
        5. 两个直接前序对阵的在用实辩均已由场务确认清场；
        6. 杯赛原有开赛校验（实辩未用过/未交分签章、上游已决未暂停、
           席位学校一致、同对阵无在用实辩）。
        """
        fixture = self._get_fixture(fixture_id)
        cup_id = fixture["cup_id"]
        if not self._cup_venue_enabled(cup_id):
            # 未启用场地管理：退回原流程（其内部不再回调本方法，避免环）
            attached = self._attach_cup_debate(fixture_id, debate_id, self.clock())
            self.conn.commit()
            return self.fixture_detail(fixture_id)

        now_str = self.clock()
        now_dt = parse_utc(now_str)
        with self._venue_tx():
            reservation = self._current_reservation(fixture_id)
            if reservation is None:
                raise ConflictError(
                    f"对阵 {fixture_id} 尚待排定（没有现行预约），不能现场开赛；"
                    "请赛务先发布/修订排场"
                )
            if reservation["opened_at"] is not None or reservation["state"] != "notified":
                raise ConflictError(
                    f"对阵 {fixture_id} 的现行预约 #{reservation['version']} "
                    f"状态为 {reservation['state']}，已开赛或已结束，不能重复放行"
                )
            r_start, r_end = parse_utc(reservation["start_utc"]), parse_utc(
                reservation["end_utc"])
            if not (r_start <= now_dt < r_end):
                raise ConflictError(
                    f"当前 UTC 时间 {now_str} 不在现行预约时段 "
                    f"[{reservation['start_utc']}, {reservation['end_utc']}) 内，"
                    "不能现场开赛"
                )

            room = self._resolve_room(reservation["room_id"])
            closures = self.conn.execute(
                "SELECT * FROM venue_closures WHERE room_id=? ORDER BY id",
                (room["id"],),
            ).fetchall()
            for c in closures:
                if intervals_overlap(r_start, r_end,
                                     parse_utc(c["start_utc"]), parse_utc(c["end_utc"])):
                    raise ConflictError(
                        f"房间 {room['code']} 的现行预约与封场 "
                        f"[{c['start_utc']}, {c['end_utc']})"
                        f"（{c['reason'] or '临时封场'}）重叠，预约已不可用于开赛；"
                        "请赛务修订赛程"
                    )

            occupied = self.conn.execute(
                """SELECT * FROM venue_reservations
                    WHERE room_id=? AND opened_at IS NOT NULL AND cleared_at IS NULL
                    ORDER BY id""",
                (room["id"],),
            ).fetchall()
            if occupied:
                occ = occupied[0]
                raise ConflictError(
                    f"房间 {room['code']} 尚未腾空：实辩 {occ['debate_id']} "
                    f"（预约 #{occ['version']}，对阵 {occ['fixture_id']}）"
                    "已开赛但场务尚未确认清场"
                )

            for pred_col, slot in (
                ("slot_a_predecessor_id", "A"),
                ("slot_b_predecessor_id", "B"),
            ):
                pred_id = fixture[pred_col]
                if pred_id is None:
                    continue
                pred_link = self._active_debate_link(pred_id)
                if pred_link is None:
                    raise ConflictError(
                        f"{slot} 席直接前序对阵 {pred_id} 尚无在用实辩，"
                        "无法确认其清场状态"
                    )
                pred_res = self._reservation_by_debate(pred_link["debate_id"])
                if pred_res is None or pred_res["cleared_at"] is None:
                    raise ConflictError(
                        f"{slot} 席直接前序对阵 {pred_id} 的实辩 "
                        f"{pred_link['debate_id']} 尚未由场务确认清场，"
                        "本对阵现场开赛仍须等待前序确已清场"
                    )

            # 杯赛原有开赛条件与接入（同一事务；失败整体回滚，不占房）
            attached = self._attach_cup_debate(fixture_id, debate_id, now_str)
            link_id = attached["link_id"]

            self.conn.execute(
                """UPDATE venue_reservations
                      SET state='in_use', debate_id=?, link_id=?, opened_at=?, opened_by=?
                    WHERE id=?""",
                (debate_id, link_id, now_str, actor or "现场放行", reservation["id"]),
            )
            self._audit(
                "venue_fixture_opened",
                {
                    "cup_id": cup_id, "fixture_id": fixture_id,
                    "round": fixture["round_no"], "position": fixture["position"],
                    "debate_id": debate_id, "link_id": link_id,
                    "reservation_id": reservation["id"],
                    "version": reservation["version"],
                    "room_id": room["id"], "room_code": room["code"],
                    "start_utc": reservation["start_utc"],
                    "end_utc": reservation["end_utc"],
                    "opened_by": actor,
                },
                debate_id=debate_id, actor=actor or "现场放行",
            )
            self.conn.commit()
        return self.fixture_detail(fixture_id)

    open_fixture_at_venue = venue_open_fixture
    open_venue_fixture = venue_open_fixture
    venue_start_fixture = venue_open_fixture
    release_fixture_on_site = venue_open_fixture
    release_on_site = venue_open_fixture
    on_site_open = venue_open_fixture

    # ============================================================ 清场确认
    def confirm_room_cleared(self, *, reservation_id: Optional[int] = None,
                             debate_id: Optional[int] = None,
                             actor: str = "场务", note: Optional[str] = None) -> dict:
        """场务按**实际实辩**确认某个预约对应的房间已腾空。

        只更新指定预约行；重复确认同一条旧实辩是幂等 no-op，绝不会顺带清掉
        之后进入同一房间的另一场实辩。暂停、签章、退赛或预约时段结束都不会
        调用或替代本确认。
        """
        if reservation_id is None and debate_id is None:
            raise ValidationError("必须指定 reservation_id 或 debate_id")
        if not actor or not str(actor).strip():
            actor = "场务"
        with self._venue_tx():
            if reservation_id is not None:
                row = self.conn.execute(
                    "SELECT * FROM venue_reservations WHERE id=?",
                    (reservation_id,),
                ).fetchone()
            else:
                row = self._reservation_by_debate(int(debate_id))
            if row is None:
                raise NotFoundError(
                    f"找不到要确认清场的预约/实辩：reservation={reservation_id} "
                    f"debate={debate_id}"
                )
            if row["opened_at"] is None:
                raise ConflictError(
                    f"预约 #{row['version']}（对阵 {row['fixture_id']}）尚未现场开赛，"
                    "不能确认清场"
                )
            now = self.clock()
            idempotent = row["cleared_at"] is not None
            if not idempotent:
                cur = self.conn.execute(
                    """UPDATE venue_reservations
                          SET cleared_at=?, cleared_by=?, clear_note=?, state='cleared'
                        WHERE id=? AND cleared_at IS NULL""",
                    (now, actor.strip(), note, row["id"]),
                )
                if cur.rowcount != 1:
                    # 并发下已被另一连接确认：按幂等处理
                    idempotent = True
                else:
                    self._audit(
                        "venue_room_cleared",
                        {"reservation_id": row["id"], "fixture_id": row["fixture_id"],
                         "cup_id": row["cup_id"], "room_id": row["room_id"],
                         "debate_id": row["debate_id"], "cleared_at": now,
                         "cleared_by": actor, "note": note},
                        debate_id=row["debate_id"], actor=actor.strip(),
                    )
            self.conn.commit()
            fresh = self.conn.execute(
                "SELECT * FROM venue_reservations WHERE id=?", (row["id"],)
            ).fetchone()
            view = self._reservation_view(fresh, parse_utc(now))
            view["idempotent_repeat"] = idempotent
            return view

    def confirm_cleared(self, debate_id: Optional[int] = None, *,
                        reservation_id: Optional[int] = None,
                        actor: str = "场务", note: Optional[str] = None) -> dict:
        """清场确认的宽松入口：可按实辩 id 位置传参，或用关键字指定预约。"""
        if debate_id is not None:
            return self.confirm_debate_cleared(debate_id, actor=actor, note=note)
        return self.confirm_room_cleared(
            reservation_id=reservation_id, actor=actor, note=note)

    def confirm_debate_cleared(self, debate_id: int, *, actor: str = "场务",
                               note: Optional[str] = None) -> dict:
        """按实辩 id 确认清场（场务入口）。"""
        return self.confirm_room_cleared(
            debate_id=debate_id, actor=actor, note=note)

    def clear_debate(self, debate_id: int, actor: str = "场务",
                     note: Optional[str] = None) -> dict:
        """``confirm_debate_cleared`` 的简明别名。"""
        return self.confirm_debate_cleared(debate_id, actor=actor, note=note)

    mark_room_cleared = confirm_room_cleared
    confirm_venue_cleared = confirm_room_cleared

    # ============================================================ 查询
    def _reservation_view(self, r: sqlite3.Row,
                          now_dt: Optional[datetime] = None) -> dict:
        now_dt = now_dt or parse_utc(self.clock())
        room = self.conn.execute(
            "SELECT code, name FROM venue_rooms WHERE id=?", (r["room_id"],)
        ).fetchone()
        r_start, r_end = parse_utc(r["start_utc"]), parse_utc(r["end_utc"])
        closure_blocked = False
        for c in self.conn.execute(
            "SELECT start_utc, end_utc FROM venue_closures WHERE room_id=?",
            (r["room_id"],),
        ).fetchall():
            if intervals_overlap(r_start, r_end,
                                 parse_utc(c["start_utc"]), parse_utc(c["end_utc"])):
                closure_blocked = True
                break
        if r["cleared_at"] is not None:
            phase = "cleared"
        elif r["opened_at"] is not None:
            phase = "in_use"
        elif r["state"] == "notified":
            phase = "notified"
        else:
            phase = r["state"]
        return {
            "reservation_id": r["id"],
            "cup_id": r["cup_id"],
            "fixture_id": r["fixture_id"],
            "slot_id": r["slot_id"],
            "room_id": r["room_id"],
            "room_code": room["code"] if room else None,
            "room_name": room["name"] if room else None,
            "start_utc": r["start_utc"],
            "end_utc": r["end_utc"],
            "version": r["version"],
            "state": r["state"],
            "phase": phase,
            "is_current": bool(r["is_current"]),
            "notified_at": r["notified_at"],
            "notified_by": r["notified_by"],
            "plan_batch_id": r["plan_batch_id"],
            "change_from_reservation_id": r["change_from_reservation_id"],
            "debate_id": r["debate_id"],
            "link_id": r["link_id"],
            "opened_at": r["opened_at"],
            "opened_by": r["opened_by"],
            "cleared_at": r["cleared_at"],
            "cleared_by": r["cleared_by"],
            "clear_note": r["clear_note"],
            "closure_blocked": closure_blocked,
            "within_window": r_start <= now_dt < r_end,
            "bucket": "latest" if r["is_current"] == 1 else "history",
        }

    def venue_fixture_section(self, fixture: sqlite3.Row,
                              now_dt: Optional[datetime] = None) -> dict:
        """单个对阵的场地台账段（供 fixture_detail 与总览复用）。"""
        now_dt = now_dt or parse_utc(self.clock())
        rows = self.conn.execute(
            "SELECT * FROM venue_reservations WHERE fixture_id=? ORDER BY id",
            (fixture["id"],),
        ).fetchall()
        current = next((r for r in rows if r["is_current"] == 1), None)
        links = self._all_debate_links(fixture["id"])
        active_link = next((l for l in links if l["status"] == "active"), None)
        withdrawn_debate_ids = {l["debate_id"] for l in links
                                if l["status"] == "withdrawn"}
        replay_required = active_link is None and bool(withdrawn_debate_ids)

        latest_view = self._reservation_view(current, now_dt) if current else None
        history_views = [
            self._reservation_view(r, now_dt) for r in rows if r["is_current"] == 0
        ]

        if current is None:
            schedule_status = "pending"
        elif current["state"] == "notified":
            schedule_status = "scheduled"
        elif current["state"] == "cleared":
            schedule_status = "cleared"
        elif current["state"] == "in_use":
            if replay_required and current["debate_id"] in withdrawn_debate_ids:
                # 现行行是换胜者退出的旧实辩预约：它是历史占房，重打仍待新预约
                schedule_status = "replay_pending"
            else:
                schedule_status = "on_site"
        else:
            schedule_status = current["state"]

        return {
            "enabled": True,
            "schedule_status": schedule_status,
            "replay_required": replay_required,
            "latest_reservation": latest_view,
            "history_reservations": history_views,
            "all_reservations": [self._reservation_view(r, now_dt) for r in rows],
            "available_slots": self.list_fixture_slots(fixture["id"]),
            "closure_blocked": bool(latest_view and latest_view["closure_blocked"]),
        }

    def venue_schedule_overview(self, cup_id: int) -> dict:
        """赛务/场务总览：明确区分最新通知、历史安排与待排对阵。"""
        cup = self._get_cup(cup_id)
        enabled = self._cup_venue_enabled(cup_id)
        now_str = self.clock()
        now_dt = parse_utc(now_str)
        fixtures = self._fixtures(cup_id)
        fixture_sections = []
        latest_notifications: List[dict] = []
        history_arrangements: List[dict] = []
        pending_fixtures: List[dict] = []
        for fx in fixtures:
            section = self.venue_fixture_section(fx, now_dt) if enabled else {
                "enabled": False}
            item = {
                "fixture_id": fx["id"], "round": fx["round_no"],
                "position": fx["position"], **section,
            }
            fixture_sections.append(item)
            if enabled:
                if section["latest_reservation"]:
                    latest_notifications.append(section["latest_reservation"])
                history_arrangements.extend(section["history_reservations"])
                if section["schedule_status"] in ("pending", "replay_pending"):
                    pending_fixtures.append({
                        "fixture_id": fx["id"], "round": fx["round_no"],
                        "position": fx["position"],
                        "schedule_status": section["schedule_status"],
                        "replay_required": section["replay_required"],
                    })
        return {
            "cup_id": cup_id,
            "code": cup["code"],
            "name": cup["name"],
            "venue_enabled": enabled,
            "now": now_str,
            "rooms": self.list_rooms() if enabled else [],
            "closures": self.list_closures() if enabled else [],
            "fixtures": fixture_sections,
            "latest_notifications": latest_notifications,
            "history_arrangements": history_arrangements,
            "pending_fixtures": pending_fixtures,
        }

    cup_venue_schedule = venue_schedule_overview
    venue_schedule = venue_schedule_overview
    venue_overview = venue_schedule_overview
    cup_schedule_query = venue_schedule_overview
    get_venue_overview = venue_schedule_overview

    def venue_cup_events(self, cup_id: int) -> List[dict]:
        """杯赛场地管理维度的审计事件（venue_* 动作，按操作先后排序）。"""
        self._get_cup(cup_id)
        rows = self.conn.execute(
            "SELECT id, debate_id, at, actor, action, detail_json FROM audit_log "
            "WHERE action LIKE 'venue_%' ORDER BY id"
        ).fetchall()
        events = []
        for r in rows:
            detail = json.loads(r["detail_json"]) if r["detail_json"] else {}
            # 封场是房间级事件，可能一次影响多个杯赛：用 cup_ids 命中任一即可
            cup_ids = detail.get("cup_ids") or (
                [detail["cup_id"]] if detail.get("cup_id") is not None else [])
            if cup_id not in cup_ids:
                continue
            events.append({
                "audit_id": r["id"], "at": r["at"], "actor": r["actor"],
                "action": r["action"], "debate_id": r["debate_id"],
                "detail": detail,
            })
        return events
