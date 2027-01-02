"""The adapter for the user's own Ollama server, and the fallback a single-model role needs.

A server that is not running used to cost about 20 seconds on most model calls: the
connection error was retried with the back-off meant for a cloud provider, until the
cascade's hedge delay started the next model. A role with one model and no cascade (the
final check, the planner) used up every retry and then failed.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any
from urllib.parse import urlsplit

from weebot.application.ports.llm_port import LLMPort, LLMResponse
from weebot.infrastructure.adapters.llm.openai_adapter import OpenAIAdapter

logger = logging.getLogger(__name__)

# A running server on this machine accepts in about a millisecond. Windows takes seconds to
# refuse a port nobody listens on, so waiting for the refusal is not an option.
CONNECT_TIMEOUT_S = 1.0


class LocalServerDownError(ConnectionError):
    """Nothing accepts connections at OLLAMA_BASE_URL. Retrying will not start it."""


class OllamaAdapter(OpenAIAdapter):
    """Ollama's OpenAI-compatible endpoint, asked only when the server accepts connections."""

    async def chat(self, *args: Any, **kwargs: Any) -> LLMResponse:
        await self._require_server()
        return await super().chat(*args, **kwargs)

    async def _require_server(self) -> None:
        url = urlsplit(str(self._client.base_url))
        port = url.port or (443 if url.scheme == "https" else 80)
        try:
            _reader, writer = await asyncio.wait_for(
                asyncio.open_connection(url.hostname, port), timeout=CONNECT_TIMEOUT_S
            )
        except OSError as exc:  # TimeoutError is an OSError
            logger.warning(
                "Ollama is turned on, but no server answers at %s:%s. Using the next model. "
                "Start Ollama, or set OLLAMA_ENABLED=false in .env.",
                url.hostname,
                port,
            )
            raise LocalServerDownError(
                f"no Ollama server answers at {url.hostname}:{port}"
            ) from exc
        writer.close()


class LocalFirstLLM(LLMPort):
    """A role's Ollama model with one other model behind it.

    The executor's cascade has its own fallbacks. A caller that holds one LLM has none, so a
    stopped server or a spent Ollama quota failed the role outright.
    """

    # Read by unwrap_llm so isinstance checks on the concrete adapter still see through.
    _llm_wrapper = True

    def __init__(self, local: LLMPort, fallback: LLMPort) -> None:
        self._local = local
        self._fallback = fallback

    @property
    def inner(self) -> LLMPort:
        return self._local

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | None = "auto",
        response_format: dict[str, Any] | None = None,
        model: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> LLMResponse:
        call: dict[str, Any] = {
            "messages": messages,
            "tools": tools,
            "tool_choice": tool_choice,
            "response_format": response_format,
            "model": model,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        try:
            return await self._local.chat(**call)
        except Exception as exc:
            logger.warning("Ollama call failed, using the role's next model: %s", str(exc)[:200])
            return await self._fallback.chat(**call)

    async def build_multimodal_message(
        self, role: str, text: str, image_base64: str, media_type: str = "image/png"
    ) -> dict[str, Any]:
        return await self._local.build_multimodal_message(role, text, image_base64, media_type)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__") or name in ("_local", "_fallback"):
            raise AttributeError(name)
        return getattr(self._local, name)
