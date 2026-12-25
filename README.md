<div align="center">

<img src="docs/assets/logo.png" width="170" alt="PigPig, a pig with a backpack">

<h1><img height="72" src="https://art.maximjsx.com/api/heading?text=PigPig&font=lilita&colors=e8739a,d9557f&style=solid&size=80" alt="PigPig"></h1>

**A Discord bot you can talk to. It sees pictures, plays music and remembers your server.**

English | [繁體中文](README_zh-TW.md)

[![Release](https://img.shields.io/github/v/release/zi-yue-1129/ai-discord-bot-PigPig?color=d9557f)](https://github.com/zi-yue-1129/ai-discord-bot-PigPig/releases)
[![Python](https://img.shields.io/badge/Python-3.11%2B-4fa88f?logo=python&logoColor=white)](https://www.python.org/downloads/)
[![Support server](https://img.shields.io/discord/1212823415204085770?label=support&logo=discord&logoColor=white&color=5865f2)](https://discord.gg/BvP64mqKzR)
[![License](https://img.shields.io/badge/license-MIT-4fa88f)](LICENSE)

<a href="https://discord.com/oauth2/authorize?client_id=1208661941539704852&permissions=4292493394706417&integration_type=0&scope=bot+applications.commands"><img height="48" src="https://art.maximjsx.com/api/button?text=Invite%20PigPig&color=d9557f&look=raised&icon=chat" alt="Invite PigPig to your server"></a>

[Documentation](https://zi-yue-1129.github.io/ai-discord-bot-PigPig/) | [Host it yourself](#host-it-yourself) | [Commands](#commands) | [Terms](docs/TERMS_OF_SERVICE.md) | [Privacy](docs/PRIVACY_POLICY.md)

</div>

Mention PigPig or reply to it and it answers. It can use Gemini, OpenAI and Anthropic models or models you run yourself, and it picks the right tool on its own: searching the web, making an image, setting a reminder or playing a song.

| Ask about a picture | Get a lunch idea |
|---|---|
| ![PigPig reads a Taipei metro map](readmeimg/image-4.png) | ![PigPig recommends a restaurant](readmeimg/image.png) |

| Have an image made | Show it a receipt | Find a video |
|---|---|---|
| ![An image PigPig made](readmeimg/image-1.png) | ![PigPig reads a receipt](readmeimg/image-2.png) | ![PigPig finds a video](readmeimg/image-3.png) |

## How it answers

```mermaid
flowchart LR
    U["Your message<br/>text or image"] --> P["PigPig"]
    M[("Memory<br/>people, past talks,<br/>server knowledge")] --> P
    S["Server and channel<br/>system prompt"] --> P
    P --> T{"Needs a tool?"}
    T -->|yes| K["Search, image, music,<br/>reminder, math"]
    K --> P
    T -->|no| A["Answer"]
```

Conversations are summarized and stored so PigPig finds them again by meaning, not by exact words. You can turn that off in `memory.yaml`.

## Commands

| Area | Commands | Docs |
|---|---|---|
| Music from YouTube, SoundCloud and Spotify links, with effects, lyrics, playlists, a DJ role and 24/7 mode | `/play` `/music` `/queue` `/playlist` `/filter` `/mode` `/shuffle` `/music_settings` | [Music](docs/cogs/music_commands.md) |
| Memory of people, conversations and the server | `/memory` `/knowledge` `/search_episodic_memory` | [Memory](docs/cogs/memory_commands.md) |
| Web, YouTube and restaurant search | `/internet_search` | [Search](docs/cogs/internet_search.md), [restaurants](docs/cogs/eat/index.md) |
| Making and editing images | `/generate_image` | [Images](docs/cogs/gen_img.md) |
| Stories you write together with the bot | `/story` | [Story](docs/cogs/story_manager.md) |
| Games, a wheel to decide, quotes and rankings | `/game` `/wheel` `/quote` `/leaderboard` `/profile` `/achievements` | [Games](docs/cogs/games.md), [wheel](docs/cogs/wheel.md), [quotes](docs/cogs/quotes.md), [rankings](docs/cogs/leaderboard.md) |
| Events, birthdays, welcomes and weekly recaps | `/event` `/birthday` `/community` | [Events](docs/cogs/events.md), [community](docs/cogs/community.md) |
| Reminders and schedules | `/remind` `/reminders` `/upload_schedule` `/query_schedule` `/update_schedule` | [Reminders](docs/cogs/remind.md), [schedules](docs/cogs/schedule.md) |
| Summaries and GIFs | `/summarize` `/search_gif` | [Summaries](docs/cogs/summarizer.md), [GIFs](docs/cogs/gif_tools.md) |

| For admins | Commands | Docs |
|---|---|---|
| Guided setup | `/setup` | |
| Personality per server or channel | `/system_prompt` | [System prompt](docs/cogs/system_prompt_manager.md) |
| Where the bot may talk | `/set_server_mode` `/set_channel_mode` `/auto_response` | [Channels](docs/cogs/channel_manager.md) |
| Language | `/set_language` `/current_language` | [Languages](docs/cogs/language_manager.md) |
| Updates, for the bot owner | `/update_check` `/update_now` | [Updates](docs/cogs/update_manager.md) |

`/help` lists everything and `/botinfo` shows version, uptime and status.

<details>
<summary>What the features do in detail</summary>

- **[Memory](docs/cogs/memory/index.md):** conversations are kept for the long term, and semantic search finds the parts that fit your question.
- **[Music](docs/cogs/music_lib/index.md):** requests, a queue and playback modes, seeking, effects such as nightcore, 8D and karaoke, synced lyrics, personal and server playlists, vote skipping and a channel for song requests.
- **[Story](docs/cogs/story_manager.md):** several AI agents write the story together and react to what the players do.
- **[Restaurants](docs/cogs/eat/index.md):** learns what your server likes from ratings and feedback.
- **[Images](docs/cogs/gen_img.md):** makes new pictures from a text and changes existing ones on request.
- **[Search](docs/cogs/internet_search.md):** searches the web, images and YouTube, or reads the content of a URL.
- **[System prompt](docs/cogs/system_prompt_manager.md):** three levels that inherit from each other, so a channel can differ from its server.
- **[Reminders](docs/cogs/remind.md):** for you or for others, with times such as "in 10 minutes" or a date.
- **[Schedules](docs/cogs/schedule.md):** upload a YAML file, then ask about it or change it in plain language.
- **[Channels](docs/cogs/channel_manager.md):** a rule for the whole server, with exceptions per channel.
- **[Summaries](docs/cogs/summarizer.md):** name the messages they are based on, and you can set the limit.
- **[Math](docs/cogs/math.md):** a tool the bot uses itself, it calculates with `sympy`.
- **[Updates](docs/cogs/update_manager.md):** checks GitHub, installs new versions and shows the progress.

</details>

## Host it yourself

### With Docker

You need Docker and a bot token from the [Discord Developer Portal](https://discord.com/developers/applications).

```bash
git clone https://github.com/zi-yue-1129/ai-discord-bot-PigPig.git
cd ai-discord-bot-PigPig
cp ".env Example" .env             # fill in the values below
docker network create pigpig-net   # shared with Qdrant, Ollama or vLLM containers
docker compose up -d --build
```

The dashboard is on port 8000. More in the [Docker guide](docs/docker.md).

<details>
<summary>Without Docker</summary>

You need Python 3.11 or newer and [FFmpeg](https://ffmpeg.org/) for music.

| System | FFmpeg |
|---|---|
| Ubuntu, Debian | `sudo apt update && sudo apt install ffmpeg` |
| CentOS, RHEL | `sudo yum install epel-release && sudo yum install ffmpeg` |
| macOS | `brew install ffmpeg` |
| Windows | [Windows builds](https://www.gyan.dev/ffmpeg/builds/) |

```bash
pip install -r requirements.txt
cp ".env Example" .env
python main.py
```

</details>

### Settings in `.env`

| Variable | Required | What it is |
|---|---|---|
| `TOKEN` | Yes | Bot token from the Developer Portal |
| `CLIENT_ID` | Yes | Client ID of the bot |
| `CLIENT_SECRET_ID` | Yes | Client secret, used to log in to the dashboard with Discord |
| `DASHBOARD_SECRET_KEY` | Yes | Random secret that signs the dashboard logins |
| `BOT_OWNER_ID` | Yes | Your Discord user ID, needed for owner commands and updates |
| `BUG_REPORT_CHANNEL_ID` | No | Channel for error messages and bug reports |
| `GOOGLE_API_KEY` | No | Gemini models, from [Google AI Studio](https://aistudio.google.com/) |
| `OPENAI_API_KEY` | No | OpenAI models, from the [OpenAI platform](https://platform.openai.com/) |
| `ANTHROPIC_API_KEY` | No | Claude models, from [Anthropic](https://www.anthropic.com/) |
| `VLLM_API_KEY` | No | Key of your own vLLM servers |
| `VECTOR_STORE_API_KEY` | No | Key for a cloud vector database such as Qdrant |
| `CONFIG_ROOT` | No | Folder with your config files, `./base_configs` if it is not set |
| `VITE_API_BASE_URL` | No | Public address of the backend when the dashboard is hosted somewhere else |

Create the dashboard secret with:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(64))"
```

### Config files

The YAML files in [`base_configs`](base_configs) hold the defaults. Copy the folder, change your copy and point `CONFIG_ROOT` to it.

| File | What you set there |
|---|---|
| `base.yaml` | Dashboard port, usage limits, reminders, automatic replies |
| `llm.yaml` | Which models are used, and in which order |
| `memory.yaml` | Long-term memory. `enabled: false` turns it off, `procedural_cache_ttl` is how many seconds user data stays cached: higher means fewer database reads, lower means fresher data |
| `music.yaml`, `attachments.yaml`, `update.yaml` | Music, files in messages, automatic updates |

Memory uses a vector database. Its address and other options are in `memory.yaml`, and a cloud database also needs `VECTOR_STORE_API_KEY`. See the [Qdrant documentation](https://qdrant.tech/documentation/) for running one locally or in the cloud. The bot can update itself from GitHub, with a backup and a rollback.

## For developers

| Part | Docs |
|---|---|
| Language models, tools and answers | [docs/llm](docs/llm/index.md) |
| Features, one cog each | [docs/cogs](docs/cogs/index.md) |
| Memory | [docs/cogs/memory](docs/cogs/memory/index.md) |
| Music player | [docs/cogs/music_lib](docs/cogs/music_lib/index.md) |
| Stories | [docs/cogs/story_manager.md](docs/cogs/story_manager.md) |
| System prompts | [docs/cogs/system_prompt_manager.md](docs/cogs/system_prompt_manager.md) |
| Restaurant search | [docs/cogs/eat](docs/cogs/eat/index.md) |
| Updates and other system parts | [docs/addons](docs/addons/update/index.md) |

## Support

Ask on the [support server](https://discord.gg/BvP64mqKzR) or write to james911129@gmail.com. Using the bot means accepting the [terms of service](docs/TERMS_OF_SERVICE.md), the [privacy policy](docs/PRIVACY_POLICY.md) explains what is stored.

<div align="center">
<sub><a href="LICENSE">MIT</a></sub>
</div>
