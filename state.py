"""可信需求状态：模型可以提议修改，只有校验通过后才会进入状态。"""
import re
from decimal import Decimal, InvalidOperation
from typing import Sequence

from schema import FieldValue, PlaceValue, PendingQuestion, RequirementState, StateOperation


class StateManager:
    def __init__(self):
        self.state = RequirementState()

    @staticmethod
    def normalize_price(text: str) -> str | None:
        match = re.fullmatch(r"\s*(\d+(?:\.\d{1,2})?)\s*(?:元|块钱|块)?\s*", str(text))
        if not match:
            return None
        try:
            n = Decimal(match.group(1))
        except InvalidOperation:
            return None
        if not Decimal("0") < n <= Decimal("10000"):
            return None
        return format(n.normalize(), "f")

    @staticmethod
    def _time_specific(value: str) -> bool:
        """仅作为安全兜底，语言理解仍由 LLM 负责。"""
        if value in {"现在", "马上", "立即", "立刻"}:
            return True
        # 预约时间至少应包含具体时刻；实际可预约性由打车平台检查。
        match = re.search(r"(?<!\d)(\d{1,2})\s*(?:点|:|：)\s*(\d{1,2})?(?!\d)", value)
        return bool(match and int(match.group(1)) < 24
                    and (match.group(2) is None or int(match.group(2)) < 60))

    def apply_operations(self, operations: Sequence[StateOperation], user_text: str) -> tuple[list[str], list[str]]:
        changed, rejected = [], []
        for op in operations:
            # evidence 必须真的是本轮用户话语中的连续片段；不接受模型虚构的偏好和地名。
            if op.evidence not in user_text:
                rejected.append(f"{op.field}: 缺少用户原话证据")
                continue
            field, value = op.field, op.value.strip()
            if field == "max_price_yuan":
                if value in {"不限", "不限制", "取消预算", "无上限"}:
                    new = FieldValue()
                    policy = "none"
                else:
                    price = self.normalize_price(value)
                    if price is None:
                        rejected.append("max_price_yuan: 预算必须是有效数字")
                        continue
                    new = FieldValue(value=price, source="user", status="resolved", raw_text=op.evidence)
                    policy = "hard_limit"
                if self.state.max_price_yuan == new and self.state.budget_policy == policy:
                    self.state.clarifications.pop(field, None)
                    continue
                self.state.max_price_yuan = new
                self.state.budget_policy = policy
            elif field in {"departure", "destination"}:
                old = getattr(self.state, field)
                if old.value == value and old.source == "user":
                    self.state.clarifications.pop(field, None)
                    continue
                setattr(self.state, field, PlaceValue(
                    value=value, source="user", status="unresolved",
                    raw_text=op.evidence, location_type="unknown"
                ))
            else:
                if field == "vehicle" and value in {"不限", "不限制", "取消车型限制", "无要求"}:
                    new = FieldValue()
                    if self.state.vehicle == new:
                        self.state.clarifications.pop(field, None)
                        continue
                    self.state.vehicle = new
                    changed.append(field)
                    self.state.clarifications.pop(field, None)
                    continue
                if field == "departure_time":
                    status = "resolved" if self._time_specific(value) else "unresolved"
                else:
                    status = "resolved"
                new = FieldValue(value=value, source="user", status=status, raw_text=op.evidence)
                if getattr(self.state, field) == new:
                    self.state.clarifications.pop(field, None)
                    continue
                setattr(self.state, field, new)
            self.state.clarifications.pop(field, None)
            changed.append(field)

        if changed:
            self.state.version += 1
            self.state.confirmed_version = None
            self.state.status = "collecting"
            # 修改正在候选选择中的地点，就清除陈旧候选；修改其他字段保留候选。
            if self.state.pending and (
                self.state.pending.kind == "final"
                or self.state.pending.field in changed
            ):
                self.state.pending = None
            elif self.state.pending:
                self.state.pending.version = self.state.version
        return changed, rejected

    def invalidate_place(self, field: str, user_text: str) -> None:
        if field not in {"departure", "destination"}:
            raise ValueError("仅允许撤销地点")
        setattr(self.state, field, PlaceValue(raw_text=user_text))
        self.state.version += 1
        self.state.confirmed_version = None
        self.state.status = "collecting"
        self.state.pending = None

    def require_clarification(self, field: str, text: str) -> None:
        self.state.clarifications[field] = text
        self.state.confirmed_version = None
        self.state.status = "collecting"
        self.state.pending = PendingQuestion(kind="clarify", field=field, text=text, version=self.state.version)

    def set_place_from_candidate(self, field: str, candidate, source: str = "map", memory_alias: str | None = None) -> None:
        if field not in {"departure", "destination"}:
            raise ValueError("仅允许修改地点")
        old = getattr(self.state, field)
        pending = self.state.pending
        setattr(self.state, field, PlaceValue(
            value=candidate.name, address=candidate.address,
            poi_id=candidate.poi_id, source=source, status="resolved",
            raw_text=old.raw_text, location_type="poi", memory_alias=memory_alias
        ))
        self.state.clarifications.pop(field, None)
        self.state.version += 1
        self.state.confirmed_version = None
        self.state.status = "collecting"
        if pending and pending.kind == "verify_place" and pending.field != field:
            pending.version = self.state.version
            self.state.pending = pending
        else:
            self.state.pending = None

    def ready_for_confirmation(self) -> bool:
        s = self.state
        if s.status in {"cancelled", "completed", "executing"}:
            return False
        if s.destination.status not in {"resolved", "confirmed"} or not s.destination.value:
            return False
        if s.departure.status not in {"resolved", "confirmed"}:
            return False
        if s.departure_time.status not in {"resolved", "confirmed"}:
            return False
        if s.vehicle.value and s.vehicle.status not in {"resolved", "confirmed"}:
            return False
        if s.saved_place_request or s.clarifications:
            return False
        if s.budget_policy == "hard_limit" and not s.max_price_yuan.value:
            return False
        # 尚未回答的澄清（尤其理解失败后的修改）不能被旧的完整字段绕过。
        return not (s.pending and s.pending.kind in {"candidates", "clarify", "verify_place"})

    def request_final_confirmation(self, summary: str) -> None:
        self.state.pending = PendingQuestion(kind="final", text=summary, version=self.state.version)
        self.state.status = "confirming"

    def confirm_current_version(self) -> bool:
        s = self.state
        if not s.pending or s.pending.kind != "final" or s.pending.version != s.version:
            return False
        if not self.ready_for_confirmation():
            return False
        self.state.confirmed_version = s.version
        self.state.status = "confirmed"
        self.state.pending = None
        return True

    def can_execute_gui(self) -> bool:
        return (
            self.state.status == "confirmed"
            and self.state.confirmed_version == self.state.version
            and self.ready_for_confirmation()
        )

    def cancel(self) -> None:
        self.state.status = "cancelled"
        self.state.pending = None
        self.state.confirmed_version = None

    def dump(self) -> dict:
        return self.state.model_dump()
