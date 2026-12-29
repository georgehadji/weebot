"""Video generation tool for weebot agents.

Generates short video clips via OpenRouter video models (the cascades are in
``weebot/config/model_refs.py``) and direct xAI API.

OpenRouter renders video as a job: ``POST /videos`` returns a polling URL, and the
finished clip is downloaded from the URL the job then reports. The clip is saved as
an MP4 file.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import urljoin, urlsplit

from weebot.domain.models.output_trust import OutputTrust

from pydantic import BaseModel, Field

from weebot.core.media_spend import record_media_call
from weebot.tools.base import BaseTool, ToolResult
from weebot.config.api_endpoints import OPENROUTER_API_BASE, XAI_API_BASE

logger = logging.getLogger(__name__)


class VideoGenParams(BaseModel):
    """Parameters for video generation."""

    prompt: str = Field(default="", description="Text description of the video to generate")
    model: str = Field(
        default="",
        description="OpenRouter video model ID. Leave empty to auto-select from cascade based on use_case.",
    )
    use_case: str = Field(
        default="general",
        description="Use case for auto model selection: short, cinematic, product, brand, general",
    )
    output_path: str = Field(
        default="", description="File path to write the MP4 to (e.g. 'Output/videos/demo.mp4')"
    )


# ── Download safety limits ────────────────────────────────────────────
_MAX_VIDEO_BYTES: int = 512 * 1024 * 1024  # 512 MiB — generous for AI clips
_DOWNLOAD_CHUNK_SIZE: int = 64 * 1024  # 64 KiB per chunk
# ── OpenRouter video jobs ─────────────────────────────────────────────
_POLL_EVERY_S: float = 10
_JOB_WAIT_S: float = 600
# A job started later than this could outlive the tool's own time limit and be paid for nothing.
_LAST_JOB_START_S: float = 120
_JOB_FAILED: frozenset[str] = frozenset({"failed", "cancelled", "expired"})
# What output_path may name (R14): a media file inside the project, never .env or source.
_VIDEO_SUFFIXES: frozenset[str] = frozenset({".mp4", ".webm", ".mov", ".gif", ".mkv"})


class VideoGenTool(BaseTool):
    """Generate short video clips using OpenRouter video models.

    Usage:
        video_gen(prompt="A cat walking on a beach at sunset", output_path="Output/videos/cat.mp4")

    The tool:
    1. Selects a model (explicit or from cascade by use_case)
    2. Submits a video job and waits for it to finish
    3. Downloads the generated video from the returned URL
    4. Saves it as MP4 to the specified output path
    """

    output_trust: ClassVar[OutputTrust] = OutputTrust.LOCAL

    # _LAST_JOB_START_S + _JOB_WAIT_S + the 180 s download limit.
    default_timeout_seconds: int = 900
    name: str = "video_gen"
    description: str = (
        "Generate short video clips from text descriptions using AI video models. "
        "Parameters: prompt (required), output_path (required), model (optional override), "
        "use_case (auto-select cascade: short/cinematic/product/brand/general). "
        "Saves output as MP4 file and returns the file path."
    )
    parameters: dict = {
        "type": "object",
        "properties": {
            "prompt": {
                "type": "string",
                "description": "Text description of the video to generate",
            },
            "model": {
                "type": "string",
                "description": "OpenRouter video model ID. If omitted, auto-selects from the video cascade based on use_case.",
            },
            "use_case": {
                "type": "string",
                "enum": ["short", "cinematic", "product", "brand", "general"],
                "description": "Use case for auto model selection: it picks the model cascade.",
            },
            "output_path": {
                "type": "string",
                "description": "File path for the output MP4 file (required). E.g. 'Output/videos/demo.mp4'",
            },
        },
        "required": ["prompt", "output_path"],
    }

    # ── Direct xAI video generation ──────────────────────────────────

    async def _execute_xai_direct(
        self, model: str, prompt: str, output_path: str, xai_key: str
    ) -> ToolResult | str | None:
        """Call xAI's video generation endpoint directly.

        Uses the xAI chat completions API with the given *model* ID
        (the *model* parameter is the full OpenRouter ID like
        ``x-ai/grok-imagine-video`` — the ``x-ai/`` prefix is stripped
        before sending).

        Returns:
            ToolResult on success; a reason string when a paid 200 gave nothing usable
            (the caller stops: the next model would be bought again); None on an unpaid
            failure (caller should fall back).
        """
        import aiohttp

        paid = False
        xai_model = model.split("/", 1)[-1]  # "x-ai/grok-imagine-video" → "grok-imagine-video"

        headers = {"Authorization": f"Bearer {xai_key}", "Content-Type": "application/json"}
        payload: dict = {"model": xai_model, "messages": [{"role": "user", "content": prompt}]}

        try:
            async with (
                aiohttp.ClientSession() as session,
                session.post(
                    f"{XAI_API_BASE}/chat/completions",
                    headers=headers,
                    json=payload,
                    timeout=aiohttp.ClientTimeout(total=180),
                ) as resp,
            ):
                if resp.status != 200:
                    error_text = await resp.text()
                    logger.debug(
                        "xAI video gen failed: HTTP %s — %s", resp.status, error_text[:150]
                    )
                    return None

                paid = True
                await record_media_call(model, "video")
                result = await resp.json()
                video_url = self._extract_video_url(result)
                if not video_url:
                    return f"{model}: no video URL in response (billed; not retrying)"

                downloaded = await self._download_video(video_url, output_path, model, prompt)
                return downloaded or f"{model}: download failed (billed; not retrying)"

        except TimeoutError:
            return None
        except Exception:
            logger.info("xAI direct video gen failed", exc_info=True)
            return f"{model}: failed after a paid answer (billed; not retrying)" if paid else None

    # ── OpenRouter video generation ──────────────────────────────────

    @staticmethod
    def _extract_video_url(result: dict) -> str:
        """Extract video URL from an xAI chat-completions video response."""
        choices = result.get("choices", [{}])
        if not choices:
            return ""
        message = choices[0].get("message", {})

        # Try images array
        images = message.get("images", [])
        if images:
            img = images[0]
            if isinstance(img, dict):
                return img.get("image_url", {}).get("url", "")
            return str(img)

        # Try content blocks
        content = message.get("content", "")
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict):
                    if part.get("type") == "image_url":
                        return part.get("image_url", {}).get("url", "")
                    if part.get("type") == "video_url":
                        return part.get("video_url", {}).get("url", "")
                    if part.get("url"):
                        return part["url"]
                    if part.get("data"):
                        return part["data"]

        # Fallback: check the full response for a video_url or url field
        video_url = result.get("video_url", "") or result.get("url", "")
        if video_url:
            return video_url

        # Last resort: check content string for a URL
        if isinstance(content, str):
            url_match = re.search(r"https?://[^\s\"']+\.(mp4|webm|mov|avi)", content)
            if url_match:
                logger.warning("Video URL extracted via regex fallback: %s", url_match.group(0))
                return url_match.group(0)

        return ""

    @staticmethod
    def _sanitize_output_path(output_path: str) -> Path:
        """The absolute path *output_path* may be written to (``write_target``, R14).

        Raises:
            ValueError: outside the project, a protected file, or not a video type.
        """
        from weebot.core.output_path import write_target

        return Path(write_target(output_path, suffixes=_VIDEO_SUFFIXES))

    async def _download_video(
        self,
        video_url: str,
        output_path: str,
        model: str,
        prompt: str,
        headers: dict[str, str] | None = None,
    ) -> ToolResult | None:
        """Download a video from a URL and save it to disk.

        Guards:
        - Rejects non-``https://`` URLs.
        - Streams in 64 KiB chunks with a 512 MiB cap to avoid OOM.
        """
        import aiohttp

        if not video_url.startswith("https://"):
            return None

        path = self._sanitize_output_path(output_path)
        path.parent.mkdir(parents=True, exist_ok=True)

        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    video_url, headers=headers, timeout=aiohttp.ClientTimeout(total=180)
                ) as resp:
                    if resp.status != 200:
                        return None
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in resp.content.iter_chunked(_DOWNLOAD_CHUNK_SIZE):
                        total += len(chunk)
                        if total > _MAX_VIDEO_BYTES:
                            logger.warning(
                                "Video download exceeded %d bytes from %s — aborting",
                                _MAX_VIDEO_BYTES,
                                video_url[:80],
                            )
                            return None
                        chunks.append(chunk)
                    path.write_bytes(b"".join(chunks))
        except Exception:
            logger.warning("Video download failed from %s", video_url[:80])
            return None

        size = path.stat().st_size
        return ToolResult(
            output=f"Generated video via {model}: {path} ({size} bytes)",
            data={
                "path": str(path.resolve()),
                "model": model,
                "kind": "video",
                "size_bytes": size,
                "format": path.suffix.lstrip("."),
                "prompt": prompt,
            },
        )

    @staticmethod
    def _is_openrouter_url(url: str) -> bool:
        """True for https on openrouter.ai or a regional host: the only places the key may go."""
        parts = urlsplit(url)
        host = parts.hostname or ""
        return parts.scheme == "https" and (
            host == "openrouter.ai" or host.endswith(".openrouter.ai")
        )

    @staticmethod
    async def _wait_for_job(session: Any, polling_url: str, headers: dict[str, str]) -> dict:
        """The job's last known state: a terminal one, or whatever it was when the wait ran out.

        A failed poll says nothing about the job, so it is only tried again.
        """
        import aiohttp

        job: dict = {}
        deadline = time.monotonic() + _JOB_WAIT_S
        while time.monotonic() < deadline:
            await asyncio.sleep(_POLL_EVERY_S)
            try:
                async with session.get(
                    polling_url,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=30),
                    allow_redirects=False,
                ) as resp:
                    if resp.status != 200:
                        logger.info("video job poll: HTTP %s", resp.status)
                        continue
                    job = await resp.json()
            except (aiohttp.ClientError, TimeoutError, ValueError):
                logger.info("video job poll failed", exc_info=True)
                continue
            if job.get("status") == "completed" or job.get("status") in _JOB_FAILED:
                break
        return job

    async def _run_openrouter_job(
        self, model: str, prompt: str, output_path: str, headers: dict[str, str]
    ) -> ToolResult | tuple[str, bool]:
        """One clip from one model.

        Returns:
            ToolResult on success; else the reason, and whether the clip may have been billed.
        """
        import aiohttp

        submitted = False
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    f"{OPENROUTER_API_BASE}/videos",
                    headers=headers,
                    json={"model": model, "prompt": prompt},
                    timeout=aiohttp.ClientTimeout(total=60),
                ) as resp:
                    if resp.status not in (200, 202):
                        return f"{model}: HTTP {resp.status} — {(await resp.text())[:150]}", False
                    submitted = True
                    job = await resp.json()

                # From here the clip counts as bought, unless the job reports a free failure.
                job_id = job.get("id", "?")
                paid = True
                try:
                    polling_url = urljoin(OPENROUTER_API_BASE, job.get("polling_url") or "")
                    if not job.get("polling_url") or not self._is_openrouter_url(polling_url):
                        return f"{model}: job {job_id} has no usable polling URL (billed)", True
                    job = await self._wait_for_job(session, polling_url, headers)
                    if job.get("status") in _JOB_FAILED:
                        # Usually free; a moderation block can be charged, with its cost given.
                        paid = bool((job.get("usage") or {}).get("cost"))
                        return f"{model}: job failed — {str(job.get('error'))[:150]}", paid
                finally:
                    if paid:
                        await record_media_call(model, "video")

            if job.get("status") != "completed":
                return f"{model}: job {job_id} still rendering after {_JOB_WAIT_S:.0f}s", True
            video_url = (job.get("unsigned_urls") or [""])[0]
            if not video_url:
                return f"{model}: no video URL in response (billed; not retrying)", True
            downloaded = await self._download_video(
                video_url,
                output_path,
                model,
                prompt,
                headers=headers if self._is_openrouter_url(video_url) else None,
            )
            return downloaded or (f"{model}: download failed (billed; not retrying)", True)
        except TimeoutError:
            # The job may have been accepted although the answer never came.
            return f"{model}: submit timed out (60s; may be billed, not retrying)", True
        except Exception as exc:
            logger.info("OpenRouter video job failed", exc_info=True)
            return f"{model}: {exc}", submitted

    async def _execute_openrouter(self, params: VideoGenParams) -> ToolResult:
        """Call video models via OpenRouter with cascade fallback.

        Resolution order:
        1. xAI direct (if model is x-ai/* and XAI_API_KEY is set)
        2. Explicit model via OpenRouter (if provided)
        3. Cascade based on use_case
        4. Generic fallback message
        """
        api_key = os.getenv("OPENROUTER_API_KEY", "")
        xai_key = os.getenv("XAI_API_KEY", "")
        prompt = params.prompt
        output_path = params.output_path

        if not output_path:
            output_path = f"Output/videos/video_{uuid.uuid4().hex[:8]}.mp4"

        # ── Determine model list ──────────────────────────────────
        models_to_try: list[str]
        if params.model:
            models_to_try = [params.model]
        else:
            from weebot.config.model_refs import VIDEO_CASCADE

            use_case = params.use_case or "general"
            cascade = VIDEO_CASCADE.get(use_case, VIDEO_CASCADE["general"])
            models_to_try = list(cascade)

        if not api_key and not xai_key:
            return ToolResult.error_result(
                "Video generation requires OPENROUTER_API_KEY or XAI_API_KEY. "
                "Set one of these in your .env file."
            )

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://github.com/weebot",
            "X-Title": "weebot",
        }

        last_error = None
        started = time.monotonic()

        for model in models_to_try:
            # ── Try xAI direct for x-ai/* models ───────────────────
            if model.startswith("x-ai/") and xai_key:
                xai_result = await self._execute_xai_direct(
                    model=model, prompt=prompt, output_path=output_path, xai_key=xai_key
                )
                if isinstance(xai_result, str):  # paid, nothing usable: buy nothing more
                    last_error = xai_result
                    break
                if xai_result is not None:
                    return xai_result

            if not api_key:
                last_error = f"{model}: no OPENROUTER_API_KEY"
                continue

            if time.monotonic() - started > _LAST_JOB_START_S:
                last_error = f"{last_error}; no time left for {model}"
                break

            outcome = await self._run_openrouter_job(model, prompt, output_path, headers)
            if isinstance(outcome, ToolResult):
                return outcome
            last_error, billed = outcome
            if billed:  # buy nothing more
                break

        # All models failed
        fallback_msg = f"Video generation failed. All {len(models_to_try)} model(s) tried"
        if last_error:
            fallback_msg += f". Last error: {last_error}"
        return ToolResult.error_result(fallback_msg)

    async def health_check(self) -> bool:
        """VideoGenTool needs at least one API key to function."""
        return bool(os.getenv("OPENROUTER_API_KEY") or os.getenv("XAI_API_KEY"))

    async def execute(self, **kwargs: Any) -> ToolResult:
        params = VideoGenParams(**{k: v for k, v in kwargs.items() if v is not None})

        if not params.prompt:
            return ToolResult.error_result("prompt is required for video generation")
        if not params.output_path:
            return ToolResult.error_result("output_path is required")

        try:
            params.output_path = str(self._sanitize_output_path(params.output_path))
        except ValueError as exc:
            return ToolResult.error_result(str(exc))

        return await self._execute_openrouter(params)
