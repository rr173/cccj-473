"""本地模拟银行接口（仅 Python 标准库，不发起任何真实网络请求）。

财务侧的结算台账（``payment_instructions / bank_receipts``）才是付款事实；
本模块只是“银行”这一侧的本地模拟器：

* :class:`MockBankGateway.submit` 按指令编号逐笔受理，返回带回执号的
  :class:`BankResult`（成功或失败都有回执号）；
* 结果可由脚本（``script``）或显式 ``outcome`` 控制，便于演示与测试覆盖
  成功、失败、金额不符、回执重复等情形；
* :meth:`MockBankGateway.register_batch` 可以把一批指令的模拟结果逐笔
  登记进 :class:`~debate_league.service.LeagueService` 的结算台账。

真正的回执登记与全部拒绝规则（同回执重送只记一次、回执号跨指令复用拒绝、
终态指令收到不同回执拒绝、成功金额须与指令一致）在
:meth:`SettlementMixin.register_bank_receipt` 中以事务保证。
"""

from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional, Sequence

from .errors import ValidationError


@dataclass(frozen=True)
class BankResult:
    """银行对一笔指令的逐笔结果（整数分）。"""

    instruction_no: str
    receipt_no: str
    success: bool
    amount_cents: int
    payee_code: Optional[str] = None
    message: str = ""
    at: Optional[str] = None

    @property
    def outcome(self) -> str:
        return "success" if self.success else "failed"

    def to_dict(self) -> dict:
        return {
            "instruction_no": self.instruction_no,
            "receipt_no": self.receipt_no,
            "success": self.success,
            "outcome": self.outcome,
            "amount_cents": self.amount_cents,
            "payee_code": self.payee_code,
            "message": self.message,
            "at": self.at,
        }


def _instruction_field(instruction: Any, key: str) -> Any:
    if isinstance(instruction, Mapping):
        return instruction.get(key)
    return getattr(instruction, key, None)


class MockBankGateway:
    """本地模拟银行：受理指令、生成回执号、给出成功/失败结果。

    Parameters
    ----------
    receipt_prefix:
        回执号前缀（默认 ``BK-RCPT``）。
    start:
        回执序号起点。
    script:
        按指令编号脚本化结果；值可以是 ``True/False``、``"success"/"failed"``、
        或 dict（可含 ``success/outcome/receipt_no/message``）。
    clock:
        可选时钟回调，返回 ISO 时间串。
    """

    def __init__(
        self,
        *,
        receipt_prefix: str = "BK-RCPT",
        start: int = 1,
        script: Optional[Mapping[str, Any]] = None,
        clock: Optional[Any] = None,
    ) -> None:
        self.receipt_prefix = receipt_prefix
        self._seq = int(start)
        self.script: Dict[str, Any] = dict(script or {})
        self.clock = clock
        # 银行侧受理台账：指令编号 -> 指令快照；结果台账：指令编号 -> BankResult。
        self.requests: Dict[str, dict] = {}
        self.results: Dict[str, BankResult] = {}

    def _now(self) -> Optional[str]:
        return self.clock() if self.clock else None

    def next_receipt_no(self) -> str:
        no = f"{self.receipt_prefix}-{self._seq:06d}"
        self._seq += 1
        return no

    @staticmethod
    def _coerce_outcome(value: Any) -> Optional[bool]:
        if value is None:
            return None
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            text = value.strip().lower()
            if text in ("success", "ok", "succeeded", "true"):
                return True
            if text in ("failed", "fail", "failure", "error", "false"):
                return False
        raise ValidationError(f"模拟银行无法识别的结果: {value!r}")

    def _scripted(self, instruction_no: str) -> Dict[str, Any]:
        raw = self.script.get(instruction_no)
        if raw is None:
            return {}
        if isinstance(raw, Mapping):
            return dict(raw)
        return {"success": self._coerce_outcome(raw)}

    def submit(
        self,
        instruction: Any,
        *,
        outcome: Any = None,
        receipt_no: Optional[str] = None,
        message: Optional[str] = None,
    ) -> BankResult:
        """受理一笔转账指令并立即返回银行结果（本地模拟，逐笔）。

        同一指令编号重复受理时返回首次结果（银行侧幂等）；财务台账侧的
        回执幂等由服务层负责。
        """
        ino = _instruction_field(instruction, "instruction_no")
        if not ino:
            raise ValidationError("银行指令缺少 instruction_no")
        amount = _instruction_field(instruction, "amount_cents")
        if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
            raise ValidationError(f"银行指令 {ino} 金额必须为正整数分: {amount!r}")
        payee_code = _instruction_field(instruction, "payee_code")

        cached = self.results.get(str(ino))
        if cached is not None:
            return cached

        spec = self._scripted(str(ino))
        decided = self._coerce_outcome(outcome)
        if decided is None:
            decided = self._coerce_outcome(spec.get("success", spec.get("outcome")))
        if decided is None:
            decided = True  # 默认全部成功

        rcpt = receipt_no or spec.get("receipt_no") or self.next_receipt_no()
        if message is None:
            message = spec.get("message")
        if message is None:
            message = "模拟银行：转账成功" if decided else "模拟银行：指令被银行拒绝（如收款人信息有误）"

        result = BankResult(
            instruction_no=str(ino),
            receipt_no=str(rcpt),
            success=decided,
            amount_cents=amount,
            payee_code=payee_code,
            message=str(message),
            at=self._now(),
        )
        self.requests[str(ino)] = {
            "instruction_no": str(ino),
            "amount_cents": amount,
            "payee_code": payee_code,
        }
        self.results[str(ino)] = result
        return result

    def success(self, instruction: Any, *, receipt_no: Optional[str] = None,
                message: Optional[str] = None) -> BankResult:
        return self.submit(instruction, outcome=True, receipt_no=receipt_no,
                           message=message)

    def failure(self, instruction: Any, *, receipt_no: Optional[str] = None,
                message: Optional[str] = None) -> BankResult:
        return self.submit(instruction, outcome=False, receipt_no=receipt_no,
                           message=message)

    def register_batch(
        self,
        svc: Any,
        batch: Mapping[str, Any],
        *,
        fail_instruction_nos: Sequence[str] = (),
        receipt_numbers: Optional[Mapping[str, str]] = None,
        actor: str = "模拟银行逐笔回单",
    ) -> list:
        """把一个批次视图中仍为 pending 的指令逐笔送模拟银行并登记回执。

        返回服务层登记结果列表。``fail_instruction_nos`` 中的指令返回失败；
        ``receipt_numbers`` 可按指令编号指定回执号（用于构造重复/冲突场景）。
        """
        fail_set = set(fail_instruction_nos or ())
        receipt_numbers = dict(receipt_numbers or {})
        registered = []
        for inst in batch.get("instructions", []):
            if inst.get("status") != "pending":
                continue
            ino = inst["instruction_no"]
            result = self.submit(
                inst,
                outcome=(False if ino in fail_set else True),
                receipt_no=receipt_numbers.get(ino),
            )
            registered.append(
                svc.register_bank_receipt(ino, result=result, actor=actor)
            )
        return registered
