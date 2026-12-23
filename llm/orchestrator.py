from __future__ import annotations
import asyncio
from typing import Any, Dict, List, MutableMapping, Optional
import re

from addons.logging import get_logger
from addons.settings import memory_config
from llm.self_knowledge import build_self_description
from llm.callbacks import ToolLogCallbackHandler
from llm.utils.info_context import build_info_agent_request
from llm.utils.reply_context import insert_reply_context
from llm.utils.status_publisher import StatusPublisher
from llm.utils.phase_timer import PhaseTimer
from llm.utils.tool_trace import collect_tool_calls, describe_info_agent_outcome, describe_info_agent_request
from llm.utils.reply_retry import run_with_empty_retry

import discord
from discord import Message
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware, ModelCallLimitMiddleware
from langgraph.errors import GraphBubbleUp

from llm.model_manager import ModelManager
from llm.tools_factory import get_tools
from llm.schema import OrchestratorResponse, OrchestratorRequest
from llm.utils.send_message import EmptyReplyError, send_message, safe_edit_message
from llm.utils.model_init import create_model_instance
from llm.utils.tool_budget import ToolCallBudgetMiddleware
from llm.utils.model_call_timeout import ModelCallTimeoutMiddleware
from function import func
from addons.settings import llm_config, music_config, prompt_config

from .prompting.system_prompt import get_system_prompt
from .prompting.protected_prompt_manager import get_protected_prompt_manager

from llm.context_manager import ContextManager
from llm.utils.tool_context import build_message_agent_history
from llm.music_context import build_music_context
from llm.memory.short_term import ShortTermMemoryProvider
from llm.memory.procedural import ProceduralMemoryProvider
from llm.memory.episodic import EpisodicMemoryProvider
from llm.memory.knowledge import KnowledgeMemoryProvider
from cogs.memory.db.knowledge_storage import KnowledgeStorage
from llm.callbacks import ToolFeedbackCallbackHandler
from llm.utils.progress import announce_model_switch
from llm.model_circuit_breaker import get_model_circuit_breaker


from llm.utils.safe_typing import SafeTyping

logger = get_logger(server_id="Bot", source="llm.orchestrator")

_LLM_CALL_TIMEOUT_SECONDS: float = llm_config.llm_call_timeout
_IMAGE_FETCH_TIMEOUT_SECONDS: float = 15.0
_FIRST_TOKEN_TIMEOUT_SECONDS: float = llm_config.llm_first_token_timeout
_INFO_CALL_TIMEOUT_SECONDS: float = llm_config.info_model_call_timeout


class ToolRoundsMiddleware(AgentMiddleware):
    """Answers a tool that raises with an error result, and remembers the finished tool calls.

    A tool's exception says nothing about the model: re-raised, it would put every model in cooldown.
    When a model fails after some of its tools ran, ``carried()`` gives those calls and their results
    to the next model, so an action (playing a song, setting a reminder) does not run twice.
    """

    def __init__(self) -> None:
        super().__init__()
        self._earlier: List[BaseMessage] = []
        self._sent = 0
        self._produced: List[BaseMessage] = []
        self._results: Dict[str, ToolMessage] = {}

    def start_attempt(self, sent: int) -> None:
        """Called before each model is tried; ``sent`` is how many messages it is given."""
        self._earlier = self.carried()
        self._sent = sent
        self._produced = []
        self._results = {}

    def carried(self) -> List[BaseMessage]:
        """The tool calls made so far with their results, in a form every provider accepts."""
        carried = list(self._earlier)
        for index, message in enumerate(self._produced):
            if not isinstance(message, AIMessage) or not message.tool_calls:
                continue
            # The state holds the results of finished rounds; only the last round may be cut short.
            # Looked up per round, since some model servers use the same call ids in every round.
            results = dict(self._results) if index == len(self._produced) - 1 else {}
            for later in self._produced[index + 1:]:
                if not isinstance(later, ToolMessage):
                    break
                results[later.tool_call_id] = later
            carried.append(AIMessage(content=message.text, tool_calls=message.tool_calls))
            for call in message.tool_calls:
                result = results.get(call["id"])
                carried.append(result if result is not None else ToolMessage(
                    content="Error: interrupted before it answered; it may have taken effect already.",
                    name=call["name"], tool_call_id=call["id"], status="error",
                ))
        return carried

    async def awrap_tool_call(self, request: Any, handler: Any) -> Any:
        call = request.tool_call
        state = request.state
        messages = state.get("messages", []) if isinstance(state, dict) else getattr(state, "messages", [])
        if len(messages) != self._sent + len(self._produced):
            self._results = {}  # a new round
        self._produced = list(messages[self._sent:])
        try:
            result = await handler(request)
        except GraphBubbleUp:
            raise
        except Exception as e:
            asyncio.create_task(func.report_error(e, f"tool {call['name']} failed"))
            result = ToolMessage(
                content=f"Error: the tool {call['name']} failed ({type(e).__name__}). Do not call it again; go on without it.",
                name=call["name"], tool_call_id=call["id"], status="error",
            )
        if isinstance(result, ToolMessage):
            self._results[call["id"]] = result
        return result


class Orchestrator:
    """
    Orchestrator updated to accept ContextManager's new return type.

    ContextManager.get_context now returns Tuple[str, List[BaseMessage]]:
      (procedural_context_str, short_term_msgs)

    Short-term memory (short_term_msgs) is passed directly as LangChain
    BaseMessage objects into agents' `messages` parameter to preserve
    structure and avoid double-serialization.
    """

    def __init__(self, bot: Any):
        """
        Initialize model manager and context manager.
        """
        self.model_manager = ModelManager()

        # Initialize providers using resources from bot
        cog = bot.get_cog("UserDataCog")
        user_manager = getattr(cog, "user_manager", None) if cog is not None else None

        from addons.settings import memory_config
        memory_enabled = getattr(memory_config, "enabled", True)

        if user_manager is None and memory_enabled:
            asyncio.create_task(
                func.report_error(
                    Exception("Missing user_manager on bot UserDataCog for Orchestrator"),
                    "Orchestrator.__init__",
                )
            )

        short_term_provider = ShortTermMemoryProvider(
            bot=bot, limit=memory_config.short_term_limit, trim_step=memory_config.short_term_trim_step
        )
        procedural_provider = ProceduralMemoryProvider(user_manager=user_manager, max_cache_size=memory_config.procedural_max_cache_size)

        # Episodic provider: only when memory is enabled and vector store is available
        episodic_provider: Optional[EpisodicMemoryProvider] = None

        # Initialize Knowledge Provider
        knowledge_provider = None
        db = getattr(user_manager, "storage", None)
        if db:
            # Assuming db has a DatabaseConnection instance named 'db'
            # Based on procedural_storage.py, it uses self.db
            conn = getattr(db, "db", None)
            if conn:
                knowledge_storage = KnowledgeStorage(conn)
                knowledge_provider = KnowledgeMemoryProvider(
                    knowledge_storage,
                    max_cache_size=memory_config.knowledge_max_cache_size
                )

        if memory_enabled and getattr(bot, "vector_manager", None) is not None:
            episodic_provider = EpisodicMemoryProvider(
                bot=bot,
                top_k=memory_config.episodic_top_k,
                max_chars=memory_config.episodic_max_chars,
                max_cache_size=memory_config.episodic_max_cache_size,
                cache_ttl=memory_config.episodic_cache_ttl,
                recent_ttl=memory_config.episodic_recent_ttl,
                recent_max=memory_config.episodic_recent_max,
            )

        self.bot = bot
        self.context_manager = ContextManager(
            short_term_provider=short_term_provider,
            procedural_provider=procedural_provider,
            episodic_provider=episodic_provider,
            knowledge_provider=knowledge_provider,
            bot=bot,
        )


    def _build_info_agent_prompt(self, bot_id: int, message: Message) -> str:
        """
        Build system prompt for info_agent from settings with fallback.
        """
        try:
            info_system_prompt = prompt_config.get_system_prompt("info_agent")
            if not info_system_prompt:
                asyncio.create_task(
                    func.report_error(
                        Exception("info_agent system_prompt is empty"),
                        "Orchestrator._build_info_agent_prompt",
                    )
                )
                return self._get_info_agent_fallback_prompt(bot_id)
            return info_system_prompt
        except Exception as e:
            asyncio.create_task(func.report_error(e, "Orchestrator._build_info_agent_prompt"))
            return self._get_info_agent_fallback_prompt(bot_id)

    def _get_info_agent_fallback_prompt(self, bot_id: int) -> str:
        return f"""You are an information analysis assistant helping a Discord chatbot <@{bot_id}>. Your role is to analyze user messages and extract key information.

Your responsibilities:
- Analyze user intent and message content
- Classify the type of query (question, command, conversation, etc.)
- Identify required tools or external resources
- Extract key entities and context from messages

Analysis Guidelines:
- Read the entire message carefully before drawing conclusions
- Consider context from previous conversations when available
- Identify the core request even if wrapped in casual language
- Determine which tools or capabilities might be needed

Output Format:
- Provide a brief summary of the user's intent
- List any tools or resources that might be helpful
- Flag any special considerations or concerns
- Keep analysis focused and actionable

Focus on understanding what the user actually needs and prepare a clear analysis for the response generation phase."""

    def build_persona_prompt(self, bot_id: int, message: Optional[Message]) -> str:
        """Returns the reply agent's system prompt (persona and output rules) for ``message``.

        Used by features that make the bot speak without a user message to answer, such as
        reminders. ``message`` supplies the guild, language and channel customizations; None
        gives the default prompt.

        Args:
            bot_id: Discord bot ID.
            message: A recent message of the channel to speak in, or None.

        Returns:
            The system prompt.
        """
        return self._build_message_agent_prompt(bot_id, message)

    def _build_message_agent_prompt(self, bot_id: int, message: Message) -> str:
        """
        Build system prompt for message_agent using ProtectedPromptManager.
        
        System-level modules (Discord format, input parsing, memory system, etc.)
        are protected and always loaded from base_configs.
        Only customizable modules (identity, personality) can be overridden by users.
        
        Args:
            bot_id: Discord bot ID
            message: Discord message object
            
        Returns:
            Complete system prompt with protected system modules and customizable personality
        """
        try:
            # Get protected prompt manager
            protected_manager = get_protected_prompt_manager()
            
            # Try to get user customizations from database/settings
            # For now, we fallback to get_system_prompt for custom modules
            custom_modules = {}
            
            # Attempt to get channel/server-specific customizations
            # These should only affect customizable modules like identity, response_principles
            if message and hasattr(message, "channel") and hasattr(message, "guild"):
                try:
                    from .prompting.system_prompt import get_channel_system_prompt
                    channel_custom_prompt = get_channel_system_prompt(
                        str(message.channel.id), 
                        str(message.guild.id), 
                        str(bot_id), 
                        message
                    )
                    
                    # If channel has custom prompt, use it for customizable modules only
                    # The channel_custom_prompt should be parsed to extract only customizable parts
                    if channel_custom_prompt and channel_custom_prompt.strip():
                        # For now, if there's a channel custom prompt, we let it override
                        # BUT in future versions, we should parse it to separate customizable
                        # modules from protected ones
                        # For safety, we still use protected manager's compose method
                        pass
                        
                except Exception as exc:
                    asyncio.create_task(
                        func.report_error(exc, "Failed to get channel customizations for message_agent")
                    )
            
            # Compose prompt with protected system modules + customizable modules
            # Protected modules (output_format, input_parsing, memory_system, etc.) 
            # are ALWAYS from base_configs
            system_prompt = protected_manager.compose_system_prompt(
                custom_module_contents=custom_modules
            )
            
            # Apply dynamic replacements (bot_id, language, etc.)
            base_vars = protected_manager.get_base_variables()
            
            # Replace template variables
            try:
                from addons.tokens import tokens
                bot_owner_id = getattr(tokens, 'bot_owner_id', 0)
            except ImportError:
                bot_owner_id = 0
            
            system_prompt = system_prompt.replace('{bot_id}', str(bot_id))
            system_prompt = system_prompt.replace('{bot_owner_id}', str(bot_owner_id))
            system_prompt = system_prompt.replace('{bot_name}', base_vars.get('bot_name', '🐖🐖'))
            system_prompt = system_prompt.replace('{creator}', base_vars.get('creator', 'StarPig'))
            system_prompt = system_prompt.replace('{environment}', base_vars.get('environment', 'Discord server'))
            
            # Apply language replacements if available
            if message and message.guild:
                try:
                    bot_instance = message.guild.me._state._get_client()
                    lang_manager = bot_instance.get_cog("LanguageManager")
                    if lang_manager:
                        guild_id = str(message.guild.id)
                        # Replace language placeholders
                        import re
                        placeholders = re.findall(r'\{\{lang\.[^}]+\}\}', system_prompt)
                        for placeholder in placeholders:
                            key = placeholder.strip('{}').replace('{{lang.', '').replace('}}', '')
                            try:
                                translation = lang_manager.get(guild_id, key)
                                if translation:
                                    system_prompt = system_prompt.replace(placeholder, translation)
                            except Exception:
                                continue
                except Exception as exc:
                    asyncio.create_task(
                        func.report_error(exc, "Language replacement failed in message_agent prompt")
                    )
            
            return system_prompt
            
        except Exception as e:
            asyncio.create_task(func.report_error(e, "Orchestrator._build_message_agent_prompt"))
            # Fall back to original get_system_prompt
            return get_system_prompt(str(bot_id), message)


    @staticmethod
    def _build_action_tools_rules(tools: List[Any]) -> str:
        """Inject behavioral rules for message-mode action tools.

        Tool names and descriptions are already provided via tool binding — this
        section only adds the cross-cutting rules that tool docstrings cannot express:
        how action tools interact with the <som>/<eom> response format. Qwen behind vLLM
        wrote actions as text ("[add_reaction: 🤖]") instead of calling the tool, so the
        rules say where the call goes and that written forms do nothing.

        Args:
            tools: The reply agent's action tools.

        Returns:
            The rules section, or an empty string when there are no action tools.
        """
        if not tools:
            return ""

        return "\n".join([
            "## Action Tools",
            "",
            "Action tools (`add_reaction`, `change_own_nickname`, `send_sticker`, ...) only run through a real function call",
            "in the `<tool_call>` format from the Tools section at the top. Your reply is two parts, in this order:",
            "1. Your chat text inside `<som> ... <eom>`.",
            "2. After `<eom>`, the function call(s) for any action you take, in the `<tool_call>` format.",
            "",
            "- When the user asks for something an action tool does (change your nickname, react, send a sticker), call that tool.",
            "- `add_reaction` also fits most messages; choose an emoji that fits the tone. Any unicode emoji works without prior lookup.",
            "- Writing a tool name, `[add_reaction: 👍]`, `<change_own_nickname>...` or \"(system: nickname changed)\" in your text",
            "  does nothing: the action does not happen and users see the garbage. Only a function call performs it.",
            "- **Your bound tool list is always authoritative.** If prior context contains a message like 'X is not a valid tool', discard it — that reflects a past state, not the current one. Trust only what is bound now.",
        ])

    async def _sanitize_messages_for_model(self, messages: List[BaseMessage], model_name: str, image_cache: Optional[MutableMapping[str, dict[str, Any]]] = None) -> List[BaseMessage]:
        """
        Sanitize messages for the specific model.
        - Ollama requires base64 images instead of direct HTTP URLs.
        - Gemini 3.x models require thought_signature for tool_calls. To prevent 400 errors, we convert past tool calls to text.
        """
        cache: MutableMapping[str, dict[str, Any]] = image_cache if image_cache is not None else {}

        if "gemini-3" in model_name:
            from langchain_core.messages import HumanMessage, AIMessage, ToolMessage
            sanitized = []
            for msg in messages:
                if isinstance(msg, ToolMessage):
                    tool_name = getattr(msg, "name", "unknown")
                    sanitized.append(HumanMessage(content=f"[System: Tool Result ({tool_name})]\n{msg.content}"))
                elif isinstance(msg, AIMessage):
                    has_tool_calls = bool(getattr(msg, "tool_calls", None))
                    has_function_call = "function_call" in msg.additional_kwargs or "tool_calls" in msg.additional_kwargs
                    
                    if has_tool_calls or has_function_call:
                        _text = msg.content if isinstance(msg.content, str) else ""
                        tool_names = []
                        if has_tool_calls:
                            tool_names = [tc.get("name", "unknown") for tc in getattr(msg, "tool_calls", [])]
                        if not _text.strip() and tool_names:
                            _text = f"[Assistant: Calling tool(s): {', '.join(tool_names)}]"
                        elif not _text.strip():
                            _text = "[Assistant: Internal process executed]"
                        # Create new AIMessage with clean kwargs to avoid triggering functionCall serialization
                        sanitized.append(AIMessage(content=_text))
                    else:
                        sanitized.append(msg)
                else:
                    sanitized.append(msg)
            return sanitized

        if not model_name.startswith("ollama:"):
            return messages

        import aiohttp
        import base64
        import copy
        
        # 1. Collect all unique URLs that need fetching
        urls_to_fetch = set()
        for msg in messages:
            if isinstance(msg.content, list):
                for part in msg.content:
                    if isinstance(part, dict) and part.get("type") == "image_url":
                        url = part.get("image_url", {}).get("url", "")
                        if url.startswith("http") and url not in cache:
                            urls_to_fetch.add(url)

        # 2. Fetch all missing URLs concurrently
        if urls_to_fetch:
            async def fetch_image(session: aiohttp.ClientSession, url: str):
                try:
                    async with session.get(url) as resp:
                        if resp.status == 200:
                            img_data = await resp.read()
                            b64_data = base64.b64encode(img_data).decode('utf-8')
                            raw_content_type = resp.headers.get('Content-Type', 'image/jpeg')
                            mime_type = raw_content_type.split(';', 1)[0].strip() or 'image/jpeg'
                            return url, {"type": "image_url", "image_url": {"url": f"data:{mime_type};base64,{b64_data}"}}
                        else:
                            return url, {"type": "text", "text": f"[Image attached: {url}]"}
                except Exception as e:
                    logger.warning(f"Failed to fetch image for Ollama: {e}")
                    return url, {"type": "text", "text": f"[Image attached: {url}]"}

            timeout = aiohttp.ClientTimeout(total=_IMAGE_FETCH_TIMEOUT_SECONDS)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                tasks = {asyncio.create_task(fetch_image(session, url)): url for url in urls_to_fetch}
                done, pending = await asyncio.wait(tasks.keys(), timeout=_IMAGE_FETCH_TIMEOUT_SECONDS)

                results = []
                if pending:
                    logger.warning("Timed out fetching images for Ollama; using placeholders")
                    for task in pending:
                        task.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)

                for task in done:
                    if task.cancelled():
                        url = tasks[task]
                        results.append((url, {"type": "text", "text": f"[Image attached: {url}]"}))
                        continue
                    try:
                        results.append(task.result())
                    except Exception as e:
                        url = tasks[task]
                        logger.warning(f"Failed to process fetched image task: {e}")
                        results.append((url, {"type": "text", "text": f"[Image attached: {url}]"}))


                for url, content_part in results:
                    cache[url] = content_part

        # 3. Reconstruct messages using the cache
        sanitized = []
        for msg in messages:
            if isinstance(msg.content, list):
                new_content = []
                for part in msg.content:
                    if isinstance(part, dict) and part.get("type") == "image_url":
                        url = part.get("image_url", {}).get("url", "")
                        if url.startswith("http"):
                            # This URL should now be in the cache
                            cached_part = cache.get(url)
                            if cached_part:
                                new_content.append(cached_part)
                            else:
                                new_content.append({"type": "text", "text": f"[Image attached: {url}]"})
                        else:
                            new_content.append(part)
                    else:
                        new_content.append(part)

                new_msg = copy.copy(msg)
                new_msg.content = new_content
                sanitized.append(new_msg)
            else:
                sanitized.append(msg)

        return sanitized

    async def handle_message(
        self,
        bot: Any,
        message_edit: Message,
        message: Message,
        logger: Any,
        announce_new_version: bool = False,
        timer: Optional[PhaseTimer] = None,
    ) -> OrchestratorResponse:
        """
        Main entrypoint for handling an incoming Discord message.

        This method adapts to ContextManager returning a tuple:
        (procedural_context_str, short_term_msgs).

        short_term_msgs (List[BaseMessage]) are injected directly into the
        agents' messages lists (oldest -> newest), placed before the current
        user input to preserve conversation order.

        Args:
            bot: The Discord bot.
            message_edit: The placeholder reply that is edited as the answer is produced.
            message: The user's message being answered.
            logger: Logger bound to the guild and user.
            announce_new_version: Whether to open the reply with a new-version announcement.
            timer: Phase timer already started by the caller (so the time before this method is
                counted too); a new one is started here when omitted.
        """
        if timer is None:
            timer = PhaseTimer()
        # Default fallbacks
        procedural_context_str: str = ""
        short_term_msgs: List[BaseMessage] = []
        
        # Get LanguageManager
        lang_manager = bot.get_cog("LanguageManager")
        guild_id = str(message.guild.id) if message.guild else "0"

        # Provide feedback to the user that the bot is processing
        async with SafeTyping(message.channel):
            # Interrupt any active background memory tasks to prioritize this conversation
            if hasattr(bot, "message_tracker") and bot.message_tracker:
                bot.message_tracker.interrupt_all()
            timer.mark("typing")

            # Create a shared image cache for this entire message processing cycle
            # This prevents re-downloading identical image URLs across multiple model fallback attempts
            # in both the info_agent and message_agent phases.
            image_cache = {}
            # 1) Acquire contextual data from ContextManager with resilient error handling
            try:
                ctx = await self.context_manager.get_context(message)
                # Expect a tuple (procedural_str, short_term_msgs)
                if isinstance(ctx, tuple) and len(ctx) == 2:
                    procedural_context_str, short_term_msgs = ctx  # type: ignore
                else:
                    # unexpected return type; report and continue with fallbacks
                    asyncio.create_task(
                        func.report_error(
                            Exception(f"ContextManager.get_context returned unexpected type: {type(ctx)}"),
                            "Orchestrator.handle_message",
                        )
                    )
            except Exception as e:
                # Per design: report and continue with safe defaults
                asyncio.create_task(func.report_error(e, "ContextManager.get_context failed in Orchestrator"))
                procedural_context_str = ""
                short_term_msgs = []
            timer.mark("context")

            # 1b) Player status goes into the context because neither agent can look it
            # up after its single tool round.
            try:
                music_context = await build_music_context(bot, message.guild, music_config.ai)
                if music_context:
                    procedural_context_str = f"{procedural_context_str}\n\n{music_context}"
            except Exception as e:
                # Per design: report and continue without the music section
                asyncio.create_task(func.report_error(e, "build_music_context failed in Orchestrator"))
            timer.mark("music")

            status: Optional[StatusPublisher] = None
            try:
                user = getattr(message, "author", None)
                if user is None:
                    raise ValueError("Discord message.author has no id")

                guild = getattr(message, "guild", None)
                if guild is None:
                    raise ValueError("Discord message.guild is None")

                runtime_context = OrchestratorRequest(
                    bot=bot,
                    message=message,
                    logger=logger,
                    announce_new_version=announce_new_version,
                )
                
                # Get tools for info agent (excludes action tools)
                info_agent_tools = get_tools(user, guid=guild, runtime=runtime_context, agent_mode="info")
                
                # Get tools for message agent (only action tools)
                message_agent_tools = get_tools(user, guid=guild, runtime=runtime_context, agent_mode="message")
                
                # Also get full tool list for logging/response construction if needed
                # But OrchestratorResponse.tool_calls uses tool_list. 
                # We should probably combine them or just get all for that purpose.
                all_tools = info_agent_tools + message_agent_tools
                timer.mark("tools")

                # --- Info agent setup with fallback ---
                # Note: Using manual fallback for consistency with message_agent
                # and to handle quota/rate limit errors more gracefully.
                
                try:
                    info_model_list = self.model_manager.get_model_priority_list("info_model")
                except Exception as e:
                    await func.report_error(e, "ModelManager.get_model_priority_list failed for info_model")
                    raise RuntimeError(f"Failed to get info_model priority list: {e}") from e

                info_system_prompt = self._build_info_agent_prompt(bot_id=bot.user.id, message=message)
                # Inject short-term memory messages directly before current user input
                messages_for_info_agent = list(short_term_msgs)
                # The system context in the info agent's SYSTEM PROMPT made the live model write a reply
                # instead of calling tools; after the conversation it does not (see llm/utils/info_context.py).
                full_info_prompt, info_agent_input = build_info_agent_request(
                    info_system_prompt, messages_for_info_agent, procedural_context_str
                )

                # Update status to "Analyzing..."
                analyzing_msg = lang_manager.translate(guild_id, "system", "chat_bot", "responses", "analyzing") if lang_manager else "🔍 Analyzing information..."
                timer.mark("info_prompt")
                status = StatusPublisher(message_edit)
                status.show(analyzing_msg)
                
                # Prepare callbacks
                # The log handler is always attached so the logs show which tools ran and how long they took.
                callbacks = [ToolLogCallbackHandler(logger)]
                if lang_manager:
                    callbacks.append(ToolFeedbackCallbackHandler(message_edit, lang_manager, guild_id, publisher=status))

                # Info agent fallback loop - try each model once, no retries
                # Use circuit breaker to skip models that recently failed
                circuit_breaker = get_model_circuit_breaker()
                info_result = None
                last_info_exception = None
                models_tried = 0
                info_tool_rounds = ToolRoundsMiddleware()
                
                # Models in cooldown (recently failed) are left out, unless that leaves none.
                info_candidates = [m for m in info_model_list if circuit_breaker.is_available(m)]
                if not info_candidates:
                    info_candidates = circuit_breaker.retry_anyway(info_model_list)

                for model_index, current_info_model in enumerate(info_candidates):
                    models_tried += 1
                    try:
                        logger.info(f"Info agent: trying model {current_info_model} ({model_index + 1}/{len(info_candidates)})")
                        
                        # Apply thought-budget control prompt for reasoning models
                        model_specific_prompt = full_info_prompt
                        if any(x in current_info_model.lower() for x in ["ollama", "vllm", "deepseek", "gemma", "qwen", "r1"]):
                            model_specific_prompt += llm_config.reasoning_optimization_prompt

                        # Instantiate model with zero retries to ensure immediate fallback on quota exhaustion
                        info_model_instance = create_model_instance(
                            current_info_model, guild_id=guild_id, max_retries=0, limit_output=True, role="info",
                        )
                        
                        info_agent = create_agent(
                            model=info_model_instance,
                            tools=info_agent_tools,
                            system_prompt=model_specific_prompt,
                            middleware=[
                                ToolCallBudgetMiddleware(
                                    llm_config.info_agent_max_tool_calls, llm_config.info_agent_max_identical_calls
                                ),
                                ModelCallTimeoutMiddleware(_INFO_CALL_TIMEOUT_SECONDS),
                                info_tool_rounds,
                            ],
                        )

                        # What a model that failed already did is not done again by the next one.
                        carried = info_tool_rounds.carried()
                        sanitized_messages = await self._sanitize_messages_for_model(
                            info_agent_input + carried, current_info_model, image_cache
                        )
                        info_tool_rounds.start_attempt(len(sanitized_messages))

                        # Execute info_agent to process user message and tools
                        info_result = await asyncio.wait_for(
                            info_agent.ainvoke(
                                {"messages": sanitized_messages},
                                config={"callbacks": callbacks}
                            ),
                            timeout=_LLM_CALL_TIMEOUT_SECONDS,
                        )
                        
                        # Success!
                        circuit_breaker.record_success(current_info_model)
                        if models_tried > 1:
                            logger.info(f"Info agent fallback successful: used model {current_info_model}")
                        break
                        
                    except Exception as e:
                        last_info_exception = e
                        # Record failure in circuit breaker
                        category = circuit_breaker.record_failure(current_info_model, e)
                        logger.exception(f"Info agent model {current_info_model} failed (Category: {category.name}): {e}")
                        
                        # Briefly wait if transient to allow network/model state to stabilize
                        if category.name == "TRANSIENT":
                            await asyncio.sleep(0.5)
                        await status.flush()
                        await announce_model_switch(
                            message_edit, lang_manager, guild_id, has_next_model=model_index < len(info_candidates) - 1
                        )
                        # Continue to next model immediately
                
                if info_result is None:
                    if last_info_exception is not None:
                        raise last_info_exception
                    else:
                        raise RuntimeError("All models skipped for info_agent due to circuit breaker cooldown.")
                
                # Extract the analysis output from info_agent result
                # Info agent should return analysis in a format suitable for message generation
                info_message: List[BaseMessage] = []
                if isinstance(info_result, dict) and "messages" in info_result:
                    info_message = info_result["messages"]
                    if carried:
                        # Sanitizing may have turned the carried tool results into plain text.
                        start = len(info_agent_input)
                        info_message = info_message[:start] + carried + info_message[start + len(carried):]
                else:
                    # Fallback: create a human message from the result
                    result_str = str(info_result) if info_result else ""
                    info_message = [HumanMessage(content=result_str)]
            except Exception as e:
                if status is not None:
                    # The caller writes the error into the same message.
                    await status.flush()
                await asyncio.create_task(func.report_error(e, "info_agent failed"))
                raise

            timer.mark("info_agent")
            logger.info(f"Info agent: {describe_info_agent_outcome(info_message, len(messages_for_info_agent))}")
            if isinstance(info_result, dict) and "messages" in info_result:
                # Shape only (roles, sizes, finish reason, tool-call count), never content: lets a live
                # failure be compared with a replay of the same request.
                logger.info("Info agent request: " + describe_info_agent_request(
                    sanitized_messages, model_specific_prompt, info_agent_tools,
                    info_message[len(sanitized_messages):],
                ))
            try:
                # --- Message agent setup with streaming fallback ---
                # Note: ModelFallbackMiddleware doesn't support streaming mode,
                # so we implement fallback at the orchestrator level.

                try:
                    model_priority_list = self.model_manager.get_model_priority_list("message_model")
                except Exception as e:
                    await func.report_error(e, "ModelManager.get_model_priority_list failed for message_model")
                    raise RuntimeError(f"Failed to get message_model priority list: {e}") from e

                # Build message agent prompt using ProtectedPromptManager
                # This ensures system-level modules (Discord format, input parsing, etc.)
                # are protected from user modification
                message_system_prompt = self._build_message_agent_prompt(bot.user.id, message)

                # Pre-fetch changelog data when version announcement is needed.
                # Injected as a HumanMessage at the END of the messages list rather than
                # into the system prompt: models always prioritise the conversation they are
                # directly replying to over abstract system-prompt instructions.
                _announcement_msg: Optional[HumanMessage] = None
                if announce_new_version:
                    from addons.settings import base_config, update_config
                    from addons.update.checker import VersionChecker
                    _announce_version = getattr(base_config, "version", "latest")
                    _changelog_text = ""
                    try:
                        _checker = VersionChecker(github_config=update_config.github)
                        _update_info = await asyncio.wait_for(
                            _checker.check_for_updates(), timeout=10.0
                        )
                        _notes = (_update_info.get("release_notes") or "").strip()
                        if _notes:
                            _changelog_text = f" Key new features: {_notes[:800]}"
                    except Exception as _exc:
                        logger.warning(f"Version announcement: failed to fetch changelog: {_exc}")

                    _announcement_msg = HumanMessage(content=(
                        f"[SYSTEM REMINDER] The bot was just updated to **{_announce_version}**. "
                        f"This is the FIRST conversation in this server since the update. "
                        f"You MUST begin your reply with a short, friendly announcement about the "
                        f"new version in the SAME LANGUAGE as the user above.{_changelog_text} "
                        f"After the announcement, answer the user's question as normal."
                    ))
                    logger.info(
                        f"Version announcement message prepared for guild {guild_id}, version {_announce_version}"
                    )

                # Dynamically inject action tools section based on actually loaded tools.
                # This keeps the description always in sync with the real tool list,
                # regardless of user system prompt customisations.
                if message_agent_tools:
                    action_tools_rules = self._build_action_tools_rules(message_agent_tools)
                    message_system_prompt = f"{message_system_prompt}\n\n{action_tools_rules}"

                # What the bot can see and do, generated from its real settings and tools so it
                # answers questions about itself correctly without a hand-kept list.
                self_description = build_self_description(all_tools, memory_config.short_term_limit)
                message_system_prompt = f"{message_system_prompt}\n\n{self_description}"

                # The system prompt stays the same between replies so the model server can reuse its
                # prompt cache; the changing context goes after the earlier conversation instead.
                full_message_prompt = message_system_prompt

                # Use the analysis from info_agent for message generation.
                # Tool calls and results become one internal block instead of fake
                # assistant/system turns, which the reply agent would imitate in its output.
                clean_info_messages: List[BaseMessage] = build_message_agent_history(info_message, history_length=len(messages_for_info_agent))
                messages_for_message_agent = insert_reply_context(
                    clean_info_messages, procedural_context_str, len(messages_for_info_agent)
                )
                if _announcement_msg is not None:
                    messages_for_message_agent.append(_announcement_msg)
                
                # Update status to "Thinking..."
                thinking_msg = lang_manager.translate(guild_id, "system", "chat_bot", "responses", "thinking") if lang_manager else "🧠 Thinking about response..."
                timer.mark("message_prompt")
                status.show(thinking_msg)
                
                # Streaming fallback loop - try each model once, no retries
                # Use circuit breaker to skip models that recently failed
                last_exception = None
                message_result = None
                models_tried = 0
                
                message_candidates = [m for m in model_priority_list if circuit_breaker.is_available(m)]
                if not message_candidates:
                    message_candidates = circuit_breaker.retry_anyway(model_priority_list)

                for model_index, current_model in enumerate(message_candidates):
                    models_tried += 1
                    try:
                        logger.info(f"Message agent: trying model {current_model} ({model_index + 1}/{len(message_candidates)})")
                        
                        # Apply thought-budget control prompt for reasoning models
                        model_specific_message_prompt = full_message_prompt
                        if any(x in current_model.lower() for x in ["ollama", "vllm", "deepseek", "gemma", "qwen", "r1"]):
                            model_specific_message_prompt += llm_config.reasoning_optimization_prompt

                        # Create agent with current model configured for zero retries
                        message_model_instance = create_model_instance(
                            current_model, guild_id=guild_id, max_retries=0, limit_output=True, role="message",
                        )
                        
                        message_agent = create_agent(
                            model=message_model_instance,
                            tools=message_agent_tools,
                            system_prompt=model_specific_message_prompt,
                            middleware=[ModelCallLimitMiddleware(run_limit=1, exit_behavior="end"), ToolRoundsMiddleware()],
                        )
                        
                        sanitized_messages = await self._sanitize_messages_for_model(messages_for_message_agent, current_model, image_cache)
                        
                        # Check if there are more available models to try
                        is_last_available = model_index == len(message_candidates) - 1
                        # The last model posts an error message instead of raising; it is still a failure.
                        swallowed_errors: List[Exception] = []

                        # Action tools (nickname, reaction, sticker) run here, so they get logged too.
                        action_tool_log = ToolLogCallbackHandler(logger)

                        async def stream_reply(reply_messages: List[BaseMessage], empty_fallback: bool) -> str:
                            """Streams one reply of the message agent into the placeholder message."""
                            streamer = status.before_first_token(message_agent.astream(
                                {"messages": reply_messages},
                                stream_mode="messages",
                                config={"callbacks": [action_tool_log]},
                            ))
                            return await asyncio.wait_for(
                                send_message(
                                    bot,
                                    message_edit,
                                    message,
                                    streamer,
                                    raise_exception=not is_last_available,
                                    tools=all_tools,
                                    inactivity_timeout=_LLM_CALL_TIMEOUT_SECONDS,  # Use config value for inactivity
                                    empty_fallback=empty_fallback,
                                    first_token_timeout=_FIRST_TOKEN_TIMEOUT_SECONDS,
                                    on_error=swallowed_errors.append,
                                ),
                                timeout=180.0,  # Much larger total safety timeout
                            )

                        def log_empty_reply(empty: EmptyReplyError) -> None:
                            """Logs what is known about an empty reply, without any message content."""
                            prompt_chars = len(model_specific_message_prompt) + sum(len(m.text) for m in sanitized_messages)
                            logger.warning(
                                f"Message agent: empty reply from {current_model} (finish_reason={empty.finish_reason}, "
                                f"output_tokens={empty.output_tokens}, messages={len(sanitized_messages)}, "
                                f"prompt_chars={prompt_chars}); asking once more"
                            )

                        # An empty reply (no text, no tool call) is asked once more before the fallback.
                        message_result = await run_with_empty_retry(stream_reply, sanitized_messages, log_empty_reply)
                        
                        # Success!
                        if swallowed_errors:
                            circuit_breaker.record_failure(current_model, swallowed_errors[-1])
                        else:
                            circuit_breaker.record_success(current_model)
                        if models_tried > 1:
                            logger.info(f"Fallback successful: used model {current_model}")
                        break
                        
                    except Exception as e:
                        last_exception = e
                        # Record failure in circuit breaker
                        category = circuit_breaker.record_failure(current_model, e)
                        logger.exception(f"Model {current_model} failed (Category: {category.name}): {e}")
                        
                        # Briefly wait if transient to allow network/model state to stabilize
                        if category.name == "TRANSIENT":
                            await asyncio.sleep(0.5)
                        await status.flush()
                        await announce_model_switch(
                            message_edit, lang_manager, guild_id, has_next_model=model_index < len(message_candidates) - 1
                        )
                        # Continue to next model immediately
                    
                    # If we got a result, break out of the model loop
                    if message_result is not None:
                        break
                
                # If all models failed, raise the last exception
                if message_result is None:
                    if last_exception is not None:
                        raise last_exception
                    else:
                        raise RuntimeError("All models skipped due to circuit breaker cooldown.")

            except Exception as e:
                await status.flush()
                await asyncio.create_task(func.report_error(e, "message_agent failed"))
                raise

            timer.mark("message_agent")
            logger.info(f"Reply timing: {timer.summary()}")

            resp = OrchestratorResponse.construct()
            resp.reply = message_result
            
            # The tools the info agent really called, and the (names only) list it could choose from.
            called = collect_tool_calls(info_message, len(messages_for_info_agent))
            tool_names = [getattr(t, "name", repr(t)) for t in all_tools]
            resp.tool_calls = [
                {"tool": call.name, "args": call.arguments, "status": call.status, "result_chars": call.result_chars}
                for call in called
            ]

            logger.info(
                f"{bot.user.name}:{resp.reply}, tools_called: {[call.name for call in called]}, action_tools_called: {action_tool_log.started}, available_tools: {tool_names}"
            )
            return resp


__all__ = ["Orchestrator"]
