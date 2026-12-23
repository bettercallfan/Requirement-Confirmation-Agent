"""One paused ride question over a private, short-lived ADB reverse connection."""
import json
import re
import secrets
import socket
import subprocess
import time
from decimal import Decimal

from schema import GUIAnswer, GUIQuestion

PACKAGE = "org.rideassistant.dialog"
DIDI = "com.sdu.didi.psnger"


class DialogUnavailable(RuntimeError):
    """Only a failure before display and with no pending phone answer can fall back."""


def _money(low, high):
    return f"¥{low:.2f}" if low == high else f"¥{low:.2f}–{high:.2f}"


def _route_label(state, field):
    parent = state[field]["value"]
    hint = (state.get("gui_place_hints") or {}).get(field) or {}
    option = hint.get("option") or (state.get("gui_place_details") or {}).get(field) or {}
    detail = option.get("name") or hint.get("detail")
    if not detail or detail in parent:
        return parent
    if parent in detail or parent == "当前位置" or option.get("id") == "suggested_stop":
        return detail
    return f"{parent} · {detail}"


def dialog_payload(q: GUIQuestion, state: dict) -> dict:
    """Send display data only. Never pass credentials, task paths, or a whole state dump."""
    data = {"id": q.id, "version": state["version"], "field": q.field, "kind": q.kind}
    if q.kind == "quote":
        quote = q.quote
        low, high = Decimal(quote.min_yuan), Decimal(quote.max_yuan)
        data.update(route=" → ".join(_route_label(state, f) for f in ("departure", "destination")),
                    vehicle=quote.vehicle, total=_money(low, high), verified=q.route_verified,
                    conditions=list(quote.conditions))
        fees = [c for c in quote.conditions if re.fullmatch(r"需另付高速路桥费约\d+(?:\.\d{1,2})?元", c)]
        if len(fees) == 1:
            fee = Decimal(re.search(r"[\d.]+", fees[0])[0])
            if 0 < fee < low:
                data.update(base=_money(low-fee, high-fee), fee=f"约 ¥{fee:.2f}")
                data["conditions"].remove(fees[0])
        if q.within_budget is False:
            data["warning"] = f"预估{'最高价' if low != high else '总价'}超过您设定的 ¥{q.budget_yuan} 上限。"
        return data
    if q.kind not in ("place_detail", "entrance"):
        raise DialogUnavailable("此问题请在终端回答")
    parent = state[q.field]["value"]
    data.update(parent=parent, mode=q.mode or "choose", options=[])
    if q.current_place:
        data["current"] = q.current_place.model_dump()
    # Shorten only the common parent. Preserve full labels for ambiguous rows.
    labels = [o.name.removeprefix(parent + "-").strip() or o.name for o in q.options]
    common_address = len({o.address for o in q.options}) == 1
    if len(set((o.name.strip(), o.address.strip()) for o in q.options)) != len(q.options):
        raise DialogUnavailable("候选位置显示相同，请核对后再选择")
    for label, option in zip(labels, q.options):
        short = labels.count(label) == 1
        data["options"].append(dict(id=option.id, label=label if short else option.name,
                                    address="" if short and common_address and label != option.name else option.address))
    return data


def phone_answer(q: GUIQuestion, message: dict) -> GUIAnswer:
    action = message.get("action")
    allowed = {"action", "id", "version"}
    if action == "choose":
        allowed.add("option")
    elif action == "provide_place_detail":
        allowed.add("detail")
    if message.keys() - allowed:
        raise ValueError("手机回答含有多余字段")
    if action == "cancel":
        return GUIAnswer(action=action, evidence="取消")
    if q.kind == "quote" and action in ("accept_quote", "reject_quote"):
        return GUIAnswer(action=action, evidence="接受报价" if action == "accept_quote" else "不接受，结束查询")
    if q.kind in ("entrance", "place_detail") and action == "choose":
        option = next((o for o in q.options if o.id == message.get("option")), None)
        if option:
            return GUIAnswer(action=action, option_id=option.id, evidence="确认选择" + option.name)
    if q.kind == "place_detail":
        if action == "confirm_place" and q.mode == "confirm":
            return GUIAnswer(action=action, evidence="确认使用" + q.current_place.name)
        if action == "provide_place_detail":
            value = message.get("detail")
            if isinstance(value, str) and 2 <= len(value.strip()) <= 300 and value.isprintable():
                return GUIAnswer(action=action, place_detail=value.strip(), evidence=value.strip())
    raise ValueError("手机回答不属于当前问题")


def _read(stream):
    line = stream.readline(8193)
    if not line or len(line) > 8192 or not line.endswith(b"\n"):
        raise ValueError("弹窗已关闭或消息不完整")
    data = json.loads(line)
    if not isinstance(data, dict):
        raise ValueError("弹窗消息格式无效")
    return data


def _send(conn, obj):
    conn.sendall(json.dumps(obj, ensure_ascii=False, allow_nan=False).encode() + b"\n")


class PhoneDialog:
    def __init__(self, device_id, timeout=600):
        self.device_id = device_id
        self.timeout = timeout

    def _adb(self, *args, timeout=5):
        p = subprocess.run(["adb", "-s", self.device_id, *args], capture_output=True,
                           text=True, timeout=timeout, check=False)
        if p.returncode or p.stdout.startswith("Error:"):
            raise OSError(f"ADB 操作失败（{args[0]}），请检查设备连接和授权")
        return p.stdout.strip()

    def _foreground(self):
        for args in (("displays",), ()):
            dump = self._adb("shell", "dumpsys", "window", *args)
            if "mCurrentFocus=" in dump:
                match = re.search(r"mCurrentFocus=Window\{[^}\n]*?\s([\w.]+)/", dump)
                return match[1] if match else None
        return None

    def _wait_for(self, package, seconds=5):
        deadline = time.monotonic() + seconds
        while True:
            if self._foreground() == package:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(.22)

    def ask(self, question, state):
        return self._present(question, state, DIDI)

    def _present(self, question, state, owner):
        data = dialog_payload(question, state)
        if not owner or owner == PACKAGE or self._foreground() != owner:
            raise RuntimeError("前台应用不符合预期，请检查手机是否解锁并打开正确页面")
        try:
            installed = self._adb("shell", "pm", "path", PACKAGE)
            if not installed.startswith("package:"):
                raise OSError()
        except (OSError, subprocess.TimeoutExpired):
            raise DialogUnavailable("未检测到打车助手 APK，请检查安装") from None

        token = secrets.token_hex(32)
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen(2)
            # Use an explicit device port so reverse tracking and removal refer to
            # the same mapping even across several prompts on one ADB connection.
            for _ in range(3):
                port = str(49152 + secrets.randbelow(16384))
                try:
                    self._adb("reverse", "--no-rebind", "tcp:" + port, f"tcp:{server.getsockname()[1]}")
                    break
                except OSError:
                    continue
            else:
                raise DialogUnavailable("未能建立手机回传通道") from None
            try:
                answer = self._show(server, port, token, data, question, owner)
            finally:
                try:
                    self._adb("reverse", "--remove", "tcp:" + port)
                except (OSError, subprocess.TimeoutExpired):
                    print("打车助手：回传监听已关闭，未能移除设备转发 tcp:" + port)
        if not self._wait_for(owner):
            raise RuntimeError("手机未回到原应用，未继续执行")
        return answer

    def _show(self, server, port, token, data, question, owner):
        # One authenticated connection carries exactly one question and one answer.
        # Never open a second input channel after handing the question to the phone.
        handed_off = False
        try:
            self._adb("shell", "am", "start", "-W", "-n", PACKAGE + "/.DialogActivity",
                      "--ei", "port", port, "--es", "token", token, timeout=10)
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                server.settimeout(max(.1, deadline-time.monotonic()))
                conn, _ = server.accept()
                with conn, conn.makefile("rb") as stream:
                    conn.settimeout(2)
                    try:
                        hello = _read(stream)
                    except (OSError, ValueError):
                        continue
                    if hello != {"hello": token}:
                        continue
                    handed_off = True
                    _send(conn, data)
                    conn.settimeout(8)
                    if _read(stream) != {"shown": question.id} or not self._wait_for(PACKAGE, 2):
                        raise ValueError("未确认手机弹窗已显示")
                    conn.settimeout(self.timeout)
                    msg = _read(stream)
                    if (msg.get("id") != question.id or type(msg.get("version")) is not int
                            or msg["version"] != data["version"]):
                        raise ValueError("已过期的手机回答")
                    answer = phone_answer(question, msg)
                    if self._foreground() != PACKAGE:
                        raise ValueError("弹窗不在前台，未采用回答")
                    _send(conn, {"accepted": question.id})
                    return answer
            raise TimeoutError()
        except (OSError, subprocess.TimeoutExpired) as exc:
            if handed_off:
                if isinstance(exc, TimeoutError):
                    raise TimeoutError("等待手机回答超时，已停止本次查询") from None
                raise RuntimeError("手机交互中断，未恢复操作") from None
            if self._wait_for(owner, 2):
                raise DialogUnavailable("手机弹窗未启动") from None
            raise RuntimeError("无法核实手机前台，已停止操作") from None


def _demo(kind):
    """Standalone fictional examples. No ride state, model call or screen control."""
    field = "destination" if kind == "destination" else "departure"
    state = {"version": 1, "departure": {"value": "滨江会展中心"}, "destination": {"value": "城市科技园"}}
    params = {"id": secrets.token_hex(16), "text": "模拟问题"}
    if kind == "quote":
        return GUIQuestion(**params, field="quote", kind="quote", quote=dict(
            min_yuan="52.30", max_yuan="52.30", vehicle="快车", service_key="demo",
            conditions=["需另付高速路桥费约7元"])), state
    params.update(kind="place_detail", field=field)
    if kind == "describe":
        return GUIQuestion(**params, mode=kind), state
    if kind == "confirm":
        return GUIQuestion(**params, mode=kind, current_place={"id": "demo", "name": "展馆东侧上车区"}), state
    places = ["北门", "西北门", "南门", "东门", "展馆入口", "停车场"] if field == "departure" else [
        "研发中心东侧访客入口", "一号楼南广场", "综合服务中心"]
    return GUIQuestion(**params, mode="choose", options=[
        dict(id=str(i), name=state[field]["value"] + "-" + name) for i, name in enumerate(places)
    ]), state


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="仅测试打车助手弹窗，不执行行程")
    parser.add_argument("--device-id", required=True)
    parser.add_argument("--demo", required=True, choices=["pickup", "destination", "confirm", "describe", "quote"])
    args = parser.parse_args()
    dialog = PhoneDialog(args.device_id)
    try:
        from gui_controller import GUIAgentController
        with GUIAgentController(device_id=args.device_id).session():
            result = dialog._present(*_demo(args.demo), dialog._foreground())
        print("模拟回答", result.model_dump(exclude_none=True))
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
        parser.exit(1, f"弹窗演示中止，{error}\n")
