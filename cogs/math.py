# MIT License

# Copyright (c) 2024 starpig1129

# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:

# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.

# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.
"""Evaluate user math expressions with bounded, isolated SymPy workers."""
import discord
from discord import app_commands
from discord.ext import commands
from typing import Optional
import json
import re
import sys
import unicodedata
from .language_manager import LanguageManager
from llm.utils.send_message import safe_edit_message
from function import func
import asyncio
from addons.logging import get_logger

# Module-level logger
log = get_logger(server_id="Bot", source=__name__)

# Names an expression may use; the worker looks them up in SymPy.
FUNCTION_NAMES = (
    'sin', 'cos', 'tan', 'cot', 'sec', 'csc', 'asin', 'acos', 'atan', 'acot',
    'sinh', 'cosh', 'tanh', 'coth', 'asinh', 'acosh', 'atanh', 'ln', 'log', 'exp', 'sqrt', 'Abs',
    'floor', 'ceiling', 'factorial', 'gamma', 'zeta', 'erf',
)
CONSTANT_NAMES = ('pi', 'E', 'e', 'I')
NUMBER_TYPE_NAMES = ('Integer', 'Float', 'Rational')

CALC_TIMEOUT_SECONDS = 2.0
WORKER_START_TIMEOUT_SECONDS = 20.0  # importing SymPy on a busy host
WORKER_STOP_TIMEOUT_SECONDS = 5.0
MAX_WORKERS = 2

# Runs in its own process. One big-integer power holds the GIL until it is done, so inside the bot
# neither a timeout nor the watchdog thread could stop it; a process can always be killed.
_WORKER_SOURCE = """
import json, logging, sys
from typing import Any
import sympy
from sympy.core.function import AppliedUndef
from sympy.parsing.sympy_parser import (
    parse_expr, standard_transformations, implicit_multiplication_application,
)

request = json.loads(sys.stdin.readline())
try:
    import resource
except ImportError:
    print('OS resource limits are unavailable; using the parent process timeout.', file=sys.stderr)
else:
    used = resource.getrusage(resource.RUSAGE_SELF)
    cpu = int(used.ru_utime + used.ru_stime) + int(request['cpu_seconds']) + 1
    resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))
    resource.setrlimit(resource.RLIMIT_AS, (1 << 30, 1 << 30))
print('ready', flush=True)

names = {name: getattr(sympy, name) for name in request['names']}
names['e'] = sympy.E

def supported(value: Any) -> bool:
    '''Check whether the parsed expression has a numeric value.'''
    if isinstance(value, (list, tuple, set)):
        return all(supported(item) for item in value)
    return isinstance(value, sympy.Basic) and not value.free_symbols and not value.has(AppliedUndef)

def numeric(value: Any) -> Any:
    '''Evaluate numeric expressions and containers to 15 digits.'''
    if isinstance(value, (list, tuple, set)):
        return type(value)(numeric(item) for item in value)
    return sympy.N(value, 15)

try:
    parsed = parse_expr(
        request['expression'],
        transformations=standard_transformations + (implicit_multiplication_application,),
        evaluate=True,
        local_dict=names,
        global_dict={'__builtins__': {}},  # nothing but the names above
    )
    answer = {'result': str(numeric(parsed))} if supported(parsed) else {'unsupported': True}
except Exception as error:
    # The worker sends a structured error to the parent before exiting.
    logging.getLogger(__name__).error('Calculation failed', exc_info=True)
    answer = {'error': type(error).__name__ + ': ' + str(error)[:300]}
print(json.dumps(answer), flush=True)
"""


class UnsupportedExpressionError(ValueError):
    """The expression holds something that has no numeric value."""


def format_number(text: str) -> str:
    """Drops the zeros at the end of every decimal part: ``1.500e+20`` becomes ``1.5e+20``."""
    return re.sub(r'\.(\d*?)0*(?!\d)', lambda match: f'.{match.group(1)}' if match.group(1) else '', text)


async def evaluate_in_worker(expression: str, timeout: float = CALC_TIMEOUT_SECONDS) -> str:
    """Evaluates a checked expression in a separate process and returns the number as text.

    Raises:
        asyncio.TimeoutError: The calculation took too long; the process was killed.
        UnsupportedExpressionError: The expression has no numeric value.
        RuntimeError: The expression could not be parsed or evaluated.
    """
    process = await asyncio.wait_for(
        asyncio.create_subprocess_exec(
            sys.executable, '-c', _WORKER_SOURCE,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        ),
        timeout=WORKER_START_TIMEOUT_SECONDS,
    )
    try:
        request = {
            'expression': expression,
            'names': FUNCTION_NAMES + NUMBER_TYPE_NAMES + tuple(n for n in CONSTANT_NAMES if n != 'e'),
            'cpu_seconds': timeout,
        }
        if process.stdin is None or process.stdout is None:
            raise RuntimeError('The calculation process did not open its pipes')
        process.stdin.write(json.dumps(request).encode() + b'\n')
        await asyncio.wait_for(process.stdin.drain(), timeout=WORKER_START_TIMEOUT_SECONDS)
        process.stdin.close()
        ready = await asyncio.wait_for(process.stdout.readline(), timeout=WORKER_START_TIMEOUT_SECONDS)
        if ready != b'ready\n':
            raise RuntimeError('The calculation process did not start')
        line = await asyncio.wait_for(process.stdout.readline(), timeout=timeout)
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                log.debug('Calculation worker already exited')
        await asyncio.wait_for(process.wait(), timeout=WORKER_STOP_TIMEOUT_SECONDS)
    if not line:
        raise RuntimeError('The calculation process ended without an answer (too much memory or time)')
    answer = json.loads(line)
    if answer.get('unsupported'):
        raise UnsupportedExpressionError(expression)
    if 'error' in answer:
        raise RuntimeError(answer['error'])
    return answer['result']

class MathCalculatorCog(commands.Cog):
    """Cog for advanced mathematical calculations using SymPy."""

    def __init__(self, bot: commands.Bot) -> None:
        """Initialize the calculator and cap its concurrent workers."""
        self.bot = bot
        self.lang_manager: Optional[LanguageManager] = None
        self._worker_slots = asyncio.Semaphore(MAX_WORKERS)

    async def cog_load(self) -> None:
        """Initialize LanguageManager when the cog is loaded."""
        self.lang_manager = LanguageManager.get_instance(self.bot)

    async def calculate_math(self, expression: str, message_to_edit: Optional[discord.Message] = None,
                             guild_id: Optional[str] = None) -> str:
        """Parse and evaluate a mathematical expression, returning a localized result string."""
        if not self.lang_manager:
            self.lang_manager = LanguageManager.get_instance(self.bot)
        
        if message_to_edit is not None:
            processing_message = self.lang_manager.translate(
                guild_id, "commands", "math", "responses", "processing"
            ) if self.lang_manager else "Calculating..."
            await safe_edit_message(message_to_edit, processing_message)
        try:
            # Normalize expression
            expr_norm = unicodedata.normalize('NFKC', expression)

            # Standardize common symbol variants
            for _src, _dst in {
                '×': '*',
                '∙': '*',
                '·': '*',
                '÷': '/',
                '–': '-',
                '—': '-',
                '−': '-',
                '^': '**',
            }.items():
                expr_norm = expr_norm.replace(_src, _dst)

            # Build allowed names list
            allowed_names = FUNCTION_NAMES + CONSTANT_NAMES + NUMBER_TYPE_NAMES
            allowed_names_sorted = sorted(set(allowed_names), key=len, reverse=True)
            tokens_pattern = r'(?:' + '|'.join(re.escape(n) for n in allowed_names_sorted) + r')'

            # Extract potential math expressions from mixed text
            pattern = re.compile(rf'(({tokens_pattern}|[0-9]+(?:\.[0-9]+)?|[()+\-*/,\s])+)', re.IGNORECASE)
            candidates = [m.group(1) for m in pattern.finditer(expr_norm)]

            # Filter valid candidates
            def _is_valid_candidate(s: str) -> bool:
                s_strip = re.sub(r'^[=\s]+|[=\s]+$', '', s)
                if not s_strip:
                    return False
                if re.search(r'[0-9]', s_strip):
                    return True
                return re.search(tokens_pattern, s_strip, flags=re.IGNORECASE) is not None

            valid_candidates = [re.sub(r'^[=\s]+|[=\s]+$', '', c) for c in candidates if _is_valid_candidate(c)]
            extracted = max(valid_candidates, key=len) if valid_candidates else ''

            if not extracted:
                if self.lang_manager:
                    return self.lang_manager.translate(
                        guild_id, "commands", "math", "responses", "error_general", error="No calculable expression found"
                    )
                else:
                    return "Error: No calculable expression found."

            # Length limit
            if len(extracted) > 200:
                error_message = self.lang_manager.translate(
                    guild_id, "commands", "math", "responses", "error_too_long"
                ) if self.lang_manager else "Error: Expression too long."
                return error_message


            # Use extracted expression
            expression = extracted

            # Strict security validation before parsing
            allowed_chars_pattern = re.compile(rf'^({tokens_pattern}|[0-9]+(?:\.[0-9]+)?|[()+\-*/,\s])+$', re.IGNORECASE)
            if not allowed_chars_pattern.match(expression):
                error_message = self.lang_manager.translate(
                    guild_id, "commands", "math", "responses", "error_unsupported_elements"
                ) if self.lang_manager else "Error: Expression contains unsupported elements."
                return error_message

            # Pre-parsing heuristic: tell the obviously explosive exponentiations apart right
            # away: no stacked powers, no huge exponents. What passes this and is still too
            # heavy is stopped by killing the process that evaluates it.
            if expression.count('**') > 1 or re.search(r'\*\*\s*\(?\s*\d{5,}', expression):
                if self.lang_manager:
                    return self.lang_manager.translate(
                        guild_id, "commands", "math", "responses", "error_general", error="Multiple or oversized exponentiations are not allowed"
                    )
                else:
                    return "Error: Multiple or oversized exponentiations are not allowed."

            # factorial/gamma grow combinatorially, so nested or computed arguments such as
            # factorial(1000*1000*1000) cannot be bounded by inspecting literals. Only a bare
            # literal of at most 5 digits is accepted as their argument.
            heavy_calls = re.findall(r'(?:factorial|gamma)\s*\(([^()]*)\)', expression, re.IGNORECASE)
            heavy_names = re.findall(r'factorial|gamma', expression, re.IGNORECASE)
            if len(heavy_calls) != len(heavy_names) or any(
                not re.fullmatch(r'\s*\d{1,5}(?:\.\d+)?\s*', arg) for arg in heavy_calls
            ):
                if self.lang_manager:
                    return self.lang_manager.translate(
                        guild_id, "commands", "math", "responses", "error_general", error="factorial/gamma accept only a small literal argument"
                    )
                else:
                    return "Error: factorial/gamma accept only a small literal argument."

            # Evaluate in a process that can be killed (see _WORKER_SOURCE)
            try:
                async with self._worker_slots:
                    result = await evaluate_in_worker(expression)
            except asyncio.TimeoutError:
                if self.lang_manager:
                    return self.lang_manager.translate(
                        guild_id, "commands", "math", "responses", "error_general", error="Calculation timed out"
                    )
                else:
                    return "Error: Calculation timed out."
            except UnsupportedExpressionError:
                return self.lang_manager.translate(
                    guild_id, "commands", "math", "responses", "error_unsupported_elements"
                ) if self.lang_manager else "Error: Expression contains unsupported elements."

            result_str = format_number(result)

            log.info(f'Calculation completed: {expression} = {result_str}')
            
            result_message = self.lang_manager.translate(
                guild_id, "commands", "math", "responses", "result",
                expression=expression, result=result_str
            ) if self.lang_manager else f'Result: {expression} = {result_str}'
            
            return result_message
        except Exception as e:
            await func.report_error(e, "Calculation error in MathCalculatorCog")
            log.error("Calculation error", exception=e, exc_info=True)
            error_message = self.lang_manager.translate(
                guild_id, "commands", "math", "responses", "error_general"
            ) if self.lang_manager else "Calculation error: Unable to parse or evaluate the expression."
            return error_message

async def setup(bot: commands.Bot) -> None:
    """Set up the MathCalculatorCog."""
    await bot.add_cog(MathCalculatorCog(bot))
