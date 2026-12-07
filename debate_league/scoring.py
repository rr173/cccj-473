"""有理数统计与摘要工具。

胜负比较一律使用 fractions.Fraction，避免浮点误差；同分即并列。
"""

import hashlib
import json
from fractions import Fraction
from typing import Iterable, Mapping, Optional


def average(values: Iterable[int]) -> Optional[Fraction]:
    values = list(values)
    if not values:
        return None
    return Fraction(sum(int(v) for v in values), len(values))


def rat(value: Optional[Fraction]) -> Optional[str]:
    """Fraction 的精确字符串，如 '257/3'；分母为 1 时显示为整数 '85'。"""
    if value is None:
        return None
    if value.denominator == 1:
        return str(value.numerator)
    return f"{value.numerator}/{value.denominator}"


def decimal4(value: Optional[Fraction]) -> Optional[float]:
    if value is None:
        return None
    return round(float(value), 4)


def winner_of(totals: Mapping[str, Fraction]) -> str:
    """返回 'A' / 'B' / 'tie'，按有理数精确比较。"""
    a = totals["A"]
    b = totals["B"]
    if a == b:
        return "tie"
    return "A" if a > b else "B"


def canonical_digest(payload) -> str:
    """对 JSON 可序列化载荷计算稳定 sha256 摘要。"""
    raw = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()
