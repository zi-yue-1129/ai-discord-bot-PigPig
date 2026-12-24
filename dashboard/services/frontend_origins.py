"""Resolve dashboard frontend origins consistently for CORS and OAuth."""

from typing import Any
from urllib.parse import urlsplit

DEFAULT_FRONTEND_ORIGIN = "http://localhost:5173"


def is_http_origin(value: Any) -> bool:
    """Return whether a value is an HTTP(S) origin with no path or credentials."""
    if not isinstance(value, str) or any(char.isspace() for char in value) or "?" in value or "#" in value:
        return False
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return False
    return bool(
        parsed.scheme in ("http", "https")
        and parsed.hostname
        and not parsed.netloc.endswith(":")
        and parsed.username is None
        and parsed.password is None
        and parsed.path in ("", "/")
        and not parsed.query
        and not parsed.fragment
        and (port is None or port > 0)
    )


def frontend_origins(dashboard: dict[str, Any]) -> list[str]:
    """Resolve allowed origins, using the default for older empty lists.

    Args:
        dashboard: Dashboard settings from the base configuration.

    Returns:
        Nonempty list of origins, without trailing slashes.

    Raises:
        ValueError: A configured origin is malformed.
    """
    origins = dashboard.get("cors_origins", [])
    if not isinstance(origins, list) or not all(is_http_origin(origin) for origin in origins):
        raise ValueError("dashboard.cors_origins must contain HTTP(S) origins")
    return [origin.rstrip("/") for origin in origins] or [DEFAULT_FRONTEND_ORIGIN]
