"""Localized errors raised by system prompt configuration and validation."""

from typing import Any, Optional

from addons.logging import get_logger

log = get_logger(server_id="Bot", source=__name__)


class SystemPromptError(Exception):
    """Base exception for system prompt operations."""
    
    def __init__(self, message: str, error_code: Optional[str] = None) -> None:
        """Initialize a system prompt error.
        
        Args:
            message: The user-facing error message.
            error_code: Optional machine-readable error code.
        """
        super().__init__(message)
        self.error_code = error_code


class PermissionError(SystemPromptError):
    """The user lacks permission for a system prompt operation."""
    
    def __init__(self, message: Optional[str] = None, required_permission: Optional[str] = None,
                 lang_manager: Any = None, guild_id: Optional[str] = None) -> None:
        """Initialize a permission error.
        
        Args:
            message: Explicit error message, or None to localize it.
            required_permission: Permission required for the action.
            lang_manager: Optional language manager.
            guild_id: Guild whose language should be used.
        """
        if message is None:
            message = self._get_localized_message("permission_denied", lang_manager, guild_id)
        
        super().__init__(message, "PERMISSION_DENIED")
        self.required_permission = required_permission
    
    def _get_localized_message(self, key: str, lang_manager: Any, guild_id: Optional[str]) -> str:
        """Retrieve the localized error message."""
        if lang_manager and guild_id:
            try:
                return lang_manager.translate(guild_id, "commands", "system_prompt", "errors", key)
            except Exception as error:
                # The exception retains a default message if localization fails.
                log.error("Permission error translation failed", exception=error, exc_info=True)
        return "您沒有權限執行此操作"


class ValidationError(SystemPromptError):
    """System prompt input failed validation."""
    
    def __init__(self, message: Optional[str] = None, field: Optional[str] = None,
                 lang_manager: Any = None, guild_id: Optional[str] = None) -> None:
        """Initialize a validation error.
        
        Args:
            message: Explicit error message, or None to localize it.
            field: Name of the invalid field.
            lang_manager: Optional language manager.
            guild_id: Guild whose language should be used.
        """
        if message is None:
            message = self._get_localized_message("validation_failed", lang_manager, guild_id, field)
        
        super().__init__(message, "VALIDATION_FAILED")
        self.field = field
    
    def _get_localized_message(self, key: str, lang_manager: Any, guild_id: Optional[str], field: Optional[str] = None) -> str:
        """Retrieve the localized validation error with the field name."""
        if lang_manager and guild_id:
            try:
                return lang_manager.translate(guild_id, "commands", "system_prompt", "errors", key, error=field or "?")
            except Exception as error:
                # Keep the default validation message when translation fails.
                log.error("Validation error translation failed", exception=error, exc_info=True)
        return "驗證失敗"


class ConfigurationError(SystemPromptError):
    """A system prompt configuration operation failed."""
    
    def __init__(self, message: Optional[str] = None, config_path: Optional[str] = None,
                 lang_manager: Any = None, guild_id: Optional[str] = None) -> None:
        """Initialize a configuration error.
        
        Args:
            message: Explicit error message, or None to localize it.
            config_path: Path to the affected configuration file.
            lang_manager: Optional language manager.
            guild_id: Guild whose language should be used.
        """
        if message is None:
            message = self._get_localized_message("configuration_error", lang_manager, guild_id)
        
        super().__init__(message, "CONFIGURATION_ERROR")
        self.config_path = config_path
    
    def _get_localized_message(self, key: str, lang_manager: Any, guild_id: Optional[str]) -> str:
        """Retrieve the localized configuration error message."""
        if lang_manager and guild_id:
            try:
                return lang_manager.translate(guild_id, "commands", "system_prompt", "errors", key)
            except Exception as error:
                # Keep the default configuration error message when translation fails.
                log.error("Configuration error translation failed", exception=error, exc_info=True)
        return "配置錯誤"


class ContentTooLongError(ValidationError):
    """System prompt content exceeds the configured length limit."""
    
    def __init__(self, max_length: int, current_length: int, lang_manager: Any = None, guild_id: Optional[str] = None) -> None:
        """Initialize an error containing the actual and maximum lengths.
        
        Args:
            max_length: Maximum permitted character count.
            current_length: Actual character count.
            lang_manager: Optional language manager.
            guild_id: Guild whose language should be used.
        """
        message = f"內容過長（當前 {current_length} 字元，最大 {max_length} 字元）"
        
        if lang_manager and guild_id:
            try:
                message = lang_manager.translate(
                    guild_id,
                    "commands", "system_prompt",
                    "errors", "content_too_long", length=current_length, max=max_length,
                )
            except Exception as error:
                # Keep the default length error message when translation fails.
                log.error("Content length error translation failed", exception=error, exc_info=True)
        
        super().__init__(message, "content")
        self.max_length = max_length
        self.current_length = current_length


class ChannelNotFoundError(SystemPromptError):
    """The requested channel could not be found."""
    
    def __init__(self, channel_id: str, lang_manager: Any = None, guild_id: Optional[str] = None) -> None:
        """Initialize a missing channel error.
        
        Args:
            channel_id: ID of the missing channel.
            lang_manager: Optional language manager.
            guild_id: Guild whose language should be used.
        """
        message = f"找不到頻道 ID: {channel_id}"
        
        if lang_manager and guild_id:
            try:
                message = lang_manager.translate(
                    guild_id,
                    "commands", "system_prompt",
                    "errors", "channel_not_found", channel_id=channel_id,
                )
            except Exception as error:
                # Keep the default missing channel error message when translation fails.
                log.error("Channel error translation failed", exception=error, exc_info=True)
        
        super().__init__(message, "CHANNEL_NOT_FOUND")
        self.channel_id = channel_id


class PromptNotFoundError(SystemPromptError):
    """The requested system prompt could not be found."""
    
    def __init__(self, scope: str, target_id: str, lang_manager: Any = None, guild_id: Optional[str] = None) -> None:
        """Initialize a missing system prompt error.
        
        Args:
            scope: Channel or server prompt scope.
            target_id: ID of the channel or server.
            lang_manager: Optional language manager.
            guild_id: Guild whose language should be used.
        """
        message = f"未找到 {scope} {target_id} 的系統提示"
        
        if lang_manager and guild_id:
            try:
                message = lang_manager.translate(
                    guild_id,
                    "commands", "system_prompt",
                    "errors", "prompt_not_found", scope=scope, target_id=target_id,
                )
            except Exception as error:
                # Keep the default missing prompt error message when translation fails.
                log.error("Prompt error translation failed", exception=error, exc_info=True)
        
        super().__init__(message, "PROMPT_NOT_FOUND")
        self.scope = scope
        self.target_id = target_id


class OperationTimeoutError(SystemPromptError):
    """A system prompt operation exceeded its time limit."""
    
    def __init__(self, operation: str, timeout_seconds: float, lang_manager: Any = None, guild_id: Optional[str] = None) -> None:
        """Initialize a timeout error.
        
        Args:
            operation: Name of the timed-out operation.
            timeout_seconds: Time limit in seconds.
            lang_manager: Optional language manager.
            guild_id: Guild whose language should be used.
        """
        message = f"操作 '{operation}' 超時（{timeout_seconds}秒）"
        
        if lang_manager and guild_id:
            try:
                message = lang_manager.translate(
                    guild_id,
                    "commands", "system_prompt",
                    "errors", "timeout", operation=operation, timeout=timeout_seconds,
                )
            except Exception as error:
                # Keep the default timeout message when translation fails.
                log.error("Timeout error translation failed", exception=error, exc_info=True)
        
        super().__init__(message, "OPERATION_TIMEOUT")
        self.operation = operation
        self.timeout_seconds = timeout_seconds


class ModuleNotFoundError(SystemPromptError):
    """The requested system prompt module could not be found."""
    
    def __init__(self, module_name: str, lang_manager: Any = None, guild_id: Optional[str] = None) -> None:
        """Initialize a missing module error.
        
        Args:
            module_name: Name of the missing module.
            lang_manager: Optional language manager.
            guild_id: Guild whose language should be used.
        """
        message = f"未找到模組: {module_name}"
        
        if lang_manager and guild_id:
            try:
                message = lang_manager.translate(
                    guild_id,
                    "commands", "system_prompt",
                    "errors", "modules_unavailable", module=module_name,
                )
            except Exception as error:
                # Keep the default missing module error message when translation fails.
                log.error("Module error translation failed", exception=error, exc_info=True)
        
        super().__init__(message, "MODULE_NOT_FOUND")
        self.module_name = module_name


class UnsafeContentError(ValidationError):
    """System prompt content contains a prohibited pattern."""
    
    def __init__(self, detected_pattern: str, lang_manager: Any = None, guild_id: Optional[str] = None) -> None:
        """Initialize an error identifying an unsafe pattern.
        
        Args:
            detected_pattern: Prohibited content pattern that was found.
            lang_manager: Optional language manager.
            guild_id: Guild whose language should be used.
        """
        message = f"檢測到不安全的內容模式: {detected_pattern}"
        
        if lang_manager and guild_id:
            try:
                message = lang_manager.translate(
                    guild_id,
                    "commands", "system_prompt",
                    "errors", "unsafe_content", error=detected_pattern,
                )
            except Exception as error:
                # Keep the default unsafe-content error message when translation fails.
                log.error("Unsafe content error translation failed", exception=error, exc_info=True)
        
        super().__init__(message, "content")
        self.detected_pattern = detected_pattern
