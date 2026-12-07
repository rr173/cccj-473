"""现行裁决状态重算。

只读地从库中重算：
* 每个分项、每队的有效整数分 → 有理数平均（作废分与未回执都不参与，
  未提交不会被当作 0 分）；
* 每个分项的成对评分人数（同一评委为两队都交过有效分）；
* 配额、成对人数是否满足；
* 所有作废分及原因；
* 全部齐备时按“各项平均之和”用 Fraction 比较胜负（同分并列）。

已签章的历史值不在此修改；签章快照单独保存在 seals 表中供追溯。
"""

from collections import defaultdict
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Dict, List, Optional

from .recusal import build_closure, party_node
from .scoring import average, decimal4, rat, winner_of


@dataclass
class ScoreEntry:
    judge_id: int
    judge_name: str
    score: int
    source: str
    group: str

    def to_json(self) -> dict:
        return {
            "judge_id": self.judge_id,
            "judge_name": self.judge_name,
            "score": self.score,
            "source": self.source,
            "recusal_group": self.group,
        }


@dataclass
class TeamItemStatus:
    side: str
    team_id: int
    school_id: int
    team_name: str
    entries: List[ScoreEntry] = field(default_factory=list)
    average: Optional[Fraction] = None
    independent_groups: List[str] = field(default_factory=list)
    independent_count: int = 0
    quota: int = 0
    quota_met: bool = False

    def to_json(self) -> dict:
        return {
            "side": self.side,
            "team_id": self.team_id,
            "school_id": self.school_id,
            "team_name": self.team_name,
            "scores": [e.to_json() for e in self.entries],
            "average_rational": rat(self.average),
            "average_decimal": decimal4(self.average),
            "independent_judges": self.independent_count,
            "independent_groups": self.independent_groups,
            "quorum": self.quota,
            "quota_met": self.quota_met,
        }


@dataclass
class ItemStatus:
    item_id: int
    code: str
    name: str
    sort_order: int
    max_score: int
    teams: Dict[str, TeamItemStatus]
    paired_judge_ids: List[int]
    paired_count: int
    paired_quorum: int
    paired_met: bool
    complete: bool
    collisions_pending: List[dict]
    voided_scores: List[dict]

    def to_json(self) -> dict:
        return {
            "item_id": self.item_id,
            "code": self.code,
            "name": self.name,
            "sort_order": self.sort_order,
            "max_score": self.max_score,
            "teams": {side: ts.to_json() for side, ts in self.teams.items()},
            "paired_judge_ids": self.paired_judge_ids,
            "paired_count": self.paired_count,
            "paired_quorum": self.paired_quorum,
            "paired_met": self.paired_met,
            "complete": self.complete,
            "collisions_pending": self.collisions_pending,
            "voided_scores": self.voided_scores,
        }


@dataclass
class StatusReport:
    debate_id: int
    debate_code: str
    debate_title: str
    quorum: int
    paired_quorum: int
    max_items_per_judge: int
    items: List[ItemStatus]
    formable: bool
    totals: Optional[Dict[str, Fraction]]
    winner_side: Optional[str]
    blockers: List[dict]

    def item_by_ref(self, ref) -> Optional[ItemStatus]:
        if isinstance(ref, int):
            return next((it for it in self.items if it.item_id == ref), None)
        return next((it for it in self.items if it.code == str(ref)), None)

    def to_snapshot(self) -> dict:
        """生成可签章/可摘要的 JSON 安全快照（有理数转精确字符串）。"""
        return {
            "debate_id": self.debate_id,
            "debate_code": self.debate_code,
            "debate_title": self.debate_title,
            "config": {
                "quorum": self.quorum,
                "paired_quorum": self.paired_quorum,
                "max_items_per_judge": self.max_items_per_judge,
            },
            "items": [it.to_json() for it in self.items],
            "totals_rational": (
                {side: rat(f) for side, f in self.totals.items()}
                if self.totals
                else None
            ),
            "totals_decimal": (
                {side: decimal4(f) for side, f in self.totals.items()}
                if self.totals
                else None
            ),
            "winner_side": self.winner_side,
            "formable": self.formable,
            "blockers": self.blockers,
        }


def compute_status(conn, debate_id: int) -> StatusReport:
    debate = conn.execute(
        "SELECT * FROM debates WHERE id = ?", (debate_id,)
    ).fetchone()
    if debate is None:
        from .errors import NotFoundError

        raise NotFoundError(f"比赛 {debate_id} 不存在")

    team_rows = conn.execute(
        "SELECT t.*, s.name AS school_name "
        "FROM teams t JOIN schools s ON s.id = t.school_id "
        "WHERE t.debate_id = ? ORDER BY t.side",
        (debate_id,),
    ).fetchall()
    teams_by_side = {r["side"]: r for r in team_rows}
    team_side_by_id = {r["id"]: r["side"] for r in team_rows}

    item_rows = conn.execute(
        "SELECT * FROM items WHERE debate_id = ? ORDER BY sort_order, id",
        (debate_id,),
    ).fetchall()

    judge_names = {
        r["id"]: r["name"]
        for r in conn.execute(
            "SELECT id, name FROM judges WHERE debate_id = ?", (debate_id,)
        )
    }

    uf = build_closure(conn, debate_id)
    quorum = debate["quorum"]
    paired_quorum = debate["paired_quorum"]

    items_status: List[ItemStatus] = []
    blockers: List[dict] = []

    for item in item_rows:
        valid_rows = conn.execute(
            """
            SELECT * FROM scores
             WHERE debate_id = ? AND item_id = ? AND status = 'valid'
             ORDER BY id
            """,
            (debate_id, item["id"]),
        ).fetchall()

        entries_by_side: Dict[str, List[ScoreEntry]] = {"A": [], "B": []}
        judge_sides = defaultdict(set)
        group_members = defaultdict(set)

        for r in valid_rows:
            side = team_side_by_id.get(r["team_id"])
            if side not in entries_by_side:
                continue
            group = uf.find(party_node("judge", r["judge_id"]))
            entry = ScoreEntry(
                judge_id=r["judge_id"],
                judge_name=judge_names.get(r["judge_id"], f"评委#{r['judge_id']}"),
                score=r["score"],
                source=r["source"],
                group=group,
            )
            entries_by_side[side].append(entry)
            judge_sides[r["judge_id"]].add(side)
            group_members[group].add(r["judge_id"])

        # 防御性检测：同一闭包组在本项仍有多名有效评委（正常情况下回避处置已
        # 把该组本项全部分作废；签章前的级联会再次执行处置）。
        collisions_pending = [
            {"recusal_group": g, "judge_ids": sorted(js)}
            for g, js in group_members.items()
            if len(js) >= 2
        ]
        for col in collisions_pending:
            blockers.append(
                {
                    "type": "group_collision_pending",
                    "item_code": item["code"],
                    "recusal_group": col["recusal_group"],
                    "judge_ids": col["judge_ids"],
                    "message": f"分项 {item['code']} 回避组 {col['recusal_group']} "
                               f"仍有多名评委有效分，需先执行回避作废",
                }
            )

        team_status: Dict[str, TeamItemStatus] = {}
        for side in ("A", "B"):
            trow = teams_by_side[side]
            entries = entries_by_side[side]
            avg = average([e.score for e in entries])
            groups = sorted({e.group for e in entries})
            met = len(groups) >= quorum and not collisions_pending
            ts = TeamItemStatus(
                side=side,
                team_id=trow["id"],
                school_id=trow["school_id"],
                team_name=trow["name"],
                entries=entries,
                average=avg,
                independent_groups=groups,
                independent_count=len(groups),
                quota=quorum,
                quota_met=met,
            )
            team_status[side] = ts
            if len(groups) < quorum:
                blockers.append(
                    {
                        "type": "quota",
                        "item_code": item["code"],
                        "item_name": item["name"],
                        "side": side,
                        "team_name": trow["name"],
                        "have_independent_judges": len(groups),
                        "need": quorum,
                        "scoring_rows": len(entries),
                        "message": f"分项「{item['name']}」{side}队"
                                   f"（{trow['name']}）独立评委 {len(groups)}/"
                                   f"{quorum}",
                    }
                )

        paired_ids = sorted(jid for jid, sides in judge_sides.items()
                            if len(sides) >= 2)
        paired_met = len(paired_ids) >= paired_quorum
        if not paired_met:
            blockers.append(
                {
                    "type": "paired",
                    "item_code": item["code"],
                    "item_name": item["name"],
                    "have_paired_judges": len(paired_ids),
                    "need": paired_quorum,
                    "message": f"分项「{item['name']}」成对评分评委 "
                               f"{len(paired_ids)}/{paired_quorum}",
                }
            )

        voided_rows = conn.execute(
            """
            SELECT id, judge_id, team_id, score, voided_at, void_reason,
                   void_group_id
              FROM scores
             WHERE debate_id = ? AND item_id = ? AND status = 'voided'
             ORDER BY voided_at, id
            """,
            (debate_id, item["id"]),
        ).fetchall()
        voided_scores = [dict(r) for r in voided_rows]

        complete = (
            team_status["A"].quota_met
            and team_status["B"].quota_met
            and paired_met
            and not collisions_pending
        )
        items_status.append(
            ItemStatus(
                item_id=item["id"],
                code=item["code"],
                name=item["name"],
                sort_order=item["sort_order"],
                max_score=item["max_score"],
                teams=team_status,
                paired_judge_ids=paired_ids,
                paired_count=len(paired_ids),
                paired_quorum=paired_quorum,
                paired_met=paired_met,
                complete=complete,
                collisions_pending=collisions_pending,
                voided_scores=voided_scores,
            )
        )

    formable = all(it.complete for it in items_status) and bool(items_status)
    totals = None
    winner_side = None
    if formable:
        totals = {
            side: sum(
                (it.teams[side].average for it in items_status),
                Fraction(0),
            )
            for side in ("A", "B")
        }
        winner_side = winner_of(totals)

    return StatusReport(
        debate_id=debate_id,
        debate_code=debate["code"],
        debate_title=debate["title"],
        quorum=quorum,
        paired_quorum=paired_quorum,
        max_items_per_judge=debate["max_items_per_judge"],
        items=items_status,
        formable=formable,
        totals=totals,
        winner_side=winner_side,
        blockers=blockers,
    )
