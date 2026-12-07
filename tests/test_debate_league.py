#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""debate_league 后端测试（标准库 unittest，无需 pytest）。

运行：
    python3 -m unittest discover -s tests -v
或：
    python3 tests/test_debate_league.py
"""

import sqlite3
import subprocess
import sys
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from debate_league import LeagueService  # noqa: E402
from debate_league.errors import (  # noqa: E402
    AssignmentImpossible,
    ConflictError,
    SigningBlocked,
    ValidationError,
)
from debate_league.scoring import winner_of  # noqa: E402


class Fixture:
    """构造一场可复用的小比赛：2 校 2 队、3 分项、若干评委。"""

    def __init__(self, svc: LeagueService, quorum=2, paired=None, max_items=5,
                 code="D-TEST"):
        self.svc = svc
        paired_quorum = quorum if paired is None else paired
        self.s1 = svc.create_school(f"{code}-S1", "甲校")
        self.s2 = svc.create_school(f"{code}-S2", "乙校")
        self.s3 = svc.create_school(f"{code}-S3", "丙校")
        self.s4 = svc.create_school(f"{code}-S4", "丁校")
        self.d = svc.create_debate(
            code, "测试赛", quorum=quorum,
            paired_quorum=paired_quorum, max_items_per_judge=max_items,
        )
        self.ta = svc.add_team(self.d, "A", self.s1, "甲校队")
        self.tb = svc.add_team(self.d, "B", self.s2, "乙校队")
        for n in ("甲辩一", "甲辩二"):
            svc.add_debater(self.ta, n)
        for n in ("乙辩一", "乙辩二"):
            svc.add_debater(self.tb, n)
        self.i1 = svc.add_item(self.d, "i1", "分项一", sort_order=1)
        self.i2 = svc.add_item(self.d, "i2", "分项二", sort_order=2)
        self.i3 = svc.add_item(self.d, "i3", "分项三", sort_order=3)
        self.j = {}

    def judge(self, name, school=None):
        self.j[name] = self.svc.add_judge(self.d, name, self.s3 if school is None else school)
        return self.j[name]

    def score_all(self, item_code, judges, values=None):
        """让给定评委为两队各交一份分。

        values: {"A": [int,...], "B": [int,...]}，顺序与 judges 对齐；
        缺省使用确定性基线分。
        """
        for idx, jname in enumerate(judges):
            jid = self.j[jname] if isinstance(jname, str) else jname
            for side in ("A", "B"):
                if values is None:
                    score = 80 + idx * 3 + (0 if side == "A" else -2)
                else:
                    score = values[side][idx]
                self.svc.submit_score(self.d, item_code, jid, side, score)

    def sign_ok(self, chair="主持人"):
        return self.svc.chair_sign(self.d, chair)

    def submit_all_active(self, score_fn=None):
        """为当前所有 active 指派的两队提交分数（测试便捷方法）。"""
        for a in self.svc.list_assignments(self.d, active_only=True):
            for side in ("A", "B"):
                score = score_fn(a, side) if score_fn else 80 + a["judge_id"] + (0 if side == "A" else -2)
                self.svc.submit_score(self.d, a["item_code"], a["judge_id"], side, score)


class RationalWinnerTests(unittest.TestCase):
    def test_exact_tie_by_rational_sums(self):
        svc = LeagueService(":memory:")
        fx = Fixture(svc, quorum=1, paired=1)
        fx.judge("j1")
        svc.add_assignments(fx.d, "i1", ["j1"])
        svc.add_assignments(fx.d, "i2", ["j1"])
        # i3 不指派、不交分；签章闸门要求三项齐备，因此这里直接核验前两项
        # 构成的“各项平均之和”在 i1+i2 上精确相等。
        svc.submit_score(fx.d, "i1", "j1", "A", 100)
        svc.submit_score(fx.d, "i1", "j1", "B", 99)
        svc.submit_score(fx.d, "i2", "j1", "A", 0)
        svc.submit_score(fx.d, "i2", "j1", "B", 1)
        st = svc.current_status(fx.d)
        self.assertEqual(st.items[0].teams["A"].average, Fraction(100))
        self.assertEqual(st.items[0].teams["B"].average, Fraction(99))
        self.assertEqual(st.items[1].teams["A"].average, Fraction(0))
        self.assertEqual(st.items[1].teams["B"].average, Fraction(1))
        sum_a = sum((it.teams["A"].average for it in st.items[:2]), Fraction(0))
        sum_b = sum((it.teams["B"].average for it in st.items[:2]), Fraction(0))
        self.assertEqual(sum_a, Fraction(100))
        self.assertEqual(sum_b, Fraction(100))
        self.assertEqual(winner_of({"A": sum_a, "B": sum_b}), "tie")
        svc.close()

    def test_fractional_margin_compared_exactly(self):
        self.assertEqual(winner_of({"A": Fraction(257, 3), "B": Fraction(256, 3)}), "A")
        self.assertEqual(winner_of({"A": Fraction(1, 2), "B": Fraction(2, 4)}), "tie")
        self.assertEqual(winner_of({"A": Fraction(1, 3), "B": Fraction(2, 3)}), "B")

    def test_seal_records_rational_winner_with_full_quorum(self):
        svc = LeagueService(":memory:")
        fx = Fixture(svc, quorum=1, paired=1, max_items=3)
        fx.judge("j1")
        for code, a_score, b_score in (("i1", 100, 99), ("i2", 0, 1), ("i3", 50, 50)):
            svc.add_assignments(fx.d, code, ["j1"])
            svc.submit_score(fx.d, code, "j1", "A", a_score)
            svc.submit_score(fx.d, code, "j1", "B", b_score)
        seal = fx.sign_ok()
        # A: 100+0+50=150；B: 99+1+50=150 → 并列
        self.assertEqual(seal["winner_side"], "tie")
        self.assertEqual(seal["snapshot"]["totals_rational"], {"A": "150", "B": "150"})
        self.assertTrue(svc.get_seal(seal["seal_id"])["digest_verified"])
        svc.close()


class AssignmentSolverTests(unittest.TestCase):
    def test_auto_assign_respects_groups_and_capacity(self):
        svc = LeagueService(":memory:")
        fx = Fixture(svc, quorum=3, paired=3, max_items=2)
        for n in ("j1", "j2", "j3", "j4", "j5", "j6", "j7", "j8"):
            fx.judge(n)
        svc.register_recusal(fx.d, ("judge", fx.j["j1"]), ("judge", fx.j["j2"]))
        svc.register_recusal(fx.d, ("judge", fx.j["j7"]), ("judge", fx.j["j8"]))
        res = svc.auto_assign(fx.d)
        table = svc.list_assignments(fx.d, active_only=True)
        group_of = svc._group_map(fx.d, list(fx.j.values()))
        load = {}
        by_item = {}
        for a in table:
            load[a["judge_id"]] = load.get(a["judge_id"], 0) + 1
            by_item.setdefault(a["item_code"], []).append(a["judge_id"])
        self.assertTrue(all(n <= 2 for n in load.values()))
        for code, jids in by_item.items():
            self.assertEqual(len(jids), 3)
            self.assertEqual(len({group_of[j] for j in jids}), 3)
        self.assertEqual(set(res["plan"].keys()), {fx.i1, fx.i2, fx.i3})
        svc.close()

    def test_impossible_when_too_few_independent_groups(self):
        svc = LeagueService(":memory:")
        fx = Fixture(svc, quorum=3, paired=3)
        for n in ("a", "b", "c"):
            fx.judge(n)
        svc.register_recusal(fx.d, ("judge", fx.j["a"]), ("judge", fx.j["b"]))
        svc.register_recusal(fx.d, ("judge", fx.j["b"]), ("judge", fx.j["c"]))  # 传递闭包
        with self.assertRaises(AssignmentImpossible):
            svc.auto_assign(fx.d)
        svc.close()

    def test_impossible_when_capacity_short(self):
        svc = LeagueService(":memory:")
        s1 = svc.create_school("S1", "甲")
        s2 = svc.create_school("S2", "乙")
        s3 = svc.create_school("S3", "丙")
        s4 = svc.create_school("S4", "丁")
        d = svc.create_debate("D2", "容量赛", quorum=2, paired_quorum=2,
                              max_items_per_judge=1)
        svc.add_team(d, "A", s1)
        svc.add_team(d, "B", s2)
        svc.add_item(d, "i1", "一")
        svc.add_item(d, "i2", "二")
        svc.add_judge(d, "a", s3)
        svc.add_judge(d, "b", s4)
        with self.assertRaises(AssignmentImpossible):
            svc.auto_assign(d)
        svc.close()

    def test_team_school_judge_excluded_from_assignment(self):
        svc = LeagueService(":memory:")
        fx = Fixture(svc, quorum=2, paired=2)
        fx.judge("own", fx.s1)   # 属 A 队学校 → 整场禁评
        fx.judge("out1")
        fx.judge("out2")
        fx.judge("out3", fx.s4)
        res = svc.auto_assign(fx.d)
        assigned = {j for js in res["plan"].values() for j in js}
        self.assertNotIn(fx.j["own"], assigned)
        svc.close()

    def test_explicit_assignment_rejects_group_mate_in_same_item(self):
        svc = LeagueService(":memory:")
        fx = Fixture(svc, quorum=2)
        fx.judge("a")
        fx.judge("b")
        fx.judge("c")
        svc.register_recusal(fx.d, ("judge", fx.j["a"]), ("judge", fx.j["b"]))
        svc.add_assignments(fx.d, "i1", ["a", "c"])
        with self.assertRaises(ValidationError):
            svc.add_assignments(fx.d, "i1", ["b"])  # 与 a 同组且同项
        svc.close()


class RecusalCascadeTests(unittest.TestCase):
    def test_single_late_edge_collision_is_item_scoped(self):
        """迟到边让 i3 同项的两名原独立评委闭包同组 → 仅 i3 整组作废。"""
        svc = LeagueService(":memory:")
        fx = Fixture(svc, quorum=2, paired=2)
        for n in ("j1", "j2", "j3", "j4"):
            fx.judge(n)
        svc.register_recusal(fx.d, ("judge", fx.j["j1"]), ("judge", fx.j["j2"]))  # 赛前组
        svc.add_assignments(fx.d, "i1", ["j1", "j3"])
        svc.add_assignments(fx.d, "i2", ["j2", "j3"])
        svc.add_assignments(fx.d, "i3", ["j1", "j4"])
        fx.score_all("i1", ["j1", "j3"], values={"A": [80, 90], "B": [78, 88]})
        fx.score_all("i2", ["j2", "j3"], values={"A": [82, 91], "B": [80, 89]})
        fx.score_all("i3", ["j1", "j4"], values={"A": [84, 92], "B": [82, 90]})

        eff = svc.register_recusal(
            fx.d, ("judge", fx.j["j1"]), ("judge", fx.j["j4"]),
            effective_from="pre_match", note="迟到申报",
        )
        self.assertEqual({c["item_code"] for c in eff["effects"]["collisions"]}, {"i3"})

        st = svc.current_status(fx.d)
        i1, i2, i3 = st.items
        self.assertEqual(len(i3.voided_scores), 4)
        self.assertFalse(i3.complete)
        self.assertEqual(i3.teams["A"].entries, [])
        # 其他分项已发生的分不受连带影响
        self.assertTrue(i1.complete)
        self.assertTrue(i2.complete)
        self.assertEqual(i1.teams["A"].average, Fraction(85))
        self.assertEqual(i2.teams["A"].average, Fraction(Fraction(173, 2)))  # (82+91)/2
        # 历史行全部保留
        self.assertEqual(svc.conn.execute(
            "SELECT COUNT(*) c FROM scores WHERE debate_id=?", (fx.d,)).fetchone()["c"], 12)
        self.assertEqual(svc.conn.execute(
            "SELECT COUNT(*) c FROM scores WHERE status='voided'").fetchone()["c"], 4)
        svc.close()

    def test_transitive_chain_merges_group_without_direct_edge(self):
        """a—c—b 两段迟到边一次性申报：a、b 无直接边，闭包后在 i1 碰撞。"""
        svc = LeagueService(":memory:")
        fx = Fixture(svc, quorum=2, paired=2)
        for n in ("a", "b", "c", "d"):
            fx.judge(n)
        # i1：端点 a、b 同项交分；i2/i3 中 a、b 分别与外部 d 同项
        svc.add_assignments(fx.d, "i1", ["a", "b"])
        svc.add_assignments(fx.d, "i2", ["a", "d"])
        svc.add_assignments(fx.d, "i3", ["b", "d"])
        fx.score_all("i1", ["a", "b"], values={"A": [88, 86], "B": [85, 84]})
        fx.score_all("i2", ["a", "d"], values={"A": [90, 70], "B": [88, 68]})
        fx.score_all("i3", ["b", "d"], values={"A": [86, 72], "B": [84, 70]})
        # c 是传递中间节点，本场没有任何指派/交分
        eff = svc.register_recusal_declaration(
            fx.d,
            [
                (("judge", fx.j["a"]), ("judge", fx.j["c"])),
                (("judge", fx.j["c"]), ("judge", fx.j["b"])),
            ],
            effective_from="pre_match",
            note="迟到：按传递闭包并入",
        )
        codes = {c["item_code"] for c in eff["effects"]["collisions"]}
        self.assertEqual(codes, {"i1"})
        st = svc.current_status(fx.d)
        i1, i2, i3 = st.items
        self.assertEqual(len(i1.voided_scores), 4)
        self.assertTrue(i2.complete)   # a 虽是大组一员，但 i2 同项无第二名同组评委
        self.assertTrue(i3.complete)
        self.assertEqual(i2.teams["A"].average, Fraction(80))
        self.assertEqual(i3.teams["A"].average, Fraction(79))
        svc.close()

    def test_late_same_school_voids_all_scores_of_judge(self):
        svc = LeagueService(":memory:")
        fx = Fixture(svc, quorum=2, paired=2)
        for n in ("j1", "j3", "j6"):
            fx.judge(n)
        svc.add_assignments(fx.d, "i1", ["j1", "j3"])
        svc.add_assignments(fx.d, "i2", ["j1", "j3"])
        svc.add_assignments(fx.d, "i3", ["j1", "j3"])
        fx.submit_all_active()
        # j6 在 i1 额外交分；登记学校为丙校，迟到补报隶属 A 队甲校
        svc.add_assignments(fx.d, "i1", ["j6"])
        svc.submit_score(fx.d, "i1", "j6", "A", 77)
        svc.submit_score(fx.d, "i1", "j6", "B", 75)
        eff = svc.register_recusal_declaration(
            fx.d, [(("judge", fx.j["j6"]), ("school", fx.s1), "affiliation")],
            effective_from="pre_match", note="迟到同校补报",
        )
        j6_rows = [r["id"] for r in svc.conn.execute(
            "SELECT id FROM scores WHERE judge_id=? ORDER BY id", (fx.j["j6"],))]
        self.assertEqual(set(eff["effects"]["voided_score_ids"]), set(j6_rows))
        reasons = {r["void_reason"] for r in svc.conn.execute(
            "SELECT DISTINCT void_reason FROM scores WHERE judge_id=?", (fx.j["j6"],))}
        self.assertEqual(reasons, {"same_school_recusal"})
        st = svc.current_status(fx.d)
        self.assertEqual(st.items[0].teams["A"].independent_count, 2)  # j1,j3 仍有效
        svc.close()

    def test_pre_match_links_before_scoring_cause_no_void(self):
        svc = LeagueService(":memory:")
        fx = Fixture(svc, quorum=2)
        fx.judge("a")
        fx.judge("b")
        fx.judge("c")
        svc.register_recusal(fx.d, ("judge", fx.j["a"]), ("judge", fx.j["b"]))
        svc.auto_assign(fx.d)
        self.assertEqual(svc._apply_recusal_effects(fx.d)["voided_count"], 0)
        svc.close()


class SigningTests(unittest.TestCase):
    def test_sign_blocked_until_quorum_and_paired_met(self):
        svc = LeagueService(":memory:")
        fx = Fixture(svc, quorum=3, paired=3)
        for n in ("a", "b", "c", "d"):
            fx.judge(n)
        svc.auto_assign(fx.d)
        # 只为前两个分项的“实际指派评委”交双队分；第三个分项完全无分
        for a in svc.list_assignments(fx.d, active_only=True):
            if a["item_code"] not in ("i1", "i2"):
                continue
            svc.submit_score(fx.d, a["item_code"], a["judge_id"], "A", 85)
            svc.submit_score(fx.d, a["item_code"], a["judge_id"], "B", 83)
        with self.assertRaises(SigningBlocked) as cm:
            fx.sign_ok()
        self.assertTrue(cm.exception.blockers)
        self.assertEqual(svc.list_seals(fx.d), [])
        svc.close()

    def test_paired_requires_both_teams(self):
        svc = LeagueService(":memory:")
        fx = Fixture(svc, quorum=2, paired=2)
        fx.judge("a")
        fx.judge("b")
        for code in ("i1", "i2", "i3"):
            svc.add_assignments(fx.d, code, ["a", "b"])
        # 两名评委都只给 A 队交分：配额 A 满足但 B 为 0、成对为 0
        for code in ("i1", "i2", "i3"):
            svc.submit_score(fx.d, code, "a", "A", 80)
            svc.submit_score(fx.d, code, "b", "A", 82)
        st = svc.current_status(fx.d)
        self.assertEqual(st.items[0].paired_count, 0)
        self.assertFalse(st.formable)
        with self.assertRaises(SigningBlocked):
            fx.sign_ok()
        svc.close()

    def test_seal_append_only_and_snapshot_preserved_after_void_and_makeup(self):
        svc = LeagueService(":memory:")
        fx = Fixture(svc, quorum=2, paired=2)
        for n in ("a", "b", "c", "d"):
            fx.judge(n)
        svc.auto_assign(fx.d)
        fx.submit_all_active(lambda a, side: 80 + a["judge_id"] + (0 if side == "A" else -2))
        seal1 = fx.sign_ok("首席主持人")
        self.assertTrue(svc.get_seal(seal1["seal_id"])["digest_verified"])

        with self.assertRaises(sqlite3.DatabaseError):
            svc.conn.execute("UPDATE seals SET chair_name='hack' WHERE seal_no=1")
        with self.assertRaises(sqlite3.DatabaseError):
            svc.conn.execute("DELETE FROM seals WHERE seal_no=1")
        svc.conn.rollback()

        st = svc.current_status(fx.d)
        jids = [e.judge_id for e in st.items[0].teams["A"].entries]
        self.assertGreaterEqual(len(jids), 2)
        svc.register_recusal(fx.d, ("judge", jids[0]), ("judge", jids[1]))

        old = svc.get_seal(seal1["seal_id"])
        self.assertEqual(old["chair_name"], "首席主持人")
        self.assertTrue(old["digest_verified"])
        self.assertEqual(old["sealed_at"], seal1["sealed_at"])
        overview = svc.verdict_overview(fx.d)
        self.assertEqual(overview["seal_comparison"], "needs_makeup")
        self.assertFalse(svc.current_status(fx.d).formable)

        # 对所有未齐备分项安排补评并提交（新评委、双队、整数分）
        for it in svc.current_status(fx.d).items:
            if not it.complete:
                arr = svc.arrange_makeup(fx.d, it.code)
                self.assertEqual(len(arr["slots"]), arr["need"])
                for slot in arr["slots"]:
                    svc.submit_score(fx.d, it.code, slot["judge_id"], "A", 85,
                                     source="makeup")
                    svc.submit_score(fx.d, it.code, slot["judge_id"], "B", 84,
                                     source="makeup")
        self.assertTrue(svc.current_status(fx.d).formable)
        seal2 = fx.sign_ok("首席主持人")
        self.assertEqual(seal2["seal_no"], 2)
        self.assertEqual(len(svc.list_seals(fx.d)), 2)
        # 旧签章仍可校验且内容不变
        self.assertTrue(svc.get_seal(seal1["seal_id"])["digest_verified"])
        svc.close()

    def test_verdict_overview_reports_same_winner_after_restoration(self):
        svc = LeagueService(":memory:")
        fx = Fixture(svc, quorum=1, paired=1)
        fx.judge("j")
        for code, sa, sb in (("i1", 90, 80), ("i2", 80, 80), ("i3", 70, 90)):
            svc.add_assignments(fx.d, code, ["j"])
            svc.submit_score(fx.d, code, "j", "A", sa)
            svc.submit_score(fx.d, code, "j", "B", sb)
        seal = fx.sign_ok()
        # 总分 A=240 B=250 → B 胜
        self.assertEqual(seal["winner_side"], "B")
        ov = svc.verdict_overview(fx.d)
        self.assertEqual(ov["seal_comparison"], "same_winner")
        svc.close()


class AssignmentChangeTests(unittest.TestCase):
    def test_change_only_unsubmitted_slot(self):
        svc = LeagueService(":memory:")
        fx = Fixture(svc, quorum=2, paired=2)
        for n in ("old", "new", "keep", "other"):
            fx.judge(n)
        svc.add_assignments(fx.d, "i1", ["old", "keep"])
        svc.add_assignments(fx.d, "i2", ["old", "other"])
        # i1 只有 keep 交分；old 在 i1 未回执
        svc.submit_score(fx.d, "i1", "keep", "A", 90)
        svc.submit_score(fx.d, "i1", "keep", "B", 88)
        fx.score_all("i2", ["old", "other"])  # i2 全员已交

        with self.assertRaises(ValidationError):
            svc.change_assignment(fx.d, "i2", "old", "new")  # 已提交项
        out = svc.change_assignment(fx.d, "i1", "old", "new", reason="临场调整")
        self.assertEqual(out["new_judge"], "new")
        active = {(a["item_code"], a["judge_name"])
                  for a in svc.list_assignments(fx.d, active_only=True)}
        self.assertIn(("i1", "new"), active)
        self.assertNotIn(("i1", "old"), active)
        i2 = svc.current_status(fx.d).item_by_ref("i2")
        self.assertTrue(i2.complete)
        self.assertEqual(len(i2.teams["A"].entries), 2)  # old 的健康分仍在
        svc.close()

    def test_change_rejects_same_group_conflict(self):
        svc = LeagueService(":memory:")
        fx = Fixture(svc, quorum=2)
        fx.judge("old")
        fx.judge("mate")
        fx.judge("keep")
        fx.judge("outsider")
        svc.register_recusal(fx.d, ("judge", fx.j["keep"]), ("judge", fx.j["mate"]))
        svc.add_assignments(fx.d, "i1", ["old", "keep"])
        with self.assertRaises(ValidationError):
            svc.change_assignment(fx.d, "i1", "old", "mate")
        out = svc.change_assignment(fx.d, "i1", "old", "outsider")
        self.assertEqual(out["new_judge"], "outsider")
        svc.close()


class ConfirmationTests(unittest.TestCase):
    def test_only_team_schools_confirm_and_records_separately(self):
        svc = LeagueService(":memory:")
        fx = Fixture(svc, quorum=1, paired=1)
        fx.judge("j")
        for code in ("i1", "i2", "i3"):
            svc.add_assignments(fx.d, code, ["j"])
            svc.submit_score(fx.d, code, "j", "A", 80)
            svc.submit_score(fx.d, code, "j", "B", 70)
        seal = fx.sign_ok()
        c1 = svc.confirm_verdict(fx.d, fx.s1, "甲校领队", seal_ref=seal["seal_no"])
        c2 = svc.confirm_verdict(fx.d, fx.s2, "乙校领队", seal_ref=seal["seal_no"])
        self.assertFalse(c1["already_confirmed"])
        self.assertFalse(c2["already_confirmed"])
        c1_again = svc.confirm_verdict(fx.d, fx.s1, "甲校领队", seal_ref=seal["seal_no"])
        self.assertTrue(c1_again["already_confirmed"])
        with self.assertRaises(ValidationError):
            svc.confirm_verdict(fx.d, fx.s3, "丙校观察员", seal_ref=seal["seal_no"])
        self.assertEqual(len(svc.list_confirmations(fx.d)), 2)
        svc.close()

    def test_seal_no_is_scoped_per_debate_in_one_database(self):
        svc = LeagueService(":memory:")
        fx1 = Fixture(svc, quorum=1, paired=1, code="D1")
        fx1.judge("j1")
        for code in ("i1", "i2", "i3"):
            svc.add_assignments(fx1.d, code, ["j1"])
            svc.submit_score(fx1.d, code, "j1", "A", 80)
            svc.submit_score(fx1.d, code, "j1", "B", 70)
        seal1 = fx1.sign_ok()

        fx2 = Fixture(svc, quorum=1, paired=1, code="D2")
        fx2.judge("j2")
        for code in ("i1", "i2", "i3"):
            svc.add_assignments(fx2.d, code, ["j2"])
            svc.submit_score(fx2.d, code, "j2", "A", 81)
            svc.submit_score(fx2.d, code, "j2", "B", 71)
        seal2 = fx2.sign_ok()
        # 两场的 seal_no 都是 1，但 seals.id 分别为 1、2
        self.assertEqual(seal1["seal_no"], 1)
        self.assertEqual(seal2["seal_no"], 1)
        self.assertNotEqual(seal1["seal_id"], seal2["seal_id"])
        # 第二场学校按 seal_no=1 确认必须解析到第二场自己的签章
        c = svc.confirm_verdict(fx2.d, fx2.s1, "二场甲校领队", seal_ref=1)
        self.assertEqual(c["seal_id"], seal2["seal_id"])
        self.assertEqual(c["seen_ref"], "seal#1")
        svc.close()


class NoZeroAndHistoryTests(unittest.TestCase):
    def test_missing_receipt_is_not_zero(self):
        svc = LeagueService(":memory:")
        fx = Fixture(svc, quorum=2, paired=2)
        fx.judge("a")
        fx.judge("b")
        for code in ("i1", "i2", "i3"):
            svc.add_assignments(fx.d, code, ["a", "b"])
        svc.submit_score(fx.d, "i1", "a", "A", 88)
        svc.submit_score(fx.d, "i1", "a", "B", 80)
        i1 = svc.current_status(fx.d).item_by_ref("i1")
        self.assertEqual(i1.teams["A"].average, Fraction(88))
        self.assertEqual(i1.teams["B"].average, Fraction(80))
        self.assertEqual(i1.teams["A"].independent_count, 1)
        self.assertFalse(i1.complete)
        zeros = svc.conn.execute("SELECT COUNT(*) c FROM scores WHERE score=0").fetchone()["c"]
        self.assertEqual(zeros, 0)
        with self.assertRaises(SigningBlocked):
            fx.sign_ok()
        svc.close()

    def test_duplicate_valid_submission_rejected_history_kept(self):
        svc = LeagueService(":memory:")
        fx = Fixture(svc, quorum=1, paired=1)
        fx.judge("a")
        for code in ("i1", "i2", "i3"):
            svc.add_assignments(fx.d, code, ["a"])
        sid = svc.submit_score(fx.d, "i1", "a", "A", 77)
        with self.assertRaises(ConflictError):
            svc.submit_score(fx.d, "i1", "a", "A", 99)
        row = svc.conn.execute("SELECT score, status FROM scores WHERE id=?", (sid,)).fetchone()
        self.assertEqual((row["score"], row["status"]), (77, "valid"))
        svc.close()

    def test_score_range_and_type_validated(self):
        svc = LeagueService(":memory:")
        fx = Fixture(svc, quorum=1)
        fx.judge("a")
        svc.add_assignments(fx.d, "i1", ["a"])
        with self.assertRaises(ValidationError):
            svc.submit_score(fx.d, "i1", "a", "A", 101)
        with self.assertRaises(ValidationError):
            svc.submit_score(fx.d, "i1", "a", "A", 1.5)
        with self.assertRaises(ValidationError):
            svc.submit_score(fx.d, "i1", "a", "A", -1)
        svc.close()

    def test_score_without_assignment_rejected(self):
        svc = LeagueService(":memory:")
        fx = Fixture(svc, quorum=1)
        fx.judge("a")
        # 没有任何指派就交分
        with self.assertRaises(ValidationError):
            svc.submit_score(fx.d, "i1", "a", "A", 80)
        svc.close()


class PersistenceAndDemoTests(unittest.TestCase):
    def test_reopen_database_replays_seals_and_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "league.db"
            svc = LeagueService(str(db))
            fx = Fixture(svc, quorum=1, paired=1)
            fx.judge("j")
            for code, sa, sb in (("i1", 90, 80), ("i2", 80, 80), ("i3", 70, 90)):
                svc.add_assignments(fx.d, code, ["j"])
                svc.submit_score(fx.d, code, "j", "A", sa)
                svc.submit_score(fx.d, code, "j", "B", sb)
            seal = fx.sign_ok()
            svc.close()

            svc2 = LeagueService(str(db))
            self.assertEqual(len(svc2.list_seals(fx.d)), 1)
            got = svc2.get_seal(seal["seal_id"])
            self.assertTrue(got["digest_verified"])
            st = svc2.current_status(fx.d)
            self.assertEqual(st.winner_side, "B")
            self.assertEqual(st.totals["A"], Fraction(240))
            self.assertEqual(st.totals["B"], Fraction(250))
            svc2.close()

    def test_demo_script_runs_end_to_end_in_isolated_mode(self):
        script = REPO_ROOT / "examples" / "run_demo.py"
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "demo.db"
            proc = subprocess.run(
                [sys.executable, "-I", str(script), "--db", str(db)],
                cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=240,
            )
            if proc.returncode != 0:
                self.fail(
                    f"demo exited {proc.returncode}\nSTDOUT tail:\n{proc.stdout[-5000:]}\n"
                    f"STDERR tail:\n{proc.stderr[-5000:]}"
                )
            self.assertIn("例子跑完", proc.stdout)
            self.assertNotIn("[FAIL]", proc.stdout)
            self.assertTrue(db.exists())
            self.assertTrue((Path(tmp) / "seals.json").exists())
            self.assertTrue((Path(tmp) / "confirmations.json").exists())
            conn = sqlite3.connect(str(db))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM seals").fetchone()[0], 2)
            self.assertGreater(
                conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0], 20)
            # 签章触发器在库文件层面仍然生效
            with self.assertRaises(sqlite3.DatabaseError):
                conn.execute("DELETE FROM seals WHERE seal_no=1")
            conn.close()

    def test_cup_demo_script_runs_end_to_end_in_isolated_mode(self):
        script = REPO_ROOT / "examples" / "run_cup_demo.py"
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "cup_demo.db"
            proc = subprocess.run(
                [sys.executable, "-I", str(script), "--db", str(db)],
                cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=240,
            )
            if proc.returncode != 0:
                self.fail(
                    f"cup demo exited {proc.returncode}\n"
                    f"STDOUT tail:\n{proc.stdout[-5000:]}\n"
                    f"STDERR tail:\n{proc.stderr[-5000:]}"
                )
            self.assertIn("例子跑完", proc.stdout)
            self.assertNotIn("[FAIL]", proc.stdout)
            self.assertTrue(db.exists())
            for name in ("cup_bracket.json", "cup_events.json",
                         "cup_final_fixture_detail.json", "cup_ready_fixtures.json"):
                self.assertTrue((Path(tmp) / name).exists())
            conn = sqlite3.connect(str(db))
            conn.row_factory = sqlite3.Row
            # 8 队杯赛：7 个对阵、至少一条退出实辩、暂停有开有结案
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM cup_fixtures").fetchone()[0], 7)
            self.assertGreaterEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM cup_fixture_debates WHERE status='withdrawn'"
                ).fetchone()[0], 1)
            open_n = conn.execute(
                "SELECT COUNT(*) FROM cup_suspensions WHERE status='open'"
            ).fetchone()[0]
            closed_n = conn.execute(
                "SELECT COUNT(*) FROM cup_suspensions WHERE status <> 'open'"
            ).fetchone()[0]
            self.assertEqual(open_n, 0)  # 演示结束时暂停均已结案
            self.assertGreaterEqual(closed_n, 2)
            # 实辩复用防护在库层面生效
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(DISTINCT debate_id) FROM cup_fixture_debates"
                ).fetchone()[0],
                conn.execute("SELECT COUNT(*) FROM cup_fixture_debates").fetchone()[0])
            conn.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
