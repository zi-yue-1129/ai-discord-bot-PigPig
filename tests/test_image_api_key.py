"""Check Gemini credentials at the image client's constructor."""

import os
from unittest.mock import Mock, patch

import pytest

# Supply required settings before importing the token singleton.
for variable, value in {
    "TOKEN": "test-token",
    "CLIENT_ID": "123",
    "CLIENT_SECRET_ID": "secret",
    "DASHBOARD_SECRET_KEY": "secret-key",
    "BUG_REPORT_CHANNEL_ID": "1",
    "BOT_OWNER_ID": "1",
    "ANTHROPIC_API_KEY": "test-anthropic",
    "OPENAI_API_KEY": "test-openai",
    "GOOGLE_API_KEY": "test-chat",
    "PYTHON_DOTENV_DISABLED": "1",
}.items():
    os.environ.setdefault(variable, value)

from addons.tokens import TOKENS
from cogs import gen_img


@pytest.mark.parametrize("image_key", ["test-image", "", "   ", None])
@pytest.mark.asyncio
async def test_image_client_key(monkeypatch: pytest.MonkeyPatch, image_key: str | None) -> None:
    """Verify explicit image credentials, fallback warnings and chat isolation."""
    monkeypatch.setenv("GOOGLE_API_KEY", "test-chat")
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-anthropic")
    if image_key is None:
        monkeypatch.delenv("GOOGLE_IMAGE_API_KEY", raising=False)
    else:
        monkeypatch.setenv("GOOGLE_IMAGE_API_KEY", image_key)

    settings = TOKENS()
    monkeypatch.setattr(gen_img, "tokens", settings)
    with patch.object(gen_img.genai, "Client") as client, patch.object(gen_img.log, "warning") as warning:
        cog = gen_img.ImageGenerationCog(Mock())
        await cog.session.close()
        if image_key == "test-image":
            client.assert_called_once_with(api_key="test-image")
            warning.assert_not_called()
        else:
            client.assert_called_once_with(api_key="test-chat")
            warning.assert_called_once_with("GOOGLE_IMAGE_API_KEY is not set, so pictures use GOOGLE_API_KEY.")
            assert settings.google_image_api_key is None
    assert settings.google_api_key == os.environ["GOOGLE_API_KEY"] == "test-chat"
