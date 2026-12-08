#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""劳务费结算测试：资助款/收款人、成对费用派生、比例分配、批次幂等、
银行回执规则、多付抵扣、重开持久化、多连接并发等价逐笔，以及演示子进程。

运行：
    python3 -m unittest tests.test_settlement -v
或：
    python3 tests/test_settlement.py
"""

import json
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from debate_league import (  # noqa: E402
    LeagueService,
    MockBankGateway,
    BankResult,
    allocate_proportional,
)
from debate_league.errors import ConflictError, NotFoundError, ValidationError  # noqa: E402


# --------------------------------------------------------------------- 构造助手
def open_service(tmp: Path, name: str = "settle.db"):
    path = tmp / name
    return LeagueService(str(path)), path


def two_schools(svc: LeagueService, prefix: str = "T"):
    s1 = svc.create_school(f"{prefix}-S1", f"{prefix}一中")
    s2 = svc.create_school(f"{prefix}-S2", f"{prefix}二中")
    return s1, s2


def make_debate(svc, code, schools, *, items=("core",), quorum=1,
                paired_quorum=1, max_items=10):
    did = svc.create_debate(
        code, f"{code} 结算测试场", quorum=quorum,
        paired_quorum=paired_quorum, max_items_per_judge=max_items)
    svc.add_team(did, "A", schools[0])
    svc.add_team(did, "B", schools[1])
    item_ids = {}
    for c in items:
        item_ids[c] = svc.add_item(did, c, f"分项-{c}")
    return did, item_ids


def paired_judge(svc, did, item, name, *, a=80, b=80, source="original",
                 assignment_source=None):
    """登记评委、落指派并提交双队分；返回 judge_id。"""
    jid = svc.add_judge(did, name)
    asrc = assignment_source or ("makeup" if source == "makeup" else "regular")
    svc.add_assignments(did, item, [jid], source=asrc)
    svc.submit_score(did, item, jid, "A", a, source=source)
    svc.submit_score(did, item, jid, "B", b, source=source)
    return jid


def settled_pair(svc, code, fund_ref, rate, payee_code, judge_name, schools,
                 *, item="core", a=80, b=80, register_payee=True):
    """一场微型实辩：启用结算 + 一个已关联评委的成对评分。返回 (did, jid)。"""
    did, _ = make_debate(svc, code, schools, items=(item,))
    svc.enable_debate_settlement(did, fund_ref, rate)
    jid = paired_judge(svc, did, item, judge_name, a=a, b=b)
    if register_payee:
        svc.register_payee(payee_code, judge_name)
    svc.link_judge_payee(did, jid, payee_code)
    return did, jid


def batch_alloc_map(svc, batch_no: str, funding_code: str = None) -> dict:
    """从批次创建审计 detail 中取出逐收款人分配额。"""
    ev = next(e for e in svc.settlement_audit_trail()
              if e["action"] == "payment_batch_created"
              and json.loads(e["detail_json"])["batch_no"] == batch_no)
    detail = json.loads(ev["detail_json"])
    reports = detail["allocations"]
    if funding_code is not None:
        reports = [r for r in reports if r["fund_code"] == funding_code]
    out = {}
    for r in reports:
        for a in r["allocations"]:
            out[a["payee_code"]] = a["allocated_cents"]
    return out


# --------------------------------------------------------------------- 分配算法
class AllocatorTests(unittest.TestCase):
    def test_full_when_balance_covers_all_available(self):
        self.assertEqual(allocate_proportional({"A": 100, "B": 200}, 500),
                         {"A": 100, "B": 200})
        self.assertEqual(allocate_proportional({"A": 100, "B": 200}, 300),
                         {"A": 100, "B": 200})  # 恰等合计也算足够

    def test_proportional_largest_remainder_example(self):
        # 100 分对 1000/2000/3000：floor 16/33/50，余 4000/2000/0，
        # 余下 1 分给余数最大的 P010 → 17/33/50，合计 100。
        self.assertEqual(
            allocate_proportional({"P010": 1000, "P011": 2000, "P012": 3000}, 100),
            {"P010": 17, "P011": 33, "P012": 50})

    def test_remainder_tie_breaks_by_payee_code_lexicographic(self):
        # 1 分对两个 10 分可安排额：各 floor 0、余数相同 → 编号字典序升序优先。
        self.assertEqual(allocate_proportional({"PAY-B": 10, "PAY-A": 10}, 1),
                         {"PAY-B": 0, "PAY-A": 1})
        # 三个并列余数，left=2，字典序前两名各得 1。
        got = allocate_proportional({"C": 1, "A": 1, "B": 1}, 2)
        self.assertEqual(got, {"C": 0, "A": 1, "B": 1})

    def test_zero_balance_and_zero_available(self):
        self.assertEqual(allocate_proportional({"A": 100}, 0), {"A": 0})
        self.assertEqual(allocate_proportional({"A": 0, "B": 0}, 999),
                         {"A": 0, "B": 0})

    def test_allocation_sums_to_balance_many_cases(self):
        cases = [
            ({"a": 1, "b": 1, "c": 1}, 1),
            ({"a": 1, "b": 1, "c": 1}, 2),
            ({"p": 7, "q": 13, "r": 23, "s": 29}, 50),
            ({"x": 1000, "y": 1, "z": 1}, 3),
            ({"甲": 300, "乙": 100, "丙": 200}, 77),
        ]
        for avail, balance in cases:
            got = allocate_proportional(avail, balance)
            self.assertEqual(sum(got.values()), balance, (avail, balance, got))
            for code, v in avail.items():
                self.assertLessEqual(got[code], v, (code, got))

    def test_rejects_non_integer_money(self):
        with self.assertRaises(ValidationError):
            allocate_proportional({"A": 1.5}, 10)
        with self.assertRaises(ValidationError):
            allocate_proportional({"A": 10}, 1.0)


# --------------------------------------------------------------------- 登记
class FundingAndPayeeTests(unittest.TestCase):
    def setUp(self):
        self.svc = LeagueService(":memory:")

    def tearDown(self):
        self.svc.close()

    def test_funding_register_quota_append_and_duplicate(self):
        fid = self.svc.register_funding("F1", "资助款", 10000)
        view = self.svc._funding_view(fid)
        self.assertEqual(view["quota_cents"], 10000)
        self.assertEqual(view["granted_cents"], 10000)
        self.assertEqual(view["remaining_cents"], 10000)
        view2 = self.svc.add_funding_quota("F1", 2500, actor="财务")
        self.assertEqual(view2["quota_cents"], 12500)
        self.assertEqual(view2["granted_cents"], 12500)
        grants = self.svc.conn.execute(
            "SELECT COUNT(*) AS c FROM funding_quota_grants WHERE funding_id=?",
            (fid,)).fetchone()["c"]
        self.assertEqual(grants, 2)
        with self.assertRaises(ConflictError):
            self.svc.register_funding("F1", "重复编号")
        with self.assertRaises(ValidationError):
            self.svc.add_funding_quota("F1", 0)
        with self.assertRaises(ValidationError):
            self.svc.add_funding_quota("F1", -5)
        with self.assertRaises(NotFoundError):
            self.svc.add_funding_quota("NOPE", 10)

    def test_payee_register_duplicate_and_link_count(self):
        pid = self.svc.register_payee("P001", "王建国", account_ref="6222")
        self.assertEqual(pid, 1)
        with self.assertRaises(ConflictError):
            self.svc.register_payee("P001", "另一个人")
        with self.assertRaises(ValidationError):
            self.svc.register_payee("  ", "无名")
        self.assertEqual(self.svc.get_payee("P001")["account_ref"], "6222")


# --------------------------------------------------------------------- 配置与关联
class ConfigAndLinkTests(unittest.TestCase):
    def setUp(self):
        self.svc = LeagueService(":memory:")
        self.schools = two_schools(self.svc)
        self.fund = self.svc.register_funding("F1", "款", 100000)

    def tearDown(self):
        self.svc.close()

    def test_enable_after_scores_then_fee_derived(self):
        did, _ = make_debate(self.svc, "D1", self.schools)
        jid = paired_judge(self.svc, did, "core", "评委甲")
        # 先评分、后启用结算（已有实辩也可启用）。
        cfg = self.svc.enable_debate_settlement(did, "F1", 5000)
        self.assertFalse(cfg["already_enabled"])
        self.svc.register_payee("P1", "评委甲")
        self.svc.link_judge_payee(did, jid, "P1")
        lines = self.svc.list_fee_lines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["amount_cents"], 5000)
        self.assertEqual(lines[0]["judge_id"], jid)

    def test_enable_idempotent_same_and_reject_change(self):
        did, _ = make_debate(self.svc, "D1", self.schools)
        self.svc.enable_debate_settlement(did, "F1", 5000)
        again = self.svc.enable_debate_settlement(did, self.fund, 5000)
        self.assertTrue(again["already_enabled"])
        f2 = self.svc.register_funding("F2", "第二款", 100)
        with self.assertRaises(ConflictError):
            self.svc.enable_debate_settlement(did, f2, 5000)
        with self.assertRaises(ConflictError):
            self.svc.enable_debate_settlement(did, "F1", 6000)
        # 原配置不变
        cfg = self.svc.get_debate_settlement(did)
        self.assertEqual((cfg["fund_code"], cfg["rate_cents"]), ("F1", 5000))

    def test_link_before_enable_is_allowed_and_then_counts(self):
        # 顺序自由：先关联、后启用，费用派生 SQL 在内连接配置后立即生效。
        did, _ = make_debate(self.svc, "D1", self.schools)
        jid = paired_judge(self.svc, did, "core", "评委乙")
        self.svc.register_payee("P2", "评委乙")
        link = self.svc.link_judge_payee(did, jid, "P2")
        self.assertFalse(link["already_linked"])
        self.assertEqual(self.svc.list_fee_lines(), [])  # 尚未启用结算
        self.svc.enable_debate_settlement(did, "F1", 1000)
        self.assertEqual(len(self.svc.list_fee_lines(payee_ref="P2")), 1)

    def test_link_idempotent_and_conflict(self):
        did, _ = make_debate(self.svc, "D1", self.schools)
        jid = self.svc.add_judge(did, "评委丙")
        self.svc.register_payee("P3", "丙"); self.svc.register_payee("P4", "丁")
        first = self.svc.link_judge_payee(did, jid, "P3")
        self.assertFalse(first["already_linked"])
        repeat = self.svc.link_judge_payee(did, jid, "P3")
        self.assertTrue(repeat["already_linked"])
        with self.assertRaises(ConflictError):
            self.svc.link_judge_payee(did, jid, "P4")

    def test_same_name_judges_distinguished_by_id_and_same_person_cross_debate(self):
        d1, _ = make_debate(self.svc, "D1", self.schools)
        d2, _ = make_debate(self.svc, "D2", self.schools)
        self.svc.enable_debate_settlement(d1, "F1", 1000)
        self.svc.enable_debate_settlement(d2, "F1", 2000)
        # 两场各有一名“陈默”，judge 编号不同，关联不同收款人（同名异人）。
        c1 = paired_judge(self.svc, d1, "core", "陈默")
        c2 = paired_judge(self.svc, d2, "core", "陈默")
        self.assertNotEqual(c1, c2)
        self.svc.register_payee("P-CM1", "陈默甲")
        self.svc.register_payee("P-CM2", "陈默乙")
        self.svc.link_judge_payee(d1, c1, "P-CM1")
        self.svc.link_judge_payee(d2, c2, "P-CM2")
        # 同一人“王建国”在两场各有 judge 行，关联同一收款人。
        w1 = paired_judge(self.svc, d1, "core", "王建国")
        w2 = paired_judge(self.svc, d2, "core", "王建国")
        self.svc.register_payee("P-WJG", "王建国")
        self.svc.link_judge_payee(d1, w1, "P-WJG")
        self.svc.link_judge_payee(d2, w2, "P-WJG")
        links = self.svc.list_judge_links(payee_ref="P-WJG")
        self.assertEqual({l["judge_id"] for l in links}, {w1, w2})
        w_lines = self.svc.list_fee_lines(payee_ref="P-WJG")
        self.assertEqual(sum(l["amount_cents"] for l in w_lines), 3000)  # 1000+2000
        cm1 = self.svc.list_fee_lines(payee_ref="P-CM1")
        cm2 = self.svc.list_fee_lines(payee_ref="P-CM2")
        self.assertEqual(cm1[0]["judge_id"], c1)
        self.assertEqual(cm2[0]["judge_id"], c2)

    def test_unlinked_judges_projection(self):
        did, items = make_debate(self.svc, "D1", self.schools, items=("a", "b"))
        self.svc.enable_debate_settlement(did, "F1", 500)
        j1 = paired_judge(self.svc, did, "a", "已关联")
        # 未关联甲是同一名评委，在 a、b 两个分项都有成对分（两条费用单位）。
        j2 = self.svc.add_judge(did, "未关联甲")
        for it in ("a", "b"):
            self.svc.add_assignments(did, it, [j2])
            self.svc.submit_score(did, it, j2, "A", 80)
            self.svc.submit_score(did, it, j2, "B", 80)
        j3 = self.svc.add_judge(did, "从未交分")
        self.svc.register_payee("P1", "已关联")
        self.svc.link_judge_payee(did, j1, "P1")
        unlinked = {j["judge_name"]: j for j in self.svc.list_unlinked_judges(did)}
        self.assertEqual(set(unlinked), {"未关联甲", "从未交分"})
        self.assertEqual(unlinked["未关联甲"]["paired_item_count"], 2)
        self.assertEqual(unlinked["未关联甲"]["projected_cents"], 1000)
        self.assertEqual(unlinked["从未交分"]["projected_cents"], 0)
        units = self.svc.unlinked_fee_units(did)
        self.assertEqual(len(units), 2)  # 未关联甲的 a/b 两份


# --------------------------------------------------------------------- 费用派生与回避
class FeeDerivationTests(unittest.TestCase):
    def setUp(self):
        self.svc = LeagueService(":memory:")
        self.schools = two_schools(self.svc)
        self.fund = self.svc.register_funding("F1", "款", 100000)

    def tearDown(self):
        self.svc.close()

    def test_pair_rule_and_one_side_does_not_pay(self):
        did, _ = make_debate(self.svc, "D1", self.schools, items=("a", "b"))
        self.svc.enable_debate_settlement(did, "F1", 1000)
        j_pair = paired_judge(self.svc, did, "a", "成对评委")
        j_half = self.svc.add_judge(did, "单边评委")
        self.svc.add_assignments(did, "b", [j_half])
        self.svc.submit_score(did, "b", j_half, "A", 70)  # 只有 A 队分
        self.svc.register_payee("P1", "成对评委")
        self.svc.register_payee("P2", "单边评委")
        self.svc.link_judge_payee(did, j_pair, "P1")
        self.svc.link_judge_payee(did, j_half, "P2")
        # j_pair 只在 a 项成对；b 项没有他的分。
        lines = self.svc.list_fee_lines()
        self.assertEqual([(l["judge_name"], l["item_code"]) for l in lines],
                         [("成对评委", "a")])
        # 单边评委虽已关联且实辩已启用，但无成对费用 → 对账列零行。
        p2_rows = self.svc.settlement_reconciliation(payee_ref="P2")["rows"]
        self.assertEqual(len(p2_rows), 1)
        self.assertEqual((p2_rows[0]["earned_cents"], p2_rows[0]["available_cents"]),
                         (0, 0))

    def test_makeup_scores_use_same_rule(self):
        did, _ = make_debate(self.svc, "D1", self.schools)
        self.svc.enable_debate_settlement(did, "F1", 2500)
        j = paired_judge(self.svc, did, "core", "补评评委", source="makeup")
        self.svc.register_payee("P1", "补评评委")
        self.svc.link_judge_payee(did, j, "P1")
        line = self.svc.list_fee_lines()[0]
        self.assertEqual(line["amount_cents"], 2500)
        self.assertEqual((line["source_a"], line["source_b"]), ("makeup", "makeup"))

    def test_recusal_group_collision_deducts_only_scoped_item(self):
        did, items = make_debate(self.svc, "D1", self.schools, items=("open", "cross"))
        self.svc.enable_debate_settlement(did, "F1", 1000)
        j_wang = paired_judge(self.svc, did, "open", "王")
        # 王在 cross 也成对
        self.svc.add_assignments(did, "cross", [j_wang])
        self.svc.submit_score(did, "cross", j_wang, "A", 80)
        self.svc.submit_score(did, "cross", j_wang, "B", 80)
        j_chen = paired_judge(self.svc, did, "cross", "陈")
        self.svc.register_payee("PW", "王"); self.svc.register_payee("PC", "陈")
        self.svc.link_judge_payee(did, j_wang, "PW")
        self.svc.link_judge_payee(did, j_chen, "PC")
        self.assertEqual(self.svc.settlement_reconciliation(payee_ref="PW")["rows"][0]
                         ["earned_cents"], 2000)
        # 迟到关联组边：王—陈；cross 同组两名评委 → cross 全废；open 只有王 → 保留。
        self.svc.register_recusal_declaration(
            did, [(("judge", j_wang), ("judge", j_chen))],
            effective_from="pre_match")
        wang = next(r for r in self.svc.settlement_reconciliation(payee_ref="PW")["rows"]
                    if r["fund_code"] == "F1")
        chen = self.svc.settlement_reconciliation(payee_ref="PC")["rows"]
        self.assertEqual(wang["earned_cents"], 1000)  # 仅 open 一份
        # 陈唯一一份 cross 失效；关联组合仍在对账中列零行。
        self.assertEqual(len(chen), 1)
        self.assertEqual((chen[0]["earned_cents"], chen[0]["available_cents"]), (0, 0))
        lines = [l for l in self.svc.list_fee_lines(payee_ref="PW")]
        self.assertEqual([l["item_code"] for l in lines], ["open"])

    def test_same_school_affiliation_voids_all_fees(self):
        did, _ = make_debate(self.svc, "D1", self.schools, items=("a", "b"))
        self.svc.enable_debate_settlement(did, "F1", 1000)
        j = paired_judge(self.svc, did, "a", "本校评委")
        self.svc.add_assignments(did, "b", [j])
        self.svc.submit_score(did, "b", j, "A", 80)
        self.svc.submit_score(did, "b", j, "B", 80)
        self.svc.register_payee("P1", "本校评委")
        self.svc.link_judge_payee(did, j, "P1")
        self.assertEqual(self.svc.settlement_reconciliation(payee_ref="P1")["rows"][0]
                         ["earned_cents"], 2000)
        self.svc.register_recusal_declaration(
            did, [(("judge", j), ("school", self.schools[0]), "affiliation")],
            effective_from="pre_match")
        row = self.svc.settlement_reconciliation(payee_ref="P1")["rows"][0]
        self.assertEqual(row["earned_cents"], 0)
        self.assertEqual(self.svc.list_fee_lines(payee_ref="P1"), [])


# --------------------------------------------------------------------- 批次分配
class BatchAllocationTests(unittest.TestCase):
    def setUp(self):
        self.svc = LeagueService(":memory:")
        self.schools = two_schools(self.svc, "B")
        self.f1 = self.svc.register_funding("F1", "款一", 100000)
        self.f2 = self.svc.register_funding("F2", "款二", 100000)

    def tearDown(self):
        self.svc.close()

    def test_one_instruction_per_payee_with_funding_splits(self):
        # P1 在 F1 场有 2 份（两个分项）×1000 = 2000；在 F2 场 1 份×3000 = 3000。
        d1, items = make_debate(self.svc, "D1", self.schools, items=("a", "b"))
        self.svc.enable_debate_settlement(d1, "F1", 1000)
        j1 = paired_judge(self.svc, d1, "a", "同人")
        self.svc.add_assignments(d1, "b", [j1])
        self.svc.submit_score(d1, "b", j1, "A", 80)
        self.svc.submit_score(d1, "b", j1, "B", 80)
        self.svc.register_payee("P1", "同人")
        self.svc.link_judge_payee(d1, j1, "P1")
        settled_pair(self.svc, "D2", "F2", 3000, "P1", "同人", self.schools,
                     register_payee=False)
        # 另一收款人 P2 仅 F1 500。
        settled_pair(self.svc, "D3", "F1", 500, "P2", "另一人", self.schools)
        b = self.svc.create_payment_batch("B1", ["F1", "F2"])
        codes = [i["payee_code"] for i in b["instructions"]]
        self.assertEqual(codes, ["P1", "P2"])  # 字典序
        p1 = next(i for i in b["instructions"] if i["payee_code"] == "P1")
        self.assertEqual(p1["amount_cents"], 5000)
        self.assertEqual({s["fund_code"]: s["amount_cents"] for s in p1["splits"]},
                         {"F1": 2000, "F2": 3000})
        p2 = next(i for i in b["instructions"] if i["payee_code"] == "P2")
        self.assertEqual(p2["amount_cents"], 500)
        self.assertEqual(b["total_amount_cents"], 5500)

    def test_proportional_allocation_in_real_database(self):
        tight = self.svc.register_funding("F-TIGHT", "紧款", 100)
        settled_pair(self.svc, "D4A", tight, 1000, "P010", "钱一", self.schools)
        settled_pair(self.svc, "D4B", tight, 2000, "P011", "孙二", self.schools)
        settled_pair(self.svc, "D4C", tight, 3000, "P012", "李三", self.schools)
        b = self.svc.create_payment_batch("B-T", ["F-TIGHT"])
        self.assertEqual(batch_alloc_map(self.svc, "B-T", "F-TIGHT"),
                         {"P010": 17, "P011": 33, "P012": 50})
        self.assertEqual([i["amount_cents"] for i in b["instructions"]], [17, 33, 50])
        self.assertEqual(self.svc._funding_view(tight)["occupied_cents"], 100)
        self.assertEqual(self.svc._funding_view(tight)["remaining_cents"], 0)

    def test_remainder_tie_lex_in_real_database(self):
        tie = self.svc.register_funding("F-TIE", "并列款", 1)
        settled_pair(self.svc, "D5A", tie, 1000, "PAY-A", "甲", self.schools)
        settled_pair(self.svc, "D5B", tie, 1000, "PAY-B", "乙", self.schools)
        b = self.svc.create_payment_batch("B-X", ["F-TIE"])
        self.assertEqual(batch_alloc_map(self.svc, "B-X"), {"PAY-A": 1, "PAY-B": 0})
        self.assertEqual(len(b["instructions"]), 1)
        self.assertEqual(b["instructions"][0]["payee_code"], "PAY-A")
        self.assertEqual(b["instructions"][0]["amount_cents"], 1)

    def test_empty_batch_replay_and_same_no_different_funding_rejected(self):
        dormant = self.svc.register_funding("F-DORM", "休眠款", 5000)
        b = self.svc.create_payment_batch("B-E", ["F-DORM"])
        self.assertTrue(b["is_empty"])
        self.assertEqual(b["instruction_count"], 0)
        again = self.svc.create_payment_batch("B-E", [dormant])
        self.assertEqual(again["id"], b["id"])
        self.assertTrue(again.get("idempotent_replay"))
        # 资助款引用顺序不同、集合相同 → 仍取回。
        self.assertEqual(self.svc.create_payment_batch("B-E", ["F-DORM"])["id"], b["id"])
        with self.assertRaises(ConflictError):
            self.svc.create_payment_batch("B-E", ["F1"])
        # 原批次与原空状态完好。
        self.assertEqual(self.svc.get_payment_batch("B-E")["id"], b["id"])

    def test_replay_returns_original_batch_after_receipts(self):
        settled_pair(self.svc, "D1", "F1", 5000, "P1", "甲", self.schools)
        b = self.svc.create_payment_batch("B1", ["F1"])
        ino = b["instructions"][0]["instruction_no"]
        self.svc.register_bank_receipt(ino, receipt_no="R1", success=True)
        replay = self.svc.create_payment_batch("B1", ["F1"])
        self.assertTrue(replay.get("idempotent_replay"))
        self.assertEqual(replay["id"], b["id"])
        self.assertEqual(replay["instructions"][0]["status"], "succeeded")
        self.assertEqual(len(self.svc.list_payment_batches()), 1)

    def test_pending_and_success_occupy_quota_failure_releases(self):
        settled_pair(self.svc, "D1", "F1", 5000, "P1", "甲", self.schools)
        b = self.svc.create_payment_batch("B1", ["F1"])
        iid = b["instructions"][0]["id"]
        fv = self.svc._funding_view(self.f1)
        self.assertEqual((fv["pending_cents"], fv["occupied_cents"],
                          fv["remaining_cents"]), (5000, 5000, 95000))
        # 失败释放全部占额
        self.svc.register_bank_receipt(iid, receipt_no="R-F", success=False)
        fv = self.svc._funding_view(self.f1)
        self.assertEqual((fv["pending_cents"], fv["paid_cents"],
                          fv["occupied_cents"], fv["remaining_cents"]),
                         (0, 0, 0, 100000))
        row = self.svc.settlement_reconciliation(payee_ref="P1")["rows"][0]
        self.assertEqual((row["failed_cents"], row["available_cents"]), (5000, 5000))

    def test_second_batch_deducts_pending_then_paid(self):
        settled_pair(self.svc, "D1", "F1", 5000, "P1", "甲", self.schools)
        b1 = self.svc.create_payment_batch("B1", ["F1"])
        self.assertEqual(b1["instructions"][0]["amount_cents"], 5000)
        # 待回执期间可安排额被扣减 → 新批次为空。
        b2 = self.svc.create_payment_batch("B2", ["F1"])
        self.assertTrue(b2["is_empty"])
        # 成功后实付扣减 → 仍为空。
        self.svc.register_bank_receipt(b1["instructions"][0]["instruction_no"],
                                       receipt_no="R1", success=True)
        b3 = self.svc.create_payment_batch("B3", ["F1"])
        self.assertTrue(b3["is_empty"])
        row = self.svc.settlement_reconciliation(payee_ref="P1")["rows"][0]
        self.assertEqual((row["paid_cents"], row["available_cents"]), (5000, 0))

    def test_batch_requires_at_least_one_funding_and_existing_ref(self):
        with self.assertRaises(ValidationError):
            self.svc.create_payment_batch("B", [])
        with self.assertRaises(NotFoundError):
            self.svc.create_payment_batch("B", ["NO-FUND"])

    def test_pending_instruction_fixed_when_earned_changes(self):
        # 指令待回执期间迟报回避作废费用：指令/分担与占额固定，不随应得变化。
        did, _ = make_debate(self.svc, "D1", self.schools)
        self.svc.enable_debate_settlement(did, "F1", 5000)
        jid = paired_judge(self.svc, did, "core", "固定测试评委")
        self.svc.register_payee("PF", "固定测试评委")
        self.svc.link_judge_payee(did, jid, "PF")
        b = self.svc.create_payment_batch("B1", ["F1"])
        ino = b["instructions"][0]["instruction_no"]
        fv = self.svc._funding_view(self.f1)
        self.assertEqual((fv["pending_cents"], fv["occupied_cents"],
                          fv["remaining_cents"]), (5000, 5000, 95000))
        # 应得因同校回避归零。
        self.svc.register_recusal_declaration(
            did, [(("judge", jid), ("school", self.schools[0]), "affiliation")],
            effective_from="pre_match")
        fv = self.svc._funding_view(self.f1)
        self.assertEqual((fv["pending_cents"], fv["occupied_cents"],
                          fv["remaining_cents"]), (5000, 5000, 95000),
                         "待回执分担继续占用额度，指令不被应得变化改写")
        row = next(r for r in self.svc.settlement_reconciliation(payee_ref="PF")["rows"]
                   if r["fund_code"] == "F1")
        self.assertEqual((row["earned_cents"], row["pending_cents"],
                          row["available_cents"], row["overpaid_cents"]),
                         (0, 5000, 0, 0))
        # 银行随后确认成功（金额仍与固定指令一致）→ 实付归入原分担并形成多付。
        self.svc.register_bank_receipt(ino, receipt_no="R-FIX", success=True)
        row = next(r for r in self.svc.settlement_reconciliation(payee_ref="PF")["rows"]
                   if r["fund_code"] == "F1")
        self.assertEqual((row["earned_cents"], row["paid_cents"],
                          row["overpaid_cents"], row["available_cents"]),
                         (0, 5000, 5000, 0))
        self.assertEqual(self.svc._funding_view(self.f1)["remaining_cents"], 95000)


# --------------------------------------------------------------------- 银行回执
class BankReceiptTests(unittest.TestCase):
    def setUp(self):
        self.svc = LeagueService(":memory:")
        self.schools = two_schools(self.svc, "R")
        self.fund = self.svc.register_funding("F1", "款", 100000)
        settled_pair(self.svc, "D1", "F1", 5000, "P1", "甲", self.schools)
        self.b = self.svc.create_payment_batch("B1", ["F1"])
        self.inst = self.b["instructions"][0]

    def tearDown(self):
        self.svc.close()

    def test_success_amount_mismatch_rejected_and_rolls_back(self):
        with self.assertRaises(ValidationError):
            self.svc.register_bank_receipt(self.inst["instruction_no"],
                                           receipt_no="R-BAD", success=True,
                                           amount_cents=4999)
        still = self.svc.get_payment_batch("B1")["instructions"][0]
        self.assertEqual(still["status"], "pending")
        self.assertIsNone(still["receipt"])
        self.assertEqual(
            self.svc.conn.execute("SELECT COUNT(*) AS c FROM bank_receipts").fetchone()["c"], 0)

    def test_success_matches_instruction_and_attributes_splits(self):
        res = self.svc.register_bank_receipt(self.inst["id"], receipt_no="R1",
                                             success=True)
        self.assertFalse(res["idempotent_repeat"])
        self.assertEqual(res["instruction"]["status"], "succeeded")
        self.assertEqual(res["receipt"]["outcome"], "success")
        # 重复同一回执只记一次
        again = self.svc.register_bank_receipt(self.inst["instruction_no"],
                                              receipt_no="R1", success=True)
        self.assertTrue(again["idempotent_repeat"])
        self.assertEqual(
            self.svc.conn.execute("SELECT COUNT(*) AS c FROM bank_receipts").fetchone()["c"], 1)

    def test_receipt_no_cannot_reuse_for_another_instruction(self):
        settled_pair(self.svc, "D2", "F1", 3000, "P2", "乙", self.schools)
        b2 = self.svc.create_payment_batch("B2", ["F1"])
        inst2 = b2["instructions"][0]
        self.svc.register_bank_receipt(self.inst["instruction_no"],
                                       receipt_no="DUP-R", success=True)
        with self.assertRaises(ConflictError):
            self.svc.register_bank_receipt(inst2["instruction_no"],
                                          receipt_no="DUP-R", success=True)
        # 被拒指令仍 pending，无回执
        self.assertEqual(
            self.svc.get_payment_batch("B2")["instructions"][0]["status"], "pending")

    def test_terminal_instruction_rejects_different_receipt(self):
        self.svc.register_bank_receipt(self.inst["instruction_no"],
                                       receipt_no="R1", success=True)
        with self.assertRaises(ConflictError):
            self.svc.register_bank_receipt(self.inst["instruction_no"],
                                           receipt_no="R2", success=True)
        with self.assertRaises(ConflictError):
            self.svc.register_bank_receipt(self.inst["instruction_no"],
                                           receipt_no="R1", success=False)

    def test_failed_then_different_receipt_rejected_same_repeat_ok(self):
        self.svc.register_bank_receipt(self.inst["instruction_no"],
                                       receipt_no="RF1", success=False,
                                       note="账户错误")
        with self.assertRaises(ConflictError):
            self.svc.register_bank_receipt(self.inst["instruction_no"],
                                           receipt_no="RF2", success=False)
        repeat = self.svc.register_bank_receipt(self.inst["instruction_no"],
                                               receipt_no="RF1", success=False)
        self.assertTrue(repeat["idempotent_repeat"])

    def test_mock_bank_gateway_script_and_register_batch(self):
        bank = MockBankGateway(receipt_prefix="T-BK", script={
            self.inst["instruction_no"]: {"success": False, "message": "脚本失败"}})
        result = bank.submit(self.inst)
        self.assertIsInstance(result, BankResult)
        self.assertFalse(result.success)
        self.assertTrue(result.receipt_no.startswith("T-BK-"))
        registered = self.svc.register_bank_receipt(
            self.inst["instruction_no"], result=result)
        self.assertEqual(registered["instruction"]["status"], "failed")
        # register_batch 对已终态批次不再处理
        self.assertEqual(bank.register_batch(self.svc, self.svc.get_payment_batch("B1")), [])
        # 全新批次：P1 的 B1 已失败释放占额、其 5000 可安排额恢复，
        # 加上新收款人 P3 的 700，B3 合成两条指令；脚本外默认成功。
        settled_pair(self.svc, "D3", "F1", 700, "P3", "丙", self.schools)
        b3 = self.svc.create_payment_batch("B3", ["F1"])
        self.assertEqual({i["payee_code"] for i in b3["instructions"]}, {"P1", "P3"})
        out = bank.register_batch(self.svc, b3)
        self.assertEqual(len(out), 2)
        self.assertTrue(all(r["instruction"]["status"] == "succeeded" for r in out))
        for inst in b3["instructions"]:
            saved = self.svc.list_payment_instructions(
                batch_ref="B3", payee_ref=inst["payee_code"])[0]
            self.assertEqual(bank.results[inst["instruction_no"]].receipt_no,
                             saved["receipt"]["receipt_no"])


# --------------------------------------------------------------------- 对账 / 多付 / 持久化
class ReconciliationPersistenceTests(unittest.TestCase):
    def test_overpay_offset_only_by_same_funding_later_earnings_and_reopen(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            svc, db = open_service(tmp, "overpay.db")
            schools = two_schools(svc, "O")
            fid = svc.register_funding("F1", "款", 100000)
            d1, _ = make_debate(svc, "D1", schools)
            svc.enable_debate_settlement(d1, "F1", 5000)
            j1 = paired_judge(svc, d1, "core", "孙丽")
            svc.register_payee("P1", "孙丽")
            svc.link_judge_payee(d1, j1, "P1")
            b1 = svc.create_payment_batch("B1", ["F1"])
            svc.register_bank_receipt(b1["instructions"][0]["instruction_no"],
                                     receipt_no="R1", success=True)
            # 迟报同校隶属 → 原费用失效。
            svc.register_recusal_declaration(
                d1, [(("judge", j1), ("school", schools[0]), "affiliation")],
                effective_from="pre_match")
            row = next(r for r in svc.settlement_reconciliation(payee_ref="P1")["rows"]
                       if r["fund_code"] == "F1")
            self.assertEqual((row["earned_cents"], row["paid_cents"],
                              row["overpaid_cents"], row["available_cents"]),
                             (0, 5000, 5000, 0))
            svc.close()

            # 重开：指令/回执/额度/对账全部可核对。
            svc2 = LeagueService(str(db))
            b1r = svc2.get_payment_batch("B1")
            self.assertEqual(b1r["instructions"][0]["status"], "succeeded")
            self.assertEqual(b1r["instructions"][0]["receipt"]["receipt_no"], "R1")
            self.assertEqual(svc2._funding_view(fid)["remaining_cents"], 95000)

            # 同一收款人在同一笔 F1 下之后参加 D2：两个分项 ×2000 = 4000。
            d2, items2 = make_debate(svc2, "D2", schools, items=("c1", "c2"))
            svc2.enable_debate_settlement(d2, "F1", 2000)
            j2 = svc2.add_judge(d2, "孙丽")  # 新的评委登记行（同一人）
            svc2.link_judge_payee(d2, j2, "P1")
            for it in ("c1", "c2"):
                svc2.add_assignments(d2, it, [j2])
                svc2.submit_score(d2, it, j2, "A", 80)
                svc2.submit_score(d2, it, j2, "B", 80)
            row = next(r for r in svc2.settlement_reconciliation(payee_ref="P1")["rows"]
                       if r["fund_code"] == "F1")
            self.assertEqual((row["earned_cents"], row["overpaid_cents"],
                              row["available_cents"]), (4000, 1000, 0))
            # 第三个分项 +2000 → 抵清多付，净可安排 1000。
            svc2.add_item(d2, "c3", "分项三")
            svc2.add_assignments(d2, "c3", [j2])
            svc2.submit_score(d2, "c3", j2, "A", 80)
            svc2.submit_score(d2, "c3", j2, "B", 80)
            row = next(r for r in svc2.settlement_reconciliation(payee_ref="P1")["rows"]
                       if r["fund_code"] == "F1")
            self.assertEqual((row["earned_cents"], row["overpaid_cents"],
                              row["available_cents"]), (6000, 0, 1000))
            # 新批次只安排净额 1000；成功后全部归零。
            b2 = svc2.create_payment_batch("B2", ["F1"])
            self.assertEqual(b2["instructions"][0]["amount_cents"], 1000)
            svc2.register_bank_receipt(b2["instructions"][0]["instruction_no"],
                                      receipt_no="R2", success=True)
            row = next(r for r in svc2.settlement_reconciliation(payee_ref="P1")["rows"]
                       if r["fund_code"] == "F1")
            self.assertEqual((row["earned_cents"], row["pending_cents"],
                              row["paid_cents"], row["overpaid_cents"],
                              row["available_cents"]), (6000, 0, 6000, 0, 0))
            fv = svc2._funding_view(fid)
            self.assertEqual(fv["paid_cents"], 6000)
            self.assertEqual(fv["remaining_cents"], 94000)
            svc2.close()

    def test_triggers_block_tampering(self):
        with tempfile.TemporaryDirectory() as tmp:
            svc, _ = open_service(Path(tmp), "tamper.db")
            schools = two_schools(svc, "T")
            fid = svc.register_funding("F1", "款", 1000)
            settled_pair(svc, "D1", fid, 100, "P1", "甲", schools)
            b = svc.create_payment_batch("B1", ["F1"])
            ino = b["instructions"][0]["instruction_no"]
            svc.register_bank_receipt(ino, receipt_no="R1", success=True)
            with self.assertRaises(sqlite3.DatabaseError):
                svc.conn.execute("DELETE FROM bank_receipts")
                svc.conn.commit()
            svc.conn.rollback()
            with self.assertRaises(sqlite3.DatabaseError):
                svc.conn.execute(
                    "UPDATE payment_instructions SET amount_cents=999 WHERE instruction_no=?",
                    (ino,))
                svc.conn.commit()
            svc.conn.rollback()
            with self.assertRaises(sqlite3.DatabaseError):
                svc.conn.execute("DELETE FROM payment_instruction_splits")
                svc.conn.commit()
            svc.conn.rollback()
            # 状态迁移仍被允许
            row = svc.get_payment_batch("B1")["instructions"][0]
            self.assertEqual(row["amount_cents"], 100)
            self.assertEqual(row["status"], "succeeded")
            svc.close()

    def test_reconciliation_payee_totals_across_fundings(self):
        svc = LeagueService(":memory:")
        try:
            schools = two_schools(svc, "C")
            f1 = svc.register_funding("F1", "款一", 100000)
            f2 = svc.register_funding("F2", "款二", 100000)
            settled_pair(svc, "D1", f1, 1000, "P1", "甲", schools)
            settled_pair(svc, "D2", f2, 2000, "P1", "甲", schools,
                         register_payee=False)
            rec = svc.settlement_reconciliation(payee_ref="P1")
            self.assertEqual({r["fund_code"] for r in rec["rows"]}, {"F1", "F2"})
            total = rec["payee_totals"][0]
            self.assertEqual(total["earned_cents"], 3000)
            self.assertEqual(total["available_cents"], 3000)
        finally:
            svc.close()


# --------------------------------------------------------------------- 杯赛状态无关性
class CupStateIndependenceTests(unittest.TestCase):
    def test_cup_adoption_suspension_and_settlement_coexist(self):
        svc = LeagueService(":memory:")
        try:
            schools = [svc.create_school(f"CUP-S{i}", f"杯校{i}") for i in range(4)]
            cup_id = svc.create_cup("CUP-SET", "结算杯", schools)
            fid = svc.conn.execute(
                "SELECT id FROM cup_fixtures WHERE cup_id=? AND round_no=1 AND position=0",
                (cup_id,)).fetchone()["id"]
            # 预登记一场符合席位的实辩（此时不交分，才能开赛接入）。
            did = svc.create_debate("CUP-D1", "杯赛结算场", quorum=1,
                                    paired_quorum=1, max_items_per_judge=5)
            svc.add_team(did, "A", schools[0])
            svc.add_team(did, "B", schools[1])
            item = svc.add_item(did, "core", "核心")
            jid = svc.add_judge(did, "杯赛评委")
            svc.add_assignments(did, "core", [jid])
            svc.open_cup_fixture(fid, did)
            # 结算配置与关联在开赛之后办理。
            fund = svc.register_funding("F-CUP", "杯赛资助", 100000)
            svc.enable_debate_settlement(did, fund, 5000)
            svc.register_payee("P-CUP", "杯赛评委")
            svc.link_judge_payee(did, jid, "P-CUP")
            svc.submit_score(did, "core", jid, "A", 90)
            svc.submit_score(did, "core", jid, "B", 80)
            seal = svc.chair_sign(did, "裁判长")
            svc.adopt_cup_verdict(fid, "裁判长", seal_ref=seal["seal_no"])
            # 裁决生效后费用照常可查、可出批。
            self.assertEqual(svc.list_fee_lines()[0]["amount_cents"], 5000)
            b = svc.create_payment_batch("CUP-B1", ["F-CUP"])
            self.assertEqual(b["instructions"][0]["amount_cents"], 5000)
            # 无分数影响的回避申报（评委—辩手关联，本项仅一名评委）不改变费用，
            # 也不开启杯赛暂停（指纹不变）。
            debater_id = svc.add_debater(
                svc.conn.execute("SELECT id FROM teams WHERE debate_id=? AND side='A'",
                                 (did,)).fetchone()["id"], "A队辩手")
            svc.register_recusal_declaration(
                did, [(("judge", jid), ("debater", debater_id))],
                effective_from="pre_match")
            self.assertEqual(svc.list_fee_lines()[0]["amount_cents"], 5000)
            susp_open = svc.conn.execute(
                "SELECT COUNT(*) AS c FROM cup_suspensions WHERE status='open'").fetchone()["c"]
            self.assertEqual(susp_open, 0)
            # 迟到同校隶属作废分数 → 费用扣除，同时杯赛因指纹变化暂停；
            # 结算出款不经过任何杯赛闸门（已生成的批次指令仍可登记回执）。
            svc.register_recusal_declaration(
                did, [(("judge", jid), ("school", schools[0]), "affiliation")],
                effective_from="pre_match")
            self.assertEqual(svc.list_fee_lines(), [])
            self.assertGreaterEqual(
                svc.conn.execute(
                    "SELECT COUNT(*) AS c FROM cup_suspensions WHERE status='open'").fetchone()["c"],
                1)
            svc.register_bank_receipt(b["instructions"][0]["instruction_no"],
                                     receipt_no="CUP-R1", success=True)
            row = next(r for r in svc.settlement_reconciliation(payee_ref="P-CUP")["rows"])
            self.assertEqual((row["earned_cents"], row["paid_cents"],
                              row["overpaid_cents"]), (0, 5000, 5000))
        finally:
            svc.close()


# --------------------------------------------------------------------- 并发
class ConcurrencyTests(unittest.TestCase):
    def _world(self, tmp: Path, name: str, quota: int,
                avails: dict, prefix: str = "CC"):
        path = tmp / name
        main = LeagueService(str(path))
        schools = two_schools(main, prefix)
        fid = main.register_funding("F-CONC", "并发款", quota)
        targets = {}
        for i, (code, rate) in enumerate(avails.items(), start=1):
            did, jid = settled_pair(
                main, f"{prefix}-D{i}", fid, rate, code,
                f"{prefix}评委{i}", schools)
            targets[code] = (did, jid)
        main.close()
        return path, fid, schools, targets

    def test_race_same_batch_no_eight_connections(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, fid, _, _ = self._world(Path(tmp), "race.db", 1_000_000,
                                          {"R1": 1000, "R2": 2000}, "RACE")
            errors, results = [], []
            barrier = threading.Barrier(8)

            def worker(i):
                try:
                    s = LeagueService(str(path))
                    barrier.wait(timeout=15)
                    b = s.create_payment_batch("SAME-B", ["F-CONC"])
                    results.append((i, b["id"], bool(b.get("idempotent_replay"))))
                    s.close()
                except Exception as exc:  # noqa: BLE001
                    errors.append(repr(exc))

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=120)
            self.assertEqual(errors, [])
            self.assertEqual(len({bid for _, bid, _ in results}), 1)
            creator = [r for r in results if not r[2]]
            self.assertEqual(len(creator), 1)
            checker = LeagueService(str(path))
            self.assertEqual(
                checker.conn.execute(
                    "SELECT COUNT(*) AS c FROM payment_batches WHERE batch_no='SAME-B'").fetchone()["c"],
                1)
            self.assertEqual(checker.get_payment_batch("SAME-B")["total_amount_cents"], 3000)
            checker.close()

    def test_concurrent_distinct_batches_scarce_quota_serial_equivalence(self):
        with tempfile.TemporaryDirectory() as tmp:
            avails = {"CC1": 4000, "CC2": 3000, "CC3": 2000, "CC4": 1000}
            path, fid, _, _ = self._world(Path(tmp), "scarce.db", 6000, avails)
            errors = []
            barrier = threading.Barrier(6)

            def worker(i):
                try:
                    s = LeagueService(str(path))
                    barrier.wait(timeout=15)
                    s.create_payment_batch(f"CC-B{i}", ["F-CONC"])
                    s.close()
                except Exception as exc:  # noqa: BLE001
                    errors.append(repr(exc))

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=120)
            self.assertEqual(errors, [])
            checker = LeagueService(str(path))
            batches = checker.list_payment_batches()
            nonempty = [b for b in batches if b["instruction_count"]]
            self.assertEqual(len(batches), 6)
            self.assertEqual(len(nonempty), 1)
            winner = nonempty[0]
            expected = allocate_proportional(avails, 6000)
            got = {i["payee_code"]: i["amount_cents"] for i in winner["instructions"]}
            self.assertEqual(got, expected)
            self.assertEqual(got, {"CC1": 2400, "CC2": 1800, "CC3": 1200, "CC4": 600})
            self.assertEqual(checker._funding_view(fid)["remaining_cents"], 0)
            checker.close()

    def test_concurrent_same_receipt_duplicate_records_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, _, _, _ = self._world(Path(tmp), "rcpt.db", 100000, {"DUP": 5000})
            setup = LeagueService(str(path))
            setup.create_payment_batch("DUP-B", ["F-CONC"])
            ino = setup.list_payment_instructions()[0]["instruction_no"]
            setup.close()
            errors, outcomes = [], []
            barrier = threading.Barrier(6)

            def worker(i):
                try:
                    s = LeagueService(str(path))
                    barrier.wait(timeout=15)
                    r = s.register_bank_receipt(ino, receipt_no="R-DUP-RACE",
                                               success=True)
                    outcomes.append(r["idempotent_repeat"])
                    s.close()
                except Exception as exc:  # noqa: BLE001
                    errors.append(repr(exc))

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=120)
            self.assertEqual(errors, [])
            self.assertEqual(sum(1 for x in outcomes if not x), 1)
            checker = LeagueService(str(path))
            self.assertEqual(
                checker.conn.execute("SELECT COUNT(*) AS c FROM bank_receipts").fetchone()["c"], 1)
            self.assertEqual(
                checker.conn.execute(
                    "SELECT COUNT(*) AS c FROM bank_receipts WHERE receipt_no='R-DUP-RACE'").fetchone()["c"],
                1)
            checker.close()

    def test_mixed_interleaving_batches_receipts_score_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            avails = {"M1": 4000, "M2": 3000, "M3": 2000, "M4": 1000}
            path, fid, schools, targets = self._world(Path(tmp), "mixed.db", 6000, avails, "MX")
            errors = []

            # 阶段 A：6 个异号批次并发（序列化后恰一个非空，分配等于串行比例结果）。
            ba = threading.Barrier(6)

            def batch_worker(i):
                try:
                    s = LeagueService(str(path))
                    ba.wait(timeout=15)
                    s.create_payment_batch(f"MX-B{i}", ["F-CONC"])
                    s.close()
                except Exception as exc:  # noqa: BLE001
                    errors.append(("batch", i, repr(exc)))

            ts = [threading.Thread(target=batch_worker, args=(i,)) for i in range(6)]
            for t in ts:
                t.start()
            for t in ts:
                t.join(timeout=120)
            self.assertEqual(errors, [])

            checker = LeagueService(str(path))
            winner = next(b for b in checker.list_payment_batches()
                          if b["instruction_count"] > 0)
            expected = allocate_proportional(avails, 6000)
            self.assertEqual(
                {i["payee_code"]: i["amount_cents"] for i in winner["instructions"]},
                expected)

            # 阶段 B：4 笔回执并发登记，同时另一条连接办理 M1 的迟报同校作废。
            bb = threading.Barrier(5)

            def receipt_worker(inst):
                try:
                    s = LeagueService(str(path))
                    bb.wait(timeout=15)
                    s.register_bank_receipt(
                        inst["instruction_no"],
                        receipt_no=f"MX-R-{inst['instruction_no']}", success=True)
                    s.close()
                except Exception as exc:  # noqa: BLE001
                    errors.append(("receipt", inst["instruction_no"], repr(exc)))

            def void_worker():
                try:
                    s = LeagueService(str(path))
                    bb.wait(timeout=15)
                    did, jid = targets["M1"]
                    s.register_recusal_declaration(
                        did, [(("judge", jid), ("school", schools[0]), "affiliation")],
                        effective_from="pre_match")
                    s.close()
                except Exception as exc:  # noqa: BLE001
                    errors.append(("void", repr(exc)))

            rts = [threading.Thread(target=receipt_worker, args=(i,))
                   for i in winner["instructions"]]
            rts.append(threading.Thread(target=void_worker))
            for t in rts:
                t.start()
            for t in rts:
                t.join(timeout=120)
            self.assertEqual(errors, [])

            rec = checker.settlement_reconciliation(funding_ref="F-CONC")
            rows = {r["payee_code"]: r for r in rec["rows"]}
            # M1 费用最终被回避作废，而其固定指令 2400 已成功 → 多付 2400；
            # 无论作废与回执的先后，这都是某一种逐笔顺序下的确定结果。
            self.assertEqual(rows["M1"]["earned_cents"], 0)
            self.assertEqual(rows["M1"]["paid_cents"], expected["M1"])
            self.assertEqual(rows["M1"]["overpaid_cents"], expected["M1"])
            for code in ("M2", "M3", "M4"):
                self.assertEqual(rows[code]["earned_cents"], avails[code])
                self.assertEqual(rows[code]["paid_cents"], expected[code])
            fv = checker._funding_view(fid)
            self.assertEqual(fv["paid_cents"], 6000)
            self.assertEqual(fv["remaining_cents"], 0)
            self.assertEqual(
                checker.conn.execute("SELECT COUNT(*) AS c FROM bank_receipts").fetchone()["c"], 4)
            checker.close()


# --------------------------------------------------------------------- 演示子进程
class SettlementDemoScriptTests(unittest.TestCase):
    def test_settlement_demo_script_runs_end_to_end_in_isolated_mode(self):
        script = REPO_ROOT / "examples" / "run_settlement_demo.py"
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "settlement_demo.db"
            proc = subprocess.run(
                [sys.executable, "-I", str(script), "--db", str(db)],
                cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=300,
            )
            if proc.returncode != 0:
                self.fail(
                    f"settlement demo exited {proc.returncode}\nSTDOUT tail:\n"
                    f"{proc.stdout[-6000:]}\nSTDERR tail:\n{proc.stderr[-6000:]}")
            self.assertIn("例子跑完", proc.stdout)
            self.assertNotIn("[FAIL]", proc.stdout)
            self.assertTrue(db.exists())
            for name in ("settlement_fee_lines.json", "settlement_reconciliation.json",
                         "settlement_batches.json", "settlement_events.json",
                         "settlement_concurrency.json"):
                self.assertTrue((Path(tmp) / name).exists(), f"缺少产物 {name}")
            conn = sqlite3.connect(str(db))
            conn.row_factory = sqlite3.Row
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM payees").fetchone()[0], 14)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM funding_sources").fetchone()[0], 5)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM payment_batches").fetchone()[0], 5)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM payment_instructions").fetchone()[0], 12)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM bank_receipts").fetchone()[0], 12)
            # BATCH-01-I002 失败终态且有失败回执；其余主批次指令成功。
            failed = conn.execute(
                "SELECT i.instruction_no, b.receipt_no FROM payment_instructions i "
                "JOIN bank_receipts b ON b.instruction_id=i.id WHERE i.status='failed'").fetchall()
            self.assertEqual([dict(r) for r in failed],
                             [{"instruction_no": "BATCH-01-I002",
                               "receipt_no": "RCPT-FAIL-0002"}])
            # 金额全部整数分且指令金额=分担合计。
            bad = conn.execute(
                """SELECT i.id FROM payment_instructions i
                   WHERE i.amount_cents <> (
                     SELECT COALESCE(SUM(s.amount_cents),0)
                       FROM payment_instruction_splits s WHERE s.instruction_id=i.id)""").fetchall()
            self.assertEqual(bad, [])
            conn.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
