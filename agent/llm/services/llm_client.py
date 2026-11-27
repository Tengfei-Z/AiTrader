"""LLM API client abstraction backed by the OpenAI SDK.

默认对接 GLM（智谱 / OneScience 网关），任何 OpenAI 兼容的
chat completions 端点均可通过环境变量切换。
"""

from __future__ import annotations

from typing import Any, Iterable

from openai import APIError as OpenAIError
from openai import AsyncOpenAI

from ...core.config import get_settings
from ...core.exceptions import ExternalServiceError
from ...core.logging_config import get_logger
from ..schemas.chat import ChatMessage

logger = get_logger(__name__)


class LLMClient:
    """Thin wrapper around the OpenAI-compatible LLM chat API."""

    def __init__(self) -> None:
        settings = get_settings()
        raw_key = settings.llm_api_key.get_secret_value()
        masked_key = f"{raw_key[:4]}***{raw_key[-4:]}"
        base_url_raw = str(settings.llm_api_base).rstrip("/")
        base_url = base_url_raw
        if not base_url.endswith("/v1"):
            base_url = f"{base_url}/v1"
        logger.info(
            "llm_client_init",
            base_url=base_url,
            model=settings.llm_model,
            api_key_masked=masked_key,
        )
        self._client = AsyncOpenAI(
            api_key=raw_key,
            base_url=base_url,
        )
        self._model = settings.llm_model

    async def chat_completion(
        self,
        messages: Iterable[ChatMessage],
        *,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: dict[str, Any] | str | None = None,
        temperature: float = 0.7,
        response_format: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Issue a chat completion request via the OpenAI SDK."""

        logger.info(
            "llm_chat_request",
            model=self._model,
            tool_count=len(tools or []),
            tool_choice=tool_choice or "auto",
            temperature=temperature,
        )

        payload_messages = [message.model_dump() for message in messages]
        logger.info(
            "llm_request_payload",
            message_count=len(payload_messages),
            preview=payload_messages[-1] if payload_messages else None,
        )

        try:
            response = await self._client.chat.completions.create(
                model=self._model,
                messages=payload_messages,
                temperature=temperature,
                tools=tools,
                tool_choice=tool_choice,
            )
        except OpenAIError as exc:  # pragma: no cover - network path
            logger.error(
                "llm_sdk_error",
                error_type=type(exc).__name__,
                message=str(exc),
            )
            raise ExternalServiceError(f"LLM SDK error: {exc}") from exc

        return response.model_dump()


llm_client = LLMClient()
