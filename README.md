# 校际辩论联赛后端（Python + SQLite）

为每场实辩签出**可重查的胜负**：预登记两队实际辩手与多名评委、指定分项与配置数；
处理回避关联组（传递闭包）、同校整场回避、可落地分项分配、双队整数评分与成对判定、
有理数胜负、主持人签章存证、迟到回避级联作废、独立组补评、学校分别确认与全量审计。
在此之上提供**淘汰杯赛管理**：按对阵位置建杯、接入预登记实辩开赛、采用裁决晋级、
迟报回避/分数变动驱动的暂停与恢复、换胜者子树退出重打，以及冠军的产生与暂缺。

- 仅依赖 Python 标准库（`sqlite3` / `fractions` / `dataclasses` / `json` …），Python ≥ 3.10。
- 所有历史提交只作废、不删除；签章表只追加，并有 SQLite 触发器禁止 `UPDATE/DELETE`。
- 胜负一律用 `fractions.Fraction` 比较“各项平均得分之和”，同分即并列，杜绝浮点误差。
- 杯赛状态全部落库（六张杯赛表 + 审计轨迹），重开数据库即可续办；普通单场流程沿用原入口。

## 快速开始

```bash
# 1) 单场实辩端到端例子（五类流程，约 2 秒，51 项断言）
python3 examples/run_demo.py
# 或
./run_demo.sh
# 自定义库路径（脚本每次会重建该库）
python3 examples/run_demo.py --db /tmp/debate.db

# 2) 淘汰杯赛端到端例子（建杯/开赛/采用/暂停/恢复/换胜者重打/重开续办，46 项断言）
python3 examples/run_cup_demo.py
python3 examples/run_cup_demo.py --db /tmp/cup.db

# 3) 单元/集成测试（52 个用例，含以 python -I 子进程跑两份完整演示）
python3 -m unittest discover -s tests -v
```

演示产物在 `demo_output/`：

- `debate_league_demo.db`：单场演示 SQLite 数据库（含 `audit_log` 全量轨迹）；
- `cup_demo.db`：杯赛演示数据库（含杯赛六张表与杯赛审计事件）；
- `seals.json`：两份签章的完整快照与 sha256 摘要校验结果；
- `current_status_after_makeup.json`：补评后现行状态；
- `confirmations.json`：两所学校各自对签章 #1/#2 的确认记录；
- `cup_bracket.json / cup_ready_fixtures.json / cup_final_fixture_detail.json /
  cup_events.json`：杯赛对阵树、可开赛清单、决赛台账（含退出/暂停原因）与操作先后顺序。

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
| 按位置建 2 的幂队数杯赛，首轮相邻、胜者按原位置晋级 | `create_cup` 幂校验 + `cup_fixtures` 前置对阵树；表 `cups/cup_entrants` |
| 开赛只接预登记、未用于杯赛、未交分签章且席位学校一致的实辩 | `open_cup_fixture` 五道校验；`cup_fixture_debates` 实辩全局唯一、对阵部分唯一 |
| 主持人明确采用基于当前分数的非平局裁决才晋级/夺冠 | `adopt_cup_verdict` 校验最新签章、快照指纹与现行有效分一致；平局拒绝 |
| 有效分作废/新增暂停裁决与下游，冠军可暂缺 | `refresh_cup_after_score_change` + 有效分指纹；`cup_suspensions` 起源/受影响分离 |
| 暂停期间下游不能开赛、实辩暂停收分签章，上游仍可补评 | `_fixture_blocker` 与 `_guard_cup_paused`（挂在 submit_score/chair_sign） |
| 分数未变的回避申报保持原晋级 | 指纹不变即不开暂停（`register_recusal_declaration` 后幂等刷新） |
| 同胜者恢复、下游沿用原分；换胜者整棵子树退出且永不复用 | `_restore_same_winner / _apply_winner_change`；退出实辩库级唯一约束防复用 |
| 多处暂停分别生效、一处恢复不解除另一处 | 暂停按 (origin, affected) 独立开合；恢复时按未结暂停数决定下游是否解封 |
| 查询席位来源/可用队伍/实辩/签章/暂停重打原因与操作顺序 | `cup_bracket / cup_ready_fixtures / fixture_detail / cup_fixture_events` |
| 重开数据库可继续赛务 | 杯赛状态全落库无内存缓存；`tests.test_cup.CupPersistenceTests` 专测 |
| 杯赛可跑例子与测试 | `examples/run_cup_demo.py`（46 项断言）、`tests/test_cup.py`（25 用例） |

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

## 淘汰杯赛

### 规则与状态机

- **建杯**：`create_cup(code, name, school_refs)` 按传入顺序作为对阵位置，每校一队；
  队数必须是 2 的整数次幂且 ≥4。首轮相邻两队对阵，之后相邻两场胜者按原位置进入下一轮。
- **开赛**：`open_cup_fixture(fixture_id, debate_id)` 接入一场**通过现有接口预登记、
  此前未用于任何杯赛、且未交分未签章**的实辩；实辩 A/B 两队学校须分别等于对阵两个
  可用席位；同一对阵同时只有一场 active 实辩。
- **采用裁决**：`adopt_cup_verdict(fixture_id, chair, seal_ref=None)` 只接受该场最新、
  且与当前有效分一致的非平局签章；胜者取得下一轮席位，决赛胜者成为冠军。
  平局（tie）签章只供追查，不产生晋级。
- **暂停**：已采用裁决依据的**有效分集合**发生变化（有效分作废或新增有效分，
  以 `score_fingerprint` 判定）即暂停该裁决，并沿对阵树向下游逐场传播独立暂停：
  受影响后续对阵不能开赛，其已开始的实辩暂停收分、签章与产生晋级，冠军可能暂缺。
  起源实辩本身仍可按现有规则补评。**分数未变的回避申报（指纹不变）保持原晋级。**
- **恢复（同胜者）**：基于当前分数重新签章且胜者仍是原队 → 原席位恢复，因这处暂停的
  下游实辩继续沿用原来的分数和晋级；其他来源的未结束暂停不受影响（多处分别生效）。
- **重打（换胜者）**：确认换了胜者 → 已经使用原席位开赛的实辩及沿其晋级开过的实辩
  整棵子树退出杯赛（`withdrawn`），每场由正确队伍另开一场；退出实辩的分数、签章仍可
  查询，但即使名单后来恢复原样也**不能再次用于杯赛**（`cup_fixture_debates.debate_id`
  唯一约束在库层面保证）。

### 杯赛 API 速览

```python
from debate_league import LeagueService

svc = LeagueService("cup.db")
schools = [svc.create_school(f"S{i}", f"第{i}中学") for i in range(8)]
cup_id = svc.create_cup("CUP-1", "春季淘汰杯", schools)   # 8 校 → 3 轮

svc.cup_ready_fixtures(cup_id)     # 哪些可开赛(can_open)、等裁决、必须重打(replay_required)
svc.cup_bracket(cup_id)            # 整杯：entrants/rounds/各对阵席位来源/冠军
svc.fixture_detail(fixture_id)     # 单对阵：席位来源、可用队伍、当前/历史实辩、
                                   # 曾采用签章、暂停与重打原因
svc.cup_fixture_events(cup_id)     # 杯赛审计事件，按完整操作先后顺序排列

# 开赛：先按单场流程预登记（两队/分项/评委/指派），不交分不签章
debate_id = svc.create_debate("M1", "首轮第一场", quorum=2, paired_quorum=2)
svc.add_team(debate_id, "A", school_a)
svc.add_team(debate_id, "B", school_b)
# ... add_item / add_judge / add_assignments ...
svc.open_cup_fixture(fixture_id, debate_id)

# 之后完全走现有单场入口：submit_score → chair_sign；最后由主持人采用
svc.submit_score(debate_id, "core", judge, "A", 88)
svc.submit_score(debate_id, "core", judge, "B", 80)
svc.chair_sign(debate_id, "总裁判长")
svc.adopt_cup_verdict(fixture_id, "总裁判长")

svc.cup_bracket(cup_id)["champion"]   # 生效决赛裁决的胜者；暂停/未决时为 None
```

### 杯赛表与状态

- `cups / cup_entrants`：杯赛与按位置排列的参赛学校（同杯赛每校至多一队）；
- `cup_fixtures`：淘汰树，首轮席位指向 entrant 位置，后续轮次指向前置对阵；
- `cup_fixture_debates`：对阵接入的实辩（`active/withdrawn`），实辩全局唯一不可复用，
  部分唯一索引保证同一对阵至多一场 active；
- `cup_adoptions`：每次采用一行，状态机 `effective / self_suspended /
  upstream_suspended / restored_same_winner / superseded_winner_changed /
  invalidated_downstream`，并保存采用时刻的有效分指纹；
- `cup_suspensions`：暂停的开合记录（`open/restored/withdrawn`），区分起源裁决与
  被影响裁决，天然支持“多处暂停分别生效、一处恢复不解除另一处”；
- 杯赛动作写入 `audit_log`（`cup_created / cup_fixture_opened /
  cup_verdict_adopted / cup_suspension_opened`），采用结果的 `outcome` 记录
  首次采用/同胜者恢复/换胜者/重打采用。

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
- `cups / cup_entrants / cup_fixtures / cup_fixture_debates / cup_adoptions /
  cup_suspensions`：淘汰杯赛的杯赛、参赛位置、对阵树、实辩接入、裁决采用与暂停开合；
- `audit_log`：所有关键动作与处置结果的 JSON 轨迹（杯赛动作为 `cup_*` 前缀）。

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
7. **杯赛暂停以有效分指纹为准**：`cup.score_fingerprint` 是某场实辩当前全部有效分的
   规范串；采用裁决时存档，交分/回避/签章后重算比对，只在指纹实际变化时开暂停。
8. **杯赛状态全派生、无内存缓存**：对阵能否开赛、裁决是否生效、冠军是谁，全部由
   `cup_adoptions.state` 与 `cup_suspensions` 的开合记录即时重算，进程重启后等价。
9. **退出实辩只出不进**：`cup_fixture_debates` 保留 `withdrawn` 历史行，实辩 id 全局
   唯一，单场流程仍可继续在该实辩上评分签章，但它永远不能再接入任何杯赛对阵。

## 目录

```
debate_league/
  __init__.py      公共导出
  errors.py        领域异常
  schema.py        建表与防篡改触发器（含杯赛六张表）
  recusal.py       并查集 / 传递闭包 / 分组展示
  assignment.py    可落地分配回溯求解器
  scoring.py       Fraction 平均、胜负、摘要
  status.py        现行状态重算与快照
  cup.py           淘汰杯赛：建杯/开赛/采用/暂停引擎/恢复/换胜者重打/查询
  service.py       LeagueService 事务化应用服务（继承 CupMixin，挂接暂停引擎）
examples/
  run_demo.py      单场端到端例子（五类流程 + 断言 + JSON 报告）
  run_cup_demo.py  杯赛端到端例子（46 项断言 + JSON 报告）
tests/
  test_debate_league.py  27 个 unittest 用例（含两份演示的 -I 子进程集成测试）
  test_cup.py            25 个杯赛 unittest 用例
run_demo.sh
pyproject.toml
```
