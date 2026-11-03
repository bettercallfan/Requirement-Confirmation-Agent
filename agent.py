"""打车需求主动澄清 Agent：单主模型、结构化状态、受约束工具循环。"""
import json
import re
import os
import sys
from typing import Optional

from dialogue_policy import DialoguePolicy
from prompt import SYSTEM_PROMPT
from schema import AgentReply, ModelDecision, PendingQuestion, PlaceCandidate, PlaceReference, PlaceValue, SavedPlaceRequest, StateOperation, TurnDecision
from state import StateManager


class RequirementAgent:
    def __init__(self, llm, state: StateManager, address_service=None,
                 memory_service=None, user_id: str = "local_user", address_page_size: int = 2):
        if address_page_size < 1 or address_page_size > 2:
            raise ValueError("语音候选每页推荐 1～2 个")
        self.llm = llm
        self.state = state
        self.address_service = address_service
        self.memory_service = memory_service
        self.user_id = user_id
        self.policy = DialoguePolicy()
        self.address_page_size = address_page_size
        self.history: list[dict[str, str]] = []
        self.last_reply: Optional[AgentReply] = None
        self.last_reference_kind = "none"
        self.last_turn_trace: dict = {}
        # 记忆逻辑保持轻量：新别名尚无地址时暂存，地点一旦解析就自动写入 SQLite。
        self._turn_memory_match: Optional[tuple[str, PlaceCandidate]] = None
        self._turn_place_references: list[PlaceReference] = []
        self._turn_saved_places: list[dict] = []
        self._turn_new_alias_request: Optional[str] = None
        self._turn_rejected_field: Optional[str] = None
        self._turn_rejection_only = False
        self._turn_followup: dict | None = None
        self._turn_memory_notice: str | None = None
        self._turn_partial_decisions: list[TurnDecision] = []

    @property
    def active_destination_alias(self) -> Optional[str]:
        place = self.state.state.destination
        return place.memory_alias if place.status in {"resolved", "confirmed"} else None

    @active_destination_alias.setter
    def active_destination_alias(self, alias: Optional[str]) -> None:
        self.state.state.destination.memory_alias = alias

    @property
    def pending_memory_alias(self) -> Optional[str]:
        request = self.state.state.saved_place_request
        return request.alias if request else None

    @pending_memory_alias.setter
    def pending_memory_alias(self, alias: Optional[str]) -> None:
        request = self.state.state.saved_place_request
        if alias is None:
            self.state.set_saved_place_request(None)
        elif request is None or request.alias != alias:
            self.state.set_saved_place_request(SavedPlaceRequest(alias=alias))

    @staticmethod
    def _as_json(text: str) -> dict:
        """Accept one complete decision, never guess among multiple JSON objects."""
        if not isinstance(text, str):
            raise ValueError("LLM 响应不是字符串")
        raw = text.strip()
        if raw.startswith("```"):
            parts = raw.splitlines()
            raw = "\n".join(parts[1:-1] if parts[-1].strip() == "```" else parts[1:]).strip()
        def unique_keys(pairs):
            obj = {}
            for key, value in pairs:
                if key in obj:
                    raise ValueError("JSON 包含重复字段：" + key)
                obj[key] = value
            return obj
        obj = json.loads(raw, object_pairs_hook=unique_keys)
        if not isinstance(obj, dict):
            raise ValueError("模型必须返回单个 JSON 对象")
        return obj

    def _context(self) -> dict:
        default_city = getattr(self.address_service, "default_city", None)
        return {
            "requirements": self.state.dump(),
            "map_available": self.address_service is not None,
            "map_default_city": default_city if isinstance(default_city, str) else None,
            "memory_available": self.memory_service is not None,
            "mentioned_saved_place": (
                {"alias": self._turn_memory_match[0], "name": self._turn_memory_match[1].name,
                 "address": self._turn_memory_match[1].address}
                if self._turn_memory_match else None
            ),
            "mentioned_saved_places": self._turn_saved_places,
            "pending_memory_alias": self.pending_memory_alias,
            "active_place_question": self.state.place_followup(),
            "rejected_place_field": self._turn_rejected_field,
            "instructions": (
                "如用户提到已保存的常用地点，优先直接使用该地址，不要重复询问地点本身；"
                "如首次提到家/儿子家等未保存别名，先获取并核实具体地址，核实后自动记忆；"
                "如用户明确搬家或修改常用地点，核实新地址后覆盖旧记忆。"
                "如用户说上次/之前且没有可用记忆，必须如实承认；处理简称时优先地图检索。"
            ),
        }

    @staticmethod
    def _normal_text(text: str) -> str:
        return re.sub(r"[\s，,。！!？?、；;：:~～]", "", text or "").lower()

    def _looks_like_memory_update(self, text: str) -> bool:
        norm = self._normal_text(text)
        update_words = ("搬家", "新家", "换地址", "改地址", "地址改了", "地址换了",
                        "换了住址", "现在住在", "家改到", "家换到", "以后家在",
                        "我家在", "家在", "家搬到", "家搬去")
        if any(word in norm for word in update_words):
            return True
        # 已保存的自定义地点别名也支持“儿子家搬到……”“单位地址改了”。
        if self.memory_service is not None:
            for item in sorted(self.memory_service.list_places(self.user_id),
                               key=lambda x: len(self._normal_text(x["alias"])), reverse=True):
                alias = self._normal_text(item["alias"])
                if alias and alias in norm and any(word in norm for word in ("搬到", "换到", "改到", "地址改", "地址换")):
                    return True
        return False

    def _alias_mentions(self, text: str) -> list[tuple[str, str, int, int]]:
        """只收集完整的个人地点表达，不从宜家、国家图书馆等名称中截取别名。"""
        norm = re.sub(r"\s+", "", text or "").lower()
        aliases = {"家", "儿子家", "女儿家", "单位"}
        if self.memory_service is not None:
            aliases.update(item["alias"] for item in self.memory_service.list_places(self.user_id, include_invalid=True))
        mentions = []
        for alias in sorted(aliases, key=len, reverse=True):
            surfaces = {alias}
            if alias == "家":
                surfaces.update({"我家", "我的家", "自己家", "自己的家", "家里"})
            elif alias == "单位":
                surfaces.update({"公司", "我单位", "我的公司"})
            for surface in sorted(surfaces, key=len, reverse=True):
                for match in re.finditer(re.escape(surface), norm):
                    before, after = norm[:match.start()], norm[match.end():]
                    strong = surface in {"我家", "我的家", "自己家", "自己的家", "家里", "我单位", "我的公司"}
                    if not strong and before and not re.search(r"(?:[，,。！？!?；;]|我|的|去|回|到|从|在|是|更新|修改|记住)$", before):
                        continue
                    if after and not re.match(r"(?:[，,。！？!?；;]|的|是|在|不|吗|啊|呀|呢|吧|了|地址|位置|出发|上车|附近|旁边|周围|门口|搬|改|换|去|回|到)", after):
                        continue
                    if any(a == alias and start <= match.start() and end >= match.end() for a, _, start, end in mentions):
                        continue
                    mentions.append((alias, surface, match.start(), match.end()))
        return mentions

    def _infer_memory_alias(self, text: str) -> Optional[str]:
        mentions = self._alias_mentions(text)
        return max(mentions, key=lambda item: (len(item[0]), len(item[1])))[0] if mentions else None

    def _reference_role(self, raw: str, alias: str, surface: str, start: int, end: int) -> str | None:
        """Explicit direction wins; a bare answer inherits its active place question."""
        text = re.sub(r"\s+", "", raw or "").lower()
        before, after = text[:start], text[end:]
        if re.search(r"从(?:我|自己)?$", before) or after.startswith(("出发", "上车")):
            return "departure"
        if re.search(r"(?:去|回|到|送我|带我)(?:我|自己)?$", before):
            return "destination"
        if self._normal_text(raw) == self._normal_text(surface):
            p = self.state.state.pending
            if p and p.kind in {"clarify", "verify_place"} and p.field in {"departure", "destination"}:
                return p.field
            request = self.state.state.saved_place_request
            if request and request.alias == alias:
                return request.field
            return "destination"
        return "destination" if self._is_alias_only_request(raw, alias) else None

    def _infer_use_references(self, raw: str) -> list[PlaceReference]:
        norm = re.sub(r"\s+", "", raw or "").lower()
        references = []
        for alias, surface, start, end in self._alias_mentions(raw):
            before, after = norm[:start], norm[end:]
            if (after.startswith(("附近", "旁边", "周围", "门口的"))
                    and any(x in after for x in ("医院", "药店", "商场", "超市", "车站", "学校"))):
                continue
            field = self._reference_role(raw, alias, surface, start, end)
            if field is None:
                continue
            action = "skip" if re.search(r"(?:不|不要|别)(?:从|去|回|到)(?:我|自己)?$", before) else "use"
            if not any(ref.field == field and ref.alias == alias for ref in references):
                references.append(PlaceReference(field=field, alias=alias, action=action, evidence=raw))
        return references

    def _is_alias_only_request(self, text: str, alias: str) -> bool:
        norm = self._normal_text(text)
        for suffix in ("一下", "就行", "吧", "啊", "呀", "呢", "了"):
            if norm.endswith(suffix) and len(norm) > len(suffix):
                norm = norm[:-len(suffix)]
        phrases = {
            "家": {"家", "回家", "回到家", "回自己家", "我要回家", "我想回家",
                   "我要回到家", "我想回到家", "我要回自己家", "我想回自己家",
                   "我家", "家里", "去我家", "我要去我家", "我想去我家", "帮我回家"},
            "儿子家": {"儿子家", "去儿子家", "我要去儿子家", "我想去儿子家", "回儿子家", "我要回儿子家"},
            "女儿家": {"女儿家", "去女儿家", "我要去女儿家", "我想去女儿家", "回女儿家", "我要回女儿家"},
            "单位": {"单位", "公司", "去单位", "去公司", "我要去单位", "我要去公司"},
        }
        if norm in phrases.get(alias, set()):
            return True
        return norm in {alias, "去" + alias, "我要去" + alias, "我想去" + alias,
                        "回" + alias, "我要回" + alias, "帮我去" + alias}

    def _literal_saved_place_decision(self, raw: str, *, trace: bool = True) -> TurnDecision | None:
        """Resolve a single explicit alias request without depending on model output.

        Match the entire turn, so negations, nearby searches, conditions and
        mixed changes still go through semantic understanding. The resulting
        reference uses the normal evidence/state/confirmation path.
        """
        if re.search(r"[？?]", raw):
            return None
        text = self._normal_text(raw)
        prefix = r"(?:我(?:要|想)?|请(?:帮我)?|帮我|麻烦你)?(?:还是|改成|改为)?"
        suffix = r"(?:一下|就行|就好|吧|啊|呀|呢|了)?"
        for alias, surface, start, end in self._alias_mentions(raw):
            name = re.escape(self._normal_text(surface))
            if re.fullmatch(prefix + r"(?:改)?从" + name + r"(?:出发|上车|走)?" + suffix, text):
                field = "departure"
            elif (text == self._normal_text(surface) or self._is_alias_only_request(raw, alias)
                  or re.fullmatch(prefix + r"(?:去|回到|回|到)" + name + suffix, text)):
                field = self._reference_role(raw, alias, surface, start, end)
            else:
                continue
            decision = TurnDecision(dialogue_act="modify", next_action="CONFIRM_REQUIREMENT",
                target_field=field, place_references=[PlaceReference(
                    field=field, alias=alias, action="use", evidence=raw)])
            if trace:
                self.last_turn_trace.update(decision_source="literal_saved_place", decision=decision.model_dump())
            return decision
        return None

    @staticmethod
    def _informational_turn(raw: str) -> bool:
        return bool(re.search(r"[？?]|吗|么|能否|能不能|是不是|是否|怎么|为什么|几点|多少钱", raw))

    def _expected_turn_fields(self, raw: str) -> set[str]:
        """Detect requested fields, not their values; ambiguous values stay unresolved."""
        if self._informational_turn(raw) or re.search(r"如果|假如|要是|万一|的话", raw):
            return set()
        masked = re.sub(r"\s+", "", raw).lower()
        for _, _, start, end in sorted(self._alias_mentions(raw), key=lambda item: item[2], reverse=True):
            masked = masked[:start] + "□" * (end-start) + masked[end:]
        fields = self._explicit_place_roles(masked)
        if re.search(r"预算|上限|不超过|不能超过|最多|\d+(?:\.\d+)?\s*(?:元|块钱|块)", raw):
            fields.add("max_price_yuan")
        if re.search(r"便宜|最省钱|价格低", raw) and "max_price_yuan" not in fields:
            fields.add("price_preference")
        if re.search(r"(?:今天|明天|后天|早上|上午|下午|中午|晚上)|\d{1,2}\s*(?:点|[:：]\d{2})|出发时间|改时间", raw):
            fields.add("departure_time")
        if (self._turn_followup and self._followup_place_hint(raw)
                and not (fields - {self._turn_followup["field"]})):
            fields.add(self._turn_followup["field"])
        return fields

    def _grounded_turn_fragments(self, raw: str):
        """Only independently complete literal clauses can repair omitted information."""
        if (self._informational_turn(raw) or re.search(
                r"如果|假如|要是|万一|的话|不对|不是|算了|改从|改去|改到|换成|不要|别从|别去", raw)):
            return [], [], [raw]
        parts = [p.strip() for p in re.split(r"[，,；;。！!]", raw) if p.strip()]
        entries, unknown = [], []
        for part in parts:
            literal = self._literal_saved_place_decision(part, trace=False) or self._literal_budget_decision(part)
            if literal is None:
                budget = re.fullmatch(r"(?:预算|上限)(?:是|为|改成|改为)?\s*(\d{1,5}(?:\.\d{1,2})?)\s*(?:元|块钱|块)?", part)
                time = re.fullmatch(r"(?:现在|马上|立即|(?:今天|明天|后天)?(?:早上|上午|下午|中午|晚上)?\d{1,2}(?:点(?:半|\d{1,2}分?)?|[:：]\d{2}))", part)
                if budget and self.state.normalize_price(budget[1]):
                    literal = TurnDecision(operations=[StateOperation(field="max_price_yuan", value=budget[1], evidence=part)])
                elif time and self.state._time_specific(part):
                    literal = TurnDecision(operations=[StateOperation(field="departure_time", value=part, evidence=part)])
            if literal:
                entries.extend(literal.operations)
                entries.extend(literal.place_references)
            else:
                unknown.append(part)
        # A second instruction about the same field must be interpreted together.
        conflicts = set().union(*(self._expected_turn_fields(p) for p in unknown)) if unknown else set()
        values = {}
        for item in entries:
            key = ("reference", item.alias, item.action) if isinstance(item, PlaceReference) else ("operation", item.value)
            values.setdefault(item.field, set()).add(key)
        conflicts.update(field for field, choices in values.items() if len(choices) > 1)
        unique = {}
        for item in entries:
            if item.field not in conflicts:
                unique[(item.field, type(item).__name__)] = item
        return ([i for i in unique.values() if isinstance(i, StateOperation)],
                [i for i in unique.values() if isinstance(i, PlaceReference)], unknown)

    def _complete_turn_decision(self, decision: TurnDecision, raw: str) -> TurnDecision:
        expected = self._expected_turn_fields(raw)
        if decision.dialogue_act == "cancel":
            return decision
        ops, refs, _ = self._grounded_turn_fragments(raw)
        operations, references = list(decision.operations), list(decision.place_references)
        for item in ops:
            existing = [op for op in operations if op.field == item.field]
            if any(op.evidence not in raw for op in existing):
                continue  # Keep invalid proposals visible to the state evidence validator.
            equivalent = lambda value: (self.state.normalize_price(value) if item.field == "max_price_yuan"
                                        else self._normal_text(value))
            if existing and any(equivalent(op.value) != equivalent(item.value) for op in existing):
                raise ValueError(f"{item.field}与本轮明确原话不一致，请修复该字段，保留其余已理解信息")
            if not existing:
                operations.append(item)
        for item in refs:
            existing = [ref for ref in references if ref.field == item.field]
            if existing and any((ref.alias, ref.action) != (item.alias, item.action) for ref in existing):
                raise ValueError(f"{item.field}的常用地点引用与原话冲突")
            redundant = {item.alias} | {p["name"] for p in self._turn_saved_places if p["alias"] == item.alias}
            if any(op.field == item.field and op.value not in redundant for op in operations):
                raise ValueError(f"{item.field}同时包含不同地点，请明确本轮最终位置")
            operations = [op for op in operations if op.field != item.field]
            if not existing:
                references.append(item)
        covered = {op.field for op in operations}
        covered.update(ref.field for ref in references if ref.evidence in raw)
        pending = self.state.state.pending
        if (decision.dialogue_act == "select_candidate" and decision.candidate_index is not None
                and pending and pending.kind == "candidates"):
            covered.add(pending.field)
        target = decision.target_field
        if self._specific_question(decision.question):
            if target is None and len(expected - covered) == 1:
                target = next(iter(expected - covered))
            if target:
                covered.add(target)
        missing = expected - covered
        if missing:
            raise ValueError("本轮明确提出的字段尚未处理：" + "、".join(sorted(missing))
                             + "。请保留已理解部分，补充修改或仅追问这些字段的具体缺口")
        if operations != decision.operations or references != decision.place_references:
            self.last_turn_trace["completed_from_user_clauses"] = sorted(covered)
        return decision.model_copy(update={"operations": operations, "place_references": references,
                                           "target_field": target})

    def _recover_partial_turn(self, raw: str) -> TurnDecision | None:
        """Keep evidence-checked fields even if another field cannot be interpreted."""
        ops, refs, unknown = self._grounded_turn_fragments(raw)
        expected = self._expected_turn_fields(raw)
        known = {op.field for op in ops} | {ref.field for ref in refs}
        by_field = {op.field: op for op in ops}
        proposed = {}
        for partial in getattr(self, "_turn_partial_decisions", []):
            for op in partial.operations:
                if (op.field in expected and op.field not in known and op.evidence in raw
                        and op.value in raw and op.field not in {"departure", "destination"}):
                    proposed.setdefault(op.field, {})[op.value] = op
        for field, choices in proposed.items():
            if len(choices) == 1:
                by_field[field] = next(iter(choices.values()))
        ops = list(by_field.values())
        if not ops and not refs:
            return None
        known = {op.field for op in ops} | {ref.field for ref in refs}
        missing = expected - known
        questions = {
            "departure": "您想把上车地点改到哪里？可以补充名称或附近地标。",
            "destination": "您想去的具体地点是哪儿？可以补充名称或附近地标。",
            "departure_time": "您希望几点出发？请补充具体时间。",
            "max_price_yuan": "您可接受的最高车费是多少？",
            "price_preference": "您希望怎样选择价格？例如优先较便宜的可用服务。",
        }
        for field in sorted(missing):
            self.state.require_clarification(field, questions[field])
            self.state.add_note(raw, field, "processing_failure")
        self.last_turn_trace["partial_recovery"] = {"kept": sorted(known), "missing": sorted(missing)}
        question, target = None, None
        if unknown and not missing:
            question = f"您还提到“{unknown[0][:80]}”，这部分具体希望我怎么处理？"
            for fragment in unknown:
                if fragment not in self.state.state.unhandled_requests:
                    self.state.state.unhandled_requests.append(fragment)
        return TurnDecision(dialogue_act="modify", operations=ops, place_references=refs,
                            next_action="ASK_USER" if missing or question else "CONFIRM_REQUIREMENT",
                            question=question, target_field=target)

    def _explicit_place_rejection(self, raw: str) -> tuple[str, bool] | None:
        """明确否定地点时先撤销旧地点；仅否定与同时提供新地址分别处理。"""
        text = self._normal_text(raw)
        if self._is_address_question(raw):
            return None
        where = r"(?:这里|这儿|这边|那里|那儿|那边|这个地方|那个地方|这个地址|那个地址|这|那)"
        wrong = r"(?:不对|错了|有误|记错了|弄错了)"
        alias = self._infer_memory_alias(raw)
        patterns = [
            ("departure", r"(?:上车地点|上车点|出发地|起点)(?:的地址)?" + wrong),
            ("departure", r"(?:我)?不是从" + where + r"(?:出发|上车)"),
            ("destination", r"(?:目的地|终点|要去的地方)(?:的地址)?" + wrong),
        ]
        if alias:
            alias_field = self._field_for_alias(alias)
            name = r"(?:我)?" + re.escape(self._normal_text(alias))
            patterns.extend([
                (alias_field, name + r"(?:的)?(?:地址|位置)?(?:不是|不在)" + where),
                (alias_field, where + r"不是" + name),
                (alias_field, name + r"(?:的)?(?:地址|位置)" + wrong),
            ])
        pending = self.state.state.pending
        if not pending or pending.kind != "candidates":
            patterns.append(("destination", r"(?:不是|不在)" + where))
        for field, pattern in patterns:
            if re.search(pattern, text):
                only = bool(re.fullmatch(pattern + r"(?:啊|呀|呢|的|了)?", text))
                return field, only
        return None

    @staticmethod
    def _is_address_question(raw: str) -> bool:
        text = RequirementAgent._normal_text(raw)
        return bool(re.search(r"(?:不是|不在|是不是|是否|地址对|(?:是|在)(?:这里|这儿|那里|那儿|这个地址|这个地方)).*(?:吗|么)$", text))

    def _field_for_alias(self, alias: str) -> str:
        request = self.state.state.saved_place_request
        if request and request.alias == alias:
            return request.field
        pending = self.state.state.pending
        if pending and pending.kind in {"clarify", "verify_place"} and pending.field in {"departure", "destination"}:
            return pending.field
        for field in ("destination", "departure"):
            if getattr(self.state.state, field).memory_alias == alias:
                return field
        return "destination"

    def _reject_place(self, field: str, raw: str, alias: str | None = None, invalidate_memory: bool = True) -> None:
        place = getattr(self.state.state, field)
        inferred = self._infer_memory_alias(raw)
        if field == "departure" and not alias and not inferred:
            invalidate_memory = False
        # 只在用户否定地址或当前目的地确实引用记忆时修改长期记录。
        alias = alias or inferred or place.memory_alias
        if not alias and field == "destination":
            alias = self.pending_memory_alias
        if alias and invalidate_memory:
            if self.memory_service:
                self.memory_service.invalidate_place(self.user_id, alias)
            self.state.set_saved_place_request(SavedPlaceRequest(alias=alias, reason="correction", field=field))
        self._turn_memory_match = None
        self._turn_rejected_field = field
        self.state.invalidate_place(field, raw)
        if alias and invalidate_memory:
            getattr(self.state.state, field).memory_alias = alias

    def _place_correction_question(self) -> str:
        request = self.state.state.saved_place_request
        if request and request.field == self._turn_rejected_field:
            return self._ask(self._saved_place_question(), request.field)
        if self._turn_rejected_field == "departure":
            return self._ask("好的，这个上车地点不对。您想从哪里出发？说地点名称或附近地标就行。", "departure")
        if self.pending_memory_alias:
            return self._ask(self._saved_place_question(), "destination")
        return self._ask("好的，刚才的目的地不对。您要去哪里？说地点名称或附近地标就行。", "destination")

    def _saved_place_question(self, repeated: bool = False) -> str:
        request = self.state.state.saved_place_request
        alias = request.alias
        place = "您家" if alias == "家" else f"“{alias}”"
        slot = getattr(self.state.state, request.field)
        if slot.value and slot.status == "unresolved" and self.policy.search_is_actionable(slot.value):
            return f"已记下{place}的地点线索“{slot.value}”，还没核实到具体位置。您能补充附近的路名、校区或建筑吗？"
        if request.reason == "correction":
            if repeated:
                action = "从家出发" if request.field == "departure" else "回家"
                intent = f"我知道您要{action}。" if alias == "家" else (
                    f"我知道您要{'从' if request.field == 'departure' else '去'}“{alias}”"
                    + ("出发。" if request.field == "departure" else "。"))
                return intent + f"之前的地址不对，现在还缺正确位置。{place}在哪个小区，或者附近有什么地标？"
            return f"好的，刚才“{alias}”的地址不对，我们来更新。请告诉我正确地址、小区名或附近地标，说其中一个就行。"
        return f"我还没有保存“{alias}”的地址。您告诉我小区名、路名或附近地标就行。"

    def _prepare_memory_turn(self, raw: str) -> None:
        self._turn_memory_match = None
        self._turn_new_alias_request = None
        self._turn_rejected_field = None
        self._turn_rejection_only = False
        self._turn_place_references = []
        self._turn_saved_places = []
        alias = self._infer_memory_alias(raw)
        rejection = self._explicit_place_rejection(raw)
        if rejection:
            field, self._turn_rejection_only = rejection
            self._reject_place(field, raw)
            return
        request = self.state.state.saved_place_request
        if request:
            name = re.escape(request.alias)
            norm = self._normal_text(raw)
            explicit_abandon = bool(re.search(
                r"(?:不改|不更新|不用改|不用更新|不保存|先不管)(?:我|我的)?" + name
                + r"|" + name + r"(?:的地址|地址)?(?:先)?(?:不改|不更新|不用改|不用更新)", norm))
            roles = self._explicit_place_roles(raw)
            # A new route at the same role replaces this trip's personal-place request.
            # Changing the OTHER role or merely inserting a budget does not abandon it.
            replace_route = (request.field in roles and request.alias not in {
                item[0] for item in self._alias_mentions(raw)
            } and not re.search(r"[？?]|吗|么|能不能|能否|是否|是不是|哪里|哪儿|哪个|(?:不|别|不要)从", raw)
                and bool(re.search(r"从.+(?:出发|上车|走)|(?:上车地点|上车点|起点|出发地|目的地|终点)(?:改成|改到|换成|换到|是|在).+|(?:改去|换去|我要去|我想去).+", raw)))
            if explicit_abandon or replace_route:
                self.state.abandon_saved_place_request()
                self.last_turn_trace["abandoned_saved_place"] = request.alias
        if not self._is_address_question(raw) and self._looks_like_memory_update(raw):
            request = self.state.state.saved_place_request
            if request and alias in {None, request.alias}:
                # "我家在……" answers the existing question; it is not a new rejection.
                return
            self.pending_memory_alias = alias or self.pending_memory_alias or "家"
            self._reject_place(self._field_for_alias(self.pending_memory_alias), raw, self.pending_memory_alias)
            if self._normal_text(raw) in {"我搬家了", "搬家了", "我换地址了", "地址改了", "地址换了"}:
                self._turn_rejection_only = True
            return

        # 用户明确放弃刚才的常用地点请求时，不要把后续其他地点误存为“家”。
        norm = self._normal_text(raw)
        if self.pending_memory_alias and any(word in norm for word in ("不回家", "不去家", "不去我家")):
            abandoned_alias = self.pending_memory_alias
            self.pending_memory_alias = None
            if alias == abandoned_alias:
                return

        self._turn_place_references = self._infer_use_references(raw)
        if self.memory_service:
            for ref in self._turn_place_references:
                found = self.memory_service.get_by_alias(self.user_id, ref.alias)
                if found:
                    self._turn_saved_places.append(dict(field=ref.field, alias=ref.alias, **found.model_dump()))
        # 复杂表达只收集引用线索，具体写入字段在理解本轮操作后完成。
        if not alias or not self._is_alias_only_request(raw, alias):
            return

        # 等待新地址期间，即使用户再次说“回家”，也不能绕回旧记录。
        roles = {ref.field for ref in self._turn_place_references if ref.alias == alias}
        request = self.state.state.saved_place_request
        field = next(iter(roles)) if len(roles) == 1 else self._field_for_alias(alias)
        pending_request = self.state.state.saved_place_requests.get(field)
        if request and request.field == field:
            pending_request = request
        if pending_request and pending_request.alias == alias:
            self.state.set_saved_place_request(pending_request)
            self._turn_new_alias_request = alias
            return
        found = self.memory_service.get_by_alias(self.user_id, alias) if self.memory_service else None
        if found is None and self.memory_service:
            found_pair = self.memory_service.find_alias_in_text(self.user_id, raw)
            if found_pair:
                alias, found = found_pair
        if found is not None:
            self._turn_memory_match = (alias, found)
            if request and request.field == field:
                self.pending_memory_alias = None
        else:
            self.state.set_saved_place_request(SavedPlaceRequest(alias=alias, field=field))
            if self.memory_service:
                invalid = any(
                    self._normal_text(item["alias"]) == self._normal_text(alias) and not item["is_valid"]
                    for item in self.memory_service.list_places(self.user_id, include_invalid=True)
                )
                if invalid:
                    self.state.state.saved_place_request.reason = "correction"
            self._turn_new_alias_request = alias

    def _memory_kind(self, alias: str) -> str:
        norm = self._normal_text(alias)
        if norm in {"家", "我家", "回家"}:
            return "home"
        if "医院" in norm:
            return "hospital"
        if "儿子" in norm or "女儿" in norm or "亲属" in norm:
            return "relative"
        if "单位" in norm or "公司" in norm or "工作" in norm:
            return "work"
        return "other"

    def _remember_pending_alias(self, field: str, candidate: PlaceCandidate) -> None:
        """地点一旦经地图解析或用户从地图候选中选定，自动新增/更新对应别名。"""
        request = self.state.state.saved_place_requests.get(field)
        current = self.state.state.saved_place_request
        if current and current.field == field:
            request = current
        if not request:
            return
        alias = request.alias
        getattr(self.state.state, field).memory_alias = alias
        if not self.memory_service:
            self.state.finish_saved_place_request(field)
            return
        try:
            self.memory_service.remember_place(
                self.user_id, alias, candidate, kind=self._memory_kind(alias)
            )
            if os.getenv("AGENT_DEBUG") == "1":
                print(f"[Agent DEBUG] 已自动记忆地点：alias={alias!r}, name={candidate.name!r}", file=sys.stderr)
        except Exception as exc:
            self._turn_memory_notice = "本次地点已核实，但常用地点未保存成功，下次出行可能仍需提供地址。"
            self.last_turn_trace["memory_save_error"] = type(exc).__name__
            if os.getenv("AGENT_DEBUG") == "1":
                print(f"[Agent DEBUG] 自动保存地点失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        finally:
            # 地址已核实，记忆写入失败也不能阻止本次行程确认。
            self.state.finish_saved_place_request(field)

    def _validated_references(self, decision: TurnDecision, raw: str) -> tuple[list[PlaceReference], list[str]]:
        explicit = "place_references" in decision.model_fields_set
        references = decision.place_references if explicit else self._turn_place_references
        mentions = {alias for alias, _, _, _ in self._alias_mentions(raw)}
        inferred = self._infer_use_references(raw)
        valid, rejected, fields = [], [], {}
        for ref in references:
            alias = {"公司": "单位", "我家": "家", "家里": "家", "回家": "家"}.get(ref.alias, ref.alias)
            place = getattr(self.state.state, ref.field)
            known_context = ref.action != "use" and place.memory_alias == alias
            if ref.evidence not in raw or (alias not in mentions and not known_context):
                rejected.append(f"{ref.field}: 地点引用缺少明确的用户原话")
                continue
            roles = {item.field for item in inferred if item.alias == alias}
            if ref.action == "use" and roles and ref.field not in roles:
                rejected.append(f"{ref.field}: 记忆地点与原话中的起终点角色冲突")
                continue
            if ref.action == "use":
                canonical_names = {item["name"] for item in self._turn_saved_places if item["alias"] == alias}
                concrete = next((op for op in decision.operations if op.field == ref.field
                                 and op.evidence in raw and op.value in raw
                                 and not self._is_alias_only_request(op.value, alias)
                                 and op.value not in canonical_names), None)
                if concrete:
                    if explicit:
                        rejected.append(f"{ref.field}: 明确地点与记忆引用冲突")
                    continue
            if ref.field in fields:
                if fields[ref.field] != (alias, ref.action):
                    rejected.append(f"{ref.field}: 同一字段存在冲突的地点引用")
                    valid = [item for item in valid if item.field != ref.field]
                continue
            fields[ref.field] = (alias, ref.action)
            valid.append(ref.model_copy(update={"alias": alias}))
        return valid, rejected

    def _resolve_reference(self, ref: PlaceReference) -> bool:
        request = self.state.state.saved_place_requests.get(ref.field)
        current = self.state.state.saved_place_request
        if current and current.field == ref.field:
            request = current
        awaiting_address = bool(request and request.field == ref.field and request.alias == ref.alias)
        candidate = (self.memory_service.get_by_alias(self.user_id, ref.alias)
                     if self.memory_service and not awaiting_address else None)
        if candidate:
            self.state.set_place_from_candidate(ref.field, candidate, source="memory", memory_alias=ref.alias)
            request = self.state.state.saved_place_request
            if request and request.field == ref.field and request.alias == ref.alias:
                self.pending_memory_alias = None
            return True
        slot = getattr(self.state.state, ref.field)
        if not (awaiting_address and slot.memory_alias == ref.alias
                and slot.status in {"missing", "unresolved"}):
            self.state.invalidate_place(ref.field, ref.evidence)
        getattr(self.state.state, ref.field).memory_alias = ref.alias
        self.state.set_saved_place_request(request if awaiting_address else SavedPlaceRequest(alias=ref.alias, field=ref.field))
        if self.state.state.understanding_issue_field == ref.field:
            # The alias intent is now understood, even though its address is missing.
            self.state.state.clarifications.pop(ref.field, None)
            self.state.resolve_issue({ref.field})
        self.state.set_pending(PendingQuestion(kind="clarify", field=ref.field,
            text=self._saved_place_question(repeated=bool(request and request.reason == "correction")),
            memory_alias=ref.alias, version=self.state.state.version))
        return False

    def _start_place_verification(self, field: str, alias: str) -> str:
        candidate = self.memory_service.get_by_alias(self.user_id, alias) if self.memory_service else None
        if not candidate:
            self._resolve_reference(PlaceReference(field=field, alias=alias, evidence=alias))
            return self._ask(self._saved_place_question(), field)
        text = f"我保存的“{alias}”是：{candidate.name}"
        if candidate.address:
            text += f"，{candidate.address}"
        text += "。您是在确认这个地址吗？请说“是”或“不是”。"
        s = self.state.state
        s.confirmed_version = None
        s.status = "collecting"
        self.state.set_pending(PendingQuestion(kind="verify_place", field=field, memory_alias=alias,
                                    candidates=[candidate], text=text, version=s.version))
        return text

    def _handle_place_verification(self, raw: str) -> str | None:
        p = self.state.state.pending
        if not p or p.kind != "verify_place":
            return None
        if p.version != self.state.state.version:
            return self._start_place_verification(p.field, p.memory_alias)
        text = self._normal_text(raw)
        if self._clearly_confirms(raw) or text in {"是", "就是这里", "就是那个"}:
            candidate = self.memory_service.get_by_alias(self.user_id, p.memory_alias) if self.memory_service else None
            if not candidate:
                return self._start_place_verification(p.field, p.memory_alias)
            self.state.set_place_from_candidate(p.field, candidate, source="memory", memory_alias=p.memory_alias)
            return self._continue_after_tool()
        if text in {"不是", "不对", "不是这里", "地址不对", "不是那个"}:
            self._reject_place(p.field, raw, p.memory_alias)
            return self._place_correction_question()
        return None

    @staticmethod
    def _explicit_place_roles(raw: str) -> set[str]:
        """Explicit role cues permit changing topic instead of answering the last question."""
        text = RequirementAgent._normal_text(raw)
        fields = set()
        if re.search(r"上车(?:地点|点)?|起点|出发地|从(?!现在|今天|明天|后天|上午|下午|晚上|早上|中午)", text):
            fields.add("departure")
        if re.search(r"目的地|终点|改去|换去|去(?!哪|哪里|哪儿)", text):
            fields.add("destination")
        return fields

    def _followup_place_hint(self, raw: str) -> str | None:
        """A narrow recovery for a single address answer, never arbitrary free text.

        This supplies a SEARCH KEYWORD, not a resolved address or saved memory.
        Mixed turns, questions, refusals, money and time remain model decisions.
        """
        followup = self._turn_followup
        if not followup:
            return None
        place_markers = r"大学|校区|小区|社区|花园|公寓|大厦|广场|医院|车站|地铁|机场|钟楼|西交|创新港"
        # A complete place can answer a city follow-up; bare cities stay with
        # the city-answer handler instead of replacing the original place.
        if followup.get("reason") == "city" and not re.search(place_markers, raw):
            return None
        text = raw.strip().rstrip("。！! ")
        if re.search(r"[，,；;。！？!?：:]|不是|不在|不对|不去|不回|取消|算了|不改|不更新|不用|不知道|不清楚|不记得|随便|都行|可以|好的|谢谢|预算|便宜|价格|车费|车型|明天|今天|后天|几点|上午|下午|晚上|早上|中午|\d\s*(?:元|块|点)", text):
            return None
        alias = followup.get("alias")
        declared = False
        if alias:
            match = re.fullmatch(
                r"(?:我(?:的)?)?" + re.escape(alias)
                + r"(?:的)?(?:地址|位置)?(?:现在)?(?:在|是|改到|换到|搬到|搬去)\s*(.+)", text)
            if match:
                text, declared = match.group(1).strip(), True
            elif alias == "家":
                match = re.fullmatch(r"(?:我)?(?:现在)?住在\s*(.+)", text)
                if match:
                    text, declared = match.group(1).strip(), True
        if not re.fullmatch(r"[\w\u4e00-\u9fff·（）()\- ]{2,60}", text):
            return None
        if re.search(r"[吗么呢]|怎么|为什么|能不能|能否|多少钱|多少|不打|结束|确认|记住|出发|上车|回家|我想|我要|改成|换成", text):
            return None
        if self._infer_memory_alias(text) or not self.policy.search_is_actionable(text):
            return None
        # Only recognizable location expressions get a deterministic recovery.
        # Other names are still accepted through a valid model operation.
        if not declared and not re.search(place_markers + r"|[路街巷镇村湾苑园站门楼港]$", text):
            return None
        return text

    def _validate_place_followup(self, decision: TurnDecision, raw: str) -> None:
        followup = self._turn_followup
        if not followup or decision.dialogue_act == "cancel":
            return
        if (not decision.operations and not decision.place_references and not decision.answer
                and decision.question and followup.get("question")
                and self._normal_text(decision.question) == self._normal_text(followup["question"])):
            raise ValueError("用户已经回答了上一轮地点追问，不能不处理原话就原样复读；请保留新线索，或追问更具体的缺口")
        field = followup["field"]
        roles = self._explicit_place_roles(raw)
        hint = self._followup_place_hint(raw)
        pending = self.state.state.pending
        if (decision.dialogue_act == "select_candidate" and pending and pending.kind == "candidates"
                and decision.candidate_index is not None):
            start = pending.page * self.address_page_size
            index = start + decision.candidate_index - 1
            end = min(start + self.address_page_size, len(pending.candidates))
            if start <= index < end:
                if self._normal_text(raw) == self._normal_text(pending.candidates[index].name):
                    return
                named = re.fullmatch(r"(?:(?:对的|对|是的|是|没错)(?:就是|是)?|就是)(.+)", self._normal_text(raw))
                if named:
                    matches = [i for i in range(start, end)
                               if self._normal_text(pending.candidates[i].name).endswith(named[1])]
                    if matches == [index]:
                        return  # A unique named confirmation is not a new address operation.
        other_roles = roles - {field}
        place_ops = [op for op in decision.operations if op.field in {"departure", "destination"}]
        for op in place_ops:
            value = self._normal_text(op.value)
            monetary_number = bool(re.fullmatch(r"\d+(?:\.\d+)?", value)
                                   and re.search(r"预算|元|块钱|车费|价格", raw))
            if monetary_number or re.fullmatch(r"[零一二三四五六七八九十百千万两\d.]+(?:元|块钱|块)(?:以下|以内)?", value) or re.fullmatch(
                    r"(?:今天|明天|后天)?(?:上午|下午|晚上|早上|中午)?[零一二三四五六七八九十两\d]+点(?:半|[零一二三四五六七八九十两\d]+分?)?", value):
                raise ValueError("金额或出发时间不能作为地点写入；请保留地点追问，单独处理预算或时间")
            referenced_role = any(ref.field == op.field for ref in self._infer_use_references(raw))
            if op.field != field and op.field not in roles and not referenced_role:
                raise ValueError(f"正在收集{field}的新地址，不能把对此追问的回答写入{op.field}；请保留用户地点线索")
        answering = hint and not other_roles
        if answering and not any(op.field == field for op in place_ops):
            raise ValueError(f"用户已经回答地点“{hint}”，必须用operations保留到{field}，不能再次询问同一个地址")
        if answering and decision.search_query:
            query, original = self._normal_text(decision.search_query), self._normal_text(hint)
            semantic_review = (getattr(self.address_service, "supports_contextual_search", False) is True
                               and getattr(self.address_service, "llm", None) is not None)
            if (not self.policy.search_is_actionable(decision.search_query)
                    or (query not in original and original not in query and not semantic_review)):
                raise ValueError("地图关键词应对应用户本轮提供的新地点线索，不能查询旧地址或擅自扩写成其他地点")
        has_place = any(op.field == field and op.evidence in raw
                        and self.policy.search_is_actionable(op.value) for op in place_ops)
        if (answering or has_place) and decision.next_action == "LOOKUP_MEMORY":
            raise ValueError("用户给出了新地址，应先检索地图，不能继续查询已失效的旧地址记忆")
        if answering and any(ref.field == field and ref.action in {"use", "verify", "skip"}
                             for ref in decision.place_references):
            raise ValueError("正在用新地址回答追问，不能同时套用旧记忆、核实旧地址或放弃此地址更新")

    def _validate_dialogue_links(self, decision: TurnDecision, raw: str) -> None:
        place_fields = {op.field for op in decision.operations if op.field in {"departure", "destination"}}
        explicit_route = len(place_fields) > 1 and place_fields <= self._explicit_place_roles(raw)
        pending = self.state.state.pending
        for op in decision.operations:
            if op.field not in {"departure", "destination"}:
                continue
            old = getattr(self.state.state, op.field)
            if (pending and pending.topic in {"city", "gui_city"} and pending.field == op.field
                    and len(self._normal_text(op.value)) <= 4 and op.place_intent is None
                    and not decision.city_proposal and op.field not in self._explicit_place_roles(raw)):
                raise ValueError("正在补充城市，不能用城市短答覆盖原地点；请提供city_proposal或明确place_intent")
            if op.place_intent in {"reference", "supplement"} and op.base_value != old.value:
                raise ValueError(f"{op.field}的base_value不匹配当前地点，不能引用过期信息")
            if (old.status in {"resolved", "confirmed"} and old.location_type == "poi"
                    and self._normal_text(op.value) != self._normal_text(old.value)
                    and op.place_intent is None
                    and not explicit_route
                    and (decision.reference_kind == "prior_turn" or len(self._normal_text(op.value)) < 4)
                    and not re.search(r"改去|改到|改成|换去|换成|换到|改从", raw)):
                self.last_turn_trace["ambiguous_place_reference"] = {
                    "field": op.field, "value": op.value, "base_value": old.value}
                raise ValueError(f"{op.field}已有已核实地点；请用place_intent明确本轮是在引用、补充还是替换，不能直接用简称覆盖")
        proposal = decision.city_proposal
        if proposal:
            rejected_city = self.last_turn_trace.get("rejected_city", {})
            if (rejected_city.get("field") == proposal.field
                    and rejected_city.get("city") == proposal.city.removesuffix("市")):
                raise ValueError("本轮刚否定的城市不能再次作为已提供城市或确认提案")
            if proposal.evidence not in raw:
                raise ValueError("城市提案缺少本轮原话依据")
            if proposal.mode == "provided" and proposal.city.removesuffix("市") not in raw.replace(" ", ""):
                raise ValueError("用户提供的城市必须在本轮原话中出现；推测城市应先提出确认")
            value = getattr(self.state.state, proposal.field).value
            op = next((o for o in decision.operations if o.field == proposal.field), None)
            if op and op.place_intent != "reference":
                value = f"{value} {op.value}" if op.place_intent == "supplement" else op.value
            if not value or self._normal_text(proposal.place_hint) != self._normal_text(value):
                raise ValueError("城市提案必须绑定本轮正在核实的地点线索")

    def _failure_record(self, stage: str, exc: Exception) -> dict:
        p, s = self.state.state.pending, self.state.state
        kind = {"api": "api_error", "json": "json_parse", "schema": "schema_validation",
                "business": "business_evidence", "address_search": "address_or_match_error",
                "city_reply": "city_reply_error"}.get(stage, "runtime_error")
        failure = {"stage": stage, "type": kind, "exception": type(exc).__name__,
                   "pending_kind": p.kind if p else None, "pending_field": p.field if p else None,
                   "state_version": s.version}
        self.last_turn_trace.setdefault("failures", []).append(failure)
        return failure

    def _understand(self, user_text: str) -> TurnDecision:
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "system", "content": "输出必须符合此 JSON Schema：" + json.dumps(
                ModelDecision.model_json_schema(), ensure_ascii=False
            )},
            {"role": "system", "content": "当前上下文：" + json.dumps(self._context(), ensure_ascii=False)},
            *self.history[-12:],
            {"role": "user", "content": user_text},
        ]
        # The same bounded repair covers syntax, missing fields and empty shells.
        for attempt in range(2):
            answer = None
            record = {"raw_response": None, "attempt": attempt + 1}
            self.last_turn_trace.setdefault("model_attempts", []).append(record)
            stage = "api"
            try:
                answer = self.llm.chat(messages)
                record["raw_response"] = answer
                record["response_info"] = getattr(self.llm, "last_response_info", None)
                stage = "json"
                data = self._as_json(answer)
                record["returned_fields"] = list(data)
                stage = "schema"
                decision = ModelDecision.model_validate(data)
                self._turn_partial_decisions.append(decision)
                stage = "business"
                self._validate_dialogue_links(decision, user_text)
                self._validate_place_followup(decision, user_text)
                decision = self._complete_turn_decision(decision, user_text)
                if set(decision.answered_requests) - set(self.state.state.unhandled_requests):
                    raise ValueError("只能回应当前unhandled_requests中实际存在的要求")
                if (decision.next_action == "SEARCH_PLACE"
                        and not getattr(self.state.state, decision.target_field).value
                        and not any(o.field == decision.target_field for o in decision.operations)):
                    raise ValueError("新地点线索必须通过有原话证据的operations保存，不能仅给search_query")
                pending = self.state.state.pending
                if (pending and pending.kind == "candidates" and decision.dialogue_act == "select_candidate"
                        and any(o.field == pending.field for o in decision.operations)):
                    raise ValueError("不能同时按旧候选序号选择、又改写同一个地点；请明确最终意图")
                if (decision.question and not self._specific_question(decision.question)
                        and not decision.operations and not decision.answer):
                    raise ValueError("请保留用户已给的线索，询问具体缺口，不能仅让用户重说需求")
                if ((self.state.state.understanding_issue or self.state.state.unhandled_requests)
                        and decision.dialogue_act == "confirm"
                        and not decision.operations):
                    raise ValueError("上一轮表达尚未处理，需先澄清，不能确认旧摘要")
                record["defaulted_fields"] = sorted(set(ModelDecision.model_fields) - decision.model_fields_set)
                self.last_turn_trace["decision"] = decision.model_dump()
                self._trace_decision(decision)
                return decision
            except (ValueError, TypeError) as exc:
                record["failure"] = self._failure_record(stage, exc)
                record["validation_error"] = str(exc)[:2000]
                record["response_info"] = getattr(self.llm, "last_response_info", None)
                if attempt:
                    raise
                messages = messages + ([{"role": "assistant", "content": answer[:4000]}] if answer else []) + [
                    {"role": "user", "content": (
                        "请修复本轮决策并只输出一个 JSON 对象。明确提供 dialogue_act、operations、next_action。"
                        "保留已理解部分；局部不明确不能清空全部信息。answer回答本轮问题，question只问具体缺口。"
                        "evidence逐字引用本轮原话。不要通过空对象或旧需求摘要跳过修改。错误：" + str(exc)[:2000]
                    )},
                ]
            except Exception as exc:
                record["failure"] = self._failure_record(stage, exc)
                raise

    @staticmethod
    def _trace_decision(decision: TurnDecision) -> None:
        if os.getenv("AGENT_DEBUG") == "1":
            print("[Agent DEBUG]", json.dumps({
                "dialogue_act": decision.dialogue_act,
                "reference_kind": decision.reference_kind,
                "next_action": decision.next_action,
                "target_field": decision.target_field,
                "candidate_index": decision.candidate_index,
                "fields_proposed": [o.field for o in decision.operations],
                "explicit_fields": sorted(decision.model_fields_set),
                "question": decision.question,
                "answer": decision.answer,
            }, ensure_ascii=False), file=sys.stderr)

    @staticmethod
    def _clearly_confirms(text: str) -> bool:
        """仅作最终授权安全门；自然语义仍由 LLM 理解。"""
        value = re.sub(r"[\s，,。！!？?~～]", "", text)
        return value in {
            "确认", "是的", "对", "对的", "对就是这样", "就是这样",
            "没问题", "就这样", "可以", "好的", "好", "嗯对", "嗯是的",
        }

    @staticmethod
    def _is_candidate_affirmation(raw: str) -> bool:
        return RequirementAgent._normal_text(raw) in {
            "是", "是的", "对", "对的", "没错", "就是这个", "就是这里", "就是那个",
            "对的就是这个", "对就是这个", "没错就是这个", "是的就是这里", "确认",
        }

    def _reply(self, text: str) -> AgentReply:
        s = self.state.state
        if self.last_turn_trace.get("partial_recovery"):
            fields = self.last_turn_trace.get("fields_changed", [])
            if "已记下：车费最高" in text or "已取消预算限制" in text:
                fields = [field for field in fields if field != "max_price_yuan"]
            text = self._join_response(self._acknowledge(fields), text)
        if self._turn_memory_notice:
            text = self._join_response(text, self._turn_memory_notice)
        self.last_turn_trace.update(reply=text, status=s.status)
        self.last_turn_trace["outcome"] = (
            "failed" if s.understanding_issue else "partial" if self.last_turn_trace.get("rejected")
            or s.clarifications or (s.pending and s.pending.kind in {"clarify", "candidates", "verify_place"})
            else "processed"
        )
        if os.getenv("AGENT_DEBUG") == "1":
            print("[Agent TURN]", json.dumps(self.last_turn_trace, ensure_ascii=False), file=sys.stderr)
        result = AgentReply(
            reply_text=text, status=s.status,
            waiting_for_user=s.status in {"collecting", "confirming", "waiting_gui_user"},
            ready_for_gui=self.state.can_execute_gui(),
        )
        self.last_reply = result
        return result

    def process(self, user_text: str) -> str:
        """与原工程兼容：直接返回回复文本；适配 ASR 用 process_turn()."""
        return self.process_turn(user_text).reply_text

    def _handle_literal_candidates(self, raw: str) -> str | None:
        """只处理完整、明确的选项短句；包含修改或否定的复合句仍交给模型。"""
        pending = self.state.state.pending
        if not pending or pending.kind != "candidates":
            return None
        text = self._normal_text(raw)
        match = re.fullmatch(
            r"(?:我选|我要|选|选择|就选|就要|就)?第?([一二两三四五六七八九零0-9]+)(?:个|家|项|号)?(?:吧|就行|那个)?",
            text,
        )
        if match:
            number = match.group(1)
            index = int(number) if number.isascii() and number.isdigit() else {
                "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
                "六": 6, "七": 7, "八": 8, "九": 9, "零": 0,
            }.get(number, 0)
            visible_count = len(pending.candidates[
                pending.page * self.address_page_size:(pending.page + 1) * self.address_page_size
            ])
            if not 1 <= index <= visible_count:
                return self._render_candidates("当前这页没有这个选项，请按本页序号选择，或说“换一批”。")
            return self._handle_pending_candidates(TurnDecision(
                dialogue_act="select_candidate", candidate_index=index,
                next_action="PRESENT_CANDIDATES",
            ))
        if text in {"换一批", "下一批", "下一页"}:
            return self._handle_pending_candidates(TurnDecision(dialogue_act="next_candidates"))
        if text in {"不是", "不是那个", "不是这里", "都不是", "都不合适"}:
            return self._handle_pending_candidates(TurnDecision(dialogue_act="reject_candidates"))
        if self._is_candidate_affirmation(raw):
            if pending.version != self.state.state.version:
                field = pending.field
                self.state.complete_pending(field)
                query = getattr(self.state.state, field).value
                return self._search_place(field, query) if query else self._ask("候选已变化，请补充当前地点名称。", field)
            visible_count = len(pending.candidates[
                pending.page * self.address_page_size:(pending.page + 1) * self.address_page_size
            ])
            if visible_count == 1:
                return self._handle_pending_candidates(TurnDecision(
                    dialogue_act="select_candidate", candidate_index=1,
                ))
            return self._render_candidates("请告诉我您选第几个地点。")
        return None

    def _literal_budget_decision(self, raw: str) -> TurnDecision | None:
        """完整的纯预算短句可直接提取；多地点、多金额及改口由模型理解。"""
        # 数字片段之间的标点不能直接删除，例如“20，5”不能变成205。
        if re.search(r"\d\s*[,，:：;；、。]\s*\d", raw):
            return None
        text = self._normal_text(raw)
        pending = self.state.state.pending
        bare = re.fullmatch(r"\d{1,5}(?:\.\d{1,2})?(?:元|块钱|块)?", text)
        if pending and pending.kind == "clarify" and pending.field == "max_price_yuan" and bare:
            value = self.state.normalize_price(text)
            if value is None:
                return None
        elif text in {"取消预算", "取消预算限制", "不限预算", "预算不限", "不限制预算"}:
            value = "不限"
        else:
            amount = r"(?P<amount>\d{1,5}(?:\.\d{1,2})?)"
            lead = r"(?:我(?:只要|只想|想|要)?(?:打车|打|坐车|坐)?|打车|车费|预算|价格)?"
            tail = r"(?:的|就行|就好)?(?:(?:不然|否则)(?:太贵了|就不打了|就不打|不打了))?"
            patterns = (
                lead + amount + r"(?:元|块钱|块)(?:以下|以内|之内)" + tail,
                lead + r"(?:最多|不超过|不能超过|最高|上限(?:是|为)?)" + amount + r"(?:元|块钱|块)?" + tail,
                r"超过" + amount + r"(?:元|块钱|块)(?:我)?就不(?:打车|打|坐车|坐)(?:了)?",
            )
            match = next((m for pattern in patterns if (m := re.fullmatch(pattern, text))), None)
            if not match:
                return None
            value = match.group("amount")
        return TurnDecision(
            dialogue_act="modify", next_action="CONFIRM_REQUIREMENT", target_field="max_price_yuan",
            operations=[StateOperation(field="max_price_yuan", value=value, evidence=raw)],
        )

    def interpret_gui_reply(self, question, user_text: str):
        """Reuse this agent's language model for the execution-specific question."""
        from gui_session import interpret_gui_reply
        return interpret_gui_reply(question, user_text, self.llm)

    def process_turn(self, user_text: str) -> AgentReply:
        raw = user_text.strip()
        self.last_turn_trace = {"user_text": raw, "version_before": self.state.state.version}
        self._turn_followup = None
        self._turn_memory_notice = None
        self._turn_partial_decisions = []
        if not raw:
            pending = self.state.state.pending
            if pending and pending.kind == "candidates":
                return self._reply(self._render_candidates("刚才没有听到有效内容，请继续选择。"))
            if pending:
                return self._reply(pending.text)
            return self._reply("您想从哪里出发、去哪里呢？您可以慢慢说。")
        s = self.state.state
        if s.status == "waiting_gui_user":
            return self._reply(s.gui_question.text if s.gui_question else "正在等待本次 GUI 问题的回答。")
        if s.status in {"confirmed", "executing", "completed", "cancelled"}:
            return self._reply("本次需求已经确认或结束。新的行程请重新开始一个会话。")

        city_reply = self._handle_city_followup(raw)
        if city_reply is not None:
            result = self._reply(city_reply)
            self._remember_turn(raw, result.reply_text)
            return result

        if s.unhandled_requests and self._clearly_confirms(raw):
            question, field = self._default_question()
            result = self._reply(self._ask(question, field))
            self._remember_turn(raw, result.reply_text)
            return result

        try:
            verification_reply = self._handle_place_verification(raw)
        except Exception as exc:
            return self._memory_failure_reply(raw, exc)
        if verification_reply is not None:
            result = self._reply(verification_reply)
            self._remember_turn(raw, result.reply_text)
            return result

        literal_reply = self._handle_literal_candidates(raw)
        if literal_reply is not None:
            result = self._reply(literal_reply)
            self._remember_turn(raw, result.reply_text)
            return result

        try:
            self._prepare_memory_turn(raw)
            self._turn_followup = self.state.place_followup()
            self.last_turn_trace["active_place_question"] = self._turn_followup
            alias = self._infer_memory_alias(raw)
            if alias and self._is_address_question(raw) and not re.search(r"[，,；;]", raw):
                result = self._reply(self._start_place_verification(self._field_for_alias(alias), alias))
                self._remember_turn(raw, result.reply_text)
                return result
        except Exception as exc:
            return self._memory_failure_reply(raw, exc)
        if self._turn_rejection_only:
            result = self._reply(self._place_correction_question())
            self._remember_turn(raw, result.reply_text)
            return result
        # “回家”只重复了已知意图，没有提供新地址；地址澄清直接由会话状态处理。
        if (self._turn_new_alias_request
                and self._is_alias_only_request(raw, self._turn_new_alias_request)):
            request = s.saved_place_request
            result = self._reply(self._ask(
                self._saved_place_question(repeated=request.reason == "correction"), request.field
            ))
            self._remember_turn(raw, result.reply_text)
            return result
        try:
            decision = (self._literal_saved_place_decision(raw)
                        or self._literal_budget_decision(raw) or self._understand(raw))
        except Exception as exc:
            # 不能把所有错误都归咎于用户表达；模型/接口失败应能诊断。
            self.last_turn_trace.update(error_type=type(exc).__name__,
                                        response_info=getattr(self.llm, "last_response_info", None))
            if os.getenv("AGENT_DEBUG") == "1":
                print(f"[Agent DEBUG] 需求理解异常：{type(exc).__name__}: {exc}", file=sys.stderr)
            hint = self._followup_place_hint(raw)
            if hint and not (self._explicit_place_roles(raw) - {self._turn_followup["field"]}):
                # An unambiguous, single location answer can still be searched when
                # the model fails. It cannot resolve a POI or authorize the GUI.
                field = self._turn_followup["field"]
                decision = TurnDecision(dialogue_act="answer", next_action="SEARCH_PLACE",
                    target_field=field, search_query=hint,
                    operations=[StateOperation(field=field, value=hint, evidence=raw)])
                self.last_turn_trace["followup_recovery"] = "search_user_location_hint"
            else:
                partial = self._recover_partial_turn(raw)
                if partial:
                    decision = partial
                elif self._turn_memory_match:
                    alias, candidate = self._turn_memory_match
                    field = self._field_for_alias(alias)
                    self.state.set_place_from_candidate(field, candidate, source="memory", memory_alias=alias)
                    fallback_text = self._continue_after_tool()
                else:
                    fallback_text = self._recover_from_model_failure(raw)
                if partial is None:
                    reply = self._reply(fallback_text)
                    self._remember_turn(raw, reply.reply_text)
                    return reply

        if decision.answer and decision.answered_requests:
            s.unhandled_requests = [item for item in s.unhandled_requests if item not in decision.answered_requests]
            if s.understanding_issue_field is None and s.understanding_issue in decision.answered_requests:
                s.understanding_issue = None
            s.context_notes = [note for note in s.context_notes if not (
                note.field is None and note.kind == "processing_failure" and note.text in decision.answered_requests)]
            if s.pending and s.pending.kind == "clarify" and s.pending.field is None:
                s.pending = None
        if (decision.dialogue_act == "unclear" and not decision.operations and not decision.place_references
                and raw not in s.unhandled_requests):
            s.unhandled_requests.append(raw)

        # Older model responses used question for an informational answer.
        # Preserve those replies while the new contract separates the two.
        if decision.dialogue_act == "question" and decision.question and not decision.answer:
            decision = decision.model_copy(update={"answer": decision.question, "question": None})

        try:
            references, ref_rejected = self._validated_references(decision, raw)
            for ref in references:
                if ref.action in {"update", "reject", "skip"}:
                    if self._turn_rejected_field == ref.field:
                        continue
                    request = s.saved_place_request
                    if (ref.action == "update" and request and request.alias == ref.alias
                            and request.field == ref.field):
                        continue
                    self._reject_place(ref.field, raw, ref.alias, invalidate_memory=ref.action != "skip")
                    if ref.action == "skip":
                        request = s.saved_place_request
                        if request and request.field == ref.field:
                            self.pending_memory_alias = None
        except Exception as exc:
            return self._memory_failure_reply(raw, exc)

        # 模型理解出的其他地点否定同样需要撤销旧地点，不能被“字段齐全”覆盖。
        if (not self._turn_rejected_field and decision.dialogue_act == "reject_candidates"
                and decision.target_field in {"departure", "destination"}
                and not (s.pending and s.pending.kind == "candidates")):
            self._reject_place(decision.target_field, raw)

        # 避免将"超过20元就不打"误判为取消整项任务。
        conditional_budget = bool(re.search(r"(?:超过|高于|贵过).{0,12}(?:就不|不坐|不打)", raw))
        if (decision.dialogue_act == "cancel" and not decision.operations and not conditional_budget
                and (not references or any(word in raw for word in ("不打车", "不打了", "取消打车", "取消行程")))):
            self.state.cancel()
            result = self._reply("好的，本次打车需求已取消。")
            self._remember_turn(raw, result.reply_text)
            return result

        was_final = bool(s.pending and s.pending.kind == "final")
        changed, rejected = self.state.apply_operations(decision.operations, raw)
        rejected.extend(ref_rejected)
        for reason in rejected:
            failure = self._failure_record("business", ValueError(reason))
            failure["reason"] = reason
        provided_places = {op.field for op in decision.operations
                           if op.field in {"departure", "destination"}
                           and not any(r.startswith(op.field + ":") for r in rejected)}
        self.last_turn_trace.update(fields_changed=changed, rejected=rejected)
        try:
            for ref in references:
                if ref.action == "use":
                    self._resolve_reference(ref)
                    if ref.field not in changed:
                        changed.append(ref.field)
            verification = next((ref for ref in references if ref.action == "verify"), None)
            if verification:
                result = self._reply(self._start_place_verification(verification.field, verification.alias))
                self._remember_turn(raw, result.reply_text)
                return result
        except Exception as exc:
            return self._memory_failure_reply(raw, exc)
        if (self._turn_rejected_field and self._turn_rejected_field not in changed
                and self._turn_rejected_field not in provided_places):
            text = (self._ask(decision.question, self._turn_rejected_field)
                    if self._specific_question(decision.question) else self._place_correction_question())
            result = self._reply(self._join_response(decision.answer, text))
            self._remember_turn(raw, result.reply_text)
            return result
        if (not rejected and s.pending and s.pending.kind == "clarify"
                and decision.operations and (
                    s.pending.field is None
                    or any(op.field == s.pending.field for op in decision.operations)
                )):
            # 相同值也可以回答当前澄清问题；没有有效回答前不重新确认旧摘要。
            s.pending = None
        # 保存模型识别的历史指代，使用户随后说“跟你说过了”时上下文仍完整。
        if decision.reference_kind in {"past_trip", "saved_place"}:
            self.last_reference_kind = decision.reference_kind
        elif changed and "destination" in changed:
            self.last_reference_kind = "none"
        if rejected:
            # 不采纳证据不可靠的字段，但也不能丢掉模型提出的合理澄清问题。
            # 历史地点指代尤其不应回退成“我没理解”。
            budget_rejected = any(reason.startswith("max_price_yuan:") for reason in rejected)
            candidates_pending = s.pending if s.pending and s.pending.kind == "candidates" else None
            if candidates_pending:
                notice = ("预算还没有更新成功。请说一个有效的最高金额，例如“20元以内”。"
                          if budget_rejected else
                          "这次修改没有核实，原来的候选还在。请重新说明要修改的内容，或按序号选择。")
                text = self._render_candidates(notice)
            elif budget_rejected:
                question = "预算还没有更新成功。请说一个有效的最高金额，例如“20元以内”；也可以说“取消预算限制”。"
                text = self._ask(question, "max_price_yuan")
            elif decision.reference_kind in {"past_trip", "saved_place"}:
                text = self._ask(self._question_for_missing_history(), "destination")
            elif self._specific_question(decision.question) and not changed:
                text = self._ask(decision.question.strip(), decision.target_field)
            else:
                text = self._ask("我听到了您的需求，但还有一处不太确定。"
                                 "您能再补充一下具体地点或要修改的内容吗？", "destination")
            questions = {
                "max_price_yuan": "预算还没有更新成功。您的最高预算是多少？例如“20元以内”。",
                "departure_time": "出发时间还没有核实。您想几点出发？",
                "departure": "上车地点还没有核实。您想从哪里出发？",
                "destination": "目的地还没有核实。您想去哪里？",
                "vehicle": "车型要求还没有核实。您希望怎么修改？",
                "price_preference": "价格偏好还没有核实。您希望怎么修改？",
            }
            rejected_fields = {reason.split(":", 1)[0] for reason in rejected}
            for field in questions:
                if field not in rejected_fields:
                    continue
                if candidates_pending and candidates_pending.field == field:
                    continue
                question = questions[field] if changed or len(rejected_fields) > 1 or candidates_pending else text
                self.state.require_clarification(field, question)
            if candidates_pending:
                s.pending = candidates_pending
            elif s.clarifications:
                field = next(iter(s.clarifications))
                text = s.clarifications[field]
                self.state.require_clarification(field, text)
            result = self._reply(self._join_response(self._acknowledge(changed), text))
            self._remember_turn(raw, result.reply_text)
            return result

        if decision.city_proposal:
            text = self._advance(decision, changed_fields=changed)
            result = self._reply(self._join_response(self._acknowledge(changed), text))
            self._remember_turn(raw, result.reply_text)
            return result

        # "确认，但改成商务车"必须先修改字段、重新生成摘要，不能沿用旧确认。
        if (was_final and decision.dialogue_act == "confirm"
                and not changed and not decision.operations and not decision.answer
                and not decision.question and self._clearly_confirms(raw)):
            if self.state.confirm_current_version():
                result = self._reply("已确认完整行程需求。下一步仅打开滴滴查看实际报价，不会直接叫车或支付。")
                self._remember_turn(raw, result.reply_text)
                return result

        if self.state.state.pending and self.state.state.pending.kind == "candidates":
            if decision.question:
                self.state.add_note(raw, decision.target_field or s.pending.field)
            result_text = self._handle_pending_candidates(decision)
            if result_text is not None:
                result_text = self._join_response(
                    self._acknowledge([f for f in changed if f != "max_price_yuan"]), result_text)
                if "max_price_yuan" in changed:
                    budget = s.max_price_yuan.value
                    notice = f"已记下：车费最高 {budget} 元，超过则不叫车。" if budget else "已取消预算限制。"
                    result_text = notice + "\n" + result_text
                result = self._reply(result_text)
                self._remember_turn(raw, result.reply_text)
                return result

        # Repeating the same unresolved keyword is still an answer/retry. It must
        # not get stuck merely because apply_operations correctly left version alone.
        advance_fields = list(dict.fromkeys(changed + [op.field for op in decision.operations
                             if op.field in provided_places and getattr(s, op.field).status == "unresolved"]))
        text = self._advance(decision, changed_fields=advance_fields)
        if "max_price_yuan" in changed and s.pending and s.pending.kind in {"clarify", "verify_place"}:
            budget = s.max_price_yuan.value
            notice = f"已记下：车费最高 {budget} 元，超过则不叫车。" if budget else "已取消预算限制。"
            text = notice + "\n" + text
        result = self._reply(text)
        self._remember_turn(raw, result.reply_text)
        return result

    def _remember_turn(self, user_text: str, reply: str) -> None:
        s = self.state.state
        if s.pending and s.pending.kind in {"clarify", "verify_place"}:
            self.state.add_note(user_text, s.pending.field)
        self.history.extend([
            {"role": "user", "content": user_text},
            {"role": "assistant", "content": reply},
        ])
        self.history = self.history[-12:]

    def _handle_pending_candidates(self, decision: TurnDecision) -> str | None:
        pending = self.state.state.pending
        if pending is None or pending.kind != "candidates":
            return None
        if decision.dialogue_act == "next_candidates":
            new_page = pending.page + 1
            if new_page * self.address_page_size >= len(pending.candidates):
                self.state.set_pending(PendingQuestion(
                    kind="clarify", field=pending.field, text="候选地点都不合适，能再告诉我附近的地标或完整名称吗？",
                    version=self.state.state.version,
                ))
                return self.state.state.pending.text
            pending.page = new_page
            return self._render_candidates()
        if decision.dialogue_act == "reject_candidates":
            # 否定旧候选后必须关闭候选等待，否则下一轮会被旧列表拦截。
            question = decision.question if self._specific_question(decision.question) else "好的，这些都不是。您记得正确地点附近的路名或地标吗？"
            return self._join_response(decision.answer, self._ask(question, pending.field))
        if decision.dialogue_act == "select_candidate" and decision.candidate_index is not None:
            index = pending.page * self.address_page_size + decision.candidate_index - 1
            start = pending.page * self.address_page_size
            end = min(start + self.address_page_size, len(pending.candidates))
            if index < start or index >= end:
                return "当前这页没有这个选项。请说“第一个”或“第二个”，也可以补充地点。"
            candidate = pending.candidates[index]
            field = pending.field
            if field not in {"departure", "destination"}:
                return "地点选择出现异常，请重新描述地点。"
            if candidate.source == "memory":
                # 历史地点可能已经变更，仍须重新核实后才能最终确认。
                self.state.complete_pending(field)
                self.state.state.version += 1
                setattr(self.state.state, field, PlaceValue(
                    value=candidate.name, raw_text=candidate.name,
                    source="memory", status="unresolved",
                ))
                return self._search_place(field, candidate.name)
            self.state.set_place_from_candidate(field, candidate)
            self._remember_pending_alias(field, candidate)
            text = self._continue_after_tool()
            return self._join_response(decision.answer, text)
        if decision.answer or self._specific_question(decision.question):
            if (decision.dialogue_act == "modify" and decision.target_field
                    and not decision.operations and decision.target_field != pending.field):
                self.state.require_clarification(decision.target_field, decision.question or "请说明要修改的内容。")
            response = self._join_response(decision.answer, decision.question)
            return response + "\n刚才的地点候选仍保留，您可以继续选择或补充线索。"
        return self._render_candidates("这些地点还没有选定。您可以说“第一个”“第二个”，也可以直接补充地点名称。")

    def _render_candidates(self, notice: str = "") -> str:
        p = self.state.state.pending
        if not p or p.kind != "candidates":
            return "请告诉我具体地点。"
        start = p.page * self.address_page_size
        subset = p.candidates[start:start + self.address_page_size]
        labels = ["第一个", "第二个"]
        role = "上车地点" if p.field == "departure" else "目的地"
        lines = [notice] if notice else []
        if len(p.candidates) == 1:
            c = p.candidates[0]
            place_text = c.name + (f"，地址是{c.address}" if c.address else "")
            check = "您是要从这里上车吗？" if p.field == "departure" else "您是要去这里吗？"
            lines.append(f"我查到一个可能的{role}：{place_text}。{check}请回答“是”或“不是”。")
            return "\n".join(lines)
        lines.append(f"我找到几个可能的{role}，请您听听：")
        for idx, c in enumerate(subset):
            lines.append(f"{labels[idx]}：{c.name}" + (f"，{c.address}" if c.address else ""))
        lines.append("请说“第一个”或“第二个”；都不合适可以说“换一批”，也可以告诉我附近的地标。")
        return "\n".join(lines)

    def _start_candidates(self, field: str, candidates: list[PlaceCandidate]) -> str:
        self.state.set_pending(PendingQuestion(
            kind="candidates", field=field, candidates=candidates,
            version=self.state.state.version,
        ))
        self.state.state.status = "collecting"
        return self._render_candidates()

    def _handle_city_followup(self, raw: str) -> str | None:
        p = self.state.state.pending
        if not p or p.topic not in {"city", "gui_city"} or p.field not in {"departure", "destination"}:
            return None
        field = p.field
        if self._normal_text(raw) in {"不打了", "取消行程", "取消", "算了"}:
            self.state.cancel()
            return "好的，本次行程已取消。"
        if p.confirmation_mode == "confirm_city":
            slot = getattr(self.state.state, field)
            if p.version != self.state.state.version or p.proposal_query != slot.value:
                text = f"当前地点信息已有变化。您现在说的“{slot.value or '这个地点'}”在哪个城市？"
                self.state.state.clarifications[field] = text
                self.state.set_pending(PendingQuestion(kind="clarify", field=field, text=text,
                    topic="city", version=self.state.state.version))
                return text
            if self._is_candidate_affirmation(raw):
                self.state.set_search_city(field, p.proposed_city.removesuffix("市"))
                return self._continue_after_tool() if slot.location_type == "device" else self._search_place(field, slot.value)
            text = self._normal_text(raw)
            if text in {"不", "不是", "不对", "不是这个", "不是这里", "不是那个城市"} or text.startswith(("不对", "不是")):
                self.last_turn_trace["rejected_city"] = {"field": field, "city": p.proposed_city.removesuffix("市")}
                self.state.add_note(f"用户否定了检索城市{p.proposed_city}：{raw}", field, "rejected")
                if self.state.state.search_cities.get(field) == p.proposed_city.removesuffix("市"):
                    self.state.state.search_cities.pop(field, None)
                question = f"好的，不采用刚才的城市。您说的“{slot.value}”在哪个城市？"
                self.state.state.clarifications[field] = question
                self.state.set_pending(PendingQuestion(kind="clarify", field=field, text=question,
                    topic="city", version=self.state.state.version))
                if text in {"不", "不是", "不对", "不是这个", "不是这里", "不是那个城市"}:
                    return question
                return None  # A negative plus a new city is a full semantic turn.
        manual = self._normal_text(raw) in {"已选好", "选好了", "已经选好", "已切换", "重试", "继续"}
        if manual and p.topic == "gui_city":
            self.state.set_search_city(field, None, use_app=True)
            return self._continue_after_tool()
        if self._is_candidate_affirmation(raw):
            return p.text
        if self._normal_text(raw).startswith(("不对", "不是")):
            return None
        from address_service import AddressService
        reader = self.address_service if getattr(self.address_service, "supports_contextual_search", False) is True else AddressService("", llm=self.llm)
        try:
            city = reader.resolve_city_reply(raw)
        except Exception as exc:
            self._failure_record("city_reply", exc)
            return "这次城市还没识别清楚，原地点已保留。请说城市名称，例如“上海”；也可以补充完整地点名称。"
        if city is None:
            return None  # A new route, cancellation or question uses normal understanding.
        self.state.set_search_city(field, city)
        self.last_turn_trace["city_answer"] = {"field": field, "city": city}
        slot = getattr(self.state.state, field)
        if slot.location_type == "device":
            return self._continue_after_tool()
        if slot.value:
            return self._search_place(field, slot.value)
        return self._ask(f"已按{city}检索。请告诉我具体的{'上车地点' if field == 'departure' else '目的地'}名称。", field)

    def _search_place(self, field: str, query: str) -> str:
        if not self.address_service:
            # 地图未接通时保留用户线索，并明确解释无法核实；不能假装搜索成功。
            place = getattr(self.state.state, field).value or query
            return self._ask(
                f"我记下了“{place}”。但目前地图查询还没有接通，暂时无法通过地图核实具体地点。"
                "您记得是哪个校区，或者附近有什么路名、建筑吗？", field
            )
        if not self.policy.search_is_actionable(query):
            return self._ask("您说的地点还不够具体，能告诉我名称或附近的标志性建筑吗？", field)
        if os.getenv("AGENT_DEBUG") == "1":
            print(f"[Agent DEBUG] 地图检索请求：field={field}, query={query!r}", file=sys.stderr)
        if getattr(self.address_service, "supports_contextual_search", False) is True:
            result = self.address_service.search(query, city=self.state.state.search_cities.get(field),
                original_query=getattr(self.state.state, field).raw_text or getattr(self.state.state, field).value or query)
        else:
            result = self.address_service.search(query)
        if result.error:
            failure = self._failure_record("address_search", RuntimeError(result.error))
            failure["error"] = result.error
        if result.city:
            self.state.state.search_cities[field] = result.city
        if os.getenv("AGENT_DEBUG") == "1":
            print(json.dumps({
                "map_result_status": result.status,
                "candidate_count": len(result.candidates),
                "error_type": result.error or None,
            }, ensure_ascii=False), file=sys.stderr)
        if result.status in {"needs_city", "clarify"}:
            text = result.question or f"请补充“{query}”所在城市和具体校区或地标。"
            if result.status == "needs_city":
                # Tool prose alone is not an executable city proposal. Keep the
                # question open unless a validated CityProposal created it.
                place = getattr(self.state.state, field).value or query
                text = f"“{place}”具体在哪个城市？也可以补充完整地点名称或校区。"
            self.state.set_pending(PendingQuestion(kind="clarify", field=field, text=text,
                topic="city" if result.status == "needs_city" else "place", version=self.state.state.version))
            return text
        if result.status == "matched" and result.selected:
            # 简短简称即使恰好与某个 POI 名称相同，也不应自动认定校区/地点。
            # 对这类短查询要求用户确认，避免“西交”直接被当成一个确定地址。
            if len("".join(query.split())) < 4 and result.candidates:
                return self._start_candidates(field, result.candidates)
            self.state.set_place_from_candidate(field, result.selected)
            self._remember_pending_alias(field, result.selected)
            return self._continue_after_tool()
        if result.status == "ambiguous" and result.candidates:
            return self._start_candidates(field, result.candidates)
        if result.status == "not_found":
            return self._ask(f"暂时没找到“{query}”，您能补充更完整的名称或附近地标吗？", field)
        if result.question:
            return self._ask(result.question, field)
        return self._ask(f"我记下了“{query}”。地图服务暂时不可用，地点还未核实，您可以稍后重试。", field)

    def _lookup_memory(self, field: str, query: str) -> str:
        if field not in {"departure", "destination"}:
            field = "destination"
        if self.memory_service is None:
            return self._ask("我还没有保存过这个地点。您能说说它叫什么，或在什么位置吗？", field)
        found = self.memory_service.search(self.user_id, query)
        if not found:
            if self.pending_memory_alias:
                return self._ask(self._saved_place_question(repeated=True), field)
            return self._ask("我没有找到您以前保存的这个地点，您还记得名字或附近地标吗？", field)
        # 已授权地点也只作为待确认候选，不直接默认为本次目的地。
        return self._start_candidates(field, found)

    def _question_for_missing_history(self, raw: str | None = None) -> str:
        # 缺少长期记忆与地点 API 是两回事；应承认“不知道”，而不是机械重问。
        if self.memory_service is None:
            return ("我记得您刚才说的是以前去过的地方，但这里没有保存可查询的上次出行记录。"
                    "您还记得它的名字，或者附近有什么标志性建筑吗？")
        return ("我明白您想去以前去过的地方，但现有记录还没有定位到具体地址。"
                "您还记得它大概是医院、学校，还是其他地方吗？")

    @staticmethod
    def _specific_question(question: str | None) -> bool:
        if not question or not 2 <= len(question.strip()) <= 300:
            return False
        generic = {"请再说一遍", "请您重新说一下您的需求", "请您重新说一下需求", "请重新描述需求"}
        return question.strip().rstrip("。！？?!") not in generic

    def _memory_failure_reply(self, raw: str, exc: Exception) -> AgentReply:
        if os.getenv("AGENT_DEBUG") == "1":
            print(f"[Agent DEBUG] 地点记忆异常：{type(exc).__name__}: {exc}", file=sys.stderr)
        s = self.state.state
        text = "地点记忆暂时无法读取，已记录的行程还在。请稍后重试，或直接告诉我具体的上车地点和目的地。"
        if s.pending and s.pending.kind in {"candidates", "verify_place"}:
            text += "\n" + s.pending.text
        else:
            self.state.require_clarification("destination", text)
        result = self._reply(text)
        self._remember_turn(raw, result.reply_text)
        return result

    def _recover_from_model_failure(self, raw: str) -> str:
        """仅作接口/结构化失败的安全兜底，不用它替代正常 LLM 理解。"""
        reference_question = self._offer_existing_place(raw)
        if reference_question:
            return reference_question
        old = self.state.state.pending
        field = None
        if re.search(r"预算|车费|便宜|贵|元|块", raw):
            field = "max_price_yuan"
        elif re.search(r"上车|出发地|起点|从(?!现在|今天|明天|后天|上午|下午|晚上|早上|中午)", raw):
            field = "departure"
        elif re.search(r"时间|几点|[一二三四五六七八九十两0-9]\s*点|明天|今天|上午|下午|晚上", raw):
            field = "departure_time"
        elif re.search(r"去|到|目的地|终点|地点", raw):
            field = "destination"
        if field is None and self._turn_followup:
            field = self._turn_followup["field"]
        if field is None and raw not in self.state.state.unhandled_requests:
            self.state.state.unhandled_requests.append(raw)
        s = self.state.state
        s.understanding_issue, s.understanding_issue_field = raw, field
        s.confirmed_version, s.status = None, "collecting"
        self.state.add_note(raw, field, "processing_failure")
        questions = {
            "departure_time": "刚才这次时间修改没有处理成功，原行程还在。您想改成什么时候出发？",
            "departure": "刚才这次上车地点没有处理成功。您想从哪里出发？",
            "destination": "刚才这次目的地没有处理成功。您想去哪里？",
            "max_price_yuan": "刚才这次价格要求没有处理成功。您希望怎样调整预算或价格偏好？",
        }
        if field:
            s.clarifications[field] = questions[field]
        if old and old.kind == "candidates":
            # 失败不代表用户否定了候选，不能覆盖 pending 或丢掉分页位置。
            return self._render_candidates("刚才没能处理这句话，原来的候选还在。请再说一次要修改的内容，或按序号选择。")
        if old and old.kind == "clarify":
            if self._turn_followup and field == self._turn_followup["field"]:
                text = f"您刚才说的“{raw[:80]}”暂时未能处理成功，原行程和这条信息都保留了，地点尚未更新。您可以重试这条信息，或换个说法。"
                s.clarifications[field] = text
                return self._ask(text, field)
            if old.field == "destination" and self.pending_memory_alias:
                return self._ask("刚才暂时没能处理新地址。请再说一次小区名、路名或附近地标。", "destination")
            return "刚才没能处理这句话，已记录的需求还在。" + old.text
        if old and old.kind == "final":
            if field:
                return self._ask(questions[field], field)
            # 未处理的修改不能沿用旧摘要授权 GUI；请用户重述修改而不是重报目的地。
            if any(word in raw for word in ("元", "块", "预算", "车费", "贵", "便宜")):
                return self._ask("刚才没能处理这次价格修改。您的最高预算是多少？例如“20元以内”。", "max_price_yuan")
            if any(word in raw for word in ("从", "上车", "出发地")):
                return self._ask("刚才没能处理这次上车地点修改。您想从哪里出发？", "departure")
            return self._ask("刚才没能处理这次修改，已记录的行程还在。请再说一次要修改的内容。")
        # 兼容“去西交”这样的短句：记下确切原话，而不是一律要求用户重新说一遍。
        match = re.fullmatch(r"(?:我(?:想|要)?(?:去|到)|帮我去|去|到)\s*(.{1,35})", raw)
        if match and self.state.state.destination.status != "resolved":
            place = match.group(1).strip("，,。！!？? ")
            if place:
                self.state.state.destination = PlaceValue(
                    value=place, source="user", status="unresolved", raw_text=place
                )
                self.state.state.version += 1
                self.state.state.confirmed_version = None
                return self._ask(f"我记下了“{place}”。您能说说它的全名，或者附近有什么地标吗？", "destination")
        question, field = self._default_question()
        return self._ask("刚才没能处理这句话，已记录的需求还在。" + question, field)

    def _offer_existing_place(self, raw: str) -> str | None:
        reference = self.last_turn_trace.get("ambiguous_place_reference")
        if not reference or re.search(r"不去|不想去|不要去|不是|不对", raw):
            return None
        field = reference["field"]
        slot = getattr(self.state.state, field)
        if (slot.status not in {"resolved", "confirmed"} or slot.location_type != "poi"
                or slot.value != reference["base_value"] or slot.source not in {"map", "memory"}):
            return None
        self.state.state.confirmed_version = None
        candidate = PlaceCandidate(name=slot.value, address=slot.address or "", poi_id=slot.poi_id,
                                   source=slot.source, city=slot.city)
        self._start_candidates(field, [candidate])
        self.last_turn_trace["reference_recovery"] = "confirm_existing_verified_place"
        return self._render_candidates(f"您说的“{reference['value']}”是否仍指原来已核实的地点？"
                                       "如果要换地方，也可以直接告诉我新的地点名称。")

    def _ask(self, question: str, field: str | None = None) -> str:
        self.state.state.status = "collecting"
        old = self.state.state.pending
        if (old and old.kind == "clarify" and old.field == field and old.text == question
                and old.topic in {"city", "gui_city"}):
            old.version = self.state.state.version
            self.state.set_pending(old)
            return question
        self.state.set_pending(PendingQuestion(
            kind="clarify", field=field, text=question,
            version=self.state.state.version,
        ))
        return question

    def _default_question(self) -> tuple[str, str | None]:
        s = self.state.state
        if s.clarifications:
            field = next(iter(s.clarifications))
            return s.clarifications[field], field
        if s.unhandled_requests:
            return f"您提到“{s.unhandled_requests[0][:80]}”，具体希望我怎么处理？", None
        if s.understanding_issue:
            return "刚才那句话还没有处理完成，已有行程保留。请再说明想补充或修改的部分。", s.understanding_issue_field
        request = s.saved_place_request
        if request and getattr(s, request.field).status in {"missing", "unresolved"}:
            slot = getattr(s, request.field)
            if slot.value and s.pending and s.pending.kind == "clarify" and s.pending.field == request.field:
                return s.pending.text, request.field
            return self._saved_place_question(repeated=True), request.field
        if s.destination.status == "missing":
            return "您想去哪里呢？说地点名称或者附近的地标就可以。", "destination"
        if s.destination.status == "unresolved":
            return "您说的目的地具体是哪儿？还记得完整名称或附近有什么标志吗？", "destination"
        if s.departure.status in {"missing", "unresolved"}:
            return "您想从哪里上车？可以说小区门口或附近的地标。", "departure"
        if s.departure_time.status == "unresolved":
            return "您想几点出发呢？比如上午九点。", "departure_time"
        if s.pending and s.pending.kind == "clarify":
            return s.pending.text, s.pending.field
        return "还有什么需要补充或修改的吗？", None

    def _advance(self, decision: TurnDecision, changed_fields: list[str] | None = None) -> str:
        s = self.state.state
        self.state.restore_pending()
        if decision.city_proposal:
            proposal = decision.city_proposal
            if proposal.mode == "propose":
                return self.state.propose_city(proposal)
            self.state.set_search_city(proposal.field, proposal.city.removesuffix("市"))
            slot = getattr(s, proposal.field)
            return self._continue_after_tool() if slot.location_type == "device" else self._search_place(proposal.field, slot.value)

        # Consume newly supplied place information BEFORE replaying an old
        # clarification or a model acknowledgement. Querying is not POI confirmation.
        if decision.next_action in {"ASK_USER", "SEARCH_PLACE", "CONFIRM_REQUIREMENT"}:
            fields = list(changed_fields or [])
            if self._turn_followup and self._turn_followup["field"] in fields:
                field = self._turn_followup["field"]
                fields = [field] + [f for f in fields if f != field]
            for field in fields:
                if field not in {"departure", "destination"}:
                    continue
                slot = getattr(s, field)
                query = (decision.search_query if decision.target_field == field else None) or slot.value
                if slot.status == "unresolved" and self.policy.search_is_actionable(query):
                    reply = self._search_place(field, query)
                    answer = decision.answer if decision.dialogue_act == "question" else None
                    return self._join_response(answer, reply)

        if decision.answer:
            acknowledgement = self._acknowledge(changed_fields or [])
            answer = self._join_response(acknowledgement, decision.answer)
            if decision.question and self._specific_question(decision.question):
                if (decision.dialogue_act == "modify" and decision.target_field
                        and not any(o.field == decision.target_field for o in decision.operations)):
                    self.state.require_clarification(decision.target_field, decision.question)
                return self._join_response(answer, self._ask(decision.question, decision.target_field))
            if self.state.ready_for_confirmation():
                s.status, s.confirmed_version = "collecting", None
                self.state.set_pending(PendingQuestion(kind="information", text=answer, version=s.version))
                return answer
            # Continue tools for new concrete places, without discarding the answer.
            if any(f in {"departure", "destination"} for f in changed_fields or []):
                return self._join_response(answer, self._advance(
                    decision.model_copy(update={"answer": None}), changed_fields))
            if s.pending and s.pending.kind in {"clarify", "verify_place"}:
                return self._join_response(answer, s.pending.text)
            question, field = self._default_question()
            return self._join_response(answer, self._ask(question, field))

        # 本轮没有提供新的字段值时，先回答问题或明确待修改项，不能复用旧摘要。
        if s.pending and s.pending.kind == "verify_place":
            if decision.next_action == "ASK_USER" and self._specific_question(decision.question):
                return decision.question.strip() + "\n" + s.pending.text
            return s.pending.text

        if (s.pending and s.pending.kind == "clarify"
                and s.pending.field in {"departure", "destination"}
                and s.pending.field not in (changed_fields or [])
                and not self._specific_question(decision.question)):
            # A budget/time interjection does not request another identical map
            # lookup, nor erase the specific explanation of the previous failure.
            return s.pending.text

        searchable_update = self.address_service is not None and any(
            f in {"departure", "destination"} and getattr(s, f).status == "unresolved"
            and self.policy.search_is_actionable(getattr(s, f).value)
            for f in changed_fields or []
        )
        if (decision.next_action == "ASK_USER" and not searchable_update
                and self._specific_question(decision.question)
                and not (s.pending and s.pending.kind == "candidates")):
            field = decision.target_field
            if decision.dialogue_act in {"modify", "reject_candidates"} and field:
                self.state.require_clarification(field, decision.question.strip())
                return decision.question.strip()
            if self.state.ready_for_confirmation():
                # 答复已解决的信息问题不应变成一个必须补预算等字段的新障碍。
                s.status = "collecting"
                s.confirmed_version = None
                self.state.set_pending(PendingQuestion(kind="information", field=field,
                                            text=decision.question.strip(), version=s.version))
                return decision.question.strip()
            if s.pending and s.pending.kind == "clarify" and s.pending.field != field:
                return decision.question.strip() + "\n" + s.pending.text
            return self._ask(decision.question.strip(), field)

        if s.clarifications:
            question, field = self._default_question()
            return self._ask(question, field)

        if self.state.ready_for_confirmation():
            return self._make_confirmation()

        # 先尊重模型推荐动作，只有安全策略明确拒绝时才回退。
        action = self.policy.select(s, decision)
        if action == "LOOKUP_MEMORY":
            return self._lookup_memory(decision.target_field or "destination",
                                       decision.memory_query or decision.search_query or
                                       s.destination.value or "")
        if action == "SEARCH_PLACE":
            field = decision.target_field
            query = decision.search_query or getattr(s, field).value
            return self._search_place(field, query)

        # 无记录时明确回应用户的历史指代；地图 API 未配置不会让这一段变笨。
        if decision.reference_kind in {"past_trip", "saved_place"} and not self.memory_service:
            return self._ask(self._question_for_missing_history(), "destination")
        if (self.last_reference_kind in {"past_trip", "saved_place"}
                and s.destination.status in {"missing", "unresolved"}
                and decision.dialogue_act in {"answer", "unclear"} and not decision.operations):
            if self._specific_question(decision.question):
                # 避免直接照用模型的空泛提问或虚构已知历史。
                return self._ask("我明白您之前提过这个地方。这里还没有它的确切地址，"
                                 "您记得是在什么路附近，或者叫什么名字吗？", "destination")
            return self._ask(self._question_for_missing_history(), "destination")

        question, field = self._default_question()
        # 核心修复：目的地 missing/unresolved 也应优先使用 LLM 针对上下文生成的具体追问。
        # 上一版在这里覆盖了 question，导致用户越解释，Agent 越重复。
        if self._specific_question(decision.question) and (decision.target_field in {field, None}):
            question = decision.question.strip()

        # 模型企图提前确认时，程序兜底触发一次具体 POI 校验。
        if decision.next_action == "CONFIRM_REQUIREMENT":
            for locfield in ("destination", "departure"):
                place = getattr(s, locfield)
                if (place.status == "unresolved" and self.address_service
                        and self.policy.search_is_actionable(place.value)):
                    return self._search_place(locfield, place.value)

        # 对已存在但不明确的简称，避免回答“您想去哪里”这种从零开始的问题。
        if s.destination.status == "unresolved" and field == "destination" and not decision.question:
            question = f"您说的“{s.destination.value}”具体指哪里？能告诉我全名或附近地标吗？"
        return self._ask(question, field)

    @staticmethod
    def _join_response(*parts) -> str:
        return "\n".join(dict.fromkeys(p.strip() for p in parts if p and p.strip()))

    def _acknowledge(self, fields) -> str:
        labels = {"departure": "上车地点", "destination": "目的地", "departure_time": "时间",
                  "price_preference": "价格偏好", "max_price_yuan": "最高预算", "vehicle": "车型要求"}
        values = []
        for field in dict.fromkeys(fields):
            slot = getattr(self.state.state, field)
            if slot.value:
                suffix = "元" if field == "max_price_yuan" else ""
                values.append(f"{labels[field]}{'线索' if slot.status == 'unresolved' else ''}：{slot.value}{suffix}")
        return "已记下：" + "；".join(values) + "。" if values else ""

    def _continue_after_tool(self) -> str:
        s = self.state.state
        self.state.restore_pending()
        if s.pending and s.pending.kind == "candidates":
            return self._render_candidates()
        if not s.saved_place_request:
            for field in ("departure", "destination"):
                slot = getattr(s, field)
                if slot.memory_alias and slot.status in {"missing", "unresolved"}:
                    self.state.set_saved_place_request(SavedPlaceRequest(alias=slot.memory_alias, field=field))
                    break
        if s.clarifications or s.saved_place_request:
            question, field = self._default_question()
            return self._ask(question, field)
        if s.destination.status == "unresolved" and self.policy.search_is_actionable(s.destination.value):
            return self._search_place("destination", s.destination.value)
        if s.departure.status == "unresolved" and self.policy.search_is_actionable(s.departure.value):
            return self._search_place("departure", s.departure.value)
        if self.state.ready_for_confirmation():
            return self._make_confirmation()
        question, field = self._default_question()
        return self._ask(question, field)

    def _make_confirmation(self) -> str:
        s = self.state.state
        dep = s.departure.value or "未确认"
        if s.departure.location_type == "device":
            dep += "（以滴滴当前定位为候选，上车点需在页面核实）"
        lines = [
            "我再跟您核对一下这次行程：",
            f"从：{dep}", f"到：{s.destination.value}"
            + (f"（{s.destination.address}）" if s.destination.address else ""),
            f"出发时间：{s.departure_time.value}",
        ]
        if s.search_cities.get("departure"):
            lines.insert(1, f"出发城市：{s.search_cities['departure']}（实际上车点仍需核实）")
        elif s.use_app_city:
            lines.insert(1, "出发城市：使用您在滴滴当前选择的城市（实际上车点仍需核实）")
        if s.vehicle.value and s.vehicle.source == "user":
            lines.append(f"车型要求：{s.vehicle.value}")
        if s.price_preference.value:
            lines.append(f"偏好：{s.price_preference.value}")
        if s.budget_policy == "hard_limit" and s.max_price_yuan.value:
            lines.append(f"最高可接受预估车费：{s.max_price_yuan.value} 元，超过则不叫车")
        lines.append("这些需求对吗？请说“确认”或告诉我要修改的地方。确认后只去滴滴查看报价，不会直接叫车。")
        summary = "\n".join(lines)
        self.state.request_final_confirmation(summary)
        return summary
