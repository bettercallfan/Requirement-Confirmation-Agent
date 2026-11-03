"""本地电脑语音客户端：回车录音/停止，r重试或重播，n新行程，q退出。

无需在本地安装 Agent 或配置腾讯云密钥。支持 --wav 与 --no-play 做无麦克风联调。
"""
import argparse
import base64
import binascii
import io
import os
import threading
import uuid
import wave
from pathlib import Path
from urllib.parse import urlsplit

import requests

SAMPLE_RATE = 16000


def record_audio(device=None, max_seconds=55):
    import sounddevice as sd

    chunks, frames = [], 0
    overflow, limit = threading.Event(), threading.Event()

    def callback(indata, count, _time, status):
        nonlocal frames
        if status:
            overflow.set()
        allowed = min(count, SAMPLE_RATE * max_seconds - frames)
        if allowed > 0:
            chunks.append(bytes(indata)[:allowed * 2])
            frames += allowed
        if frames >= SAMPLE_RATE * max_seconds:
            limit.set()
            raise sd.CallbackStop

    print(f"正在录音，再按回车结束（最多{max_seconds}秒，时长满后按回车发送）。", flush=True)
    try:
        with sd.RawInputStream(samplerate=SAMPLE_RATE, channels=1, dtype="int16",
                               device=device, callback=callback):
            input()
    except sd.PortAudioError as exc:
        raise ValueError("无法打开麦克风，请检查权限、设备编号及16k采样率支持。") from exc
    if overflow.is_set():
        raise ValueError("录音设备发生采集中断，请重新录音。")
    pcm = b"".join(chunks)
    if not pcm or not any(pcm):
        raise ValueError("没有录到声音，请检查麦克风。")
    if limit.is_set():
        print("录音已达到时长上限。")
    output = io.BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(pcm)
    return output.getvalue()


def play_audio(segments, device=None):
    import sounddevice as sd

    for segment in segments:
        try:
            data = base64.b64decode(segment, validate=True)
            with wave.open(io.BytesIO(data), "rb") as wav:
                if wav.getsampwidth() != 2 or wav.getcomptype() != "NONE":
                    raise ValueError("播报音频需要16位PCM WAV格式。")
                with sd.RawOutputStream(samplerate=wav.getframerate(), channels=wav.getnchannels(),
                                        dtype="int16", device=device) as stream:
                    while True:
                        block = wav.readframes(4096)
                        if not block:
                            break
                        stream.write(block)
        except (binascii.Error, wave.Error, EOFError) as exc:
            raise ValueError("播报音频损坏，可按 r 重播。") from exc


class VoiceClient:
    def __init__(self, url, token="", timeout=600, no_play=False, output_device=None):
        self.url, self.timeout = url.rstrip("/"), timeout
        self.no_play, self.output_device = no_play, output_device
        self.http = requests.Session()
        if token:
            self.http.headers["Authorization"] = "Bearer " + token
        self.conversation_id, self.next_turn = None, 1
        self.pending, self.last_reply, self.pending_reset = None, None, None
        self.blocked = False

    def close(self):
        self.http.close()

    def _request(self, method, path, **kwargs):
        try:
            response = self.http.request(method, self.url + path, timeout=(10, self.timeout), **kwargs)
            result = response.json()
            if not isinstance(result, dict):
                raise ValueError("服务端没有返回JSON对象")
            return response.status_code, result
        except (requests.RequestException, ValueError):
            print("未取得服务端结果。可按 r 用原编号重试；不要把超时当成上一句话没有处理。")
            return None, None

    def connect(self):
        status, result = self._request("GET", "/health")
        if status != 200:
            if result:
                print(result.get("error", {}).get("message", "连接失败。"))
            return False
        if not isinstance(result.get("conversation_id"), str) or not isinstance(result.get("next_turn"), int):
            print("服务端接口不兼容，请检查 --server 地址。")
            return False
        self.conversation_id, self.next_turn = result["conversation_id"], result["next_turn"]
        self.blocked = result.get("ended", False) or result.get("requires_reset", False)
        print("已连接到语音服务，同一行程的对话状态会持续保留。")
        if self.blocked:
            print("本次行程已结束或需要重置，请按 n 开始新行程。")
        return True

    def send_audio(self, audio):
        if self.blocked or self.pending_reset:
            print("请先按 n 开始新行程，或按 r 完成上次请求。")
            return
        if self.pending and not self.pending.get("safe_to_replace"):
            print("上一轮结果尚未确定，请先按 r 重试。")
            return
        self.pending = {"audio": audio, "id": str(uuid.uuid4()), "number": self.next_turn}
        self._submit_pending()

    def _submit_pending(self):
        pending = self.pending
        pending.pop("safe_to_replace", None)
        status, result = self._request("POST", "/turn", data=pending["audio"], headers={
            "Content-Type": "audio/wav", "X-Conversation-Id": self.conversation_id,
            "X-Turn-Id": pending["id"], "X-Turn-Number": str(pending["number"]),
        })
        if result is None:
            return
        if result.get("turn_id") == pending["id"]:
            # 已经进入 Agent 的请求，无论播报是否成功，都以该轮返回的序号为准。
            self.pending = None
            self._show_reply(result)
            return
        self._show_error(result)
        code = result.get("error", {}).get("code")
        if code == "asr_error":
            pending["safe_to_replace"] = True
        elif code in {"invalid_audio", "empty_audio", "empty_transcript", "invalid_request"}:
            self.pending = None
        elif code in {"stale_conversation", "out_of_order", "conversation_finished", "unauthorized"}:
            self.blocked = True

    @staticmethod
    def _show_error(result):
        print(result.get("error", {}).get("message", "服务端处理失败。"))

    def _show_reply(self, result):
        self.last_reply = result
        self.next_turn = result.get("next_turn", self.next_turn)
        self.blocked = result.get("requires_reset", False) or result.get("status") in {
            "confirmed", "executing", "completed", "cancelled",
        }
        if result.get("transcript"):
            print("\n识别：", result["transcript"])
        if result.get("error"):
            self._show_error(result)
        if result.get("reply_text"):
            print("\nAgent：", result["reply_text"])
        if result.get("audio_error"):
            print(result["audio_error"])
        if result.get("gui_error"):
            print(result["gui_error"])
        if result.get("gui_prompt"):
            print("\n[GUI预览任务，未启动设备]\n" + result["gui_prompt"])
        if not self.no_play and result.get("audio_segments"):
            try:
                play_audio(result["audio_segments"], self.output_device)
            except Exception as exc:
                print(f"播放失败（{type(exc).__name__}），文字回复已保留。检查输出设备后按 r 重播。")
        if self.blocked:
            print("\n本次对话已结束，请按 n 开始新行程。")

    def retry_or_replay(self):
        if self.pending_reset:
            self.new_conversation()
        elif self.pending:
            self._submit_pending()
        elif self.last_reply:
            status, result = self._request("POST", "/replay", json={
                "conversation_id": self.conversation_id, "turn_id": self.last_reply["turn_id"],
            })
            if status == 200 or (result and result.get("turn_id") == self.last_reply["turn_id"]):
                self._show_reply(result)
            elif result:
                self._show_error(result)
        elif not self.conversation_id:
            self.connect()
        else:
            print("还没有可重播的回复。")

    def new_conversation(self):
        if not self.pending_reset:
            # 先取得当前服务端对话编号，兼容服务重启、旧客户端重连。
            status, result = self._request("GET", "/health")
            if status != 200:
                if result:
                    self._show_error(result)
                return
            self.pending_reset = {"conversation_id": result["conversation_id"], "reset_id": str(uuid.uuid4())}
        status, result = self._request("POST", "/reset", json=self.pending_reset)
        if status == 200:
            self.conversation_id, self.next_turn = result["conversation_id"], result["next_turn"]
            self.pending = self.last_reply = self.pending_reset = None
            self.blocked = False
            print("已开始新行程，保存的常用地点继续保留。")
        elif result:
            self._show_error(result)
            if result.get("error", {}).get("code") == "stale_conversation":
                self.pending_reset = None
                print("服务端对话已变化，请再按 n。")


def main():
    parser = argparse.ArgumentParser(description="本地电脑录音与播放客户端")
    parser.add_argument("--server", default="http://127.0.0.1:8765")
    parser.add_argument("--input-device", help="输入设备编号或名称")
    parser.add_argument("--output-device", help="输出设备编号或名称")
    parser.add_argument("--list-devices", action="store_true")
    parser.add_argument("--max-seconds", type=int, default=55)
    parser.add_argument("--timeout", type=float, default=600, help="等待一轮完整回复的秒数")
    parser.add_argument("--wav", type=Path, help="发送一个已有16k单声道PCM WAV文件后退出")
    parser.add_argument("--no-play", action="store_true", help="仅显示文字，适合无声卡联调")
    args = parser.parse_args()
    url = urlsplit(args.server)
    if url.scheme not in {"http", "https"} or not url.netloc or url.query or url.fragment or url.username:
        parser.error("--server 需要合法的 http/https 服务地址")
    if not 1 <= args.max_seconds <= 60 or args.timeout <= 0:
        parser.error("--max-seconds 范围1到60；--timeout 必须大于0")
    try:
        if args.list_devices:
            import sounddevice as sd
            print(sd.query_devices())
            return
    except Exception as exc:
        parser.exit(1, f"无法访问录音设备：{exc}\n")
    device = lambda value: int(value) if value and value.isdigit() else value
    client = VoiceClient(args.server, os.getenv("VOICE_API_TOKEN", ""), args.timeout,
                         args.no_play, device(args.output_device))
    try:
        if not client.connect():
            return
        if args.wav:
            client.send_audio(args.wav.read_bytes())
            return
        print("回车：开始录音/停止录音；r：重试或重播；n：新行程；q：退出。")
        while True:
            command = input("\n操作：").strip().lower()
            if command in {"q", "quit", "exit"}:
                break
            if command == "r":
                client.retry_or_replay()
            elif command == "n":
                client.new_conversation()
            elif command == "":
                if client.blocked or client.pending_reset or (client.pending and not client.pending.get("safe_to_replace")):
                    print("请先按 r 获取上一轮结果，或按 n 开始新行程。")
                    continue
                try:
                    audio = record_audio(device(args.input_device), args.max_seconds)
                except (ImportError, OSError, ValueError) as exc:
                    print(f"录音失败：{exc}")
                    continue
                client.send_audio(audio)
            else:
                print("请输入回车、r、n 或 q。")
    except (EOFError, KeyboardInterrupt):
        print("\n客户端已退出。")
    except OSError as exc:
        print(f"无法读取录音文件或访问设备：{exc}")
    finally:
        client.close()


if __name__ == "__main__":
    main()
