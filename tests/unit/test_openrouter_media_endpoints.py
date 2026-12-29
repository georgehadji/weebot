"""OpenRouter serves images on POST /images and videos as jobs on POST /videos.

Both tools used to post to /chat/completions, which answers for almost none of the routed
media models. Every request here goes to a fake session; nothing leaves the process.
"""

from __future__ import annotations

import base64

import aiohttp
import pytest

import weebot.config.model_refs as refs
from weebot.core import media_spend
from weebot.tools import video_gen_tool
from weebot.tools.image_gen_tool import ImageGenParams, ImageGenTool
from weebot.tools.video_gen_tool import VideoGenParams, VideoGenTool

_API = "https://openrouter.ai/api/v1"


class _Content:
    def __init__(self, data: bytes) -> None:
        self._data = data

    async def iter_chunked(self, _size):
        yield self._data


class _Resp:
    def __init__(self, status: int, body=None) -> None:
        self.status = status
        self._body = body
        self.content = _Content(body if isinstance(body, bytes) else b"")

    async def json(self):
        return self._body

    async def text(self):
        return str(self._body)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_a):
        return False


class _Http:
    """Answers each URL from *routes*; a list is consumed one answer per request."""

    def __init__(self, routes: dict) -> None:
        self.routes = routes
        self.calls: list[tuple[str, str, dict]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_a):
        return False

    def _answer(self, method, url, kwargs):
        self.calls.append((method, url, kwargs))
        route = self.routes[url]
        return _Resp(*(route.pop(0) if isinstance(route, list) else route))

    def post(self, url, **kwargs):
        return self._answer("POST", url, kwargs)

    def get(self, url, **kwargs):
        return self._answer("GET", url, kwargs)

    def urls(self, method: str) -> list[str]:
        return [url for m, url, _ in self.calls if m == method]


@pytest.fixture
def http(monkeypatch):
    def install(routes: dict) -> _Http:
        fake = _Http(routes)
        monkeypatch.setattr(aiohttp, "ClientSession", lambda *_a, **_k: fake)
        return fake

    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key-openrouter")  # never sent anywhere
    monkeypatch.delenv("XAI_API_KEY", raising=False)
    monkeypatch.setattr(video_gen_tool, "_POLL_EVERY_S", 0)
    monkeypatch.setitem(refs.VIDEO_CASCADE, "general", ["first/video", "second/video"])
    monkeypatch.setattr(VideoGenTool, "_sanitize_output_path", staticmethod(_as_path))
    return install


def _as_path(path):
    from pathlib import Path

    return Path(path)


@pytest.fixture
def spend():
    seen: list[str] = []

    async def sink(event):
        seen.append(event.model)

    media_spend.set_media_spend_sink(sink)
    yield seen
    media_spend.set_media_spend_sink(None)


def _job(status: str, **extra) -> tuple[int, dict]:
    return 200, {"id": "j1", "status": status, **extra}


_SUBMITTED = (202, {"id": "j1", "status": "pending", "polling_url": f"{_API}/videos/j1"})


# ── images ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("media_type", "asked", "saved"),
    [
        ("image/png", "a.png", "a.png"),
        ("image/jpeg", "a.png", "a.png"),  # viewers read either; the caller's name stands
        ("image/svg+xml", "a.png", "a.svg"),
        ("image/png", "a.svg", "a.png"),
        (None, "a.png", "a.png"),
    ],
)
async def test_an_image_is_bought_from_the_images_endpoint(
    http, spend, tmp_path, media_type, asked, saved
):
    image = {"b64_json": base64.b64encode(b"pixels").decode()}
    if media_type:
        image["media_type"] = media_type
    fake = http({f"{_API}/images": (200, {"data": [image]})})
    params = ImageGenParams(prompt="a cat", model="x/image", output_path=str(tmp_path / asked))

    result = await ImageGenTool()._execute_openrouter(params)

    assert fake.calls[0][2]["json"] == {"model": "x/image", "prompt": "a cat"}
    assert (tmp_path / saved).read_bytes() == b"pixels"
    assert result.data["path"].endswith(saved)
    assert spend == ["x/image"]


async def test_an_undecodable_paid_image_is_not_bought_again(http, spend, tmp_path, monkeypatch):
    monkeypatch.setitem(refs.IMAGE_CASCADE, "general", ["first/image", "second/image"])
    fake = http({f"{_API}/images": (200, {"data": [{"b64_json": "x"}]})})
    params = ImageGenParams(prompt="a cat", output_path=str(tmp_path / "a.png"))
    await ImageGenTool()._execute_openrouter(params)
    assert len(fake.calls) == 1
    assert spend == ["first/image"]


# ── videos ──────────────────────────────────────────────────────────────────


async def _video(tmp_path):
    params = VideoGenParams(prompt="a cat", output_path=str(tmp_path / "a.mp4"))
    return await VideoGenTool()._execute_openrouter(params)


async def test_a_video_job_is_submitted_polled_and_downloaded(http, spend, tmp_path):
    content = f"{_API}/videos/j1/content?index=0"
    fake = http(
        {
            f"{_API}/videos": _SUBMITTED,
            f"{_API}/videos/j1": [
                _job("in_progress"),
                (503, "busy"),  # says nothing about the job
                _job("completed", unsigned_urls=[content]),
            ],
            content: (200, b"clip"),
        }
    )
    result = await _video(tmp_path)
    assert (tmp_path / "a.mp4").read_bytes() == b"clip"
    assert not result.is_error
    assert fake.calls[0][2]["json"] == {"model": "first/video", "prompt": "a cat"}
    assert fake.calls[-1][2]["headers"]["Authorization"] == "Bearer test-key-openrouter"
    assert spend == ["first/video"]


@pytest.mark.parametrize(
    "url", ["https://cdn.example/a.mp4", "https://openrouter.ai.example/a.mp4"]
)
async def test_the_key_is_not_sent_to_another_host(http, tmp_path, url):
    fake = http(
        {
            f"{_API}/videos": _SUBMITTED,
            f"{_API}/videos/j1": _job("completed", unsigned_urls=[url]),
            url: (200, b"clip"),
        }
    )
    await _video(tmp_path)
    assert fake.calls[-1][1] == url
    assert fake.calls[-1][2]["headers"] is None


async def test_a_foreign_polling_url_is_not_followed(http, spend, tmp_path):
    fake = http(
        {f"{_API}/videos": (202, {"id": "j1", "polling_url": "https://evil.example/j1"})}
    )
    assert (await _video(tmp_path)).is_error
    assert len(fake.calls) == 1
    assert spend == ["first/video"]


async def test_a_failed_job_is_free_and_the_next_model_is_tried(http, spend, tmp_path):
    content = f"{_API}/videos/j1/content?index=0"
    http(
        {
            f"{_API}/videos": _SUBMITTED,
            f"{_API}/videos/j1": [
                _job("failed", error="blocked"),
                _job("completed", unsigned_urls=[content]),
            ],
            content: (200, b"clip"),
        }
    )
    assert not (await _video(tmp_path)).is_error
    assert spend == ["second/video"]


async def test_a_charged_failure_stops_the_cascade(http, spend, tmp_path):
    fake = http(
        {
            f"{_API}/videos": _SUBMITTED,
            f"{_API}/videos/j1": _job("failed", error="blocked", usage={"cost": 0.4}),
        }
    )
    assert (await _video(tmp_path)).is_error
    assert len(fake.urls("POST")) == 1
    assert spend == ["first/video"]


async def test_a_job_that_outlives_the_wait_is_not_bought_again(
    http, spend, tmp_path, monkeypatch
):
    monkeypatch.setattr(video_gen_tool, "_JOB_WAIT_S", 0.05)
    fake = http(
        {f"{_API}/videos": _SUBMITTED, f"{_API}/videos/j1": _job("in_progress")}
    )
    result = await _video(tmp_path)
    assert "j1 still rendering" in result.error
    assert len(fake.urls("POST")) == 1
    assert spend == ["first/video"]


async def test_no_job_starts_that_could_outlive_the_tool(http, spend, tmp_path, monkeypatch):
    monkeypatch.setattr(video_gen_tool, "_LAST_JOB_START_S", -1)
    fake = http({})
    assert (await _video(tmp_path)).is_error
    assert fake.calls == [] and spend == []


def test_the_tool_limit_covers_a_whole_job():
    needed = video_gen_tool._LAST_JOB_START_S + video_gen_tool._JOB_WAIT_S + 180
    assert VideoGenTool().default_timeout_seconds >= needed
