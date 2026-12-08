"""校际辩论联赛 · 可重查胜负后端（Python + SQLite，仅标准库）。

模块划分：
- schema.py      建表与签章不可篡改触发器（含杯赛六表、场地六表、劳务费结算七表）
- recusal.py     回避关联图与传递闭包（并查集）
- assignment.py  可落地分项分配求解器（回溯 + 容量/独立组约束）
- scoring.py     Fraction 平均、胜负、摘要
- status.py      现行状态重算（配额、成对评分、作废、胜负）
- cup.py         淘汰杯赛：建杯/开赛/采用/暂停引擎/恢复/换胜者重打/查询
- venue.py       场地管理：房间/备选时段/封场/最优排场/封场修订/现场放行/清场
- settlement.py  劳务费结算：资助款/收款人关联/成对费用派生/批次比例分配/
                  指令分担/银行回执/多付抵扣/对账与并发事务
- bank.py        本地模拟银行接口（逐笔回执、脚本化成功/失败）
- service.py     LeagueService 事务化应用服务
                  （SettlementMixin + VenueMixin + CupMixin，挂接暂停引擎）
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
from .settlement import SettlementMixin, allocate_proportional
from .bank import MockBankGateway, BankResult

__version__ = "1.3.0"

__all__ = [
    "LeagueService",
    "SettlementMixin",
    "VenueMixin",
    "MockBankGateway",
    "BankResult",
    "allocate_proportional",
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
