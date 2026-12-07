#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""场地管理 / 排场 / 封场修订 / 现场放行 / 清场 / 并发与持久化测试。

运行：
    python3 -m unittest tests.test_venue -v
或：
    python3 tests/test_venue.py
"""

import sys
import subprocess
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from debate_league import LeagueService  # noqa: E402
from debate_league.errors import ConflictError, NotFoundError, ValidationError  # noqa: E402
from debate_league.venue import parse_utc  # noqa: E402

UTC = timezone.utc
DAY = datetime(2026, 12, 7, tzinfo=UTC)


def T(hour: int, minute: int = 0, day: int = 7) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=UTC)


def iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


class ManualClock:
    """确定性时钟：测试中显式推进，保证预约时段/开赛时刻可复现。"""

    def __init__(self, dt: datetime = T(1, 30)):
        self.dt = dt

    def __call__(self) -> str:
        return iso(self.dt)

    def set(self, hour: int, minute: int = 0, day: int = 7) -> None:
        self.dt = T(hour, minute, day)

    def shift(self, minutes: int) -> None:
        self.dt += timedelta(minutes=minutes)


class VenueWorld:
    """场地杯测试世界：建 8 校杯、登记 3 个房间、启用场地管理。"""

    school_names = ["一中", "二中", "三中", "四中", "五中", "六中", "七中", "八中"]

    def __init__(self, svc: LeagueService = None, n: int = 8, code: str = "V",
                 clock: ManualClock = None):
        self.clk = clock or ManualClock(T(1, 30))
        self.svc = svc or LeagueService(":memory:", clock=self.clk)
        self.n = n
        self.code = code
        self.schools = [
            self.svc.create_school(f"{code}-S{i}", f"场地{code}{self.school_names[i]}")
            for i in range(n)
        ]
        self.cup = self.svc.create_cup(code, f"{code}场地杯", self.schools)
        self.room_ids = {
            "R1": self.svc.register_room(f"{code}-R1", f"{code}一号厅"),
            "R2": self.svc.register_room(f"{code}-R2", f"{code}二号厅"),
            "R3": self.svc.register_room(f"{code}-R3", f"{code}三号厅"),
        }
        self.svc.enable_venue_management(self.cup, actor="赛务甲")
        self._seq = 0

    # ------------------------------------------------------------ 便捷构造
    def _room_ref(self, room: str) -> str:
        """测试选项里的短键 R1/R2/R3 映射到本世界带杯码前缀的房间代码；
        传入完整代码（如跨杯共享房间 SHARED）时原样返回。"""
        if room in self.room_ids:
            return f"{self.code}-{room}"
        return room

    def fid(self, round_no: int, position: int) -> int:
        bracket = self.svc.cup_bracket(self.cup)
        for r in bracket["rounds"]:
            if r["round_no"] == round_no:
                return r["fixtures"][position]["fixture_id"]
        raise KeyError((round_no, position))

    def round_fids(self, round_no: int):
        bracket = self.svc.cup_bracket(self.cup)
        for r in bracket["rounds"]:
            if r["round_no"] == round_no:
                return [f["fixture_id"] for f in r["fixtures"]]
        raise KeyError(round_no)

    def add_slots(self, fixture_id: int, *options) -> dict:
        """options: (room_key, h1, m1, h2, m2) 五元组。"""
        entries = [
            {"room_code": self._room_ref(rc),
             "start": iso(T(h1, m1)), "end": iso(T(h2, m2))}
            for rc, h1, m1, h2, m2 in options
        ]
        return self.svc.add_fixture_slots(fixture_id, entries)

    def add_slot_datetimes(self, fixture_id: int, room: str,
                           start: datetime, end: datetime) -> dict:
        return self.svc.add_fixture_slots(
            fixture_id, [{"room_code": self._room_ref(room),
                          "start": iso(start), "end": iso(end)}])

    def close_room(self, room: str, h1: int, m1: int, h2: int, m2: int,
                   reason: str = "临时封场") -> dict:
        return self.svc.register_closure(
            self._room_ref(room),
            iso(T(h1, m1)), iso(T(h2, m2)), reason=reason, actor="封场登记员")

    def enter_window(self, fixture_id: int, offset_minutes: int = 2) -> datetime:
        """把时钟拨到该对阵现行预约起点后 offset 分钟（用于现场开赛）。"""
        sec = self.svc.fixture_detail(fixture_id)["venue"]
        res = sec["latest_reservation"]
        assert res is not None, f"对阵 {fixture_id} 没有现行预约"
        self.clk.dt = parse_utc(res["start_utc"]) + timedelta(minutes=offset_minutes)
        return self.clk.dt

    def preregister(self, school_a: int, school_b: int, code: str = None):
        """预登记一场 quorum=1 的最小实辩（一个分项、一名评委、一条指派）。"""
        self._seq += 1
        code = code or f"{self.code}-D{self._seq}"
        d = self.svc.create_debate(
            code, f"场地实辩{code}", quorum=1, paired_quorum=1,
            max_items_per_judge=4)
        ta = self.svc.add_team(d, "A", school_a)
        tb = self.svc.add_team(d, "B", school_b)
        self.svc.add_debater(ta, f"{code}-甲")
        self.svc.add_debater(tb, f"{code}-乙")
        item = self.svc.add_item(d, "i1", "核心交锋")
        judge = self.svc.add_judge(d, f"{code}-评委")
        self.svc.add_assignments(d, "i1", [judge])
        return d, judge, item

    def decide_venue_fixture(self, fixture_id: int, *, a_score: int = 85,
                             b_score: int = 78, clear: bool = True,
                             actor: str = "总裁判长"):
        """按场地流程打完一场：拨时钟→放行开赛→交分→签章→采用→可选清场。"""
        seats = self.svc.fixture_detail(fixture_id)["slots"]
        d, judge, item = self.preregister(seats["A"]["school_id"],
                                          seats["B"]["school_id"])
        self.enter_window(fixture_id)
        self.svc.venue_open_fixture(fixture_id, d, actor="现场放行员")
        self.svc.submit_score(d, "i1", judge, "A", a_score)
        self.svc.submit_score(d, "i1", judge, "B", b_score)
        seal = self.svc.chair_sign(d, actor)
        self.svc.adopt_cup_verdict(fixture_id, actor)
        cleared_at = None
        if clear:
            cv = self.svc.confirm_debate_cleared(d, actor="场务老周")
            cleared_at = cv["cleared_at"]
        return {"debate_id": d, "judge_id": judge, "item_id": item,
                "seal": seal, "cleared_at": cleared_at}

    def current_reservation(self, fixture_id: int) -> dict:
        return self.svc.venue_schedule_overview(self.cup) and \
            self.svc.fixture_detail(fixture_id)["venue"]["latest_reservation"]

    def assert_no_room_overlap(self):
        """库层面断言：每个房间的现行预约两两不重叠。"""
        rows = self.svc.conn.execute(
            "SELECT room_id, start_utc, end_utc, fixture_id, id AS reservation_id "
            "FROM venue_reservations WHERE is_current=1 ORDER BY room_id, start_utc"
        ).fetchall()
        by_room: dict = {}
        for r in rows:
            by_room.setdefault(r["room_id"], []).append(r)
        for rid, lst in by_room.items():
            for i in range(len(lst)):
                for j in range(i + 1, len(lst)):
                    a, b = lst[i], lst[j]
                    assert not (
                        parse_utc(a["start_utc"]) < parse_utc(b["end_utc"])
                        and parse_utc(b["start_utc"]) < parse_utc(a["end_utc"])), \
                        f"房间 {rid} 现行预约重叠：{a['reservation_id']} vs " \
                        f"{b['reservation_id']}"


# ============================================================ 配置与开关
class VenueConfigurationTests(unittest.TestCase):
    def test_room_registration_and_duplicate(self):
        svc = LeagueService(":memory:")
        rid = svc.register_room("R1", "一号厅")
        self.assertGreater(rid, 0)
        self.assertEqual(svc._resolve_room("R1")["name"], "一号厅")
        with self.assertRaises(ConflictError):
            svc.register_room("R1", "重复代码厅")
        with self.assertRaises(ValidationError):
            svc.register_room("", "空代码")
        svc.close()

    def test_slot_and_closure_time_validation(self):
        w = VenueWorld(n=4, code="CFG")
        fx = w.fid(1, 0)
        with self.assertRaises(ValidationError):
            w.svc.add_fixture_slots(fx, [{"room_code": w._room_ref("R1"),
                                          "start": iso(T(3)), "end": iso(T(2))}])
        with self.assertRaises(ValidationError):
            w.svc.add_fixture_slots(fx, [("R1", iso(T(2)), iso(T(2)))])
        with self.assertRaises(NotFoundError):
            w.svc.add_fixture_slots(fx, [{"room_code": "NOPE",
                                          "start": iso(T(2)), "end": iso(T(3))}])
        with self.assertRaises(ValidationError):
            w.close_room("R1", 5, 0, 4, 0)
        with self.assertRaises(ValidationError):
            w.svc.add_fixture_slots(fx, [])
        # 重复录入同一候选被拒绝且历史不受影响
        w.add_slots(fx, ("R1", 2, 0, 3, 0))
        with self.assertRaises(ConflictError):
            w.add_slots(fx, ("R1", 2, 0, 3, 0))
        w.svc.close()

    def test_enable_is_one_way_and_schedule_requires_it(self):
        svc = LeagueService(":memory:")
        schools = [svc.create_school(f"S{i}", f"校{i}") for i in range(4)]
        cup = svc.create_cup("NOV", "未启用杯", schools)
        with self.assertRaises(ConflictError):
            svc.schedule_cup(cup)
        svc.enable_venue_management(cup)
        with self.assertRaises(ConflictError):
            svc.enable_venue_management(cup)
        svc.close()

    def test_disabled_cup_still_uses_legacy_open_flow(self):
        svc = LeagueService(":memory:")
        schools = [svc.create_school(f"L{i}", f"旧流程校{i}") for i in range(4)]
        cup = svc.create_cup("LEGACY", "未启用场地杯", schools)
        fx0 = svc.cup_ready_fixtures(cup)[0]["fixture_id"]
        d = svc.create_debate("LEG-D1", "旧流程实辩", quorum=1, paired_quorum=1)
        ta = svc.add_team(d, "A", schools[0])
        tb = svc.add_team(d, "B", schools[1])
        svc.add_debater(ta, "甲")
        svc.add_debater(tb, "乙")
        item = svc.add_item(d, "i1", "项")
        judge = svc.add_judge(d, "J")
        svc.add_assignments(d, "i1", [judge])
        detail = svc.open_cup_fixture(fx0, d)  # 未启用场地 → 原流程
        self.assertEqual(detail["active_debate_id"], d)
        self.assertIsNone(detail["venue"])
        self.assertEqual(svc.conn.execute(
            "SELECT COUNT(*) FROM venue_reservations").fetchone()[0], 0)
        svc.close()

    def test_enabled_cup_open_routes_through_venue_gate(self):
        w = VenueWorld(n=4, code="ROUTE")
        fx = w.fid(1, 0)
        d, _, _ = w.preregister(w.schools[0], w.schools[1], code="ROUTE-D1")
        # 尚未排场：即使实辩齐备，旧入口也被路由到场地闸门并拒绝
        with self.assertRaises(ConflictError) as cm:
            w.svc.open_cup_fixture(fx, d)
        self.assertIn("待排", str(cm.exception))
        w.svc.close()


# ============================================================ 排场优化
class SchedulingOptimizationTests(unittest.TestCase):
    def _eight_team_layout(self, w: VenueWorld):
        """确定性布局：7 个对阵各给少量候选，覆盖 DAG 时序与同房相邻。"""
        w.add_slots(w.fid(1, 0), ("R1", 2, 0, 3, 0))
        w.add_slots(w.fid(1, 1), ("R2", 2, 0, 3, 0))
        w.add_slots(w.fid(1, 2), ("R3", 2, 0, 3, 0))
        w.add_slots(w.fid(1, 3), ("R1", 3, 0, 4, 0))
        w.add_slots(w.fid(2, 0), ("R2", 4, 0, 5, 0))   # 前序最晚 03:00
        w.add_slots(w.fid(2, 1), ("R3", 4, 0, 5, 0))   # 前序 F4 结束 04:00
        w.add_slots(w.fid(3, 0), ("R1", 6, 0, 7, 0))   # 前序最晚 05:00

    def test_initial_publish_all_placed_dag_and_room_conflicts(self):
        w = VenueWorld(code="PUB")
        self._eight_team_layout(w)
        rep = w.svc.schedule_cup(w.cup, actor="赛务乙")
        self.assertEqual(rep["eligible_count"], 7)
        self.assertEqual(rep["scheduled_count"], 7)
        self.assertEqual(rep["pending_count"], 0)
        self.assertEqual(rep["changed_count"], 0)  # 全部为新通知，无“改动”
        self.assertGreaterEqual(rep["optimization"]["nodes"], 1)
        w.assert_no_room_overlap()

        ov = w.svc.venue_schedule_overview(w.cup)
        self.assertEqual(len(ov["latest_notifications"]), 7)
        self.assertEqual(ov["history_arrangements"], [])
        self.assertEqual(ov["pending_fixtures"], [])

        # DAG 边界：下游起点 >= 两个直接前序现行预约结束的最大值
        by_fx = {n["fixture_id"]: n for n in ov["latest_notifications"]}
        f5, f6, final = w.fid(2, 0), w.fid(2, 1), w.fid(3, 0)
        p1a, p1b = w.fid(1, 0), w.fid(1, 1)
        p2a, p2b = w.fid(1, 2), w.fid(1, 3)
        self.assertGreaterEqual(
            parse_utc(by_fx[f5]["start_utc"]),
            max(parse_utc(by_fx[p1a]["end_utc"]),
                parse_utc(by_fx[p1b]["end_utc"])))
        self.assertGreaterEqual(
            parse_utc(by_fx[f6]["start_utc"]),
            max(parse_utc(by_fx[p2a]["end_utc"]),
                parse_utc(by_fx[p2b]["end_utc"])))
        self.assertGreaterEqual(
            parse_utc(by_fx[final]["start_utc"]),
            max(parse_utc(by_fx[f5]["end_utc"]),
                parse_utc(by_fx[f6]["end_utc"])))
        # 确定性选择：单候选布局各归其位
        self.assertEqual((by_fx[w.fid(1, 0)]["room_code"],
                          by_fx[w.fid(1, 0)]["start_utc"]),
                         ("PUB-R1", iso(T(2))))
        self.assertEqual(by_fx[w.fid(3, 0)]["room_code"], "PUB-R1")
        w.svc.close()

    def test_rerun_preserves_notifications_without_new_versions(self):
        w = VenueWorld(code="KEEP")
        self._eight_team_layout(w)
        first = w.svc.schedule_cup(w.cup)
        ids_before = {p["fixture_id"]: p["reservation_id"] for p in first["placements"]}
        second = w.svc.schedule_cup(w.cup)  # 同日同时钟再修订一次
        self.assertEqual(second["scheduled_count"], 7)
        self.assertEqual(second["changed_count"], 0)
        self.assertEqual(second["preserved_count"], 7)
        self.assertEqual(second["new_notification_count"], 0)
        ids_after = {p["fixture_id"]: p["reservation_id"] for p in second["placements"]}
        self.assertEqual(ids_before, ids_after)
        self.assertEqual(
            w.svc.conn.execute("SELECT COUNT(*) FROM venue_reservations").fetchone()[0], 7)
        self.assertEqual(
            w.svc.conn.execute(
                "SELECT COUNT(*) FROM venue_reservations WHERE version=1").fetchone()[0], 7)
        # 审计轨迹含两次排场事件
        actions = [e["action"] for e in w.svc.venue_cup_events(w.cup)]
        self.assertEqual(actions.count("venue_schedule_published"), 2)
        w.svc.close()

    def test_max_count_scarce_room_and_downstream_cascade_pending(self):
        w = VenueWorld(n=4, code="SCARCE")
        f0, f1, final = w.fid(1, 0), w.fid(1, 1), w.fid(2, 0)
        # 两场首轮都只有同一房间同一时段的唯一候选 → 至多排上 1 场
        w.add_slots(f0, ("R1", 2, 0, 3, 0))
        w.add_slots(f1, ("R1", 2, 0, 3, 0))
        # 决赛有独立房间时段，但前序缺一不可
        w.add_slots(final, ("R3", 5, 0, 6, 0))
        rep = w.svc.schedule_cup(w.cup)
        self.assertEqual(rep["scheduled_count"], 1)  # 数量优先
        self.assertEqual(rep["pending_count"], 2)
        placed = [p["fixture_id"] for p in rep["placements"]]
        pending = {p["fixture_id"]: p["reason"] for p in rep["pending"]}
        self.assertEqual(placed, [f0])  # 拓扑序确定性：先处理 f0
        self.assertEqual(set(pending), {f1, final})
        self.assertEqual(pending[final], "upstream_pending")
        self.assertIn(pending[f1], {"no_feasible_slot", "capacity_conflict"})
        ov = w.svc.venue_schedule_overview(w.cup)
        self.assertEqual([p["fixture_id"] for p in ov["latest_notifications"]], [f0])
        self.assertEqual({p["fixture_id"] for p in ov["pending_fixtures"]},
                         {f1, final})
        w.svc.close()

    def test_preservation_tiebreak_prefers_last_notified_position(self):
        w = VenueWorld(n=4, code="TIE")
        f0, f1 = w.fid(1, 0), w.fid(1, 1)
        # 两场各有 W1/W2 两个同房窗口；先录入 W1 在前
        for fx in (f0, f1):
            w.add_slots(fx, ("R1", 2, 0, 3, 0), ("R1", 3, 0, 4, 0))
        first = w.svc.schedule_cup(w.cup)
        pos = {p["fixture_id"]: (p["room_code"], p["start_utc"])
               for p in first["placements"]}
        # 贪心+最优：f0 占 W1，f1 只能 W2（数量 2 的唯一零改动方案）
        self.assertEqual(pos[f0], ("TIE-R1", iso(T(2))))
        self.assertEqual(pos[f1], ("TIE-R1", iso(T(3))))
        rid_f0 = next(p["reservation_id"] for p in first["placements"] if p["fixture_id"] == f0)
        # 再次修订：存在“对调”的等数量方案，但保留原通知是次目标 → 零改动
        second = w.svc.replan_cup(w.cup)
        self.assertEqual(second["scheduled_count"], 2)
        self.assertEqual(second["changed_count"], 0)
        self.assertEqual(second["preserved_count"], 2)
        rid_now = w.svc._current_reservation(f0)["id"]
        self.assertEqual(rid_now, rid_f0)
        w.svc.close()

    def test_cross_cup_same_room_arrangements_avoid_each_other(self):
        svc = LeagueService(":memory:", clock=ManualClock(T(1, 30)))
        wA = VenueWorld(svc=svc, n=4, code="CUPA")
        wB = VenueWorld(svc=svc, n=4, code="CUPB")
        # 两个杯赛共用同一个全局房间 SHARED（VenueWorld 自带的 R1 是各杯私房）
        shared = svc.register_room("SHARED", "跨杯共享厅")
        a0 = wA.fid(1, 0)
        svc.add_fixture_slots(a0, [{"room_id": shared,
                                    "start": iso(T(2)), "end": iso(T(3))}])
        svc.add_fixture_slots(wA.fid(1, 1), [{"room_id": shared,
                                              "start": iso(T(3)), "end": iso(T(4))}])
        wA.add_slots(wA.fid(2, 0), ("R2", 5, 0, 6, 0))
        wA.svc.schedule_cup(wA.cup)
        # B 杯首轮 B0 同时给“与 A 重叠的窗口”和“避让窗口”
        b0 = wB.fid(1, 0)
        b1 = wB.fid(1, 1)
        svc.add_fixture_slots(b0, [
            {"room_id": shared, "start": iso(T(2)), "end": iso(T(3))},
            {"room_id": shared, "start": iso(T(4)), "end": iso(T(5))}])
        svc.add_fixture_slots(b1, [
            {"room_id": shared, "start": iso(T(4)), "end": iso(T(5))},
            {"room_code": "CUPB-R2", "start": iso(T(2)), "end": iso(T(3))}])
        wB.add_slots(wB.fid(2, 0), ("R3", 6, 0, 7, 0))
        repB = wB.svc.schedule_cup(wB.cup)
        self.assertEqual(repB["scheduled_count"], 3)
        wA.assert_no_room_overlap()
        wB.assert_no_room_overlap()
        # 跨杯同房间也不重叠（全库现行预约自检）
        rows = svc.conn.execute(
            "SELECT room_id, start_utc, end_utc FROM venue_reservations "
            "WHERE is_current=1 ORDER BY room_id, start_utc").fetchall()
        for i in range(len(rows)):
            for j in range(i + 1, len(rows)):
                if rows[i]["room_id"] == rows[j]["room_id"]:
                    self.assertFalse(intervals_overlap_rows(rows[i], rows[j]))
        b0_view = svc.fixture_detail(b0)["venue"]["latest_reservation"]
        self.assertEqual(b0_view["room_id"], shared)
        self.assertEqual(b0_view["start_utc"], iso(T(4)))  # 避开 A 的 02-03
        svc.close()


def intervals_overlap_rows(a, b):
    return (parse_utc(a["start_utc"]) < parse_utc(b["end_utc"])
            and parse_utc(b["start_utc"]) < parse_utc(a["end_utc"]))


# ============================================================ 封场与修订
class ClosureRevisionTests(unittest.TestCase):
    def _small_world(self, code="CLO"):
        w = VenueWorld(n=4, code=code)
        f0, f1, final = w.fid(1, 0), w.fid(1, 1), w.fid(2, 0)
        w.add_slots(f0, ("R1", 2, 0, 3, 0))
        w.add_slots(f1, ("R1", 3, 0, 4, 0))
        w.add_slots(final, ("R2", 5, 0, 6, 0))
        w.svc.schedule_cup(w.cup)
        return w, f0, f1, final

    def test_closure_blocks_open_and_replan_counts_against_pre_closure(self):
        w, f0, f1, final = self._small_world("CLO1")
        old = w.svc._current_reservation(f0)
        cid = w.close_room("R1", 2, 0, 3, 0, reason="空调故障封场")["closure_id"]
        detail = w.svc.closure_detail(cid)
        self.assertEqual(detail["affected_count"], 1)
        self.assertEqual(detail["impacts"][0]["pre_closure_notification"]["reservation_id"],
                         old["id"])
        sec = w.svc.fixture_detail(f0)["venue"]
        self.assertTrue(sec["closure_blocked"])
        self.assertTrue(sec["latest_reservation"]["closure_blocked"])

        # 封场后受影响未开赛预约立即不可开赛
        w.clk.set(2, 5)
        d0, _, _ = w.preregister(w.schools[0], w.schools[1], code="CLO1-D0")
        with self.assertRaises(ConflictError) as cm:
            w.svc.venue_open_fixture(f0, d0)
        self.assertIn("封场", str(cm.exception))

        # 赛务补一个备选时段并修订
        w.add_slots(f0, ("R2", 4, 0, 5, 0))
        rep = w.svc.replan_cup(w.cup, actor="赛务丙")
        moves = [p for p in rep["placements"] if p["fixture_id"] == f0][0]
        self.assertEqual(moves["action"], "moved")
        self.assertTrue(moves["changed"])
        self.assertEqual(moves["room_code"], "CLO1-R2")
        self.assertEqual(moves["start_utc"], iso(T(4)))
        self.assertEqual(rep["changed_count"], 1)
        self.assertEqual(rep["changes_vs_pre_closure_total"], 1)
        cc = rep["closure_changes"][0]
        self.assertEqual(cc["closure_id"], cid)
        self.assertEqual(cc["changed_since_closure"], 1)
        self.assertTrue(cc["items"][0]["changed_since_closure"])

        # 旧通知进历史，新通知成为最新版本
        old_row = w.svc.conn.execute(
            "SELECT is_current, state FROM venue_reservations WHERE id=?",
            (old["id"],)).fetchone()
        self.assertEqual((old_row["is_current"], old_row["state"]), (0, "superseded"))
        cur = w.svc._current_reservation(f0)
        self.assertEqual(cur["version"], 2)
        self.assertEqual(cur["state"], "notified")

        # 修订后的新预约在其时段内可正常放行
        w.clk.set(4, 5)
        opened = w.svc.venue_open_fixture(f0, d0)
        self.assertEqual(opened["venue"]["latest_reservation"]["debate_id"], d0)
        w.svc.close()

    def test_change_baseline_is_last_notification_before_each_closure(self):
        w, f0, _f1, _final = self._small_world("CLO2")
        # 第一次封场 + 修订：f0 从 R1 02-03 迁到 R2 04-05
        c1 = w.close_room("R1", 2, 0, 3, 0)["closure_id"]
        w.add_slots(f0, ("R2", 4, 0, 5, 0))
        w.svc.replan_cup(w.cup)
        pos_after_p1 = w.svc._current_reservation(f0)
        self.assertEqual((pos_after_p1["room_id"], pos_after_p1["start_utc"]),
                         (w.room_ids["R2"], iso(T(4))))
        # 第二次封场覆盖新位置 R2 04-05；其快照必须是第一次修订后的位置
        c2 = w.close_room("R2", 4, 0, 5, 0, reason="二次封场")["closure_id"]
        d2 = w.svc.closure_detail(c2)
        snap = d2["impacts"][0]["pre_closure_notification"]
        self.assertEqual(snap["reservation_id"], pos_after_p1["id"])
        self.assertEqual(snap["room_code"], "CLO2-R2")
        # 再补 R3 时段并修订
        w.add_slots(f0, ("R3", 7, 0, 8, 0))
        rep = w.svc.replan_cup(w.cup)
        cc2 = next(c for c in rep["closure_changes"] if c["closure_id"] == c2)
        self.assertEqual(cc2["changed_since_closure"], 1)
        self.assertEqual(cc2["items"][0]["pre_closure_notification"]["start_utc"],
                         iso(T(4)))
        self.assertEqual(cc2["items"][0]["current_notification"]["room_code"],
                         "CLO2-R3")
        # 第一次封场基线（R1 02-03）相对当前也已是改动状态
        cc1 = next(c for c in rep["closure_changes"] if c["closure_id"] == c1)
        self.assertEqual(cc1["changed_since_closure"], 1)
        w.svc.close()

    def test_closure_causes_pending_then_new_slots_recover_downstream(self):
        w = VenueWorld(n=4, code="CLO3")
        f0, f1, final = w.fid(1, 0), w.fid(1, 1), w.fid(2, 0)
        w.add_slots(f0, ("R1", 2, 0, 3, 0))
        w.add_slots(f1, ("R2", 2, 0, 3, 0))
        w.add_slots(final, ("R3", 5, 0, 6, 0))
        w.svc.schedule_cup(w.cup)
        # 封掉 f0 唯一候选房间时段（登记区间略宽，确保覆盖）
        w.close_room("R1", 1, 30, 3, 30)
        rep = w.svc.replan_cup(w.cup)
        pending_ids = {p["fixture_id"] for p in rep["pending"]}
        self.assertIn(f0, pending_ids)
        self.assertIn(final, pending_ids)  # 上游 f0 待排 → 决赛连带待排
        self.assertIsNone(w.svc._current_reservation(f0))
        self.assertIsNone(w.svc._current_reservation(final))
        # 赛务补新时段后再次修订：f0 与决赛都能排上
        w.add_slots(f0, ("R2", 3, 30, 4, 30))
        w.add_slots(final, ("R3", 6, 30, 7, 30))
        rep2 = w.svc.replan_cup(w.cup)
        self.assertEqual(rep2["pending_count"], 0)
        self.assertEqual(rep2["scheduled_count"], 3)
        w.assert_no_room_overlap()
        w.svc.close()


# ============================================================ 现场放行与清场
class OnSiteGateTests(unittest.TestCase):
    def test_open_requires_reservation_time_window(self):
        w = VenueWorld(n=4, code="WIN")
        f0 = w.fid(1, 0)
        w.add_slots(f0, ("R1", 2, 0, 3, 0))
        w.svc.schedule_cup(w.cup)
        d, _, _ = w.preregister(w.schools[0], w.schools[1], code="WIN-D0")
        w.clk.set(1, 50)  # 早于 02:00
        with self.assertRaises(ConflictError) as cm:
            w.svc.venue_open_fixture(f0, d)
        self.assertIn("不在现行预约时段", str(cm.exception))
        w.clk.set(3, 0)  # 终点（不含）已到
        with self.assertRaises(ConflictError):
            w.svc.venue_open_fixture(f0, d)
        w.clk.set(2, 0)  # 起点含
        detail = w.svc.venue_open_fixture(f0, d)
        self.assertEqual(detail["active_debate_id"], d)
        self.assertEqual(detail["venue"]["latest_reservation"]["state"], "in_use")
        w.svc.close()

    def test_room_vacancy_gate_and_clear_scoped_to_actual_debate(self):
        w = VenueWorld(n=4, code="ROOM")
        f0, f1 = w.fid(1, 0), w.fid(1, 1)
        # 背靠背：[02,03) 与 [03,04) 端点相接，预约互不重叠
        w.add_slots(f0, ("R1", 2, 0, 3, 0))
        w.add_slots(f1, ("R1", 3, 0, 4, 0))
        w.svc.schedule_cup(w.cup)
        d0, _, _ = w.preregister(w.schools[0], w.schools[1], code="ROOM-D0")
        d1, _, _ = w.preregister(w.schools[2], w.schools[3], code="ROOM-D1")
        w.clk.set(2, 5)
        w.svc.venue_open_fixture(f0, d0)
        # 03:05 已在 f1 时段内，但 f0 实辩未清场 → 房间未腾空
        w.clk.set(3, 5)
        with self.assertRaises(ConflictError) as cm:
            w.svc.venue_open_fixture(f1, d1)
        self.assertIn("尚未腾空", str(cm.exception))
        # 场务按 d0 确认清场（即使时钟已过 f0 预约终点）
        cv0 = w.svc.confirm_debate_cleared(d0, actor="场务小赵")
        self.assertIsNotNone(cv0["cleared_at"])
        self.assertEqual(cv0["state"], "cleared")
        # f1 放行成功并入场
        w.svc.venue_open_fixture(f1, d1)
        occ = w.svc.room_status("ROOM-R1")["active_occupancies"]
        self.assertEqual([o["debate_id"] for o in occ], [d1])
        # 重复确认旧实辩 d0：幂等，且不能释放之后入场的 d1
        repeat = w.svc.confirm_debate_cleared(d0)
        self.assertTrue(repeat["idempotent_repeat"])
        self.assertIsNone(
            w.svc.fixture_detail(f1)["venue"]["latest_reservation"]["cleared_at"])
        self.assertEqual(
            w.svc.room_status("ROOM-R1")["active_occupancies"][0]["debate_id"], d1)
        # 按 d1 确认后房间才腾空
        w.svc.confirm_debate_cleared(d1)
        self.assertTrue(w.svc.room_status("ROOM-R1")["vacant"])
        w.svc.close()

    def test_predecessor_must_be_cleared_before_downstream_open(self):
        w = VenueWorld(n=4, code="PRED")
        f0, f1, final = w.fid(1, 0), w.fid(1, 1), w.fid(2, 0)
        w.add_slots(f0, ("R1", 2, 0, 3, 0))
        w.add_slots(f1, ("R2", 2, 0, 3, 0))
        w.add_slots(final, ("R3", 4, 0, 5, 0))
        w.svc.schedule_cup(w.cup)
        # 前序两场打完并采用，但都不清场
        r0 = w.decide_venue_fixture(f0, clear=False)
        r1 = w.decide_venue_fixture(f1, clear=False)
        # 决赛席位已决：A=学校0（f0 A 胜），B=学校2（f1 A 胜）
        seats = w.svc.fixture_detail(final)["slots"]
        self.assertEqual(seats["A"]["school_id"], w.schools[0])
        self.assertEqual(seats["B"]["school_id"], w.schools[2])
        df, _, _ = w.preregister(w.schools[0], w.schools[2], code="PRED-F")
        w.clk.set(4, 2)
        with self.assertRaises(ConflictError) as cm:
            w.svc.venue_open_fixture(final, df)
        self.assertIn("前序", str(cm.exception))
        # 分别清场后放行成功（R3 房间本就空着）
        w.svc.confirm_debate_cleared(r0["debate_id"])
        w.svc.confirm_debate_cleared(r1["debate_id"])
        det = w.svc.venue_open_fixture(final, df)
        self.assertEqual(det["active_debate_id"], df)
        w.svc.close()

    def test_scheduling_uses_original_end_while_started_uncleared(self):
        """前序已开赛未清场时，修订排场暂用其原定结束时间作为下游下界。"""
        w = VenueWorld(n=4, code="TENT")
        f0, f1, final = w.fid(1, 0), w.fid(1, 1), w.fid(2, 0)
        w.add_slots(f0, ("R1", 2, 0, 3, 0))
        w.add_slots(f1, ("R2", 2, 0, 3, 0))
        w.add_slots(final, ("R3", 5, 0, 6, 0))
        w.svc.schedule_cup(w.cup)
        w.decide_venue_fixture(f0, clear=False)  # 02:02 开赛，预约原定 03:00 结束
        w.decide_venue_fixture(f1, clear=False)
        # 给决赛加两个候选：02:30（早于前序原定结束 03:00，违规）与 03:00（端点可行）
        w.add_slots(final, ("R3", 2, 30, 3, 30), ("R3", 3, 0, 4, 0))
        # 封掉决赛原通知 [05,06)，迫使修订改选
        w.close_room("R3", 5, 0, 6, 0)
        rep = w.svc.replan_cup(w.cup)
        fview = [p for p in rep["placements"] if p["fixture_id"] == final][0]
        self.assertEqual(fview["start_utc"], iso(T(3)))  # 没有选 02:30
        self.assertEqual(fview["end_utc"], iso(T(4)))
        w.svc.close()

    def test_scheduling_uses_actual_clear_time_when_predecessor_cleared(self):
        """前序已清场后，下游边界以实际清场时间（可能晚于原定结束）为准。"""
        w = VenueWorld(n=4, code="ACT")
        f0, f1, final = w.fid(1, 0), w.fid(1, 1), w.fid(2, 0)
        w.add_slots(f0, ("R1", 2, 0, 3, 0))
        w.add_slots(f1, ("R2", 2, 0, 3, 0))
        w.add_slots(final, ("R3", 5, 0, 6, 0))
        w.svc.schedule_cup(w.cup)
        r0 = w.decide_venue_fixture(f0, clear=False)
        r1 = w.decide_venue_fixture(f1, clear=False)
        # 实际清场发生在 03:40（晚于原定结束 03:00）
        w.clk.set(3, 40)
        w.svc.confirm_debate_cleared(r0["debate_id"])
        w.svc.confirm_debate_cleared(r1["debate_id"])
        # 候选 [03:30,04:30) 早于实际清场 03:40 → 不可选；[04:00,05:00) 可行
        w.add_slots(final, ("R3", 3, 30, 4, 30), ("R3", 4, 0, 5, 0))
        w.close_room("R3", 5, 0, 6, 0)  # 迫使离开原 [05,06)
        rep = w.svc.replan_cup(w.cup)
        fview = [p for p in rep["placements"] if p["fixture_id"] == final][0]
        self.assertEqual(fview["start_utc"], iso(T(4)))
        w.svc.close()

    def test_decision_actions_and_time_end_do_not_clear_room(self):
        w = VenueWorld(n=4, code="NOCLEAR")
        f0 = w.fid(1, 0)
        w.add_slots(f0, ("R1", 2, 0, 3, 0))
        w.svc.schedule_cup(w.cup)
        r = w.decide_venue_fixture(f0, clear=False)
        res = w.svc._reservation_by_debate(r["debate_id"])
        self.assertIsNone(res["cleared_at"])
        # 时钟走过预约终点；暂停/签章/采用均未代替清场
        w.clk.set(6, 0)
        self.assertIsNone(w.svc._reservation_by_debate(r["debate_id"])["cleared_at"])
        self.assertFalse(w.svc.room_status("NOCLEAR-R1")["vacant"])
        # 场务确认后才腾空
        w.svc.confirm_debate_cleared(r["debate_id"])
        self.assertTrue(w.svc.room_status("NOCLEAR-R1")["vacant"])
        w.svc.close()


# ============================================================ 换胜者重打链路
class WinnerChangeReplayVenueTests(unittest.TestCase):
    def _full_layout(self, w: VenueWorld):
        w.add_slots(w.fid(1, 0), ("R1", 2, 0, 3, 0))   # 一中 vs 二中
        w.add_slots(w.fid(1, 1), ("R2", 2, 0, 3, 0))   # 三中 vs 四中
        w.add_slots(w.fid(1, 2), ("R3", 2, 0, 3, 0))   # 五中 vs 六中
        w.add_slots(w.fid(1, 3), ("R1", 3, 0, 4, 0))   # 七中 vs 八中
        w.add_slots(w.fid(2, 0), ("R2", 4, 0, 5, 0))  # 半决赛 A
        w.add_slots(w.fid(2, 1), ("R3", 4, 0, 5, 0))   # 半决赛 B
        w.add_slots(w.fid(3, 0), ("R1", 6, 0, 7, 0))    # 决赛

    def test_winner_change_replay_requires_new_booking_and_clear(self):
        w = VenueWorld(code="REP")
        self._full_layout(w)
        w.svc.schedule_cup(w.cup)
        r1 = w.round_fids(1)
        # 首轮 A 席（位置 0/2/4/6 的学校）全部胜，并逐场清场
        for fx in r1:
            w.decide_venue_fixture(fx, a_score=88, b_score=76)
        semi_a, semi_b = w.round_fids(2)
        r_semi_a = w.decide_venue_fixture(semi_a, a_score=89, b_score=82)  # 一中胜三中
        w.decide_venue_fixture(semi_b, a_score=91, b_score=84)            # 五中胜七中
        final = w.fid(3, 0)
        r_final = w.decide_venue_fixture(final, a_score=90, b_score=85,
                                         clear=False)  # 决赛旧实辩暂不清场
        self.assertEqual(w.svc.cup_bracket(w.cup)["champion"]["school_id"],
                         w.schools[0])
        old_final_res = w.svc._reservation_by_debate(r_final["debate_id"])
        self.assertEqual(old_final_res["room_code"] if "room_code" in old_final_res.keys()
                         else old_final_res["room_id"], w.room_ids["R1"])

        # 半决赛 A 迟报补评使 B（三中）反超 → 暂停 → 重签采用确认换胜者
        d_semi = r_semi_a["debate_id"]
        j2 = w.svc.add_judge(d_semi, "反超补评评委")
        w.svc.add_assignments(d_semi, "i1", [j2])
        w.svc.submit_score(d_semi, "i1", j2, "A", 60)
        w.svc.submit_score(d_semi, "i1", j2, "B", 99)
        w.svc.chair_sign(d_semi, "总裁判长")
        w.svc.adopt_cup_verdict(semi_a, "总裁判长")
        self.assertEqual(w.svc.fixture_detail(final)["state"], "replay_required")
        sec = w.svc.fixture_detail(final)["venue"]
        self.assertEqual(sec["schedule_status"], "replay_pending")
        self.assertEqual(sec["latest_reservation"]["debate_id"], r_final["debate_id"])

        # 为重打录入未来时段并修订：决赛得到全新预约（旧预约留历史、不复用）
        w.add_slots(final, ("R1", 13, 0, 14, 0))
        rep = w.svc.replan_cup(w.cup)
        fpl = [p for p in rep["placements"] if p["fixture_id"] == final][0]
        self.assertEqual(fpl["action"], "replayed")
        new_res = w.svc._current_reservation(final)
        self.assertEqual(new_res["version"], 2)
        self.assertIsNone(new_res["debate_id"])
        self.assertEqual(new_res["start_utc"], iso(T(13)))
        old_row = w.svc.conn.execute(
            "SELECT is_current, state, debate_id, cleared_at FROM venue_reservations "
            "WHERE id=?", (old_final_res["id"],)).fetchone()
        self.assertEqual((old_row["is_current"], old_row["state"]), (0, "in_use"))
        self.assertEqual(old_row["debate_id"], r_final["debate_id"])
        self.assertIsNone(old_row["cleared_at"])

        # 重打开赛：旧实辩未清场，同一房间仍不能用于下一场
        new_seats = w.svc.fixture_detail(final)["slots"]
        self.assertEqual(new_seats["A"]["school_id"], w.schools[2])  # 三中
        self.assertEqual(new_seats["B"]["school_id"], w.schools[4])  # 五中
        d_replay, j_replay, _ = w.preregister(w.schools[2], w.schools[4],
                                              code="REP-F-NEW")
        w.clk.set(13, 5)
        with self.assertRaises(ConflictError) as cm:
            w.svc.venue_open_fixture(final, d_replay)
        self.assertIn("尚未腾空", str(cm.exception))
        # 场务确认旧决赛实辩清场后，新预约 + 新实辩放行成功
        w.svc.confirm_debate_cleared(r_final["debate_id"], actor="场务老周")
        opened = w.svc.venue_open_fixture(final, d_replay)
        self.assertEqual(opened["active_debate_id"], d_replay)
        self.assertEqual(
            w.svc._current_reservation(final)["debate_id"], d_replay)

        # 重打走完裁决，新冠军为三中（schools[2]）
        w.svc.submit_score(d_replay, "i1", j_replay, "A", 93)
        w.svc.submit_score(d_replay, "i1", j_replay, "B", 86)
        w.svc.chair_sign(d_replay, "总裁判长")
        w.svc.adopt_cup_verdict(final, "总裁判长")
        self.assertEqual(w.svc.cup_bracket(w.cup)["champion"]["school_id"],
                         w.schools[2])
        ov = w.svc.venue_schedule_overview(w.cup)
        latest_final = next(n for n in ov["latest_notifications"]
                           if n["fixture_id"] == final)
        self.assertEqual(latest_final["debate_id"], d_replay)
        self.assertTrue(any(h["debate_id"] == r_final["debate_id"]
                           for h in ov["history_arrangements"]))
        # 场地审计事件完整
        actions = {e["action"] for e in w.svc.venue_cup_events(w.cup)}
        self.assertIn("venue_schedule_published", actions)
        self.assertIn("venue_fixture_opened", actions)
        self.assertIn("venue_room_cleared", actions)
        w.svc.close()

    def test_same_winner_restore_keeps_original_booking(self):
        w = VenueWorld(n=4, code="REST")
        f0, f1, final = w.fid(1, 0), w.fid(1, 1), w.fid(2, 0)
        w.add_slots(f0, ("R1", 2, 0, 3, 0))
        w.add_slots(f1, ("R2", 2, 0, 3, 0))
        w.add_slots(final, ("R3", 5, 0, 6, 0))
        w.svc.schedule_cup(w.cup)
        r0 = w.decide_venue_fixture(f0, a_score=85, b_score=78, clear=False)
        booking_id = w.svc._reservation_by_debate(r0["debate_id"])["id"]
        # 新增有效分但胜者不变 → 暂停 → 同胜者重签采用恢复
        jx = w.svc.add_judge(r0["debate_id"], "恢复补评评委")
        w.svc.add_assignments(r0["debate_id"], "i1", [jx])
        w.svc.submit_score(r0["debate_id"], "i1", jx, "A", 90)
        w.svc.submit_score(r0["debate_id"], "i1", jx, "B", 70)
        w.svc.chair_sign(r0["debate_id"], "总裁判长")
        w.svc.adopt_cup_verdict(f0, "总裁判长")
        detail = w.svc.fixture_detail(f0)
        # 最新采用行本身为 effective；被替换的旧采用行标记 restored_same_winner
        self.assertEqual(detail["current_adoption"]["state"], "effective")
        self.assertIn("restored_same_winner",
                      [a["state"] for a in detail["adoption_history"]])
        # 再跑一次排场：f0 有在用实辩被锁定，预约行不变、不产生新版本
        w.svc.schedule_cup(w.cup)
        now_row = w.svc._reservation_by_debate(r0["debate_id"])
        self.assertEqual(now_row["id"], booking_id)
        self.assertEqual(now_row["state"], "in_use")
        self.assertEqual(
            w.svc.conn.execute(
                "SELECT COUNT(*) FROM venue_reservations WHERE fixture_id=?",
                (f0,)).fetchone()[0], 1)
        w.svc.close()


# ============================================================ 持久化与并发
class VenuePersistenceAndConcurrencyTests(unittest.TestCase):
    def test_venue_state_recovers_after_reopen(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "venue.db"
            clk = ManualClock(T(1, 30))
            svc = LeagueService(str(db), clock=clk)
            w = VenueWorld(svc=svc, n=4, code="PERS", clock=clk)
            f0 = w.fid(1, 0)
            w.add_slots(f0, ("R1", 2, 0, 3, 0))
            w.add_slots(w.fid(1, 1), ("R2", 2, 0, 3, 0))
            w.add_slots(w.fid(2, 0), ("R3", 5, 0, 6, 0))
            w.svc.schedule_cup(w.cup)
            d, _, _ = w.preregister(w.schools[0], w.schools[1], code="PERS-D0")
            clk.set(2, 5)
            w.svc.venue_open_fixture(f0, d)  # 不清场，直接关闭
            svc.close()

            svc2 = LeagueService(str(db), clock=clk)
            ov = svc2.venue_schedule_overview(w.cup)
            latest = next(n for n in ov["latest_notifications"] if n["fixture_id"] == f0)
            self.assertEqual(latest["state"], "in_use")
            self.assertEqual(latest["debate_id"], d)
            self.assertIsNone(latest["cleared_at"])
            self.assertFalse(svc2.room_status("PERS-R1")["vacant"])
            # 重开后续办：场务确认清场、赛务再修订幂等
            cv = svc2.confirm_debate_cleared(d, actor="重开场务")
            self.assertIsNotNone(cv["cleared_at"])
            rep = svc2.schedule_cup(w.cup)
            self.assertEqual(rep["pending_count"], 0)
            svc2.close()

            svc3 = LeagueService(str(db), clock=clk)
            row = svc3._reservation_by_debate(d)
            self.assertEqual(row["state"], "cleared")
            self.assertEqual(row["cleared_by"], "重开场务")
            self.assertEqual(
                svc3.conn.execute("SELECT COUNT(*) FROM venue_reservations").fetchone()[0], 3)
            svc3.close()

    def test_concurrent_schedule_passes_equivalent_to_serial(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "conc.db"
            clk = ManualClock(T(1, 30))
            main = LeagueService(str(db), clock=clk)
            w = VenueWorld(svc=main, n=8, code="CONC", clock=clk)
            layout = SchedulingOptimizationTests()._eight_team_layout(w)
            w.svc.schedule_cup(w.cup)  # 先发布出全部通知
            main.close()

            errors = []
            barrier = threading.Barrier(6)

            def worker():
                try:
                    svc = LeagueService(str(db), clock=clk)
                    barrier.wait(timeout=10)
                    for _ in range(4):
                        rep = svc.schedule_cup(w.cup)
                        assert rep["scheduled_count"] == 7
                    svc.close()
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)

            threads = [threading.Thread(target=worker) for _ in range(6)]
            for th in threads:
                th.start()
            for th in threads:
                th.join(timeout=120)
            self.assertEqual(errors, [], f"并发排场出现异常：{errors!r}")

            checker = LeagueService(str(db), clock=clk)
            ov = checker.venue_schedule_overview(w.cup)
            self.assertEqual(len(ov["latest_notifications"]), 7)
            # 同一房间现行预约绝不重叠（并发串行化的不变量）
            rows = checker.conn.execute(
                "SELECT room_id, start_utc, end_utc FROM venue_reservations "
                "WHERE is_current=1 ORDER BY room_id, start_utc").fetchall()
            for i in range(len(rows)):
                for j in range(i + 1, len(rows)):
                    if rows[i]["room_id"] == rows[j]["room_id"]:
                        self.assertFalse(intervals_overlap_rows(rows[i], rows[j]))
            # 保留策略下没有因为并发重复创建版本
            self.assertEqual(
                checker.conn.execute(
                    "SELECT COUNT(*) FROM venue_reservations").fetchone()[0], 7)
            checker.close()

    def test_concurrent_open_same_fixture_exactly_one_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "race.db"
            main = LeagueService(str(db))  # 默认真实 UTC 时钟，窗口围绕当前时刻
            w = VenueWorld(svc=main, n=4, code="RACE")
            now = datetime.now(UTC)
            f0 = w.fid(1, 0)
            w.add_slot_datetimes(
                f0, "R1", now - timedelta(minutes=10), now + timedelta(hours=2))
            w.add_slots(w.fid(1, 1), ("R2", 2, 0, 3, 0))
            w.add_slots(w.fid(2, 0), ("R3", 5, 0, 6, 0))
            w.svc.schedule_cup(w.cup)
            n_threads = 8
            debates = [w.preregister(w.schools[0], w.schools[1],
                                     code=f"RACE-D{i}")[0] for i in range(n_threads)]
            main.close()

            outcomes = []
            lock = threading.Lock()
            barrier = threading.Barrier(n_threads)

            def worker(did):
                svc = LeagueService(str(db))  # 默认真实时钟
                try:
                    barrier.wait(timeout=15)
                    svc.venue_open_fixture(f0, did, actor=f"场务线程{did}")
                    with lock:
                        outcomes.append(("ok", did))
                except Exception as exc:  # noqa: BLE001
                    with lock:
                        outcomes.append(("fail", type(exc).__name__, str(exc)[:120]))
                finally:
                    svc.close()

            threads = [threading.Thread(target=worker, args=(d,))
                       for d in debates]
            for th in threads:
                th.start()
            for th in threads:
                th.join(timeout=120)
            wins = [o for o in outcomes if o[0] == "ok"]
            self.assertEqual(len(wins), 1, f"应恰好一场开赛成功：{outcomes}")
            fails = [o for o in outcomes if o[0] == "fail"]
            self.assertTrue(all(o[1] in ("ConflictError", "IntegrityError")
                                for o in fails), outcomes)

            checker = LeagueService(str(db))
            active = checker.conn.execute(
                "SELECT COUNT(*) AS c FROM cup_fixture_debates "
                "WHERE fixture_id=? AND status='active'", (f0,)).fetchone()["c"]
            self.assertEqual(active, 1)
            res = checker._current_reservation(f0)
            self.assertEqual(res["state"], "in_use")
            self.assertEqual(res["debate_id"], wins[0][1])
            checker.close()


class VenueDemoScriptTests(unittest.TestCase):
    def test_venue_demo_script_runs_end_to_end_in_isolated_mode(self):
        script = REPO_ROOT / "examples" / "run_venue_demo.py"
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "venue_demo.db"
            proc = subprocess.run(
                [sys.executable, "-I", str(script), "--db", str(db)],
                cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=240,
            )
            if proc.returncode != 0:
                self.fail(
                    f"venue demo exited {proc.returncode}\nSTDOUT tail:\n"
                    f"{proc.stdout[-5000:]}\nSTDERR tail:\n{proc.stderr[-5000:]}")
            self.assertIn("例子跑完", proc.stdout)
            self.assertNotIn("[FAIL]", proc.stdout)
            self.assertTrue(db.exists())
            for name in ("venue_schedule_overview.json", "venue_closure_replan.json",
                         "venue_room_status.json", "venue_events.json"):
                self.assertTrue((Path(tmp) / name).exists(), f"缺少产物 {name}")
            conn = __import__("sqlite3").connect(str(db))
            conn.row_factory = __import__("sqlite3").Row
            # 3 个主杯房间 + 1 个迷你杯房间；2 个杯启用场地管理；1 次封场
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM venue_rooms").fetchone()[0], 4)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM cup_venue_settings").fetchone()[0], 2)
            self.assertGreaterEqual(
                conn.execute("SELECT COUNT(*) FROM venue_closures").fetchone()[0], 1)
            self.assertGreaterEqual(
                conn.execute("SELECT COUNT(*) FROM venue_closure_impacts").fetchone()[0], 1)
            # 主杯 9 行（首轮/半决赛 6 行 + 决赛 v1/v2/v3）+ 迷你杯 3 行 = 12
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM venue_reservations").fetchone()[0], 12)
            self.assertGreaterEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM venue_reservations WHERE cleared_at IS NOT NULL"
                ).fetchone()[0], 8)
            # 现行预约每对阵至多一条（部分唯一索引在库层兜底）
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM venue_reservations WHERE is_current=1"
                ).fetchone()[0], 10)  # 主杯 7 + 迷你杯 3
            conn.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
