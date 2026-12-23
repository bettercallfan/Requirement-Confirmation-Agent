"""Offline acceptance for the bundled executor. Run from the business directory."""
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
from queue import Queue
import sys
import subprocess
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from PIL import Image

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from address_service import PlaceSearchResult
from agent import RequirementAgent
from gui_controller import GUIAgentController
from gui_session import GUISession
from schema import PlaceCandidate
from state import StateManager


class LocalModel(BaseHTTPRequestHandler):
    """Scripted model responses only. The executor still parses and checks each action."""
    def log_message(self, *args):
        pass

    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        stream = req.get("stream")
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream" if stream else "application/json")
        self.end_headers()
        base = dict(id="test", created=0, model=req["model"])
        if stream:
            home = (self.server.folder / "state").read_text() == "home"
            action = "Click(box=(500,500))" if home else "Finished(content='核对报价')"
            for content, stop in [(f"<action>{action}</action>", None), ("", "stop")]:
                choice = dict(index=0, delta=dict(content=content), finish_reason=stop)
                chunk = dict(base, object="chat.completion.chunk", choices=[choice])
                self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
            self.wfile.write(b"data: [DONE]\n\n")
            return
        content = "Hi"
        if req["model"] == "test-place":
            ctx = json.loads(req["messages"][1]["content"])
            options = ctx["candidates"] if not ctx["user_detail"] else []
            ask = len(options) >= 2 and ctx["field"] == self.server.field
            role = "上车" if ctx["field"] == "departure" else "下车"
            content = json.dumps(dict(
                need_clarification=ask, reason="测试页面提供两个入口" if ask else "无需补充",
                mode="choose" if ask else None, question=f"您要在哪个门{role}？" if ask else None,
                option_ids=[o["id"] for o in options] if ask else []))
        choice = dict(index=0, message=dict(role="assistant", content=content), finish_reason="stop")
        self.wfile.write(json.dumps(dict(base, object="chat.completion", choices=[choice])).encode())


def lookup(query):
    address = {"西安钟楼": "社会路1号", "创新港校区": "格非路"}[query]
    point = PlaceCandidate(name=query, address=address)
    return PlaceSearchResult(status="matched", selected=point, candidates=[point])


class Handoff(unittest.TestCase):
    def setup_device(self, folder, field, price, missing):
        server = ThreadingHTTPServer(("127.0.0.1", 0), LocalModel)
        server.folder, server.field = folder, field
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}/v1"
        adb = folder / "adb"
        adb.write_text("#!/bin/sh\nexec \"$TEST_PYTHON\" \"$TEST_DEVICE\" \"$@\"\n")
        adb.chmod(0o700)
        # Isolate the device, credentials, configuration, lock and working files.
        env = dict(PATH=str(folder), HOME=str(folder), TMPDIR=str(folder),
                   TEST_PYTHON=sys.executable, TEST_DEVICE=str(HERE / "fake_adb.py"),
                   FAKE_ADB_DIR=str(folder), GUI_RUNS_DIR=str(folder / "runs"),
                   GUI_MODEL="UI-Venus-1.5-30B-A3B", GUI_API_KEY="test", GUI_BASE_URL=base,
                   PLACE_ASSESSOR_BASE_URL=base, PLACE_ASSESSOR_MODEL="test-place",
                   PLACE_ASSESSOR_API_KEY="test", GUI_SEGMENT_TIMEOUT="45",
                   PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1")
        lock_dir = patch.object(tempfile, "tempdir", str(folder))
        lock_dir.start()
        self.addCleanup(lock_dir.stop)
        patcher = patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        Image.new("RGB", (100, 100), "white").save(folder / "screen.png")
        pickup = field == "departure"
        start, end = "西安钟楼 社会路1号", "创新港校区南门 格非路"
        label, box = "输入目的地", "home_search_box_text"
        search = (HERE / "gates.xml").read_text()
        if pickup:
            start, end = end, start
            label, box = "上车点：当前位置", "home_search_box_start_address"
            search = search.replace("way_point_edit_search_address", "poi_select_edit_search_address")
            search = search.replace("<hierarchy>", '<hierarchy><node package="com.sdu.didi.psnger" text="搜索上车点"/>')
        (folder / "search.xml").write_text(search)
        node = '<node package="com.sdu.didi.psnger"'
        (folder / "home.xml").write_text(
            f'<hierarchy>{node} text="西安" resource-id="home_title_bar_city_tv"/>'
            f'{node} text="从 当前位置 上车"/>{node} text="{label}" resource-id="{box}" '
            'bounds="[5,40][95,60]"/></hierarchy>')
        destination = "" if missing else f'{node} text="终点：{end}"/>'
        (folder / "quote.xml").write_text(
            f'<hierarchy>{node} resource-id="quote_preview_title" text="报价预览"/>'
            f'{node} text="起点：{start}"/>{destination}{node} text="出发时间：明天12点"/>'
            f'{node}>{node} text="快车"/>{node} resource-id="fare_price" text="{price}元"/></node></hierarchy>')

    def exercise(self, *, pickup=False, budget=None, price=18, replies=("可以",),
                 status="verified", missing=False):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        folder = Path(temp.name)
        field = "departure" if pickup else "destination"
        self.setup_device(folder, field, price, missing)
        start, end = ("创新港校区", "西安钟楼") if pickup else ("西安钟楼", "创新港校区")
        request = f"明天12点从{start}到{end}"
        fields = dict(departure=start, destination=end, departure_time="明天12点")
        if budget:
            request += f"，预算{budget}元"
            fields["max_price_yuan"] = str(budget)
        ops = [dict(field=k, value=v, evidence=v) for k, v in fields.items()]
        decisions = iter([dict(dialogue_act="request", operations=ops,
                               next_action="SEARCH_PLACE", target_field="departure"),
                          dict(dialogue_act="confirm", operations=[], next_action="CONFIRM_REQUIREMENT")])
        state = StateManager()
        agent = RequirementAgent(SimpleNamespace(chat=lambda _: json.dumps(next(decisions))),
                                 state, SimpleNamespace(search=lookup))
        # Test-only planning driver. No production queue adapter is installed.
        commands, events = Queue(), Queue()
        trace = []
        answers = iter(["确认", "南门", *replies])
        results = []

        def planner():
            commands.put(dict(type="START", task=dict(request=request)))
            while True:
                event = events.get()
                if event["type"] == "QUESTION":
                    reply = next(answers, None)
                    trace.append(dict(question=event["question"], answer=reply))
                    commands.put(dict(type="ANSWER", answer=reply))
                elif event["type"] == "FINISHED":
                    results.append(event["result"]["data"])
                    return
                else:
                    return

        worker = threading.Thread(target=planner, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(events.put, dict(type="TERMINATED"))

        def answer(text):
            events.put(dict(type="QUESTION", question=text))
            command = commands.get(timeout=3)
            self.assertEqual(command["type"], "ANSWER")
            if command["answer"] is None:
                raise EOFError("意外的追问")
            return command["answer"]

        def gui_answer(_):
            q = state.state.gui_question
            labels = "、".join(o.name for o in q.options)
            return answer(q.text + (f" 选项：{labels}" if labels else ""))

        command = commands.get(timeout=3)
        self.assertEqual(command["type"], "START")
        first = agent.process_turn(command["task"]["request"])
        self.assertFalse(first.ready_for_gui)
        self.assertFalse((folder / "commands.jsonl").exists())
        self.assertTrue(agent.process_turn(answer(first.reply_text)).ready_for_gui)
        controller = GUIAgentController(check_city=True)
        popen = subprocess.Popen
        with (folder / "console").open("w+") as console:
            def quiet_child(*args, **kwargs):
                kwargs.setdefault("stdout", console)
                return popen(*args, **kwargs)

            with redirect_stdout(console), patch.object(subprocess, "Popen", quiet_child):
                out = GUISession(controller, state, agent, output=print, read_input=gui_answer).run()
            console.seek(0)
            self.assertEqual(out["status"], status, console.read()[-1200:])
        segments = sorted((json.loads(p.read_text()) for p in (folder / "runs").glob("*/result.json")),
                          key=lambda item: item["segment_index"])
        self.assertEqual(segments[0]["question"]["field"], field)
        self.assertEqual([s["question"]["kind"] for s in segments if "question" in s],
                         ["place_detail"] + ["quote"] * len(replies))
        self.assertEqual(len(trace), 2 + len(replies))
        calls = [json.loads(line) for line in (folder / "commands.jsonl").read_text().splitlines()]
        taps = [c[3:5] for c in calls if c[:3] == ["shell", "input", "tap"]]
        self.assertEqual(taps, [["50", "50"], ["27", "35"]])
        self.assertEqual(out["quote"]["max_yuan"], str(price))
        self.assertEqual(out["quote_accepted"], status in {"verified", "price_confirmed"})
        self.assertEqual(out["route_verified"], not missing)
        self.assertIn("南门", trace[1]["question"])
        self.assertIn(str(price), trace[2]["question"])
        self.assertEqual(segments[1]["question"]["budget_yuan"], str(budget) if budget else None)
        if len(replies) == 2:
            self.assertEqual(segments[2]["question"]["budget_yuan"], "65")
            self.assertFalse(segments[2]["quote_accepted"])
        if status == "quote_declined":
            self.assertEqual(len(segments), 2)
        data = dict(success=out["goal_satisfied"], description=out["message"], status=out["status"],
                    quote_accepted=out["quote_accepted"], within_budget=out["within_budget"])
        events.put(dict(type="FINISHED", result=dict(data=data)))
        worker.join(3)
        self.assertEqual(len(results), 1)
        result = results[0]
        self.assertEqual(result["success"], status == "verified")
        self.assertTrue(result["description"])
        print(json.dumps(dict(request=request, interaction=trace, data=result),
                         ensure_ascii=False), flush=True)
        return result

    def test_01_dropoff_no_budget(self):
        self.assertIsNone(self.exercise()["within_budget"])

    def test_02_pickup_within_budget(self):
        self.assertTrue(self.exercise(pickup=True, budget=20)["within_budget"])

    def test_03_budget_change(self):
        self.assertTrue(self.exercise(budget=20, price=60, replies=("最多65元", "可以"))["within_budget"])

    def test_04_accept_over_budget(self):
        self.assertFalse(self.exercise(budget=20, price=60, replies=("60元也行",))["within_budget"])

    def test_05_decline(self):
        self.exercise(budget=20, price=60, replies=("不接受",), status="quote_declined")

    def test_06_missing_destination(self):
        self.exercise(missing=True, status="price_confirmed")


if __name__ == "__main__":
    unittest.main(verbosity=2)
