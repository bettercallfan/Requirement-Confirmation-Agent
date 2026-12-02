# Modified for ride quote previews and model-protocol compatibility; see NOTICE.
"""Model client for AI inference using OpenAI-compatible API."""

import json
import os
import re
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from openai import OpenAI

from phone_agent.config.i18n import get_message


@dataclass
class ModelConfig:
    """Configuration for the AI model."""

    base_url: str = "http://localhost:8000/v1"
    api_key: str = "EMPTY"
    model_name: str = "autoglm-phone-9b"
    max_tokens: int = 3000
    temperature: float = 0.0
    top_p: float = 0.85
    frequency_penalty: float = 0.2
    extra_body: dict[str, Any] = field(default_factory=dict)
    lang: str = "cn"  # Language for UI messages: 'cn' or 'en'
    preserve_special_tokens: bool = True  # Required for local AutoGLM/vLLM boundaries.
    protocol: str = "auto"

    def __post_init__(self):
        if self.protocol not in {"auto", "autoglm", "ui-venus"}:
            raise ValueError("Model protocol must be auto, autoglm or ui-venus")

    @property
    def resolved_protocol(self):
        if self.protocol != "auto":
            return self.protocol
        name = self.model_name.lower().replace("_", "-")
        return "ui-venus" if "ui-venus" in name or "uivenus" in name else "autoglm"


@dataclass
class ModelResponse:
    """Response from the AI model."""

    thinking: str
    action: str
    raw_content: str
    # Performance metrics
    time_to_first_token: float | None = None  # Time to first token (seconds)
    time_to_thinking_end: float | None = None  # Time to thinking end (seconds)
    total_time: float | None = None  # Total inference time (seconds)
    response_log: str | None = None


class _ActionFormatError(ValueError):
    """A complete response failed the existing action parser/validator."""


class ModelClient:
    """
    Client for interacting with OpenAI-compatible vision-language models.

    Args:
        config: Model configuration.
    """

    def __init__(self, config: ModelConfig | None = None, response_log_dir=None):
        self.config = config or ModelConfig()
        self.client = OpenAI(base_url=self.config.base_url, api_key=self.config.api_key)
        self.response_log_dir = Path(response_log_dir) if response_log_dir is not None else None
        self.last_response_log = None
        self._request_count = 0

    def request(self, messages: list[dict[str, Any]]) -> ModelResponse:
        """Retry one complete-but-malformed response without changing history."""
        if self.config.resolved_protocol == "ui-venus":
            from phone_agent.model.ui_venus import prepare_messages
            messages = prepare_messages(messages, self._parse_response)
        request_messages = messages
        for attempt in (1, 2):
            try:
                return self._request_once(request_messages, format_attempt=attempt)
            except _ActionFormatError as exc:
                if attempt == 2:
                    raise ValueError("模型动作格式连续两次无效，本轮未执行任何操作；请查看原始回复记录") from exc
                log = f"；原始回复记录：{self.last_response_log}" if self.last_response_log else ""
                print(f"[模型格式] 上一轮动作未执行，正在请求规范动作（仅重试一次）{log}", flush=True)
                prompt = (
                    "上一轮回复无法解析，未执行任何手机操作。请根据当前截图和本次行程需求重新判断下一步，"
                    "只返回一条完整、参数合法的 do(...) 或 finish(...)。不要解释、不要引用任务文字、"
                    "不要输出代码围栏、示例或多个备选动作，不得宣称上一轮动作已经执行。"
                    if self.config.lang == "cn" else
                    "The previous reply could not be parsed. No phone action was executed. "
                    "Using the current screenshot and task, return exactly one complete, valid do(...) or finish(...) call. "
                    "No prose, quotes of task text, code fences, examples or alternative actions. "
                    "Do not claim the previous action was executed."
                )
                if self.config.resolved_protocol == "ui-venus":
                    from phone_agent.model.ui_venus import REPAIR_PROMPT
                    prompt = REPAIR_PROMPT
                # Keep malformed prose in its diagnostic file only. Do not
                # mutate the caller's screenshot/goal/history or echo the reply.
                request_messages = messages + [{"role": "user", "content": prompt}]

    def _request_once(self, messages: list[dict[str, Any]], *, format_attempt: int) -> ModelResponse:
        """
        Send a request to the model.

        Args:
            messages: List of message dictionaries in OpenAI format.

        Returns:
            ModelResponse containing thinking and action.

        Raises:
            ValueError: If the response cannot be parsed.
        """
        # Start timing
        start_time = time.time()
        time_to_first_token = None
        time_to_thinking_end = None

        raw_content = ""
        reasoning_content = ""
        finish_reason = None
        thinking = action = response_id = error_type = None
        stage = "request"
        self.last_response_log = None
        self._request_count += 1
        try:
            extra_body = dict(self.config.extra_body)
            if self.config.resolved_protocol == "ui-venus":
                extra_body["skip_special_tokens"] = True
            elif self.config.preserve_special_tokens:
                extra_body["skip_special_tokens"] = False
            stream = self.client.chat.completions.create(
                messages=messages, model=self.config.model_name,
                max_tokens=self.config.max_tokens, temperature=self.config.temperature,
                top_p=self.config.top_p, frequency_penalty=self.config.frequency_penalty,
                extra_body=extra_body, stream=True,
            )
            stage = "stream"
            try:
                for chunk in stream:
                    if isinstance(getattr(chunk, "id", None), str):
                        response_id = chunk.id
                    if not chunk.choices:
                        continue
                    choice = chunk.choices[0]
                    delta = choice.delta
                    content = getattr(delta, "content", None) or ""
                    reasoning = (getattr(delta, "reasoning_content", None)
                                 or getattr(delta, "reasoning", None) or "")
                    if not isinstance(content, str) or not isinstance(reasoning, str):
                        raise ValueError("Expected textual content and reasoning fields")
                    if (content or reasoning) and time_to_first_token is None:
                        time_to_first_token = time.time() - start_time
                    reasoning_content += reasoning
                    raw_content += content
                    if "</think>" in raw_content and time_to_thinking_end is None:
                        time_to_thinking_end = time.time() - start_time
                    if choice.finish_reason is not None:
                        finish_reason = choice.finish_reason
            finally:
                stream.close()
            stage = "finish_check"
            if finish_reason != "stop":
                raise ValueError(
                    f"Incomplete model response (finish_reason={finish_reason!r}); no action executed"
                )
            stage = "parse"
            try:
                if self.config.resolved_protocol == "ui-venus":
                    from phone_agent.model.ui_venus import parse_response
                    thinking, action = parse_response(raw_content)
                else:
                    thinking, action = self._parse_response(raw_content)
                from phone_agent.actions.handler import parse_action
                parse_action(action)
            except ValueError as exc:
                raise _ActionFormatError(str(exc)) from exc
            thinking = reasoning_content + thinking
            stage = "parsed"
        except BaseException as exc:
            error_type = type(exc.__cause__).__name__ if isinstance(exc, _ActionFormatError) else type(exc).__name__
            raise
        finally:
            self._record_response({
                "recorded_at": datetime.now(timezone.utc).isoformat(),
                "request_number": self._request_count, "response_id": response_id,
                "format_attempt": format_attempt,
                "model": self.config.model_name, "stage": stage, "error_type": error_type,
                "model_protocol": self.config.resolved_protocol,
                "finish_reason": finish_reason, "raw_content": raw_content,
                "reasoning_content": reasoning_content, "thinking": thinking, "action": action,
                "total_time": time.time()-start_time,
            })

        # Calculate total time
        total_time = time.time() - start_time

        # Print only after boundaries are known, including when tags span chunks.
        print(thinking if thinking.strip() else
              "（本轮模型未返回可展示的思考文本，已收到回复，继续检查动作。）", flush=True)

        # Print performance metrics
        lang = self.config.lang
        print()
        print("=" * 50)
        print(f"⏱️  {get_message('performance_metrics', lang)}:")
        print("-" * 50)
        if time_to_first_token is not None:
            print(
                f"{get_message('time_to_first_token', lang)}: {time_to_first_token:.3f}s"
            )
        if time_to_thinking_end is not None:
            print(
                f"{get_message('time_to_thinking_end', lang)}:        {time_to_thinking_end:.3f}s"
            )
        print(
            f"{get_message('total_inference_time', lang)}:          {total_time:.3f}s"
        )
        print("=" * 50)

        return ModelResponse(
            thinking=thinking,
            action=action,
            raw_content=raw_content,
            time_to_first_token=time_to_first_token,
            time_to_thinking_end=time_to_thinking_end,
            total_time=total_time,
            response_log=str(self.last_response_log) if self.last_response_log else None,
        )

    def _record_response(self, record):
        """Keep response text, including failures, outside the model history.

        Request messages, screenshots, keys and exception text are omitted.
        A parsed action here is only a proposal, not proof of execution.
        """
        if self.response_log_dir is None:
            return
        try:
            self.response_log_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            path = self.response_log_dir / f"response_{self._request_count:04d}_{uuid.uuid4().hex[:8]}.json"
            with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as output:
                json.dump(record, output, ensure_ascii=False, indent=2)
            self.last_response_log = path
        except (OSError, ValueError, TypeError) as exc:
            print(f"[模型日志] 本轮原始回复保存失败（{type(exc).__name__}）。", file=sys.stderr, flush=True)

    def _parse_response(self, content: str) -> tuple[str, str]:
        """Read the final answer after thinking, never commands quoted in thinking.

        The closing answer tag may be absent because it is an EOS token in vLLM.
        Untagged replies may put one final literal action after prose, including
        on the same line. Quotes and competing actions are never a boundary.
        """
        remaining = content.strip()
        thinking = ""
        if remaining.startswith("<think>"):
            thinking, separator, remaining = remaining[len("<think>"):].partition("</think>")
            if not separator:
                raise ValueError("Missing </think>; no final action available")
            thinking = thinking.strip()
            remaining = remaining.strip()
        if remaining.startswith("<answer>"):
            remaining = remaining[len("<answer>"):].strip()
            if remaining.endswith("</answer>"):
                remaining = remaining[:-len("</answer>")].rstrip()
        elif not re.match(r"(?:do|finish)\s*\(", remaining):
            explanation, remaining = self._legacy_final_action(remaining)
            thinking = (thinking + "\n" + explanation).strip()
        if not remaining:
            raise ValueError("Empty final action")
        return thinking, remaining

    @staticmethod
    def _legacy_final_action(content):
        """Find one unquoted final action, then use the strict literal parser.

        Looking for the last 'do(' is unsafe: it may be an example, string,
        incomplete call, or one of several competing proposals.
        """
        from phone_agent.actions.handler import parse_action

        pattern = re.compile(r"(?<![A-Za-z0-9_.])(?:do|finish)\s*\(")
        quotes = {'"': '"', "'": "'", '“': '”', '‘': '’', '`': '`'}
        positions, comments = [], []
        end_quote = None
        index = 0
        while index < len(content):
            char = content[index]
            if end_quote is not None:
                if char == "\\":
                    index += 2
                    continue
                if content.startswith(end_quote, index):
                    index += len(end_quote)
                    end_quote = None
                    continue
                index += 1
                continue
            if char in quotes:
                # An English contraction is prose, not an open string literal.
                if char == "'" and 0 < index < len(content)-1 and content[index-1].isalnum() and content[index+1].isalnum():
                    index += 1
                    continue
                end_quote = char*3 if char in {'"', "'", '`'} and content.startswith(char*3, index) else quotes[char]
                index += 3 if len(end_quote) == 3 else 1
                continue
            if char == "#":
                comments.append(index)
            match = pattern.match(content, index)
            if match:
                positions.append(index)
                index = match.end()
            else:
                index += 1
        if len(positions) != 1:
            raise ValueError("Missing or ambiguous final action; preserve special tokens on the server")
        boundary = positions[0]
        prefix, action = content[:boundary].strip(), content[boundary:].strip()
        same_line_prefix = content[:boundary].rsplit("\n", 1)[-1].strip()
        if (prefix.endswith(".") and same_line_prefix) or any(index >= boundary for index in comments):
            raise ValueError("Final action is qualified or followed by a comment")
        # A single example/negated proposal is still not an executable answer.
        clauses = [value.strip() for value in re.split(r"[。！？\n;；]", prefix) if value.strip()]
        clause = clauses[-1] if clauses else ""
        if re.search(r"(?:例如|示例|举例|假设|禁止|不要|不应|不执行|example|e\.g\.|do not|don't|never)[^。！？\n;；]{0,80}$",
                     clause, re.IGNORECASE):
            raise ValueError("Final action is only an example or a negated proposal")
        # Checks complete syntax, literal arguments, coordinates and action name.
        # No eval or phone operation occurs here.
        parse_action(action)
        return prefix, action


class MessageBuilder:
    """Helper class for building conversation messages."""

    @staticmethod
    def create_system_message(content: str) -> dict[str, Any]:
        """Create a system message."""
        return {"role": "system", "content": content}

    @staticmethod
    def create_user_message(
        text: str, image_base64: str | None = None
    ) -> dict[str, Any]:
        """
        Create a user message with optional image.

        Args:
            text: Text content.
            image_base64: Optional base64-encoded image.

        Returns:
            Message dictionary.
        """
        content = []

        if image_base64:
            content.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/png;base64,{image_base64}"},
                }
            )

        content.append({"type": "text", "text": text})

        return {"role": "user", "content": content}

    @staticmethod
    def create_assistant_message(content: str) -> dict[str, Any]:
        """Create an assistant message."""
        return {"role": "assistant", "content": content}

    @staticmethod
    def remove_images_from_message(message: dict[str, Any]) -> dict[str, Any]:
        """
        Remove image content from a message to save context space.

        Args:
            message: Message dictionary.

        Returns:
            Message with images removed.
        """
        if isinstance(message.get("content"), list):
            message["content"] = [
                item for item in message["content"] if item.get("type") == "text"
            ]
        return message

    @staticmethod
    def build_screen_info(current_app: str, **extra_info) -> str:
        """
        Build screen info string for the model.

        Args:
            current_app: Current app name.
            **extra_info: Additional info to include.

        Returns:
            JSON string with screen info.
        """
        info = {"current_app": current_app, **extra_info}
        return json.dumps(info, ensure_ascii=False)
