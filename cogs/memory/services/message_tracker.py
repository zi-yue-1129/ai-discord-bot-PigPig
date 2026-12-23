"""Tracks channel messages and schedules incremental memory summarization."""

import asyncio
import discord
import logging
import time
from typing import TYPE_CHECKING, Optional, Union

from function import func
from addons.settings import MemoryConfig
from datetime import datetime

from cogs.memory.interfaces.storage_interface import StorageInterface
from cogs.memory.services.event_summarization_service import EventSummarizationService, EventSummary
from cogs.memory.services.vectorization_service import VectorizationService

if TYPE_CHECKING:
    from bot import PigPig as Bot

logger = logging.getLogger(__name__)

def discord_id_to_unix_timestamp(message_id: int) -> float:
    """
    Convert Discord message ID to Unix timestamp in milliseconds.
    
    Args:
        message_id (int): The Discord message ID
        
    Returns:
        float: The Unix timestamp in milliseconds when the message was created
    """
    DISCORD_EPOCH = 1420070400000  # Discord epoch in milliseconds
    return ((message_id >> 22) + DISCORD_EPOCH) / 1000

class MessageTracker:
    """
    Tracks new messages in channels for the memory system.
    """

    def __init__(self, bot: 'Bot', storage: 'StorageInterface', settings: MemoryConfig) -> None:
        """
        Initializes the MessageTracker.

        Args:
            bot (Bot): The bot instance.
            storage (StorageInterface): The storage backend implementing storage operations.
            settings (MemoryConfig): The settings instance.
        """
        self.bot = bot
        self.storage = storage
        self.settings = settings
        self._pending_message_count = 0
        self._processing_tasks = {}
        # Channels whose summarization has left the debounce wait and is running.
        # A new message must not cancel such a pass: the state is only written at
        # its end, so every cancel throws the whole LLM call away.
        self._running_channels = set()
        # Global semaphore to limit concurrent background memory processing
        concurrency = getattr(self.settings, "processing_concurrency", 1)
        self._processing_semaphore = asyncio.Semaphore(concurrency)
        self._active_summarization_task = None
        self._channels = {}
        # Channels writing their memories: that must finish together with the state update,
        # or the same messages are summarized and stored a second time.
        self._committing = set()
        # How often each channel's running pass was interrupted since it last finished.
        self._interrupts = {}
        self._state_locks = {}
        # How often each channel's waiting pass was restarted by a new message there.
        self._debounces = {}
        # Per channel: failures in a row, when the first one was, and when to try again.
        self._failures = {}
        self._first_failure = {}
        self._retry_at = {}
        # Smaller batch sizes of channels whose full batch cannot be summarized.
        self._batch_limits = {}
        # When any channel was last summarized, which tells a bad batch from a model outage.
        self._last_success = None

    def _state_lock(self, channel_id: int) -> asyncio.Lock:
        """Lock ordering reads and writes of one channel's memory state."""
        return self._state_locks.setdefault(channel_id, asyncio.Lock())

    async def track_message(self, message: discord.Message) -> None:
        """
        Tracks a message, adding it to the pending list if it's not from a bot
        and not in an excluded channel. Also updates channel memory state.

        Args:
            message (discord.Message): The message to track.
        """
        if message.author.bot:
            return

        try:
            # Update channel memory state
            channel_id = message.channel.id
            async with self._state_lock(channel_id):
                channel_state = await self.storage.get_channel_memory_state(channel_id)
                if channel_state is None:
                    # Initialize new channel state
                    await self.storage.update_channel_memory_state(
                        channel_id,
                        1,
                        message.id,
                        last_summary_timestamp=message.created_at.timestamp()
                    )
                else:
                    new_message_count = channel_state['message_count'] + 1
                    await self.storage.update_channel_memory_state(channel_id, new_message_count, channel_state['start_message_id'])

            if channel_state is not None:
                # Check if message threshold is reached
                if new_message_count >= self.settings.message_threshold:
                    # Log threshold reached and trigger async task
                    logger.info(f"Message threshold reached for channel {channel_id} (count: {new_message_count}), triggering memory processing")
                    # Ensure channel is a valid messageable channel before passing to _schedule_processing
                    if isinstance(message.channel, (discord.TextChannel, discord.VoiceChannel, discord.StageChannel, discord.Thread)):
                        self._schedule_processing(message.channel)
                    else:
                        logger.warning(f"Skipping memory processing for unsupported channel {channel_id}")
                else:
                    # Check time threshold
                    last_summary_timestamp = channel_state.get('last_summary_timestamp', 0.0)
                    current_time = message.created_at.timestamp()
                    # Default time threshold: 1 hour (3600 seconds) if not in settings
                    time_threshold = getattr(self.settings, 'time_threshold', 3600)
                    
                    if current_time - last_summary_timestamp > time_threshold and new_message_count > 0:
                         logger.info(f"Time threshold reached for channel {channel_id} (last: {last_summary_timestamp}), triggering memory processing")
                         if isinstance(message.channel, (discord.TextChannel, discord.VoiceChannel, discord.StageChannel, discord.Thread)):
                            self._schedule_processing(message.channel)
                
        except Exception as e:
            await func.report_error(e, f"Failed to track message {message.id}")

    def _schedule_processing(
        self, channel: Union[discord.TextChannel, discord.VoiceChannel, discord.StageChannel, discord.Thread]
    ) -> None:
        """
        Schedules channel memory processing with a debounce delay.
        This prevents the background LLM task from competing with 
        the immediate reply generation triggered just after this.

        A pass that is already running is left alone. The thresholds stay true
        until that pass writes its state, so in an active channel every message
        would otherwise cancel the pass and restart it 30 seconds later, and the
        summary would never finish.
        """
        channel_id = channel.id

        if channel_id in self._running_channels:
            logger.debug(f"Memory processing already running for channel {channel_id}, not rescheduling")
            return
        if time.monotonic() < self._retry_at.get(channel_id, 0.0):
            logger.debug(f"Memory processing of channel {channel_id} failed recently, waiting before the next try")
            return

        # Cancel any existing pending (still debouncing) task for this channel
        if channel_id in self._processing_tasks and not self._processing_tasks[channel_id].done():
            if self._debounces.get(channel_id, 0) >= self.MAX_DEBOUNCES:
                return
            self._debounces[channel_id] = self._debounces.get(channel_id, 0) + 1
            self._processing_tasks[channel_id].cancel()

        self._start_delayed_processing(channel)

    def _start_delayed_processing(
        self, channel: Union[discord.TextChannel, discord.VoiceChannel, discord.StageChannel, discord.Thread]
    ) -> None:
        """Creates the debounced background task for a channel without cancelling anything."""
        channel_id = channel.id
        self._channels[channel_id] = channel

        async def delayed_process() -> None:
            """Wait for the debounce delay before running a memory pass."""
            try:
                # Wait for inactivity before starting background LLM
                delay = getattr(self.settings, "processing_delay", 30.0)
                await asyncio.sleep(delay)
                
                # Limit global concurrent memory processing tasks across all channels
                async with self._processing_semaphore:
                    self._running_channels.add(channel_id)
                    self._debounces.pop(channel_id, None)
                    try:
                        await self._process_channel_memory(channel)
                    finally:
                        self._running_channels.discard(channel_id)
            except asyncio.CancelledError:
                logger.debug("Memory pass cancelled for channel %s", channel_id)
                return
            except Exception:
                # A later message can schedule another pass for this channel.
                logger.error("Error in delayed memory processing for channel %s", channel_id, exc_info=True)
                
        # Schedule the new task
        self._processing_tasks[channel_id] = asyncio.create_task(delayed_process())

    # After this many interrupted runs a channel's pass is left to finish, so constant
    # chatting elsewhere cannot postpone it forever.
    MAX_INTERRUPTS = 3
    # After this many new messages a waiting pass is no longer restarted, so a channel that is
    # never quiet for the whole delay is still summarized.
    MAX_DEBOUNCES = 10
    # Wait after a failed pass; doubles with every further failure up to the maximum.
    RETRY_DELAY = 60.0
    MAX_RETRY_DELAY = 3600.0
    # Messages that fail for this long even on their own are given up on.
    GIVE_UP_AFTER = 86400.0

    def interrupt_all(self) -> None:
        """
        Interrupts running memory processing and queues it again.
        This is called when a high-priority conversation task (handle_message) starts.

        A pass that is still waiting uses no model yet and is left alone: restarting its delay
        on every chat would postpone it for as long as the bot is busy. So is a pass that is
        already writing its memories.
        """
        for channel_id, task in list(self._processing_tasks.items()):
            if task.done() or channel_id in self._committing:
                continue
            if channel_id not in self._running_channels:
                continue
            count = self._interrupts.get(channel_id, 0)
            if count >= self.MAX_INTERRUPTS:
                continue
            self._interrupts[channel_id] = count + 1
            logger.info(f"High-priority message detected: Interrupting memory processing for channel {channel_id}.")
            self._running_channels.discard(channel_id)
            task.cancel()
            self._start_delayed_processing(self._channels[channel_id])

    async def _process_channel_memory(
        self, channel: Union[discord.TextChannel, discord.VoiceChannel, discord.StageChannel, discord.Thread]
    ) -> None:
        """
        Processes memory for a channel when threshold is reached.
        
        Args:
            channel (discord.TextChannel): The channel to process memory for.
        """
        # Register current task as the active summarization task for global interruption
        self._active_summarization_task = asyncio.current_task()
        
        try:
            logger.info(f"Processing memory for channel {channel.id}")
            
            # Get channel state
            state = await self.storage.get_channel_memory_state(channel.id)
            if not state:
                logger.error(f"No memory state found for channel {channel.id}")
                return
            
            # The state is an inclusive snowflake cursor. After a skipped message
            # it may point at a snowflake that does not correspond to a message.
            start_message_id = state["start_message_id"]
            start_message = None
            try:
                start_message = await channel.fetch_message(start_message_id)
            except discord.NotFound:
                logger.debug("Start message %s not found in channel %s", start_message_id, channel.id)
            except discord.Forbidden:
                logger.error(f"Permission denied to fetch start message {state['start_message_id']} in channel {channel.id}")
                return

            all_messages = [start_message] if start_message else []
            # Snowflakes within the same millisecond differ in their lower bits.
            # A datetime cursor would lose those distinctions.
            cursor = discord.Object(id=start_message_id if start_message else max(0, start_message_id - 1))
            full_limit = max(1, getattr(self.settings, "message_threshold", 100) * 2)
            fetch_limit = min(full_limit, self._batch_limits.get(channel.id, full_limit))
            # Fetch one extra message to tell whether the queue still needs draining.
            async for message in channel.history(
                after=cursor, limit=fetch_limit + 1 - len(all_messages), oldest_first=True
            ):
                all_messages.append(message)
            has_more = len(all_messages) > fetch_limit
            messages_to_process = all_messages[:fetch_limit]
            if not messages_to_process:
                return

            logger.info(f"Retrieved {len(messages_to_process)} messages for processing in channel {channel.id}")
            
            # Initialize EventSummarizationService
            summarization_service = EventSummarizationService(self.bot, self.settings)
            
            # Call event summarization
            # Get previous summary for context
            channel_state = await self.storage.get_channel_memory_state(channel.id)
            previous_summary = channel_state.get("last_summary_text", "") if channel_state else ""

            # Summarize events
            event_summaries = await summarization_service.summarize_events(
                messages_to_process, 
                previous_summary=previous_summary
            )
            
            if event_summaries is None:
                await self._handle_failed_batch(channel, messages_to_process, has_more)
                return

            # A one-message batch must advance beyond its only message when more
            # are available. Larger batches retain the last message as context.
            next_start_id = messages_to_process[-1].id
            if has_more and len(messages_to_process) == 1:
                next_start_id += 1

            # From here the writes and the position move together; interrupt_all waits them out.
            self._committing.add(channel.id)
            if not event_summaries:
                # Nothing worth remembering is still a finished batch.
                logger.info(f"No events summarized from {len(messages_to_process)} messages in channel {channel.id}")
                await self._advance_state(channel.id, next_start_id, None)
                self._record_success(channel.id, full_limit)
                if has_more:
                    self._start_delayed_processing(channel)
                return
            
            # Log successful retrieval of event summaries
            logger.info(f"Successfully retrieved {len(event_summaries)} event summaries from channel {channel.id}")
            
            # Initialize VectorizationService
            vector_manager = getattr(self.bot, "vector_manager", None)
            vectorization_service = VectorizationService(
                bot=self.bot,
                storage=self.storage,
                vector_manager=vector_manager,
                settings=self.settings
            )
            
            # Process event summaries through VectorizationService
            await vectorization_service.process_event_summaries(event_summaries)
            
            # Log successful submission of event summaries to VectorizationService
            logger.info(f"Successfully submitted {len(event_summaries)} event summaries from channel {channel.id} to vectorization service")
            
            # Update channel memory state for next processing cycle
            # Update channel memory state for next processing cycle
            # Combine all summaries into one text for the next context
            combined_summary = "\n".join([s.query_value for s in event_summaries])
            
            await self._advance_state(channel.id, next_start_id, combined_summary)
            self._record_success(channel.id, full_limit)
            
            # Log successful update of channel memory state
            logger.info(f"Successfully updated memory state for channel {channel.id}, new start_message_id: {messages_to_process[-1].id}")
            
            # If the number of retrieved messages equals the fetch limit, it indicates
            # that there are likely more historical messages remaining in this channel.
            # We schedule another processing cycle to automatically drain the queue.
            if has_more:
                logger.info(
                    f"Retrieved maximum batch size ({fetch_limit}) for channel {channel.id}. "
                    "More historical messages may remain. Scheduling next draining batch."
                )
                self._start_delayed_processing(channel)
            
        except asyncio.CancelledError:
            logger.info(f"Memory processing for channel {channel.id} was interrupted to prioritize user conversation.")
            # Do not re-raise; we want to exit gracefully without updating DB state
            # Next time threshold is reached, it will try again from original state.
            return
        except Exception as e:
            # Keep the cursor so the failed batch can be retried after backoff.
            logger.error("Failed to process memory for channel %s", channel.id, exc_info=True)
            self._record_failure(channel.id)
            await func.report_error(e, f"Failed to process memory for channel {channel.id}")
        finally:
            self._committing.discard(channel.id)
            # Clear active task reference if we are the one registered
            if self._active_summarization_task == asyncio.current_task():
                self._active_summarization_task = None

    def _record_failure(self, channel_id: int) -> int:
        """Notes a failed pass and sets when the channel may be tried again.

        Returns:
            How many passes of the channel have failed in a row.
        """
        failures = self._failures.get(channel_id, 0) + 1
        self._failures[channel_id] = failures
        self._first_failure.setdefault(channel_id, time.monotonic())
        delay = min(self.RETRY_DELAY * 2 ** min(failures - 1, 10), self.MAX_RETRY_DELAY)
        self._retry_at[channel_id] = time.monotonic() + delay
        return failures

    def _record_success(self, channel_id: int, full_limit: int) -> None:
        """Notes a finished pass and lets a reduced batch size grow again."""
        self._last_success = time.monotonic()
        for record in (self._failures, self._first_failure, self._retry_at):
            record.pop(channel_id, None)
        if channel_id in self._batch_limits:
            self._batch_limits[channel_id] *= 2
            if self._batch_limits[channel_id] >= full_limit:
                del self._batch_limits[channel_id]

    async def _handle_failed_batch(
        self,
        channel: Union[discord.TextChannel, discord.VoiceChannel, discord.StageChannel, discord.Thread],
        messages: list[discord.Message],
        has_more: bool,
    ) -> None:
        """Backs off after a batch could not be summarized, so it cannot block the channel forever.

        One message the model refuses, or a prompt that is too long, fails every time. From the
        second failure on the batch is halved; when a single message still fails it is skipped,
        unless nothing shows that the model works at all.

        Args:
            channel: The channel whose batch failed.
            messages: All messages passed to the summarizer, including the start message.
            has_more: Whether more messages remain beyond this batch.
        """
        channel_id = channel.id
        failures = self._record_failure(channel_id)
        first_failure = self._first_failure[channel_id]
        logger.warning(
            f"Summarizing channel {channel_id} failed ({failures} in a row); keeping the position to retry later"
        )
        if failures < 2:
            return
        size = len(messages)
        if size > 1:
            self._batch_limits[channel_id] = size // 2
            return

        model_works = self._last_success is not None and self._last_success > first_failure
        if messages and (model_works or time.monotonic() - first_failure > self.GIVE_UP_AFTER):
            logger.warning(f"Skipping message {messages[-1].id} in channel {channel_id}: it cannot be summarized")
            # One past the message, so that the next batch does not start with it again.
            await self._advance_state(channel_id, messages[-1].id + 1, None)
            self._retry_at.pop(channel_id, None)
            # The next message is only given up on after new proof that the model works.
            self._first_failure.pop(channel_id, None)
            self._failures.pop(channel_id, None)
            if has_more:
                self._start_delayed_processing(channel)

    async def _advance_state(self, channel_id: int, last_message_id: int, summary_text: Optional[str]) -> None:
        """Marks everything up to ``last_message_id`` as processed.

        Args:
            channel_id: The channel that was summarized.
            last_message_id: The newest message of the finished batch.
            summary_text: Context for the next pass, or None to keep the previous one.
        """
        async with self._state_lock(channel_id):
            await self.storage.update_channel_memory_state(
                channel_id=channel_id,
                message_count=0,
                start_message_id=last_message_id,
                last_summary_timestamp=datetime.now().timestamp(),
                last_summary_text=summary_text
            )
        self._interrupts.pop(channel_id, None)

    def get_pending_count(self) -> int:
        """
        Gets the current count of pending messages.

        Returns:
            int: The number of pending messages.
        """
        return self._pending_message_count

    def reset_pending_count(self) -> None:
        """
        Resets the pending message count to zero.
        """
        self._pending_message_count = 0
