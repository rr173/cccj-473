#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""校际辩论联赛后端 · 端到端可跑例子（Python + SQLite，仅标准库）。

一条完整时间线演示题目要求的全部能力：

  1. 预登记两队实际辩手、多评委、指定分项与配置数；
  2. 回避登记（赛前关联组 + 传递闭包）；
  3. 系统给出可落地分项分配（同项不同组、评委项数上限）；
  4. 现场改派“尚未提交的项”，已提交健康分项保持有效；
  5. 评委按指派提交一队一项整数分，同评委同项为两队都交分才算成对评分；
  6. 配额 + 成对人数齐备后主持人签章，有理数比较定胜负，签章追加存证；
  7. 不同学校分别确认本队看到的裁决；
  8. 迟到申报：同学校评委整场分失效；关联组闭包合并导致同项多评委交分的
     该组本项全部分作废，其他分项不连带；
  9. 旧签章原值与时间保留；现行状态列出作废分项与阻塞；
  10. 从其他独立组安排补评、提交补评分（不重计回避票、未回执不当零分），
      恢复后再次签章；新旧签章与学校确认均可在库中重查。

运行：
    python3 examples/run_demo.py                # 使用 demo_output/ 下的新库
    python3 examples/run_demo.py --db /tmp/x.db # 指定库文件（自动重建）
"""

import argparse
import json
import sqlite3
import sys
from pathlib import Path

# 允许直接从 examples/ 目录运行：把仓库根目录加入 sys.path
REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from debate_league import LeagueService  # noqa: E402
from debate_league.errors import LeagueError, ValidationError  # noqa: E402
from debate_league.recusal import build_closure  # noqa: E402
from debate_league.scoring import rat  # noqa: E402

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


def print_table(headers, rows):
    widths = [len(str(h)) for h in headers]
    str_rows = [[("" if c is None else str(c)) for c in row] for row in rows]
    for row in str_rows:
        for i, c in enumerate(row):
            widths[i] = max(widths[i], len(c))
    line = "  ".join(h.ljust(widths[i]) for i, h in enumerate(headers))
    print(line)
    print("  " + "  ".join("-" * widths[i] for i in range(len(headers))))
    for row in str_rows:
        print("  ".join(c.ljust(widths[i]) for i, c in enumerate(row)))


# 确定性的演示评分：整数、0..100，随评委/分项/方位变化（非随机）。
ITEM_ORDER = {"construct": 1, "cross": 2, "summary": 3}


def demo_score(judge_id: int, item_code: str, side: str) -> int:
    base = 80 + (judge_id * 7 % 12)          # 80..91
    item_adj = {"construct": 3, "cross": -2, "summary": 1}[item_code]
    side_adj = {"A": 4, "B": -1}[side]
    wiggle = (judge_id * 3 + ITEM_ORDER[item_code] * 5) % 5 - 2
    return max(0, min(100, base + item_adj + side_adj + wiggle))


def main():
    parser = argparse.ArgumentParser(description="校际辩论联赛后端可跑例子")
    parser.add_argument(
        "--db",
        default=str(REPO_ROOT / "demo_output" / "debate_league_demo.db"),
        help="SQLite 库路径（默认 demo_output/debate_league_demo.db，每次重建）",
    )
    args = parser.parse_args()

    db_path = Path(args.db)
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(db_path) + suffix)
        if p.exists():
            p.unlink()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    report_dir = db_path.parent

    # 单调递增的演示时钟：每次取时前进 1 分钟，保证各事件时间可排序、
    # 两次签章时间不同且可复现（同一脚本每次运行序列一致）。
    from datetime import datetime, timedelta, timezone

    tz8 = timezone(timedelta(hours=8))
    clock_state = {"tick": 0}
    t_start = datetime(2026, 12, 7, 8, 30, tzinfo=tz8)

    def clock():
        ts = (t_start + timedelta(minutes=clock_state["tick"])).isoformat(timespec="seconds")
        clock_state["tick"] += 1
        return ts

    svc = LeagueService(str(db_path), clock=clock)
    print(f"SQLite 后端库：{db_path}")
    print(f"SQLite 版本：{sqlite3.sqlite_version}")

    # ============================================================ 1. 预登记
    banner("1. 赛前预登记：学校 / 两队实际辩手 / 评委 / 指定分项 / 配置数")

    s_yizhong = svc.create_school("SCH01", "市第一中学")
    s_erzhong = svc.create_school("SCH02", "市第二中学")
    s_sanzhong = svc.create_school("SCH03", "市第三中学")
    s_sizhong = svc.create_school("SCH04", "市第四中学")
    s_wuzhong = svc.create_school("SCH05", "市第五中学")

    debate_id = svc.create_debate(
        "DEBATE-2026-SPRING-R1",
        "2026 校际辩论联赛 · 春季赛第一轮 · 一场实辩",
        scheduled_at="2026-12-07T09:00:00+08:00",
        quorum=3,                 # 每队每项至少 3 名独立评委
        paired_quorum=3,          # 每项至少 3 名评委同评两队
        max_items_per_judge=3,    # 同评委最多评 3 个分项
    )

    team_a = svc.add_team(debate_id, "A", s_yizhong, "一中·启明队")
    team_b = svc.add_team(debate_id, "B", s_erzhong, "二中·弘毅队")
    for name in ("林知行", "陈墨", "王溯"):
        svc.add_debater(team_a, name)
    for name in ("赵衡", "钱苒", "孙启"):
        svc.add_debater(team_b, name)

    item_construct = svc.add_item(debate_id, "construct", "开篇立论", max_score=100, sort_order=1)
    item_cross = svc.add_item(debate_id, "cross", "质询交锋", max_score=100, sort_order=2)
    item_summary = svc.add_item(debate_id, "summary", "总结陈词", max_score=100, sort_order=3)

    # 8 名评委；韩雪登记时学校字段空缺（为后面的迟到同校补报埋伏笔）
    judge_specs = [
        ("周明", s_sanzhong),
        ("吴芳", s_sizhong),
        ("郑强", s_sanzhong),
        ("冯丽", s_sizhong),
        ("陈静", s_wuzhong),
        ("褚卫", s_sanzhong),
        ("蒋勤", s_sizhong),
        ("韩雪", None),
    ]
    jid = {}
    for name, school in judge_specs:
        jid[name] = svc.add_judge(debate_id, name, school)

    print_table(
        ["队伍", "方位", "所属学校", "实际辩手（预先登记）"],
        [
            ["一中·启明队", "A", "市第一中学", "林知行 / 陈墨 / 王溯"],
            ["二中·弘毅队", "B", "市第二中学", "赵衡 / 钱苒 / 孙启"],
        ],
    )
    print_table(
        ["分项代码", "分项名称", "满分"],
        [["construct", "开篇立论", 100], ["cross", "质询交锋", 100], ["summary", "总结陈词", 100]],
    )
    print(f"配置：每队每项配额 N=3 名独立评委；成对评委 P=3；每名评委最多 M=3 项")
    check(svc.conn.execute("SELECT COUNT(*) c FROM debaters").fetchone()["c"] == 6,
          "两队共 6 名实际辩手已预先登记")
    check(len(jid) == 8, "8 名评委已登记")

    # ============================================================ 2. 回避登记
    banner("2. 回避登记（赛前）：关联组 + 传递闭包")

    svc.register_recusal(
        debate_id, ("judge", jid["周明"]), ("judge", jid["吴芳"]),
        relation="association", effective_from="pre_match",
        note="同属市辩论教练研习组，赛前申报回避", actor="联赛回避登记台",
    )
    svc.register_recusal(
        debate_id, ("judge", jid["蒋勤"]), ("judge", jid["韩雪"]),
        relation="association", effective_from="pre_match",
        note="同一高校辩论社师承关联", actor="联赛回避登记台",
    )
    groups = svc.closure_groups(debate_id)
    for g in groups:
        print("  回避关联组（闭包）：" + "、".join(g))
    def group_has(g, *names):
        return all(any(n in label for label in g) for n in names)

    check(any(group_has(g, "周明", "吴芳") for g in groups), "周明/吴芳赛前已同组")
    check(any(group_has(g, "蒋勤", "韩雪") for g in groups), "蒋勤/韩雪赛前已同组")

    # 尝试让一中的评委直接参评 —— 应被规则拒绝（本场没有一中登记评委，
    # 但可验证学校回避校验：新增一名一中评委再尝试指派）
    j_yizhong = svc.add_judge(debate_id, "柳青（一中教职工）", s_yizhong)
    try:
        svc.add_assignments(debate_id, "cross", [j_yizhong], actor="违规试探")
        check(False, "一中所属评委被指派应被拒绝")
    except ValidationError as exc:
        check("整场不得评" in str(exc), f"同校评委指派被规则拦截：{exc}")

    # ============================================================ 3. 分项指派
    banner("3. 系统生成可落地分项分配（回溯求解：同项组互异 + 容量上限）")

    result = svc.auto_assign(debate_id, actor="排程系统")
    assignments = svc.list_assignments(debate_id, active_only=True)
    rows = []
    load = {}
    group_of = svc._group_map(debate_id, list(jid.values()))
    for a in assignments:
        load[a["judge_id"]] = load.get(a["judge_id"], 0) + 1
        rows.append([a["item_code"], a["item_name"], a["judge_name"],
                     a["source"], group_of[a["judge_id"]].replace("judge:", "组#")])
    print_table(["分项", "名称", "指派评委", "来源", "闭包组"], rows)
    check(all(n <= 3 for n in load.values()), f"每名评委承担项数 ≤ 3（实际负载 {load}）")
    for code in ("construct", "cross", "summary"):
        js = [a["judge_id"] for a in assignments if a["item_code"] == code]
        roots = {group_of[j] for j in js}
        check(len(js) == 3 and len(roots) == 3,
              f"分项 {code} 恰有 3 名评委且分属 3 个独立回避组")

    # ============================================================ 4. 先评前两项
    banner("4. 双队评分（前两个分项）：评委提交一队一项整数分")

    def submit_item_scores(item_code, source="original"):
        item_assignments = [a for a in svc.list_assignments(debate_id, active_only=True)
                           if a["item_code"] == item_code]
        for a in item_assignments:
            for side in ("A", "B"):
                score = demo_score(a["judge_id"], item_code, side)
                svc.submit_score(
                    debate_id, item_code, a["judge_id"], side, score,
                    source=source, actor=a["judge_name"],
                )
                print(f"  {item_code:<9} 评委 {a['judge_name']:<4} → {side}队 "
                      f"{score} 分（{source}）")

    sub("4.1 开篇立论 / 质询交锋 全部指派评委为两队交分")
    submit_item_scores("construct")
    submit_item_scores("cross")

    st = svc.current_status(debate_id)
    for code in ("construct", "cross"):
        its = st.item_by_ref(code)
        print(f"  「{its.name}」成对评委 {its.paired_count} 人；"
              f"A 队平均 {rat(its.teams['A'].average)}，"
              f"B 队平均 {rat(its.teams['B'].average)}")

    # ============================================================ 5. 现场改派
    banner("5. 现场改派：总结陈词中一名尚未提交的评委换为备选评委")

    summary_assignments = [a for a in svc.list_assignments(debate_id, active_only=True)
                           if a["item_code"] == "summary"]
    old = summary_assignments[0]
    candidates = svc.replacement_candidates(debate_id, "summary", old["judge_id"])
    print(f"待改派席位：summary / {old['judge_name']}（该分项尚未提交任何分）")
    print_table(["候选评委", "当前已承担项数", "回避组"],
                [[c["judge_name"], c["current_items"], c["recusal_group"].replace("judge:", "组#")]
                 for c in candidates])
    check(candidates, "存在满足组互异与容量的现场替换候选")
    new = candidates[0]
    change = svc.change_assignment(
        debate_id, "summary", old["judge_id"], new["judge_id"],
        actor="现场主持·赵磊", reason="评委临时身体不适，现场替换未提交项",
    )
    check(change["new_judge"] == new["judge_name"],
          f"改派完成：{change['old_judge']} → {change['new_judge']}（旧席位标记 replaced，历史保留）")

    # 已提交的前两项健康分不受影响
    st2 = svc.current_status(debate_id)
    for code in ("construct", "cross"):
        its = st2.item_by_ref(code)
        check(its.complete, f"已提交且健康的分项 {code} 仍满足配额与成对人数")

    # 已提交过的评委不能改派其已提交项（用周明在 construct 的席位试探）
    try:
        svc.change_assignment(debate_id, "construct", "周明", "韩雪",
                             actor="违规试探")
        check(False, "已提交分项的改派应被拒绝")
    except ValidationError as exc:
        check("不能改派已提交项" in str(exc), f"已提交项改派被拒绝：{exc}")

    sub("5.1 总结陈词：改派后的 active 评委（含新评委）为两队交分")
    submit_item_scores("summary")

    # 重复提交同一有效分必须被拒绝，但历史行保留
    try:
        svc.submit_score(debate_id, "construct", "周明", "A", 99)
        check(False, "重复有效分应被拒绝")
    except Exception as exc:  # ConflictError
        check("提交有效分" in str(exc), f"重复提交被拒绝且不覆盖历史：{type(exc).__name__}")

    # ============================================================ 6. 首次签章
    banner("6. 配额与成对人数齐备 → 主持人首次签章（有理数比较，同分并列）")

    status = svc.current_status(debate_id)
    check(status.formable, "三项均两队达配额且成对评委 ≥ 3，整体比分可形成")
    print("\n  现行计算（签章前）：")
    print_table(
        ["分项", "A队平均(精确)", "A(小数)", "B队平均(精确)", "B(小数)", "成对评委"],
        [[it.code, rat(it.teams["A"].average), round(float(it.teams["A"].average), 4),
          rat(it.teams["B"].average), round(float(it.teams["B"].average), 4),
          f"{it.paired_count}/3"] for it in status.items],
    )
    print(f"  各项平均之和（有理数）：A = {rat(status.totals['A'])}，"
          f"B = {rat(status.totals['B'])}")
    print(f"  胜负判定：{status.winner_side}（A=一中·启明队，B=二中·弘毅队；"
          f"相等则并列 tie）")

    seal1 = svc.chair_sign(debate_id, "钱守正（联赛主持人）",
                           note="首轮实辩首次签章", actor="钱守正")
    print(f"\n  签章 #1 已送出：seal_id={seal1['seal_id']} 时间={seal1['sealed_at']}")
    print(f"  获胜方：{seal1['winner_side']}；摘要 sha256={seal1['content_digest'][:16]}…")
    check(seal1["winner_side"] in ("A", "B", "tie"), "签章结果含明确胜负或并列")
    check(svc.get_seal(seal1["seal_id"])["digest_verified"], "签章快照摘要可校验")

    sub("6.1 不同学校分别确认本队已看到的裁决")
    conf_a = svc.confirm_verdict(debate_id, s_yizhong, "林知行（一中领队）",
                                 seal_ref=seal1["seal_no"], note="一中已看到并确认裁决")
    conf_b = svc.confirm_verdict(debate_id, s_erzhong, "赵衡（二中领队）",
                                 seal_ref=seal1["seal_no"], note="二中已看到并确认裁决")
    check(conf_a["seen_ref"] == "seal#1" and conf_b["seen_ref"] == "seal#1",
          "一中、二中分别对签章 #1 留下本校确认记录")
    try:
        svc.confirm_verdict(debate_id, s_sanzhong, "三中观察员", seal_ref=seal1["seal_no"])
        check(False, "非参赛队学校确认应被拒绝")
    except ValidationError as exc:
        check("只能由两队所属学校" in str(exc), f"非参赛学校确认被拒绝：{exc}")

    # ============================================================ 7. 迟到回避
    banner("7. 迟到申报回避关系（明确自赛前生效）→ 级联作废")

    # 7.1 同学校：选当前有效分最多的评委作为“迟到补报隶属一中”的当事人
    top = svc.conn.execute(
        """SELECT judge_id, COUNT(*) AS c FROM scores
            WHERE debate_id=? AND status='valid'
            GROUP BY judge_id ORDER BY c DESC, judge_id LIMIT 1""",
        (debate_id,),
    ).fetchone()
    school_target_id = top["judge_id"]
    school_target_name = svc.conn.execute(
        "SELECT name FROM judges WHERE id=?", (school_target_id,)
    ).fetchone()["name"]
    target_items = [
        r["item_code"] for r in svc.conn.execute(
            """SELECT DISTINCT i.code AS item_code FROM scores s
               JOIN items i ON i.id=s.item_id
               WHERE s.debate_id=? AND s.judge_id=? AND s.status='valid'
               ORDER BY i.sort_order""",
            (debate_id, school_target_id),
        ).fetchall()
    ]
    print(f"  迟到补报：评委 {school_target_name}（登记学校并非一中）与市第一中学存在"
          f"赛前即成立的隶属/任职关系")
    print(f"  该评委当前在分项 {target_items} 持有有效分；按规则其本场全部分失效")

    eff_school = svc.register_recusal_declaration(
        debate_id,
        [(("judge", school_target_id), ("school", s_yizhong), "affiliation")],
        effective_from="pre_match",
        note="10:30 迟到提交的回避声明：该评委为一中外聘教练，关系赛前生效",
        actor="回避登记台·孙敏",
    )
    print(f"  同校处置作废分数 {eff_school['effects']['voided_count']} 条："
          f"{eff_school['effects']['voided_score_ids']}")
    check(eff_school["effects"]["voided_count"] >= 2,
          "同学校评委的这场分（多个分项/两队）全部失效，记录保留为 voided")
    voided_reasons = {
        r["void_reason"] for r in svc.conn.execute(
            "SELECT DISTINCT void_reason FROM scores WHERE debate_id=? AND status='voided'",
            (debate_id,),
        )
    }
    check("same_school_recusal" in voided_reasons, "作废原因标记为 same_school_recusal")

    # 7.2 传递闭包合并：动态选一个仍有 ≥2 名不同组评委交分的分项做碰撞
    st_after_school = svc.current_status(debate_id)
    uf_before = build_closure(svc.conn, debate_id)
    collision_anchor = None
    for its in st_after_school.items:
        valid_judges = sorted({
            e.judge_id for side in ("A", "B") for e in its.teams[side].entries
        })
        pair = None
        for x_i, a in enumerate(valid_judges):
            for b in valid_judges[x_i + 1:]:
                if uf_before.find(f"judge:{a}") != uf_before.find(f"judge:{b}"):
                    pair = (a, b)
                    break
            if pair:
                break
        if pair:
            collision_anchor = (its, pair)
            break
    check(collision_anchor is not None, "迟到同校处置后仍存在可制造闭包碰撞的分项")
    collision_item, (judge_a, judge_b) = collision_anchor
    name_a = svc.conn.execute("SELECT name FROM judges WHERE id=?", (judge_a,)).fetchone()["name"]
    name_b = svc.conn.execute("SELECT name FROM judges WHERE id=?", (judge_b,)).fetchone()["name"]
    # 第三名评委作为传递链中间节点（选一个与 a/b 不同的评委）
    all_judge_ids = [r["id"] for r in svc.conn.execute(
        "SELECT id FROM judges WHERE debate_id=? ORDER BY id", (debate_id,))]
    judge_c = next(j for j in all_judge_ids if j not in (judge_a, judge_b))
    name_c = svc.conn.execute("SELECT name FROM judges WHERE id=?", (judge_c,)).fetchone()["name"]

    print(f"\n  迟到申报第二条（含两段关系，一次并入闭包）：")
    print(f"    关系链：评委 {name_a} — 评委 {name_c} — 评委 {name_b}")
    print(f"  目标碰撞分项：{collision_item.code}「{collision_item.name}」"
          f"中 {name_a} 与 {name_b} 原属不同组且均已交分")

    eff_group = svc.register_recusal_declaration(
        debate_id,
        [
            (("judge", judge_a), ("judge", judge_c)),
            (("judge", judge_c), ("judge", judge_b)),
        ],
        effective_from="pre_match",
        note="迟到申报：三人同属一个赛前教练关联网络，按传递闭包并入同一关联组",
        actor="回避登记台·孙敏",
    )
    print("  并入后的关联组：")
    for g in svc.closure_groups(debate_id):
        print("    * " + "、".join(g))

    collisions = eff_group["effects"]["collisions"]
    targeted = [c for c in collisions if c["item_code"] == collision_item.code]
    check(targeted, f"闭包合并后分项 {collision_item.code} 检出同组多评委交分并整组作废")
    for c in collisions:
        print(f"  碰撞处置：分项 {c['item_code']} 组 {c['recusal_group'][:24]}… "
              f"评委 {c['judge_ids']} 的 {len(c['score_ids'])} 条现有分全部作废")
    check(any("recusal_group_collision" == r[0] for r in
              svc.conn.execute("SELECT DISTINCT void_reason FROM scores WHERE debate_id=?",
                               (debate_id,))),
          "碰撞作废原因标记为 recusal_group_collision")

    # 其他分项已发生的分不受连带影响：统计各分项健康状态
    st_incident = svc.current_status(debate_id)
    print("\n  处置后各分项现行状态：")
    print_table(
        ["分项", "A独立评委", "B独立评委", "成对", "作废分条数", "是否齐备"],
        [[it.code, it.teams["A"].independent_count, it.teams["B"].independent_count,
          it.paired_count, len(it.voided_scores), "是" if it.complete else "否（需补评）"]
         for it in st_incident.items],
    )
    check(not st_incident.formable, "存在作废分项时整体比分当前不可形成")
    check(len(st_incident.blockers) > 0, "现行状态列出具体阻塞项（配额/成对）")

    overview_incident = svc.verdict_overview(debate_id)
    print(f"\n  现行裁决对照最新签章：最新签章 #{overview_incident['latest_seal_no']}"
          f"（胜负={overview_incident['latest_seal_winner_side']}）；"
          f"现行可算={overview_incident['formable']}；"
          f"对照结论={overview_incident['seal_comparison']}；"
          f"需动作={overview_incident['action_required']}；"
          f"作废分项={[v['item_code'] for v in overview_incident['voided_items']]}")
    check(overview_incident["seal_comparison"] == "needs_makeup",
          "现行状态明确标注：旧签章仍可追溯，但当前需要补评才能重算胜负")

    # 旧签章保持原值与时间
    seal1_again = svc.get_seal(seal1["seal_id"])
    check(seal1_again["sealed_at"] == seal1["sealed_at"], "签章 #1 的时间保持不变")
    check(seal1_again["snapshot"]["totals_rational"] == seal1["snapshot"]["totals_rational"],
          "签章 #1 的原胜负有理数快照保持不变")
    check(seal1_again["digest_verified"], "签章 #1 摘要仍可校验（原值未被改写）")

    # 用独立连接尝试篡改签章表，数据库触发器应直接拒绝
    raw = sqlite3.connect(str(db_path))
    try:
        raw.execute("UPDATE seals SET chair_name = '被篡改的主持人' WHERE seal_no = 1")
        raw.commit()
        check(False, "签章表 UPDATE 应被触发器禁止")
    except sqlite3.DatabaseError as exc:
        check("append-only" in str(exc), f"SQLite 触发器阻止篡改签章：{type(exc).__name__}: {exc}")
    finally:
        raw.close()

    # ============================================================ 8. 补评
    banner("8. 补评：从其他独立组补齐；不重计回避票、未回执不当零分")

    before_makeup = svc.current_status(debate_id)
    affected = [it for it in before_makeup.items if not it.complete]
    print(f"  需要补评的分项：{[it.code for it in affected]}")

    final_totals_after_restore = None
    for its in affected:
        arrangement = svc.arrange_makeup(debate_id, its.code)
        print(f"\n  分项 {its.code}：需补 {arrangement['need']} 名独立评委 → "
              f"{[(s['judge_name'], s['recusal_group'].replace('judge:', '组#')) for s in arrangement['slots']]}")
        check(len(arrangement["slots"]) == arrangement["need"],
              f"分项 {its.code} 补评席位数量 = 缺口 {arrangement['need']}")

        # 安排了补评但评委尚未回执：状态仍应缺配额，且平均不把空缺当 0
        pending_status = svc.current_status(debate_id)
        pending_item = pending_status.item_by_ref(its.code)
        check(not pending_item.complete,
              f"分项 {its.code} 补评安排后、回执前仍不齐备（未回执不计零分）")

        # 取该分项被作废的原始整数分，按队顺序作为补评分数值（新评委、新提交，
        # 数值复用仅为让示例直观证明“平均可精确还原”；回避票本身绝不重计）。
        voided = svc.conn.execute(
            """SELECT team_id, score FROM scores
                WHERE item_id=? AND status='voided' ORDER BY id""",
            (its.item_id,),
        ).fetchall()
        teams_by_id = {r["id"]: r["side"] for r in svc.conn.execute(
            "SELECT id, side FROM teams WHERE debate_id=?", (debate_id,))}
        reused = {"A": [], "B": []}
        for r in voided:
            reused[teams_by_id[r["team_id"]]].append(r["score"])

        slots = arrangement["slots"]
        for idx, slot in enumerate(slots):
            for side in ("A", "B"):
                if idx < len(reused[side]):
                    score = reused[side][idx]
                else:
                    score = demo_score(slot["judge_id"], its.code, side)
                svc.submit_score(
                    debate_id, its.code, slot["judge_id"], side, score,
                    source="makeup", actor=f"补评评委·{slot['judge_name']}",
                )
                print(f"    补评 {its.code:<9} {slot['judge_name']:<4} → {side}队 {score} 分"
                      f"（makeup，独立组 {slot['recusal_group'].replace('judge:', '组#')}）")

    restored = svc.current_status(debate_id)
    check(restored.formable, "所有受影响分项补齐后，配额与成对人数重新满足")
    print("\n  补评后现行计算：")
    print_table(
        ["分项", "A平均(精确)", "B平均(精确)", "成对", "有效分含补评来源"],
        [[it.code, rat(it.teams["A"].average), rat(it.teams["B"].average),
          it.paired_count,
          ", ".join(sorted({e.source for side in ("A", "B") for e in it.teams[side].entries}))]
         for it in restored.items],
    )
    print(f"  补评后各项平均之和：A = {rat(restored.totals['A'])}，"
          f"B = {rat(restored.totals['B'])}，胜负 = {restored.winner_side}")

    # 因为补评复用了被作废分数的整数多重集，各项平均应与签章 #1 完全一致
    check(rat(restored.totals["A"]) == seal1["snapshot"]["totals_rational"]["A"],
          f"A 队总分有理数与签章 #1 一致：{rat(restored.totals['A'])}")
    check(rat(restored.totals["B"]) == seal1["snapshot"]["totals_rational"]["B"],
          f"B 队总分有理数与签章 #1 一致：{rat(restored.totals['B'])}")
    check(restored.winner_side == seal1["winner_side"],
          f"补评后仍是同一胜负（签章 #1 为 {seal1['winner_side']}，现行重算为 {restored.winner_side}）")

    # 作废票确实没有被重新计入：补评评委全部是该分项从未交过分的其他独立组，
    # 因此每分项“当前有效评委集合”与“被作废评委集合”严格不相交。
    for its in restored.items:
        valid_judge_ids = {e.judge_id for side in ("A", "B") for e in its.teams[side].entries}
        voided_judge_ids = {
            r["judge_id"] for r in svc.conn.execute(
                "SELECT DISTINCT judge_id FROM scores WHERE item_id=? AND status='voided'",
                (its.item_id,))}
        check(not (valid_judge_ids & voided_judge_ids),
              f"分项 {its.code} 的作废回避票未作为有效分重计"
              f"（有效评委 {sorted(valid_judge_ids)} 与作废评委 {sorted(voided_judge_ids)} 不相交）")

    overview_restored = svc.verdict_overview(debate_id)
    print(f"\n  补评后对照最新签章：结论={overview_restored['seal_comparison']}，"
          f"现行胜负={overview_restored['current_winner_side']}，"
          f"签章 #{overview_restored['latest_seal_no']} 胜负="
          f"{overview_restored['latest_seal_winner_side']}")
    check(overview_restored["seal_comparison"] == "same_winner",
          "补评后现行重算与签章 #1 为同一胜负，仍需签出新版本签章留存本次补评")

    # ============================================================ 9. 第二次签章 + 学校再确认
    banner("9. 补评完成 → 签章 #2（新值新时间）；旧签章 #1 继续留存追溯")

    seal2 = svc.chair_sign(debate_id, "钱守正（联赛主持人）",
                           note="迟到回避处置并补评后重新签章；原签章 #1 保留",
                           actor="钱守正")
    print(f"  签章 #2 已送出：seal_no={seal2['seal_no']} 时间={seal2['sealed_at']} "
          f"获胜方={seal2['winner_side']}")
    check(seal2["seal_no"] == 2 and seal2["sealed_at"] != seal1["sealed_at"],
          "第二次签章拥有独立序号与时间")
    check(svc.get_seal(seal2["seal_id"])["digest_verified"], "签章 #2 摘要可校验")

    conf_a2 = svc.confirm_verdict(debate_id, s_yizhong, "林知行（一中领队）",
                                  seal_ref=seal2["seal_no"], note="一中确认补评后的当前裁决")
    conf_b2 = svc.confirm_verdict(debate_id, s_erzhong, "赵衡（二中领队）",
                                  seal_ref=seal2["seal_no"], note="二中确认补评后的当前裁决")
    check(conf_a2["seen_ref"] == "seal#2" and conf_b2["seen_ref"] == "seal#2",
          "两所学校分别对签章 #2 再次留下独立确认")

    print("\n  全部签章（追加存证、可重查）：")
    print_table(
        ["序号", "签章时间", "主持人", "获胜方", "摘要前缀", "备注"],
        [[s["seal_no"], s["sealed_at"], s["chair_name"], s["winner_side"],
          s["content_digest"][:12], (s["note"] or "")[:22]] for s in svc.list_seals(debate_id)],
    )
    print("\n  学校确认记录（不同学校各自确认本队看到的裁决）：")
    print_table(
        ["学校", "确认人", "看到的签章", "确认时间", "摘要前缀"],
        [[c["school_name"], c["viewer_name"],
          f"seal#{c['seal_no']}" if c["seal_no"] else "未签章现行状态",
          c["confirmed_at"], c["seen_digest"][:12]]
         for c in svc.list_confirmations(debate_id)],
    )

    # ============================================================ 10. 可重查
    banner("10. 重开一个服务实例（如同换一台机器/一次复查）读取同一 SQLite 文件")

    svc.close()
    svc2 = LeagueService(str(db_path), clock=clock)
    re_seals = svc2.list_seals(debate_id)
    re_status = svc2.current_status(debate_id)
    re_confs = svc2.list_confirmations(debate_id)
    audit_count = svc2.conn.execute(
        "SELECT COUNT(*) c FROM audit_log WHERE debate_id=?", (debate_id,)).fetchone()["c"]
    action_counts = dict(svc2.conn.execute(
        "SELECT action, COUNT(*) c FROM audit_log WHERE debate_id=? GROUP BY action ORDER BY action",
        (debate_id,)).fetchall())
    check(len(re_seals) == 2, f"新实例可重查到 2 份签章（实际 {len(re_seals)}）")
    check(re_status.formable and re_status.winner_side == seal1["winner_side"],
          "新实例重算现行状态与签章 #2 一致（同一胜负）")
    check(len(re_confs) == 4, f"新实例可重查到 4 条学校确认（实际 {len(re_confs)}）")
    print(f"  审计事件 {audit_count} 条，动作分布：{json.dumps(action_counts, ensure_ascii=False)}")

    # 直接 SQL 复查：签章 #1 的原始总分仍在快照 JSON 中
    row = svc2.conn.execute(
        "SELECT seal_no, winner_side, snapshot_json FROM seals WHERE seal_no=1",
    ).fetchone()
    snap1 = json.loads(row["snapshot_json"])
    print(f"  SQL 复查签章 #1：winner={row['winner_side']}，"
          f"totals={snap1['totals_rational']}，signed_at={snap1['seal_meta']['signed_at']}")
    check(snap1["seal_meta"]["signed_at"] == seal1["sealed_at"],
          "SQL 直读确认旧签章时间与原值完整")

    # 导出 JSON 报告，便于人工/外部系统复查
    report_final = re_status.to_snapshot()
    (report_dir / "current_status_after_makeup.json").write_text(
        json.dumps(report_final, ensure_ascii=False, indent=2), encoding="utf-8")
    seals_export = []
    for s in re_seals:
        full = svc2.get_seal(s["id"])
        seals_export.append({
            "seal_no": full["seal_no"], "sealed_at": full["sealed_at"],
            "chair_name": full["chair_name"], "winner_side": full["winner_side"],
            "content_digest": full["content_digest"],
            "digest_verified": full["digest_verified"],
            "snapshot": full["snapshot"],
        })
    (report_dir / "seals.json").write_text(
        json.dumps(seals_export, ensure_ascii=False, indent=2), encoding="utf-8")
    (report_dir / "confirmations.json").write_text(
        json.dumps(re_confs, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(f"\n  JSON 复查报告已写入：{report_dir}")
    print("    - current_status_after_makeup.json")
    print("    - seals.json")
    print("    - confirmations.json")
    print("    - 数据库：debate_league_demo.db（含 audit_log 全量轨迹）")

    svc2.close()

    # ============================================================ 总结
    banner(f"例子跑完：{len(CHECKS)} 项断言全部通过" if all(ok for ok, _ in CHECKS)
           else "存在失败断言")
    failed = [msg for ok, msg in CHECKS if not ok]
    if failed:
        print("失败项：")
        for m in failed:
            print("  - " + m)
        sys.exit(1)
    print("  覆盖：回避登记（含迟到/传递闭包/同校整场失效）、可落地分项指派、")
    print("  现场改派、双队整数评分与成对判定、有理数胜负、签章存证与防篡改、")
    print("  学校分别确认、作废追溯、独立组补评与恢复后再签章、跨实例重查。")
    print("  下一步可运行：python3 -m unittest discover -s tests -v")


if __name__ == "__main__":
    main()
