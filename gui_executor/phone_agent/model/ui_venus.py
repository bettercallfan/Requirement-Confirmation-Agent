"""UI-Venus mobile wire protocol; execution still uses validated do/finish calls."""

import ast
import copy
import math
import re

from phone_agent.actions.handler import parse_action


# Based on inclusionAI/UI-Venus, UI-Venus-1.5's mobile processor prompt.
# Keep only operations with an equivalent in this executor; no guessed key events
# or long-hold drags. Coordinates in that protocol run from 0 through 999.
MOBILE_PROMPT = """**你是一个手机图形界面智能体代理**
根据用户任务、历史操作和当前截图，只决定一个下一步动作，等待程序实际执行后再判断结果。

### 可用操作
- Click(box=(x,y))：点击。
- Scroll(start=(x,y), end=(x,y))：滑动。
- LongPress(box=(x,y))：长按。
- Type(content='文字')：在已激活的输入框输入。
- Launch(app='应用名称')：打开应用。
- Wait()：短暂等待。
- PressBack()：返回。
- PressHome()：回到桌面。
- Finished(content='结束说明')：请求结束，最终结果仍由程序核验。
- CallUser(content='需要用户回答的问题')：请求用户协助，不代表任务完成。
所有坐标从左上角(0,0)到右下角(999,999)。不支持 Drag、PressEnter、PressRecent。

### 用户任务
{user_task}

### 输出格式
<think>简短判断当前页面</think>
<action>一个完整的上述函数调用</action>
<conclusion>本步说明</conclusion>

### 执行约束
函数参数只使用字面量，字符串中的引号和换行必须正确转义，不输出字典或多条动作。
程序检查中提及的 finish 是执行器内部名称，对应你的 Finished；输出仍只用上述原生函数。
输入前先激活输入框；不把打算做的动作说成已经执行。
后续程序页面检查、用户已确认的位置和金额均须遵守；不得自行改换行程。
遇到选择问题可使用 CallUser，由程序根据实际页面创建可核验的问题，不能编造候选或报价。
打车任务只允许报价预览，禁止叫车、提交订单、支付；金额接受也不授权下单。
"""

REPAIR_PROMPT = (
    "上一轮回复格式无效，未执行任何手机操作。请依据当前截图和本次任务，"
    "重新返回且只返回一条 <action>函数调用</action>。可用函数为 "
    "Click(box=(x,y)), Scroll(start=(x,y),end=(x,y)), LongPress(box=(x,y)), "
    "Type(content='文字'), Launch(app='应用名'), Wait(), PressBack(), PressHome(), "
    "Finished(content='结束说明'), CallUser(content='问题')。坐标只能是0到999的有限数值。"
    "字符串换行和引号必须正确转义；不要输出 do/finish、字典、示例或多个动作，"
    "不要宣称上一轮动作已执行。"
)


def _emit(name, values):
    return name + "(" + ", ".join(f"{key}={value!r}" for key, value in values.items()) + ")"


def _point(value, *, native):
    maximum = 999 if native else 1000
    if (not isinstance(value, (list, tuple)) or len(value) != 2
            or any(type(v) not in (int, float) or not 0 <= v <= maximum
                   or not math.isfinite(v) for v in value)):
        raise ValueError("Invalid UI-Venus coordinates")
    # The official mobile policy and this executor BOTH divide by 1000.
    # 999 is the largest valid native value, not a different scaling divisor.
    # Do not rescale a second time. Clamp only legacy history's outer edge.
    return list(value) if native else [min(999, v) for v in value]


def parse_response(content):
    """Read one native literal call. No eval, tail extraction or pseudo-dicts."""
    remaining, thinking = content.strip(), ""
    if remaining.startswith("<think>"):
        thinking, separator, remaining = remaining[7:].partition("</think>")
        if not separator:
            raise ValueError("Missing UI-Venus </think>")
        thinking, remaining = thinking.strip(), remaining.strip()
    if remaining.startswith("<action>"):
        match = re.fullmatch(
            r"<action>(.*?)</action>(?:\s*<conclusion>.*?</conclusion>)?", remaining, re.S
        )
        if not match:
            raise ValueError("Expected exactly one complete UI-Venus action")
        remaining = match[1].strip()
    try:
        call = ast.parse(remaining, mode="eval").body
        if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name) or call.args:
            raise ValueError("Expected a UI-Venus keyword-only function call")
        values = {}
        for kw in call.keywords:
            if kw.arg is None or kw.arg in values:
                raise ValueError("Duplicate or unpacked UI-Venus argument")
            values[kw.arg] = ast.literal_eval(kw.value)
        schemas = {"Click": {"box"}, "LongPress": {"box"}, "Scroll": {"start", "end"},
                   "Type": {"content"}, "Launch": {"app"}, "CallUser": {"content"},
                   "Finished": {"content"}, "Wait": set(), "PressBack": set(), "PressHome": set()}
        name = call.func.id
        if name not in schemas or (set(values) != schemas[name]
                                  and not (name == "Finished" and not values)):
            raise ValueError("Unsupported UI-Venus action or arguments")
        if name in {"Click", "LongPress"}:
            result = dict(action="Tap" if name == "Click" else "Long Press",
                          element=_point(values["box"], native=True))
        elif name == "Scroll":
            result = dict(action="Swipe", start=_point(values["start"], native=True),
                          end=_point(values["end"], native=True))
        elif name in {"Type", "Launch", "CallUser", "Finished"}:
            value = values.get("app" if name == "Launch" else "content", "")
            if (not isinstance(value, str) or "\x00" in value
                    or (name in {"Launch", "CallUser"} and not value.strip())):
                raise ValueError("Invalid UI-Venus text argument")
            if name == "Finished":
                action = _emit("finish", dict(message=value or "完成"))
                parse_action(action)
                return thinking, action
            target, key = {"Type": ("Type", "text"), "Launch": ("Launch", "app"),
                           "CallUser": ("Take_over", "message")}[name]
            result = dict(action=target, **{key: value})
        else:
            result = dict(action={"Wait": "Wait", "PressBack": "Back", "PressHome": "Home"}[name])
        action = _emit("do", result)
        parse_action(action)  # Keep the executor's existing argument validation.
        return thinking, action
    except (SyntaxError, TypeError, ValueError) as exc:
        raise ValueError(f"Invalid UI-Venus action: {exc}") from exc


def _native_action(action):
    """Render the executor's validated history in the model's own vocabulary."""
    value = parse_action(action)
    if value["_metadata"] == "finish":
        return _emit("Finished", dict(content=value["message"]))
    name = value["action"]
    if name in {"Tap", "Long Press"}:
        return _emit("Click" if name == "Tap" else "LongPress",
                     dict(box=tuple(_point(value["element"], native=False))))
    if name == "Swipe":
        return _emit("Scroll", {k: tuple(_point(value[k], native=False)) for k in ("start", "end")})
    if name in {"Type", "Launch", "Take_over"}:
        target, source, key = {"Type": ("Type", "text", "content"),
                               "Launch": ("Launch", "app", "app"),
                               "Take_over": ("CallUser", "message", "content")}[name]
        return _emit(target, {key: value[source]})
    simple = {"Back": "PressBack", "Home": "PressHome", "Wait": "Wait"}
    if name not in simple:
        raise ValueError(f"Unsupported UI-Venus history action: {name}")
    return _emit(simple[name], {})


def prepare_messages(messages, legacy_parser):
    """Adapt a copy only. Original task, current image and guard feedback remain."""
    from phone_agent.config import get_system_prompt
    result, first_user = copy.deepcopy(messages), True
    for message in result:
        content = message.get("content")
        if message.get("role") == "system" and content in (get_system_prompt("cn"), get_system_prompt("en")):
            message["content"] = "You are a helpful assistant."
        elif message.get("role") == "assistant" and isinstance(content, str):
            if "<answer>" in content or re.match(r"(?:do|finish)\s*\(", content):
                thinking, action = legacy_parser(content)
                message["content"] = f"<think>{thinking}</think><action>{_native_action(action)}</action>"
        elif message.get("role") == "user" and first_user:
            if isinstance(content, str):
                message["content"] = MOBILE_PROMPT.format(user_task=content)
            elif isinstance(content, list):
                texts = [c.get("text", "") for c in content if c.get("type") == "text"]
                rest = [c for c in content if c.get("type") != "text"]
                message["content"] = [{"type": "text", "text": MOBILE_PROMPT.format(user_task="\n".join(texts))}] + rest
            first_user = False
    return result
