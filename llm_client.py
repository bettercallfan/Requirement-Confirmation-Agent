"""沿用现有智谱兼容 OpenAI 接口，支持环境变量切换模型。"""
import os
from openai import OpenAI


class LLMClient:
    def __init__(self, api_key: str, model: str | None = None, base_url: str | None = None):
        self.last_response_info = None
        self.model = model or os.getenv("REQUIREMENT_MODEL", "glm-5.3-flash")
        self.client = OpenAI(
            api_key=api_key,
            base_url=base_url or os.getenv("REQUIREMENT_BASE_URL", "https://open.bigmodel.cn/api/paas/v4"),
            timeout=30.0,
            max_retries=1,
        )

    def chat(self, messages: list[dict]) -> str:
        self.last_response_info = None
        response = self.client.chat.completions.create(
            model=self.model, messages=messages, temperature=0.2,
        )
        self.last_response_info = {
            "response_id": response.id,
            "finish_reason": response.choices[0].finish_reason if response.choices else None,
            "usage": response.usage.model_dump() if response.usage else None,
        }
        if not response.choices or response.choices[0].finish_reason != "stop":
            raise ValueError("模型未完整结束响应，不能用于需求确认")
        content = response.choices[0].message.content
        if not isinstance(content, str) or not content.strip():
            raise ValueError("模型未返回文本内容")
        return content
