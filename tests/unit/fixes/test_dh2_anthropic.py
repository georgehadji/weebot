"""Tool turns in Anthropic's format (D35, defect hunt of 2026-12-31).

Rules: platform.claude.com/docs, "Handle tool calls" and "Parallel tool use", read 2027-01-01.
"""

from __future__ import annotations

import copy

from weebot.infrastructure.adapters.llm._multimodal import build_image_message, convert_messages


def _call(call_id):
    return {"id": call_id, "type": "function", "function": {"name": "bash", "arguments": "{}"}}


def _answer(call_id, content="ok", **extra):
    return {"role": "tool", "tool_call_id": call_id, "content": content, **extra}


def _turn(*ids):
    return {"role": "assistant", "content": "", "tool_calls": [_call(i) for i in ids]}


def _result_ids(message):
    return [b["tool_use_id"] for b in message["content"] if b["type"] == "tool_result"]


def test_parallel_results_share_the_next_user_message():
    out = convert_messages([_turn("a", "b"), _answer("a"), _answer("b")], "anthropic")
    assert [m["role"] for m in out] == ["assistant", "user"]
    assert _result_ids(out[1]) == ["a", "b"]


def test_a_screenshot_between_two_results_moves_behind_them():
    shot = build_image_message("screen", "AAAA")
    out = convert_messages([_turn("a", "b"), _answer("a"), shot, _answer("b")], "anthropic")
    assert _result_ids(out[1]) == ["a", "b"]
    assert [b["type"] for b in out[2]["content"]] == ["text", "image"]


def test_each_turn_keeps_its_own_results():
    messages = [_turn("a"), _answer("a"), _turn("b", "c"), _answer("b"), _answer("c")]
    before = copy.deepcopy(messages)
    out = convert_messages(messages, "anthropic")
    used = [[b["id"] for b in m["content"]] for m in out if m["role"] == "assistant"]
    assert used == [["a"], ["b", "c"]]
    assert [_result_ids(m) for m in out if m["role"] == "user"] == used
    assert messages == before


def test_an_image_inside_a_result():
    content = build_image_message("", "AAAA")["content"]
    out = convert_messages([_turn("a"), _answer("a", content)], "anthropic")
    (image,) = out[1]["content"][0]["content"]
    assert image["source"] == {"type": "base64", "media_type": "image/png", "data": "AAAA"}


def test_a_failed_call_is_flagged_for_anthropic_only():
    messages = [_turn("a", "b"), _answer("a", "Error: x", is_error=True), _answer("b")]
    out = convert_messages(messages, "anthropic")
    assert [b.get("is_error") for b in out[1]["content"]] == [True, None]
    assert all("is_error" not in m for m in convert_messages(messages, "openai"))
