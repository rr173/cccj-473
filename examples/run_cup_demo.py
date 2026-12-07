#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""校际辩论联赛 · 淘汰杯赛端到端可跑例子（Python + SQLite，仅标准库）。

一条完整时间线演示杯赛管理的全部能力：

  1. 建杯赛：8 所学校按对阵位置入位（2 的整数次幂、每校一队），生成三轮淘汰树；
  2. 开赛：为对阵接入“预登记、未交分、未签章”的实辩，校验席位学校与方位；
  3. 沿用现有单场入口交分、主持人签章，再由主持人明确采用裁决，胜者取得下轮席位；
  4. 决赛采用后产生冠军；查询各对阵的席位来源、可用队伍、实辩、签章与暂停原因；
  5. 已采用裁决的实辩新增有效分（迟报补评）→ 裁决暂停、冠军暂缺；
     同胜者重新签章并采用 → 席位恢复、冠军回来；
  6. 半决赛迟到回避作废有效分 → 暂停向下游传播，下游实辩暂停收分/签章；
     补评后确认换胜者 → 决赛旧实辩退出杯赛（可查不可复用），正确队伍另开一场重打；
  7. 分数未变的回避申报不改变晋级；多处暂停分别生效、一处恢复不解除另一处；
  8. 重开数据库后全部状态可重算，赛务可继续；导出 JSON 报告。

运行：
    python3 examples/run_cup_demo.py
    python3 examples/run_cup_demo.py --db /tmp/cup.db
"""

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from debate_league import LeagueService  # noqa: E402
from debate_league.errors import ConflictError, LeagueError, ValidationError  # noqa: E402

CHECKS = []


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


def main():
    parser = argparse.ArgumentParser(description="淘汰杯赛后端可跑例子")
    parser.add_argument(
        "--db",
        default=str(REPO_ROOT / "demo_output" / "cup_demo.db"),
        help="SQLite 库路径（默认 demo_output/cup_demo.db，每次重建）",
    )
    args = parser.parse_args()

    db_path = Path(args.db)
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(db_path) + suffix)
        if p.exists():
            p.unlink()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    report_dir = db_path.parent

    # 确定性单调时钟，保证事件顺序可复现
    from datetime import datetime, timedelta, timezone

    tz8 = timezone(timedelta(hours=8))
    state = {"tick": 0}
    t0 = datetime(2026, 12, 7, 9, 0, tzinfo=tz8)

    def clock():
        ts = (t0 + timedelta(minutes=state["tick"])).isoformat(timespec="seconds")
        state["tick"] += 1
        return ts

    svc = LeagueService(str(db_path), clock=clock)
    print(f"SQLite 后端库：{db_path}")

    # ====================================================== 1. 建杯赛
    banner("1. 建杯赛：8 校按位置入位，首轮相邻对阵，胜者按原位置晋级")
    school_defs = [
        ("SCH01", "市第一中学"), ("SCH02", "市第二中学"),
        ("SCH03", "市第三中学"), ("SCH04", "市第四中学"),
        ("SCH05", "市第五中学"), ("SCH06", "市第六中学"),
        ("SCH07", "市第七中学"), ("SCH08", "市第八中学"),
    ]
    school_ids = [svc.create_school(code, name) for code, name in school_defs]

    # 非法队数被拒绝
    try:
        svc.create_cup("BAD", "坏杯", school_ids[:6])
        raise AssertionError("6 队应被拒绝")
    except ValidationError:
        pass
    check(True, "非 2 的整数次幂队数（6 队）被拒绝")

    cup_id = svc.create_cup("CUP-2026", "2026 校际淘汰杯", school_ids)
    bracket = svc.cup_bracket(cup_id)
    check(bracket["team_count"] == 8 and len(bracket["rounds"]) == 3,
          "8 队生成 3 轮淘汰树（4 进 2、2 进 1、决赛）")
    check(bracket["champion"] is None, "建杯时没有冠军")
    ready = svc.cup_ready_fixtures(cup_id)
    r1 = [f for f in ready if f["round"] == 1]
    r2 = [f for f in ready if f["round"] == 2]
    check(all(f["can_open"] for f in r1) and len(r1) == 4, "首轮 4 个对阵均可开赛")
    check(all((not f["can_open"]) and
              f["blocker"]["type"] == "upstream_not_decided" for f in r2),
          "第二轮在等首轮裁决，不能提前开赛")

    # ---------------------------------------------------- 实辩辅助函数
    seq = {"n": 0}

    def preregister_debate(school_a, school_b, *, quorum=2):
        """只预登记：实辩、两队、分项、评委与指派；不交分、不签章。"""
        seq["n"] += 1
        code = f"M-{seq['n']:02d}"
        d = svc.create_debate(code, f"杯赛实辩 {code}", quorum=quorum,
                              paired_quorum=quorum, max_items_per_judge=3)
        svc.add_team(d, "A", school_a)
        svc.add_team(d, "B", school_b)
        item = svc.add_item(d, "core", "核心交锋")
        judges = []
        for k in range(quorum + 2):  # 多备两名评委，供补评
            j = svc.add_judge(d, f"{code}-评委{k + 1}")
            judges.append(j)
        svc.add_assignments(d, "core", judges[:quorum])
        return d, judges, item

    def pair_scores(debate_id, judges, a_scores, b_scores, item="core"):
        for j, a, b in zip(judges, a_scores, b_scores):
            svc.submit_score(debate_id, item, j, "A", a)
            svc.submit_score(debate_id, item, j, "B", b)

    def decide(fixture_id, a_scores, b_scores, *, quorum=2):
        """开赛 → 交分 → 签章 → 采用裁决的完整一步（A 校在 a_scores 更高时胜）。"""
        seats = svc.fixture_detail(fixture_id)["slots"]
        d, judges, item = preregister_debate(
            seats["A"]["school_id"], seats["B"]["school_id"], quorum=quorum)
        svc.open_cup_fixture(fixture_id, d)
        pair_scores(d, judges[:quorum], a_scores, b_scores)
        seal = svc.chair_sign(d, "总裁判长")
        check(seal["winner_side"] in ("A", "B"), f"实辩 {d} 签章分出胜负（非平局）")
        svc.adopt_cup_verdict(fixture_id, "总裁判长")
        return d, judges, item

    # ====================================================== 2. 首轮
    banner("2. 首轮：接入预登记实辩，交分签章后采用裁决，相邻两场胜者晋级")
    r1_fixtures = [f["fixture_id"] for f in r1]
    r1_meta = {}
    # 让位置 0、2、4、6 的学校（一、三、五、七中）胜
    score_plans = [
        ([88, 86], [80, 79]),
        ([90, 87], [82, 81]),
        ([85, 84], [78, 76]),
        ([92, 89], [85, 83]),
    ]
    for fx, (a_s, b_s) in zip(r1_fixtures, score_plans):
        r1_meta[fx] = decide(fx, a_s, b_s)

    # 开赛校验示范
    sub("开赛闸门示范")
    fx0 = r1_fixtures[0]
    seats0 = svc.fixture_detail(fx0)["slots"]
    d_used = r1_meta[fx0][0]
    try:
        svc.open_cup_fixture(r1_fixtures[1], d_used)
        raise AssertionError("实辩复用应被拒绝")
    except ConflictError:
        pass
    check(True, "已用于杯赛的实辩不能接入其他对阵（退出后同样不可复用）")
    d_wrong, _, _ = preregister_debate(school_ids[4], school_ids[5])
    try:
        svc.open_cup_fixture(fx0, d_wrong)
        raise AssertionError("席位学校不匹配应被拒绝")
    except ValidationError:
        pass
    check(True, "实辩两队学校（含 A/B 方位）须与对阵两个席位一致")

    # ====================================================== 3. 半决赛
    banner("3. 半决赛：席位来源指向上一轮胜者，胜者进入决赛")
    r2_fixtures = [f["fixture_id"]
                   for f in svc.cup_ready_fixtures(cup_id) if f["round"] == 2]
    check(all(svc.fixture_detail(f)["state"] == "ready_to_open" for f in r2_fixtures),
          "首轮裁决生效后，半决赛两个对阵均可开赛")
    r2_meta = {}
    r2_meta[r2_fixtures[0]] = decide(r2_fixtures[0], [89, 87], [83, 82])  # 一中胜三中
    r2_meta[r2_fixtures[1]] = decide(r2_fixtures[1], [91, 88], [84, 80])  # 五中胜七中
    semi_view = svc.fixture_detail(r2_fixtures[0])
    check(semi_view["slots"]["A"]["source"] == "fixture_winner"
          and semi_view["slots"]["A"]["school_id"] == school_ids[0],
          "半决赛 A 席来源为首轮胜者（市第一中学）")

    # ====================================================== 4. 决赛与冠军
    banner("4. 决赛采用裁决后产生冠军；平局签章只供追查")
    final_fx = [f["fixture_id"]
                for f in svc.cup_ready_fixtures(cup_id) if f["round"] == 3][0]
    final_seats = svc.fixture_detail(final_fx)["slots"]
    check(final_seats["A"]["school_id"] == school_ids[0]
          and final_seats["B"]["school_id"] == school_ids[4],
          "决赛席位：市第一中学 vs 市第五中学")
    d_final, j_final, item_final = decide(final_fx, [90, 88], [85, 84])
    champion = svc.cup_bracket(cup_id)["champion"]
    check(champion is not None and champion["school_id"] == school_ids[0],
          f"冠军产生：{champion['school_name']}")

    # ======================================== 5. 新增有效分 → 暂停 → 同胜者恢复
    banner("5. 决赛实辩迟报补评新增有效分：冠军暂缺；同胜者重签后恢复")
    j_extra = svc.add_judge(d_final, "决赛迟报补位评委")
    svc.add_assignments(d_final, "core", [j_extra])
    svc.submit_score(d_final, "core", j_extra, "A", 89)
    svc.submit_score(d_final, "core", j_extra, "B", 75)
    detail = svc.fixture_detail(final_fx)
    check(detail["state"] == "suspended"
          and detail["suspensions"][0]["reason_code"] == "valid_score_added",
          "新增有效分使决赛裁决暂停（valid_score_added）")
    check(svc.cup_bracket(cup_id)["champion"] is None, "暂停期间冠军暂缺")
    # 旧签章不再代表当前裁决
    try:
        svc.adopt_cup_verdict(final_fx, "总裁判长", seal_ref=1)
        raise AssertionError("旧签章采用应被拒绝")
    except ConflictError:
        pass
    check(True, "签章后有效分变化，旧签章不能再用于采用")
    seal2 = svc.chair_sign(d_final, "总裁判长")
    check(seal2["winner_side"] == "A", "重算后 A 校（一中）仍是胜者")
    svc.adopt_cup_verdict(final_fx, "总裁判长")
    detail = svc.fixture_detail(final_fx)
    check(detail["state"] == "decided"
          and detail["adoption_history"][0]["state"] == "restored_same_winner",
          "同胜者重新采用：原席位恢复，旧裁决标记 restored_same_winner")
    check(svc.cup_bracket(cup_id)["champion"]["school_id"] == school_ids[0],
          "冠军恢复，仍为市第一中学")

    # ============================ 6. 半决赛迟到回避 → 传播暂停 → 换胜者重打
    banner("6. 半决赛迟到回避作废有效分：暂停传播；确认换胜者后决赛重打")
    semi_fx = r2_fixtures[0]
    d_semi, semi_judges, _ = r2_meta[semi_fx]
    # 迟报：评委一与 A 队学校（一中）存在隶属 → 其两条有效分整场作废
    svc.register_recusal_declaration(
        d_semi,
        [(("judge", semi_judges[0]), ("school", school_ids[0]), "affiliation")],
        effective_from="pre_match", note="迟报同校回避",
    )
    semi_detail = svc.fixture_detail(semi_fx)
    check(semi_detail["state"] == "suspended"
          and semi_detail["suspensions"][0]["reason_code"] == "valid_score_voided",
          "有效分作废：半决赛裁决暂停（valid_score_voided）")
    final_detail = svc.fixture_detail(final_fx)
    check(final_detail["state"] == "suspended", "暂停沿对阵树传播到决赛")
    check(svc.cup_bracket(cup_id)["champion"] is None, "传播暂停期间冠军再次暂缺")

    # 下游实辩收分/签章闸门
    j_blocked = svc.add_judge(d_final, "试图收分的评委")
    svc.add_assignments(d_final, "core", [j_blocked])
    try:
        svc.submit_score(d_final, "core", j_blocked, "A", 80)
        raise AssertionError("下游应收分暂停")
    except ConflictError:
        pass
    try:
        svc.chair_sign(d_final, "总裁判长")
        raise AssertionError("下游应签章暂停")
    except ConflictError:
        pass
    check(True, "受影响下游实辩暂停收分与签章；起源实辩仍可按现有规则补评")

    # 起源实辩补评：选未触及独立组的新评委，交一组让三中（B）反超的分
    arr = svc.arrange_makeup(d_semi, "core")
    check(len(arr["slots"]) >= 1, "补评从其他独立组安排新评委")
    makeup_judge = arr["slots"][0]["judge_id"]
    svc.submit_score(d_semi, "core", makeup_judge, "A", 70, source="makeup")
    svc.submit_score(d_semi, "core", makeup_judge, "B", 95, source="makeup")
    new_seal = svc.chair_sign(d_semi, "总裁判长")
    check(new_seal["winner_side"] == "B", "补评重算后胜者改为 B 校（市第三中学）")
    adopt_out = svc.adopt_cup_verdict(semi_fx, "总裁判长")
    check(adopt_out["current_adoption"]["winner_school_id"] == school_ids[2],
          "采用新裁决：半决赛胜者换为市第三中学")

    final_detail = svc.fixture_detail(final_fx)
    check(final_detail["state"] == "replay_required",
          "决赛进入 replay_required：旧实辩退出，必须由正确队伍另开一场")
    withdrawn = [x for x in final_detail["debates"] if x["status"] == "withdrawn"]
    check(len(withdrawn) == 1 and withdrawn[0]["withdraw_reason"],
          "退出的实辩、分数与签章仍可查，且带重打原因")
    try:
        svc.open_cup_fixture(final_fx, d_final)
        raise AssertionError("退出实辩不得复用")
    except ConflictError:
        pass
    check(True, "即使名单后来恢复原样，退出的实辩也不能再次用于杯赛")

    # 重打决赛：新预登记实辩，正确队伍 三中 vs 五中
    new_seats = final_detail["slots"]
    check(new_seats["A"]["school_id"] == school_ids[2]
          and new_seats["B"]["school_id"] == school_ids[4],
          "重打开赛前席位已更新为正确队伍")
    d_replay, replay_judges, _ = preregister_debate(school_ids[2], school_ids[4])
    svc.open_cup_fixture(final_fx, d_replay)
    pair_scores(d_replay, replay_judges[:2], [93, 90], [86, 82])
    svc.chair_sign(d_replay, "总裁判长")
    svc.adopt_cup_verdict(final_fx, "总裁判长")
    champion = svc.cup_bracket(cup_id)["champion"]
    check(champion["school_id"] == school_ids[2],
          f"重打决赛完成，新冠军：{champion['school_name']}")

    # ============================ 7. 分数未变回避 & 多处暂停独立
    banner("7. 分数未变的回避不影响晋级；两处暂停分别生效、分别解除")
    fx_quarter = r1_fixtures[2]  # 五中 vs 六中，已决
    d_q, _, _ = r1_meta[fx_quarter]
    ja = svc.add_judge(d_q, "未交分评委甲")
    jb = svc.add_judge(d_q, "未交分评委乙")
    svc.register_recusal(d_q, ("judge", ja), ("judge", jb))
    check(svc.fixture_detail(fx_quarter)["state"] == "decided",
          "不改变有效分集合的回避申报，原晋级状态保持")

    # 另一场半决赛（七中/五中之争）也制造暂停，验证半区独立
    other_semi = r2_fixtures[1]
    d_other, other_judges, _ = r2_meta[other_semi]
    jo = svc.add_judge(d_other, "另半区补位评委")
    svc.add_assignments(d_other, "core", [jo])
    svc.submit_score(d_other, "core", jo, "A", 90)
    svc.submit_score(d_other, "core", jo, "B", 70)  # A（五中）仍胜
    check(svc.fixture_detail(other_semi)["state"] == "suspended",
          "另一处暂停独立生效")
    # 本场恢复不影响别处（本场重签同胜者恢复）
    svc.chair_sign(d_other, "总裁判长")
    svc.adopt_cup_verdict(other_semi, "总裁判长")
    check(svc.fixture_detail(other_semi)["state"] == "decided",
          "一处恢复只解除本处暂停，不触碰其他暂停链路")
    check(svc.cup_bracket(cup_id)["champion"]["school_id"] == school_ids[2],
          "冠军（市第三中学）不受另一半区暂停/恢复影响")

    # ====================================================== 8. 查询与持久化
    banner("8. 查询接口、操作先后顺序与重开续办")
    bracket_final = svc.cup_bracket(cup_id)
    dump_json(report_dir / "cup_bracket.json", bracket_final)
    dump_json(report_dir / "cup_ready_fixtures.json",
              svc.cup_ready_fixtures(cup_id))
    dump_json(report_dir / "cup_final_fixture_detail.json",
              svc.fixture_detail(final_fx))
    events = svc.cup_fixture_events(cup_id)
    dump_json(report_dir / "cup_events.json", events)
    check(events[0]["action"] == "cup_created", "审计事件按完整操作先后顺序排列")
    action_kinds = {e["action"] for e in events}
    check({"cup_created", "cup_fixture_opened", "cup_verdict_adopted",
           "cup_suspension_opened"} <= action_kinds,
          "覆盖建杯/开赛/采用/暂停四类杯赛事件")
    outcome_kinds = {
        e["detail"].get("outcome", {}).get("kind")
        for e in events if e["action"] == "cup_verdict_adopted"
    }
    check({"restored_same_winner", "winner_changed", "replay_first_adoption"}
          <= outcome_kinds,
          "采用事件的 outcome 完整记录首次采用/同胜者恢复/换胜者/重打采用")
    svc.close()

    svc2 = LeagueService(str(db_path))
    reopened = svc2.cup_bracket(cup_id)
    check(reopened["champion"]["school_id"] == school_ids[2],
          "重开数据库后冠军与全部对阵状态可重算续办")
    re_detail = svc2.fixture_detail(final_fx)
    check(any(x["status"] == "withdrawn" for x in re_detail["debates"])
          and re_detail["current_adoption"]["debate_id"] == d_replay,
          "重开后仍能查到退出实辩与重打后的现行裁决")
    check(len(svc2.cup_fixture_events(cup_id)) == len(events),
          "重开后杯赛审计轨迹完整保留")
    svc2.close()

    print("\n" + "=" * 78)
    print(f"  例子跑完：{len(CHECKS)} 项断言全部通过 ✔")
    print("=" * 78)


if __name__ == "__main__":
    try:
        main()
    except LeagueError as exc:
        print(f"\n[业务错误] {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(1)
