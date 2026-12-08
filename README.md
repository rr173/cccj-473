# 校际辩论联赛后端（Python + SQLite）

为每场实辩签出**可重查的胜负**：预登记两队实际辩手与多名评委、指定分项与配置数；
处理回避关联组（传递闭包）、同校整场回避、可落地分项分配、双队整数评分与成对判定、
有理数胜负、主持人签章存证、迟到回避级联作废、独立组补评、学校分别确认与全量审计。
在此之上提供**淘汰杯赛管理**：按对阵位置建杯、接入预登记实辩开赛、采用裁决晋级、
迟报回避/分数变动驱动的暂停与恢复、换胜者子树退出重打，以及冠军的产生与暂缺。

并提供**杯赛场地管理与排场**：为选定杯赛启用房间管理，录入各对阵的 UTC 备选时段
（`[起点, 终点)`）；在胜者未知时按对阵树依赖做全局最优排场（先最大化排上数、
再最小化对已通知房间/时段的改动），跨杯统筹同一房间、避让封场与重叠预约；
临时封场后受影响预约立即不可开赛，修订按“封场前最后通知”计量改动；
现场开赛在“现行预约时段内 + 房间已腾空 + 两个直接前序确已清场 + 杯赛原开赛条件
满足”时一次性接入实辩并占房，场务按实际实辩逐条确认清场；赛务与场务可经独立
连接并发办理，全部状态落库、重启可续。

最后加入**评委劳务费结算**：登记资助款与可追加拨付额度、为实辩指定唯一资助款与
每份成对评分的整数分费率、用收款人编号关联各场评委（同名按 judge 编号区分、同一人
跨场复用编号）；费用按“已关联评委在同一分项对双方都有有效分”逐份派生，常规评分与
补评同规则，迟报回避使成对失效即从应得扣除，杯赛裁决/暂停/重打不改变已发生费用；
财务按批次号选一笔或多笔资助款，逐款按可安排额比例（最大余数 + 编号字典序）分配
整数分，同一收款人跨款合成一条正金额指令并保留分担；本地模拟银行逐笔回执（幂等、
回执号唯一、金额校验、失败释放），并核对应得/待回执/实付/多付/可安排额与资助款
剩余额度；多连接交错办理等价逐笔，重开数据库完整可查。

- 仅依赖 Python 标准库（`sqlite3` / `fractions` / `dataclasses` / `json` …），Python ≥ 3.10。
- 所有历史提交只作废、不删除；签章表与银行回执表只追加，并有 SQLite 触发器禁止 `UPDATE/DELETE`。
- 胜负一律用 `fractions.Fraction` 比较“各项平均得分之和”，同分即并列，杜绝浮点误差；
  **劳务费金额一律用整数分（cents）**，比例分配用取整 + 最大余数法，全程无浮点。
- 杯赛与场地状态全部落库（杯赛六张表 + 场地六张表 + 结算十张表 + 审计轨迹），
  重开数据库即可续办；普通单场流程与未启用场地管理的杯赛沿用原入口。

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

# 3) 场地管理端到端例子（启用/录入/最优排场/封场修订/现场放行/逐条清场/
#    待排恢复/换胜者重打预约/并发不变量/重开续办，57 项断言）
python3 examples/run_venue_demo.py
python3 examples/run_venue_demo.py --db /tmp/venue.db

# 4) 劳务费结算端到端例子（资助款追加/收款人关联/成对费用/迟报扣费/补评同规则/
#    比例分配与余数裁决/多款合成指令/批次幂等/银行回执冲突/多付抵扣/重开核对/
#    多连接并发，82 项断言 + 5 份 JSON）
python3 examples/run_settlement_demo.py
# 或
./run_settlement_demo.sh --db /tmp/settlement.db

# 5) 单元/集成测试（120 个用例，含以 python -I 子进程跑四份完整演示与多线程并发用例）
python3 -m unittest discover -s tests -v
```

演示产物在 `demo_output/`：

- `debate_league_demo.db`：单场演示 SQLite 数据库（含 `audit_log` 全量轨迹）；
- `cup_demo.db`：杯赛演示数据库（含杯赛六张表与杯赛审计事件）；
- `venue_demo.db`：场地演示数据库（含房间/备选时段/预约版本链/封场影响快照/占场清场）；
- `seals.json`：两份签章的完整快照与 sha256 摘要校验结果；
- `current_status_after_makeup.json`：补评后现行状态；
- `confirmations.json`：两所学校各自对签章 #1/#2 的确认记录；
- `cup_bracket.json / cup_ready_fixtures.json / cup_final_fixture_detail.json /
  cup_events.json`：杯赛对阵树、可开赛清单、决赛台账（含退出/暂停原因）与操作先后顺序；
- `venue_schedule_overview.json / venue_closure_replan.json /
  venue_room_status.json / venue_events.json`：场地最新通知/历史/待排三桶视图、
  封场修订改动报告、房间占场状态与场地审计顺序；
- `settlement_fee_lines.json`：当前全部已关联成对费用明细（实辩/分项/评委/收款人/
  资助款/费率/两侧分 id）；`settlement_reconciliation.json`：每笔资助款额度剩余与
  每个“收款人 × 资助款”的应得/待回执/实付/失败/多付/可安排额；
  `settlement_batches.json`：全部批次、指令、资助款分担与回执；
  `settlement_events.json`：结算七类审计轨迹；`settlement_concurrency.json`：
  8 线程并发建批 + 4 连接并发回执的串行等价结果。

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
| 为选定杯赛启用场地管理、全局房间统筹所有场地杯 | `enable_venue_management / register_room / list_rooms`；表 `cup_venue_settings / venue_rooms` |
| 录入各对阵 UTC 备选时段 `[start,end)` | `add_fixture_slots`（dict 或 `(房间,起,止)`）；表 `cup_fixture_slots`，终点晚于起点校验 |
| 胜者未知时排场；下游不早于两前序排定结束；清场取实际清场时间、开赛未清场暂用原定结束 | `venue.optimize_schedule` 拓扑 DFS；前序边界 `locked_boundary`（`cleared_at` 优先，否则预约 `end_utc`） |
| 发布/修订只安排未开赛与换胜者重打对阵；已开赛安排留历史、不复用 | `schedule_cup`（`publish/revision`）；在用实辩对阵锁定排除，重打插入新版本预约 |
| 一次安排避开封场/其他杯赛现行安排/批内重叠；数量优先、同分保留原通知 | DFS 分支限界字典序目标 `(排上数最大, 改动数最小)`；冲突物含全库现行预约与未清场历史占房 |
| 排不下留待排、其未开赛下游连带不排 | 前序边界缺失即不可排；报告 `pending[].reason`（`upstream_pending/no_future_slot/...`） |
| 查询区分最新通知/历史安排/待排 | `venue_schedule_overview` 三桶 `latest_notifications / history_arrangements / pending_fixtures`；`fixture_detail()["venue"]` |
| 登记封场后受影响未开赛预约立即不可开赛；修订按封场前最后通知计改动 | `register_closure` 快照 `venue_closure_impacts`；报告 `closure_changes[].changed_since_closure` |
| 现场开赛须在现行预约时段内、房间腾空、杯赛原条件满足；一次开赛接入实辩并占房 | `venue_open_fixture`（`open_cup_fixture` 对启用杯自动路由）单事务复用 `_attach_cup_debate` + 预约转 `in_use` |
| 清场只认场务按实际实辩确认；暂停/签章/退赛/时段结束不替代；重复确认旧实辩不误清新实辩 | `confirm_debate_cleared / confirm_room_cleared` 按预约 id 单行更新、幂等；表 `venue_reservations.cleared_at` |
| 同胜者恢复沿用原实辩/预约；换胜者重打需新预约+新实辩，旧房未清场不可用 | 复用杯赛恢复/换胜者引擎；预约版本链与 `venue_reservations` 占房闸门；`test_venue.WinnerChangeReplayVenueTests` |
| 赛务/场务独立连接并发等价逐笔；重启续办；未启用杯赛原流程 | `BEGIN IMMEDIATE` + busy_timeout/WAL + 部分唯一索引；`tests/test_venue.py` 25 用例（含 6 线程并发排场、8 线程抢开同对阵、重开续办） |
| 场地可跑例子 | `examples/run_venue_demo.py`（57 项断言 + 4 份 JSON），`tests/test_venue.py` 含 `-I` 子进程演示测试 |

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

## 场地管理与排场（封场修订 + 现场放行）

### 角色与对象

- **赛务**：启用杯赛场地管理、登记全局房间、为各对阵录入备选时段、发布/修订排场、
  登记临时封场、查看最新通知/历史/待排。
- **场务**：在现场按实际实辩放行开赛、确认房间清场。
- **房间 `venue_rooms`**：全局登记（代码唯一），同一房间统筹**所有**启用场地管理的
  杯赛；跨杯预约在同一次排产中即互相避让。
- **备选时段 `cup_fixture_slots`**：赛务为每个对阵录入的候选
  `(房间, start_utc, end_utc)`，UTC 半开区间 **含起点、不含终点**；候选只是菜单，
  本身不是预约。
- **预约版本链 `venue_reservations`**：每次发布/修订为可排对阵生成一条通知版本；
  每对阵至多一条 `is_current=1`（部分唯一索引兜底）。状态机：

  ```
  notified ──修订被新通知替换──> superseded   （未开赛旧通知，历史）
          ──本次排不下撤回────> retracted     （对阵转待排，历史可查）
          ──现场放行──────────> in_use        （绑定 debate_id/link_id，占房锁定）
          ──场务按该实辩确认──> cleared       （历史安排）
  ```

  换胜者重打时，旧决赛/下游实辩的预约若已 `in_use`，修订只把它的 `is_current`
  置 0（状态仍 `in_use`，清场状态继续由该行承载），另插新版本 `notified` 预约；
  **旧已开赛安排永不移动、永不作为重打预约复用**。

### 排场规则（`schedule_cup` / `publish_cup_schedule` / `replan_cup_schedule`）

1. **可排集合**：杯赛中没有在用实辩的对阵；其中带 `withdrawn` 实辩的是“换胜者
   需重打”对阵。已有在用实辩（进行中/已决/暂停）的对阵整体锁定，不参与本次排产。
2. **候选过滤**：只取 `end_utc > 当前时钟` 的尚未结束备选时段。
3. **前序时间边界**（对阵树按轮次拓扑处理，下游有两个直接前序）：
   - 前序本次也在排产且被选中 → 取其**新预约结束**；
   - 前序已清场（其在用实辩预约有 `cleared_at`）→ 取**实际清场时间**；
   - 前序已开赛未清场 → 暂取其**原定预约结束时间**；
   - 前序未排定/无预约 → 边界缺失，下游不可排（连带待排）。
   约束为 `下游.start >= 边界`（端点相等允许）。
4. **避让物**：所有封场区间（按房间重叠）、全库所有 `is_current=1` 现行预约
   （含其他杯赛）、以及已开赛未清场但已不是最新通知的历史占房；批内选中的预约
   两两同房不重叠（半开区间端点相接不冲突）。
5. **优化目标（精确 DFS + 分支限界）**：字典序
   `(排上对阵数最大, 相对各对阵封场/上一最新通知位置的改动数最小)`。
   首次通知不算改动；数量相同且原位置仍可行时，保留原房间与时段、不新建版本。
6. **落库与报告**：单事务应用全部决定并写 `venue_schedule_published` 审计；
   返回 `scheduled_count / preserved_count / changed_count / new_count /
   pending_count / placements[] / pending[] / optimization / closure_changes[]`。

### 封场与改动基线

`register_closure(room, start, end, reason=...)` 追加封场记录，并把登记瞬间与该
区间重叠的现行预约快照写入 `venue_closure_impacts`（含封场前最后通知的房间/起止/
版本）。封场不自动改预约：受影响的未开赛预约在查询中 `closure_blocked=true`，
且 `venue_open_fixture` 立即拒绝开赛。之后赛务 `replan_cup_schedule` 时，报告与
`closure_detail` 对每处封场给出 `changed_since_closure`——始终相对**该次封场前
最后通知的位置**计量，后续修订不会改写基线。

### 现场放行与清场

`venue_open_fixture(fixture_id, debate_id, actor=...)`（对启用场地管理的杯赛，
`open_cup_fixture` 会自动路由到同一实现）在一个 `BEGIN IMMEDIATE` 事务内依次校验：

1. 对阵有现行 `notified` 预约且未开过赛；
2. 当前 UTC 时钟落在 `[start_utc, end_utc)` 内；
3. 预约区间不与任何封场重叠；
4. 该房间没有 `opened_at 非空且 cleared_at 为空` 的占房（**房间已经腾空**）；
5. 两个直接前序的在用实辩均有对应预约且已 `cleared_at`（**前序确已清场**）；
6. 杯赛原有开赛条件全部满足（实辩未接入过杯赛、未交分未签章、上游已决未暂停、
   A/B 学校与席位一致、同对阵无在用实辩）——复用
   `CupMixin._attach_cup_debate` 的全部校验与 `cup_fixture_debates` 写入。

通过后同一事务把预约置 `in_use` 并回写 `debate_id/link_id/opened_at`：
**一次开赛既接入实辩也占用房间**。

`confirm_debate_cleared(debate_id, actor=...)` /
`confirm_room_cleared(reservation_id=..., debate_id=...)` 只更新指定预约行
（`cleared_at/cleared_by/state='cleared'`），重复确认幂等返回
`idempotent_repeat=true`。暂停收分/签章、裁决采用、退赛退出、预约时间结束都
**不会**写入清场；因此重复确认旧实辩绝不会释放之后进入同一房间的新实辩——
清场严格按实际实辩逐条绑定。

### 并发与持久化

- 每个 `LeagueService` 持有独立 SQLite 连接；连接设置 `busy_timeout=30s`、
  库文件使用 WAL；场地写方法以 `BEGIN IMMEDIATE` 立即取写锁并对锁竞争重试，
  多连接并发的排场/封场/放行/清场等价于逐笔办理（测试含 6 线程并发修订、
  8 线程抢开同一对阵恰好一场成功）。
- 预约、版本链、封场快照、占场与清场时间全部在库；无任何内存缓存。关闭后用
  新 `LeagueService(db_path)` 重开，`venue_schedule_overview / room_status /
  fixture_detail["venue"]` 可直接续办（见 `VenuePersistenceAndConcurrencyTests`
  与 `run_venue_demo.py` 第 7 节）。
- 未启用场地管理的杯赛不写任何场地表，`open_cup_fixture` 走原有五校验流程，
  行为与旧版本完全一致。

### 场地 API 速览

```python
from debate_league import LeagueService

svc = LeagueService("venue.db")
room_a = svc.register_room("A-HALL", "辩论 A 厅")          # 全局房间
cup_id = svc.create_cup("CUP-2026", "春季杯", schools)
svc.enable_venue_management(cup_id, actor="赛务主管")

# 赛务录入备选时段（dict 或元组；时间为 UTC ISO，Z 或 +00:00 均可）
svc.add_fixture_slots(fixture_id, [
    {"room_code": "A-HALL", "start": "2026-12-07T02:00:00Z",
     "end": "2026-12-07T03:00:00Z"},
    ("B-HALL", "2026-12-07T02:00:00+00:00", "2026-12-07T03:00:00+00:00"),
])
plan = svc.schedule_cup(cup_id)        # 发布/修订同一引擎；别名 publish_cup_schedule
plan = svc.replan_cup_schedule(cup_id)  # 封场后修订（改动基线=封场前最后通知）

# 封场
closure = svc.register_closure("A-HALL", "2026-12-07T02:00:00Z",
                              "2026-12-07T05:00:00Z", reason="临时封场")
svc.closure_detail(closure["closure_id"])

# 场务现场放行（也可直接调 svc.open_cup_fixture，启用杯会自动路由）
svc.venue_open_fixture(fixture_id, debate_id, actor="现场放行员")
svc.confirm_debate_cleared(debate_id, actor="场务老周")

# 查询三桶视图 / 房间状态 / 场地审计
svc.venue_schedule_overview(cup_id)   # latest_notifications / history_arrangements / pending_fixtures
svc.room_status("A-HALL")             # vacant / active_occupancies / current_reservations
svc.venue_cup_events(cup_id)
svc.fixture_detail(fixture_id)["venue"]
```

## 劳务费结算（资助款 · 收款人 · 批次 · 银行回执 · 对账）

财务给评委发劳务费的完整闭环，全部金额为**整数分**，银行由本地
`debate_league.bank.MockBankGateway` 模拟（无网络）。结算能力以
`SettlementMixin` 挂在同一个 `LeagueService` 上，与赛务/杯赛/场地共用连接、
审计与 SQLite 库；不依赖杯赛或场地是否启用。

### 角色与对象

- **资助款 `funding_sources`**：一笔经费来源（代码唯一），`quota_cents` 为累计
  拨付额度；初始额度与每次追加各写一行 `funding_quota_grants` 台账（只追加）。
  某款的**成功指令分担 + 待回执指令分担**都占用额度，失败回执释放全部占额。
- **收款人 `payees`**：财务侧编号 `payee_code` 全局唯一，是比例分配余数并列时的
  字典序裁决键；同一自然人参加多场实辩时，把各场的评委登记行关联到同一编号。
- **实辩结算配置 `debate_settlements`**：一场实辩至多一条，指定**一笔**资助款与
  **每份成对评分费率 `rate_cents`**（整数分）。启用后资助款/费率保留：相同参数
  重入幂等，改选一律拒绝；评分已完成的“已有实辩”也可随时启用，费用按当前有效
  成对分派生。
- **评委关联 `judge_payee_links`**：按 `judges.id`（评委编号）关联收款人，
  `UNIQUE(judge_id)`——同名评委（尤其跨场同名）按编号区分；重复关联同一收款人
  幂等，改关联他人拒绝；未关联评委随时可补登记。
- **费用单位（纯派生）**：某已关联评委在某分项对 A、B 两队各有一条 `valid` 分
  （部分唯一索引保证每队每评委每分项至多一条有效分）即挣**一份**，金额=该实辩
  费率；`original` 常规评分与 `makeup` 补评同规则；只交一队分、从未交分不产生
  费用。迟报回避（同校隶属或关联组碰撞）使任一侧有效分作废后，该成对单位立即从
  当前应得消失；**杯赛裁决、暂停、换胜者重打状态完全不参与费用计算**。
- **批次 `payment_batches` + `payment_batch_fundings`**：批次号业务唯一，一次选
  一笔或多笔资助款，逐款独立结算。
- **指令 `payment_instructions` + `payment_instruction_splits`**：一个批次 × 一个
  收款人至多一条**正金额**指令（`UNIQUE(batch_id,payee_id)`），金额为其在各所选
  资助款下分配额之和；splits 逐款保留承担金额，生成后由触发器禁止改/删。
- **回执 `bank_receipts`**：一条指令至多一条终态回执，`receipt_no` 全局唯一，
  表与触发器只追加。

### 出款分配规则（`create_payment_batch`）

对批次中的每笔资助款 `F`，在同一个 `BEGIN IMMEDIATE` 事务内按当前已提交状态计算：

1. 款余额 `balance_F = quota_F − Σ(该款 splits 中指令状态为 pending/succeeded 的金额)`；
2. 收款人的可安排额
   `avail_PF = max(0, 当前应得_PF − 已成功转账_PF − 待回执_PF)`；
   当前应得是该收款人关联的全部有效成对费用单位按各实辩费率求和（随回避/补评实时变化）；
3. 若 `balance_F ≥ Σ avail`：每个收款人安排全部可安排额（`mode=full`）；
4. 否则（`mode=proportional`）按可安排额比例分 `balance_F` 个整数分：
   每人先取 `floor(avail_i·B / Σavail)`，余下的分按小数余数
   `(avail_i·B) mod Σavail` 从大到小各补 1 分；余数相同按 `payee_code`
   字典序升序优先（纯函数 `allocate_proportional`，单测覆盖经典
   `1000/2000/3000 分对 100 分余额 → 17/33/50` 与并列裁决）；
5. 各款分配按收款人汇总：同一收款人在本批跨款的正分配合成**一条**指令，
   splits 保留每款金额；零分配收款人不生成指令；所有款都无可付额时生成
   **空批次**（`is_empty=1`，批次行与审计保留）。

**批次幂等**：`(batch_no, 所选资助款 id 集合)` 相同的重送（无论传入顺序、
无论回执状态如何变化）取回原批次视图并标 `idempotent_replay=True`，不新增
指令；同批次号改选不同资助款集合立即 `ConflictError`。

指令与分担在生成时固定：待回执期间即使应得因回避/补评变化，已生成指令仍继续
按 splits 占用额度与收款人口径，不会被改写。

### 银行回执规则（`register_bank_receipt` + `MockBankGateway`）

本地模拟银行 `MockBankGateway` 按指令编号逐笔受理，返回带全局唯一回执号的
`BankResult(success/receipt_no/amount_cents/...)`，支持脚本化成功/失败
（`script={instruction_no: {"success": False, ...}}`）与
`register_batch(svc, batch_view, fail_instruction_nos=...)` 批量逐笔登记。
服务端在写事务内强制执行：

- 成功回执的金额（若银行带回）必须与指令金额一致，否则 `ValidationError` 且
  事务回滚、指令保持 `pending`；
- 成功 → 指令 `succeeded`，实付按原 splits 归入各资助款（对账时由
  succeeded splits 派生 `paid_cents`）；失败 → 指令 `failed`，其全部 splits
  不再计入占用（释放额度）；
- 同一指令 + 同一回执号 + 同一结果的重送只记一次（`idempotent_repeat=True`）；
- 同一回执号用于不同指令 → `ConflictError`（库层 `receipt_no UNIQUE` 兜底）；
- 已有终态的指令收到不同回执号或不同结果 → `ConflictError`
  （库层 `bank_receipts.instruction_id UNIQUE` 与防改删触发器兜底）。

### 对账与多付抵扣（`settlement_reconciliation` / `payee_report`）

`settlement_reconciliation()` 返回：

- `fundings[]`：每笔资助款的 `quota_cents / granted_cents / pending_cents /
  paid_cents / occupied_cents(=pending+paid) / remaining_cents(=quota−occupied) /
  earned_cents`；
- `rows[]`：每个“收款人 × 资助款”组合（含已关联但当前零费用的组合）的
  `earned_cents 应得 / pending_cents 待回执 / paid_cents 实付 / failed_cents /
  overpaid_cents 多付 = max(0, paid−earned) / available_cents 可安排 =
  max(0, earned−paid−pending)`；
- `payee_totals[]`：按收款人汇总（多付与可安排严格按同一资助款口径逐款计算后
  再加总，**绝不跨款净额抵扣**）；以及批次/指令状态计数。

多付抵扣语义：某款下实付超过当前应得的差额列多付；由于可安排额公式对
`应得−实付−待回执` 取零下限，只有该收款人在**同一笔资助款**下之后新挣得的
费用（新成对评分/新启用实辩）会先把 `earned` 抬过 `paid`，多付随之缩小直至
清零，超出部分才成为可安排额。演示第 7 节给出“付 5000 → 回避作废 →
多付 5000 → 同款后续挣 4000（多付 1000）→ 再挣 2000（净可安排 1000）→
新批次只付 1000”的完整时间线。

### 并发与持久化

- 所有结算写方法（登记、追加额度、启用、关联、建批、回执）都在
  `BEGIN IMMEDIATE` 事务内完成“读当前态 → 计算 → 落库 → 审计 → 提交”，
  并对锁竞争重试；与其他连接上的评分提交/回避处置/回执按 SQLite 写锁串行化，
  交错办理的结果等价于某一种逐笔办理顺序。`tests/test_settlement.py` 含
  8 线程抢同批次号、6 线程异号抢 6000 分稀缺额度（获胜批次分配恒等于串行
  比例结果）、6 线程同回执重送、4 回执 + 1 回避作废混合交错等用例。
- 全部状态落库、无内存缓存；关闭后用新 `LeagueService(db_path)` 重开，
  `list_payment_batches/get_payment_batch` 可核对原指令、splits 与回执，
  `settlement_reconciliation` 可核对额度剩余与五栏金额。WAL + `busy_timeout`
  支持多连接并发。

### 结算 API 速览

```python
from debate_league import LeagueService, MockBankGateway, allocate_proportional

svc = LeagueService("settle.db")

# 1) 资助款与拨付额度（可追加）；收款人编号
edu = svc.register_funding("FUND-EDU", "市教育局劳务费专项", 100_000)  # 初始 1000 元=100000 分
svc.add_funding_quota("FUND-EDU", 20_000, actor="财务主管")          # 追加 200 元
svc.register_payee("P001", "王建国", account_ref="6222…")            # 收款人编号（字典序裁决键）

# 2) 为需要结算的实辩指定一笔资助款与每份成对评分费率（分）；已有实辩也可启用
svc.enable_debate_settlement(debate_id, "FUND-EDU", rate_cents=5000)
svc.link_judge_payee(debate_id, judge_id, "P001")   # 同名评委按 judge_id 区分
svc.list_unlinked_judges(debate_id)                  # 尚未关联收款人的评委 + 预估费用
svc.unlinked_fee_units(debate_id)                    # 尚未关联收款人的成对费用

# 3) 费用追溯：每条对应 实辩 × 分项 × 评委 的当前有效成对费用
svc.list_fee_lines(debate_id=..., payee_ref="P001", funding_ref="FUND-EDU")
svc.debate_settlement_overview(debate_id)

# 4) 批次：批次号 + 一笔/多笔资助款；同号同集合重送取回原批次（含空批次）
batch = svc.create_payment_batch("BATCH-20261207-01", ["FUND-EDU", "FUND-ALUM"])
for ins in batch["instructions"]:                    # 同一收款人一条正金额指令
    print(ins["instruction_no"], ins["payee_code"], ins["amount_cents"],
          [(s["fund_code"], s["amount_cents"]) for s in ins["splits"]])

# 5) 本地模拟银行逐笔回执，再登记进台账（也可直接传 receipt_no/success）
bank = MockBankGateway(receipt_prefix="RCPT")
result = bank.success(batch["instructions"][0], receipt_no="RCPT-0001")
svc.register_bank_receipt(batch["instructions"][0]["instruction_no"], result=result)
# 失败：bank.failure(ins, receipt_no="RCPT-F1") → 登记后释放占额
# 便捷：bank.register_batch(svc, svc.get_payment_batch("BATCH-…"),
#                        fail_instruction_nos=["BATCH-…-I002"])

# 6) 重开后对账
svc.settlement_reconciliation()          # fundings + rows(五栏) + payee_totals
svc.payee_report("P001")                # 单个收款人：对账行 + 费用明细 + 全部指令
svc.list_payment_batches()
```

语义别名：`register_funding_source / enable_settlement /
configure_debate_settlement / link_judge_to_payee / create_settlement_batch /
generate_payment_batch / create_batch / register_bank_result /
record_bank_receipt / settlement_report / finance_reconciliation /
reconcile_settlement` 均为上述规范方法的同实现别名。

### 需求 → 实现对照（劳务费结算）

| 题目要求 | 实现 |
| --- | --- |
| 登记资助款及拨付额度（可追加） | `register_funding(quota_cents=)` + `add_funding_quota`；表 `funding_sources/funding_quota_grants` 追加台账 |
| 实辩指定一笔资助款 + 每份成对评分费率；启用后保留原配置 | `enable_debate_settlement` 幂等/改选拒绝；表 `debate_settlements`（`debate_id` 主键） |
| 用收款人编号关联该场评委；同名按编号区分；未关联可补登记 | `register_payee` + `link_judge_payee(judge_id→payee_code)`；`list_unlinked_judges`；`judge_payee_links.UNIQUE(judge_id)` |
| 同一人多场实辩、一笔转账多款分担 | 同一 `payee_code` 关联多场 judge 行；指令 `UNIQUE(batch_id,payee_id)` + `payment_instruction_splits` |
| 已关联评委同分项对双方有效分挣一份；常规/补评同规则 | `FEE_UNIT_SQL` 双队 valid 自连接，不滤 `source`；`list_fee_lines` 可追溯实辩/分项 |
| 迟报回避使成对失效即扣费 | 费用纯派生，`scores.status='voided'` 后成对 JOIN 消失；`settlement_reconciliation` 实时重算 |
| 杯赛裁决/暂停/重打不改变已发生费用 | 费用查询不读任何杯赛/场地表；`test_cup_*` 集成用例覆盖采用→暂停→作废并存 |
| 查当前费用对应的实辩和分项；查尚未关联收款人的费用 | `list_fee_lines` / `unlinked_fee_units` / `debate_settlement_overview` |
| 批次号选一笔或多笔资助款，逐款结算 | `create_payment_batch(batch_no, funding_refs)`；`payment_batch_fundings` |
| 可安排额=该款下当前应得−已成功−待回执，下限 0 | `settlement_reconciliation` 与建批内同一公式 `max(0, earned−paid−pending)` |
| 成功与待回执都占用拨付额度 | `_funding_view.occupied_cents = pending+succeeded splits`；失败不计 |
| 余额足够全额；不足按可安排额比例整数分，取整后余数大者优先，余数同按收款人编号字典序 | `allocate_proportional`（floor + 最大余数 + `(-remainder, payee_code)`），纯函数单测 + 库内集成 |
| 同批次同一收款人合成一条正金额指令，保留各款金额 | 跨款 `combined[payee]` 汇总 → 单指令 + splits；零分配不出指令；CHECK `amount_cents>0` |
| 同号同资助款重送取回原批次（含空批次）；同号改选拒绝 | 批次事务内按 `batch_no` + 资助款 id 集合比较；`BATCH-EMPTY` 与 8 线程同号竞态测试 |
| 指令与分担待回执期间固定，应得变化仍占额 | 指令/splits 插入后只允许 `status` 终态迁移；触发器禁改金额/编号、禁删 |
| 银行本地接口按指令编号逐笔返回带回执号成败；成功金额一致；实付归入原分担；失败释放 | `bank.MockBankGateway/BankResult` + `register_bank_receipt`；成功派生 paid splits，失败移出占用 |
| 同回执重送只记一次；回执号跨指令/终态异回执拒绝 | 事务内三重检查 + `bank_receipts` 两个 UNIQUE + 防改删触发器；专项测试 |
| 已实付超过当前应得列多付，只用同收款人同一款之后挣得抵扣 | `overpaid=max(0,paid−earned)` 逐 payee×funding；可安排公式天然实现后续费用先抵补；重开时间线测试 |
| 重开核对原指令/回执、每款剩余额度、按收款人五栏 | `list_payment_batches/get_payment_batch` + `settlement_reconciliation`；持久化测试与演示第 8 节 |
| 批次/评分/回执跨连接交错符合逐笔结果 | 结算写事务 `BEGIN IMMEDIATE` + 重试 + SQLite 锁串行；4 个并发测试（含混合交错） |
| 本地接口、示例、测试交付 | `debate_league/settlement.py`、`debate_league/bank.py`、`examples/run_settlement_demo.py`（82 断言）、`tests/test_settlement.py`（42 用例）、`run_settlement_demo.sh` |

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
- `venue_rooms / cup_venue_settings / cup_fixture_slots / venue_closures /
  venue_closure_impacts / venue_reservations`：全局房间、杯赛场地开关、对阵备选时段、
  封场及其封场前通知快照、预约版本链（兼占场与清场台账）；现行预约部分唯一索引、
  未清场占场部分索引等在 `schema.py` 中定义；
- `payees / funding_sources / funding_quota_grants / debate_settlements /
  judge_payee_links / payment_batches / payment_batch_fundings /
  payment_instructions / payment_instruction_splits / bank_receipts`：劳务费结算
  七类十张表——收款人编号、资助款与额度追加台账、实辩结算配置（一款一费率）、
  评委→收款人关联、批次与批次所选资助款、转账指令（一批一收款人一条正金额）、
  指令的资助款分担、银行终态回执（回执号与指令均唯一）；指令金额/编号/分担与
  回执另有防改删触发器；
- `audit_log`：所有关键动作与处置结果的 JSON 轨迹（杯赛动作为 `cup_*` 前缀，
  场地动作为 `venue_*` 前缀，结算动作为 `payee_* / funding_* /
  debate_settlement_* / judge_payee_linked / payment_batch_created /
  bank_receipt_registered`）。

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
10. **时段一律 UTC 半开区间**：输入可写 ISO `Z`/偏移，落库规范化为 `+00:00`；
    `[start,end)` 端点相接不算重叠，“尚未结束”指 `end > 当前时钟`。
11. **排场是全局字典序最优**：一次排产同时决定该杯全部可排对阵，先最大化排上数，
    再最小化相对上一最新通知（封场修订时即封场前最后通知）的位置改动；精确 DFS
    分支限界求解，规模受对阵数与候选数约束（16 队 15 对阵 × 6 候选实测约 0.17s）。
12. **前序边界三态**：已清场取 `cleared_at` 实际时间；已开赛未清场暂取预约原定
    结束；未排定则下游不可排。现场开赛闸门独立再查“前序确已清场”，计划时间不能
    替代实际清场。
13. **预约版本只追加、状态可迁移**：最新通知每对阵至多一条；旧通知被替换转
    `superseded`、排不下撤回转 `retracted`、开赛转 `in_use`、清场转 `cleared`；
    已开赛行锁定不可移动，换胜者重打必须新建预约与实辩。
14. **清场逐条绑定实际实辩**：只有场务确认写 `cleared_at`；暂停/签章/退赛/时段结束
    都不清场；确认按预约/实辩 id 单行生效，重复确认旧实辩是幂等 no-op，绝不影响
    之后入场的其他实辩。
15. **并发等价串行、状态全落库**：场地写事务 `BEGIN IMMEDIATE` 串行化 +
    `busy_timeout` 重试 + 库级部分唯一索引兜底；两个 `LeagueService` 连接可分别
    属于赛务与场务线程/进程，重启后从 `venue_reservations` 的 `in_use/cleared`
    状态继续。未启用场地管理的杯赛不经过任何场地闸门。
16. **劳务费一律整数分、费用纯派生**：费率、额度、指令、分担、回执金额全部是
    `INTEGER` 分；一份费用 = 已关联评委在同一分项对 A/B 各有一条 `valid` 分，
    常规与补评同规则；回避作废即从当前应得消失，杯赛/场地状态对费用不可见。
17. **可安排额与额度占用是两个口径**：收款人可安排额
    `max(0, 应得−成功实付−待回执)`；资助款余额
    `额度−(成功分担+待回执分担)`，失败释放。建批先按款余额对各收款人可安排额
    做全额或最大余数比例分配，再把同收款人跨款分配合成一条指令并固定分担。
18. **批次幂等以“批次号 + 资助款集合”为键**：重送取回原批次（含空批次与已回执
    批次的当前视图），同号改选资助款拒绝；指令/分担生成后不可改删，待回执期间
    应得变化不影响已固定占额。
19. **回执三重一致性**：成功金额须等于指令；同指令同回执同结果重送幂等；
    回执号全局唯一、终态指令只接受同一回执——跨指令复用回执号或终态异回执一律
    拒绝；成功按原 splits 归入各资助款实付，失败释放全部占额。
20. **多付按“收款人 × 同一资助款”抵扣**：`多付=max(0, 实付−当前应得)`；
    之后在同一笔资助款下新挣的费用先抵补多付，净额超过已付/待回执的部分才成为
    新的可安排额；不同资助款之间不净额互抵。
21. **结算并发同样等价逐笔**：结算写事务 `BEGIN IMMEDIATE` 内完成计算与落库，
    与评分/回避/回执的其他连接按写锁串行；重开库后所有台账与五栏对账即时可重算。

## 目录

```
debate_league/
  __init__.py      公共导出（含 VenueMixin / SettlementMixin / MockBankGateway /
                   allocate_proportional / optimize_schedule / parse_utc）
  errors.py        领域异常
  schema.py        建表与防篡改触发器（含杯赛六张表、场地六张表、结算十张表）
  recusal.py       并查集 / 传递闭包 / 分组展示
  assignment.py    可落地分配回溯求解器
  scoring.py       Fraction 平均、胜负、摘要
  status.py        现行状态重算与快照
  cup.py           淘汰杯赛：建杯/开赛/采用/暂停引擎/恢复/换胜者重打/查询
  venue.py         场地管理：房间/备选时段/封场/最优排场 DFS/封场修订/
                   现场放行/按实辩清场/三桶查询/并发事务
  settlement.py    劳务费结算：资助款额度台账/收款人关联/成对费用派生/
                   最大余数比例分配/批次幂等/指令与多款分担/银行回执规则/
                   多付抵扣/五栏对账/并发事务与语义别名
  bank.py          本地模拟银行：BankResult / MockBankGateway（脚本化成败、
                   回执号生成、register_batch 逐笔登记）
  service.py       LeagueService 事务化应用服务
                   （SettlementMixin + VenueMixin + CupMixin，挂接暂停引擎）
examples/
  run_demo.py          单场端到端例子（五类流程 + 断言 + JSON 报告）
  run_cup_demo.py      杯赛端到端例子（46 项断言 + JSON 报告）
  run_venue_demo.py    场地端到端例子（57 项断言 + 4 份 JSON 报告）
  run_settlement_demo.py 劳务费结算端到端例子（82 项断言 + 5 份 JSON 报告 +
                         8 线程并发建批/4 连接并发回执）
tests/
  test_debate_league.py  27 个 unittest 用例（含两份演示的 -I 子进程集成测试）
  test_cup.py            26 个杯赛 unittest 用例
  test_venue.py          25 个场地 unittest 用例（优化器/封场/放行/清场/
                         换胜者重打/持久化/多线程并发/演示子进程）
  test_settlement.py     42 个结算 unittest 用例（分配算法/费用派生/回避扣费/
                         批次幂等与比例/回执冲突/多付抵扣/重开持久化/
                         杯赛共存/4 组多连接并发/演示 -I 子进程）
run_demo.sh / run_venue_demo.sh / run_settlement_demo.sh
pyproject.toml
```
