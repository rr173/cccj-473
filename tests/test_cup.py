#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""淘汰杯赛管理测试（标准库 unittest，无需 pytest）。

运行：
    python3 -m unittest tests.test_cup -v
或：
    python3 tests/test_cup.py
"""

import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from debate_league import LeagueService  # noqa: E402
from debate_league.errors import (  # noqa: E402
    ConflictError,
    NotFoundError,
    ValidationError,
)


class CupWorld:
    """8 校杯赛测试世界：封装“预登记→开赛→交分签章→采用”的常用步骤。"""

    SCHOOL_NAMES = ["一中", "二中", "三中", "四中", "五中", "六中", "七中", "八中"]

    def __init__(self, svc: LeagueService, cup_code="CUP", quorum=1):
        self.svc = svc
        self.quorum = quorum
        self.schools = [
            svc.create_school(f"{cup_code}-S{i}", name)
            for i, name in enumerate(self.SCHOOL_NAMES)
        ]
        self.cup = svc.create_cup(cup_code, "测试淘汰杯", self.schools)
        self._seq = 0
        # fixture_id -> (debate_id, judge_id, item_code)
        self.meta = {}

    # ------------------------------------------------------------ 构造实辩
    def preregister(self, school_a, school_b):
        self._seq += 1
        code = f"D-{self._seq}"
        d = self.svc.create_debate(
            code, f"实辩{code}", quorum=self.quorum,
            paired_quorum=self.quorum, max_items_per_judge=4)
        ta = self.svc.add_team(d, "A", school_a)
        tb = self.svc.add_team(d, "B", school_b)
        self.svc.add_debater(ta, f"{code}-甲")
        self.svc.add_debater(tb, f"{code}-乙")
        item = self.svc.add_item(d, "i1", "分项一")
        judge = self.svc.add_judge(d, f"{code}-评委")
        self.svc.add_assignments(d, "i1", [judge])
        return d, judge, item

    def open(self, fixture_id, a_score=85, b_score=78):
        """预登记并开赛一场（接入时未交分未签章），返回 (debate_id, judge, item)。"""
        seats = self.svc.fixture_detail(fixture_id)["slots"]
        d, judge, item = self.preregister(
            seats["A"]["school_id"], seats["B"]["school_id"])
        self.svc.open_cup_fixture(fixture_id, d)
        self.meta[fixture_id] = (d, judge, item)
        return d, judge, item

    def score(self, debate_id, judge, a_score=85, b_score=78, item="i1"):
        self.svc.submit_score(debate_id, item, judge, "A", a_score)
        self.svc.submit_score(debate_id, item, judge, "B", b_score)

    def seal(self, debate_id, chair="主持人"):
        return self.svc.chair_sign(debate_id, chair)

    def open_and_decide(self, fixture_id, a_score=85, b_score=78):
        d, judge, item = self.open(fixture_id)
        self.score(d, judge, a_score, b_score)
        self.seal(d)
        self.svc.adopt_cup_verdict(fixture_id, "主持人")
        return d, judge, item

    def play_first_round(self):
        """打完首轮 4 场，A 席学校全部晋级。"""
        fixtures = self.fixtures(round_no=1)
        for fx in fixtures:
            self.open_and_decide(fx)
        return fixtures

    def play_through_final(self):
        """打完整个杯赛，A 线学校（一中）夺冠。返回各轮 fixture id 列表。"""
        r1 = self.play_first_round()
        r2 = self.fixtures(round_no=2)
        for fx in r2:
            self.open_and_decide(fx)
        final = self.fixtures(round_no=3)
        assert len(final) == 1
        self.open_and_decide(final[0])
        return r1, r2, final[0]

    # ------------------------------------------------------------ 查询便捷
    def fixtures(self, round_no=None):
        rows = self.svc.cup_ready_fixtures(self.cup)
        if round_no is not None:
            rows = [r for r in rows if r["round"] == round_no]
        return [r["fixture_id"] for r in rows]

    def detail(self, fixture_id):
        return self.svc.fixture_detail(fixture_id)

    def champion(self):
        return self.svc.cup_bracket(self.cup)["champion"]

    def add_judge_pair_scores(self, debate_id, a_score, b_score):
        """给已接入实辩新增一名评委并交双队分（改变有效分指纹）。"""
        j = self.svc.add_judge(debate_id, f"加评-{debate_id}-{self._seq}")
        self._seq += 1
        self.svc.add_assignments(debate_id, "i1", [j])
        self.svc.submit_score(debate_id, "i1", j, "A", a_score)
        self.svc.submit_score(debate_id, "i1", j, "B", b_score)
        return j


class CupConstructionTests(unittest.TestCase):
    def test_rejects_non_power_of_two_and_too_few(self):
        svc = LeagueService(":memory:")
        schools = [svc.create_school(f"S{i}", f"校{i}") for i in range(6)]
        for bad in (schools[:3], schools[:6], schools[:5]):
            with self.assertRaises(ValidationError):
                svc.create_cup("C", "杯", bad)
        svc.close()

    def test_rejects_duplicate_school(self):
        svc = LeagueService(":memory:")
        s = [svc.create_school(f"S{i}", f"校{i}") for i in range(4)]
        with self.assertRaises(ValidationError):
            svc.create_cup("C", "杯", [s[0], s[1], s[2], s[0]])
        svc.close()

    def test_bracket_layout_and_seat_sources(self):
        svc = LeagueService(":memory:")
        w = CupWorld(svc)
        bracket = svc.cup_bracket(w.cup)
        self.assertEqual([r["round_no"] for r in bracket["rounds"]], [1, 2, 3])
        self.assertEqual([len(r["fixtures"]) for r in bracket["rounds"]], [4, 2, 1])
        # 首轮相邻位置对阵
        f0 = w.detail(w.fixtures(1)[0])
        self.assertEqual(f0["slots"]["A"]["entrant_position"], 0)
        self.assertEqual(f0["slots"]["B"]["entrant_position"], 1)
        self.assertEqual(f0["slots"]["A"]["source"], "entrant")
        # 第二轮席位来源指向前置对阵
        f4 = w.detail(w.fixtures(2)[0])
        self.assertEqual(f4["slots"]["A"]["from_fixture_id"], w.fixtures(1)[0])
        self.assertEqual(f4["slots"]["B"]["from_fixture_id"], w.fixtures(1)[1])
        self.assertTrue(f4["slots"]["A"]["pending"])
        self.assertIsNone(f4["slots"]["A"]["school_id"])
        self.assertEqual(f4["state"], "waiting_upstream")
        self.assertFalse(f4["can_open"])
        svc.close()

    def test_duplicate_cup_code_conflicts(self):
        svc = LeagueService(":memory:")
        s = [svc.create_school(f"S{i}", f"校{i}") for i in range(4)]
        svc.create_cup("DUP", "杯甲", s)
        with self.assertRaises(ConflictError):
            svc.create_cup("DUP", "杯乙", s)
        svc.close()


class CupOpenValidationTests(unittest.TestCase):
    def test_second_round_blocked_until_upstream_decided(self):
        svc = LeagueService(":memory:")
        w = CupWorld(svc)
        r2 = w.fixtures(2)[0]
        d, _, _ = w.preregister(w.schools[0], w.schools[2])
        # 席位未决时无论实辩学校如何，开赛都被上游阻塞
        with self.assertRaises((ConflictError, ValidationError)):
            svc.open_cup_fixture(r2, d)
        blocker = w.detail(r2)["blocker"]
        self.assertEqual(blocker["type"], "upstream_not_decided")
        svc.close()

    def test_debate_with_scores_or_seal_rejected(self):
        svc = LeagueService(":memory:")
        w = CupWorld(svc)
        fx = w.fixtures(1)[0]
        seats = w.detail(fx)["slots"]
        d, judge, item = w.preregister(seats["A"]["school_id"], seats["B"]["school_id"])
        svc.submit_score(d, "i1", judge, "A", 80)
        with self.assertRaises(ValidationError):
            svc.open_cup_fixture(fx, d)
        svc.close()

    def test_school_mismatch_rejected(self):
        svc = LeagueService(":memory:")
        w = CupWorld(svc)
        fx = w.fixtures(1)[0]  # 一中 vs 二中
        d, _, _ = w.preregister(w.schools[2], w.schools[3])  # 三中 vs 四中
        with self.assertRaises(ValidationError):
            svc.open_cup_fixture(fx, d)
        # 方位颠倒同样拒绝（A、B 须分别一致）
        d2, _, _ = w.preregister(w.schools[1], w.schools[0])
        with self.assertRaises(ValidationError):
            svc.open_cup_fixture(fx, d2)
        svc.close()

    def test_one_active_debate_per_fixture_and_no_reuse(self):
        svc = LeagueService(":memory:")
        w = CupWorld(svc)
        fx = w.fixtures(1)[0]
        d1, _, _ = w.open(fx)
        seats = w.detail(fx)["slots"]
        d2, _, _ = w.preregister(seats["A"]["school_id"], seats["B"]["school_id"])
        with self.assertRaises(ConflictError):
            svc.open_cup_fixture(fx, d2)
        # 同一场实辩不能接入其他对阵
        other = w.fixtures(1)[1]
        with self.assertRaises(ConflictError):
            svc.open_cup_fixture(fx if False else other, d1)
        svc.close()

    def test_unknown_fixture_and_debate_raise_not_found(self):
        svc = LeagueService(":memory:")
        CupWorld(svc)
        with self.assertRaises(NotFoundError):
            svc.open_cup_fixture(9999, 1)
        svc.close()


class CupAdoptionTests(unittest.TestCase):
    def test_tie_seal_cannot_adopt(self):
        svc = LeagueService(":memory:")
        w = CupWorld(svc)
        fx = w.fixtures(1)[0]
        d, judge, _ = w.open(fx)
        w.score(d, judge, 80, 80)  # 平分 → tie
        seal = svc.chair_sign(d, "主持人")
        self.assertEqual(seal["winner_side"], "tie")
        with self.assertRaises(ValidationError):
            svc.adopt_cup_verdict(fx, "主持人")
        # 平局签章仍可追查
        self.assertEqual(len(svc.list_seals(d)), 1)
        # 补评后 B 反超，重新签章可采用
        j2 = svc.add_judge(d, "补评评委")
        svc.add_assignments(d, "i1", [j2])
        svc.submit_score(d, "i1", j2, "A", 70)
        svc.submit_score(d, "i1", j2, "B", 90)
        seal2 = svc.chair_sign(d, "主持人")
        self.assertEqual(seal2["winner_side"], "B")
        out = svc.adopt_cup_verdict(fx, "主持人")
        self.assertEqual(out["current_adoption"]["winner_side"], "B")
        svc.close()

    def test_adopt_requires_seal_and_latest_only(self):
        svc = LeagueService(":memory:")
        w = CupWorld(svc)
        fx = w.fixtures(1)[0]
        d, judge, _ = w.open(fx)
        with self.assertRaises(ValidationError):
            svc.adopt_cup_verdict(fx, "主持人")  # 无签章
        w.score(d, judge)
        svc.chair_sign(d, "主持人")
        j2 = svc.add_judge(d, "二号评委")
        svc.add_assignments(d, "i1", [j2])
        svc.submit_score(d, "i1", j2, "A", 84)
        svc.submit_score(d, "i1", j2, "B", 79)
        svc.chair_sign(d, "主持人")
        with self.assertRaises(ValidationError):
            svc.adopt_cup_verdict(fx, "主持人", seal_ref=1)  # 非最新
        svc.adopt_cup_verdict(fx, "主持人", seal_ref=2)
        svc.close()

    def test_winner_advances_and_champion_only_from_final(self):
        svc = LeagueService(":memory:")
        w = CupWorld(svc)
        self.assertIsNone(w.champion())
        _, _, final = w.play_through_final()
        champ = w.champion()
        self.assertEqual(champ["school_id"], w.schools[0])
        self.assertEqual(champ["final_fixture_id"], final)
        # 胜者进入下游 A 席
        r2_first = w.detail(w.fixtures(2)[0])
        self.assertEqual(r2_first["slots"]["A"]["school_id"], w.schools[0])
        self.assertEqual(r2_first["slots"]["A"]["source"], "fixture_winner")
        svc.close()

    def test_re_adopt_effective_without_suspension_conflicts(self):
        svc = LeagueService(":memory:")
        w = CupWorld(svc)
        fx = w.fixtures(1)[0]
        w.open_and_decide(fx)
        with self.assertRaises(ConflictError):
            svc.adopt_cup_verdict(fx, "主持人")
        svc.close()


class CupSuspensionTests(unittest.TestCase):
    def test_added_valid_score_suspends_and_champion_goes_missing(self):
        svc = LeagueService(":memory:")
        w = CupWorld(svc)
        _, _, final = w.play_through_final()
        d, judge, _ = w.meta[final]
        self.assertIsNotNone(w.champion())
        w.add_judge_pair_scores(d, 86, 70)  # 新增有效分
        detail = w.detail(final)
        self.assertEqual(detail["state"], "suspended")
        self.assertEqual(detail["suspensions"][0]["reason_code"], "valid_score_added")
        self.assertIsNone(w.champion())
        svc.close()

    def test_stale_seal_rejected_then_re_seal_same_winner_restores(self):
        svc = LeagueService(":memory:")
        w = CupWorld(svc)
        _, _, final = w.play_through_final()
        d, _, _ = w.meta[final]
        w.add_judge_pair_scores(d, 86, 70)
        # 旧签章与当前分数不符，任何对旧签章的采用都被拒绝
        with self.assertRaises(ConflictError):
            svc.adopt_cup_verdict(final, "主持人", seal_ref=1)
        # 基于当前分数重新签章（#2，A 仍胜）后才能采用
        svc.chair_sign(d, "主持人")
        out = svc.adopt_cup_verdict(final, "主持人")
        self.assertEqual(out["state"], "decided")
        self.assertEqual(w.champion()["school_id"], w.schools[0])
        history = out["adoption_history"]
        self.assertEqual(history[0]["state"], "restored_same_winner")
        self.assertTrue(history[1]["effective"])
        # 暂停已结案
        self.assertTrue(all(s["status"] == "restored" for s in out["suspensions"]))
        svc.close()

    def test_suspension_propagates_downstream_and_blocks_scoring_and_signing(self):
        svc = LeagueService(":memory:")
        w = CupWorld(svc)
        r1, r2, final = w.play_through_final()
        source_fx = r2[0]
        d_src, _, _ = w.meta[source_fx]
        d_final, j_final, _ = w.meta[final]
        w.add_judge_pair_scores(d_src, 60, 99)
        # 起源自身暂停
        self.assertEqual(w.detail(source_fx)["state"], "suspended")
        # 下游决赛被传播暂停
        final_detail = w.detail(final)
        self.assertEqual(final_detail["state"], "suspended")
        reasons = {s["reason_code"] for s in final_detail["suspensions"]}
        self.assertTrue(any(r.startswith("upstream_") for r in reasons))
        self.assertIsNone(w.champion())
        # 下游实辩收分被拦
        jj = svc.add_judge(d_final, "被拦评委")
        svc.add_assignments(d_final, "i1", [jj])
        with self.assertRaises(ConflictError):
            svc.submit_score(d_final, "i1", jj, "A", 80)
        # 下游签章被拦
        with self.assertRaises(ConflictError):
            svc.chair_sign(d_final, "主持人")
        # 起源实辩仍可补评（上游按现有规则继续处理）
        svc.chair_sign(d_src, "主持人")
        svc.close()

    def test_winner_change_withdraws_subtree_and_replay_completes(self):
        svc = LeagueService(":memory:")
        w = CupWorld(svc)
        r1, r2, final = w.play_through_final()
        source_fx = r2[0]
        d_src, _, _ = w.meta[source_fx]
        d_final, _, _ = w.meta[final]
        w.add_judge_pair_scores(d_src, 60, 99)  # B 平均反超
        new_seal = svc.chair_sign(d_src, "主持人")
        self.assertEqual(new_seal["winner_side"], "B")
        out = svc.adopt_cup_verdict(source_fx, "主持人")
        self.assertEqual(out["current_adoption"]["winner_school_id"], w.schools[2])
        # 决赛实辩退出、可查、不可复用
        final_detail = w.detail(final)
        self.assertEqual(final_detail["state"], "replay_required")
        withdrawn = [x for x in final_detail["debates"] if x["status"] == "withdrawn"]
        self.assertEqual(len(withdrawn), 1)
        self.assertEqual(withdrawn[0]["debate_id"], d_final)
        self.assertTrue(withdrawn[0]["withdraw_reason"])
        with self.assertRaises(ConflictError):
            svc.open_cup_fixture(final, d_final)
        # 旧裁决标记为下游失效
        self.assertEqual(
            final_detail["adoption_history"][-1]["state"], "invalidated_downstream")
        # 重打：席位换成正确队伍，新实辩可开赛
        seats = final_detail["slots"]
        self.assertEqual(seats["A"]["school_id"], w.schools[2])
        self.assertEqual(seats["B"]["school_id"], w.schools[4])
        self.assertTrue(svc.cup_ready_fixtures(w.cup)[-1]["can_open"])
        d_new, j_new, _ = w.open(final)
        w.score(d_new, j_new, 92, 70)
        svc.chair_sign(d_new, "主持人")
        svc.adopt_cup_verdict(final, "主持人")
        self.assertEqual(w.champion()["school_id"], w.schools[2])
        # 退出实辩的分数与签章仍可查
        self.assertGreaterEqual(len(svc.list_seals(d_final)), 1)
        svc.close()

    def test_sibling_subtree_keeps_running_under_two_suspensions(self):
        """半区暂停不影响另一半；两处暂停分别生效、分别解除。"""
        svc = LeagueService(":memory:")
        w = CupWorld(svc)
        r1, r2, final = w.play_through_final()
        fx_left, fx_right = r2
        d_left, _, _ = w.meta[fx_left]
        d_right, _, _ = w.meta[fx_right]
        # 左半区：新增分后 A 仍胜（(85+88)/2=86.5 > (78+70)/2=74）→ 同胜者恢复
        w.add_judge_pair_scores(d_left, 88, 70)
        self.assertEqual(w.detail(fx_left)["state"], "suspended")
        # 右半区：新增分后 B 反超（(85+60)/2=72.5 < (78+99)/2=88.5）→ 换胜者
        w.add_judge_pair_scores(d_right, 60, 99)
        self.assertEqual(w.detail(fx_right)["state"], "suspended")
        # 右半区照常可独立处理；决赛被两处独立暂停
        final_susp = w.detail(final)["suspensions"]
        open_susp = [s for s in final_susp if s["status"] == "open"]
        self.assertEqual(len(open_susp), 2)
        origins = {s["detail"]["origin_adoption_id"] for s in open_susp}
        self.assertEqual(len(origins), 2)
        # 只恢复左半区（同胜者）：决赛仍因右半区暂停而未决
        svc.chair_sign(d_left, "主持人")
        svc.adopt_cup_verdict(fx_left, "主持人")
        self.assertEqual(w.detail(fx_left)["state"], "decided")
        still_open = [s for s in w.detail(final)["suspensions"]
                      if s["status"] == "open"]
        self.assertEqual(len(still_open), 1)
        self.assertIsNone(w.champion())
        # 右半区确认换胜者：决赛旧实辩退出、须重打
        svc.chair_sign(d_right, "主持人")
        out = svc.adopt_cup_verdict(fx_right, "主持人")
        self.assertEqual(out["current_adoption"]["winner_school_id"], w.schools[6])
        final_detail = w.detail(final)
        self.assertEqual(final_detail["state"], "replay_required")
        self.assertTrue(final_detail["replay_required"])
        svc.close()

    def test_recusal_without_score_change_keeps_advancement(self):
        svc = LeagueService(":memory:")
        w = CupWorld(svc)
        fx = w.fixtures(1)[0]
        d, _, _ = w.open_and_decide(fx)
        ja = svc.add_judge(d, "无分甲")
        jb = svc.add_judge(d, "无分乙")
        svc.register_recusal(d, ("judge", ja), ("judge", jb))
        detail = w.detail(fx)
        self.assertEqual(detail["state"], "decided")
        self.assertTrue(detail["current_adoption"]["effective"])
        self.assertEqual(detail["suspensions"], [])
        svc.close()

    def test_late_recusal_voiding_scores_opens_suspension(self):
        """迟到同校回避作废已采用裁决的有效分 → 暂停；补评重签同胜者后恢复。"""
        svc = LeagueService(":memory:")
        w = CupWorld(svc, quorum=2)
        fx = w.fixtures(1)[0]
        seats = w.detail(fx)["slots"]
        d = svc.create_debate("RC", "回避杯赛实辩", quorum=2, paired_quorum=2,
                              max_items_per_judge=4)
        svc.add_team(d, "A", seats["A"]["school_id"])
        svc.add_team(d, "B", seats["B"]["school_id"])
        svc.add_item(d, "i1", "分项")
        j1 = svc.add_judge(d, "评委一")
        j2 = svc.add_judge(d, "评委二")
        # 预置两名中立评委，供同校回避作废后补评
        j3 = svc.add_judge(d, "评委三")
        j4 = svc.add_judge(d, "评委四")
        svc.add_assignments(d, "i1", [j1, j2])
        # 先开赛（接入未交分实辩），再走现有单场入口交分签章
        svc.open_cup_fixture(fx, d)
        for j in (j1, j2):
            svc.submit_score(d, "i1", j, "A", 85)
            svc.submit_score(d, "i1", j, "B", 78)
        svc.chair_sign(d, "主持人")
        svc.adopt_cup_verdict(fx, "主持人")
        # 迟到补报 j1 与 A 队学校的隶属 → j1 的两条有效分作废
        svc.register_recusal_declaration(
            d,
            [(("judge", j1), ("school", seats["A"]["school_id"]), "affiliation")],
            effective_from="pre_match", note="迟到同校补报",
        )
        detail = w.detail(fx)
        self.assertEqual(detail["state"], "suspended")
        self.assertEqual(detail["suspensions"][0]["reason_code"], "valid_score_voided")
        # 补评：安排新评委（来自未触及组）并交分，重签后同胜者恢复
        arr = svc.arrange_makeup(d, "i1")
        for slot in arr["slots"]:
            svc.submit_score(d, "i1", slot["judge_id"], "A", 86, source="makeup")
            svc.submit_score(d, "i1", slot["judge_id"], "B", 77, source="makeup")
        seal = svc.chair_sign(d, "主持人")
        self.assertEqual(seal["winner_side"], "A")
        out = svc.adopt_cup_verdict(fx, "主持人")
        self.assertEqual(out["state"], "decided")
        self.assertEqual(out["current_adoption"]["state"], "effective")
        svc.close()

    def test_signing_blocked_while_downstream_paused_but_origin_makeup_works(self):
        svc = LeagueService(":memory:")
        w = CupWorld(svc)
        r1, r2, final = w.play_through_final()
        d_src, _, _ = w.meta[r2[0]]
        d_final, _, _ = w.meta[final]
        w.add_judge_pair_scores(d_src, 60, 99)
        # 下游签章闸门
        with self.assertRaises(ConflictError):
            svc.chair_sign(d_final, "主持人")
        # 起源实辩未被杯赛闸门拦截：quorum=1 下仍可正常签章（补评走现有规则）
        seal = svc.chair_sign(d_src, "主持人")
        self.assertIn(seal["winner_side"], ("A", "B"))
        # 再补一组分也允许（起源实辩收分不暂停）
        j = svc.add_judge(d_src, "补齐评委")
        svc.add_assignments(d_src, "i1", [j])
        svc.submit_score(d_src, "i1", j, "A", 61)
        svc.submit_score(d_src, "i1", j, "B", 98)
        svc.chair_sign(d_src, "主持人")
        svc.close()


class CupPersistenceTests(unittest.TestCase):
    def test_reopen_database_reconstructs_full_cup_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "cup.db"
            svc = LeagueService(str(db))
            w = CupWorld(svc)
            r1, r2, final = w.play_through_final()
            d_src, _, _ = w.meta[r2[0]]
            # 制造一处暂停（同胜者方向）后关闭
            w.add_judge_pair_scores(d_src, 88, 70)
            self.assertIsNone(w.champion())
            suspended_fx = r2[0]
            svc.close()

            svc2 = LeagueService(str(db))
            cups = svc2.list_cups()
            self.assertEqual(len(cups), 1)
            self.assertIsNone(cups[0]["champion"])  # 暂停态重开后冠军仍暂缺
            detail = svc2.fixture_detail(suspended_fx)
            self.assertEqual(detail["state"], "suspended")
            self.assertTrue(any(s["status"] == "open" for s in detail["suspensions"]))
            # 继续赛务：重签同胜者恢复，决赛解封，冠军回来
            svc2.chair_sign(d_src, "主持人")
            svc2.adopt_cup_verdict(suspended_fx, "主持人")
            final_detail = svc2.fixture_detail(final)
            self.assertEqual(final_detail["state"], "decided")
            self.assertEqual(svc2.cup_bracket(w.cup)["champion"]["school_id"],
                             w.schools[0])
            # 杯赛审计轨迹完整
            events = svc2.cup_fixture_events(w.cup)
            self.assertGreaterEqual(len(events), 8)
            self.assertEqual(events[0]["action"], "cup_created")
            self.assertTrue(all(e["detail"]["cup_id"] == w.cup for e in events))
            svc2.close()


class CupQuerySurfaceTests(unittest.TestCase):
    def test_bracket_and_detail_expose_required_fields(self):
        svc = LeagueService(":memory:")
        w = CupWorld(svc)
        fx = w.fixtures(1)[0]
        d, judge, _ = w.open_and_decide(fx)
        detail = w.detail(fx)
        # 席位来源 / 可用队伍 / 当前及历史实辩 / 曾采用签章 / 暂停原因
        self.assertEqual(
            sorted(detail["available_schools"], key=lambda x: x["slot"])[0]["slot"], "A")
        self.assertEqual(detail["debates"][0]["debate_id"], d)
        self.assertEqual(detail["debates"][0]["seals"][0]["seal_no"], 1)
        self.assertEqual(detail["current_adoption"]["seal_no"], 1)
        self.assertEqual(detail["replay_reasons"], [])
        bracket = svc.cup_bracket(w.cup)
        self.assertEqual(len(bracket["entrants"]), 8)
        self.assertEqual(bracket["entrants"][0]["school_id"], w.schools[0])
        # 就绪清单覆盖三种状态
        ready = svc.cup_ready_fixtures(w.cup)
        states = {f["state"] for f in ready}
        self.assertIn("decided", states)
        self.assertIn("waiting_upstream", states)
        svc.close()

    def test_debate_reused_in_another_cup_rejected(self):
        """一场实辩在任何杯赛接入过后，不能再接入第二个杯赛（库级全局唯一）。"""
        svc = LeagueService(":memory:")
        w1 = CupWorld(svc, cup_code="C1")
        fx = w1.fixtures(1)[0]
        d, _, _ = w1.open(fx)
        schools2 = [svc.create_school(f"T{i}", f"丁{i}校") for i in range(4)]
        cup2 = svc.create_cup("C2", "第二杯", schools2)
        fx2 = svc.cup_ready_fixtures(cup2)[0]["fixture_id"]
        with self.assertRaises((ConflictError, ValidationError)):
            svc.open_cup_fixture(fx2, d)
        # 库层面同样兜底
        import sqlite3
        with self.assertRaises(sqlite3.IntegrityError):
            svc.conn.execute(
                "INSERT INTO cup_fixture_debates(cup_id, fixture_id, debate_id, "
                "slot_a_school_id, slot_b_school_id, status, attached_at) "
                "VALUES (?, ?, ?, 1, 2, 'active', 't')", (cup2, fx2, d))
        svc.close()

    def test_withdrawn_debate_keeps_scoring_without_orphan_suspension(self):
        """换胜者后旧实辩已退出杯赛：其后续分数变化不再产生悬挂的 open 暂停。"""
        svc = LeagueService(":memory:")
        w = CupWorld(svc)
        r1, r2, final = w.play_through_final()
        source_fx = r2[0]
        d_src, _, _ = w.meta[source_fx]
        d_final, j_final, _ = w.meta[final]
        w.add_judge_pair_scores(d_src, 60, 99)  # B 反超
        svc.chair_sign(d_src, "主持人")
        svc.adopt_cup_verdict(source_fx, "主持人")
        # 决赛旧实辩退出
        self.assertEqual(w.detail(final)["state"], "replay_required")
        # 旧实辩作为普通单场仍可继续交分/签章，但不再影响杯赛暂停表
        jj = svc.add_judge(d_final, "退出后补评评委")
        svc.add_assignments(d_final, "i1", [jj])
        svc.submit_score(d_final, "i1", jj, "A", 70)
        svc.submit_score(d_final, "i1", jj, "B", 95)
        svc.chair_sign(d_final, "主持人")
        open_n = svc.conn.execute(
            "SELECT COUNT(*) FROM cup_suspensions WHERE status='open'").fetchone()[0]
        self.assertEqual(open_n, 0)
        # 重打新实辩照常产生冠军
        d_new, j_new, _ = w.open(final)
        w.score(d_new, j_new, 92, 70)
        svc.chair_sign(d_new, "主持人")
        svc.adopt_cup_verdict(final, "主持人")
        self.assertEqual(w.champion()["school_id"], w.schools[2])
        svc.close()

    def test_withdrawn_debate_history_still_visible_in_detail(self):
        svc = LeagueService(":memory:")
        w = CupWorld(svc)
        r1, r2, final = w.play_through_final()
        d_src, _, _ = w.meta[r2[0]]
        d_final, _, _ = w.meta[final]
        w.add_judge_pair_scores(d_src, 60, 99)
        svc.chair_sign(d_src, "主持人")
        svc.adopt_cup_verdict(r2[0], "主持人")
        detail = w.detail(final)
        debates = detail["debates"]
        self.assertEqual([x["status"] for x in debates], ["withdrawn"])
        self.assertTrue(debates[0]["withdraw_reason"])
        # 历史签章随实辩仍可查
        self.assertGreaterEqual(len(debates[0]["seals"]), 1)
        svc.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
