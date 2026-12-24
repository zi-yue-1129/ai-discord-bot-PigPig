"""Limit on one model call inside an agent (tools run outside it and keep their own limits)."""

from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable

from langchain.agents.middleware import AgentMiddleware


class ModelCallTimeoutMiddleware(AgentMiddleware):
    """Raises ``TimeoutError`` when one model call takes too long.

    A model server that accepts the request but never answers would otherwise hold the reply
    until the much longer limit of the whole agent run.
    """

    def __init__(self, timeout: float) -> None:
        """Args:
            timeout: Seconds one model call may take; 0 or less means no limit.
        """
        super().__init__()
        self.timeout = timeout

    async def awrap_model_call(self, request: Any, handler: Callable[[Any], Awaitable[Any]]) -> Any:
        """Runs one model call under the limit."""
        if self.timeout <= 0:
            return await handler(request)
        return await asyncio.wait_for(handler(request), timeout=self.timeout)
