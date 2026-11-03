"""可信需求状态：模型可以提议修改，只有校验通过后才会进入状态。"""
import re
from decimal import Decimal, InvalidOperation
from typing import Sequence

from schema import CityProposal, ConversationNote, FieldValue, GUIAnswer, GUIQuestion, GUIOption, GUIPlaceHint, GUIQuoteAcceptance, PlaceValue, PendingQuestion, RequirementState, StateOperation


class StateManager:
    def __init__(self):
        self.state = RequirementState()

    def remember_pending(self) -> None:
        p = self.state.pending
        if p and p.field and p.kind in {"clarify", "candidates", "verify_place"}:
            self.state.pending_by_field[p.field] = p

    def set_pending(self, question: PendingQuestion) -> None:
        self.remember_pending()
        self.state.pending = question
        self.remember_pending()
        request = self.state.saved_place_requests.get(question.field)
        if request:
            self.set_saved_place_request(request)

    def complete_pending(self, field: str) -> None:
        self.state.pending_by_field.pop(field, None)
        if self.state.pending and self.state.pending.field == field:
            self.state.pending = None

    def restore_pending(self) -> PendingQuestion | None:
        s = self.state
        if s.pending and s.pending.kind in {"clarify", "candidates", "verify_place"}:
            return s.pending
        if s.pending_by_field:
            question = next(iter(s.pending_by_field.values()))
            question.version = s.version
            self.set_pending(question)
        return s.pending

    def set_saved_place_request(self, request) -> None:
        s = self.state
        old = s.saved_place_request
        if old:
            s.saved_place_requests[old.field] = old
        if request is None:
            if old:
                s.saved_place_requests.pop(old.field, None)
            s.saved_place_request = next(iter(s.saved_place_requests.values()), None)
        else:
            s.saved_place_requests[request.field] = request
            s.saved_place_request = request

    def place_followup(self) -> dict | None:
        """Describe the active place question, without treating it as user consent."""
        s, p = self.state, self.state.pending
        if p and (p.kind not in {"clarify", "candidates"} or p.field not in {"departure", "destination"}):
            return None
        request = s.saved_place_request
        field = p.field if p else request.field if request else None
        if field not in {"departure", "destination"}:
            return None
        slot = getattr(s, field)
        if slot.status not in {"missing", "unresolved"}:
            if p and p.topic in {"city", "gui_city"}:
                return dict(field=field, alias=None, reason="city", query=slot.value, question=p.text, kind=p.kind)
            return None
        request = request if request and request.field == field else None
        return dict(field=field, alias=request.alias if request else None,
                    reason="city" if p and p.topic in {"city", "gui_city"} else request.reason if request else "clarify",
                    query=slot.value, question=p.text if p else None,
                    kind=p.kind if p else "clarify")

    def abandon_saved_place_request(self) -> None:
        """Stop collecting a saved address; never restore its rejected old value."""
        request = self.state.saved_place_request
        if request:
            getattr(self.state, request.field).memory_alias = None
            self.set_saved_place_request(None)

    def finish_saved_place_request(self, field: str) -> None:
        request = self.state.saved_place_request
        self.state.saved_place_requests.pop(field, None)
        if request and request.field == field:
            self.state.saved_place_request = next(iter(self.state.saved_place_requests.values()), None)
        self.state.clarifications.pop(field, None)
        self.resolve_issue({field})

    def add_note(self, text: str, field=None, kind="unresolved") -> None:
        note = ConversationNote(text=text[:500], field=field, kind=kind, version=self.state.version)
        self.state.context_notes = [n for n in self.state.context_notes
                                    if (n.text, n.field, n.kind) != (note.text, field, kind)][-7:] + [note]

    def resolve_issue(self, fields) -> None:
        fields = set(fields)
        s = self.state
        if fields and (s.understanding_issue_field is None or s.understanding_issue_field in fields):
            s.understanding_issue = None
            s.understanding_issue_field = None
        resolved = {f for f in fields if getattr(s, f).status in {"resolved", "confirmed"}}
        kept = []
        for note in s.context_notes:
            if note.kind == "rejected":
                kept.append(note)
            elif note.kind == "unresolved" and note.field not in resolved:
                kept.append(note)
            elif (note.kind == "processing_failure" and note.field not in fields
                  and not (fields and note.field is None)):
                kept.append(note)
        s.context_notes = kept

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
        changed, rejected, references = [], [], set()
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
                if op.place_intent in {"reference", "supplement"}:
                    if not old.value or op.base_value != old.value:
                        rejected.append(f"{field}: 引用或补充的原地点已变化")
                        continue
                    if op.place_intent == "reference":
                        if op.value not in user_text:
                            rejected.append(f"{field}: 地点引用必须保留本轮原话称呼")
                        elif old.status not in {"resolved", "confirmed"}:
                            rejected.append(f"{field}: 尚未核实的线索不能作为已确认地点引用")
                        else:
                            self.state.clarifications.pop(field, None)
                            self.complete_pending(field)
                            self.resolve_issue({field})
                            references.add(field)
                        continue
                    if op.value not in user_text:
                        rejected.append(f"{field}: 地点补充必须保留本轮原话线索")
                        continue
                    value = old.value + " " + value
                if old.value == value and old.source == "user":
                    self.state.clarifications.pop(field, None)
                    continue
                if old.value and old.status == "unresolved" and old.value != value:
                    self.add_note("先前检索线索（尚未核实）：" + old.value, field)
                setattr(self.state, field, PlaceValue(
                    value=value, source="user", status="unresolved",
                    raw_text=(f"{old.raw_text or old.value}；补充：{op.evidence}"
                              if op.place_intent == "supplement" else op.evidence),
                    city=old.city if op.place_intent == "supplement" else None, location_type="unknown"
                ))
                self.state.gui_place_details.pop(field, None)
                self.state.gui_place_hints.pop(field, None)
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
            self.state.gui_quote_acceptance = None
            self.state.version += 1
            self.state.confirmed_version = None
            self.state.status = "collecting"
            for field in changed:
                self.complete_pending(field)
            # 修改正在候选选择中的地点，就清除陈旧候选；修改其他字段保留候选。
            if self.state.pending and (
                self.state.pending.kind == "final"
                or self.state.pending.field in changed
            ):
                self.state.pending = None
            elif self.state.pending:
                self.state.pending.version = self.state.version
        accepted = {op.field for op in operations if op.field not in references
                    and not any(r.startswith(op.field + ":") for r in rejected)}
        for field in accepted:
            self.complete_pending(field)
        self.resolve_issue(accepted)
        for op in operations:
            if op.field in accepted and getattr(self.state, op.field).status == "unresolved":
                self.add_note(op.evidence, op.field)
        return changed, rejected

    def invalidate_place(self, field: str, user_text: str) -> None:
        if field not in {"departure", "destination"}:
            raise ValueError("仅允许撤销地点")
        old = getattr(self.state, field)
        self.remember_pending()
        self.complete_pending(field)
        self.add_note(user_text + (f"；已否定地点：{old.value}（{old.address or ''}）" if old.value else ""), field, "rejected")
        setattr(self.state, field, PlaceValue(raw_text=user_text))
        self.state.gui_place_details.pop(field, None)
        self.state.gui_place_hints.pop(field, None)
        self.state.gui_quote_acceptance = None
        self.state.version += 1
        self.state.confirmed_version = None
        self.state.status = "collecting"
        if self.state.pending and self.state.pending.kind == "final":
            self.state.pending = None

    def require_clarification(self, field: str, text: str) -> None:
        self.state.clarifications[field] = text
        self.state.confirmed_version = None
        self.state.status = "collecting"
        self.set_pending(PendingQuestion(kind="clarify", field=field, text=text, version=self.state.version))

    def set_search_city(self, field: str, city: str | None, *, use_app=False) -> None:
        if field not in {"departure", "destination"}:
            raise ValueError("城市必须属于起点或终点")
        slot = getattr(self.state, field)
        old_city = self.state.search_cities.get(field) or slot.city
        if city:
            self.state.search_cities[field] = city
            if old_city != city and slot.status in {"resolved", "confirmed"} and slot.location_type != "device":
                slot.status = "unresolved"  # Recheck this trip, without changing saved memory.
                self.state.gui_place_hints.pop(field, None)
                self.state.gui_place_details.pop(field, None)
        elif use_app:
            self.state.search_cities.pop(field, None)
        if field == "departure":
            self.state.use_app_city = use_app
        self.complete_pending(field)
        self.state.clarifications.pop(field, None)
        self.resolve_issue({field})
        self.state.gui_quote_acceptance = None
        self.state.version += 1
        self.state.confirmed_version = None
        self.state.status = "collecting"

    def propose_city(self, proposal: CityProposal) -> str:
        slot = getattr(self.state, proposal.field)
        if not slot.value or "".join(slot.value.split()) != "".join(proposal.place_hint.split()):
            raise ValueError("城市提案不属于当前地点线索")
        text = f"您说的“{slot.value}”是在{proposal.city}吗？确认城市后我再核实具体地点。"
        self.state.clarifications[proposal.field] = text
        self.state.confirmed_version = None
        self.state.status = "collecting"
        self.set_pending(PendingQuestion(kind="clarify", field=proposal.field, text=text, topic="city",
            confirmation_mode="confirm_city", proposed_city=proposal.city, proposal_query=slot.value,
            version=self.state.version))
        return text

    def set_place_from_candidate(self, field: str, candidate, source: str = "map", memory_alias: str | None = None) -> None:
        if field not in {"departure", "destination"}:
            raise ValueError("仅允许修改地点")
        self.state.gui_quote_acceptance = None
        old = getattr(self.state, field)
        self.remember_pending()
        pending = self.state.pending
        self.complete_pending(field)
        if (old.value, old.address) != (candidate.name, candidate.address):
            self.state.gui_place_details.pop(field, None)
            self.state.gui_place_hints.pop(field, None)
        setattr(self.state, field, PlaceValue(
            value=candidate.name, address=candidate.address,
            city=getattr(candidate, "city", None),
            poi_id=candidate.poi_id, source=source, status="resolved",
            raw_text=old.raw_text, location_type="poi", memory_alias=memory_alias
        ))
        self.state.clarifications.pop(field, None)
        self.resolve_issue({field})
        self.state.version += 1
        self.state.confirmed_version = None
        self.state.status = "collecting"
        if (pending and pending.kind in {"verify_place", "candidates", "clarify"}
                and pending.field != field):
            pending.version = self.state.version
            self.state.pending = pending
        else:
            self.state.pending = None

    def ready_for_confirmation(self) -> bool:
        s = self.state
        if s.status in {"cancelled", "completed", "executing", "waiting_gui_user"} or s.gui_question:
            return False
        if s.destination.status not in {"resolved", "confirmed"} or not s.destination.value:
            return False
        if s.departure.status not in {"resolved", "confirmed"}:
            return False
        if s.departure_time.status not in {"resolved", "confirmed"}:
            return False
        if s.vehicle.value and s.vehicle.status not in {"resolved", "confirmed"}:
            return False
        if (s.saved_place_request or s.saved_place_requests or s.pending_by_field
                or s.clarifications or s.understanding_issue or s.unhandled_requests):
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
        self.state.pending_by_field.clear()
        self.state.saved_place_requests.clear()
        self.state.saved_place_request = None
        return True

    def can_execute_gui(self) -> bool:
        return (
            self.state.status == "confirmed"
            and self.state.confirmed_version == self.state.version
            and self.ready_for_confirmation()
        )

    def cancel(self) -> None:
        self.state.gui_quote_acceptance = None
        self.state.status = "cancelled"
        self.state.pending = None
        self.state.pending_by_field.clear()
        self.state.saved_place_requests.clear()
        self.state.saved_place_request = None
        self.state.unhandled_requests.clear()
        self.state.gui_question = None
        self.state.confirmed_version = None

    def pause_for_gui(self, question: GUIQuestion) -> None:
        if not self.can_execute_gui():
            raise ValueError("只有本次已确认需求才能进入执行中问答")
        self.state.gui_question = question
        self.state.gui_quote_acceptance = None
        self.state.status = "waiting_gui_user"

    def apply_gui_answer(self, question_id: str, answer: GUIAnswer) -> None:
        """Called only after the session has obtained explicit confirmation."""
        s = self.state
        q = s.gui_question
        if s.status != "waiting_gui_user" or not q or q.id != question_id:
            raise ValueError("回答不属于当前等待中的 GUI 问题")
        if answer.action == "accept_quote":
            if q.kind != "quote" or not answer.evidence:
                raise ValueError("接受报价需要当前报价问题和用户原话")
            s.gui_quote_acceptance = GUIQuoteAcceptance(question_id=q.id,
                requirement_version=s.version, quote=q.quote, evidence=answer.evidence)
        elif answer.action == "choose":
            if q.kind not in {"entrance", "place_detail"}:
                raise ValueError("当前不是入口问题")
            option = next((o for o in q.options if o.id == answer.option_id), None)
            if option is None:
                raise ValueError("选项不属于当前页面")
            if q.kind == "entrance":
                s.gui_place_details[q.field] = GUIOption.model_validate(option.model_dump())
            else:
                s.gui_place_details.pop(q.field, None)
                s.gui_place_hints[q.field] = GUIPlaceHint(detail=option.name, option=option)
            s.version += 1
        elif answer.action in {"provide_place_detail", "use_app_position", "confirm_place"}:
            if q.kind != "place_detail":
                raise ValueError("当前不是地点澄清问题")
            if answer.action == "confirm_place":
                if q.mode != "confirm" or q.current_place is None:
                    raise ValueError("当前没有可确认的具体位置")
                hint = GUIPlaceHint(detail=q.current_place.name, option=q.current_place)
            elif answer.action == "use_app_position":
                hint = GUIPlaceHint(use_app_position=True)
            else:
                hint = GUIPlaceHint(detail=answer.place_detail)
            s.gui_place_details.pop(q.field, None)
            s.gui_place_hints[q.field] = hint
            s.version += 1
        elif answer.action == "change_budget":
            price = self.normalize_price(answer.new_budget)
            if q.kind not in {"budget", "quote"} or price is None:
                raise ValueError("预算修改无效")
            s.max_price_yuan = FieldValue(value=price, source="user", status="resolved", raw_text=answer.evidence)
            s.budget_policy = "hard_limit"
            s.gui_quote_acceptance = None
            s.version += 1
        elif answer.action != "keep_budget" or q.kind != "budget":
            raise ValueError("此回答不能恢复 GUI 执行")
        s.gui_question = None
        s.status = "confirmed"
        s.confirmed_version = s.version

    def reopen_gui_requirement(self, question_id: str) -> None:
        q = self.state.gui_question
        if not q or q.id != question_id or q.kind != "quote":
            raise ValueError("没有可返回需求阶段的报价问题")
        self.state.gui_question = None
        self.state.gui_quote_acceptance = None
        self.state.confirmed_version = None
        self.state.status = "collecting"
        self.state.pending = None

    def reopen_gui_place(self, question_id: str) -> None:
        q = self.state.gui_question
        if not q or q.id != question_id or q.kind != "entrance":
            raise ValueError("没有可重新澄清的入口问题")
        self.state.gui_question = None
        self.state.gui_place_details.pop(q.field, None)
        self.require_clarification(q.field, "请告诉我正确的地点、入口或上车位置。")

    def dump(self) -> dict:
        return self.state.model_dump()
