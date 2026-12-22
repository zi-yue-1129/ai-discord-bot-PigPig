"""Scraping stays off the event loop, typing is sent, and image generation uses the configured model."""

import asyncio
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest

from cogs import gen_img, internet_search
from llm.utils.safe_typing import SafeTyping


@pytest.mark.asyncio
async def test_scraping_leaves_the_event_loop_free_and_limits_browsers(monkeypatch: pytest.MonkeyPatch) -> None:
    lock = threading.Lock()
    running: list = []
    peak = [0]

    def fetch(query: str) -> str:
        with lock:
            running.append(query)
            peak[0] = max(peak[0], len(running))
        time.sleep(0.2)
        with lock:
            running.remove(query)
        return query

    cog = internet_search.InternetSearchCog.__new__(internet_search.InternetSearchCog)
    cog._fetch_google_page = fetch
    monkeypatch.setattr(cog, "_parse_google_html", lambda html: html)
    ticks = 0

    async def tick() -> None:
        nonlocal ticks
        while True:
            await asyncio.sleep(0.02)
            ticks += 1

    ticker = asyncio.create_task(tick())
    results = await asyncio.gather(*(cog._legacy_google_search(None, str(i)) for i in range(5)))
    ticker.cancel()

    assert results == ["0", "1", "2", "3", "4"]
    assert peak[0] == internet_search.SCRAPE_MAX_BROWSERS
    assert ticks >= 10


@pytest.mark.asyncio
async def test_typing_is_sent_to_the_channel() -> None:
    sent = []

    async def typing() -> None:
        sent.append(True)

    async with SafeTyping(SimpleNamespace(id=987654321, typing=typing)):
        pass
    SafeTyping._tasks.pop(987654321).cancel()

    assert sent == [True]


class _QuotaError(Exception):
    code = 429


def _image_cog(models: Any) -> gen_img.ImageGenerationCog:
    cog = gen_img.ImageGenerationCog.__new__(gen_img.ImageGenerationCog)
    cog.client = SimpleNamespace(models=models)
    cog.conversation_history = {}
    cog.logger = gen_img.get_logger(server_id="Bot", source="test")
    cog.lang_manager = SimpleNamespace(translate=lambda guild_id, *keys, **kwargs: keys[-1])
    return cog


@pytest.fixture(autouse=True)
def _quiet_reports(monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_report(error: Exception, details: str = "") -> None:
        return None

    monkeypatch.setattr(gen_img.func, "report_error", no_report)


@pytest.mark.asyncio
async def test_no_image_quota_is_said_plainly(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = []

    def generate_content(**kwargs: Any) -> Any:
        asked.append(kwargs["model"])
        raise _QuotaError("RESOURCE_EXHAUSTED")

    monkeypatch.setattr(gen_img.llm_config, "image_model", "some-image-model")
    cog = _image_cog(SimpleNamespace(generate_content=generate_content))

    result = await cog._generate_image_logic("a cat", "1", 2)

    assert result == {"error": "quota_exhausted"}
    assert asked == ["some-image-model"]


@pytest.mark.asyncio
async def test_an_empty_image_model_turns_generation_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gen_img.llm_config, "image_model", "")
    cog = _image_cog(SimpleNamespace())

    assert await cog._generate_image_logic("a cat", "1", 2) == {"error": "all_methods_failed"}
