# Community Tools

`llm/tools/community_tools.py` lets the AI answer questions about the community features (rankings, achievements, the weekly recap, birthdays and events) and act on a few of them. `llm/tools/fun_tools.py` adds dice and the decision wheel, and `llm/tools/activity_tools.py` adds starting a game, who is playing what, and the most played songs.

The AI's answer is posted for everyone in the channel, so each tool returns only what a public post would show:

- Members who hid themselves with `/leaderboard optout` are never named, and what they did is not counted (recap numbers, event sign-ups). A hidden member asking about themselves is pointed to the private slash command. The opt-out list is read with `user_stats.hidden_member_ids()`; when it cannot be read, the leaderboard and recap answer "not available", the birthday tool answers "not available" and events are listed without counts. Tools never create a missing community database before the list was read.
- Text from a channel (channel names, quotes, words, event titles) is only used when the channel is *shareable*: every member can read it (`audience_can_read`) and it is not age-restricted (NSFW, its own or its parent's). An event in the channel the answer goes to is always listed.
- Names and other text members wrote go through `user_text()`: angle brackets are replaced, `@everyone`/`@here` are broken up, links become `[link]`, the text is cut to 100 characters and wrapped in `<<< >>>` so the model reads it as data.
- Nothing here calls a model or uses anyone's chat quota.
- Tools that act only ever act for the person talking to the bot. A step that makes someone more visible needs that person's own action, so text that tricks the model cannot undo someone's choice: showing oneself on the leaderboard again is only possible with the slash command, and a birthday is saved only when the member it is for presses Save under the question `propose_birthday` posts. Making an event needs its host to press Confirm, and joining or leaving one and deleting one's birthday need the asker to press Confirm under the question the tool posts, so text that tricks the model cannot change anything on its own.

| Tool | Group | Loaded when | Arguments | Returns |
| --- | --- | --- | --- | --- |
| `get_leaderboard` | community | LeaderboardCog is loaded | `kind`: messages, streak or games; `period`: week, month or all | The top 10, as `/leaderboard top`, and the asker's own place |
| `get_achievements` | community | LeaderboardCog is loaded | `user_id` (defaults to the asker) | Unlocked achievements with dates, locked ones with what they need |
| `hide_my_stats` | core | LeaderboardCog is loaded | none | Asks the asker to confirm, then hides them only (nothing changes without their press). Showing oneself again is only possible with `/leaderboard optout hide:False`, so text that tricks the model cannot undo someone's choice |
| `get_server_recap` | community | CommunityCog is loaded | `period`: this_week or last_week | The weekly recap's facts (messages, shareable channels, talkers, words, quote, titles; no music) |
| `get_upcoming_birthdays` | community | CommunityCog is loaded (says so when birthdays are off for the server; building the tool list reads no database) | `days`: 1 to 30 | Saved birthdays, soonest first, without hidden members, bots or leavers |
| `remove_my_birthday` | community | CommunityCog is loaded | none | Asks the asker to confirm deleting their saved birthday; the database is only read (never created) before they press Confirm, and an unreadable one answers "not available" |
| `propose_birthday` | community | CommunityCog is loaded | `month`, `day`, `user_id` (defaults to the asker) | Posts a question with Save and Decline buttons only that member can press (see [Birthdays the AI proposes](../../cogs/community.md#birthdays-the-ai-proposes)); refused for members who declined someone else's proposal, hidden members (unless they ask for themselves), bots and members who cannot see the channel |
| `list_upcoming_events` | events | EventsCog is loaded | none | Up to 10 events: number, title, Discord start timestamp, sign-up counts (without hidden members and people who left), link |
| `create_event` | events | EventsCog is loaded | `title`, `time`, `limit`, `remind_minutes` | Posts a proposal with Confirm and Cancel buttons only the asker (the host) can press; the event is made on Confirm, within 3 minutes, with the limits checked again |
| `join_event` | events | EventsCog is loaded | `event_id`, `status`: going, maybe or leave | Asks the asker to confirm signing up or out (see [the events cog](../../cogs/events.md#events-the-ai-proposes)); refused for other servers' events, started ones and events in channels they cannot read; the model's reply never repeats the title |
| `reschedule_event` | events | EventsCog is loaded | `event_id`, `time` | Asks the asker (host, or Manage Events) to confirm the new time; same checks and notices as `/event reschedule` |
| `show_hall_of_fame_quote` | community | QuotesCog is loaded | none | Posts one quote like `/quote random` (10 s per channel); the model is not told the text |
| `start_quote_guess` | community | QuotesCog is loaded | none | Asks the asker to confirm a `/quote guess` round; refused when the hall of fame is off, has fewer than 3 quotes or a round just ran |
| `read_messages_since` | core | SummarizerCog is loaded | `since`: my_last_message, replied_message, or a message ID/link | `catchup_tools.py`. Up to 500 messages / 15000 characters of this channel, without bots and hidden members; only where every viewer may read the history, since the answer is public |
| `roll_dice` | fun | always | `notation`, `reason` | Posts the roll in the channel (as `/roll`) and returns it, so the model never invents a result |
| `spin_wheel` | fun | WheelCog is loaded | `options` (2 to 20) | Spins the wheel in the channel (as `/wheel spin`), one spin per channel at a time |
| `start_server_game` | games | GamesCog is loaded | `game`: quiz, chain or guess_song; `rounds`; `homophones`; `days`; `this_channel` | Posts an offer with Start and Cancel buttons only the asker can press; the game starts on Start, with the asker as host (same checks, again on the press, and quota as `/game`) |
| `who_is_playing` | playing | PlayingCog is loaded (says so when `/community playing` is off) | none | Games being played now, most players first, naming and counting only players who can read the channel (in a private thread: its members) and are not hidden |
| `get_popular_songs` | music | the music player's play log exists | `period`: week or month; `limit` | The most played songs and their play and skip counts, counted only where everyone could hear them |

### Starting a game

The model never starts a game by itself: `start_server_game` posts an offer that pings nobody, and only the asker can press Start (others are told it is not theirs). Text that tricks the model can at most post an offer. An offer expires after 2 minutes; a host has one open offer (a new one replaces it) and a server at most 3. Pressing Start looks the asker up again and runs the `/game` checks again: they must still be allowed to read the channel (in a private thread: be in it), post in it and use commands there (in a locked or archived thread only someone who can manage threads), and the channel, the host or the music may be busy by then. A game cancelled before it ran (the cog unloaded) frees the channel and the host, and a press still being handled when the cog unloads starts nothing. Guess the song reads its song pool on a worker thread.

### Popular songs

The play log records the player's text channel and the voice channel of each play. A play is counted only when the voice channel is shareable and `@everyone` may connect to it (no overwrite denying Connect), and the text channel is shareable or is the channel the answer goes to, and not when a hidden member asked for it. Plays logged before the channels were recorded are not counted. The opt-out list, the play log and the server settings are read on worker threads without the stores' locks (`CommunityStore.read_settings`, `TasteStore._reader`), so a locked or slow database cannot stall the bot; the opt-out list is read last, so someone who hides while the tool reads is left out. The play log is in WAL mode and chart reads do not take its lock, so a slow read never holds up the player's writes. `/game guess_song` picks its songs by the same rule (see [games](../../cogs/games.md)).

### The recap

Everything in the AI's recap is counted only in shareable channels (everyone can read them and they are not NSFW) and without hidden members, and is read again on every answer:

- Message totals (this week and last week), the most talkative members and the talker, night owl and funniest titles count only shareable channels. Activity in private or NSFW channels is neither counted nor rewarded.
- Busiest channels leave out hidden members' messages.
- Nothing about music (song of the week, DJ title): only the weekly post has them.
- Words and emojis are only kept per channel, not per member, so they are shown only while nobody on the server is hidden.
- The quote of the week is the only part that is reused (for 10 minutes per server and period, since finding it fetches messages); its author and channel are checked again on every answer.

The opt-out list is read before anything that could create the community database (`get_settings` does), and again after the last await: if someone hid themselves meanwhile, or a counted channel stopped being shareable, the tool answers "not available". The weekly post's "missing regulars" are left out: a member's last message may be in a private channel, so the list would tell.

Groups are explained in [the tools factory](../tools_factory.md#tool-groups).

### Known limits (accepted)

- The community database is in WAL mode, so reads and writes do not wait for each other in SQLite, and reads do not take `CommunityStore`'s lock. Writes still run one at a time: a write on the event loop waits while another write holds the database (up to 10 seconds for each write ahead of it, plus its own 10). Where the file cannot be switched to WAL (some network file systems) the store logs a warning and keeps the rollback journal, where a read can wait for a write for up to 5 seconds; an opt-out list that cannot be read by then counts as unreadable.
- The opt-out list is read last, but on a worker thread: someone who hides in the moment between that read and the answer going out can still be named once. Closing that gap would mean reading the list on the event loop (blocking), the same trade-off as the last check before posting in #379.
