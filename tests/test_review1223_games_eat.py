"""Restaurants: failed page reads, paging and long reviews (review 2026-12-23)."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from typing import Any, List

import pytest
from selenium.common.exceptions import TimeoutException


def _crawler() -> Any:
    from cogs.eat.providers.googlemap_crawler import GoogleMapCrawler

    crawler = GoogleMapCrawler.__new__(GoogleMapCrawler)
    crawler._lock = threading.Lock()

    def get(url: str) -> None:
        raise TimeoutException("slow")

    crawler.webdriver = SimpleNamespace(get=get)
    return crawler


@pytest.mark.asyncio
async def test_a_failed_page_read_returns_nothing_to_merge(monkeypatch: pytest.MonkeyPatch) -> None:
    import cogs.eat.providers.googlemap_crawler as module

    crawler = _crawler()
    assert await crawler.async_fetch_detail("https://maps/x") == {}
    monkeypatch.setattr(module, "LOCK_ACQUIRE_TIMEOUT_SECONDS", 0.01)
    with crawler._lock:
        assert crawler.fetch_detail("https://maps/x") == {}
    monkeypatch.setattr(module, "ASYNC_CALL_TIMEOUT_SECONDS", 0.01)
    crawler.fetch_detail = lambda url, lang: time.sleep(0.1)
    assert await crawler.async_fetch_detail("https://maps/x") == {}


@pytest.mark.asyncio
async def test_quick_presses_never_leave_the_list() -> None:
    from cogs.eat.views import EatBrowseView

    places = [{"name": f"店{number}", "is_detailed": True} for number in range(3)]
    view = EatBrowseView(places, "k", None, "42", None, initial_index=1)
    titles: List[str] = []

    async def edit_message(embed: Any, view: Any) -> None:
        titles.append(embed.title)

    interaction = SimpleNamespace(response=SimpleNamespace(edit_message=edit_message))
    await view.prev_button.callback(interaction)
    await view.prev_button.callback(interaction)
    assert view.current_index == 0
    for _ in range(4):
        await view.next_button.callback(interaction)
    assert view.current_index == 2 and titles[-1].endswith("3 / 3")


@pytest.mark.asyncio
async def test_regenerate_updates_the_restaurant_it_requested() -> None:
    """A navigation click during a detail fetch cannot overwrite another result."""
    import asyncio

    from cogs.eat.views import EatBrowseView

    started = asyncio.Event()
    release = asyncio.Event()
    places = [
        {"name": "first", "is_detailed": True},
        {"name": "second", "maps_url": "https://maps/second", "is_detailed": True},
        {"name": "third", "is_detailed": True},
    ]

    async def fetch(url: str) -> dict:
        assert url == "https://maps/second"
        started.set()
        await asyncio.wait_for(release.wait(), timeout=5)
        return {"name": "second detailed", "rating": 4.5}

    async def edit(**kwargs: Any) -> None:
        return None

    view = EatBrowseView(places, "k", None, "42", SimpleNamespace(async_fetch_detail=fetch))
    places[1]["is_detailed"] = False
    interaction = SimpleNamespace(response=SimpleNamespace(edit_message=edit), edit_original_response=edit)
    pending = asyncio.create_task(view.regenerate_button.callback(interaction))
    await asyncio.wait_for(started.wait(), timeout=5)
    await view.next_button.callback(interaction)
    release.set()
    await asyncio.wait_for(pending, timeout=5)
    assert view.current_index == 2
    assert [place["name"] for place in places] == ["first", "second detailed", "third"]
    assert places[1]["is_detailed"] is True


@pytest.mark.asyncio
async def test_a_long_review_is_cut_and_is_no_model_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    import cogs.eat.views as module

    failures: List[str] = []
    edits: List[str] = []

    class Agent:
        async def astream(self, payload: Any, stream_mode: str) -> Any:
            for _ in range(60):
                yield SimpleNamespace(content="好" * 50), {}

    async def edit(message: Any, content: str) -> bool:
        assert len(content) <= 2000
        edits.append(content)
        return True

    async def nothing(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(module, "create_agent", lambda **kwargs: Agent())
    monkeypatch.setattr(module, "create_model_instance", lambda *a, **k: object())
    monkeypatch.setattr(module, "ModelManager", lambda: SimpleNamespace(get_model_priority_list=lambda name: ["m1", "m2"]))
    monkeypatch.setattr(module, "get_model_circuit_breaker", lambda: SimpleNamespace(
        is_available=lambda name: True, record_failure=lambda name, error: failures.append(name)
    ))
    monkeypatch.setattr(module, "safe_edit_message", edit)
    view = module.EatDetailView({"name": "店"}, None, 1, "42", None, "k", [], 0)
    interaction = SimpleNamespace(
        client=SimpleNamespace(), user=SimpleNamespace(id=1), guild_id=42,
        response=SimpleNamespace(defer=nothing), followup=SimpleNamespace(send=nothing),
    )
    await view.review_button.callback(interaction)
    assert failures == [] and len(edits[-1]) == 2000
