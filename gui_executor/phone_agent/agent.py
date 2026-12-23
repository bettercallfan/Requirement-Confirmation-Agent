# Modified for ride quote previews and model-protocol compatibility; see NOTICE.
"""Main PhoneAgent class for orchestrating phone automation."""

import json
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from phone_agent.actions import ActionHandler
from phone_agent.actions.handler import ActionResult, parse_action
from phone_agent.config import get_messages, get_system_prompt
from phone_agent.device_factory import get_device_factory
from phone_agent.experience_agent import ExperienceAgent
from phone_agent.model import ModelClient, ModelConfig
from phone_agent.model.client import MessageBuilder, ModelResponse


@dataclass
class AgentConfig:
    """Configuration for the PhoneAgent."""

    max_steps: int = 100
    device_id: str | None = None
    lang: str = "cn"
    system_prompt: str | None = None
    verbose: bool = True
    gui_history_max_chars: int = 2400
    gui_recent_thinking_chars: int = 1000

    def __post_init__(self):
        if self.gui_history_max_chars < 0 or self.gui_recent_thinking_chars < 0:
            raise ValueError("GUI history limits must not be negative")
        if self.system_prompt is None:
            self.system_prompt = get_system_prompt(self.lang)


@dataclass
class StepResult:
    """Result of a single agent step."""

    success: bool
    finished: bool
    action: dict[str, Any] | None
    thinking: str
    message: str | None = None


class AgentRunError(RuntimeError):
    """Execution stopped without a successful model finish."""


class PhoneAgent:
    """
    AI-powered agent for automating Android phone interactions.

    The agent uses a vision-language model to understand screen content
    and decide on actions to complete user tasks.

    Args:
        model_config: Configuration for the AI model.
        agent_config: Configuration for the agent behavior.
        confirmation_callback: Optional callback for sensitive action confirmation.
        takeover_callback: Optional callback for takeover requests.

    Example:
        >>> from phone_agent import PhoneAgent
        >>> from phone_agent.model import ModelConfig
        >>>
        >>> model_config = ModelConfig(base_url="http://localhost:8000/v1")
        >>> agent = PhoneAgent(model_config)
        >>> agent.run("Open WeChat and send a message to John")
    """

    def __init__(
        self,
        model_config: ModelConfig | None = None,
        agent_config: AgentConfig | None = None,
        confirmation_callback: Callable[[str], bool] | None = None,
        takeover_callback: Callable[[str], None] | None = None,
        task_guard: Any | None = None,
    ):
        self.model_config = model_config or ModelConfig()
        self.agent_config = agent_config or AgentConfig()
        self.task_guard = task_guard

        result_file = getattr(task_guard, "result_file", None)
        log_dir = Path(result_file).parent / "model_responses" if isinstance(result_file, (str, Path)) else None
        self.model_client = ModelClient(self.model_config, response_log_dir=log_dir)
        self.experience = None
        if callable(getattr(task_guard, "experience_context", None)):
            self.experience = ExperienceAgent(
                self.model_config, self.model_client.client, log_dir.parent if log_dir else None
            )
        self.action_handler = ActionHandler(
            device_id=self.agent_config.device_id,
            confirmation_callback=confirmation_callback,
            takeover_callback=takeover_callback,
        )

        self._context: list[dict[str, Any]] = []
        self._pending_feedback = None
        self._step_count = 0
        self._history_turns: dict[int, tuple[str, str]] = {}
        self.last_history_stats = {}

    def run(self, task: str) -> str:
        """
        Run the agent to complete a task.

        Args:
            task: Natural language description of the task.

        Returns:
            Final message from the agent.
        """
        self.reset()

        # First step with user prompt
        if self.agent_config.max_steps < 1:
            raise AgentRunError("max_steps must be positive")
        result = self._execute_step(task, is_first=True)

        if not result.success:
            raise AgentRunError(result.message or "Step failed")
        if result.finished:
            return result.message or "Task completed"

        # Continue until finished or max steps reached
        while self._step_count < self.agent_config.max_steps:
            result = self._execute_step(is_first=False)

            if not result.success:
                raise AgentRunError(result.message or "Step failed")
            if result.finished:
                return result.message or "Task completed"

        raise AgentRunError("Max steps reached before model finish")

    def step(self, task: str | None = None) -> StepResult:
        """
        Execute a single step of the agent.

        Useful for manual control or debugging.

        Args:
            task: Task description (only needed for first step).

        Returns:
            StepResult with step details.
        """
        is_first = len(self._context) == 0

        if is_first and not task:
            raise ValueError("Task is required for the first step")

        return self._execute_step(task, is_first)

    def reset(self) -> None:
        """Reset the agent state for a new task."""
        self._context = []
        self._pending_feedback = None
        self._step_count = 0
        self._history_turns.clear()
        self.last_history_stats = {}
        if self.experience is not None:
            self.experience.reset()

    def _request_messages(self, screenshot, feedback=None):
        """Attach advice to the current observation only, including on format retries."""
        if self.experience is None:
            return self._context
        hint = self.experience.advise(self.task_guard, screenshot, self._step_count, feedback=feedback)
        if not hint:
            return self._context
        last = self._context[-1]
        content = [
            {**part, "text": part["text"] + "\n\n仅供本步参考的经验提醒：" + hint}
            if part["type"] == "text" else part
            for part in last["content"]
        ]
        return [*self._context[:-1], {**last, "content": content}]

    def _append_assistant_response(self, response):
        message = MessageBuilder.create_assistant_message(
            f"<think>{response.thinking}</think><answer>{response.action}</answer>"
        )
        self._context.append(message)
        self._history_turns[id(message)] = (response.thinking, response.action)

    def _compact_gui_context(self):
        """Bound older text without changing current observations or actions.

        This is a character budget for *history*, not an exact multimodal token
        counter. The original task, current screenshot and latest guard remain.
        """
        if not (self.task_guard is not None and getattr(self.task_guard, "interactive", False)):
            return
        if len(self._context) <= 2:
            return
        before = len(self._context)
        window = self._context[2:][-6:]
        history = window[:-1]  # The last message is the current observation.
        assistant_ids = [id(m) for m in history if id(m) in self._history_turns]
        recent = set(assistant_ids[-2:])
        truncated = 0
        limits = {}

        def render(message, limit):
            thought, action = self._history_turns[id(message)]
            if len(thought) > limit:
                marker = "\n[历史思考已截短，完整原文见本步模型响应日志]"
                thought = (thought[:limit-len(marker)] + marker if limit >= len(marker)
                           else "[历史思考已截短]"[:limit])
            # Rebuild from separate values; never parse tags quoted inside Type.
            message["content"] = f"<think>{thought}</think><answer>{action}</answer>"

        def size():
            return sum(len(m["content"]) if isinstance(m.get("content"), str) else
                       sum(len(c.get("text", "")) for c in m.get("content", []) if c.get("type") == "text")
                       for m in window[:-1])

        for message in history:
            if id(message) not in self._history_turns:
                continue
            limit = self.agent_config.gui_recent_thinking_chars if id(message) in recent else 160
            limits[id(message)] = limit
            if len(self._history_turns[id(message)][0]) > limit:
                truncated += 1
            render(message, limit)
        # Shorten oldest thoughts first; if necessary drop whole old messages.
        for message in history:
            excess = size() - self.agent_config.gui_history_max_chars
            if excess <= 0:
                break
            if id(message) in self._history_turns:
                limit = max(0, limits[id(message)]-excess)
                limits[id(message)] = limit
                render(message, limit)
        while len(window) > 1 and size() > self.agent_config.gui_history_max_chars:
            window.pop(0)
        self._context = self._context[:2] + window
        kept = {id(m) for m in self._context}
        self._history_turns = {key:value for key,value in self._history_turns.items() if key in kept}
        self.last_history_stats = {"before_messages": before, "after_messages": len(self._context),
                                   "history_chars": size(), "truncated_thoughts": truncated}

    def _print_response_log(self):
        path = getattr(self.model_client, "last_response_log", None)
        if self.agent_config.verbose and isinstance(path, (str, Path)):
            print(f"📝 本轮原始回复记录：{path}", flush=True)

    def _execute_step(
        self, user_prompt: str | None = None, is_first: bool = False
    ) -> StepResult:
        """Execute a single step of the agent loop."""
        self._step_count += 1
        # Consume once even when this step pauses, fails or takes a direct entrance.
        feedback, self._pending_feedback = self._pending_feedback, None

        # Capture current screen state
        try:
            device_factory = get_device_factory()
            screenshot = device_factory.get_screenshot(self.agent_config.device_id)
            current_app = device_factory.get_current_app(self.agent_config.device_id)
        except Exception as e:
            return StepResult(False, True, None, "", f"Device error: {e}")

        guard_hint = ""
        if self.task_guard is not None:
            try:
                guard_hint = self.task_guard.before_step(
                    screenshot, current_app, device_factory=device_factory
                )
                screenshot, current_app = self.task_guard.last_screenshot, self.task_guard.last_app
                if self.task_guard.report.get("status") in {"needs_user_input", "verified", "price_confirmed"}:
                    return StepResult(True, True, None, "", self.task_guard.report["message"])
            except Exception as e:
                return StepResult(False, True, None, "", f"页面核验失败：{e}")

        # Build messages
        if is_first:
            self._context.append(
                MessageBuilder.create_system_message(self.agent_config.system_prompt)
            )

            screen_info = MessageBuilder.build_screen_info(current_app)
            text_content = f"{user_prompt}\n\n{screen_info}"
            if guard_hint:
                text_content += "\n\n程序页面检查：" + guard_hint

            self._context.append(
                MessageBuilder.create_user_message(
                    text=text_content, image_base64=screenshot.base64_data
                )
            )
        else:
            screen_info = MessageBuilder.build_screen_info(current_app)
            text_content = f"** Screen Info **\n\n{screen_info}"
            if guard_hint:
                text_content += "\n\n程序页面检查：" + guard_hint

            self._context.append(
                MessageBuilder.create_user_message(
                    text=text_content, image_base64=screenshot.base64_data
                )
            )

        msgs = get_messages(self.agent_config.lang)
        locate_entrance = getattr(self.task_guard, "take_confirmed_entrance", None)
        entrance = locate_entrance(screenshot) if callable(locate_entrance) else None
        entrance_field = None
        if entrance:
            entrance_field, action = entrance
            response = ModelResponse(
                thinking="程序已定位用户确认的入口，点击前重新核对控件。",
                action=f'do(action="Tap", element={action["element"]})',
                raw_content="",
            )
        else:
            # Get model response
            self._compact_gui_context()
            try:
                print("\n" + "=" * 50)
                print(f"💭 {msgs['thinking']}:")
                print("-" * 50)
                response = self.model_client.request(self._request_messages(screenshot, feedback))
                self._print_response_log()
            except Exception as e:
                self._print_response_log()
                if self.agent_config.verbose:
                    traceback.print_exc()
                return StepResult(
                    success=False,
                    finished=True,
                    action=None,
                    thinking="",
                    message=f"Model error: {e}",
                )

            # Parse action from response
            try:
                action = parse_action(response.action)
            except ValueError as e:
                if self.agent_config.verbose:
                    traceback.print_exc()
                return StepResult(False, True, None, response.thinking, f"Invalid model action: {e}")

        completion_message = action.get("message", "").strip().rstrip("。.!！").lower()
        generic_completion = completion_message in {
            "完成", "已完成", "任务完成", "done", "completed", "task completed"
        } or completion_message == (current_app or "").strip().lower()
        if (self.task_guard is None and is_first
                and action.get("_metadata") == "finish" and generic_completion):
            return StepResult(
                False, True, action, response.thinking,
                "Model returned a generic finish before any phone action; task completion is unverified",
            )

        proposed_point = action.get("element")
        if self.task_guard is not None:
            try:
                interaction = (self.model_config.resolved_protocol == "ui-venus"
                               and action.get("action") == "Take_over")
                options = {"user_request": True} if interaction else {}
                if entrance_field:
                    options["confirmed_entrance_field"] = entrance_field
                decision = self.task_guard.before_action(action, screenshot, current_app, device_factory, **options)
            except Exception as e:
                return StepResult(False, True, action, response.thinking, f"页面核验失败：{e}")
            if decision.status in {"verified", "price_confirmed"}:
                action = {"_metadata": "finish", "message": decision.message}
            elif decision.status != "allow":
                self._context[-1] = MessageBuilder.remove_images_from_message(self._context[-1])
                if not entrance_field:
                    self._append_assistant_response(response)
                if self.agent_config.verbose:
                    print(f"🛡 页面检查（{decision.status}）：{decision.message}", flush=True)
                if decision.status == "retry":
                    self._context.append(MessageBuilder.create_user_message(decision.message))
                    reason = getattr(decision, "feedback", None)
                    if (not entrance_field and action.get("action") == "Tap"
                            and action.get("element") == proposed_point and isinstance(reason, dict)
                            and reason.get("type") == "candidate_mismatch" and reason.get("executed") is False):
                        self._pending_feedback = reason
                return StepResult(
                    decision.status in {"retry", "unavailable", "needs_user_input"},
                    decision.status != "retry", action, response.thinking, decision.message,
                )

        if self.agent_config.verbose:
            # Print thinking process
            print("-" * 50)
            print("🎯 程序定位到已确认入口：" if entrance_field else f"🎯 {msgs['action']}:")
            print(json.dumps(action, ensure_ascii=False, indent=2))
            print("=" * 50 + "\n")

        # Remove image from context to save space
        self._context[-1] = MessageBuilder.remove_images_from_message(self._context[-1])

        # Execute action
        try:
            result = self.action_handler.execute(
                action, screenshot.width, screenshot.height
            )
        except Exception as e:
            result = ActionResult(False, True, f"Action error: {e}")
        try:
            after_action = getattr(self.task_guard, "after_action", None)
            if callable(after_action):
                after_action(action, result)
        except Exception as e:
            if self.agent_config.verbose:
                traceback.print_exc()
            return StepResult(False, True, action, response.thinking, f"Action error: {e}")

        # Record the corrected Tap, not the model's discarded coordinates.
        if result.success and action.get("action") == "Tap" and action["element"] != proposed_point:
            response = ModelResponse(thinking="按程序核验后的坐标点击，等待页面结果。",
                                     action=f'do(action="Tap", element={action["element"]})',
                                     raw_content="")
        self._append_assistant_response(response)

        # Check if finished
        finished = not result.success or action.get("_metadata") == "finish" or result.should_finish

        if finished and self.agent_config.verbose:
            msgs = get_messages(self.agent_config.lang)
            print("\n" + "=" * 50)
            if result.success:
                label = ("本次行程页面核验通过"
                         if self.task_guard is not None and self.task_guard.report.get("status") == "verified"
                         else "模型结束执行（结果仍需核实）")
                print(f"{label}: {result.message or action.get('message', msgs['done'])}")
            else:
                print(f"❌ Execution failed: {result.message}")
            print("=" * 50 + "\n")

        return StepResult(
            success=result.success,
            finished=finished,
            action=action,
            thinking=response.thinking,
            message=result.message or action.get("message"),
        )

    @property
    def context(self) -> list[dict[str, Any]]:
        """Get the current conversation context."""
        return self._context.copy()

    @property
    def step_count(self) -> int:
        """Get the current step count."""
        return self._step_count
