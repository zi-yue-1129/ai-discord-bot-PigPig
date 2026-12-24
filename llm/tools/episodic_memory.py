# MIT License
# Episodic memory retrieval tools for LLM integration.
from typing import Optional, Any, List
from langchain.tools import tool

from function import func
from cogs.memory.interfaces.vector_store_interface import MemoryFragment
from addons.visibility import can_read, is_public
from llm.memory.fragment_time import describe_fragment_time, source_label
from llm.memory.privacy import hidden_in_guild_async, without_hidden_participants

# A server-wide search reads more than it tells, since what may not be repeated here is dropped afterwards.
_GLOBAL_SEARCH_K = 10


def _tellable(fragments: List[MemoryFragment], message: Any, current_channel_id: Optional[str]) -> List[MemoryFragment]:
    """The fragments that may be retold in the channel of ``message``: its own, and those of channels
    that are public and that the asker can read. A channel that cannot be checked counts as private."""
    allowed = {current_channel_id: True}
    kept = []
    for fragment in fragments:
        channel_id = str((fragment.metadata or {}).get("channel_id") or "")
        if channel_id not in allowed:
            channel = message.guild.get_channel_or_thread(int(channel_id)) if channel_id.isdigit() else None
            allowed[channel_id] = is_public(channel) and can_read(channel, message.author)
        if allowed[channel_id]:
            kept.append(fragment)
    return kept


class EpisodicMemoryTools:
    """Container for episodic memory tools bound to a runtime.

    This class provides LangChain-compatible tools that allow an LLM Agent
    to query the long-term episodic memory (semantic vector store) managed
    by the bot's VectorManager.

    Usage:
        tools = EpisodicMemoryTools(runtime).get_tools()
    """

    def __init__(self, runtime: Any):
        self.runtime = runtime
        self.logger = getattr(runtime, "logger", None)

    def _get_bot(self) -> Optional[Any]:
        """Safely retrieve the bot instance from the runtime."""
        bot = getattr(self.runtime, "bot", None)
        if not bot and self.logger:
            self.logger.error("Bot instance not found in runtime for EpisodicMemoryTools.")
        return bot

    def get_tools(self) -> List:
        """Return a list of LangChain tools (closures) bound to the runtime."""

        get_bot = self._get_bot

        @tool
        async def search_episodic_memory(
            vector_query: Optional[str] = None,
            keyword_query: Optional[str] = None,
            user_id: Optional[str] = None,
            global_search: bool = False
        ) -> str:
            """
            Search episodic memory using semantic vectors and/or keyword matching.
    
            Use `vector_query` for broad, semantic searches (e.g., "what was our last discussion
            about database optimization?"). It finds conceptually similar fragments even if the
            wording differs, so it is the better choice for a question or a sentence.

            Use `keyword_query` only for a few single topic words separated by spaces (e.g.,
            "Qdrant migration"); letter case does not matter and a fragment matches if it is tagged
            with ANY of the words. It is not a text search: do not put a user ID, a mention, a whole
            sentence or a long list of words in it, those find nothing. You can provide both
            parameters together for a hybrid search.

            If a keyword_query finds nothing, do not repeat it with a longer or reworded list of
            words: try a vector_query or answer without the memory.

            Parameters:
                vector_query (Optional[str]): Natural-language semantic query for vector search.
                keyword_query (Optional[str]): A few single topic words, space separated, no IDs or sentences.
                user_id (Optional[str]): If provided, filter memories to the specified user.
                global_search (bool): If True, search across all public channels of this server. If False, search only in current channel. Default is False.

            Returns:
                str: A human-readable, plain-text summary of matched MemoryFragment entries,
                     including content, participants, when it happened and a source label. If no
                     memories are found or an error occurs, returns an appropriate message.

                     Times are Discord timestamps such as <t:1700000000:F> and <t:1700000000:R>; copy
                     them as they are into your answer, never write them out as a UTC or other text
                     date. When you use a memory, also copy its `Source:` label as it is, e.g.
                     [[Source <t:1700000000:R>](https://discord.com/channels/...)].
            """
            bot = get_bot()
            if not bot:
                return "Error: Bot runtime is not available."

            # Ensure at least one search parameter is provided
            if not vector_query and not keyword_query:
                return "Error: Please provide at least a `vector_query` (semantic search) or `keyword_query` (exact match) to search memories."
    
            try:
                vector_manager = getattr(bot, "vector_manager", None)
                if not vector_manager:
                    return "Error: VectorManager is not available on the bot."
                
                # Get channel_id from runtime.message
                message = getattr(self.runtime, "message", None)
                if not message:
                    return "Error: Runtime message is not available."
                
                current_channel_id = str(message.channel.id) if hasattr(message, 'channel') and hasattr(message.channel, 'id') else None
                
                # A search never leaves the current server; in a DM it never leaves the conversation.
                guild = getattr(message, "guild", None)
                search_guild_id = str(guild.id) if guild is not None else None
                search_channel_id = None if (global_search and search_guild_id) else current_channel_id
                
                # Delegate to the vector store's search implementation, forwarding both
                # semantic and keyword parameters for a hybrid search when available.
                provider = getattr(getattr(getattr(bot, "orchestrator", None), "context_manager", None), "episodic_provider", None)
                generation = provider.generation(current_channel_id) if provider is not None and current_channel_id is not None else None
                fragments: List[MemoryFragment] = await vector_manager.store.search(
                    vector_query=vector_query,
                    keyword_query=keyword_query,
                    user_id=user_id,
                    channel_id=search_channel_id,
                    guild_id=search_guild_id,
                    **({"vector_k": _GLOBAL_SEARCH_K, "keyword_k": _GLOBAL_SEARCH_K} if search_channel_id is None else {}),
                )

                # The answer is posted in this channel, so a private or age-restricted one is not retold.
                if fragments and search_channel_id is None and guild is not None:
                    fragments = _tellable(fragments, message, current_channel_id)

                # What a hidden member (/leaderboard optout) said is not retold; without the list nothing is.
                if fragments and guild is not None:
                    fragments = without_hidden_participants(fragments, await hidden_in_guild_async(bot, guild.id))

                if fragments and current_channel_id is not None:
                    # The next messages of this channel still get what was found (see llm/memory/recent_recall.py).
                    if provider is not None:
                        provider.remember(current_channel_id, fragments, generation)

                if not fragments:
                    if keyword_query:
                        return (
                            "No relevant memories found. Do not retry with a longer or reworded keyword query; "
                            "try a vector_query or answer without the memory."
                        )
                    return "No relevant memories found."
    
                formatted: List[str] = []
                for frag in fragments:
                    meta = frag.metadata or {}
                    
                    # Fragments store the people who took part as ``author_ids``.
                    participants = meta.get("author_ids") or meta.get("user_ids")
                    if participants and isinstance(participants, list):
                        author = f"Users: {', '.join(map(str, participants))}"
                    else:
                        author = meta.get("author", meta.get("author_id", "Unknown"))

                    jump_url = meta.get("jump_url") or meta.get("jumpUrl")
                    fragment_id = meta.get("fragment_id", meta.get("id", "N/A"))

                    lines = [
                        f"Fragment ID: {fragment_id}",
                        f"Author: {author}",
                        f"Time: {describe_fragment_time(meta)}",
                    ]
                    if jump_url:
                        # Ready to copy into the answer: the link to the conversation and its relative time
                        lines.append(f"Source: {source_label({**meta, 'jump_url': jump_url})}")
                    lines.append(f"Summary: {frag.content}")
                    formatted.append("\n".join(lines))
    
                return "\n\n---\n\n".join(formatted)
    
            except Exception as e:
                # Consistent error reporting per project rules
                try:
                    await func.report_error(e, "search_episodic_memory failed")
                except Exception:
                    # If reporting itself fails, swallow to avoid raising in tool
                    pass
                return f"An error occurred while retrieving memories: {e}"
    
        return [search_episodic_memory]