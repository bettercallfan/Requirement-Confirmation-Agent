"""打车需求主动澄清 Agent：单主模型、结构化状态、受约束工具循环。"""
import json
import re
import os
import sys
from typing import Optional

from dialogue_policy import DialoguePolicy
from prompt import SYSTEM_PROMPT
from schema import AgentReply, PendingQuestion, PlaceCandidate, PlaceReference, PlaceValue, SavedPlaceRequest, StateOperation, TurnDecision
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
        # 记忆逻辑保持轻量：新别名尚无地址时暂存，地点一旦解析就自动写入 SQLite。
        self._turn_memory_match: Optional[tuple[str, PlaceCandidate]] = None
        self._turn_place_references: list[PlaceReference] = []
        self._turn_saved_places: list[dict] = []
        self._turn_new_alias_request: Optional[str] = None
        self._turn_rejected_field: Optional[str] = None
        self._turn_rejection_only = False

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
            self.state.state.saved_place_request = None
        elif request is None or request.alias != alias:
            self.state.state.saved_place_request = SavedPlaceRequest(alias=alias)

    @staticmethod
    def _as_json(text: str) -> dict:
        """接受纯 JSON、Markdown 围栏及带简短前言的 JSON；不接受半截对象。"""
        if not isinstance(text, str):
            raise ValueError("LLM 响应不是字符串")
        raw = text.strip()
        if raw.startswith("```"):
            parts = raw.splitlines()
            raw = "\n".join(parts[1:-1] if parts[-1].strip() == "```" else parts[1:]).strip()
        decoder = json.JSONDecoder()
        start = raw.find("{")
        if start >= 0:
            obj, _ = decoder.raw_decode(raw[start:])
            if isinstance(obj, dict):
                return obj
        raise ValueError("未找到合法 JSON 对象")

    def _context(self) -> dict:
        return {
            "requirements": self.state.dump(),
            "map_available": self.address_service is not None,
            "memory_available": self.memory_service is not None,
            "mentioned_saved_place": (
                {"alias": self._turn_memory_match[0], "name": self._turn_memory_match[1].name,
                 "address": self._turn_memory_match[1].address}
                if self._turn_memory_match else None
            ),
            "mentioned_saved_places": self._turn_saved_places,
            "pending_memory_alias": self.pending_memory_alias,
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
                surfaces.update({"我家", "自己家", "家里"})
            elif alias == "单位":
                surfaces.update({"公司", "我单位", "我的公司"})
            for surface in sorted(surfaces, key=len, reverse=True):
                for match in re.finditer(re.escape(surface), norm):
                    before, after = norm[:match.start()], norm[match.end():]
                    strong = surface in {"我家", "自己家", "家里", "我单位", "我的公司"}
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

    def _infer_use_references(self, raw: str) -> list[PlaceReference]:
        norm = re.sub(r"\s+", "", raw or "").lower()
        references = []
        for alias, surface, start, end in self._alias_mentions(raw):
            before, after = norm[:start], norm[end:]
            if (after.startswith(("附近", "旁边", "周围", "门口的"))
                    and any(x in after for x in ("医院", "药店", "商场", "超市", "车站", "学校"))):
                continue
            if re.search(r"从(?:我|自己)?$", before) or after.startswith(("出发", "上车")):
                field = "departure"
            elif self._is_alias_only_request(raw, alias) or re.search(r"(?:去|回|到|送我|带我)(?:我|自己)?$", before):
                field = "destination"
            else:
                continue
            action = "skip" if re.search(r"(?:不|不要|别)(?:从|去|回|到)(?:我|自己)?$", before) else "use"
            if not any(ref.field == field and ref.alias == alias for ref in references):
                references.append(PlaceReference(field=field, alias=alias, action=action, evidence=surface))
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
        for field in ("destination", "departure"):
            if getattr(self.state.state, field).memory_alias == alias:
                return field
        request = self.state.state.saved_place_request
        return request.field if request and request.alias == alias else "destination"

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
            self.state.state.saved_place_request = SavedPlaceRequest(alias=alias, reason="correction", field=field)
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
        if request.reason == "correction":
            if repeated:
                intent = "我知道您要回家。" if alias == "家" else f"我知道您要去“{alias}”。"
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
        if not self._is_address_question(raw) and self._looks_like_memory_update(raw):
            self.pending_memory_alias = alias or self.pending_memory_alias or "家"
            self._reject_place(self._field_for_alias(self.pending_memory_alias), raw, self.pending_memory_alias)
            if self._normal_text(raw) in {"我搬家了", "搬家了", "我换地址了", "地址改了", "地址换了"}:
                self._turn_rejection_only = True
            return

        # 用户明确放弃刚才的常用地点请求时，不要把后续其他地点误存为“家”。
        norm = self._normal_text(raw)
        if self.pending_memory_alias and any(word in norm for word in ("不回家", "不去家", "不去我家", "算了", "改去", "换成别的地方")):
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
        if alias == self.pending_memory_alias:
            self._turn_new_alias_request = alias
            return
        found = self.memory_service.get_by_alias(self.user_id, alias) if self.memory_service else None
        if found is None and self.memory_service:
            found_pair = self.memory_service.find_alias_in_text(self.user_id, raw)
            if found_pair:
                alias, found = found_pair
        if found is not None:
            self._turn_memory_match = (alias, found)
            self.pending_memory_alias = None
        else:
            self.pending_memory_alias = alias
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
        alias = self.pending_memory_alias
        request = self.state.state.saved_place_request
        if not alias or not request or request.field != field:
            return
        getattr(self.state.state, field).memory_alias = alias
        if not self.memory_service:
            self.pending_memory_alias = None
            return
        try:
            self.memory_service.remember_place(
                self.user_id, alias, candidate, kind=self._memory_kind(alias)
            )
            if os.getenv("AGENT_DEBUG") == "1":
                print(f"[Agent DEBUG] 已自动记忆地点：alias={alias!r}, name={candidate.name!r}", file=sys.stderr)
        except Exception as exc:
            if os.getenv("AGENT_DEBUG") == "1":
                print(f"[Agent DEBUG] 自动保存地点失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        finally:
            # 地址已核实，记忆写入失败也不能阻止本次行程确认。
            self.pending_memory_alias = None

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
        candidate = self.memory_service.get_by_alias(self.user_id, ref.alias) if self.memory_service else None
        if candidate:
            self.state.set_place_from_candidate(ref.field, candidate, source="memory", memory_alias=ref.alias)
            request = self.state.state.saved_place_request
            if request and request.field == ref.field and request.alias == ref.alias:
                self.pending_memory_alias = None
            return True
        self.state.invalidate_place(ref.field, ref.evidence)
        getattr(self.state.state, ref.field).memory_alias = ref.alias
        if not self.state.state.saved_place_request:
            self.state.state.saved_place_request = SavedPlaceRequest(alias=ref.alias, field=ref.field)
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
        s.pending = PendingQuestion(kind="verify_place", field=field, memory_alias=alias,
                                    candidates=[candidate], text=text, version=s.version)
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

    def _understand(self, user_text: str) -> TurnDecision:
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "system", "content": "输出必须符合此 JSON Schema：" + json.dumps(
                TurnDecision.model_json_schema(), ensure_ascii=False
            )},
            {"role": "system", "content": "当前上下文：" + json.dumps(self._context(), ensure_ascii=False)},
            *self.history[-12:],
            {"role": "user", "content": user_text},
        ]
        # 某些兼容 API 偶尔生成围栏/解释/不合法 JSON。只为这种格式错误重试一次；
        # 网络连接类错误则交给上层处理，不掩盖真实异常。
        answer = self.llm.chat(messages)
        try:
            decision = TurnDecision.model_validate(self._as_json(answer))
            self._trace_decision(decision)
            return decision
        except (ValueError, TypeError) as first:
            if os.getenv("AGENT_DEBUG") == "1":
                print(f"[Agent DEBUG] 第一次结构化解析失败：{type(first).__name__}: {first}", file=sys.stderr)
            repair = self.llm.chat(messages + [
                {"role": "assistant", "content": answer[:4000]},
                {"role": "user", "content": (
                    "请重新输出符合给定 schema 的单个 JSON 对象，"
                    "不输出思考、解释或代码围栏。保留原用户本轮语义。"
                    "candidate_index 从1开始；operations.value 必须是字符串。"
                    f"修正以下校验错误：{str(first)[:2000]}"
                )},
            ])
            decision = TurnDecision.model_validate(self._as_json(repair))
            self._trace_decision(decision)
            return decision

    @staticmethod
    def _trace_decision(decision: TurnDecision) -> None:
        if os.getenv("AGENT_DEBUG") == "1":
            print("[Agent DEBUG]", json.dumps({
                "dialogue_act": decision.dialogue_act,
                "reference_kind": decision.reference_kind,
                "next_action": decision.next_action,
                "target_field": decision.target_field,
                "candidate_index": decision.candidate_index,
                "fields_updated": [o.field for o in decision.operations],
                "question": decision.question,
            }, ensure_ascii=False), file=sys.stderr)

    @staticmethod
    def _clearly_confirms(text: str) -> bool:
        """仅作最终授权安全门；自然语义仍由 LLM 理解。"""
        value = re.sub(r"[\s，,。！!？?~～]", "", text)
        return value in {
            "确认", "是的", "对", "对的", "对就是这样", "就是这样",
            "没问题", "就这样", "可以", "好的", "好", "嗯对", "嗯是的",
        }

    def _reply(self, text: str) -> AgentReply:
        s = self.state.state
        result = AgentReply(
            reply_text=text, status=s.status,
            waiting_for_user=s.status in {"collecting", "confirming"},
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
        if text in {"是", "是的", "对", "就是这里", "就是那个", "确认"}:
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
        if text in {"取消预算", "取消预算限制", "不限预算", "预算不限", "不限制预算"}:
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

    def process_turn(self, user_text: str) -> AgentReply:
        raw = user_text.strip()
        if not raw:
            pending = self.state.state.pending
            if pending and pending.kind == "candidates":
                return self._reply(self._render_candidates("刚才没有听到有效内容，请继续选择。"))
            if pending:
                return self._reply(pending.text)
            return self._reply("您想从哪里出发、去哪里呢？您可以慢慢说。")
        s = self.state.state
        if s.status in {"confirmed", "executing", "completed", "cancelled"}:
            return self._reply("本次需求已经确认或结束。新的行程请重新开始一个会话。")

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
            decision = self._literal_budget_decision(raw) or self._understand(raw)
        except Exception as exc:
            # 不能把所有错误都归咎于用户表达；模型/接口失败应能诊断。
            if os.getenv("AGENT_DEBUG") == "1":
                print(f"[Agent DEBUG] 需求理解异常：{type(exc).__name__}: {exc}", file=sys.stderr)
            if self._turn_rejected_field:
                fallback_text = self._place_correction_question()
            elif self._turn_memory_match:
                alias, candidate = self._turn_memory_match
                field = self._field_for_alias(alias)
                self.state.set_place_from_candidate(field, candidate, source="memory", memory_alias=alias)
                fallback_text = self._continue_after_tool()
            else:
                fallback_text = self._recover_from_model_failure(raw)
            reply = self._reply(fallback_text)
            self._remember_turn(raw, reply.reply_text)
            return reply

        try:
            references, ref_rejected = self._validated_references(decision, raw)
            for ref in references:
                if ref.action in {"update", "reject", "skip"}:
                    if self._turn_rejected_field == ref.field:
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
        if self._turn_rejected_field and self._turn_rejected_field not in changed:
            result = self._reply(self._place_correction_question())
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
            result = self._reply(text)
            self._remember_turn(raw, result.reply_text)
            return result

        # "确认，但改成商务车"必须先修改字段、重新生成摘要，不能沿用旧确认。
        if (was_final and decision.dialogue_act == "confirm"
                and not changed and not decision.operations and self._clearly_confirms(raw)):
            if self.state.confirm_current_version():
                result = self._reply("已确认完整行程需求。下一步仅打开滴滴查看实际报价，不会直接叫车或支付。")
                self._remember_turn(raw, result.reply_text)
                return result

        if self.state.state.pending and self.state.state.pending.kind == "candidates":
            result_text = self._handle_pending_candidates(decision)
            if result_text is not None:
                if "max_price_yuan" in changed:
                    budget = s.max_price_yuan.value
                    notice = f"已记下：车费最高 {budget} 元，超过则不叫车。" if budget else "已取消预算限制。"
                    result_text = notice + "\n" + result_text
                result = self._reply(result_text)
                self._remember_turn(raw, result.reply_text)
                return result

        text = self._advance(decision, changed_fields=changed)
        if "max_price_yuan" in changed and s.pending and s.pending.kind in {"clarify", "verify_place"}:
            budget = s.max_price_yuan.value
            notice = f"已记下：车费最高 {budget} 元，超过则不叫车。" if budget else "已取消预算限制。"
            text = notice + "\n" + text
        result = self._reply(text)
        self._remember_turn(raw, result.reply_text)
        return result

    def _remember_turn(self, user_text: str, reply: str) -> None:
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
                self.state.state.pending = PendingQuestion(
                    kind="clarify", field=pending.field, text="候选地点都不合适，能再告诉我附近的地标或完整名称吗？",
                    version=self.state.state.version,
                )
                return self.state.state.pending.text
            pending.page = new_page
            return self._render_candidates()
        if decision.dialogue_act == "reject_candidates":
            # 否定旧候选后必须关闭候选等待，否则下一轮会被旧列表拦截。
            return self._ask("好的，这些都不是。您记得正确地点附近的路名或地标吗？", pending.field)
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
                self.state.state.pending = None
                self.state.state.version += 1
                setattr(self.state.state, field, PlaceValue(
                    value=candidate.name, raw_text=candidate.name,
                    source="memory", status="unresolved",
                ))
                return self._search_place(field, candidate.name)
            self.state.set_place_from_candidate(field, candidate)
            self._remember_pending_alias(field, candidate)
            return self._continue_after_tool()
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
        self.state.state.pending = PendingQuestion(
            kind="candidates", field=field, candidates=candidates,
            version=self.state.state.version,
        )
        self.state.state.status = "collecting"
        return self._render_candidates()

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
        result = self.address_service.search(query)
        if os.getenv("AGENT_DEBUG") == "1":
            print(json.dumps({
                "map_result_status": result.status,
                "candidate_count": len(result.candidates),
                "error_type": result.error or None,
            }, ensure_ascii=False), file=sys.stderr)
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
        return self._ask("地图服务暂时无法核实这个地点。请稍后重试，或告诉我更明确的地址。", field)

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
        return bool(question and 4 <= len(question.strip()) <= 140)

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
        old = self.state.state.pending
        if old and old.kind == "candidates":
            # 失败不代表用户否定了候选，不能覆盖 pending 或丢掉分页位置。
            return self._render_candidates("刚才没能处理这句话，原来的候选还在。请再说一次要修改的内容，或按序号选择。")
        if old and old.kind == "clarify":
            if old.field == "destination" and self.pending_memory_alias:
                return self._ask("刚才暂时没能处理新地址。请再说一次小区名、路名或附近地标。", "destination")
            return "刚才没能处理这句话，已记录的需求还在。" + old.text
        if old and old.kind == "final":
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

    def _ask(self, question: str, field: str | None = None) -> str:
        prev = self.state.state.pending
        if prev and prev.kind == "clarify" and question.strip() == prev.text.strip():
            if field == "destination":
                question = (f"先告诉我“{self.pending_memory_alias}”附近的一处地标就行，例如小区名或路名。"
                            if self.pending_memory_alias else
                            "我们换个办法找。您还记得附近的路名、建筑，或那里是医院还是学校吗？")
            elif field == "departure_time":
                question = "您说一个具体钟点就行，例如明天上午九点。"
        self.state.state.status = "collecting"
        self.state.state.pending = PendingQuestion(
            kind="clarify", field=field, text=question,
            version=self.state.state.version,
        )
        return question

    def _default_question(self) -> tuple[str, str | None]:
        s = self.state.state
        if s.clarifications:
            field = next(iter(s.clarifications))
            return s.clarifications[field], field
        request = s.saved_place_request
        if request and getattr(s, request.field).status in {"missing", "unresolved"}:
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

        # 本轮没有提供新的字段值时，先回答问题或明确待修改项，不能复用旧摘要。
        if s.pending and s.pending.kind == "verify_place":
            if decision.next_action == "ASK_USER" and self._specific_question(decision.question):
                return decision.question.strip() + "\n" + s.pending.text
            return s.pending.text

        if (decision.next_action == "ASK_USER" and not decision.operations
                and self._specific_question(decision.question)
                and (not changed_fields or decision.target_field not in changed_fields)
                and decision.reference_kind not in {"past_trip", "saved_place"}
                and not (self.last_reference_kind in {"past_trip", "saved_place"}
                         and s.destination.status in {"missing", "unresolved"})
                and not (s.pending and s.pending.kind == "candidates")):
            field = decision.target_field
            if decision.dialogue_act in {"modify", "reject_candidates"} and field:
                self.state.require_clarification(field, decision.question.strip())
                return decision.question.strip()
            if self.state.ready_for_confirmation():
                # 答复已解决的信息问题不应变成一个必须补预算等字段的新障碍。
                s.status = "collecting"
                s.confirmed_version = None
                s.pending = PendingQuestion(kind="information", field=field,
                                            text=decision.question.strip(), version=s.version)
                return decision.question.strip()
            if s.pending and s.pending.kind == "clarify" and s.pending.field != field:
                return decision.question.strip() + "\n" + s.pending.text
            return self._ask(decision.question.strip(), field)

        if s.clarifications:
            question, field = self._default_question()
            return self._ask(question, field)

        # 当用户本轮刚提供了一个可检索的地点线索时，即使 LLM 偏保守地建议 ASK_USER，
        # 也先尝试地图检索。这样“西交”不会被过早退回给用户解释；
        # “上次那个医院/我家/附近”等泛指仍由 search_is_actionable 拦截。
        if decision.next_action in {"ASK_USER", "SEARCH_PLACE", "CONFIRM_REQUIREMENT"}:
            for locfield in ("destination", "departure"):
                if changed_fields and locfield in changed_fields:
                    slot = getattr(s, locfield)
                    query = (decision.search_query if decision.target_field == locfield else None) or slot.value
                    if (slot.status == "unresolved" and not slot.memory_alias
                            and self.policy.search_is_actionable(query)):
                        return self._search_place(locfield, query)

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

    def _continue_after_tool(self) -> str:
        s = self.state.state
        if not s.saved_place_request:
            for field in ("departure", "destination"):
                slot = getattr(s, field)
                if slot.memory_alias and slot.status in {"missing", "unresolved"}:
                    s.saved_place_request = SavedPlaceRequest(alias=slot.memory_alias, field=field)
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
