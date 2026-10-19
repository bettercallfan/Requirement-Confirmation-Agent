"""限制危险或无效的 LLM 行动，不用关键词规则取代语义理解。"""
from schema import RequirementState, TurnDecision


class DialoguePolicy:
    @staticmethod
    def search_is_actionable(query: str | None) -> bool:
        if not query or not query.strip():
            return False
        value = query.strip().replace(" ", "")
        vague = {"医院", "学校", "家", "家里", "我家", "回家", "回到家", "儿子家", "女儿家",
                 "单位", "公司", "那里", "那边", "这里", "附近", "上次那个医院"}
        if value in vague:
            return False
        # 指代、范围检索缺少锚点时不能当成一个具体 POI。
        if any(hint in value for hint in ("上次", "之前那个", "儿子家", "女儿家", "附近随便")):
            return False
        return True

    def select(self, state: RequirementState, decision: TurnDecision) -> str:
        if decision.dialogue_act == "cancel" and not decision.operations:
            return "CANCEL_TASK"

        pending = state.pending
        if pending and pending.kind == "candidates":
            return "PRESENT_CANDIDATES"

        if decision.next_action == "LOOKUP_MEMORY":
            return "LOOKUP_MEMORY"

        if decision.next_action == "SEARCH_PLACE":
            field = decision.target_field
            if field in {"departure", "destination"}:
                slot = getattr(state, field)
                if slot.status == "unresolved" and self.search_is_actionable(decision.search_query or slot.value):
                    return "SEARCH_PLACE"
            return "ASK_USER"

        if state.destination.status == "missing":
            return "ASK_USER"

        # 如果某字段还没有核实，不可能直接进入最终确认。
        if not self._basic_ready(state):
            return "ASK_USER"

        if decision.next_action in {"CONFIRM_REQUIREMENT", "ASK_USER"}:
            return "CONFIRM_REQUIREMENT" if decision.next_action == "CONFIRM_REQUIREMENT" else "ASK_USER"

        return "ASK_USER"

    @staticmethod
    def _basic_ready(state: RequirementState) -> bool:
        return (
            state.departure.status in {"resolved", "confirmed"}
            and state.destination.status in {"resolved", "confirmed"}
            and state.departure_time.status in {"resolved", "confirmed"}
        )
