"""校际辩论联赛 · 可重查胜负后端（Python + SQLite，仅标准库）。

模块划分：
- schema.py   建表与签章不可篡改触发器（含杯赛六表与场地管理六表）
- recusal.py  回避关联图与传递闭包（并查集）
- assignment.py 可落地分项分配求解器（回溯 + 容量/独立组约束）
- scoring.py  有理数平均/求和与胜负
- status.py   现行状态重算（配额、成对评分、作废、胜负）
- cup.py      淘汰杯赛：建杯/开赛/采用/暂停引擎/恢复/换胜者重打/查询
- venue.py    场地管理：房间/备选时段/封场/最优排场/封场修订/现场放行/清场
- service.py  LeagueService 事务化应用服务（CupMixin + VenueMixin，挂接暂停引擎）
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
from .venue import VenueMixin, optimize_schedule, parse_utc

__version__ = "1.2.0"

__all__ = [
    "LeagueService",
    "VenueMixin",
    "optimize_schedule",
    "parse_utc",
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
