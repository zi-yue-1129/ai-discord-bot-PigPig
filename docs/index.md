# PigPig Discord Bot

Talk to PigPig in Discord, catch up on a busy channel, or bring your server together around a playlist, an event, or a game.

[Invite PigPig](https://discord.com/oauth2/authorize?client_id=1208661941539704852&permissions=4292493394706417&integration_type=0&scope=bot+applications.commands){ .md-button .md-button--primary }
[Self-host with Docker](docker.md){ .md-button }
[繁體中文](https://github.com/zi-yue-1129/ai-discord-bot-PigPig/blob/main/README_zh-TW.md){ .md-button }

![Three PigPig v3.9.0 workflows: private catch-up, event rescheduling, and shared music](assets/showcase/pigpig-v39-en.svg)

[Open the full-size illustration](assets/showcase/pigpig-v39-en.svg) · *Based on v3.9.0; not live Discord screenshots.*

## What you can do

<div class="grid cards" markdown="1">

-   :material-chat-outline:{ .lg .middle } __Chat with context__

    Mention PigPig or reply to it. Ask about images, replies, forwarded messages, stickers, and supported text or code attachments. Connected to Gemini, OpenAI, Anthropic, or a compatible self-hosted model, PigPig can also use tools for [search](cogs/internet_search.md) and [image generation](cogs/gen_img.md).

-   :material-text-box-search-outline:{ .lg .middle } __Catch up without posting to the channel__

    Run `/missed` to see what happened since you last spoke in a channel. Right-click a message to translate or explain it, set yourself a reminder, or summarize from that point. These entry points return private responses; an @mention reply is visible in the channel. [Summaries](cogs/summarizer.md)

-   :material-music-note:{ .lg .middle } __Play music together__

    Queue songs, use shared playlists and synced lyrics, or apply playback effects. Mixed video-and-playlist links start with the linked video; volume normalization is on by default, and `/music top` shows popular plays. [Music commands](cogs/music_commands.md)

-   :material-calendar-star:{ .lg .middle } __Make plans with your server__

    Create or reschedule events, sync eligible events to Discord's event list when enabled, or start an event from a restaurant card. Admins can set up welcome messages, birthdays, weekly recaps, and event sync in `/setup`. [Events](cogs/events.md) · [Community](cogs/community.md)

-   :material-gamepad-variant-outline:{ .lg .middle } __Play, collect quotes, and earn achievements__

    Run quizzes, guess songs, or play a word-chain game. If admins enable the Hall of Fame, starred messages can become server quotes for a “who said this?” round. [Games](cogs/games.md) · [Quotes](cogs/quotes.md) · [Achievements](cogs/leaderboard.md)

-   :material-memory:{ .lg .middle } __Remember what matters__

    When long-term memory is configured and enabled, use semantic recall and server knowledge to pick up earlier conversations. Server and channel prompts can give different spaces different behavior. [Memory](llm/memory/index.md) · [System prompts](cogs/system_prompt_manager.md)

</div>

## Run or maintain an instance

- [Docker deployment](docker.md): choose whether to enable long-term memory before first startup.
- [Backups and log cleanup](backup.md): scheduled backups and maintenance for a self-hosted instance.
- [LLM architecture](llm/index.md) and [all features](cogs/index.md): model routing, tools, and developer references.
- [Release notes](https://github.com/zi-yue-1129/ai-discord-bot-PigPig/releases) · [Support Discord](https://discord.gg/BvP64mqKzR) · [Privacy Policy](PRIVACY_POLICY.md) · [Terms of Service](TERMS_OF_SERVICE.md)
