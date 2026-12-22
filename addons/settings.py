from dataclasses import dataclass
import yaml
import asyncio
from addons.logging import get_logger
import os
import re
from typing import Any, Optional
from urllib.parse import urlsplit
from dotenv import load_dotenv

load_dotenv()
# module-level logger must be available before CONFIG_ROOT is evaluated
log = get_logger(server_id="Bot", source=__name__)
logger = log

def _load_yaml_file(path: str) -> dict:
    """Safely load a YAML file; report errors via func.report_error and return an empty dict on failure."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        return data
    except Exception as e:
        try:
            from function import func
            asyncio.create_task(func.report_error(e, "addons/settings.py/_load_yaml_file"))
        except Exception:
            logger.error(f"Failed to load YAML file ({path}): {e}")
        return {}

def _get_config_root() -> str:
    """Read CONFIG_ROOT environment variable.

    If CONFIG_ROOT is not set, report the issue via func.report_error and
    fall back to 'config' to allow startup to continue.
    """
    try:
        root = os.getenv("CONFIG_ROOT")
        if root is None:
            raise KeyError("CONFIG_ROOT environment variable not set")
        # Remove any trailing slashes for consistent joins
        return root.rstrip("/\\")
    except KeyError:
        try:
            from function import func
            asyncio.create_task(
                func.report_error(Exception("CONFIG_ROOT environment variable not set"), "addons/settings.py/_get_config_root")
            )
        except Exception:
            # fallback to module logger
            logger.warning("CONFIG_ROOT environment variable not set; defaulting to './base_configs'")
        return "./base_configs"

# Evaluate CONFIG_ROOT at module import time so the module-level config loaders
# below use the configured root directory.
CONFIG_ROOT = _get_config_root()
logger.info(f"addons.settings CONFIG_ROOT={CONFIG_ROOT}")


class BaseConfig:
    """Configuration object mapped from config/base.yaml"""

    def __init__(self, path: str = "config/base.yaml") -> None:
        self.path = path
        data = _load_yaml_file(path)
        self.prefix: str = data.get("prefix", "/")
        self.activity: list = data.get("activity", [])
        self.ipc_server: dict = data.get("ipc_server", {})
        self.version: str = data.get("version", "")
        # Per-user usage limits (see addons/rate_limiter.py); empty means the defaults apply.
        self.rate_limits: dict = data.get("rate_limits", {}) or {}
        # Tuning for unprompted replies (see AutoResponseTuning in cogs/channel_manager.py).
        self.auto_response: dict = data.get("auto_response", {}) or {}
        # Limits for community features (see CommunityLimits in cogs/community_lib/limits.py).
        self.community: dict = data.get("community", {}) or {}
        # Limits for reminders (see ReminderCog in cogs/remind.py).
        self.reminders: dict = data.get("reminders", {}) or {}
        # Nightly database backups (see BackupConfig in addons/backup.py).
        self.backup: dict = data.get("backup", {}) or {}

        # Dashboard web interface settings
        self.dashboard: dict = data.get("dashboard", {
            "enabled": True,
            "host": "0.0.0.0",
            "port": 8005,
            "cors_origins": ["http://localhost:5173"],
        })

        # Logging configuration schema (merge defaults with provided values).
        # The resulting `self.logging` is a plain dict so other modules (e.g. addons.logging_manager)
        # can shallow-merge it with their defaults.
        defaults = {
            "console": {"enabled": True, "color": True, "level": "INFO"},
            "color_map": {
                "level": {
                    "ERROR": "red",
                    "WARNING": "yellow",
                    "INFO": "green",
                    "DEBUG": "cyan",
                    "CRITICAL": "bright_red"
                },
                "source": {
                    "system": "magenta",
                    "external": "blue",
                    "server": "bright_blue"
                },
                "fields": {
                    "timestamp": "bright_black",
                    "channel": "bright_black",
                    "user": "bright_black",
                    "action": "bright_cyan",
                    "message": "white"
                }
            },
            "async": {"batch_size": 500, "flush_interval": 2.0},
            "rotation": {"policy": "daily", "compress": True, "retention_days": 300, "delete_expired": False},
            "per_level_retention": {"INFO": 300, "WARNING": 300, "ERROR": 900},
            "fsync_on_flush": False,
            "log_base_path": "logs",
            "use_emoji": False,  # Enable emoji indicators in console output
            # Per-logger overrides to reduce noise from verbose third-party libraries.
            # Example in YAML:
            # logging:
            #   third_party_levels:
            #     sqlalchemy: WARNING
            #     httpx: WARNING
            # Level of every library not listed in third_party_levels.
            "third_party_default_level": "WARNING",
            "third_party_levels": {
                # Default reduced-noise levels for common noisy third-party libraries.
                # Users can override these in their CONFIG_ROOT/base.yaml under `logging.third_party_levels`.
                "sqlalchemy": "WARNING",
                "httpx": "WARNING",
                "httpcore": "WARNING",
                "urllib3": "WARNING",
                "selenium": "WARNING",
                "WDM": "INFO",
                "discord": "INFO",
            },
        }
        
        cfg = data.get("logging", {}) or {}
        
        # Shallow merge top-level keys
        merged = {**defaults, **cfg}
        
        # Merge nested structures conservatively
        merged["console"] = {**defaults["console"], **cfg.get("console", {})}
        
        # Merge color_map with all three sub-sections: level, source, and fields
        color_map_cfg = cfg.get("color_map", {})
        merged["color_map"] = {
            "level": {**defaults["color_map"]["level"], **color_map_cfg.get("level", {})},
            "source": {**defaults["color_map"]["source"], **color_map_cfg.get("source", {})},
            "fields": {**defaults["color_map"]["fields"], **color_map_cfg.get("fields", {})},
        }
        
        merged["async"] = {**defaults["async"], **cfg.get("async", {})}
        merged["rotation"] = {**defaults["rotation"], **cfg.get("rotation", {})}
        merged["per_level_retention"] = {**defaults["per_level_retention"], **cfg.get("per_level_retention", {})}
        
        # Merge third_party_levels (dict of logger name -> level)
        merged["third_party_levels"] = {
            **defaults.get("third_party_levels", {}),
            **cfg.get("third_party_levels", {})
        }
        
        # Preserve use_emoji setting
        merged["use_emoji"] = cfg.get("use_emoji", defaults.get("use_emoji", True))

        self.logging: dict = merged


# Provider prefixes that ``init_chat_model`` and the bot's own routing already give a meaning
# ("openai:", "vllm:", ...). A named endpoint may not shadow one: the model string would then be
# sent to the endpoint's host together with the built-in provider's credentials.
_RESERVED_PROVIDER_NAMES = frozenset({
    "openai", "azure_openai", "azure_ai", "anthropic", "google_genai", "google_vertexai",
    "google_anthropic_vertex", "vertexai", "ollama", "deepseek", "vllm", "groq", "mistralai",
    "cohere", "fireworks", "together", "huggingface", "bedrock", "bedrock_converse", "xai",
    "perplexity", "nvidia", "ibm", "upstage", "litellm", "openrouter",
})
_ENDPOINT_NAME_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")
_ENV_VARIABLE_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _is_dialable_http_url(url: str) -> bool:
    """Tells whether an HTTP client could connect to ``url``.

    Args:
        url: A configured ``base_url``.

    Returns:
        True for an http(s) URL with a host, no whitespace and a numeric port (if any).
    """
    if any(character.isspace() for character in url):
        return False
    try:
        parts = urlsplit(url)
        parts.port  # Raises ValueError for a non-numeric or out-of-range port.
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.hostname)


VLLM_THINKING_ROLES = ("info", "message", "other")


def parse_vllm_thinking(raw: Any) -> dict[str, bool]:
    """Validates ``vllm_enable_thinking`` in llm.yaml.

    Args:
        raw: ``true``/``false`` for every role, or a mapping of roles (``info``: the tool
            agent, ``message``: the reply agent, ``other``: every other model call) to
            ``true``/``false``. Roles left out stay off. Missing means off.

    Returns:
        Whether thinking is on, per role. An invalid value is reported and leaves thinking off.
    """
    off = {role: False for role in VLLM_THINKING_ROLES}
    if raw is None:
        return off
    if isinstance(raw, bool):
        return {role: raw for role in VLLM_THINKING_ROLES}
    if isinstance(raw, dict) and all(
        role in VLLM_THINKING_ROLES and isinstance(value, bool) for role, value in raw.items()
    ):
        return {**off, **raw}
    logger.warning(
        f"llm.yaml vllm_enable_thinking must be true/false or a mapping of {list(VLLM_THINKING_ROLES)} "
        f"to true/false, not {raw!r}; thinking stays off"
    )
    return off


def parse_openai_endpoints(raw: Any) -> dict[str, dict[str, str]]:
    """Validates the ``openai_endpoints`` section of llm.yaml.

    Args:
        raw: The parsed YAML value. ``None`` (a key whose entries are all commented out)
            means no endpoints.

    Returns:
        A mapping of endpoint name to ``{"base_url": ..., "api_key_env": ...}``.

    Raises:
        ValueError: If the section is not a mapping, a name is malformed or shadows a
            built-in provider, or an endpoint lacks a usable ``base_url`` / ``api_key_env``.
            Failing at load keeps a typo from surfacing later as a request-time error that
            model fallback would hide.
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"llm.yaml openai_endpoints must be a mapping of names, not {type(raw).__name__}")
    endpoints: dict[str, dict[str, str]] = {}
    for name, entry in raw.items():
        if not isinstance(name, str) or not _ENDPOINT_NAME_PATTERN.fullmatch(name):
            raise ValueError(
                f"llm.yaml openai_endpoints name {name!r} must be letters, digits, '_' or '-' and start with a letter"
            )
        if name.lower() in _RESERVED_PROVIDER_NAMES:
            raise ValueError(f"llm.yaml openai_endpoints name '{name}' is a built-in provider; pick another name")
        if not isinstance(entry, dict):
            raise ValueError(f"llm.yaml openai_endpoints '{name}' must be a mapping with base_url and api_key_env")
        base_url = entry.get("base_url")
        if not isinstance(base_url, str) or not _is_dialable_http_url(base_url):
            raise ValueError(
                f"llm.yaml openai_endpoints '{name}' needs a base_url like https://host[:port]/v1"
            )
        key_variable = entry.get("api_key_env")
        if not isinstance(key_variable, str) or not _ENV_VARIABLE_PATTERN.fullmatch(key_variable):
            raise ValueError(
                f"llm.yaml openai_endpoints '{name}' needs api_key_env, the name of an environment variable"
            )
        endpoints[name] = {"base_url": base_url, "api_key_env": key_variable}
    return endpoints


class LLMConfig:
    """Configuration object mapped from config/llm.yaml"""

    def __init__(self, path: str = "config/llm.yaml") -> None:
        self.path = path
        self.data: dict = _load_yaml_file(path)
        self.model_priorities: list = self.data.get("model_priorities", [])
        self.google_search_agent: str = self.data.get("google_search_agent", "gemini-2.0-flash")
        self.vllm_url: Optional[str] = self.data.get("vllm_url", self.data.get("ollama_url", "http://localhost:11434"))
        # Gemini model that draws and edits images; an empty string turns image generation off.
        image_model = self.data.get("image_model", "gemini-3.1-flash-lite-image")
        self.image_model: str = str(image_model or "")
        # Named OpenAI-compatible servers: ``name: {base_url, api_key_env}``; a model string
        # ``name:model`` in model_priorities is served by that server.
        self.openai_endpoints: dict = parse_openai_endpoints(self.data.get("openai_endpoints"))
        # Ollama server URL (defaults to localhost:11434)
        self.ollama_url: Optional[str] = self.data.get("ollama_url", "http://localhost:11434")
        self.llm_call_timeout: float = float(self.data.get("llm_call_timeout", 60))
        # Seconds the reply model may take to stream its first token, and one tool-agent model call
        # may take, before the next model is tried. 0 leaves only llm_call_timeout.
        self.llm_first_token_timeout: float = float(self.data.get("llm_first_token_timeout", 60))
        self.info_model_call_timeout: float = float(self.data.get("info_model_call_timeout", 90))
        # Most tool calls the info agent may make for one message (repeats of an earlier round are dropped).
        self.info_agent_max_tool_calls: int = int(self.data.get("info_agent_max_tool_calls", 8))
        # How often the same tool with the same arguments may run across the rounds of one message.
        self.info_agent_max_identical_calls: int = int(self.data.get("info_agent_max_identical_calls", 2))
        # Most tokens one chat model call may generate (reasoning included); 0 means no cap.
        self.max_output_tokens: int = int(self.data.get("max_output_tokens", 8192))
        # Qwen thinking for vLLM models, per role (info / message / other); off unless set.
        self.vllm_enable_thinking: dict[str, bool] = parse_vllm_thinking(self.data.get("vllm_enable_thinking"))
        # Optional tool groups and the channels they are limited to (see llm/tools_factory.py).
        tool_groups = self.data.get("tool_groups") or {}
        if not isinstance(tool_groups, dict):
            logger.warning(
                f"llm.yaml tool_groups must be a mapping of group names, not {type(tool_groups).__name__}; ignored"
            )
            tool_groups = {}
        self.tool_groups: dict = tool_groups
        self.reasoning_optimization_prompt: str = self.data.get(
            "reasoning_optimization_prompt", 
            "\n\n[CRITICAL SYSTEM RULE]: Think efficiently and use minimal reasoning. Strict limit: keep any internal reasoning or <think> process extremely brief (under 3 sentences). Output final results and call tools immediately without extensive reflection."
        )


class UpdateConfig:
    """Configuration object mapped from config/update.yaml"""

    def __init__(self, path: str = "config/update.yaml") -> None:
        self.path = path
        data = _load_yaml_file(path)
        self.auto_update: dict = data.get("auto_update", {})
        self.security: dict = data.get("security", {})
        self.notification: dict = data.get("notification", {})
        self.restart: dict = data.get("restart", {})
        self.github: dict = data.get("github", {})

@dataclass(frozen=True)
class MusicAISettings:
    """How the AI interacts with the music player (``ai:`` block of music.yaml).

    Attributes:
        status_in_context: Add the player status to every conversation's context.
        list_queue_titles: Include the titles of upcoming songs in that status.
        max_queue_titles: How many upcoming titles to list at most.
        announce_failures: Also post a channel message when an AI music action fails.
            Off by default: music tools run in the info agent, so the reply agent sees
            the failure and reports it itself.
        start_confirm_timeout_seconds: How long ``play_music`` waits for playback
            to actually start before reporting failure; 0 disables the check.
    """

    status_in_context: bool = True
    list_queue_titles: bool = True
    max_queue_titles: int = 10
    announce_failures: bool = False
    start_confirm_timeout_seconds: float = 5.0


@dataclass(frozen=True)
class StreamingSettings:
    """First-song streaming (``streaming:`` block of music.yaml).

    When nothing is playing, the first song starts from its stream URL while the file
    downloads in the background, instead of waiting for the whole download.

    Attributes:
        enabled: Whether to stream the first song. Off restores download-then-play.
        drop_tolerance_seconds: A streamed song that ends this many seconds (or more)
            before its duration is treated as a dropped connection and resumed from
            the downloaded file.
        max_resumes: How many times one song may be resumed before giving up.
    """

    enabled: bool = True
    drop_tolerance_seconds: int = 10
    max_resumes: int = 2


@dataclass(frozen=True)
class AutoplaySettings:
    """Autoplay recommendations (``autoplay:`` block of music.yaml).

    Attributes:
        use_mix: Whether to take candidates from the YouTube Mix of the current song.
        candidate_pool: How many Mix entries to read.
        min_duration_seconds: Shorter songs are not recommended.
        max_per_author: Cap on songs by one author in one recommendation batch.
        history_size: How many recently played songs per guild are never recommended again.
        skip_penalty_window_seconds: Skipping a recommendation within this time counts against its author.
        database_path: SQLite file where each guild's taste (played, requested, skipped) is kept.
        banned_keywords: Titles containing any of these (case-insensitive) are not recommended.
    """

    use_mix: bool = True
    candidate_pool: int = 25
    min_duration_seconds: int = 60
    max_per_author: int = 2
    history_size: int = 50
    skip_penalty_window_seconds: int = 15
    database_path: str = "data/music/taste.db"
    banned_keywords: tuple = ("1 hour", "10 hours", "slowed", "nightcore", "reaction", "8d audio")

    def __post_init__(self) -> None:
        # YAML gives a list; keep the field immutable like the rest of the dataclass.
        object.__setattr__(self, "banned_keywords", tuple(self.banned_keywords))


@dataclass(frozen=True)
class SourcesSettings:
    """Where songs may come from (``sources:`` block of music.yaml).

    Attributes:
        allowed_hosts: Hosts whose links are opened by yt-dlp (subdomains included). Links to
            any other host are treated as search text.
        spotify: Whether Spotify track links are turned into a YouTube search.
        spotify_timeout_seconds: How long to wait for a Spotify page.
    """

    allowed_hosts: tuple = ("youtube.com", "youtu.be", "soundcloud.com")
    spotify: bool = True
    spotify_timeout_seconds: int = 10

    def __post_init__(self) -> None:
        # YAML gives a list; keep the field immutable like the rest of the dataclass.
        object.__setattr__(self, "allowed_hosts", tuple(str(host).lower() for host in self.allowed_hosts))


@dataclass(frozen=True)
class LibrarySettings:
    """Guild music settings and saved playlists (``library:`` block of music.yaml).

    Attributes:
        database_path: SQLite file keeping each guild's music settings and the saved playlists.
        max_playlists: How many playlists one user (or one server) may keep.
        max_playlist_tracks: How many songs one playlist may hold.
    """

    database_path: str = "data/music/music.db"
    max_playlists: int = 25
    max_playlist_tracks: int = 200


@dataclass(frozen=True)
class LyricsSettings:
    """Song lyrics (``lyrics:`` block of music.yaml).

    Attributes:
        enabled: Whether ``/music lyrics`` and the lyrics button look lyrics up.
        api_url: Base URL of the LRCLIB API (free, no key needed).
        timeout_seconds: How long to wait for the lyrics service.
        offset_seconds: Shifts the synced lyrics on the player. Negative values show every line
            later (use when the lines appear before they are sung), positive values earlier.
    """

    enabled: bool = True
    api_url: str = "https://lrclib.net/api"
    timeout_seconds: int = 10
    offset_seconds: float = 0.0


class MusicConfig:
    """Configuration object mapped from config/music.yaml"""

    def __init__(self, path: str = "config/music.yaml") -> None:
        self.path = path
        data = _load_yaml_file(path)
        self.music_temp_base: dict = data.get("music_temp_base", "temp/music")
        self.ffmpeg : dict = data.get("ffmpeg", {})
        self.youtube_cookies_path: str = data.get("youtube_cookies_path", "./data/youtube_cookies.txt")
        # Unknown keys raise TypeError so a typo in music.yaml is not silently ignored.
        self.ai: MusicAISettings = MusicAISettings(**(data.get("ai") or {}))
        self.streaming: StreamingSettings = StreamingSettings(**(data.get("streaming") or {}))
        self.autoplay: AutoplaySettings = AutoplaySettings(**(data.get("autoplay") or {}))
        self.sources: SourcesSettings = SourcesSettings(**(data.get("sources") or {}))
        self.library: LibrarySettings = LibrarySettings(**(data.get("library") or {}))
        self.lyrics: LyricsSettings = LyricsSettings(**(data.get("lyrics") or {}))

class PromptConfig:
    """Configuration object mapped from config/prompt/*.yaml"""

    def __init__(self, path: str = "config/prompt") -> None:
        self.path = path
    
    def get_system_prompt(self, agent_name: str, bot_id: int | None = None, message=None) -> str:
        """Retrieve system_prompt from agent config and apply dynamic variable replacement.
        
        Args:
            agent_name: Name of the agent.
            bot_id: Optional bot ID for {bot_id} replacement.
            message: Optional Discord message object (reserved for future use).
        
        Returns:
            Formatted system_prompt string, or empty string if not found.
        """
        try:
            from llm.prompting.manager import get_prompt_manager

            logger = get_logger(server_id="Bot", source=__name__)
            config_file = f"{self.path}/{agent_name}.yaml"
            logger.debug(f"PromptConfig.get_system_prompt: loading config_file={config_file}")

            prompt_manager = get_prompt_manager(config_file)
            # 嘗試記錄 prompt_manager 的 config_path（若有）
            try:
                pm_config_path = getattr(prompt_manager, "config_path", None)
                logger.debug(f"PromptConfig: prompt_manager.config_path={pm_config_path}")
            except Exception:
                logger.debug("PromptConfig: prompt_manager has no attribute 'config_path'")

            # 取得原始 prompt（尚未套用動態變數）
            system_prompt = prompt_manager.compose_prompt(None)
            logger.debug(f"PromptConfig.get_system_prompt: raw system_prompt={system_prompt!r}")

            # 準備可替換變數（盡可能填入已知值）
            try:
                from addons.tokens import tokens
                bot_owner_id = getattr(tokens, "bot_owner_id", 0)
            except Exception:
                bot_owner_id = 0

            try:
                # 優先從 prompt_manager 的 loader 讀取 base 配置
                config = prompt_manager.loader.load_yaml_config()
                base_cfg = config.get("base", {})
                bot_name = base_cfg.get("bot_name", "🐖🐖")
                creator = base_cfg.get("creator", "星豬")
                environment = base_cfg.get("environment", "Discord server")
            except Exception:
                bot_name = "🐖🐖"
                creator = "星豬"
                environment = "Discord server"

            # 將 bot_id 明確轉為字串以供 format 使用
            bot_id_str = str(bot_id) if bot_id is not None else "{bot_id}"

            variables = {
                "bot_id": bot_id_str,
                "bot_owner_id": bot_owner_id,
                "bot_name": bot_name,
                "creator": creator,
                "environment": environment,
            }

            logger.debug(f"PromptConfig.get_system_prompt: variables={variables!r}")

            try:
                # 嘗試獲取語言管理器（可能在某些上下文中可用）
                lang_manager = None
                guild_id = None
                
                # 嘗試從全局變數或上下文獲取語言管理器
                try:
                    import discord
                    lang_manager = None  
                    guild_id = None     
                except Exception:
                    pass 
                
                formatted = prompt_manager.builder.format_with_variables(system_prompt, variables, lang_manager, guild_id)
                logger.debug(f"PromptConfig.get_system_prompt: formatted system_prompt={formatted!r}")
                return formatted if formatted else system_prompt if system_prompt else ''
            except Exception as e:
                logger.exception(f"Formatting system_prompt failed: {e}")
                return system_prompt if system_prompt else ''

        except Exception as e:
            # 先嘗試使用現有的報錯機制
            try:
                asyncio.create_task(func.report_error(e, f"loading {agent_name} system prompt"))
            except Exception:
                # 若報錯機制不可用，記錄本地日誌以便診斷
                logger = get_logger(server_id="Bot", source=__name__)
                logger.exception(f"Error loading {agent_name} system prompt: {e}")
            return ''

class MemoryConfig:
    """Memory subsystem configuration object mapped from config/memory.yaml"""

    def __init__(self, path: str = "config/memory.yaml") -> None:
        self.path = path
        data = _load_yaml_file(path)

        # Toggle to enable/disable memory subsystem
        self.enabled: bool = bool(data.get("enabled", True))

        # Procedural memory cache TTL in seconds
        self.procedural_cache_ttl: float = float(data.get("procedural_cache_ttl", 300.0))
        self.procedural_max_cache_size: int = int(data.get("procedural_max_cache_size", 1000))
        self.knowledge_cache_ttl: float = float(data.get("knowledge_cache_ttl", 300.0))
        self.episodic_cache_ttl: float = float(data.get("episodic_cache_ttl", 300.0))
        self.knowledge_max_cache_size: int = int(data.get("knowledge_max_cache_size", 500))
        self.episodic_max_cache_size: int = int(data.get("episodic_max_cache_size", 1000))

        # Storage / vector store configuration
        self.procedural_data_path: str = data.get("procedural_data_path", "data/memory/procedural.db")
        self.episodic_data_path: str = data.get("episodic_data_path", "data/memory/episodic.db")
        self.vector_store_type: str = data.get("vector_store_type", "qdrant")
        self.qdrant_url: str = data.get("qdrant_url", "http://localhost:6333")
        self.qdrant_api_key: Optional[str] = data.get("qdrant_api_key", None)
        self.qdrant_collection_name: str = data.get("qdrant_collection_name", "ephemeral_memory")

        # Embedding provider selection and provider-specific settings.
        # provider values: base, openai, huggingface, ollama, google
        self.embedding_provider: str = data.get("embedding_provider", "google")
        # Embedding model defaults (generic)
        self.embedding_model_name: str = data.get("embedding_model_name", "gemini-embedding-001")
        self.embedding_dim: int = data.get("embedding_dim", 768)

        # Search tuning
        self.vector_search_k: int = data.get("vector_search_k", 5)
        self.keyword_search_k: int = data.get("keyword_search_k", 5)

        # Ollama/vLLM provider options
        self.vllm_url: Optional[str] = data.get("vllm_url", data.get("ollama_url", "http://localhost:11434"))
        self.ollama_url: Optional[str] = data.get("ollama_url", "http://localhost:11434")
        # Generic provider options bag for future extensions
        self.provider_options: dict = data.get("provider_options", {})

        # Limits for retrieving memories during conversation context injection
        self.short_term_limit: int = data.get("short_term_limit", 15)
        # Messages the history drops at once when full (None: a third of the limit; 0: one by one).
        self.short_term_trim_step: Optional[int] = data.get("short_term_trim_step")
        self.episodic_top_k: int = data.get("episodic_top_k", 3)
        self.episodic_max_chars: int = data.get("episodic_max_chars", 1500)
        # Recalled fragments stay in a channel's context this many seconds / up to this many fragments
        self.episodic_recent_ttl: float = float(data.get("episodic_recent_ttl", 600.0))
        self.episodic_recent_max: int = int(data.get("episodic_recent_max", 5))

        # Message threshold for triggering memory processing
        self.message_threshold: int = data.get("message_threshold", 100)
        # Time threshold for triggering memory processing (in seconds)
        self.time_threshold: int = data.get("time_threshold", 3600)
        # Background memory processing concurrency and delay
        self.processing_concurrency: int = int(data.get("processing_concurrency", 1))
        self.processing_delay: float = float(data.get("processing_delay", 30.0))
        # Attachments, stickers and link previews are noted in memory; images are described by a model
        self.attachment_context_enabled: bool = bool(data.get("attachment_context_enabled", True))
        self.attachment_images_per_batch: int = int(data.get("attachment_images_per_batch", 5))

class _AttachmentImageConfig:
    def __init__(self, data: dict) -> None:
        self.enabled: bool = bool(data.get("enabled", True))
        self.max_dimension: int = int(data.get("max_dimension", 2048))


class _AttachmentPdfConfig:
    def __init__(self, data: dict) -> None:
        self.enabled: bool = bool(data.get("enabled", True))
        self.max_pages: int = int(data.get("max_pages", 20))
        self.dpi_full: int = int(data.get("dpi_full", 150))
        self.dpi_medium: int = int(data.get("dpi_medium", 100))
        self.dpi_compressed: int = int(data.get("dpi_compressed", 72))
        self.threshold_full: int = int(data.get("threshold_full", 5))
        self.threshold_medium: int = int(data.get("threshold_medium", 15))
        self.notify_truncated: bool = bool(data.get("notify_truncated", True))


_DEFAULT_DETAIL_KEYWORDS = [
    "字", "文字", "寫什麼", "寫了什麼", "看清楚", "細節", "仔細", "放大", "表格", "數字", "車牌", "網址",
    "text", "read", "detail", "zoom", "small", "number", "table", "subtitle", "caption", "ocr",
]


class _AttachmentVideoConfig:
    def __init__(self, data: dict) -> None:
        self.enabled: bool = bool(data.get("enabled", True))
        self.max_frames: int = int(data.get("max_frames", 16))
        self.min_interval_sec: float = float(data.get("min_interval_sec", 2.0))
        self.max_dimension: int = int(data.get("max_dimension", 1024))
        self.token_budget: int = int(data.get("token_budget", 10000))
        self.detail_max_dimension: int = int(data.get("detail_max_dimension", 1536))
        self.detail_token_budget: int = int(data.get("detail_token_budget", 24000))
        self.detail_keywords: list[str] = [str(k) for k in data.get("detail_keywords", _DEFAULT_DETAIL_KEYWORDS)]
        self.candidate_multiplier: float = max(1.0, float(data.get("candidate_multiplier", 1.5)))
        self.similarity_threshold: float = float(data.get("similarity_threshold", 0.02))


class _AttachmentTextConfig:
    def __init__(self, data: dict) -> None:
        self.enabled: bool = bool(data.get("enabled", True))
        # Characters of one file the model sees, and of all files in the chat history together.
        self.max_chars: int = max(100, int(data.get("max_chars", 6000)))
        self.history_max_chars: int = max(self.max_chars, int(data.get("history_max_chars", 12000)))
        self.max_bytes: int = int(data.get("max_bytes", 2097152))


class _AttachmentEmbedsConfig:
    def __init__(self, data: dict) -> None:
        self.enabled: bool = bool(data.get("enabled", True))
        self.include_images: bool = bool(data.get("include_images", True))


class AttachmentConfig:
    """Configuration for attachment and embed processing (base_configs/attachments.yaml)."""

    def __init__(self, path: str = "config/attachments.yaml") -> None:
        self.path = path
        data = _load_yaml_file(path)
        cfg = data.get("attachments", {})
        self.enabled: bool = bool(cfg.get("enabled", True))
        self.max_download_bytes: int = int(cfg.get("max_download_bytes", 52428800))
        self.history_min_scale: float = min(1.0, max(0.1, float(cfg.get("history_min_scale", 0.6))))
        self.image = _AttachmentImageConfig(cfg.get("image", {}))
        self.pdf = _AttachmentPdfConfig(cfg.get("pdf", {}))
        self.video = _AttachmentVideoConfig(cfg.get("video", {}))
        self.text = _AttachmentTextConfig(cfg.get("text", {}))
        self.embeds = _AttachmentEmbedsConfig(cfg.get("embeds", {}))


try:
    base_config = BaseConfig(f"{CONFIG_ROOT}/base.yaml")
except Exception as e:
    try:
        from function import func
        asyncio.create_task(func.report_error(e, "addons/settings.py/module_init"))
    except Exception:
        logger.error(f"Error initializing BaseConfig: {e}")
    base_config = BaseConfig(f"{CONFIG_ROOT}/base.yaml")

# After BaseConfig is created from CONFIG_ROOT, inform the logging module
# to reload logging configuration and initialize the console sink so that
# CONFIG_ROOT-based settings are respected (avoids circular import races).
try:
    import addons.logging as logging_module
    try:
        logging_module.load_config_from_settings()
        logging_module.init_loguru_console()
        logger.debug("Applied logging configuration from CONFIG_ROOT via addons.logging")
    except Exception as inner_e:
        try:
            from function import func
            asyncio.create_task(func.report_error(inner_e, "addons/settings.py/apply_logging_config"))
        except Exception:
            logger.warning(f"Failed to apply logging config from CONFIG_ROOT: {inner_e}")
except Exception:
    # If importing addons.logging fails here, continue silently; the module was likely
    # already imported earlier and will pick up the configuration on next reload.
    pass

try:
    llm_config = LLMConfig(f"{CONFIG_ROOT}/llm.yaml")
except Exception as e:
    try:
        from function import func
        asyncio.create_task(func.report_error(e, "addons/settings.py/module_init"))
    except Exception:
        logger.error(f"Error initializing LLMConfig: {e}")
    llm_config = LLMConfig(f"{CONFIG_ROOT}/llm.yaml")

try:
    update_config = UpdateConfig(f"{CONFIG_ROOT}/update.yaml")
except Exception as e:
    try:
        from function import func
        asyncio.create_task(func.report_error(e, "addons/settings.py/module_init"))
    except Exception:
        logger.error(f"Error initializing UpdateConfig: {e}")
    update_config = UpdateConfig(f"{CONFIG_ROOT}/update.yaml")
try:
    music_config = MusicConfig(f"{CONFIG_ROOT}/music.yaml")
except Exception as e:
    try:
        from function import func
        asyncio.create_task(func.report_error(e, "addons/settings.py/module_init"))
    except Exception:
        logger.error(f"Error initializing MusicConfig: {e}")
    music_config = MusicConfig(f"{CONFIG_ROOT}/music.yaml")
try:
    prompt_config = PromptConfig(f"{CONFIG_ROOT}/prompt")
except Exception as e:
    try:
        from function import func
        asyncio.create_task(func.report_error(e, "addons/settings.py/module_init"))
    except Exception:
        logger.error(f"Error initializing PromptConfig: {e}")
    prompt_config = PromptConfig(f"{CONFIG_ROOT}/prompt")
try:
    memory_config = MemoryConfig(f"{CONFIG_ROOT}/memory.yaml")
except Exception as e:
    try:
        from function import func
        asyncio.create_task(func.report_error(e, "addons/settings.py/module_init"))
    except Exception:
        logger.error(f"Error initializing MemoryConfig: {e}")
    memory_config = MemoryConfig(f"{CONFIG_ROOT}/memory.yaml")
try:
    attachment_config = AttachmentConfig(f"{CONFIG_ROOT}/attachments.yaml")
except Exception as e:
    try:
        from function import func
        asyncio.create_task(func.report_error(e, "addons/settings.py/module_init"))
    except Exception:
        logger.error(f"Error initializing AttachmentConfig: {e}")
    attachment_config = AttachmentConfig(f"{CONFIG_ROOT}/attachments.yaml")
__all__ = [
    "BaseConfig",
    "base_config",
    "LLMConfig",
    "llm_config",
    "UpdateConfig",
    "update_config",
    "MusicConfig",
    "music_config",
    "PromptConfig",
    "prompt_config",
    "MemoryConfig",
    "memory_config",
    "AttachmentConfig",
    "attachment_config",
]
