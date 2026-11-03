"""单用户语音入口：腾讯云 ASR → 现有 Agent → 腾讯云 TTS。

只生成 GUI 预览任务，不启动设备。运行方式见 README；不改变原有文本入口。
"""
import argparse
import base64
import binascii
import hashlib
import hmac
import io
import json
import os
import re
import threading
import uuid
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SAMPLE_RATE = 16000
MAX_SECONDS = 60
MAX_AUDIO_BYTES = SAMPLE_RATE * 2 * MAX_SECONDS + 4096


class VoiceError(Exception):
    def __init__(self, code, message, status=400):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


def validate_audio(audio):
    """只接受完整的单声道、16 kHz、16 位 PCM WAV，不自动猜测格式。"""
    if not audio or len(audio) > MAX_AUDIO_BYTES:
        raise VoiceError("invalid_audio", "录音为空或过大，请录制不超过60秒的语音。")
    try:
        with wave.open(io.BytesIO(audio), "rb") as wav:
            if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate(), wav.getcomptype()) != (1, 2, SAMPLE_RATE, "NONE"):
                raise VoiceError("invalid_audio", "需要单声道、16 kHz、16位 PCM WAV 录音。")
            frames = wav.getnframes()
            if not 0 < frames <= SAMPLE_RATE * MAX_SECONDS:
                raise VoiceError("invalid_audio", "录音时长必须大于0且不超过60秒。")
            pcm = wav.readframes(frames)
            if len(pcm) != frames * 2:
                raise VoiceError("invalid_audio", "录音不完整，请重新录音。")
            if not any(pcm):
                raise VoiceError("empty_audio", "没有录到声音，请检查麦克风后重录。")
    except (wave.Error, EOFError, ValueError) as exc:
        raise VoiceError("invalid_audio", "无法读取 WAV 录音，请重新录音。") from exc


def split_reply(text):
    """按标点优先切分；每段≤120字符且≤300 UTF-8字节，完整保留正文。"""
    remaining, parts = text.strip(), []
    while remaining:
        size, end = 0, 0
        for char in remaining[:120]:
            size += len(char.encode("utf-8"))
            if size > 300:
                break
            end += 1
        if end < len(remaining):
            boundaries = list(re.finditer(r"[。！？!?；;\n，,]", remaining[:end]))
            if boundaries:
                end = boundaries[-1].end()
        part = remaining[:end].strip()
        if part:
            parts.append(part)
        remaining = remaining[end:].lstrip()
    return parts


class TencentSpeech:
    """语音适配保留在本文件内；SDK 仅在服务启动时加载。"""
    def __init__(self, voice_type=1001, speed=-0.5):
        from tencentcloud.common.credential import Credential
        from tencentcloud.common.profile.client_profile import ClientProfile
        from tencentcloud.common.profile.http_profile import HttpProfile
        from tencentcloud.asr.v20190614 import asr_client, models as asr_models
        from tencentcloud.tts.v20190823 import tts_client, models as tts_models

        secret_id, secret_key = os.getenv("TENCENTCLOUD_SECRET_ID"), os.getenv("TENCENTCLOUD_SECRET_KEY")
        if not secret_id or not secret_key:
            raise RuntimeError("请设置 TENCENTCLOUD_SECRET_ID 和 TENCENTCLOUD_SECRET_KEY")
        credential = Credential(secret_id, secret_key, os.getenv("TENCENTCLOUD_TOKEN") or None)
        profile = ClientProfile()
        profile.httpProfile = HttpProfile(reqTimeout=30)
        self.asr = asr_client.AsrClient(credential, "", profile)
        self.tts = tts_client.TtsClient(credential, "", profile)
        self.asr_models, self.tts_models = asr_models, tts_models
        self.voice_type, self.speed = voice_type, speed

    def recognize_audio(self, audio):
        data = base64.b64encode(audio).decode("ascii")
        if len(data) > 3 * 1024 * 1024:
            raise ValueError("编码后音频超过腾讯云一句话识别限制")
        request = self.asr_models.SentenceRecognitionRequest()
        request.from_json_string(json.dumps({
            "EngSerViceType": "16k_zh", "SourceType": 1, "VoiceFormat": "wav",
            "Data": data, "DataLen": len(audio), "ConvertNumMode": 1,
            "FilterDirty": 0, "FilterModal": 0, "FilterPunc": 0,
        }))
        result = self.asr.SentenceRecognition(request).Result
        return result.strip() if isinstance(result, str) else ""

    def synthesize_reply(self, text):
        segments = []
        for part in split_reply(text):
            request = self.tts_models.TextToVoiceRequest()
            request.from_json_string(json.dumps({
                "Text": part, "SessionId": str(uuid.uuid4()), "VoiceType": self.voice_type,
                "ModelType": 1, "PrimaryLanguage": 1, "SampleRate": SAMPLE_RATE,
                "Codec": "wav", "Speed": self.speed,
            }, ensure_ascii=False))
            encoded = self.tts.TextToVoice(request).Audio
            try:
                decoded = base64.b64decode(encoded, validate=True)
                with wave.open(io.BytesIO(decoded), "rb") as wav:
                    if wav.getnframes() <= 0 or wav.getsampwidth() != 2 or wav.getcomptype() != "NONE":
                        raise ValueError("合成语音格式异常")
            except (binascii.Error, TypeError, wave.Error, EOFError) as exc:
                raise ValueError("未收到有效的合成语音") from exc
            segments.append(encoded)
        if not segments:
            raise ValueError("没有可播报的回复")
        return segments


class VoiceService:
    """一个进程只服务一个用户；用序号、最近一轮缓存和锁防止重复推进。"""
    def __init__(self, create_agent, recognize, synthesize, make_gui_prompt):
        self.create_agent, self.recognize = create_agent, recognize
        self.synthesize, self.make_gui_prompt = synthesize, make_gui_prompt
        self.lock = threading.Lock()
        self.state, self.agent = create_agent()
        self.conversation_id = str(uuid.uuid4())
        self.next_turn, self.last, self.last_reset = 1, None, None
        self.ended, self.faulted = False, False

    def health(self):
        return {"conversation_id": self.conversation_id, "next_turn": self.next_turn,
                "busy": self.lock.locked(), "ended": self.ended, "requires_reset": self.faulted}

    def _check_conversation(self, conversation_id):
        if conversation_id != self.conversation_id:
            raise VoiceError("stale_conversation", "服务端对话已变更，请重新连接或开始新行程。", 409)

    def _audio_reply(self):
        result = self.last["result"]
        if result.get("reply_text") and not result.get("audio_segments"):
            try:
                result["audio_segments"] = self.synthesize(result["reply_text"])
                result["audio_error"] = None
            except Exception as exc:
                print(f"[语音] TTS失败：{type(exc).__name__}；文字和状态已保留。", flush=True)
                result["audio_segments"] = []
                result["audio_error"] = "语音合成失败，文字回复已保留。可按 r 重试播报。"
        return self.last["status"], result

    def turn(self, conversation_id, turn_id, number, audio):
        if not self.lock.acquire(blocking=False):
            raise VoiceError("busy", "上一轮仍在处理中，请稍后按 r 重试。", 409)
        try:
            self._check_conversation(conversation_id)
            digest = hashlib.sha256(audio).hexdigest()
            if self.last and self.last["id"] == turn_id:
                if self.last["digest"] != digest or self.last["number"] != number:
                    raise VoiceError("request_conflict", "同一请求编号不能提交不同录音。", 409)
                return self._audio_reply()
            if number != self.next_turn:
                raise VoiceError("out_of_order", "请求序号已过期，请重新连接后再录音。", 409)
            if self.ended or self.faulted:
                raise VoiceError("conversation_finished", "本次对话已结束，请按 n 开始新行程。", 409)
            validate_audio(audio)
            try:
                transcript = self.recognize(audio).strip()
            except Exception as exc:
                print(f"[语音] ASR失败：{type(exc).__name__}", flush=True)
                raise VoiceError("asr_error", "语音识别暂时失败，需求状态未改变。可按 r 重试。", 502) from exc
            if not transcript:
                raise VoiceError("empty_transcript", "没有识别到有效内容，请重新录音。")
            result = {"conversation_id": self.conversation_id, "turn_id": turn_id,
                      "turn_number": number, "next_turn": number + 1, "transcript": transcript,
                      "audio_segments": [], "audio_error": None, "gui_prompt": None, "gui_error": None}
            # 在可能修改状态的调用前就保留编号；异常时也不能盲目重放该轮。
            self.last = {"id": turn_id, "number": number, "digest": digest, "result": result, "status": 200}
            self.next_turn += 1
            try:
                result.update(self.agent.process_turn(transcript).model_dump())
            except Exception as exc:
                self.faulted = True
                self.last["status"] = 500
                result.update(error={"code": "agent_error", "message": "Agent 处理异常，请按 n 开始新行程。"}, requires_reset=True)
                print(f"[语音] Agent异常：{type(exc).__name__}", flush=True)
                return self.last["status"], result
            self.ended = result["status"] in {"confirmed", "executing", "completed", "cancelled"}
            if result["ready_for_gui"]:
                try:
                    result["gui_prompt"] = self.make_gui_prompt(self.state.dump())
                except Exception as exc:
                    result["gui_error"] = "GUI预览任务生成失败；未启动设备。"
                    print(f"[语音] GUI预览失败：{type(exc).__name__}", flush=True)
            return self._audio_reply()
        finally:
            self.lock.release()

    def replay(self, conversation_id, turn_id):
        if not self.lock.acquire(blocking=False):
            raise VoiceError("busy", "上一轮仍在处理中，请稍后按 r 重试。", 409)
        try:
            self._check_conversation(conversation_id)
            if not self.last or self.last["id"] != turn_id:
                raise VoiceError("no_reply", "没有找到这一轮回复，请重新连接。", 404)
            return self._audio_reply()
        finally:
            self.lock.release()

    def reset(self, conversation_id, reset_id):
        if not self.lock.acquire(blocking=False):
            raise VoiceError("busy", "上一轮仍在处理中，暂不能开始新行程。", 409)
        try:
            if self.last_reset and self.last_reset[:2] == (conversation_id, reset_id):
                return self.health()
            self._check_conversation(conversation_id)
            state, agent = self.create_agent()
            self.state, self.agent = state, agent
            self.conversation_id = str(uuid.uuid4())
            self.next_turn, self.last = 1, None
            self.ended, self.faulted = False, False
            self.last_reset = (conversation_id, reset_id)
            return self.health()
        finally:
            self.lock.release()


def create_http_server(service, host="127.0.0.1", port=8765, token=""):
    """小型本地 HTTP 服务；远程使用推荐通过 SSH 隧道连接。"""
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass  # 不记录音频、识别文字或认证头。

        def _send(self, status, result):
            body = json.dumps(result, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass  # 调用结果仍保留在 service，客户端可用原编号重试。

        def _authenticate(self):
            if token and not hmac.compare_digest(self.headers.get("Authorization", "").encode("utf-8"),
                                                ("Bearer " + token).encode("utf-8")):
                raise VoiceError("unauthorized", "语音服务令牌不正确。", 401)

        def _body(self, maximum):
            if self.headers.get("Transfer-Encoding"):
                raise VoiceError("invalid_request", "请使用 Content-Length 上传录音。")
            try:
                size = int(self.headers.get("Content-Length", "-1"))
            except ValueError as exc:
                raise VoiceError("invalid_request", "Content-Length 无效。") from exc
            if not 0 <= size <= maximum:
                raise VoiceError("invalid_request", "请求内容为空、缺少长度或超过大小限制。", 413)
            self.connection.settimeout(30)
            body = self.rfile.read(size)
            if len(body) != size:
                raise VoiceError("invalid_request", "音频上传不完整。")
            return body

        @staticmethod
        def _identifier(value):
            if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", value):
                raise VoiceError("invalid_request", "请求编号无效。")
            return value

        def _dispatch(self, method):
            try:
                self._authenticate()
                path = self.path
                if method == "GET" and path == "/health":
                    return self._send(200, service.health())
                if method == "POST" and path == "/turn":
                    if self.headers.get("Content-Type", "").split(";")[0].lower() != "audio/wav":
                        raise VoiceError("invalid_audio", "录音应以 audio/wav 上传。", 415)
                    conversation = self._identifier(self.headers.get("X-Conversation-Id"))
                    turn_id = self._identifier(self.headers.get("X-Turn-Id"))
                    try:
                        number = int(self.headers.get("X-Turn-Number", ""))
                    except ValueError as exc:
                        raise VoiceError("invalid_request", "请求序号无效。") from exc
                    status, result = service.turn(conversation, turn_id, number, self._body(MAX_AUDIO_BYTES))
                    return self._send(status, result)
                if method == "POST" and path in {"/replay", "/reset"}:
                    try:
                        data = json.loads(self._body(4096))
                    except (ValueError, UnicodeError) as exc:
                        raise VoiceError("invalid_request", "请求需要合法 JSON。") from exc
                    if not isinstance(data, dict):
                        raise VoiceError("invalid_request", "请求需要 JSON 对象。")
                    conversation = self._identifier(data.get("conversation_id"))
                    if path == "/replay":
                        status, result = service.replay(conversation, self._identifier(data.get("turn_id")))
                        return self._send(status, result)
                    result = service.reset(conversation, self._identifier(data.get("reset_id")))
                    result["busy"] = False
                    return self._send(200, result)
                raise VoiceError("not_found", "接口不存在。", 404)
            except VoiceError as exc:
                self._send(exc.status, {"error": {"code": exc.code, "message": exc.message}})
            except (TimeoutError, ConnectionError):
                self._send(408, {"error": {"code": "upload_timeout", "message": "上传中断，可按 r 重试。"}})
            except Exception as exc:
                print(f"[语音] 接口异常：{type(exc).__name__}", flush=True)
                self._send(500, {"error": {"code": "server_error", "message": "服务异常，请稍后用原编号重试。"}})

        def do_GET(self):
            self._dispatch("GET")

        def do_POST(self):
            self._dispatch("POST")

    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    return server


def main():
    parser = argparse.ArgumentParser(description="打车需求 Agent 语音服务（单用户、仅GUI预览）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--city", default=None, help="可选默认检索城市；用户明确城市优先")
    parser.add_argument("--user-id", default="local_user")
    parser.add_argument("--memory-db", default=os.getenv("MEMORY_DB_PATH", str(Path(__file__).resolve().parent / "saved_places.sqlite3")))
    parser.add_argument("--voice-type", type=int, default=1001, help="腾讯云音色ID，默认1001")
    parser.add_argument("--speed", type=float, default=-0.5, help="TTS语速参数，范围-2到6")
    args = parser.parse_args()
    token = os.getenv("VOICE_API_TOKEN", "")
    if args.host not in {"127.0.0.1", "localhost"} and not token:
        parser.error("对外监听时请设置 VOICE_API_TOKEN；也可用默认地址配合 SSH 隧道。")
    if not -2 <= args.speed <= 6:
        parser.error("--speed 必须在-2到6之间")
    try:
        from main import build_agent
        from gui_controller import GUIAgentController
        speech = TencentSpeech(args.voice_type, args.speed)
        service = VoiceService(lambda: build_agent(args), speech.recognize_audio,
                               speech.synthesize_reply, GUIAgentController().generate_gui_prompt)
        server = create_http_server(service, args.host, args.port, token)
    except (ImportError, RuntimeError, OSError, ValueError) as exc:
        parser.exit(1, f"语音服务启动失败：{exc}\n")
    print(f"语音服务：http://{args.host}:{args.port}；用户={args.user_id}；仅生成GUI预览任务。", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n语音服务已退出。")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
