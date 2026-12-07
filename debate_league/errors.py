"""领域错误类型。"""


class LeagueError(Exception):
    """联赛后端所有可预期业务错误的基类。"""


class ValidationError(LeagueError):
    """输入不满足业务规则（整数分越界、引用不存在、学校无权确认等）。"""


class NotFoundError(LeagueError):
    """引用的登记对象不存在。"""


class ConflictError(LeagueError):
    """与已存历史冲突（重复有效分、重复分配等）；历史记录不会被回绝或删除。"""


class AssignmentImpossible(LeagueError):
    """在给定评委、回避组与容量下不存在可落地的分项分配。"""

    def __init__(self, message, diagnostics=None):
        super().__init__(message)
        self.diagnostics = diagnostics or {}


class SigningBlocked(LeagueError):
    """配额/成对人数未满足，主持人不能签章。"""

    def __init__(self, message, blockers=None):
        super().__init__(message)
        self.blockers = blockers or []
