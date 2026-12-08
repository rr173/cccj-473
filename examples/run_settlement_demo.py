#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""校际辩论联赛 · 劳务费结算端到端例子（仅标准库）。

一条确定性时间线演示财务结算闭环：

  1. 登记多笔资助款与拨付额度（可追加台账）、登记收款人编号；
  2. 为实辩启用结算（指定一笔资助款 + 每份成对评分费率，整数分），
     用收款人编号关联评委；同名评委按 judge 编号区分，同一人跨场复用编号；
  3. 费用按“同一已关联评委在同一分项对双方都有有效分”逐份派生，
     常规评分与补评同规则；迟报回避使成对评分失效后费用自动从应得扣除；
  4. 按批次号选择一笔或多笔资助款：款余额足够全额安排，不足时按可安排额
     比例 + 最大余数法分配整数分（余数并列按收款人编号字典序）；
     同一收款人跨款合成一条正金额指令并保留分担；
  5. 批次号 + 资助款集合相同的重送取回原批次（含空批次），同号改选拒绝；
  6. 本地模拟银行按指令编号逐笔返回带回执号的成功/失败结果；成功金额校验；
     同回执重送只记一次、回执跨指令复用与终态异回执均拒绝；失败释放占额；
  7. 迟报回避导致已付费用退回口径：实付超过当前应得列多付，仅由同一收款人
     在同一资助款下之后挣得的费用抵扣，再出下一批；
  8. 重开数据库核对原指令/回执、资助款剩余额度与按收款人的
     应得/待回执/实付/多付/可安排额；
  9. 独立连接多线程交错创建同号/异号批次，验证等价逐笔办理的不变量。

运行：
    python3 examples/run_settlement_demo.py
    python3 examples/run_settlement_demo.py --db /tmp/settlement.db
"""

import argparse
import json
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from debate_league import LeagueService, MockBankGateway, allocate_proportional  # noqa: E402
from debate_league.errors import ConflictError, LeagueError, ValidationError  # noqa: E402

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
    def __init__(self, dt: datetime):
        self.dt = dt

    def __call__(self) -> str:
        return self.dt.isoformat(timespec="seconds")


def yuan(cents: int) -> str:
    return f"¥{cents / 100:.2f}"


def main():
    parser = argparse.ArgumentParser(description="劳务费结算端到端例子")
    parser.add_argument(
        "--db",
        default=str(REPO_ROOT / "demo_output" / "settlement_demo.db"),
        help="SQLite 库路径（默认 demo_output/settlement_demo.db，每次重建）",
    )
    args = parser.parse_args()

    db_path = Path(args.db)
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(db_path) + suffix)
        if p.exists():
            p.unlink()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    report_dir = db_path.parent

    clock = DemoClock(datetime(2026, 12, 7, 8, 0, tzinfo=UTC))
    svc = LeagueService(str(db_path), clock=clock)
    print(f"SQLite 后端库：{db_path}")

    def expect_conflict(fn, msg):
        try:
            fn()
        except ConflictError as exc:
            check(True, f"{msg}（已拒绝：{str(exc)[:60]}）")
            return
        raise AssertionError(f"预期 ConflictError 未发生：{msg}")

    # ====================================== 1. 资助款、额度追加与收款人
    banner("1. 登记资助款及拨付额度（可追加）；登记收款人编号")
    s1 = svc.create_school("ST-S1", "市第一中学")
    s2 = svc.create_school("ST-S2", "市第二中学")

    fund_edu = svc.register_funding("FUND-EDU", "市教育局劳务费专项", 100_000,
                                     note="初始拨付 1000.00 元")
    fund_alum = svc.register_funding("FUND-ALUM", "校友基金会资助", 80_000)
    fund_tight = svc.register_funding("FUND-TIGHT", "小额比例分配专项", 100,
                                       note="1.00 元，专门演示不足额比例分配")
    fund_tie = svc.register_funding("FUND-TIE", "余数并列裁决专项", 1)
    fund_dormant = svc.register_funding("FUND-DORMANT", "暂未启用资助款", 5_000)
    edu = svc.add_funding_quota("FUND-EDU", 20_000, actor="财务主管",
                                note="年中追加拨付 200.00 元")
    check(edu["quota_cents"] == 120_000 and edu["granted_cents"] == 120_000,
          "FUND-EDU 初始 100000 分 + 追加 20000 分 = 120000 分，追加台账可查")
    grant_count = svc.conn.execute(
        "SELECT COUNT(*) AS c FROM funding_quota_grants WHERE funding_id=?",
        (fund_edu,)).fetchone()["c"]
    check(grant_count == 2, "拨付额度追加只追加台账（初始额度与追加各一行）")

    for code, name in [
        ("P001", "王建国"), ("P002", "李婉"), ("P003", "张敏"),
        ("P004", "陈默（一中场）"), ("P005", "陈默（二中场）"),
        ("P006", "孙丽"), ("P007", "周敏"), ("P008", "何静"),
        ("P009", "吴迪"), ("P010", "钱一"), ("P011", "孙二"),
        ("P012", "李三"), ("PAY-A", "余数甲"), ("PAY-B", "余数乙"),
    ]:
        svc.register_payee(code, name)
    expect_conflict(lambda: svc.register_payee("P001", "重复编号"),
                    "收款人编号 P001 重复登记被拒绝")
    check(len(svc.list_payees()) == 14, "共登记 14 名收款人（编号全局唯一）")
    check([f["fund_code"] for f in svc.list_funding_sources()] ==
          ["FUND-EDU", "FUND-ALUM", "FUND-TIGHT", "FUND-TIE", "FUND-DORMANT"],
          "五笔资助款全部可查，含各自剩余额度视图")

    # ====================================== 2. D1 主场：启用/关联/评分/回避/补评
    banner("2. D1 主场：启用结算（EDU，5000 分/份）→ 关联评委 → 双队评分")
    d1 = svc.create_debate("STL-D1", "秋季实辩·首轮", quorum=2,
                           paired_quorum=2, max_items_per_judge=4)
    svc.add_team(d1, "A", s1, name="一中·启明队")
    svc.add_team(d1, "B", s2, name="二中·弘毅队")
    it_open = svc.add_item(d1, "open", "开篇立论")
    it_cross = svc.add_item(d1, "cross", "质询交锋")

    cfg = svc.enable_debate_settlement(d1, "FUND-EDU", 5000, actor="财务小周")
    check(cfg["fund_code"] == "FUND-EDU" and cfg["rate_cents"] == 5000
          and cfg["already_enabled"] is False,
          "D1 启用结算：一笔资助款 FUND-EDU，每份成对评分 5000 分（¥50.00）")
    cfg_again = svc.enable_debate_settlement(d1, "FUND-EDU", 5000)
    check(cfg_again["already_enabled"] is True, "相同资助款/费率重入幂等，保留原配置")
    expect_conflict(lambda: svc.enable_debate_settlement(d1, "FUND-ALUM", 5000),
                    "已启用实辩改选资助款被拒绝（原资助款/费率保留）")
    expect_conflict(lambda: svc.enable_debate_settlement(d1, "FUND-EDU", 6000),
                    "已启用实辩变更费率被拒绝")

    j_wang1 = svc.add_judge(d1, "王建国")
    j_li1 = svc.add_judge(d1, "李婉")
    j_chen1 = svc.add_judge(d1, "陈默")
    j_zhao1 = svc.add_judge(d1, "赵琪")
    j_sun1 = svc.add_judge(d1, "孙丽")
    j_zhou1 = svc.add_judge(d1, "周敏")
    svc.link_judge_payee(d1, j_wang1, "P001")
    svc.link_judge_payee(d1, j_li1, "P002")
    svc.link_judge_payee(d1, j_chen1, "P004")
    svc.link_judge_payee(d1, j_sun1, "P006")
    link_repeat = svc.link_judge_payee(d1, j_wang1, "P001")
    check(link_repeat["already_linked"] is True, "同一评委重复关联同一收款人幂等")
    expect_conflict(lambda: svc.link_judge_payee(d1, j_wang1, "P002"),
                    "同一评委改关联另一收款人被拒绝")

    def pair(did, item, jid, a, b, source="original"):
        svc.add_assignments(did, item, [jid],
                            source="makeup" if source == "makeup" else "regular")
        svc.submit_score(did, item, jid, "A", a, source=source)
        svc.submit_score(did, item, jid, "B", b, source=source)

    pair(d1, "open", j_wang1, 88, 85)
    pair(d1, "open", j_li1, 90, 88)
    pair(d1, "open", j_zhao1, 77, 80)          # 赵琪未关联收款人
    pair(d1, "cross", j_wang1, 82, 80)
    pair(d1, "cross", j_chen1, 91, 89)
    pair(d1, "cross", j_li1, 85, 84)

    ov = svc.debate_settlement_overview(d1)
    check(ov["total_earned_cents"] == 25_000,
          f"回避前 D1 已关联应得 25000 分（王2份/李2份/陈1份×5000），实际 {ov['total_earned_cents']}")
    check(ov["unlinked_fee_cents"] == 5_000,
          "未关联评委赵琪的成对费用 5000 分单列，可补登记收款人")
    unlinked = {j["judge_name"]: j for j in svc.list_unlinked_judges(d1)}
    check(set(unlinked) == {"赵琪", "周敏"}
          and unlinked["赵琪"]["projected_cents"] == 5000
          and unlinked["周敏"]["projected_cents"] == 0,
          "未关联评委清单按 judge 编号区分，赵琪有 1 个成对分项、周敏暂无成对分")

    # 迟到回避：王建国—陈默同关联组，cross 项两人各交双队分 → 该组 cross 全作废；
    # open 项该组只有王建国一人，不受连带（作用域严格按分项）。
    decl = svc.register_recusal_declaration(
        d1, [(("judge", j_wang1), ("judge", j_chen1))],
        effective_from="pre_match", note="迟到补报：王建国—陈默同回避关联组")
    check(decl["effects"]["voided_count"] == 4,
          f"迟报关联组碰撞使 cross 项王/陈 4 条有效分作废（实际 {decl['effects']['voided_count']}）")
    ov2 = svc.debate_settlement_overview(d1)
    check(ov2["total_earned_cents"] == 15_000,
          "回避后 D1 应得降为 15000 分：王仅余 open 1 份、李 2 份；陈 cross 费用扣除")
    wang_lines = [l for l in svc.list_fee_lines(payee_ref="P001")
                  if l["debate_id"] == d1]
    check(len(wang_lines) == 1 and wang_lines[0]["item_code"] == "open"
          and wang_lines[0]["amount_cents"] == 5000,
          "P001 在 D1 仅能查到 open 一份费用，cross 失效份已从应得扣除且可追溯分项")
    check(not svc.list_fee_lines(payee_ref="P004"),
          "P004（D1 陈默）的 cross 成对分失效后当前应得为 0、无费用行")

    # 补评：arrange_makeup 从其他独立组选孙丽（已关联 P006），补评双队分同规则计费。
    makeup = svc.arrange_makeup(d1, "cross")
    check(makeup["need"] == 1 and makeup["slots"][0]["judge_name"] == "孙丽",
          "cross 补评安排选中未触及关联组的孙丽")
    j_sun_slot = makeup["slots"][0]["judge_id"]
    check(j_sun_slot == j_sun1, "补评席位即已关联 P006 的孙丽")
    # arrange_makeup 已落 makeup 指派，这里直接按该席位提交补评双队分。
    svc.submit_score(d1, "cross", j_sun1, "A", 88, source="makeup")
    svc.submit_score(d1, "cross", j_sun1, "B", 86, source="makeup")
    sun_lines = svc.list_fee_lines(payee_ref="P006")
    check(len(sun_lines) == 1 and sun_lines[0]["amount_cents"] == 5000
          and sun_lines[0]["source_a"] == "makeup" and sun_lines[0]["source_b"] == "makeup",
          "补评成对评分与常规评分适用同一规则：孙丽（P006）挣 1 份 5000 分")
    ov3 = svc.debate_settlement_overview(d1)
    check(ov3["total_earned_cents"] == 20_000,
          "补评后 D1 已关联应得 20000 分（王5000+李10000+孙5000）")
    dump_json(report_dir / "settlement_fee_lines.json", svc.list_fee_lines())

    # ====================================== 3. D2/D3：先评分后启用、跨场同人/同名异人/跨款
    banner("3. 已有实辩也可启用：D2 跨场同一人、同名评委按编号区分；D3 跨资助款")
    d2 = svc.create_debate("STL-D2", "跨场同人实辩", quorum=1, paired_quorum=1)
    svc.add_team(d2, "A", s1)
    svc.add_team(d2, "B", s2)
    it_final = svc.add_item(d2, "final", "终辩")
    # 先交分、后启用结算（题目明确“已有实辩也可启用结算”）。
    j_wang2 = svc.add_judge(d2, "王建国")   # 与 D1 王建国同名同人，不同 judge 行
    j_chen2 = svc.add_judge(d2, "陈默")     # 与 D1 陈默同名但不是同一人
    j_zhang2 = svc.add_judge(d2, "张敏")
    j_he2 = svc.add_judge(d2, "何静")
    pair(d2, "final", j_wang2, 92, 90)
    pair(d2, "final", j_chen2, 89, 87)
    pair(d2, "final", j_zhang2, 85, 84)
    svc.add_assignments(d2, "final", [j_he2])
    svc.submit_score(d2, "final", j_he2, "A", 70)  # 只交一队分，不成对、不挣费
    svc.enable_debate_settlement(d2, "FUND-EDU", 4000)
    svc.link_judge_payee(d2, j_wang2, "P001")   # 同一自然人 → 同一收款人编号
    svc.link_judge_payee(d2, j_chen2, "P005")   # 同名异人 → 不同编号
    svc.link_judge_payee(d2, j_zhang2, "P003")
    svc.link_judge_payee(d2, j_he2, "P008")

    p001_links = svc.list_judge_links(payee_ref="P001")
    check(len(p001_links) == 2 and {l["debate_code"] for l in p001_links} ==
          {"STL-D1", "STL-D2"},
          "同一收款人 P001 关联两场实辩的两条评委登记行（同一人参加多场）")
    p001_edu = sum(l["amount_cents"] for l in svc.list_fee_lines(payee_ref="P001")
                   if l["fund_code"] == "FUND-EDU")
    check(p001_edu == 9000, f"P001 在 EDU 下当前应得合计 9000 分（D1 open 5000 + D2 final 4000），实际 {p001_edu}")
    check(j_chen1 != j_chen2, "两场“陈默”的 judge 编号不同")
    chen_fee = {l["payee_code"]: l["amount_cents"]
                for l in svc.list_fee_lines(debate_id=d2)}
    check(chen_fee.get("P005") == 4000 and "P004" not in chen_fee,
          "同名评委按编号区分：D2 陈默(judge=%s)→P005 得 4000；D1 陈默→P004 已因回避为 0"
          % j_chen2)
    check(not [l for l in svc.list_fee_lines(payee_ref="P008")],
          "何静只有 A 队有效分、无 B 队分，不构成成对评分，不产生费用")
    check(len(svc.unlinked_fee_units()) == 1
          and svc.unlinked_fee_units()[0]["judge_name"] == "赵琪",
          "全库尚未关联收款人的费用只剩 D1 赵琪 open 一份")

    d3 = svc.create_debate("STL-D3", "校友会资助场", quorum=1, paired_quorum=1)
    svc.add_team(d3, "A", s1)
    svc.add_team(d3, "B", s2)
    it_main = svc.add_item(d3, "main", "主辩")
    svc.enable_debate_settlement(d3, "FUND-ALUM", 3000)
    j_zhang3 = svc.add_judge(d3, "张敏")  # 与 D2 张敏同一人
    j_wu3 = svc.add_judge(d3, "吴迪")
    svc.link_judge_payee(d3, j_zhang3, "P003")
    svc.link_judge_payee(d3, j_wu3, "P009")
    pair(d3, "main", j_zhang3, 80, 82)
    pair(d3, "main", j_wu3, 78, 76)
    p003_funds = {r["fund_code"]: r["earned_cents"]
                  for r in svc.settlement_reconciliation(payee_ref="P003")["rows"]}
    check(p003_funds == {"FUND-EDU": 4000, "FUND-ALUM": 3000},
          "P003 张敏在两笔资助款下分别有应得 4000/3000，一笔转账将由两款分担")

    # ====================================== 4. 比例分配 / 余数并列 / 空批次
    banner("4. 余额不足按可安排额比例分配整数分 + 最大余数；编号字典序裁决并列")

    def tiny_settled(code, fund, rate, payee_code, judge_name, items=("core",)):
        did = svc.create_debate(code, f"{code} 微型结算场", quorum=1,
                                paired_quorum=1, max_items_per_judge=5)
        svc.add_team(did, "A", s1)
        svc.add_team(did, "B", s2)
        for c in items:
            svc.add_item(did, c, f"分项{c}")
        svc.enable_debate_settlement(did, fund, rate)
        jid = svc.add_judge(did, judge_name)
        # 收款人编号已在第 1 节统一登记。
        svc.link_judge_payee(did, jid, payee_code)
        for c in items:
            svc.add_assignments(did, c, [jid])
            svc.submit_score(did, c, jid, "A", 80)
            svc.submit_score(did, c, jid, "B", 80)
        return did, jid

    tiny_settled("STL-D4A", "FUND-TIGHT", 1000, "P010", "钱一")   # 可安排 1000
    tiny_settled("STL-D4B", "FUND-TIGHT", 2000, "P011", "孙二")   # 可安排 2000
    tiny_settled("STL-D4C", "FUND-TIGHT", 3000, "P012", "李三")   # 可安排 3000
    bt = svc.create_payment_batch("BATCH-TIGHT", ["FUND-TIGHT"])
    # 批次视图固定指令/分担；逐款比例分配明细写在批次创建审计的 detail 中。
    batch_audit = next(e for e in svc.settlement_audit_trail()
                       if e["action"] == "payment_batch_created"
                       and json.loads(e["detail_json"])["batch_no"] == "BATCH-TIGHT")
    alloc_report = json.loads(batch_audit["detail_json"])["allocations"][0]
    alloc = {a["payee_code"]: a["allocated_cents"] for a in alloc_report["allocations"]}
    check(alloc_report["mode"] == "proportional" and alloc == {"P010": 17, "P011": 33, "P012": 50},
          f"余额 100 分对可安排 1000/2000/3000 比例取整+余数：{alloc}（17/33/50，余数 4000/2000/0）")
    check(bt["total_amount_cents"] == 100 and [i["payee_code"] for i in bt["instructions"]]
          == ["P010", "P011", "P012"],
          "BATCH-TIGHT 合成 3 条正金额指令，按收款人编号排序，合计恰为余额 100 分")
    check(all(i["splits"][0]["fund_code"] == "FUND-TIGHT"
              and i["amount_cents"] == i["splits"][0]["amount_cents"]
              for i in bt["instructions"]), "单款批次指令金额等于其唯一分担金额")

    # 余数完全相同：每人均分 1 分额度的 1/2 → 余数并列，字典序 PAY-A 优先。
    tiny_settled("STL-D5A", "FUND-TIE", 1000, "PAY-A", "余数甲")
    tiny_settled("STL-D5B", "FUND-TIE", 1000, "PAY-B", "余数乙")
    btie = svc.create_payment_batch("BATCH-TIE", ["FUND-TIE"])
    tie_audit = next(e for e in svc.settlement_audit_trail()
                     if e["action"] == "payment_batch_created"
                     and json.loads(e["detail_json"])["batch_no"] == "BATCH-TIE")
    tie_detail = json.loads(tie_audit["detail_json"])
    tie_alloc = {a["payee_code"]: a["allocated_cents"]
                 for a in tie_detail["allocations"][0]["allocations"]}
    check(tie_alloc == {"PAY-A": 1, "PAY-B": 0},
          f"余数并列时收款人编号字典序前者优先：{tie_alloc}（PAY-A 得 1 分）")
    check(btie["instruction_count"] == 1 and btie["instructions"][0]["payee_code"] == "PAY-A"
          and btie["instructions"][0]["amount_cents"] == 1,
          "零分配收款人不生成指令；BATCH-TIE 仅一条 1 分正金额指令")

    be = svc.create_payment_batch("BATCH-EMPTY", ["FUND-DORMANT"])
    check(be["is_empty"] == 1 and be["instruction_count"] == 0 and be["total_amount_cents"] == 0,
          "无任何可付额时生成空批次（批次行保留，可核对）")
    be_replay = svc.create_payment_batch("BATCH-EMPTY", ["FUND-DORMANT"])
    check(be_replay["id"] == be["id"] and be_replay.get("idempotent_replay") is True,
          "批次号与所选资助款相同的重送取回原空批次")
    bt_replay = svc.create_payment_batch("BATCH-TIGHT", ["FUND-TIGHT"])
    check(bt_replay["id"] == bt["id"] and bt_replay["instruction_count"] == 3,
          "BATCH-TIGHT 同号同款重送取回原批次与原指令（不重复出款）")
    expect_conflict(lambda: svc.create_payment_batch("BATCH-EMPTY", ["FUND-EDU"]),
                    "空批次同号改选资助款被拒绝")

    # ====================================== 5. BATCH-01：多款全额 + 同人合成一条指令
    banner("5. BATCH-01 选择 EDU+ALUM：逐款全额安排，同一收款人跨款合成一条指令")
    b1 = svc.create_payment_batch("BATCH-01", ["FUND-EDU", "FUND-ALUM"],
                                  actor="财务小周", note="12 月评委劳务费第一批")
    b1_audit = next(e for e in svc.settlement_audit_trail()
                     if e["action"] == "payment_batch_created"
                     and json.loads(e["detail_json"])["batch_no"] == "BATCH-01")
    b1_detail = json.loads(b1_audit["detail_json"])
    modes = {a["fund_code"]: a["mode"] for a in b1_detail["allocations"]}
    check(modes == {"FUND-EDU": "full", "FUND-ALUM": "full"},
          f"两款余额均足够，全部可付额安排（模式 {modes}）")
    expected = {"P001": 9000, "P002": 10000, "P003": 7000,
                "P005": 4000, "P006": 5000, "P009": 3000}
    got = {i["payee_code"]: i["amount_cents"] for i in b1["instructions"]}
    check(got == expected, f"6 名收款人各合成一条正金额指令，金额 {got}")
    check([i["payee_code"] for i in b1["instructions"]] == sorted(expected),
          "指令按收款人编号字典序稠密编号 BATCH-01-I001..I006")
    p003_inst = next(i for i in b1["instructions"] if i["payee_code"] == "P003")
    splits = {s["fund_code"]: s["amount_cents"] for s in p003_inst["splits"]}
    check(splits == {"FUND-EDU": 4000, "FUND-ALUM": 3000}
          and p003_inst["amount_cents"] == 7000,
          "P003 一条 7000 分指令保留两款分担：EDU 4000 + ALUM 3000")
    p001_inst = next(i for i in b1["instructions"] if i["payee_code"] == "P001")
    check(len(p001_inst["splits"]) == 1
          and p001_inst["splits"][0]["fund_code"] == "FUND-EDU"
          and p001_inst["amount_cents"] == 9000,
          "P001 两场 EDU 费用合并为一条 9000 分指令（跨实辩同人汇总）")
    check(b1["total_amount_cents"] == 38_000, "批次指令总额 38000 分 = EDU 32000 + ALUM 6000")
    b1_replay = svc.create_payment_batch("BATCH-01", ["FUND-ALUM", "FUND-EDU"])
    check(b1_replay["id"] == b1["id"] and b1_replay.get("idempotent_replay") is True
          and b1_replay["instruction_count"] == 6,
          "资助款传入顺序不同但集合相同，重送仍取回原批次")
    expect_conflict(lambda: svc.create_payment_batch("BATCH-01", ["FUND-EDU"]),
                    "BATCH-01 同号改选为仅 EDU 被拒绝")

    # ====================================== 6. 本地模拟银行逐笔回执
    banner("6. 本地模拟银行逐笔回执：成功/失败、金额一致、幂等与冲突拒绝")
    bank = MockBankGateway(receipt_prefix="RCPT-DEMO")
    by_no = {i["instruction_no"]: i for i in b1["instructions"]}
    i001 = by_no["BATCH-01-I001"]  # P001 9000 成功
    i002 = by_no["BATCH-01-I002"]  # P002 10000 失败
    i003 = by_no["BATCH-01-I003"]  # P003 7000 成功（两款分担）
    i004 = by_no["BATCH-01-I004"]  # P005 4000 成功
    i005 = by_no["BATCH-01-I005"]  # P006 5000 先金额不符后正确
    i006 = by_no["BATCH-01-I006"]  # P009 3000 成功

    res1 = bank.success(i001, receipt_no="RCPT-0001")
    r1 = svc.register_bank_receipt(i001["instruction_no"], result=res1)
    check(r1["instruction"]["status"] == "succeeded"
          and r1["receipt"]["receipt_no"] == "RCPT-0001"
          and r1["idempotent_repeat"] is False,
          "I001 成功回执 RCPT-0001 登记，指令转 succeeded")

    res2 = bank.failure(i002, receipt_no="RCPT-FAIL-0002",
                        message="模拟银行：收款人户名与账号不符")
    r2 = svc.register_bank_receipt(i002["instruction_no"], result=res2)
    check(r2["instruction"]["status"] == "failed"
          and r2["released_occupation_cents"] == 10_000,
          "I002 失败回执登记，释放 EDU 全部占额 10000 分")

    res3 = bank.success(i003, receipt_no="RCPT-0003")
    svc.register_bank_receipt(i003["instruction_no"], result=res3)
    res4 = bank.success(i004, receipt_no="RCPT-0004")
    svc.register_bank_receipt(i004["instruction_no"], result=res4)

    try:
        svc.register_bank_receipt(i005["instruction_no"], receipt_no="RCPT-BAD-AMT",
                                  success=True, amount_cents=999_999)
        check(False, "成功金额与指令不一致应拒绝")
    except ValidationError:
        check(True, "I005 成功金额 999999 与指令 5000 不一致被拒绝，指令仍待回执")
    check(svc.get_payment_batch("BATCH-01")["instructions"][4]["status"] == "pending",
          "金额不符的回执回滚，I005 保持 pending")
    res5 = bank.success(i005, receipt_no="RCPT-0005")
    svc.register_bank_receipt(i005["instruction_no"], result=res5)

    res6 = bank.success(i006, receipt_no="RCPT-0006")
    svc.register_bank_receipt(i006["instruction_no"], result=res6)

    # 同回执重送只记一次。
    repeat1 = svc.register_bank_receipt(i001["instruction_no"],
                                       receipt_no="RCPT-0001", success=True)
    check(repeat1["idempotent_repeat"] is True, "相同回执 RCPT-0001 重送只记一次")
    repeat2 = svc.register_bank_receipt(i002["instruction_no"],
                                       receipt_no="RCPT-FAIL-0002", success=False)
    check(repeat2["idempotent_repeat"] is True, "失败回执原样重送同样幂等")
    rcpt_count = svc.conn.execute("SELECT COUNT(*) AS c FROM bank_receipts").fetchone()["c"]
    check(rcpt_count == 6, f"BATCH-01 六笔指令各一条回执，共 {rcpt_count} 条（重送未新增）")
    expect_conflict(lambda: svc.register_bank_receipt(i003["instruction_no"],
                                                      receipt_no="RCPT-0001", success=True),
                    "同一回执号 RCPT-0001 用于不同指令 I003 被拒绝")
    expect_conflict(lambda: svc.register_bank_receipt(i001["instruction_no"],
                                                      receipt_no="RCPT-OTHER", success=True),
                    "已终态指令 I001 收到不同回执 RCPT-OTHER 被拒绝")
    expect_conflict(lambda: svc.register_bank_receipt(i002["instruction_no"],
                                                      receipt_no="RCPT-NEW-FAIL", success=False),
                    "已失败终态指令 I002 收到另一回执被拒绝")

    # 比例批次的指令也由模拟银行逐笔回执（成功），演示 register_batch 便捷接口。
    n_tight = len(svc.get_payment_batch("BATCH-TIGHT")["instructions"])
    got_tight = bank.register_batch(svc, svc.get_payment_batch("BATCH-TIGHT"))
    check(len(got_tight) == n_tight and all(r["instruction"]["status"] == "succeeded"
                                            for r in got_tight),
          "BATCH-TIGHT 三笔比例指令经模拟银行全部成功登记")
    got_tie = bank.register_batch(svc, svc.get_payment_batch("BATCH-TIE"))
    check(len(got_tie) == 1 and got_tie[0]["instruction"]["status"] == "succeeded",
          "BATCH-TIE 的 1 分指令成功回执")

    rec = svc.settlement_reconciliation()
    fv = {f["fund_code"]: f for f in rec["fundings"]}
    check(fv["FUND-EDU"]["paid_cents"] == 22_000
          and fv["FUND-EDU"]["pending_cents"] == 0
          and fv["FUND-EDU"]["remaining_cents"] == 98_000,
          "EDU：成功分担 22000（I002 失败 10000 已释放），剩余额度 98000 分")
    check(fv["FUND-ALUM"]["paid_cents"] == 6_000
          and fv["FUND-ALUM"]["remaining_cents"] == 74_000,
          "ALUM：P003/P009 各 3000 成功，占用 6000，剩余 74000 分")
    check(fv["FUND-TIGHT"]["paid_cents"] == 100 and fv["FUND-TIGHT"]["remaining_cents"] == 0
          and fv["FUND-TIE"]["paid_cents"] == 1 and fv["FUND-TIE"]["remaining_cents"] == 0,
          "TIGHT/TIE 小额款额度被比例分配全额占用并已实付，剩余 0")

    # ====================================== 7. 多付列示与同款后续费用抵扣
    banner("7. 迟报回避使已付费用失效 → 多付；仅由同一资助款下后续挣得费用抵扣")
    # P006 孙丽的 D1 补评 5000 已在 I005 成功实付；现补报她与一中的隶属关系，
    # 同校回避把她在 D1 的补评双队分全部作废。
    svc.register_recusal_declaration(
        d1, [(("judge", j_sun1), ("school", s1), "affiliation")],
        effective_from="pre_match", note="迟报：补评评委孙丽隶属市第一中学")
    p006 = next(r for r in svc.settlement_reconciliation(payee_ref="P006")["rows"]
                if r["fund_code"] == "FUND-EDU")
    check(p006["earned_cents"] == 0 and p006["paid_cents"] == 5000
          and p006["overpaid_cents"] == 5000 and p006["available_cents"] == 0,
          f"P006/EDU 应得归零、实付 5000 → 多付 5000、可安排 0（实际 {p006}）")

    # 同一收款人（新的评委登记行，同名孙丽）在同一笔 EDU 下之后参加 D6，
    # 先评 2 个分项（+4000），再评第 3 个分项（+2000）。
    d6 = svc.create_debate("STL-D6", "多付抵扣场", quorum=1, paired_quorum=1,
                           max_items_per_judge=5)
    svc.add_team(d6, "A", s1)
    svc.add_team(d6, "B", s2)
    i61 = svc.add_item(d6, "c1", "抵扣分项一")
    i62 = svc.add_item(d6, "c2", "抵扣分项二")
    i63 = svc.add_item(d6, "c3", "抵扣分项三")
    svc.enable_debate_settlement(d6, "FUND-EDU", 2000)
    j_sun6 = svc.add_judge(d6, "孙丽")
    svc.link_judge_payee(d6, j_sun6, "P006")
    for it in (i61, i62):
        svc.add_assignments(d6, it, [j_sun6])
        svc.submit_score(d6, it, j_sun6, "A", 81)
        svc.submit_score(d6, it, j_sun6, "B", 79)
    p006 = next(r for r in svc.settlement_reconciliation(payee_ref="P006")["rows"]
                if r["fund_code"] == "FUND-EDU")
    check(p006["earned_cents"] == 4000 and p006["overpaid_cents"] == 1000
          and p006["available_cents"] == 0,
          "后续挣得 4000 先抵补 5000 多付：多付降至 1000，仍无可安排额")
    svc.add_assignments(d6, i63, [j_sun6])
    svc.submit_score(d6, i63, j_sun6, "A", 83)
    svc.submit_score(d6, i63, j_sun6, "B", 82)
    p006 = next(r for r in svc.settlement_reconciliation(payee_ref="P006")["rows"]
                if r["fund_code"] == "FUND-EDU")
    check(p006["earned_cents"] == 6000 and p006["overpaid_cents"] == 0
          and p006["available_cents"] == 1000,
          "再挣 2000 后累计后续应得 6000 抵清多付 5000，净可安排 1000 分")

    # P002 的 I002 此前失败释放了 10000 占额，其 10000 应得仍在 → 本批一并安排。
    b3 = svc.create_payment_batch("BATCH-03", ["FUND-EDU"], actor="财务小周")
    got3 = {i["payee_code"]: i["amount_cents"] for i in b3["instructions"]}
    check(got3 == {"P002": 10000, "P006": 1000},
          f"BATCH-03 只安排当前可付额：P002 失败重付 10000 + P006 抵扣后净额 1000，实际 {got3}")
    i_p002_retry = next(i for i in b3["instructions"] if i["payee_code"] == "P002")
    i_p006_net = next(i for i in b3["instructions"] if i["payee_code"] == "P006")
    svc.register_bank_receipt(i_p002_retry["instruction_no"],
                              receipt_no="RCPT-0007", success=True)
    svc.register_bank_receipt(i_p006_net["instruction_no"],
                              receipt_no="RCPT-0008", success=True)
    p006 = next(r for r in svc.settlement_reconciliation(payee_ref="P006")["rows"]
                if r["fund_code"] == "FUND-EDU")
    p002 = next(r for r in svc.settlement_reconciliation(payee_ref="P002")["rows"]
                if r["fund_code"] == "FUND-EDU")
    check(p006["earned_cents"] == 6000 and p006["paid_cents"] == 6000
          and p006["overpaid_cents"] == 0 and p006["available_cents"] == 0,
          "P006 最终应得=实付=6000，多付清零、可安排 0")
    check(p002["earned_cents"] == 10000 and p002["paid_cents"] == 10000
          and p002["failed_cents"] == 10000 and p002["available_cents"] == 0,
          "P002 首笔失败（失败台账保留 10000）后新批次成功实付 10000")
    fv = {f["fund_code"]: f for f in svc.settlement_reconciliation()["fundings"]}
    check(fv["FUND-EDU"]["paid_cents"] == 33_000
          and fv["FUND-EDU"]["remaining_cents"] == 87_000,
          "EDU 累计成功分担 33000（22000+11000），剩余额度 87000 分")

    # ====================================== 8. 产物、审计与重开核对
    banner("8. 导出对账产物与审计；关闭后用新连接重开数据库核对")
    recon = svc.settlement_reconciliation()
    dump_json(report_dir / "settlement_reconciliation.json", recon)
    dump_json(report_dir / "settlement_batches.json", svc.list_payment_batches())
    dump_json(report_dir / "settlement_events.json", svc.settlement_audit_trail())
    action_set = {e["action"] for e in svc.settlement_audit_trail()}
    check({"payee_registered", "funding_registered", "funding_quota_added",
           "debate_settlement_enabled", "judge_payee_linked",
           "payment_batch_created", "bank_receipt_registered"} <= action_set,
           "结算审计覆盖登记/追加/启用/关联/批次/回执七类动作")
    svc.close()

    svc2 = LeagueService(str(db_path), clock=clock)
    batches2 = svc2.list_payment_batches()
    check([b["batch_no"] for b in batches2] ==
          ["BATCH-TIGHT", "BATCH-TIE", "BATCH-EMPTY", "BATCH-01", "BATCH-03"],
          "重开后 5 个批次（含空批次）与生成顺序完整恢复")
    b1r = svc2.get_payment_batch("BATCH-01")
    i002r = next(i for i in b1r["instructions"] if i["instruction_no"] == "BATCH-01-I002")
    i003r = next(i for i in b1r["instructions"] if i["instruction_no"] == "BATCH-01-I003")
    check(i002r["status"] == "failed" and i002r["receipt"]["receipt_no"] == "RCPT-FAIL-0002",
          "重开后 I002 的失败指令与回执号可核对")
    check(i003r["status"] == "succeeded" and i003r["receipt"]["receipt_no"] == "RCPT-0003"
          and {s["fund_code"]: s["amount_cents"] for s in i003r["splits"]} ==
          {"FUND-EDU": 4000, "FUND-ALUM": 3000},
          "重开后 I003 成功回执与两款资金分担原样保留")
    recon2 = svc2.settlement_reconciliation()
    fv2 = {f["fund_code"]: f for f in recon2["fundings"]}
    check(fv2["FUND-EDU"]["remaining_cents"] == 87_000
          and fv2["FUND-ALUM"]["remaining_cents"] == 74_000
          and fv2["FUND-TIGHT"]["remaining_cents"] == 0
          and fv2["FUND-DORMANT"]["remaining_cents"] == 5_000,
          "重开后每笔资助款剩余额度与关闭前一致")
    p006r = next(r for r in recon2["rows"]
                 if r["payee_code"] == "P006" and r["fund_code"] == "FUND-EDU")
    check((p006r["earned_cents"], p006r["pending_cents"], p006r["paid_cents"],
           p006r["overpaid_cents"], p006r["available_cents"]) == (6000, 0, 6000, 0, 0),
          "重开后按收款人列明的应得/待回执/实付/多付/可安排额完全一致")
    # 防篡改触发器：直接删除回执被库层拒绝。
    try:
        svc2.conn.execute("DELETE FROM bank_receipts WHERE receipt_no='RCPT-0001'")
        svc2.conn.commit()
        check(False, "回执删除应被触发器阻止")
    except Exception as exc:  # noqa: BLE001
        svc2.conn.rollback()
        check("禁止删除" in str(exc), f"防篡改触发器阻止删除银行回执（{type(exc).__name__}）")
    svc2.close()

    # ====================================== 9. 多连接并发交错
    banner("9. 独立连接多线程并发创建批次：串行化等价于逐笔办理")
    conc_db = report_dir / "settlement_concurrency.db"
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(conc_db) + suffix)
        if p.exists():
            p.unlink()
    setup = LeagueService(str(conc_db))
    cc_s1 = setup.create_school("CC-S1", "并发演示一中")
    cc_s2 = setup.create_school("CC-S2", "并发演示二中")
    fc = setup.register_funding("FUND-CONC", "并发额度款", 6_000)
    conc_avails = {"CC1": 4000, "CC2": 3000, "CC3": 2000, "CC4": 1000}
    for idx, (code, rate) in enumerate(conc_avails.items(), start=1):
        did = setup.create_debate(f"CC-D{idx}", f"并发场{idx}", quorum=1, paired_quorum=1)
        setup.add_team(did, "A", cc_s1)
        setup.add_team(did, "B", cc_s2)
        it = setup.add_item(did, "core", "核心")
        setup.enable_debate_settlement(did, fc, rate)
        jid = setup.add_judge(did, f"并发评委{idx}")
        setup.register_payee(code, code)
        setup.link_judge_payee(did, jid, code)
        setup.add_assignments(did, "core", [jid])
        setup.submit_score(did, "core", jid, "A", 80)
        setup.submit_score(did, "core", jid, "B", 80)
    setup.close()

    errors = []
    outcomes = []
    barrier = threading.Barrier(8)

    def batch_worker(i):
        try:
            cs = LeagueService(str(conc_db))
            barrier.wait(timeout=15)
            b = cs.create_payment_batch(f"CC-B{i:02d}", ["FUND-CONC"])
            with threading.Lock():
                outcomes.append({"thread": i, "batch_id": b["id"],
                                 "batch_no": b["batch_no"],
                                 "instruction_count": b["instruction_count"],
                                 "total": b["total_amount_cents"],
                                 "replay": bool(b.get("idempotent_replay"))})
            cs.close()
        except Exception as exc:  # noqa: BLE001
            errors.append(f"worker {i}: {type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=batch_worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    check(not errors, f"8 线程并发建批无异常（{errors}）")
    checker = LeagueService(str(conc_db))
    all_batches = checker.list_payment_batches()
    nonempty = [b for b in all_batches if b["instruction_count"] > 0]
    empty = [b for b in all_batches if b["instruction_count"] == 0]
    expected_alloc = allocate_proportional(conc_avails, 6000)
    check(len(all_batches) == 8 and len(nonempty) == 1 and len(empty) == 7,
          f"8 个异号批次串行办理：恰好 1 个非空（拿走全部 6000 余额），其余 7 个空批次")
    winner = nonempty[0]
    winner_alloc = {i["payee_code"]: i["amount_cents"] for i in winner["instructions"]}
    check(winner_alloc == expected_alloc == {"CC1": 2400, "CC2": 1800, "CC3": 1200, "CC4": 600},
          f"获胜批次分配等于对初始可安排额的串行比例结果 {expected_alloc}，与线程调度无关")
    occ = checker.conn.execute(
        """SELECT COALESCE(SUM(s.amount_cents),0) AS c
             FROM payment_instruction_splits s
             JOIN payment_instructions i ON i.id=s.instruction_id
            WHERE s.funding_id=? AND i.status IN ('pending','succeeded')""",
        (fc,)).fetchone()["c"]
    check(occ == 6000 and checker._funding_view(fc)["remaining_cents"] == 0,
          "并发后该资助款占用合计恰为额度 6000 分，绝不超拨")

    # 4 条获胜指令由 4 条独立连接并发登记成功回执。
    receipt_errors = []
    rbarrier = threading.Barrier(4)

    def receipt_worker(inst):
        try:
            rs = LeagueService(str(conc_db))
            rbarrier.wait(timeout=15)
            rs.register_bank_receipt(inst["instruction_no"],
                                     receipt_no=f"CC-RCPT-{inst['instruction_no']}",
                                     success=True)
            rs.close()
        except Exception as exc:  # noqa: BLE001
            receipt_errors.append(f"{inst['instruction_no']}: {type(exc).__name__}: {exc}")

    rthreads = [threading.Thread(target=receipt_worker, args=(i,))
                for i in winner["instructions"]]
    for t in rthreads:
        t.start()
    for t in rthreads:
        t.join(timeout=120)
    check(not receipt_errors, f"4 连接并发登记回执无异常（{receipt_errors}）")
    final_rec = checker.settlement_reconciliation(funding_ref="FUND-CONC")
    check(all(r["status"] == "succeeded" for r in
              checker.list_payment_instructions(batch_ref=winner["batch_no"])),
          "并发回执后获胜批次 4 条指令全部 succeeded")
    # 额度 6000 < 可安排合计 10000，比例只付了 60%：实付合计 6000；
    # 各收款人仍有 earned-paid 的可安排余额合计 4000（款余额已为 0，
    # 下次建批在追加额度前会得到空分配——可安排额是收款人口径，出款另受款余额约束）。
    check(sum(r["paid_cents"] for r in final_rec["rows"]) == 6000
          and sum(r["available_cents"] for r in final_rec["rows"]) == 4000,
          "并发交错后对账：实付合计 6000，未比例覆盖的可安排余额合计 4000")
    dump_json(report_dir / "settlement_concurrency.json", {
        "batch_outcomes": outcomes,
        "winner_batch_no": winner["batch_no"],
        "expected_alloc": expected_alloc,
        "winner_alloc": winner_alloc,
        "receipt_errors": receipt_errors,
        "reconciliation_rows": final_rec["rows"],
    })
    checker.close()

    print("\n" + "=" * 78)
    print(f"  劳务费结算例子跑完：{len(CHECKS)} 项断言全部通过 ✔")
    print("=" * 78)


if __name__ == "__main__":
    try:
        main()
    except LeagueError as exc:
        print(f"\n[业务错误] {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(1)
