"""打车 Agent 的结构化数据契约（Pydantic v2）。"""
from typing import Literal, Optional
from pydantic import BaseModel, Field, ValidationInfo, field_validator

SlotStatus = Literal["missing", "unresolved", "resolved", "confirmed"]
Source = Literal["user", "default", "memory", "map"]
SlotField = Literal["departure", "destination", "departure_time", "vehicle", "price_preference", "max_price_yuan"]
ActionType = Literal[
    "ASK_USER", "SEARCH_PLACE", "LOOKUP_MEMORY",
    "PRESENT_CANDIDATES", "CONFIRM_REQUIREMENT", "CANCEL_TASK"
]


class FieldValue(BaseModel):
    value: Optional[str] = None
    source: Source = "user"
    status: SlotStatus = "missing"
    raw_text: Optional[str] = None


class PlaceValue(FieldValue):
    address: Optional[str] = None
    poi_id: Optional[str] = None
    location_type: Literal["poi", "device", "unknown"] = "unknown"
    memory_alias: Optional[str] = None


class PlaceCandidate(BaseModel):
    name: str
    address: str = ""
    poi_id: Optional[str] = None
    source: Literal["map", "memory"] = "map"


class PendingQuestion(BaseModel):
    kind: Literal["clarify", "candidates", "verify_place", "information", "final"]
    field: Optional[SlotField] = None
    text: str = ""
    candidates: list[PlaceCandidate] = Field(default_factory=list)
    page: int = 0
    version: int = 0
    memory_alias: Optional[str] = None


class SavedPlaceRequest(BaseModel):
    alias: str
    reason: Literal["new", "correction"] = "new"
    field: Literal["departure", "destination"] = "destination"


class RequirementState(BaseModel):
    intent: Literal["taxi"] = "taxi"
    departure: PlaceValue = Field(default_factory=lambda: PlaceValue(
        value="当前位置", source="default", status="resolved", location_type="device"
    ))
    destination: PlaceValue = Field(default_factory=PlaceValue)
    departure_time: FieldValue = Field(default_factory=lambda: FieldValue(
        value="现在", source="default", status="resolved"
    ))
    vehicle: FieldValue = Field(default_factory=FieldValue)
    price_preference: FieldValue = Field(default_factory=FieldValue)
    max_price_yuan: FieldValue = Field(default_factory=FieldValue)
    budget_policy: Literal["none", "hard_limit"] = "none"
    status: Literal["collecting", "confirming", "confirmed", "executing", "completed", "cancelled"] = "collecting"
    pending: Optional[PendingQuestion] = None
    saved_place_request: Optional[SavedPlaceRequest] = None
    clarifications: dict[str, str] = Field(default_factory=dict)
    version: int = 0
    confirmed_version: Optional[int] = None


class StateOperation(BaseModel):
    field: SlotField
    value: str
    evidence: str  # 本轮用户话语中的原文；不允许 LLM 编造用户意图

    @field_validator("value", mode="before")
    @classmethod
    def normalize_numeric_budget(cls, value, info: ValidationInfo):
        # JSON 数字预算与字符串预算等价；其他字段仍严格要求字符串。
        if info.data.get("field") == "max_price_yuan" and type(value) in {int, float}:
            return str(value)
        return value

    @field_validator("value", "evidence")
    @classmethod
    def nonempty(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("value/evidence 不得为空")
        return value


class PlaceReference(BaseModel):
    field: Literal["departure", "destination"]
    alias: str = Field(min_length=1)
    action: Literal["use", "update", "reject", "verify", "skip"] = "use"
    evidence: str = Field(min_length=1)


class TurnDecision(BaseModel):
    dialogue_act: Literal[
        "request", "answer", "modify", "select_candidate", "reject_candidates",
        "next_candidates", "confirm", "cancel", "unclear", "question"
    ] = "unclear"
    operations: list[StateOperation] = Field(default_factory=list)
    place_references: list[PlaceReference] = Field(default_factory=list)
    next_action: ActionType = "ASK_USER"
    target_field: Optional[SlotField] = None
    search_query: Optional[str] = None
    memory_query: Optional[str] = None
    candidate_index: Optional[int] = Field(default=None, ge=1, le=2)
    question: Optional[str] = None
    # 本轮是否在引用历史地点。该标记由 LLM 理解，不由关键字判断替代。
    reference_kind: Literal["none", "past_trip", "saved_place", "prior_turn"] = "none"


class AgentReply(BaseModel):
    reply_text: str
    status: str
    waiting_for_user: bool
    ready_for_gui: bool = False
