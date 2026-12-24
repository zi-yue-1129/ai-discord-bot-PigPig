"""Regression tests for /math: heavy input can't freeze the bot, and results are right."""
import asyncio
import time

import pytest

from cogs import math as math_module

pytestmark = pytest.mark.asyncio


class _Bot:
    def get_cog(self, name):
        return None


async def _calculate(expression):
    return await math_module.MathCalculatorCog(_Bot()).calculate_math(expression, guild_id="0")


@pytest.mark.parametrize("expression", ["9**(9999*9999)", "floor(exp(exp(20)))"])
async def test_a_heavy_expression_never_blocks_the_event_loop(expression):
    longest = 0.0
    done = False

    async def heartbeat():
        nonlocal longest
        last = time.monotonic()
        while not done:
            await asyncio.sleep(0.02)
            now = time.monotonic()
            longest, last = max(longest, now - last), now

    beat = asyncio.create_task(heartbeat())
    started = time.monotonic()
    result = await _calculate(expression)
    done = True
    await beat
    assert "Result" not in result
    assert time.monotonic() - started < 25
    assert longest < 1


async def test_a_timed_out_worker_is_killed(monkeypatch):
    created = []
    real = asyncio.create_subprocess_exec

    async def spy(*args, **kwargs):
        created.append(await real(*args, **kwargs))
        return created[-1]

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)
    with pytest.raises(asyncio.TimeoutError):
        await math_module.evaluate_in_worker("9**(9999*9999)", timeout=0.3)
    assert created[0].returncode is not None


@pytest.mark.parametrize(("expression", "expected"), [
    ("10**20", "= 1e+20"),
    ("2*10**30", "= 2e+30"),
    ("1.5*10**20", "= 1.5e+20"),
    ("100", "= 100"),
    ("0.5+0.05", "= 0.55"),
    ("sin(1)", "= 0.841470984807897"),
    ("log(10)", "= 2.30258509299405"),
    ("cos(60)", "= -0.952412980415156"),
    ("e**2", "= 7.38905609893065"),
    ("sqrt(16)", "= 4"),
    ("sqrt(0-4)", "= 2*I"),
    ("1/3", "= 0.333333333333333"),
])
async def test_results(expression, expected):
    assert (await _calculate(expression)).endswith(expected)


async def test_a_bare_function_name_is_unsupported():
    assert "unsupported" in await _calculate("sin")
