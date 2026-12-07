#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""校际辩论联赛 · 场地管理 / 排场 / 封场修订 / 现场放行端到端例子（仅标准库）。

一条确定性时间线演示新能力的完整闭环：

  1. 建杯并为选定杯赛启用场地管理；全局登记三个房间（同房统筹所有场地杯）；
     未启用场地管理的杯赛仍按原 open_cup_fixture 流程开赛（向后兼容）。
  2. 赛务为 7 个对阵录入 UTC 备选时段（[起点,终点)），一次排场全局最优：
     先最大化排上对阵数，数量相同时尽量保留原通知房间/时段；DAG 下游起点
     不早于两个直接前序的排定结束。
  3. 现场放行：时钟进入预约时段后，只有“时段内 + 房间腾空 + 前序确已清场 +
     杯赛原有开赛条件”全部满足才能开赛；一次开赛同时接入实辩并占用房间。
  4. 临时封场：受影响的未开赛预约立即不可开赛；赛务修订时改动数按
     “封场前最后通知的位置”计量（本演示中时间不变、只换房间，改动 1 场）。
  5. 待排与恢复：房间容量不足时对阵留待排、其下游连带不能排；补时段后修订排上。
  6. 换胜者重打：旧决赛实辩退出，旧预约留历史且未清场的房间不能接待重打；
     场务按旧实辩确认清场后，新预约 + 新实辩才能放行，新冠军产生。
  7. 重开数据库后预约/占场/清场状态完整恢复；赛务与场务可用独立连接办理
     （并发不变量由 tests/test_venue.py 的多线程用例覆盖）。

运行：
    python3 examples/run_venue_demo.py
    python3 examples/run_venue_demo.py --db /tmp/venue.db
"""

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from debate_league import LeagueService  # noqa: E402
from debate_league.errors import ConflictError, LeagueError  # noqa: E402
from debate_league.venue import parse_utc  # noqa: E402

CHECKS = []
UTC = timezone.utc


def check(cond, msg):
    CHECKS.append((bool(cond), msg))
    print(f"  [{'PASS' if cond else 'FAIL'}] {msg}")
    if not cond:
        raise AssertionError(msg)


def banner(title):
    print("\n" + "=" * 78)
    print(f"  {title}")
    print("=" * 78)


def sub(title):
    print(f"\n--- {title} ---")


def dump_json(path, payload):
    Path(path).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    print(f"  已写出 {path}")


class DemoClock:
    """固定可推进的 UTC 时钟（服务的 clock 回调）。"""

    def __init__(self, dt: datetime):
        self.dt = dt

    def __call__(self) -> str:
        return self.dt.isoformat(timespec="seconds")

    def goto(self, hour: int, minute: int = 0) -> None:
        self.dt = datetime(2026, 12, 7, hour, minute, tzinfo=UTC)

    def goto_reservation_start(self, reservation: dict, offset_minutes: int = 5) -> None:
        self.dt = parse_utc(reservation["start_utc"]) + timedelta(minutes=offset_minutes)


def main():
    parser = argparse.ArgumentParser(description="场地管理端到端可跑例子")
    parser.add_argument(
        "--db",
        default=str(REPO_ROOT / "demo_output" / "venue_demo.db"),
        help="SQLite 库路径（默认 demo_output/venue_demo.db，每次重建）",
    )
    args = parser.parse_args()

    db_path = Path(args.db)
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(db_path) + suffix)
        if p.exists():
            p.unlink()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    report_dir = db_path.parent

    clock = DemoClock(datetime(2026, 12, 7, 1, 30, tzinfo=UTC))
    svc = LeagueService(str(db_path), clock=clock)
    print(f"SQLite 后端库：{db_path}")

    def T(h, m=0):
        return datetime(2026, 12, 7, h, m, tzinfo=UTC).isoformat(timespec="seconds")

    # ====================================== 1. 学校、房间与启用场地管理
    banner("1. 启用场地管理：8 校淘汰杯 + 全局 3 个房间；未启用杯赛沿用旧流程")
    school_defs = [
        ("V-SCH01", "市第一中学"), ("V-SCH02", "市第二中学"),
        ("V-SCH03", "市第三中学"), ("V-SCH04", "市第四中学"),
        ("V-SCH05", "市第五中学"), ("V-SCH06", "市第六中学"),
        ("V-SCH07", "市第七中学"), ("V-SCH08", "市第八中学"),
    ]
    schools = [svc.create_school(code, name) for code, name in school_defs]
    extra = [svc.create_school(f"V-LEG{i}", f"备选校{i}") for i in range(4)]

    rooms = {
        "R1": svc.register_room("VA-R1", "辩论 A 厅"),
        "R2": svc.register_room("VA-R2", "辩论 B 厅"),
        "R3": svc.register_room("VA-R3", "辩论 C 厅"),
    }
    check(len(svc.list_rooms()) == 3, "全局登记 3 个房间，跨杯统筹")

    cup_id = svc.create_cup("VEN-2026", "2026 校际场地淘汰杯", schools)
    svc.enable_venue_management(cup_id, actor="赛务主管")
    check(svc.venue_schedule_overview(cup_id)["venue_enabled"] is True,
          "主杯已启用场地管理")
    try:
        svc.enable_venue_management(cup_id)
        raise AssertionError("重复启用应被拒绝")
    except ConflictError:
        pass
    check(True, "重复启用场地管理被拒绝（开关一次性）")

    # 未启用场地管理的 4 校杯：旧入口直接开赛，行为不变
    legacy_cup = svc.create_cup("LEG-2026", "未启用场地杯", extra)
    legacy_fx = svc.cup_ready_fixtures(legacy_cup)[0]["fixture_id"]
    ld = svc.create_debate("LEG-D1", "旧流程实辩", quorum=1, paired_quorum=1)
    svc.add_team(ld, "A", extra[0])
    svc.add_team(ld, "B", extra[1])
    li = svc.add_item(ld, "i1", "分项")
    lj = svc.add_judge(ld, "旧流程评委")
    svc.add_assignments(ld, "i1", [lj])
    legacy_detail = svc.open_cup_fixture(legacy_fx, ld)
    check(legacy_detail["active_debate_id"] == ld and legacy_detail["venue"] is None,
          "未启用场地管理的杯赛仍按原流程开赛（venue 段为 None）")

    # ====================================== 2. 录入备选时段并首次排场
    banner("2. 录入各对阵 UTC 备选时段并发布排场（全局最优 + DAG 时序）")
    bracket = svc.cup_bracket(cup_id)

    def fid(round_no, pos):
        return next(f["fixture_id"] for r in bracket["rounds"]
                    if r["round_no"] == round_no for f in r["fixtures"]
                    if f["position"] == pos)

    f1, f2, f3, f4 = (fid(1, p) for p in range(4))
    f5, f6 = fid(2, 0), fid(2, 1)
    f7 = fid(3, 0)

    def slots(fx, *opts):
        svc.add_fixture_slots(fx, [
            {"room_code": rc, "start": T(h1, m1), "end": T(h2, m2)}
            for rc, h1, m1, h2, m2 in opts])

    # 每个对阵两个备选（同房/异房、不同时间）
    slots(f1, ("VA-R1", 2, 0, 3, 0), ("VA-R2", 2, 0, 3, 0))
    slots(f2, ("VA-R2", 2, 0, 3, 0), ("VA-R3", 2, 0, 3, 0))
    slots(f3, ("VA-R3", 2, 0, 3, 0), ("VA-R1", 2, 0, 3, 0))
    slots(f4, ("VA-R1", 3, 0, 4, 0), ("VA-R2", 3, 0, 4, 0))
    slots(f5, ("VA-R2", 4, 0, 5, 0), ("VA-R1", 4, 0, 5, 0))
    slots(f6, ("VA-R3", 4, 0, 5, 0), ("VA-R2", 4, 0, 5, 0))
    slots(f7, ("VA-R1", 6, 0, 7, 0), ("VA-R3", 6, 0, 7, 0))

    plan = svc.schedule_cup(cup_id, actor="赛务甲")
    check(plan["eligible_count"] == 7 and plan["scheduled_count"] == 7
          and plan["pending_count"] == 0,
          f"首次发布排上全部 7 个对阵（搜索 {plan['optimization']['nodes']} 节点）")
    check(plan["changed_count"] == 0 and plan["new_count"] == 7,
          "首次通知均为新增，改动数为 0")

    overview = svc.venue_schedule_overview(cup_id)
    by_fx = {n["fixture_id"]: n for n in overview["latest_notifications"]}

    def overlap(a, b):
        return parse_utc(a["start_utc"]) < parse_utc(b["end_utc"]) and \
            parse_utc(b["start_utc"]) < parse_utc(a["end_utc"])

    room_bookings = {}
    for n in overview["latest_notifications"]:
        room_bookings.setdefault(n["room_id"], []).append(n)
    no_overlap = all(
        not any(overlap(a, b) for i, a in enumerate(lst) for b in lst[i + 1:])
        for lst in room_bookings.values())
    check(no_overlap, "同一房间的现行预约两两不重叠（含跨杯统筹的房间约束）")
    check(parse_utc(by_fx[f5]["start_utc"]) >=
          max(parse_utc(by_fx[f1]["end_utc"]), parse_utc(by_fx[f2]["end_utc"])),
          "半决赛 A 起点不早于两场首轮前序排定结束")
    check(parse_utc(by_fx[f6]["start_utc"]) >=
          max(parse_utc(by_fx[f3]["end_utc"]), parse_utc(by_fx[f4]["end_utc"])),
          "半决赛 B 起点不早于两场首轮前序排定结束")
    check(parse_utc(by_fx[f7]["start_utc"]) >=
          max(parse_utc(by_fx[f5]["end_utc"]), parse_utc(by_fx[f6]["end_utc"])),
          "决赛起点不早于两场半决赛前序排定结束（胜者未知也可排场）")
    check(by_fx[f1]["room_code"] == "VA-R1" and by_fx[f4]["room_code"] == "VA-R1"
          and by_fx[f5]["room_code"] == "VA-R1",
          "优化器在数量最优下给出紧凑但不重叠的同房连排")
    dump_json(report_dir / "venue_schedule_overview.json", overview)

    # 重复发布：保留原通知，不产生新版本
    plan_again = svc.schedule_cup(cup_id)
    check(plan_again["changed_count"] == 0 and plan_again["preserved_count"] == 7,
          "再次发布零改动：尽量保留同一对阵原先已通知的房间和时段")
    check(svc.conn.execute(
        "SELECT COUNT(*) FROM venue_reservations WHERE cup_id=?", (cup_id,)).fetchone()[0]
        == 7, "保留原通知时不新增预约版本行")

    # ====================================== 3. 现场放行 + 清场闭环
    banner("3. 现场开赛放行：时段/腾空/前序清场/杯赛条件全满足才一次接入并占房")
    seq = {"n": 0}

    def play(fx, a_score=88, b_score=76, clear=True):
        seats = svc.fixture_detail(fx)["slots"]
        seq["n"] += 1
        code = f"VD-{seq['n']:02d}"
        d = svc.create_debate(code, f"场地实辩 {code}", quorum=1,
                              paired_quorum=1, max_items_per_judge=3)
        ta = svc.add_team(d, "A", seats["A"]["school_id"])
        tb = svc.add_team(d, "B", seats["B"]["school_id"])
        svc.add_debater(ta, f"{code}-甲")
        svc.add_debater(tb, f"{code}-乙")
        item = svc.add_item(d, "core", "核心交锋")
        judge = svc.add_judge(d, f"{code}-评委")
        svc.add_assignments(d, "core", [judge])
        res = svc.fixture_detail(fx)["venue"]["latest_reservation"]
        clock.goto_reservation_start(res, 2)
        detail = svc.venue_open_fixture(fx, d, actor="现场放行员")
        check(detail["active_debate_id"] == d
              and detail["venue"]["latest_reservation"]["state"] == "in_use"
              and detail["venue"]["latest_reservation"]["debate_id"] == d,
              f"对阵 R{detail['round']}#{detail['position']} 现场放行："
              "一次调用同时接入实辩并占用房间")
        svc.submit_score(d, "core", judge, "A", a_score)
        svc.submit_score(d, "core", judge, "B", b_score)
        svc.chair_sign(d, "总裁判长")
        svc.adopt_cup_verdict(fx, "总裁判长")
        if clear:
            cv = svc.confirm_debate_cleared(d, actor="场务老周")
            check(cv["state"] == "cleared",
                  f"场务按实辩 {d} 确认清场（{cv['cleared_at']}）")
        return d, judge, item

    # 时段外开赛被拒
    clock.goto(1, 40)
    early_d = svc.create_debate("VD-EARLY", "过早实辩", quorum=1, paired_quorum=1)
    svc.add_team(early_d, "A", schools[0])
    svc.add_team(early_d, "B", schools[1])
    try:
        svc.venue_open_fixture(f1, early_d)
        raise AssertionError("时段外开赛应被拒绝")
    except ConflictError as exc:
        check("不在现行预约时段" in str(exc), "预约时段之外不能开赛")

    sub("首轮四场：放行 → 交分签章采用 → 场务清场")
    d1, _, _ = play(f1)
    d2, _, _ = play(f2)
    d3, _, _ = play(f3)
    d4, _, _ = play(f4)
    check(svc.room_status("VA-R1")["vacant"] and svc.room_status("VA-R2")["vacant"]
          and svc.room_status("VA-R3")["vacant"],
          "首轮清场后三个房间均为腾空状态")

    sub("半决赛：前序已清场，放行顺利")
    d5, _, _ = play(f5, a_score=89, b_score=82)   # 一中胜三中
    d6, _, _ = play(f6, a_score=91, b_score=84)   # 五中胜七中

    # ====================================== 4. 临时封场 → 修订 → 改动数基线
    banner("4. 临时封场：受影响预约立即不可开赛；修订按封场前最后通知计改动")
    final_res = svc.fixture_detail(f7)["venue"]["latest_reservation"]
    closure = svc.register_closure(
        final_res["room_code"], final_res["start_utc"], final_res["end_utc"],
        reason="决赛厅临时封场（空调检修）", actor="封场登记员")
    check(closure["affected_count"] == 1
          and closure["impacts"][0]["pre_closure_notification"]["reservation_id"]
          == final_res["reservation_id"],
          "封场登记快照封场前最后通知的决赛预约")
    check(svc.fixture_detail(f7)["venue"]["closure_blocked"],
          "受影响的未开赛预约立即标记为封场阻断")

    # 封场时段内尝试开赛（决赛实辩已预登记）
    final_seats = svc.fixture_detail(f7)["slots"]
    df = svc.create_debate("VD-FINAL-OLD", "决赛实辩（封场受阻）",
                           quorum=1, paired_quorum=1)
    svc.add_team(df, "A", final_seats["A"]["school_id"])
    svc.add_team(df, "B", final_seats["B"]["school_id"])
    svc.add_item(df, "core", "核心交锋")
    jf = svc.add_judge(df, "决赛评委")
    svc.add_assignments(df, "core", [jf])
    clock.goto_reservation_start(final_res, 5)
    try:
        svc.venue_open_fixture(f7, df)
        raise AssertionError("封场预约不应能开赛")
    except ConflictError as exc:
        check("封场" in str(exc), "封场后受影响预约立即不可用于开赛")

    # 赛务修订：另有 R3 同时段备选；优化器保留时段、只把房间换到 R3
    replan = svc.replan_cup_schedule(cup_id, actor="赛务乙（封场修订）")
    f7_plan = next(p for p in replan["placements"] if p["fixture_id"] == f7)
    check(replan["changed_count"] == 1
          and replan["changes_vs_pre_closure_total"] == 1,
          f"本次修订改动 {replan['changed_count']} 场；相对封场前最后通知改动 "
          f"{replan['changes_vs_pre_closure_total']} 场")
    cc = replan["closure_changes"][0]
    check(cc["changed_since_closure"] == 1
          and cc["items"][0]["pre_closure_notification"]["room_code"] == final_res["room_code"],
          "改动数始终以封场前最后通知位置为基线（不被中间状态覆盖）")
    check(f7_plan["room_code"] == "VA-R3"
          and f7_plan["start_utc"] == final_res["start_utc"],
          "数量不变时优先保留原时段：决赛仅由 A 厅改到 C 厅、时间不变")
    dump_json(report_dir / "venue_closure_replan.json", replan)

    # 修订后的预约放行并打完决赛（先不清场，留给第 6 节换胜者链路）
    d7, j7, _ = play(f7, a_score=90, b_score=85, clear=False)
    champion_now = svc.cup_bracket(cup_id)["champion"]
    check(champion_now is not None and champion_now["school_id"] == schools[0],
          f"封场修订后决赛正常进行，冠军：{champion_now['school_name']}")
    old_final_booking = svc._reservation_by_debate(d7)
    check(old_final_booking["state"] == "in_use"
          and old_final_booking["cleared_at"] is None,
          "决赛旧实辩在房内进行、尚未清场（暂停/签章/采用都不会代替清场）")

    # ====================================== 5. 待排与恢复（小杯容量场景）
    banner("5. 安排不下留待排、下游连带不能排；补时段后修订全部排上")
    mini_cup = svc.create_cup("MINI-2026", "容量演练杯", extra)
    svc.register_room("MINI-R1", "迷你厅")
    svc.enable_venue_management(mini_cup, actor="赛务甲")
    mf = [f["fixture_id"] for f in svc.cup_ready_fixtures(mini_cup)]
    m0, m1, mfin = mf[0], mf[1], mf[2]
    # 两场首轮只有同一房间同一时段的唯一候选（下午时段，晚于主杯时间线当前时刻）；
    # 决赛有时段但依赖前序
    svc.add_fixture_slots(m0, [{"room_code": "MINI-R1", "start": T(15), "end": T(16)}])
    svc.add_fixture_slots(m1, [{"room_code": "MINI-R1", "start": T(15), "end": T(16)}])
    svc.add_fixture_slots(mfin, [{"room_code": "MINI-R1", "start": T(17), "end": T(18)}])
    mini_plan1 = svc.schedule_cup(mini_cup)
    check(mini_plan1["scheduled_count"] == 1 and mini_plan1["pending_count"] == 2,
          "房间容量不足：最多排上 1 场首轮，另一场与决赛留待排")
    check({p["fixture_id"] for p in mini_plan1["pending"]} == {m1, mfin}
          and any(p["reason"] == "upstream_pending"
                  for p in mini_plan1["pending"] if p["fixture_id"] == mfin),
          "待排对阵的尚未开赛下游（决赛）连带不能排定")
    svc.add_fixture_slots(m0, [{"room_code": "MINI-R1", "start": T(16), "end": T(17)}])
    svc.add_fixture_slots(m1, [{"room_code": "MINI-R1", "start": T(16), "end": T(17)}])
    mini_plan2 = svc.replan_cup_schedule(mini_cup)
    check(mini_plan2["pending_count"] == 0 and mini_plan2["scheduled_count"] == 3,
          "补齐备选时段后修订：迷你杯 3 个对阵全部排上且无重叠")

    # ====================================== 6. 换胜者重打：新预约 + 清场释放
    banner("6. 半决赛改判换胜者：决赛旧实辩退出，重打需新预约/新实辩与清场释放")
    # 半决赛 A（d5）迟报补评，B 校（三中）反超
    jx = svc.add_judge(d5, "反超补评评委")
    svc.add_assignments(d5, "core", [jx])
    svc.submit_score(d5, "core", jx, "A", 60)
    svc.submit_score(d5, "core", jx, "B", 99)
    svc.chair_sign(d5, "总裁判长")
    svc.adopt_cup_verdict(f5, "总裁判长")
    check(svc.fixture_detail(f7)["state"] == "replay_required",
          "半决赛换胜者：决赛旧实辩整棵子树退出，决赛进入 replay_required")
    sec7 = svc.fixture_detail(f7)["venue"]
    check(sec7["schedule_status"] == "replay_pending"
          and sec7["latest_reservation"]["debate_id"] == d7,
          "查询区分出：决赛现行最新通知仍是已退出旧实辩的历史占房，重打待新预约")

    # 为重打录入未来时段并修订：旧预约锁定历史、不可复用
    svc.add_fixture_slots(f7, [{"room_code": "VA-R3", "start": T(13), "end": T(14)}])
    replay_plan = svc.replan_cup_schedule(cup_id)
    f7_replay = next(p for p in replay_plan["placements"] if p["fixture_id"] == f7)
    check(f7_replay["action"] == "replayed" and f7_replay["version"] == 3
          and f7_replay["start_utc"] == T(13),
          "修订为决赛重打生成全新预约版本 v3（旧已开赛安排留在历史，不移动不复用）")
    new_booking = svc._current_reservation(f7)
    check(new_booking["state"] == "notified" and new_booking["debate_id"] is None
          and new_booking["start_utc"] == T(13)
          and new_booking["room_id"] == rooms["R3"],
          "重打预约为 13:00–14:00 C 厅的未开赛通知，尚未绑定实辩")
    old_row = svc.conn.execute(
        "SELECT is_current, state, debate_id, cleared_at FROM venue_reservations "
        "WHERE id=?", (old_final_booking["id"],)).fetchone()
    check(old_row["is_current"] == 0 and old_row["state"] == "in_use"
          and old_row["debate_id"] == d7 and old_row["cleared_at"] is None,
          "旧决赛预约转为历史安排，占房/清场状态仍由该行承载")

    # 新实辩预登记（正确队伍：三中 vs 五中）
    new_seats = svc.fixture_detail(f7)["slots"]
    check(new_seats["A"]["school_id"] == schools[2]
          and new_seats["B"]["school_id"] == schools[4],
          "重打决赛席位更新为改判后的正确队伍：市第三中学 vs 市第五中学")
    dr = svc.create_debate("VD-FINAL-REPLAY", "决赛重打实辩", quorum=1,
                           paired_quorum=1)
    svc.add_team(dr, "A", new_seats["A"]["school_id"])
    svc.add_team(dr, "B", new_seats["B"]["school_id"])
    svc.add_item(dr, "core", "核心交锋")
    jr = svc.add_judge(dr, "重打评委")
    svc.add_assignments(dr, "core", [jr])

    # 进入新预约时段尝试放行：旧实辩房间未清场 → 仍被拦住
    clock.goto_reservation_start(new_booking, 5)
    try:
        svc.venue_open_fixture(f7, dr)
        raise AssertionError("旧实辩未清场时重打不应能入场")
    except ConflictError as exc:
        check("尚未腾空" in str(exc),
              "旧实辩尚未清场的房间仍不能用于下一场（即使新预约时段已到）")

    # 重复确认旧实辩清场（幂等），且不会误清新实辩——新实辩此刻尚未入场
    svc.confirm_debate_cleared(d7, actor="场务老周")
    repeat = svc.confirm_debate_cleared(d7, actor="场务老周")
    check(repeat["idempotent_repeat"] is True, "重复确认旧实辩清场为幂等操作")
    opened_replay = svc.venue_open_fixture(f7, dr, actor="现场放行员")
    check(opened_replay["active_debate_id"] == dr
          and svc._current_reservation(f7)["debate_id"] == dr,
          "旧实辩清场后，新预约 + 新实辩一次性放行并占用房间")
    # 之后若再次重复确认旧实辩，不能释放已入场的新实辩
    svc.confirm_debate_cleared(d7)
    check(svc._reservation_by_debate(dr)["cleared_at"] is None,
          "重复确认旧实辩清场不会释放之后入场的新实辩（清场按实际实辩逐条确认）")

    svc.submit_score(dr, "core", jr, "A", 93)
    svc.submit_score(dr, "core", jr, "B", 86)
    svc.chair_sign(dr, "总裁判长")
    svc.adopt_cup_verdict(f7, "总裁判长")
    champion = svc.cup_bracket(cup_id)["champion"]
    check(champion["school_id"] == schools[2],
          f"重打决赛完成，新冠军：{champion['school_name']}")
    svc.confirm_debate_cleared(dr, actor="场务老周")

    # ====================================== 7. 查询产物、事件与重开续办
    banner("7. 查询区分最新通知/历史/待排；审计完整；重开数据库与独立连接续办")
    final_overview = svc.venue_schedule_overview(cup_id)
    dump_json(report_dir / "venue_schedule_overview.json", final_overview)
    dump_json(report_dir / "venue_room_status.json", svc.room_status())
    events = svc.venue_cup_events(cup_id)
    dump_json(report_dir / "venue_events.json", events)
    actions = {e["action"] for e in events}
    check({"venue_cup_enabled", "venue_slots_recorded", "venue_schedule_published",
           "venue_closure_registered", "venue_fixture_opened",
           "venue_room_cleared"} <= actions,
           "场地审计覆盖启用/录入/排场/封场/放行/清场六类事件")
    check(any(h["debate_id"] == d7 for h in final_overview["history_arrangements"]),
          "历史安排中可查旧决赛实辩预约（含其清场记录）")
    check(all(n["debate_id"] is not None or n["state"] == "notified"
              for n in final_overview["latest_notifications"]),
          "最新通知桶与历史安排桶清晰分离")
    svc.close()

    # 重开：状态全部从表恢复
    svc2 = LeagueService(str(db_path), clock=clock)
    reopened = svc2.cup_bracket(cup_id)
    check(reopened["champion"]["school_id"] == schools[2],
          "重开数据库后冠军（三中）与全部杯赛状态可重算")
    ov2 = svc2.venue_schedule_overview(cup_id)
    f7_latest = next(n for n in ov2["latest_notifications"] if n["fixture_id"] == f7)
    check(f7_latest["debate_id"] == dr and f7_latest["state"] == "cleared",
          "重开后决赛新预约的占场与清场状态完整恢复")
    check(len(svc2.venue_cup_events(cup_id)) == len(events),
          "重开后场地审计轨迹完整保留")
    # 另一条独立连接（场务/赛务）可同时读取与办理
    svc3 = LeagueService(str(db_path))
    check(svc3.venue_schedule_overview(cup_id)["cup_id"] == cup_id
          and svc3.room_status("VA-R1") is not None,
          "独立连接可打开同一库并读取当前预约/占场状态")
    svc2.close()
    svc3.close()

    print("\n" + "=" * 78)
    print(f"  场地例子跑完：{len(CHECKS)} 项断言全部通过 ✔")
    print("=" * 78)


if __name__ == "__main__":
    try:
        main()
    except LeagueError as exc:
        print(f"\n[业务错误] {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(1)
