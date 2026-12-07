# 校际辩论联赛后端（Python + SQLite）

为每场实辩签出**可重查的胜负**：预登记两队实际辩手与多名评委、指定分项与配置数；
处理回避关联组（传递闭包）、同校整场回避、可落地分项分配、双队整数评分与成对判定、
有理数胜负、主持人签章存证、迟到回避级联作废、独立组补评、学校分别确认与全量审计。

- 仅依赖 Python 标准库（`sqlite3` / `fractions` / `dataclasses` / `json` …），Python ≥ 3.10。
- 所有历史提交只作废、不删除；签章表只追加，并有 SQLite 触发器禁止 `UPDATE/DELETE`。
- 胜负一律用 `fractions.Fraction` 比较“各项平均得分之和”，同分即并列，杜绝浮点误差。

## 快速开始

```bash
# 1) 端到端可跑例子（覆盖题目要求的五类例子，约 2 秒，51 项断言）
python3 examples/run_demo.py
# 或
./run_demo.sh
# 自定义库路径（脚本每次会重建该库）
python3 examples/run_demo.py --db /tmp/debate.db

# 2) 单元/集成测试（26 个用例，含以 python -I 子进程跑完整演示）
python3 -m unittest discover -s tests -v
```

演示产物在 `demo_output/`：

- `debate_league_demo.db`：SQLite 数据库（含 `audit_log` 全量轨迹）；
- `seals.json`：两份签章的完整快照与 sha256 摘要校验结果；
- `current_status_after_makeup.json`：补评后现行状态；
- `confirmations.json`：两所学校各自对签章 #1/#2 的确认记录。

演示脚本与测试都会自行把仓库根目录加入 `sys.path`，因此从任意工作目录运行均可。

## 需求 → 实现对照

| 题目要求 | 实现 |
| --- | --- |
| 预登记两队实际辩手、多个评委、指定分项 | `service.add_team/add_debater/add_judge/add_item`；表 `teams/debaters/judges/items` |
| 每队每项至少 N 名**独立**评委；同回避组同项只计一人 | `status.compute_status` 按闭包根节点统计独立组；分配/改派/补评均强制同项组互异 |
| 队所属学校的评委不得评这队所在整场 | `current_barred_judge_ids`（`judges.school_id` 与迟到 `affiliation` 边）；分配、改派、补评全部过滤 |
| 可落地分项分配；同评委最多评 M 项；≥P 名评委同评两队 | `assignment.solve_assignment` 回溯求解（组互异 + 容量剪枝）；`auto_assign` 落库；签章闸门核验 `paired_count` |
| 评委按指派提交一队一项整数分；同评委同项为两队都交有效分才算成对 | `submit_score`（范围/指派/重复校验）；`status` 计算成对评委交集 |
| 两队每项达配额且成对人数达标，主持人才可签章 | `chair_sign` 不满足即抛 `SigningBlocked` 并带 `blockers` |
| 各项平均之和定胜负、同分并列、有理数比较 | `scoring.average/rat/winner_of`（`Fraction`），快照存精确分数串 |
| 迟到回避可明确赛前生效；同校评委这场分全部失效 | `register_recusal_declaration(effective_from="pre_match")` → `_apply_recusal_effects` |
| 同组同项多名评委交分 → 该组该分项现有分全部无效，从其他独立组补齐 | 级联按“闭包组 × 分项”碰撞，整组作废；`arrange_makeup` 只选未触及组的新评委 |
| 关联组并入按传递闭包；其他分项不受连带 | `recusal.UnionFind/build_closure`；作废严格按 `item_id` 作用域（测试专门断言） |
| 已送出签章保持原值与时间供追溯；现行状态列作废项与是否同一胜负/需补评 | `seals` 追加 + 防改删触发器；`verdict_overview` 输出 `needs_makeup / needs_scoring / same_winner / winner_changed` |
| 历史实际提交不回绝；补评不重计回避票、未回执不当零分 | `scores` 只置 `voided`；有效分部分唯一索引；平均只认真实行；补评评委与作废评委集合不相交（演示断言） |
| 现场评委可改分配尚未提交的项；已提交健康分项保持有效 | `change_assignment`（有任何评分行即拒绝）+ `replacement_candidates` |
| 不同学校分别确认本队已看到的当前裁决 | `confirm_verdict` 限两队学校、按学校×签章留痕；表 `verdict_confirmations` |
| 为五类流程提供可跑例子 | `examples/run_demo.py` 第 1–10 节，含动态锚点与 51 项断言 |

## 演示时间线（`examples/run_demo.py`）

1. **预登记**：市第一中学（A 队·启明队，3 名辩手）vs 市第二中学（B 队·弘毅队，3 名辩手）；
   3 个分项（开篇立论 / 质询交锋 / 总结陈词，满分 100）；配置 `N=3、P=3、M=3`；8 名评委。
2. **回避登记**：赛前两条关联边（周明–吴芳、蒋勤–韩雪），闭包打印分组。
3. **分项指派**：求解器给出 3×3 方案，每项 3 人分属 3 个独立组，评委负载 ≤ 3；
   另演示一中所属评委被指派时被规则拦截。
4. **双队评分（前两项）**：按指派为两队提交整数分，打印有理数平均。
5. **现场改派**：总结陈词中未提交的蒋勤 → 候选冯丽；已提交的前两项保持齐备；
   试探改派已提交项、重复有效分均被拒绝。
6. **首次签章 #1**：三项齐备，A 队总分 `275`、B 队 `260`（有理数），A 胜；
   一中、二中分别确认 `seal#1`；三中确认被拒。
7. **迟到回避**：
   - 补报评委周明与一中的赛前隶属关系 → 周明在 construct/summary 的 4 条分全部
     `same_school_recusal` 作废；
   - 一份申报含两条边 `郑强—周明—冯丽`，按传递闭包并入大组；郑强、冯丽在
     construct 与 summary 同项均已交分 → 这两个分项中该组各 4 条分
     `recusal_group_collision` 全部作废；质询交锋零影响；
   - 触发器实测阻止 `UPDATE seals`；签章 #1 时间与快照不变；
     `verdict_overview` 给出 `needs_makeup` 与作废分项清单。
8. **补评**：`arrange_makeup` 从其他独立组挑选 6 名新评委（construct：蒋勤/陈静/褚卫；
   summary：韩雪/陈静/褚卫），安排后回执前状态仍不齐（不把空缺当 0）；
   补评双队整数分；各分项平均精确还原，总分仍为 `275 : 260`，与签章 #1 同一胜负；
   有效评委集合与作废评委集合严格不相交。
9. **签章 #2**：新序号、新时间、新摘要；两校再分别确认 `seal#2`。
10. **可重查**：关闭后用新 `LeagueService` 实例打开同一文件，重查到 2 份签章、
    4 条学校确认、44+ 条审计事件；导出 JSON 报告。

> 演示中补评分数值刻意复用了被作废分数的整数多重集，以证明“按真实提交重算可精确
> 还原平均”；生产中补评就是新评委的真实独立打分，引擎不提供任何分数复用。

## API 速览

```python
from debate_league import LeagueService

svc = LeagueService("debate.db")          # 也支持 ":memory:"
school_a = svc.create_school("SCH01", "市第一中学")
school_b = svc.create_school("SCH02", "市第二中学")
debate_id = svc.create_debate(
    "R1", "春季赛首轮", quorum=3, paired_quorum=3, max_items_per_judge=3)
team_a = svc.add_team(debate_id, "A", school_a, "一中·启明队")
team_b = svc.add_team(debate_id, "B", school_b, "二中·弘毅队")
svc.add_debater(team_a, "林知行")
item = svc.add_item(debate_id, "cross", "质询交锋")
judge = svc.add_judge(debate_id, "周明", school_a := None)  # 学校可选

# 回避：单条或一份含多边的申报（迟到可声明赛前生效）
svc.register_recusal(debate_id, ("judge", j1), ("judge", j2),
                     effective_from="pre_match", note="迟到补报")
svc.register_recusal_declaration(debate_id, [
    (("judge", j3), ("judge", jc)),
    (("judge", jc), ("judge", j4)),
], effective_from="pre_match")

svc.auto_assign(debate_id)                 # 求解并落库
svc.change_assignment(debate_id, "summary", old_judge, new_judge)  # 仅限未提交项

svc.submit_score(debate_id, "cross", judge, "A", 88)   # 整数 0..max_score
svc.submit_score(debate_id, "cross", judge, "B", 84)   # 同评委同项两队齐 → 成对

status = svc.current_status(debate_id)     # 纯重算：Fraction 平均/配额/成对/阻塞
overview = svc.verdict_overview(debate_id) # 对照最新签章：same_winner/needs_makeup...
seal = svc.chair_sign(debate_id, "钱守正") # 不满足闸门抛 SigningBlocked
svc.confirm_verdict(debate_id, school_a, "林知行", seal_ref=seal["seal_no"])

arr = svc.arrange_makeup(debate_id, "cross")   # 从其他独立组补齐指派
for slot in arr["slots"]:
    svc.submit_score(debate_id, "cross", slot["judge_id"], "A", 90, source="makeup")
    svc.submit_score(debate_id, "cross", slot["judge_id"], "B", 86, source="makeup")
seal2 = svc.chair_sign(debate_id, "钱守正")     # 新版本签章，#1 原样留存
```

## 数据库表

- `schools / debates / teams / debaters / judges / items`：赛前登记与配置；
- `recusal_links`：回避关系边（当事人可为评委/辩手/学校；`association` 关联组、
  `affiliation` 学校隶属；`effective_from` 标注赛前生效/申报时生效）；
- `assignments`：分项指派（`regular/onsite/makeup` 来源，`active/replaced` 状态）；
- `scores`：全部实际提交（`valid/voided` + 作废原因 `same_school_recusal /
  recusal_group_collision / manual`），部分唯一索引保证有效分唯一；
- `seals`：追加签章快照（`snapshot_json` 含每项有理数平均与总分、`content_digest`），
  触发器禁止改删；
- `verdict_confirmations`：学校 × 签章的分别确认；
- `audit_log`：所有关键动作与处置结果的 JSON 轨迹。

## 关键语义约定

1. **独立评委计数**：某队某分项的有效分按回避闭包根节点去重计数；级联处置后同一
   闭包组在同一分项至多保留一个组的有效分（碰撞时整组作废并补齐，而不是随意挑一人）。
2. **成对评分**：同一评委在同一分项对 A、B 两队各有一条 `valid` 分，计 1 份成对；
   签章要求每个分项成对人数 ≥ `paired_quorum`（默认等于 `quorum`）。
3. **胜负**：`队总分 = Σ_分项 Fraction(该队该分项有效分平均)`；`A==B → tie`。
4. **作废作用域**：同校回避是评委级、跨全部分项；关联组碰撞是“闭包组 × 分项”级，
   绝不连带其他分项。
5. **补评**：只新增来自未触及该分项的独立组评委；作废票不参与平均；从未提交的评委
   不产生任何分数，更不会按 0 计。
6. **签章与现行状态分离**：签章是不可变历史存证；`current_status/verdict_overview`
   永远按当前有效数据重算，两者差异通过 `seal_comparison` 显式表达。

## 目录

```
debate_league/
  __init__.py      公共导出
  errors.py        领域异常
  schema.py        建表与防篡改触发器
  recusal.py       并查集 / 传递闭包 / 分组展示
  assignment.py    可落地分配回溯求解器
  scoring.py       Fraction 平均、胜负、摘要
  status.py        现行状态重算与快照
  service.py       LeagueService 事务化应用服务
examples/
  run_demo.py      端到端可跑例子（五类流程 + 断言 + JSON 报告）
tests/
  test_debate_league.py  25 个 unittest 用例
run_demo.sh
pyproject.toml
```
