"""Search fallback and action-tool logging."""
import asyncio
from unittest.mock import AsyncMock, MagicMock

from cogs.internet_search import InternetSearchCog

HTML = """<div class="result"><a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fa">Title A</a>
<a class="result__snippet">Snippet A</a></div><div class="result"></div>"""


def test_parse_duckduckgo_html():
    out = InternetSearchCog._parse_duckduckgo_html(HTML)
    assert "Title A" in out and "Snippet A" in out and "https://example.com/a" in out
    assert InternetSearchCog._parse_duckduckgo_html("<html></html>") == ""


def _cog():
    cog = InternetSearchCog.__new__(InternetSearchCog)
    cog.logger = MagicMock()
    return cog


def test_fallback_uses_duckduckgo_first():
    cog = _cog()
    cog._duckduckgo_search = AsyncMock(return_value="found")
    cog._legacy_google_search = AsyncMock(return_value="legacy")
    assert asyncio.run(cog._fallback_search(None, "q")) == "found"
    cog._legacy_google_search.assert_not_awaited()


def test_fallback_raises_when_everything_empty():
    cog = _cog()
    cog._duckduckgo_search = AsyncMock(side_effect=RuntimeError("down"))
    cog._legacy_google_search = AsyncMock(return_value="")
    try:
        asyncio.run(cog._fallback_search(None, "q"))
    except RuntimeError:
        return
    raise AssertionError("expected RuntimeError")


GOOGLE_HTML = """<html><body><div class="MjjYud"><div class="tF2Cxc"><div class="yuRUbf">
<a class="zReHs" href="/goto?url=TOKEN"><h3>Shop A - Yonghe</h3><cite>https://shop-a.example.tw › menu</cite></a></div>
<div class="VwiC3b">Snippet A</div></div></div>
<div class="tF2Cxc"><a href="/goto?url=TOKEN2"><h3>Page B</h3><cite>超過 1040 個追蹤者</cite></a>
<div class="VwiC3b">Snippet B</div></div></body></html>"""


def test_parse_google_html_uses_current_markup():
    out = InternetSearchCog._parse_google_html(GOOGLE_HTML)
    assert "Shop A - Yonghe\nSnippet A\nhttps://shop-a.example.tw" in out
    assert "Page B" in out and "https://www.google.com/goto?url=TOKEN2" in out


def test_parse_google_html_detects_captcha_and_empty():
    for html in ("<html>Our systems have detected unusual traffic</html>", "<html></html>"):
        try:
            InternetSearchCog._parse_google_html(html)
        except RuntimeError:
            continue
        raise AssertionError("expected RuntimeError")


def test_duckduckgo_anomaly_page_is_an_error():
    for status in (202, 403):
        try:
            InternetSearchCog._check_duckduckgo_response(status, "<html>anomaly-modal</html>")
        except RuntimeError as err:
            assert str(status) in str(err)
            continue
        raise AssertionError("expected RuntimeError")
    InternetSearchCog._check_duckduckgo_response(200, "<html></html>")


def test_fallback_logs_duckduckgo_failure_as_error():
    cog = _cog()
    cog._duckduckgo_search = AsyncMock(side_effect=RuntimeError("HTTP 202"))
    cog._legacy_google_search = AsyncMock(return_value="legacy")
    assert asyncio.run(cog._fallback_search(None, "q")) == "legacy"
    assert cog.logger.error.call_args.kwargs.get("exc_info") is True
