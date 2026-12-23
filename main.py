"""CLI 演示入口。后续语音服务可以直接调用 RequirementAgent.process_turn(text)。"""
import argparse
import ipaddress
import os
from pathlib import Path
import re
import subprocess
from contextlib import ExitStack, contextmanager
from agent import RequirementAgent
from address_service import AddressService
from gui_controller import GUIAgentController
from gui_session import GUISession
from llm_client import LLMClient
from memory_service import MemoryService
from state import StateManager
from terminal_input import read_line


@contextmanager
def configure_gui():
    """Honor the user's local GUI profile before starting a live CLI session."""
    profile = Path.home() / ".config/ride-clarification/gui-provider"
    try:
        provider = profile.read_text().strip()
    except FileNotFoundError:
        yield
        return
    if provider != "ui-venus-245":
        raise RuntimeError("GUI 本地配置无效，请检查 " + str(profile))
    result = subprocess.run(
        [str(Path.home() / "ride_gui_245.sh"), "--resolve"],
        stdout=subprocess.PIPE, text=True, timeout=35, check=False,
    )
    fields = result.stdout.splitlines()
    if result.returncode or len(fields) != 2 or not re.fullmatch(r"[0-9a-f]{64}", fields[1]):
        raise RuntimeError("未能连接 245，已停止。请运行 ~/ride_gui_245.sh --check")
    ip = str(ipaddress.IPv4Address(fields[0]))
    bypass = ",".join(filter(None, (os.getenv("NO_PROXY"), os.getenv("no_proxy"),
                                     ip, "localhost", "127.0.0.1")))
    settings = dict(GUI_BASE_URL=f"http://{ip}:18075/v1", GUI_API_KEY=fields[1],
                    GUI_MODEL="UI-Venus-1.5-30B-A3B", GUI_MODEL_PROTOCOL="ui-venus",
                    NO_PROXY=bypass, no_proxy=bypass)
    original = {key: os.environ.get(key) for key in (*settings, "AUTOGLM_MAIN")}
    try:
        os.environ.pop("AUTOGLM_MAIN", None)
        os.environ.update(settings)
        yield
    finally:
        for key, value in original.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def build_agent(args):
    key = os.getenv("REQUIREMENT_API_KEY") or os.getenv("OPENAI_API_KEY")
    if not key:
        raise RuntimeError("请先设置 REQUIREMENT_API_KEY（或原工程的 OPENAI_API_KEY）")
    map_key = os.getenv("MAP_API_KEY")
    if not map_key:
        print("[提示] 未配置 MAP_API_KEY：可以文字交谈，但无法核实真实 POI，因此不会进入 GUI 阶段。")
    memory = MemoryService(args.memory_db) if args.memory_db else None
    state = StateManager()
    llm = LLMClient(key)
    agent = RequirementAgent(
        llm=llm, state=state,
        address_service=AddressService(map_key, default_city=args.city, llm=llm) if map_key else None,
        memory_service=memory, user_id=args.user_id,
    )
    return state, agent


def main():
    parser = argparse.ArgumentParser(description="打车需求主动澄清 Agent")
    parser.add_argument("--city", default=None, help="可选的默认检索城市；用户明确给出的城市优先")
    parser.add_argument("--device-id", default="emulator-5560")
    parser.add_argument("--user-id", default="local_user", help="仅用于隔离可选本地记忆")
    default_memory_db = os.getenv(
        "MEMORY_DB_PATH",
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "saved_places.sqlite3"),
    )
    parser.add_argument(
        "--memory-db", default=default_memory_db,
        help="SQLite 常用地点记忆数据库路径；默认自动启用，传空字符串可关闭",
    )
    parser.add_argument("--run-gui", action="store_true", help="允许操作指定安卓设备，仅预览报价")
    parser.add_argument("--confirm-ui", choices=("terminal", "phone"), default="terminal",
                        help="GUI 执行期间的地点和金额确认方式，phone 需要安装打车助手 APK")
    args = parser.parse_args()
    if args.confirm_ui == "phone" and not args.run_gui:
        parser.error("--confirm-ui phone 需要同时指定 --run-gui")
    if not args.run_gui:
        return run_dialogue(args)
    with ExitStack() as stack:
        try:
            stack.enter_context(configure_gui())
        except (OSError, RuntimeError, subprocess.TimeoutExpired, ValueError) as exc:
            print(f"GUI 启动失败，未切换到云端。{exc}")
            return 1
        return run_dialogue(args)


def run_dialogue(args):
    state, agent = build_agent(args)
    print("===== 打车需求主动澄清 Agent =====")
    print("输入 exit 退出，:state 查看状态；未加 --run-gui 时默认只预览 GUI 指令。")
    pending_user_text = None
    while True:
        try:
            text = pending_user_text if pending_user_text is not None else read_line("\n用户：").strip()
            pending_user_text = None
        except (EOFError, KeyboardInterrupt):
            print("\n已退出")
            break
        if text.lower() in {"exit", "quit"}:
            break
        if text == ":state":
            print(state.dump())
            continue

        reply = agent.process_turn(text)
        print("\nAgent：", reply.reply_text)
        if reply.status == "cancelled":
            break
        if reply.ready_for_gui:
            print("\n需求已确认，将转交至 GUI 报价预览阶段（不下单）。")
            city = None if state.state.use_app_city else (
                state.state.search_cities.get("departure") or state.state.departure.city or args.city)
            controller = GUIAgentController(device_id=args.device_id, city=city, check_city=True,
                                            reset_before_run=not state.state.gui_city_retry)
            state.state.gui_city_retry = False
            if args.run_gui:
                outcome = GUISession(controller, state, agent, confirm_ui=args.confirm_ui).run()
                if outcome["status"] == "needs_requirement":
                    pending_user_text = outcome.get("pending_user_text")
                    continue
                print("本次交互结果：", outcome["status"])
                return 0 if outcome["status"] in {"verified", "price_confirmed", "cancelled", "budget_unmet", "quote_declined"} else 1
            try:
                code = controller.execute(state.dump(), dry_run=not args.run_gui)
            except (RuntimeError, ValueError, FileNotFoundError) as exc:
                print("GUI 启动失败：", exc)
                break
            print("GUI 子进程退出码：", code)
            if args.run_gui:
                print("本次行程核验结果见上方报告；截图与结果保存在本次 GUI 行程记录目录。")
            else:
                print("以上仅为 GUI 指令预览，未操作手机。")
            break


if __name__ == "__main__":
    raise SystemExit(main())
