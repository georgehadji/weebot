"""Ollama switched on with no server running: the next model is used at once.

In real runs the connection error was retried with cloud back-off, so most calls waited the
cascade's 20 s hedge delay, and the final check (one model, no cascade) failed after 74 s.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import time
from types import SimpleNamespace

import pytest

from weebot.application.agents.planner import PlannerAgent
from weebot.application.ports.llm_port import LLMPort
from weebot.application.strategies.llm_pool import unwrap_llm
from weebot.config.model_refs import ROLE_MODEL_CONFIG, role_primary_model
from weebot.config.settings import get_settings
from weebot.infrastructure.adapters.llm.adapter_factory import AdapterFactory
from weebot.infrastructure.adapters.llm.ollama_adapter import (
    LocalFirstLLM,
    LocalServerDownError,
    OllamaAdapter,
)

LOCAL = "ollama/qwen3:8b"


@pytest.fixture
def ollama_without_a_server(monkeypatch):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    monkeypatch.setenv("OLLAMA_ENABLED", "true")
    monkeypatch.setenv("OLLAMA_MODEL", "qwen3:8b")
    monkeypatch.setenv("OLLAMA_ROLES", "planner,verifier")
    monkeypatch.setenv("OLLAMA_BASE_URL", f"http://127.0.0.1:{port}/v1")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


class _LLM(LLMPort):
    def __init__(self, error: Exception | None = None) -> None:
        self.error, self.models = error, []

    async def chat(self, messages, tools=None, tool_choice="auto", response_format=None,
                   model=None, temperature=None, max_tokens=None):
        self.models.append(model)
        if self.error and (model is None or model.startswith("ollama/")):
            raise self.error
        return SimpleNamespace(content="answer", tool_calls=None, usage={}, model=model)


async def test_a_stopped_server_fails_at_once_and_is_named(ollama_without_a_server, caplog):
    adapter = AdapterFactory().create_adapter("ollama", model=LOCAL)
    started = time.monotonic()
    with caplog.at_level(logging.WARNING), pytest.raises(LocalServerDownError):
        await adapter.chat(messages=[{"role": "user", "content": "hi"}])
    assert time.monotonic() - started < 3, "the connection error was retried"
    assert "OLLAMA_ENABLED=false" in caplog.text


async def test_a_running_server_is_asked():
    async def handle(reader, writer):
        await reader.read(65536)
        body = b'{"id":"1","object":"chat.completion","created":1,"model":"qwen3:8b","choices":' \
            b'[{"index":0,"finish_reason":"stop","message":{"role":"assistant","content":"hi"}}]}'
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n"
            b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body
        )
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server:
        adapter = OllamaAdapter(
            api_key="ollama", base_url=f"http://127.0.0.1:{port}/v1", default_model="qwen3:8b"
        )
        reply = await adapter.chat(messages=[{"role": "user", "content": "hi"}])
    assert reply.content == "hi"


async def test_a_role_with_one_model_falls_back():
    local, cloud = _LLM(LocalServerDownError("down")), _LLM()
    llm = LocalFirstLLM(local, cloud)
    assert (await llm.chat(messages=[])).content == "answer"
    assert unwrap_llm(llm) is local


def test_the_container_puts_a_cloud_model_behind_the_final_check(ollama_without_a_server):
    from weebot.application.di import Container

    container = Container()
    container.configure_defaults()
    llm = container._create_llm_for_role("verifier")
    assert isinstance(llm, LocalFirstLLM)
    assert role_primary_model("verifier") == LOCAL
    assert role_primary_model("verifier", local=False) == ROLE_MODEL_CONFIG["verifier"][0]


async def test_the_planner_goes_on_with_its_cloud_model(ollama_without_a_server):
    llm = _LLM(LocalServerDownError("down"))
    planner = PlannerAgent(llm=llm)
    await planner._chat_json([])
    await planner._chat_json([])
    cloud = ROLE_MODEL_CONFIG["planner"][0]
    assert llm.models == [LOCAL, cloud, cloud]


async def test_a_cancelled_call_is_not_logged_as_ok(caplog):
    from weebot.application.strategies.llm_pool import BoundedLLMAdapter, LLMPool

    class _Slow(_LLM):
        async def chat(self, *args, **kwargs):
            await asyncio.sleep(30)

    bounded = BoundedLLMAdapter(_Slow(), LLMPool(1))
    with caplog.at_level(logging.INFO):
        task = asyncio.create_task(bounded.chat(messages=[], model=LOCAL))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert "outcome=cancelled" in caplog.text and "outcome=ok" not in caplog.text
