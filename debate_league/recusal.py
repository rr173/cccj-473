"""回避关联图与传递闭包。

关联组的并入按传递闭包计算：只要存在边 a-b、b-c，则 a、b、c 同属一个
回避关联组，即使 a-c 之间没有直接申报关系。
"""

from collections import defaultdict


class UnionFind:
    """确定性根节点的并查集（小数据量，路径压缩 + 按节点序合并）。"""

    __slots__ = ("parent",)

    def __init__(self):
        self.parent = {}

    def add(self, x):
        if x not in self.parent:
            self.parent[x] = x
        return x

    def find(self, x):
        self.add(x)
        root = x
        while self.parent[root] != root:
            root = self.parent[root]
        # 路径压缩
        while self.parent[x] != x:
            nxt = self.parent[x]
            self.parent[x] = root
            x = nxt
        return root

    def union(self, a, b):
        ra = self.find(a)
        rb = self.find(b)
        if ra == rb:
            return ra
        # 用字符串/整数的自然序保证根稳定，便于日志与快照复现
        if str(ra) <= str(rb):
            self.parent[rb] = ra
            return ra
        self.parent[ra] = rb
        return rb

    def groups(self):
        """返回当前所有连通分量（每组为节点字符串集合）。"""
        buckets = defaultdict(set)
        for x in list(self.parent):
            buckets[self.find(x)].add(x)
        return list(buckets.values())


def party_node(kind: str, party_id) -> str:
    return f"{kind}:{int(party_id)}"


def build_closure(conn, debate_id: int) -> UnionFind:
    """从库中全部回避边（含迟到申报）构造该场比赛的传递闭包。"""
    uf = UnionFind()

    for row in conn.execute(
        "SELECT id FROM judges WHERE debate_id = ? ORDER BY id", (debate_id,)
    ):
        uf.add(party_node("judge", row["id"]))

    for row in conn.execute(
        """
        SELECT d.id AS id
          FROM debaters d
          JOIN teams t ON t.id = d.team_id
         WHERE t.debate_id = ?
         ORDER BY d.id
        """,
        (debate_id,),
    ):
        uf.add(party_node("debater", row["id"]))

    for row in conn.execute(
        """
        SELECT DISTINCT school_id AS id
          FROM teams
         WHERE debate_id = ? AND school_id IS NOT NULL
        """,
        (debate_id,),
    ):
        uf.add(party_node("school", row["id"]))

    for link in conn.execute(
        "SELECT * FROM recusal_links WHERE debate_id = ? ORDER BY id", (debate_id,)
    ):
        uf.union(
            party_node(link["party_a_kind"], link["party_a_id"]),
            party_node(link["party_b_kind"], link["party_b_id"]),
        )

    return uf


def closure_components(conn, debate_id: int):
    """供展示使用：返回排序后的关联组列表，每组含人物描述。"""
    uf = build_closure(conn, debate_id)
    label = {}
    for row in conn.execute(
        "SELECT id, name FROM judges WHERE debate_id = ?", (debate_id,)
    ):
        label[party_node("judge", row["id"])] = f"评委·{row['name']}"
    for row in conn.execute(
        """
        SELECT d.id, d.name FROM debaters d
          JOIN teams t ON t.id = d.team_id WHERE t.debate_id = ?
        """,
        (debate_id,),
    ):
        label[party_node("debater", row["id"])] = f"辩手·{row['name']}"
    for row in conn.execute("SELECT id, name FROM schools"):
        label[party_node("school", row["id"])] = f"学校·{row['name']}"

    result = []
    for members in uf.groups():
        if len(members) == 1:
            continue  # 孤立节点不是“关联组”
        named = sorted(label.get(m, m) for m in members)
        result.append(named)
    return sorted(result, key=lambda g: (len(g), g))
