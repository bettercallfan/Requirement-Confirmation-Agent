"""打车 Agent 的结构化数据契约（Pydantic v2）。"""
from typing import Literal, Optional
from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_validator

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
    city: Optional[str] = None
    address: Optional[str] = None
    poi_id: Optional[str] = None
    location_type: Literal["poi", "device", "unknown"] = "unknown"
    memory_alias: Optional[str] = None


class PlaceCandidate(BaseModel):
    name: str
    address: str = ""
    poi_id: Optional[str] = None
    source: Literal["map", "memory"] = "map"
    city: Optional[str] = None


class PendingQuestion(BaseModel):
    kind: Literal["clarify", "candidates", "verify_place", "information", "final"]
    field: Optional[SlotField] = None
    text: str = ""
    candidates: list[PlaceCandidate] = Field(default_factory=list)
    page: int = 0
    version: int = 0
    memory_alias: Optional[str] = None
    topic: Literal["place", "city", "gui_city"] = "place"
    confirmation_mode: Literal["open", "confirm_city"] = "open"
    proposed_city: Optional[str] = None
    proposal_query: Optional[str] = None

    @model_validator(mode="after")
    def valid_confirmation(self):
        if self.confirmation_mode == "confirm_city":
            if (self.kind != "clarify" or self.topic not in {"city", "gui_city"}
                    or self.field not in {"departure", "destination"}
                    or not self.proposed_city or not self.proposal_query):
                raise ValueError("城市确认必须绑定字段、候选城市及当前地点线索")
        elif self.proposed_city is not None or self.proposal_query is not None:
            raise ValueError("开放问题不能携带可直接确认的城市提案")
        return self


class SavedPlaceRequest(BaseModel):
    alias: str
    reason: Literal["new", "correction"] = "new"
    field: Literal["departure", "destination"] = "destination"


class ConversationNote(BaseModel):
    field: Optional[SlotField] = None
    text: str
    kind: Literal["unresolved", "rejected", "processing_failure"] = "unresolved"
    version: int = 0


class GUIVisiblePlace(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=80)
    name: str = Field(min_length=1, max_length=300)
    address: str = Field(default="", max_length=500)


class GUIOption(GUIVisiblePlace):
    address: str = Field(min_length=1, max_length=500)


class GUIPlaceHint(BaseModel):
    """A user's request for this trip, not proof of a selected phone location."""
    model_config = ConfigDict(extra="forbid")
    detail: Optional[str] = Field(default=None, min_length=1, max_length=300)
    option: Optional[GUIVisiblePlace] = None
    use_app_position: bool = False

    @model_validator(mode="after")
    def consistent(self):
        if self.use_app_position == bool(self.detail) or (self.option and self.option.name != self.detail):
            raise ValueError("位置要求必须是具体线索或接受App位置，选项须与线索一致")
        return self


class GUIQuote(BaseModel):
    model_config = ConfigDict(extra="forbid")
    vehicle: str = Field(min_length=1, max_length=200)
    min_yuan: str
    max_yuan: str
    page_text: str = ""
    service_key: str = Field(min_length=1, max_length=100)
    conditions: list[str] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def valid_amount(self):
        from decimal import Decimal, InvalidOperation
        try:
            low, high = Decimal(self.min_yuan), Decimal(self.max_yuan)
            if not low.is_finite() or not high.is_finite() or not 0 <= low <= high <= 1000000:
                raise ValueError("报价区间无效")
        except InvalidOperation as exc:
            raise ValueError("报价格式无效") from exc
        return self


class GUIQuoteAcceptance(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question_id: str = Field(min_length=1)
    requirement_version: int
    quote: GUIQuote
    evidence: str = Field(min_length=1)


class GUIQuestion(BaseModel):
    """A question backed by the paused executor's current page evidence."""
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1)
    kind: Literal["entrance", "budget", "place_detail", "quote"]
    field: Literal["departure", "destination", "max_price_yuan", "quote"]
    text: str = Field(min_length=1, max_length=1500)
    options: list[GUIVisiblePlace] = Field(default_factory=list, max_length=6)
    mode: Optional[Literal["describe", "choose", "confirm"]] = None
    current_place: Optional[GUIVisiblePlace] = None
    search_exhausted: bool = False
    quote: Optional[GUIQuote] = None
    budget_yuan: Optional[str] = None
    within_budget: Optional[bool] = None
    route_verified: bool = Field(default=True, strict=True)

    @model_validator(mode="after")
    def consistent(self):
        if self.kind == "quote":
            if self.field != "quote" or self.quote is None or self.options or self.mode or self.current_place:
                raise ValueError("报价问题必须绑定实际报价，不能包含地点选项")
            if self.budget_yuan is None:
                if self.within_budget is not None:
                    raise ValueError("没有预算不能判断预算内外")
            else:
                from decimal import Decimal, InvalidOperation
                try:
                    budget = Decimal(self.budget_yuan)
                except InvalidOperation as exc:
                    raise ValueError("预算无效") from exc
                if not budget.is_finite() or not 0 < budget <= 10000:
                    raise ValueError("预算无效")
                if self.within_budget is not (Decimal(self.quote.max_yuan) <= budget):
                    raise ValueError("报价与预算判断不一致")
            return self
        if self.quote is not None or self.budget_yuan is not None or self.within_budget is not None or self.field == "quote":
            raise ValueError("旧问题不能附带报价确认数据")
        if not self.route_verified:
            raise ValueError("只有报价问题可以单独说明行程尚未核实")
        if self.kind == "entrance":
            if self.field == "max_price_yuan" or len(self.options) < 2:
                raise ValueError("入口问题必须包含地点字段和至少两个实际选项")
            if len({o.id for o in self.options}) != len(self.options):
                raise ValueError("入口选项编号重复")
            if any(not o.address.strip() for o in self.options):
                raise ValueError("入口选项缺少地址")
        elif self.kind == "place_detail":
            if self.field == "max_price_yuan" or self.mode is None:
                raise ValueError("地点澄清必须明确字段及问题形式")
            if self.mode == "choose":
                if len(self.options) < 2 or len({o.id for o in self.options}) != len(self.options):
                    raise ValueError("地点选择需要至少两个不同页面选项")
            elif self.options:
                raise ValueError("位置补充或确认不能附带选项")
            if self.mode == "confirm" and self.current_place is None:
                raise ValueError("确认当前地点需要实际页面位置")
        elif self.field != "max_price_yuan" or self.options:
            raise ValueError("预算问题不能包含地点候选")
        if self.kind != "place_detail" and (self.mode is not None or self.current_place is not None):
            raise ValueError("旧问题不能附带地点澄清字段")
        return self


class GUIAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["choose", "change_budget", "keep_budget", "finish_preview",
                    "reject_options", "cancel", "clarify", "provide_place_detail", "use_app_position", "confirm_place",
                    "accept_quote", "reject_quote", "change_requirement"]
    option_id: Optional[str] = None
    new_budget: Optional[str] = None
    place_detail: Optional[str] = Field(default=None, min_length=1, max_length=300)
    evidence: str = ""

    @model_validator(mode="after")
    def consistent(self):
        if (self.action == "choose") != bool(self.option_id):
            raise ValueError("只有选择入口时才提供 option_id")
        if (self.action == "change_budget") != bool(self.new_budget):
            raise ValueError("只有修改预算时才提供 new_budget")
        if (self.action == "provide_place_detail") != bool(self.place_detail):
            raise ValueError("只有补充地点时才提供 place_detail")
        return self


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
    status: Literal["collecting", "confirming", "confirmed", "executing", "waiting_gui_user", "completed", "cancelled"] = "collecting"
    gui_question: Optional[GUIQuestion] = None
    gui_place_details: dict[str, GUIOption] = Field(default_factory=dict)
    gui_place_hints: dict[Literal["departure", "destination"], GUIPlaceHint] = Field(default_factory=dict)
    gui_quote_acceptance: Optional[GUIQuoteAcceptance] = None
    pending: Optional[PendingQuestion] = None
    search_cities: dict[Literal["departure", "destination"], str] = Field(default_factory=dict)
    use_app_city: bool = False
    gui_city_retry: bool = False
    pending_by_field: dict[SlotField, PendingQuestion] = Field(default_factory=dict)
    saved_place_request: Optional[SavedPlaceRequest] = None
    saved_place_requests: dict[Literal["departure", "destination"], SavedPlaceRequest] = Field(default_factory=dict)
    clarifications: dict[str, str] = Field(default_factory=dict)
    context_notes: list[ConversationNote] = Field(default_factory=list)
    unhandled_requests: list[str] = Field(default_factory=list)
    understanding_issue: Optional[str] = None
    understanding_issue_field: Optional[SlotField] = None
    version: int = 0
    confirmed_version: Optional[int] = None


class StateOperation(BaseModel):
    field: SlotField
    value: str
    evidence: str  # 本轮用户话语中的原文；不允许 LLM 编造用户意图
    place_intent: Optional[Literal["replace", "supplement", "reference"]] = None
    base_value: Optional[str] = None

    @model_validator(mode="after")
    def valid_place_intent(self):
        if self.field not in {"departure", "destination"} and (self.place_intent or self.base_value):
            raise ValueError("只有地点修改可以指定引用或补充关系")
        if self.place_intent in {"supplement", "reference"} and not self.base_value:
            raise ValueError("补充或引用地点必须绑定当前地点名称")
        return self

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


class CityProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    field: Literal["departure", "destination"]
    city: str = Field(min_length=2, max_length=30)
    place_hint: str = Field(min_length=1, max_length=200)
    evidence: str = Field(min_length=1, max_length=500)
    mode: Literal["propose", "provided"] = "propose"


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
    answer: Optional[str] = None
    answered_requests: list[str] = Field(default_factory=list, max_length=8)
    city_proposal: Optional[CityProposal] = None
    # 本轮是否在引用历史地点。该标记由 LLM 理解，不由关键字判断替代。
    reference_kind: Literal["none", "past_trip", "saved_place", "prior_turn"] = "none"


class ModelDecision(TurnDecision):
    """External wire contract; internal deterministic decisions retain defaults."""
    model_config = ConfigDict(extra="forbid")
    dialogue_act: Literal[
        "request", "answer", "modify", "select_candidate", "reject_candidates",
        "next_candidates", "confirm", "cancel", "unclear", "question"
    ]
    operations: list[StateOperation]
    next_action: ActionType

    @field_validator("question", "answer", "search_query", "memory_query")
    @classmethod
    def clean_optional_text(cls, value):
        if value is None:
            return None
        value = value.strip()
        if len(value) > 600:
            raise ValueError("回应和查询应简洁，不超过600字")
        return value or None

    @model_validator(mode="after")
    def actionable(self):
        if self.answered_requests and not self.answer:
            raise ValueError("已回应的待处理要求必须提供实际答复")
        if self.next_action == "SEARCH_PLACE":
            if self.target_field not in {"departure", "destination"}:
                raise ValueError("检索地点必须指定起点或终点")
            if not self.search_query and not any(o.field == self.target_field for o in self.operations):
                raise ValueError("检索地点缺少查询线索")
        if self.dialogue_act == "select_candidate" and self.candidate_index is None:
            raise ValueError("选择候选必须指定本页序号；无法确定时应澄清")
        if self.city_proposal and (self.dialogue_act in {"confirm", "cancel"}
                or (self.city_proposal.mode == "propose" and self.next_action != "ASK_USER")
                or self.target_field not in {None, self.city_proposal.field}):
            raise ValueError("城市提案必须先询问，不能代替最终确认或指向其他字段")
        if (self.next_action == "ASK_USER" and not self.operations and not self.place_references and not self.city_proposal
                and not self.question and not self.answer
                and self.dialogue_act not in {"confirm", "cancel", "next_candidates", "reject_candidates"}):
            raise ValueError("本轮没有有效信息、回应或具体澄清问题")
        if (self.dialogue_act == "unclear" and not self.operations and not self.place_references and not self.city_proposal
                and not self.question):
            raise ValueError("无法理解时应询问具体缺口，不能返回空壳")
        if (self.dialogue_act == "modify" and not self.operations and not self.place_references and not self.city_proposal
                and not self.question):
            raise ValueError("修改未提供新值时必须澄清具体修改内容")
        if self.next_action == "CANCEL_TASK" and self.dialogue_act != "cancel":
            raise ValueError("取消动作必须明确为取消本次任务")
        if (self.next_action == "CONFIRM_REQUIREMENT" and not self.operations and not self.city_proposal
                and not self.place_references and not self.question and not self.answer
                and self.dialogue_act not in {"confirm", "answer"}):
            raise ValueError("未理解本轮时不能沿用旧需求确认")
        return self


class AgentReply(BaseModel):
    reply_text: str
    status: str
    waiting_for_user: bool
    ready_for_gui: bool = False
