import asyncio
import re
from datetime import datetime
from types import SimpleNamespace
from typing import Any, Awaitable, Callable, List, Optional, Set
from addons.rate_limiter import format_wait
from addons.logging import get_logger
from addons.visibility import audience_can_read

import discord
from discord.ext import commands
from discord import app_commands
from langchain.agents import create_agent
from langchain_core.messages import HumanMessage, AIMessage
from langchain.agents.middleware import ModelCallLimitMiddleware

from function import func
from llm.model_manager import ModelManager
from llm.utils.model_init import create_model_instance
from llm.utils.message_content import readable_text
from .language_manager import LanguageManager

log = get_logger(source=__name__, server_id="system")

# Bounds on one summary: messages read and time the model gets.
MAX_SUMMARY_MESSAGES = 500
SUMMARY_TIMEOUT_SECONDS = 120
# Summaries and message explanations asked from menus run at most this many at a time.
MODEL_SLOTS = asyncio.Semaphore(3)


def hidden_authors(bot: Any, guild_id: Optional[int]) -> Optional[Set[int]]:
    """The members of the server who hid themselves with ``/leaderboard optout``: what they wrote
    is not summarized. None when the list cannot be read; then nobody's messages are used."""
    if guild_id is None:  # a direct message: nobody opted out of a conversation with the bot
        return set()
    from llm.tools.user_stats import hidden_member_ids

    return hidden_member_ids(SimpleNamespace(bot=bot), guild_id)


class SummarizerCog(commands.Cog):
    """Cog for conversation summarization using AI with source mapping and character limits."""

    # Read by llm.self_knowledge. Also names the right-click menus, which are not slash commands.
    GUIDE_NOTES = (
        "Right-clicking (or long-pressing) a message and choosing Apps gives: Remind me (about that message), "
        "Translate or explain, and Summarize from here. Only the person who chose it sees the answer. "
        "/missed summarizes, only for the asker, what was said since their last message in the channel."
    )

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.MAX_CHAR_COUNT = 15000
        self.EMBED_DESC_LIMIT = 4000
        self.lang_manager: Optional[LanguageManager] = None

    async def cog_load(self):
        """Initialize LanguageManager when the cog is loaded."""
        self.lang_manager = LanguageManager.get_instance(self.bot)

    def _split_text_robustly(self, text: str):
        """
        Split long text into multiple chunks safely, handling exceptionally long single lines.
        """
        limit = self.EMBED_DESC_LIMIT
        final_chunks = []
        current_chunk = ""
        safe_lines = []
        for line in text.split('\n'):
            if len(line) > limit:
                start = 0
                while start < len(line):
                    end = start + limit
                    safe_lines.append(line[start:end])
                    start = end
            else:
                safe_lines.append(line)
        for line in safe_lines:
            if len(current_chunk) + len(line) + 1 > limit:
                if current_chunk:
                    final_chunks.append(current_chunk)
                current_chunk = line
            else:
                current_chunk = "\n".join([current_chunk, line]) if current_chunk else line
        if current_chunk:
            final_chunks.append(current_chunk)
        return final_chunks if final_chunks else [""]

    @app_commands.command(name="summarize", description="Summarize channel conversation with source tagging.")
    @app_commands.describe(
        limit="Maximum number of messages to search (default 100)",
        persona="Set AI's persona for the summary (e.g., A professional clerk)",
        only_me="Whether only you can see this summary (default False)"
    )
    async def summarize(self, interaction: discord.Interaction, limit: int = 100, persona: Optional[str] = None, only_me: bool = False) -> None:
        """Analyze and summarize recent channel conversation history using an AI agent."""
        limit = max(1, min(limit, MAX_SUMMARY_MESSAGES))

        async def collect() -> List[Any]:
            return [msg async for msg in interaction.channel.history(limit=limit)]

        await run_summary(self, interaction, collect, limit=limit, persona=persona, ephemeral=only_me)

    @app_commands.command(name="missed", description="Summarize what was said here since your last message")
    async def missed(self, interaction: discord.Interaction) -> None:
        """Summarizes, for the asker only, the channel since the last message they wrote in it."""
        found = {"own": False}

        async def collect() -> List[Any]:
            newer: List[Any] = []
            async for msg in interaction.channel.history(limit=MAX_SUMMARY_MESSAGES):
                if msg.author.id == interaction.user.id:
                    found["own"] = True
                    break
                newer.append(msg)
            return newer

        await run_summary(
            self, interaction, collect, limit=MAX_SUMMARY_MESSAGES, ephemeral=True, since=found,
        )

    async def summarize_from(self, interaction: discord.Interaction, start: discord.Message) -> None:
        """Summarizes, for the asker only, from ``start`` (included) to now."""

        async def collect() -> List[Any]:
            return [
                msg async for msg in interaction.channel.history(
                    limit=MAX_SUMMARY_MESSAGES, after=discord.Object(id=start.id - 1), oldest_first=False,
                )
            ]

        await run_summary(self, interaction, collect, limit=MAX_SUMMARY_MESSAGES, ephemeral=True)


def _can_read_history(interaction: Any) -> bool:
    """Whether the asker may read this channel's history (a summary would retell it to them)."""
    permissions = getattr(interaction, "permissions", None)
    return permissions is None or bool(permissions.read_message_history)


def _viewers_can_read_history(channel: Any) -> bool:
    """Whether everyone who can see ``channel`` can read its history, so a public summary tells nobody more."""
    if audience_can_read(channel):
        return True
    base = getattr(channel, "parent", None) or channel
    guild = getattr(base, "guild", None)
    if guild is None:
        return False
    for member in guild.members:
        permissions = base.permissions_for(member)
        if not member.bot and permissions.view_channel and not permissions.read_message_history:
            return False
    return True


async def run_summary(
    cog: Any,
    interaction: discord.Interaction,
    collect: Callable[[], Awaitable[List[Any]]],
    *,
    limit: int,
    persona: Optional[str] = None,
    ephemeral: bool = False,
    since: Optional[dict] = None,
) -> None:
    """Summarizes the messages ``collect`` returns (newest first) and answers ``interaction``.

    Args:
        cog: The SummarizerCog (language, bot and size limits).
        collect: Reads the messages; it runs after the interaction is deferred.
        limit: The most messages searched, for the footer.
        persona: Optional voice for the summary.
        ephemeral: Whether only the asker sees the answer.
        since: For /missed: ``{"own": bool}``, set by ``collect`` to whether it stopped at the
            asker's own last message. None for the other summaries.
    """
    guild_id = str(interaction.guild_id) if interaction.guild_id else "0"
    
    def text_of(key: str, default: str, *, group: str = "responses", **kwargs: Any) -> str:
        if not cog.lang_manager:
            return default
        return cog.lang_manager.translate(guild_id, "commands", "summarize", group, key, **kwargs)

    if not _can_read_history(interaction):
        await interaction.response.send_message(
            text_of("no_permission", "❌ You can't read this channel's message history."), ephemeral=True
        )
        return

    # A summary is a model call over many messages, so it counts like a chat message.
    limiter = getattr(cog.bot, "rate_limiter", None)
    retry_after, use = limiter.take("chat", interaction.user.id, interaction.guild_id) if limiter else (0, None)
    if retry_after:
        wait = format_wait(retry_after)
        text = (
            cog.lang_manager.translate(guild_id, "errors", "rate_limited", retry_after=wait)
            if cog.lang_manager else f"⏳ You're going a bit fast. Try again in {wait}s."
        )
        await interaction.response.send_message(text, ephemeral=True)
        return

    # A public summary would retell the history to members who see the channel but not its history.
    ephemeral = ephemeral or not await asyncio.to_thread(_viewers_can_read_history, interaction.channel)
    await interaction.response.defer(ephemeral=ephemeral, thinking=True)
    summary_sent = False
    model_called = False

    try:
        log.info(f"Starting message fetch for channel {interaction.channel.name if hasattr(interaction.channel, 'name') else 'unknown'}, limit: {limit}.")
        history = await collect()
        if since is not None and not history:
            await interaction.followup.send(
                text_of("nothing_missed", "You haven't missed anything since your last message."), ephemeral=True
            )
            return
        hidden = await asyncio.to_thread(hidden_authors, cog.bot, interaction.guild_id)
        dialogue_history_reversed = []
        source_mapping = {}
        current_char_count = 0
        cut_short = len(history) >= limit
        human_msg_count = 0  # Only count messages from human users

        for msg in history:  # Iterate from newest to oldest
            content = readable_text(msg)
            if not content:  # Skip messages with no text content (e.g., embeds only)
                continue

            formatted_content = ""
            timestamp = msg.created_at.strftime('%Y-%m-%d %H:%M')

            if msg.author.bot:
                # Concise placeholder for bot messages
                formatted_content = f"({timestamp}) [Bot @{msg.author.display_name}'s message]"
                # Bots as AIMessage for context
                dialogue_history_reversed.append(AIMessage(content=formatted_content))
            else:
                if hidden is None or msg.author.id in hidden:
                    continue  # a hidden member's words are not retold (nor, unreadable list, anyone's)
                # Detailed format for human messages with MSG-ID
                human_msg_count += 1
                msg_id = f"MSG-{human_msg_count}"
                source_mapping[msg_id] = msg.jump_url
                formatted_content = f"[{msg_id}] ({timestamp}) {content}"
                # Humans as HumanMessage
                dialogue_history_reversed.append(HumanMessage(content=formatted_content, name=msg.author.display_name))

            # Check character count limit
            content_len = len(formatted_content)
            if current_char_count + content_len > cog.MAX_CHAR_COUNT:
                log.warning(f"Reached character limit {cog.MAX_CHAR_COUNT}. Stopping message collection.")
                cut_short = True
                break

            current_char_count += content_len

        # Reverse to chronological order (oldest to newest)
        dialogue_history = list(reversed(dialogue_history_reversed))

        if not dialogue_history or human_msg_count == 0:
            no_msg_text = cog.lang_manager.translate(guild_id, "commands", "summarize", "responses", "no_messages") if cog.lang_manager else "No messages to summarize."
            await interaction.followup.send(no_msg_text, ephemeral=True)
            return

        # Localization for AI prompt
        if cog.lang_manager:
            persona_instruction = ""
            if persona:
                persona_instruction = cog.lang_manager.translate(guild_id, "commands", "summarize", "ai", "persona_prefix", persona=persona)
            
            system_prompt_template = cog.lang_manager.translate(guild_id, "commands", "summarize", "ai", "system_prompt")
            system_prompt = system_prompt_template.replace("{persona_instruction}", persona_instruction)
            user_instruction = cog.lang_manager.translate(guild_id, "commands", "summarize", "ai", "user_instruction")
        else:
            # Fallback System Prompt (Traditional Chinese as original)
            system_prompt = f"Summarize the conversation clearly. Highlight core themes and action items. Tag sources with [MSG-ID]. {f'Persona: {persona}' if persona else ''}"
            user_instruction = "Start summary."

        log.info(f"Calling LLM for summary... (Analyzing {human_msg_count} human messages, {current_char_count} chars total)")

        # Initialize Agent
        model_name, fallback = ModelManager().get_model("summarize_model", guild_id=guild_id)
        model_instance = create_model_instance(model_name, guild_id=guild_id, max_retries=0)
        
        summarize_agent = create_agent(
            model=model_instance,
            tools=[],
            system_prompt=system_prompt,
            middleware=[
                fallback,
                ModelCallLimitMiddleware(run_limit=1, exit_behavior="end"),
            ]
        )

        # Append user instruction and ensure all messages are proper instances
        messages = dialogue_history + [HumanMessage(content=user_instruction)]

        # Invoke agent
        async with MODEL_SLOTS:
            model_called = True
            response = await asyncio.wait_for(
                summarize_agent.ainvoke({"messages": messages}), timeout=SUMMARY_TIMEOUT_SECONDS
            )

        full_summary = response["messages"][-1].content
        log.info("Summary generated, starting post-processing.")

        def replace_with_link(match):
            ids = re.findall(r'MSG-\d+', match.group(0))
            source_text = cog.lang_manager.translate(guild_id, "commands", "summarize", "embed", "source") if cog.lang_manager else "Source"
            links = [f"[[{source_text}-{msg_id.split('-')[1]}]]({source_mapping.get(msg_id)})" for msg_id in ids if source_mapping.get(msg_id)]
            return ' '.join(links) if links else match.group(0)

        processed_summary = re.sub(r'\[(MSG-\d+(?:,\s*MSG-\d+)*)\]', replace_with_link, full_summary)
        summary_chunks = cog._split_text_robustly(processed_summary)
        
        title = cog.lang_manager.translate(guild_id, "commands", "summarize", "embed", "title") if cog.lang_manager else "Conversation Summary"
        main_embed = discord.Embed(
            title=title,
            description=summary_chunks[0],
            color=discord.Color.blue(),
            timestamp=datetime.utcnow()
        )
        
        if since is not None:
            footer_text = text_of(
                "missed_footer" if since["own"] else "missed_no_own_footer",
                f"{human_msg_count} messages " + ("since your last message." if since["own"] else "(your last message was not found)."),
                group="embed", count=human_msg_count,
            )
            if cut_short and since["own"]:
                footer_text += " " + text_of("older_left_out", "Older ones are left out.", group="embed")
        elif cog.lang_manager:
            footer_text = cog.lang_manager.translate(
                guild_id, "commands", "summarize", "embed", "footer",
                count=human_msg_count, limit=limit, current=current_char_count, max=cog.MAX_CHAR_COUNT
            )
        else:
            footer_text = f"Analyzed {human_msg_count} messages. {current_char_count}/{cog.MAX_CHAR_COUNT} chars."
            
        main_embed.set_footer(text=footer_text)
        await interaction.followup.send(embed=main_embed, ephemeral=ephemeral)
        summary_sent = True
        
        if len(summary_chunks) > 1:
            log.info(f"Summary long, splitting into {len(summary_chunks)} messages.")
            for i, chunk in enumerate(summary_chunks[1:], 1):
                continuation_embed = discord.Embed(description=chunk, color=discord.Color.blue())
                if cog.lang_manager:
                    cont_footer = cog.lang_manager.translate(
                        guild_id, "commands", "summarize", "embed", "continuation_footer",
                        current=i+1, total=len(summary_chunks)
                    )
                else:
                    cont_footer = f"Summary continuation... ({i+1}/{len(summary_chunks)})"
                continuation_embed.set_footer(text=cont_footer)
                await interaction.followup.send(embed=continuation_embed, ephemeral=ephemeral)

    except discord.Forbidden:
        error_text = cog.lang_manager.translate(
            guild_id, "commands", "summarize", "responses", "bot_forbidden"
        ) if cog.lang_manager else "❌ 機器人缺少讀取此頻道或讀取訊息歷史紀錄的權限。(The bot is missing permission to read this channel or its message history.)"
        await interaction.followup.send(error_text, ephemeral=True)
    except asyncio.TimeoutError:
        error_text = cog.lang_manager.translate(
            guild_id, "commands", "summarize", "responses", "timeout"
        ) if cog.lang_manager else "⌛ The summary timed out. Try again with fewer messages."
        await interaction.followup.send(error_text, ephemeral=True)
    except Exception as e:
        # The details go to the error report; users only see the kind of failure.
        await func.report_error(e, "summarizing channel")
        error_kind = type(e).__name__
        error_text = cog.lang_manager.translate(guild_id, "commands", "summarize", "responses", "error", error=error_kind) if cog.lang_manager else f"Error: {error_kind}"
        await interaction.followup.send(error_text, ephemeral=True)
    finally:
        if not summary_sent and not model_called and limiter is not None:
            # The model was not asked (empty channel, unreadable history), so it does not cost a use.
            limiter.refund(use)


async def setup(bot: commands.Bot):
    """Set up the SummarizerCog."""
    await bot.add_cog(SummarizerCog(bot))