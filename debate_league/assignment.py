"""可落地的分项分配求解器。

约束
----
* 每个分项恰好分配 ``quorum`` 名评委（"每队每项至少需配置数目的独立评委"，
  取恰好配额作为可执行方案；签章阶段再按实际有效提交核验）；
* 同一分项内，任意两名评委不得属于同一个回避关联组（同项同组只可计一人）；
* 同一名评委在全部分项中最多承担 ``max_items_per_judge`` 项；
* 评委须已通过学校回避过滤（由调用方在 ``group_of`` / 候选列表中体现）。

规模为校联赛小数据（评委 ≤ 数十、分项 ≤ 十余），使用带组合枚举与容量
剪枝的确定性回溯即可；无解时抛出 ``AssignmentImpossible`` 并带诊断。
"""

from .errors import AssignmentImpossible


def solve_assignment(
    *,
    item_ids,
    judge_ids,
    group_of,
    quorum: int,
    max_items_per_judge: int,
):
    """求一个分配方案。

    参数
    -----
    item_ids: 有序分项 id 列表。
    judge_ids: 候选评委 id 列表（已剔除整场禁评者）。
    group_of: dict judge_id -> 回避闭包根节点（字符串）。
    quorum: 每项需要的独立评委数 N。
    max_items_per_judge: 每名评委最多评几项 M。

    返回
    ----
    dict: ``{item_id: [judge_id, ...]}``，每项长度为 quorum。
    """
    item_ids = list(item_ids)
    judge_ids = list(judge_ids)

    if quorum < 1:
        raise AssignmentImpossible("配额必须为正整数")
    if max_items_per_judge < 1:
        raise AssignmentImpossible("每名评委可评项数必须为正整数")

    diagnostics = {
        "item_count": len(item_ids),
        "judge_count": len(judge_ids),
        "quorum": quorum,
        "max_items_per_judge": max_items_per_judge,
    }

    # 快速总量剪枝：所有分项槽位总数不能超过评委总容量。
    total_slots = len(item_ids) * quorum
    total_capacity = len(judge_ids) * max_items_per_judge
    if total_slots > total_capacity:
        diagnostics["reason"] = "总槽位超过评委总容量"
        raise AssignmentImpossible(
            f"分配不可行：{len(item_ids)} 项 × 每项 {quorum} 席 = {total_slots} 席，"
            f"但 {len(judge_ids)} 名评委 × 最多 {max_items_per_judge} 项 = {total_capacity} 容量",
            diagnostics,
        )

    # 每个关联组在单项中至多贡献一人；若某组人数再多也只算一个独立席位。
    groups = {}
    for j in judge_ids:
        groups.setdefault(group_of.get(j, f"judge:{j}"), []).append(j)
    distinct_groups = len(groups)
    if distinct_groups < quorum:
        diagnostics["reason"] = "独立回避组数量少于每项配额"
        diagnostics["groups"] = {g: js for g, js in groups.items()}
        raise AssignmentImpossible(
            f"分配不可行：每项需要 {quorum} 个不同回避关联组的独立评委，"
            f"当前只有 {distinct_groups} 个独立组",
            diagnostics,
        )

    load = {j: 0 for j in judge_ids}
    assignment = {}

    def dfs(item_index: int) -> bool:
        if item_index == len(item_ids):
            return True
        item_id = item_ids[item_index]

        # 负载低、id 小的评委优先，得到确定性且均衡的方案。
        candidates = sorted(judge_ids, key=lambda j: (load[j], j))
        chosen = []
        used_groups = set()

        def enumerate_combination(start: int) -> bool:
            if len(chosen) == quorum:
                # 提交本项选择
                for j in chosen:
                    load[j] += 1
                assignment[item_id] = list(chosen)
                if dfs(item_index + 1):
                    return True
                for j in chosen:
                    load[j] -= 1
                assignment.pop(item_id, None)
                return False

            need = quorum - len(chosen)
            for k in range(start, len(candidates)):
                j = candidates[k]
                g = group_of.get(j, f"judge:{j}")
                if g in used_groups:
                    continue
                if load[j] >= max_items_per_judge:
                    continue
                # 组合内剩余位置必须还有足够候选
                if len(candidates) - k < need:
                    break
                chosen.append(j)
                used_groups.add(g)
                if enumerate_combination(k + 1):
                    return True
                used_groups.remove(g)
                chosen.pop()
            return False

        return enumerate_combination(0)

    if not dfs(0):
        diagnostics["reason"] = "回溯未找到同时满足组互异与容量的方案"
        diagnostics["final_load"] = dict(load)
        raise AssignmentImpossible(
            "分配不可行：无法在‘同项不同回避组 + 评委项数上限’下排满所有分项",
            diagnostics,
        )

    return assignment


def validate_plan_against_rules(
    *, assignment, item_ids, judge_ids, group_of, quorum, max_items_per_judge
):
    """对一个已落库/待落库方案做独立校验，返回问题列表（空列表=合规）。"""
    problems = []
    judge_set = set(judge_ids)
    load = {j: 0 for j in judge_ids}
    for item_id in item_ids:
        js = assignment.get(item_id, [])
        if len(js) != quorum:
            problems.append(f"分项 {item_id} 分配人数 {len(js)} ≠ 配额 {quorum}")
        seen_groups = set()
        for j in js:
            if j not in judge_set:
                problems.append(f"分项 {item_id} 含非候选评委 {j}")
                continue
            load[j] += 1
            g = group_of.get(j, f"judge:{j}")
            if g in seen_groups:
                problems.append(f"分项 {item_id} 中评委 {j} 与同组评委冲突")
            seen_groups.add(g)
    for j, n in load.items():
        if n > max_items_per_judge:
            problems.append(f"评委 {j} 承担 {n} 项，超过上限 {max_items_per_judge}")
    return problems
