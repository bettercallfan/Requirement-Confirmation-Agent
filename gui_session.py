"""Handle evidence-backed GUI pauses through the terminal or phone dialog."""
import hashlib
import json
import re
import signal
import time
from datetime import datetime, timezone
from pathlib import Path

from schema import GUIAnswer, GUIQuestion
from state import StateManager
from gui_controller import GUICityRequired
from terminal_input import read_line


def _clean(text):
    return re.sub(r"[\s，,。！？!?]", "", text)


def interpret_gui_reply(question: GUIQuestion, raw: str, llm=None) -> GUIAnswer:
    """Parse simple commands locally; use the existing LLM for other wording.

    Clear place answers authorize searching; legacy entrance/budget changes
    receive a second confirmation before application.
    The model can only refer to options in this specific paused question.
    """
    text = _clean(raw)
    if text in {"取消", "不打了", "不打车了", "算了", "退出", "exit", "quit", "q"}:
        return GUIAnswer(action="cancel", evidence=raw)
    if question.kind == "quote":
        if text in {"接受拼车", "可以拼车", "那就拼车", "我愿意拼车", "我要拼车", "改成拼车"}:
            return GUIAnswer(action="change_requirement", evidence=raw)
        if re.fullmatch(r"(?:我)?(?:不接受|不能接受|接受不了|不愿意接受)(?:(?:这个|这次|当前)?(?:价格|报价)|\d+(?:\.\d{1,2})?(?:元|块钱|块)?)?", text):
            return GUIAnswer(action="reject_quote", evidence=raw)
        if text in {"不接受", "不行", "不可以", "不能接受", "不要这个价格", "结束查询", "结束预览",
                    "不找了", "不用找了", "还是不能超预算", "预算不变", "保持预算", "太贵了不打了"}:
            return GUIAnswer(action="reject_quote", evidence=raw)
        if text in {"可以", "好", "好的", "行", "接受", "可以接受", "确认", "同意", "就这个", "就这个吧",
                    "这个价格可以", "这个价可以", "接受这个价格", "按这个价格", "可以就这个"}:
            return GUIAnswer(action="accept_quote", evidence=raw)
        if text in {"太贵了", "有点贵", "好贵", "再想想", "我考虑一下", "不知道", "再看看", "继续找", "还有更便宜的吗"}:
            return GUIAnswer(action="clarify", evidence=raw)
        if re.search(r"改去|改到|改从|换个目的地|换到|改成明天|改成后天|明天再走", text):
            return GUIAnswer(action="change_requirement", evidence=raw)
        match = re.fullmatch(r"(\d+(?:\.\d{1,2})?)(?:元|块钱|块)?(?:也行|也可以|可以|能接受|可以接受|就行)", text)
        if match:
            from decimal import Decimal
            value = StateManager.normalize_price(match[1])
            if value and Decimal(value) == Decimal(question.quote.max_yuan):
                return GUIAnswer(action="accept_quote", evidence=raw)
            if value:
                return GUIAnswer(action="change_budget", new_budget=value, evidence=raw)
        match = re.fullmatch(r"(?:我)?(?:最多(?:接受)?|预算(?:改为|改成|提高到|是)?|上限|不超过|不能超过|不要超过|最高)"
                             r"(\d+(?:\.\d{1,2})?)(?:元|块钱|块)?(?:以内|以下|就行)?", text)
        if match:
            value = StateManager.normalize_price(match[1])
            if value:
                return GUIAnswer(action="change_budget", new_budget=value, evidence=raw)
    if question.kind == "place_detail":
        if text == "使用这个位置" and question.current_place is None:
            return GUIAnswer(action="clarify")
        if text in {"哪个门都行", "哪个门都可以", "哪里都行", "哪个入口都行", "用推荐位置", "使用这个位置",
                    "使用滴滴推荐位置", "用滴滴推荐的位置", "都可以按推荐的来"}:
            return GUIAnswer(action="use_app_position", evidence=raw)
        if text in {"对", "是", "是的", "就是这里", "对就在这里", "确认", "可以", "好的"}:
            return GUIAnswer(action="confirm_place", evidence=raw) if question.mode == "confirm" else GUIAnswer(action="clarify")
        if text in {"不是", "不对", "不是这里", "都不是", "都不合适"}:
            return GUIAnswer(action="reject_options", evidence=raw)
        if text in {"不知道", "不清楚", "我不知道", "我不清楚", "不记得了"}:
            return GUIAnswer(action="clarify", evidence=raw)
    if question.kind == "entrance" or (question.kind == "place_detail" and question.mode == "choose"):
        if text in {"都不是", "都不对", "都不合适", "没有合适的", "换个地点"}:
            return GUIAnswer(action="reject_options", evidence=raw)
        match = re.fullmatch(r"(?:我选|选择|选)?第?([1-6一二三四五六])(?:个|项|号)?", text)
        if match:
            token = match[1]
            index = int(token) if token.isdigit() else "一二三四五六".index(token) + 1
            if index <= len(question.options):
                return GUIAnswer(action="choose", option_id=question.options[index-1].id, evidence=raw)
        name = re.sub(r"^(?:我在|我选|选择|选|从)", "", text)
        exact = [o for o in question.options if _clean(o.name) == name]
        # Short answers such as “南门” must identify a unique option.
        if not exact and name:
            boundary = r"(?<![东西南北])" if name[0] in "东西南北" else r"(?<![0-9A-Za-z])" if name[0].isascii() else ""
            exact = [o for o in question.options
                     if _clean(o.name).endswith("-" + name)
                     or (re.search(boundary + re.escape(name) + r"$", _clean(o.name))
                         and re.fullmatch(r"[东西南北正侧中一二三四五六七八九十0-9A-Za-z]+号?(?:门|入口|上车点)", name))]
        if len(exact) == 1:
            return GUIAnswer(action="choose", option_id=exact[0].id, evidence=raw)
        if len(exact) > 1:
            return GUIAnswer(action="clarify")
    elif question.kind == "budget":
        if text in {"结束查询", "保持预算结束", "不找了", "不用找了", "结束预览"}:
            return GUIAnswer(action="finish_preview", evidence=raw)
        if text in {"继续找", "再看看", "继续看看", "保持预算", "预算不变", "不能超", "维持预算",
                    "保持预算继续找", "保持预算继续看看", "预算不变继续找"}:
            return GUIAnswer(action="keep_budget", evidence=raw)
        match = re.fullmatch(
            r"(?:预算(?:改为|改成|提高到|是)?|最多|上限|不超过|最高)?"
            r"(\d+(?:\.\d{1,2})?)(?:元|块钱|块)?(?:也行|可以|就行|以内|以下|再看看)?", text)
        if match:
            value = StateManager.normalize_price(match[1])
            if value:
                return GUIAnswer(action="change_budget", new_budget=value, evidence=raw)
    if question.kind == "place_detail":
        detail = re.sub(r"^(?:(?:不是这里|不是|不对))?(?:我在|从|到|改到|去)?", "", text)
        if re.fullmatch(r"[东西南北正侧中A-Za-z0-9一二三四五六七八九十]+(?:门|入口|上车点|下车点)", detail):
            return GUIAnswer(action="provide_place_detail", place_detail=detail, evidence=raw)
    if llm is None or not raw.strip():
        return GUIAnswer(action="clarify")
    try:
        response = llm.chat([
            {"role": "system", "content": (
                "你负责理解 GUI 暂停后的用户回答。只输出一个 JSON 对象，字段为 action、"
                "option_id、new_budget、place_detail、evidence。action 可取 choose/change_budget/keep_budget/"
                "finish_preview/reject_options/cancel/clarify/provide_place_detail/use_app_position/confirm_place/accept_quote/reject_quote/change_requirement。入口问题只能选择实际 option_id、"
                "拒绝选项、取消或澄清；预算问题只能改预算、保持预算继续找、结束查询、取消或澄清。"
                "不明确时 clarify。不得从页面价格猜用户预算；‘太贵了’不表示同意涨预算。"
                "place_detail问题允许补充当前地点的门、楼、路口等，使用provide_place_detail，place_detail逐字取自用户原话。"
                "choose只能用于实际选项；confirm_place只能用于mode=confirm。‘哪个门都行’是use_app_position，"
                "‘不知道’只澄清，不是接受推荐；否定且没有新位置是reject_options。"
                "quote问题是实际报价确认：明确同意用accept_quote，拒绝用reject_quote，明确新上限用change_budget；"
                "新上限不等于已接受报价。对价格的抱怨或询价用clarify，不得猜金额。"
                "quote问题中要改路线、时间、车型或是否接受拼车用change_requirement，由原需求Agent核实。"
                "不得把对位置的否定解释为同意，地点问题不能改成其他校区或修改另一端、预算、时间。"
                "evidence 必须逐字引用本轮原话。不得发起叫车。")},
            {"role": "user", "content": json.dumps({"question": question.model_dump(), "user_text": raw}, ensure_ascii=False)},
        ])
        if response.strip().startswith("```"):
            response = re.sub(r"^```(?:json)?\s*|\s*```$", "", response.strip())
        def unique(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError("重复字段")
                result[key] = value
            return result
        answer = GUIAnswer.model_validate(json.loads(response, object_pairs_hook=unique))
        if answer.action != "clarify" and (not answer.evidence or answer.evidence not in raw):
            return GUIAnswer(action="clarify")
        allowed = {
            "entrance": {"choose", "reject_options", "cancel", "clarify"},
            "budget": {"change_budget", "keep_budget", "finish_preview", "cancel", "clarify"},
            "quote": {"accept_quote", "reject_quote", "change_budget", "change_requirement", "cancel", "clarify"},
            "place_detail": {"provide_place_detail", "use_app_position", "reject_options", "cancel", "clarify"}
                | ({"choose"} if question.mode == "choose" else set())
                | ({"confirm_place"} if question.mode == "confirm" else set()),
        }[question.kind]
        if answer.action not in allowed:
            return GUIAnswer(action="clarify")
        if answer.action == "choose" and answer.option_id not in {o.id for o in question.options}:
            return GUIAnswer(action="clarify")
        if answer.action == "provide_place_detail" and (answer.place_detail not in raw
                or len(answer.place_detail.strip()) < 2):
            return GUIAnswer(action="clarify")
        if answer.action == "change_budget":
            value = StateManager.normalize_price(answer.new_budget)
            if not value:
                return GUIAnswer(action="clarify")
            if question.kind == "quote":
                from decimal import Decimal
                amounts = re.findall(r"\d+(?:\.\d+)?", raw)
                if amounts and Decimal(value) not in {Decimal(amount) for amount in amounts}:
                    return GUIAnswer(action="clarify")
            answer.new_budget = value
        if question.kind == "quote" and answer.action == "accept_quote":
            from decimal import Decimal
            if re.search(r"不接受|不能接受|不同意|别改|不要|不愿意|不可以|太贵|不超过|最多|上限|预算", raw):
                return GUIAnswer(action="clarify")
            amounts = re.findall(r"\d+(?:\.\d+)?", raw)
            if amounts and (len(amounts) != 1 or Decimal(amounts[0]) != Decimal(question.quote.max_yuan)):
                return GUIAnswer(action="clarify")
        if question.kind == "quote" and answer.action == "change_requirement":
            answer.evidence = raw
        return answer
    except Exception:
        # A language-model failure must not become permission to change a trip.
        return GUIAnswer(action="clarify")


class GUISession:
    def __init__(self, controller, state, agent, read_input=None, output=print,
                 max_segments=8, user_timeout=600, confirm_ui="terminal"):
        self.controller, self.state, self.agent = controller, state, agent
        self.read_input, self.output = read_input, output
        self.max_segments, self.user_timeout = max_segments, user_timeout
        self.confirm_ui = confirm_ui

    def _read(self, deadline):
        if time.monotonic() >= deadline:
            raise TimeoutError("等待用户回答超时")
        if self.read_input is not None:
            return self.read_input("\n用户：").strip()
        # select(fd) misses lines already buffered by TextIOWrapper/input().
        # This CLI runs on the Linux main thread; an alarm also interrupts a
        # blocked input (including GNU readline) without a background reader.
        previous_handler = signal.getsignal(signal.SIGALRM)
        previous_timer = signal.getitimer(signal.ITIMER_REAL)
        started = time.monotonic()
        def expired(*_):
            raise TimeoutError("等待用户回答超时")
        signal.signal(signal.SIGALRM, expired)
        signal.setitimer(signal.ITIMER_REAL, max(0.001, deadline-started))
        try:
            line = read_line("\n用户：", output=self.output)
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous_handler)
            if previous_timer[0] > 0:
                signal.setitimer(signal.ITIMER_REAL,
                                max(0.001, previous_timer[0]-(time.monotonic()-started)), previous_timer[1])
        return line.strip()

    def _ask(self, question, folder):
        if self.confirm_ui == "phone" and question.kind in {"place_detail", "quote", "entrance"}:
            from phone_dialog import DialogUnavailable, PhoneDialog
            dialog = PhoneDialog(self.controller.device_id, self.user_timeout)
            self.output("Agent：请在手机上的打车助手中确认。")
            try:
                answer = dialog.ask(question, self.state.dump())
            except DialogUnavailable as exc:
                self.output(f"Agent：{exc}，本次问题转到终端。")
            else:
                with (folder / "dialogue.jsonl").open("a", encoding="utf-8") as log:
                    log.write(json.dumps({"question_id": question.id, "source": "phone",
                                          "answer": answer.model_dump()}, ensure_ascii=False) + "\n")
                return answer
        return self._ask_terminal(question, folder)

    def _ask_terminal(self, question, folder):
        self.output("\nAgent：" + question.text)
        for index, option in enumerate(question.options, 1):
            address = f"（{option.address}）" if option.address else ""
            self.output(f"{index}. {option.name}{address}")
        self.output("可补充具体门、楼或地标；若无位置偏好，可说“使用滴滴推荐位置”。" if question.kind == "place_detail" else
                    "可以接受当前报价、拒绝结束，或明确提出新的预算上限；也可以修改行程。" if question.kind == "quote" else
                    "可以说序号或入口名称；都不合适可说“都不是”。" if question.kind == "entrance" else
                    ("可以调整预算或说“结束查询”。" if question.search_exhausted else
                     "可以说“最多30元”“保持预算继续找”或“结束查询”。"))
        self.output("说“不打了”可取消。" + ("明确位置后继续查找并核对。" if question.kind == "place_detail"
                    else "接受后只完成报价预览，不会叫车。" if question.kind == "quote"
                    else "入口和预算修改会再请您确认。"))
        deadline = time.monotonic() + self.user_timeout
        pending_raw = None
        for _ in range(20):
            raw = pending_raw if pending_raw is not None else self._read(deadline)
            pending_raw = None
            if raw == ":state":
                self.output(self.state.dump())
                continue
            answer = self.agent.interpret_gui_reply(question, raw)
            if (question.kind == "place_detail" and question.current_place
                    and question.current_place.id == "suggested_stop" and answer.action == "use_app_position"):
                # Bind consent to this one replacement. A later suggestion must be asked again.
                answer = GUIAnswer(action="confirm_place" if question.mode == "confirm" else "clarify",
                                   evidence=raw)
            with (folder / "dialogue.jsonl").open("a", encoding="utf-8") as log:
                log.write(json.dumps({"question_id": question.id, "user_text": raw,
                                      "answer": answer.model_dump()}, ensure_ascii=False) + "\n")
            if answer.action == "clarify":
                if question.kind == "quote":
                    self.output("Agent：当前已查看的报价见上方，还没有您接受价格的明确决定。您可以说“接受”“结束查询”，或告诉我可接受的上限。")
                elif question.kind == "place_detail":
                    current = f"页面当前显示“{question.current_place.name}”。" if question.current_place else ""
                    self.output("Agent：" + current + "您可以提供附近路口或建筑；若接受滴滴在该地点推荐的位置，可以说“使用滴滴推荐位置”。")
                else:
                    self.output("Agent：这次回答还不明确。" + question.text)
                continue
            if answer.action == "reject_options" and question.kind == "place_detail":
                role = "上车" if question.field == "departure" else "下车"
                question = question.model_copy(update={"mode": "describe", "options": [],
                    "text": f"您希望在哪个具体位置{role}？可以说门名、楼名或附近地标。"})
                self.output("Agent：" + question.text)
                continue
            if question.kind in {"place_detail", "quote"}:
                # A clear answer is already authorization to search, not proof
                # that the phone has selected the requested point.
                return answer
            if answer.action in {"choose", "change_budget"}:
                if answer.action == "choose":
                    option = next(o for o in question.options if o.id == answer.option_id)
                    message = f"选择{option.name}（{option.address}）"
                else:
                    old = self.state.state.max_price_yuan.value or "未限制"
                    message = f"预估车费预算由{old}元改为{answer.new_budget}元"
                self.output("Agent：" + message + "，其他需求保持不变。确认后继续查看报价，请说“确认”。")
                confirmation = self._read(deadline)
                with (folder / "dialogue.jsonl").open("a", encoding="utf-8") as log:
                    log.write(json.dumps({"question_id": question.id, "confirmation": confirmation}, ensure_ascii=False) + "\n")
                if _clean(confirmation) in {"不打了", "取消", "退出", "exit", "quit", "q"}:
                    return GUIAnswer(action="cancel", evidence=confirmation)
                if not self.agent._clearly_confirms(confirmation):
                    self.output("Agent：尚未应用刚才的修改，请重新说明您的选择。")
                    if _clean(confirmation) not in {"不", "不是", "不对", "不要", "否"}:
                        pending_raw = confirmation
                    continue
            return answer
        raise TimeoutError("本次问题多次未得到有效回答，暂停会话已结束")

    def run(self):
        resume, last = None, None
        try:
            with self.controller.session():
                for _ in range(self.max_segments):
                    requirement = self.state.dump()
                    self.state.state.status = "executing"
                    try:
                        last = self.controller.run_segment(requirement, resume)
                    finally:
                        self.state.state.status = "confirmed"
                    status = last["status"]
                    if status != "needs_user_input":
                        self.output("\nAgent：" + last.get("message", "本次报价未核实"))
                        self.state.state.status = "completed"
                        return self._finish(last, status, last.get("message", ""))
                    question = GUIQuestion.model_validate(last["question"])
                    self.state.pause_for_gui(question)
                    folder = Path(last["_result_file"]).parent
                    answer = self._ask(question, folder)
                    if answer.action == "cancel":
                        self.state.cancel()
                        self.output("Agent：好的，本次行程已取消。")
                        return self._finish(last, "cancelled", "用户取消行程")
                    if answer.action == "reject_quote":
                        self.state.state.gui_question = None
                        self.state.state.gui_quote_acceptance = None
                        self.state.state.status = "completed"
                        message = "已结束查询，您未接受本次预估报价；未叫车。"
                        self.output("Agent：" + message)
                        return self._finish(last, "quote_declined", message)
                    if answer.action == "change_requirement":
                        self.state.reopen_gui_requirement(question.id)
                        outcome = self._finish(last, "needs_requirement", "用户修改行程，旧报价已失效")
                        outcome["pending_user_text"] = answer.evidence
                        return outcome
                    if answer.action == "reject_options":
                        self.state.reopen_gui_place(question.id)
                        self.output("Agent：请告诉我正确的地点、入口或上车位置，我来重新核实。")
                        return self._finish(last, "needs_requirement", "用户拒绝当前入口候选")
                    if answer.action == "finish_preview" or (question.search_exhausted and answer.action == "keep_budget"):
                        self.state.state.gui_question = None
                        self.state.state.status = "completed"
                        message = "已结束查询，预算保持不变；当前核实的报价不满足预算，未叫车。"
                        self.output("Agent：" + message)
                        return self._finish(last, "budget_unmet", message)
                    self.state.apply_gui_answer(question.id, answer)
                    result_file = Path(last["_result_file"])
                    resume = {
                        "task_file": last["_task_file"], "result_file": str(result_file),
                        "result_sha256": hashlib.sha256(result_file.read_bytes()).hexdigest(),
                        "question_id": question.id, "answer": answer.model_dump(), "confirmed": True,
                    }
                    self.output("Agent：已记录您的决定，重新核对当前页面后继续查看报价。")
                raise RuntimeError("本次会话达到执行段数上限，已停止；未叫车")
        except (EOFError, KeyboardInterrupt, TimeoutError) as exc:
            self.state.cancel()
            message = str(exc) or "输入中断，本次 GUI 会话已取消"
            self.output("\nAgent：" + message)
            return self._finish(last, "cancelled", message)
        except GUICityRequired as exc:
            self.state.state.gui_question = None
            self.state.state.gui_quote_acceptance = None
            self.state.state.gui_city_retry = True
            message = (f"{exc}请告诉我您在哪个城市上车，例如“上海”。"
                       "也可以在手机上手动选择城市后说“已选好”；已有行程会保留。")
            self.state.require_clarification("departure", message)
            self.state.state.pending.topic = "gui_city"
            self.output("\nAgent：" + message)
            return self._finish(last, "needs_requirement", message)
        except Exception as exc:
            self.state.state.gui_question = None
            self.state.state.status = "completed"
            message = f"GUI 会话未完成：{exc}"
            self.output("\nAgent：" + message)
            return self._finish(last, "error", message)

    @staticmethod
    def _finish(last, status, message):
        result = {"status": status, "message": message,
                  "goal_satisfied": status == "verified" and ((last or {}).get("quote_accepted") is True
                      or ((last or {}).get("quote_accepted") is None and (last or {}).get("within_budget") is not False)),
                  "quote_verified": all((last or {}).get("checks", {}).get(k) is True for k in
                      ("quote_page", "departure", "destination", "departure_time", "quote")),
                  "price_verified": all((last or {}).get("checks", {}).get(k) is True for k in ("quote_page", "quote")),
                  "route_verified": all((last or {}).get("checks", {}).get(k) is True for k in ("departure", "destination", "departure_time")),
                  "last_segment": (last or {}).get("task_id")}
        if last:
            result["quote"] = last.get("quote")
            result["within_budget"] = last.get("within_budget")
            result["quote_accepted"] = status in {"verified", "price_confirmed"} and last.get("quote_accepted") is True
            result["quote_acceptance"] = last.get("quote_acceptance") if result["quote_accepted"] else None
            path = Path(last["_result_file"]).parent / "session_outcome.json"
            path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        return result
