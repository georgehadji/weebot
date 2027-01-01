"""Provider-neutral multimodal message helpers.

The executor builds provider-neutral messages whose ``content`` is a list of
blocks instead of a plain string:

    {"type": "text",  "text": "..."}
    {"type": "image", "data": "<base64>", "media_type": "image/png"}

Each LLM adapter calls :func:`convert_messages` to map those blocks to its
provider's wire format. For Anthropic it also maps tool calls and their results.
Other messages whose ``content`` is a plain string pass through untouched.
"""

from __future__ import annotations

import json
import re
from typing import Any, Literal

Provider = Literal["anthropic", "openai"]

DEFAULT_MEDIA_TYPE = "image/png"

# Substrings identifying vision-capable model families. A false negative only
# skips screenshot injection (safe); a false positive would send an image to a
# model that may reject it, so keep this list conservative.
_VISION_MODEL_MARKERS = (
    "claude-3",
    "claude-opus",
    "claude-sonnet",
    "claude-haiku",
    "claude-fable",
    "gpt-4o",
    "gpt-4.1",
    "gpt-4-vision",
    "gpt-5",
    "gemini",
    "llava",
    "pixtral",
    "qwen2-vl",
    "qwen2.5-vl",
)

# Short model-family names that require segment-level matching (not bare substring)
# to avoid false positives on model IDs that happen to contain these characters.
_VISION_SEGMENT_MARKERS: frozenset = frozenset({"o1", "o3"})
_SEGMENT_SPLIT = re.compile(r"[-/]")


def model_supports_vision(model: str) -> bool:
    """Best-effort check whether *model* accepts image input.

    Conservative substring match over known vision-capable families. Unknown
    or text-only models return False, so screenshot injection is skipped safely.
    """
    m = (model or "").lower()
    if any(marker in m for marker in _VISION_MODEL_MARKERS):
        return True
    # "o1" and "o3" are too short for bare substring matching; split on
    # path/dash separators and check for an exact segment match instead.
    return bool(_VISION_SEGMENT_MARKERS & set(_SEGMENT_SPLIT.split(m)))


def build_image_message(
    text: str, base64_image: str, media_type: str = DEFAULT_MEDIA_TYPE, role: str = "user"
) -> dict[str, Any]:
    """Build a provider-neutral multimodal message carrying one screenshot.

    Args:
        text: Optional caption shown before the image (omitted if empty).
        base64_image: Base64-encoded image payload (no data-URL prefix).
        media_type: MIME type, e.g. ``image/png``.
        role: Message role (default ``user``).

    Returns:
        A neutral message dict; convert it per-provider via :func:`convert_messages`.
    """
    content: list[dict[str, Any]] = []
    if text:
        content.append({"type": "text", "text": text})
    content.append({"type": "image", "data": base64_image, "media_type": media_type})
    return {"role": role, "content": content}


def convert_messages(messages: list[dict[str, Any]], target: Provider) -> list[dict[str, Any]]:
    """Return a new message list with content blocks and tool turns in *target* format.

    The input list and its dicts are never mutated.
    """
    out: list[dict[str, Any]] = []
    for msg in messages:
        if target == "openai" and "is_error" in msg:
            msg = {k: v for k, v in msg.items() if k != "is_error"}  # not in OpenAI's format
        content = msg.get("content")
        if not isinstance(content, list):
            out.append(msg)
            continue
        out.append({**msg, "content": _convert_blocks(content, target)})
    return _anthropic_tool_turns(out) if target == "anthropic" else out


def as_blocks(content: Any) -> list[dict[str, Any]]:
    """Message content as a list of blocks the caller may change."""
    if isinstance(content, list):
        return [
            dict(b) if isinstance(b, dict) else {"type": "text", "text": str(b)} for b in content
        ]
    return [{"type": "text", "text": str(content or "")}]


def _tool_input(arguments: Any) -> dict[str, Any]:
    try:
        parsed = json.loads(arguments or "{}") if isinstance(arguments, str) else arguments
    except ValueError:
        parsed = None  # the call was already answered with an error; the API needs an object
    return parsed if isinstance(parsed, dict) else {}


def _anthropic_tool_turns(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """OpenAI tool calls and ``role: tool`` answers as ``tool_use`` and ``tool_result`` blocks.

    Anthropic wants every result of one assistant turn in the user message right after it. A
    screenshot sent between two parallel results therefore moves behind them.
    """
    out: list[dict[str, Any]] = []
    results: list[dict[str, Any]] | None = None
    for msg in messages:
        kept = {k: v for k, v in msg.items() if k in ("role", "content", "cache_control")}
        if msg.get("role") == "tool":
            result = {
                "type": "tool_result",
                "tool_use_id": msg.get("tool_call_id", ""),
                "content": msg.get("content") or "",
                **{k: msg[k] for k in ("is_error", "cache_control") if msg.get(k)},
            }
            if results is None:
                results = []
                out.append({"role": "user", "content": results})
            results.append(result)
            continue
        if msg.get("role") == "assistant":
            results = None
        if msg.get("tool_calls"):
            blocks = as_blocks(msg["content"]) if msg.get("content") else []
            for call in msg["tool_calls"]:
                func = call["function"]
                use = {"type": "tool_use", "id": call["id"], "name": func["name"]}
                blocks.append({**use, "input": _tool_input(func.get("arguments"))})
            kept["content"] = blocks
        out.append(kept)
    return out


def _convert_blocks(blocks: list[Any], target: Provider) -> list[dict[str, Any]]:
    """Map a list of neutral content blocks to provider format (total — never raises)."""
    converted: list[dict[str, Any]] = []
    for block in blocks:
        if not isinstance(block, dict):
            converted.append({"type": "text", "text": str(block)})
            continue
        btype = block.get("type")
        if btype == "text":
            converted.append({"type": "text", "text": block.get("text", "")})
        elif btype == "image":
            converted.append(_image_block(block, target))
        elif btype == "image_url":
            # Already OpenAI-native (osworld's agent sends these). Turning it
            # into "[unsupported content block]" text hid every screenshot.
            url = (block.get("image_url") or {}).get("url", "")
            m = re.match(r"data:([^;]+);base64,(.*)", url, re.S)
            if target == "anthropic" and m:
                converted.append(
                    {
                        "type": "image",
                        "source": {"type": "base64", "media_type": m.group(1), "data": m.group(2)},
                    }
                )
            elif target == "anthropic":
                converted.append({"type": "image", "source": {"type": "url", "url": url}})
            else:
                converted.append(block)
        elif btype in ("input_audio", "video_url", "file") and target == "openai":
            converted.append(block)  # OpenAI-native already
        elif btype == "pdf":
            data = block.get("data", "")
            url = block.get("url", "")
            filename = block.get("filename", "document.pdf")
            if target == "anthropic":
                converted.append(
                    {
                        "type": "document",
                        "source": {"type": "base64", "media_type": "application/pdf", "data": data},
                    }
                )
            else:
                file_data = f"data:application/pdf;base64,{data}" if data else url
                converted.append(
                    {"type": "file", "file": {"filename": filename, "file_data": file_data}}
                )
        elif btype == "audio":
            data = block.get("data", "")
            fmt = block.get("format", "wav")
            if target == "openai":
                converted.append(
                    {"type": "input_audio", "input_audio": {"data": data, "format": fmt}}
                )
            else:
                converted.append(
                    {"type": "text", "text": f"[unsupported audio content block on {target}]"}
                )
        elif btype == "video":
            data = block.get("data", "")
            url = block.get("url", "")
            media_type = block.get("media_type", "video/mp4")
            if target == "openai":
                video_url = f"data:{media_type};base64,{data}" if data else url
                converted.append({"type": "video_url", "video_url": {"url": video_url}})
            else:
                converted.append(
                    {"type": "text", "text": f"[unsupported video content block on {target}]"}
                )
        else:
            # Unknown block type — degrade to text rather than send an invalid
            # payload that the provider would reject.
            converted.append({"type": "text", "text": f"[unsupported content block: {btype}]"})
    return converted


def _image_block(block: dict[str, Any], target: Provider) -> dict[str, Any]:
    """Map a neutral image block to the provider's image content shape."""
    data = block.get("data", "")
    media_type = block.get("media_type", DEFAULT_MEDIA_TYPE)
    if target == "anthropic":
        return {
            "type": "image",
            "source": {"type": "base64", "media_type": media_type, "data": data},
        }
    # OpenAI-compatible: inline data URL.
    return {"type": "image_url", "image_url": {"url": f"data:{media_type};base64,{data}"}}
