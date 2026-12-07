"""校际辩论联赛 · 可重查胜负后端（Python + SQLite，仅标准库）。

模块划分：
- schema.py   建表与签章不可篡改触发器
- recusal.py  回避关联图与传递闭包（并查集）
- assignment.py 可落地分项分配求解器（回溯 + 容量/独立组约束）
- scoring.py  有理数平均/求和与摘要
- status.py   现行状态重算（配额、成对评分、作废、胜负）
- service.py  LeagueService：登记/回避/指派/评分/签章/补评/学校确认/审计
"""

from .errors import (
    LeagueError,
    ValidationError,
    NotFoundError,
    ConflictError,
    AssignmentImpossible,
    SigningBlocked,
)
from .service import LeagueService
from .status import compute_status, StatusReport
from .assignment import solve_assignment
from .recusal import build_closure, UnionFind
from .cup import score_fingerprint

__version__ = "1.1.0"

__all__ = [
    "LeagueService",
    "LeagueError",
    "ValidationError",
    "NotFoundError",
    "ConflictError",
    "AssignmentImpossible",
    "SigningBlocked",
    "compute_status",
    "StatusReport",
    "solve_assignment",
    "build_closure",
    "UnionFind",
    "score_fingerprint",
]
