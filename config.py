"""Environment/config resolution for the OmniRoute web provider.

All settings resolve through Hermes' config-aware env lookup
(``get_provider_env``): environment first, then the active profile's ``.env``.
"""
from __future__ import annotations

from typing import Optional, Tuple

from agent.web_search_provider import get_provider_env

DEFAULT_BASE_URL = "http://localhost:20128/api/v1"
DEFAULT_TIMEOUT_SECONDS = 60
DEFAULT_EXTRACT_CONCURRENCY = 4


def resolve_base_url() -> str:
    """OmniRoute API root (the URL ending in ``/api/v1``), without a trailing slash."""
    return (get_provider_env("OMNIROUTE_BASE_URL") or DEFAULT_BASE_URL).strip().rstrip("/")


def resolve_token() -> str:
    """Bearer token: ``OMNIROUTE_API_KEY``, else Hermes' ``OMNIROUTE_CLIENT_KEY``."""
    return get_provider_env("OMNIROUTE_API_KEY") or get_provider_env("OMNIROUTE_CLIENT_KEY")


def resolve_route(kind: str) -> Optional[Tuple[str, str]]:
    """Return ``(payload_field, value)`` for the ``search`` or ``fetch`` endpoint.

    A saved OmniRoute combo (``OMNIROUTE_SEARCH_COMBO`` / ``OMNIROUTE_FETCH_COMBO``)
    wins and is sent as ``model``. Otherwise a provider pin
    (``OMNIROUTE_SEARCH_PROVIDER`` / ``OMNIROUTE_FETCH_PROVIDER``) is sent as
    ``provider``. ``None`` leaves the choice to OmniRoute's auto-select and must be
    paired with no routing field at all — OmniRoute rejects ``model`` and
    ``provider`` in the same request.
    """
    if kind not in ("search", "fetch"):
        raise ValueError(f"unknown route kind: {kind!r}")
    prefix = f"OMNIROUTE_{kind.upper()}_"
    combo = get_provider_env(prefix + "COMBO")
    if combo:
        return ("model", combo)
    provider = get_provider_env(prefix + "PROVIDER")
    if provider:
        return ("provider", provider)
    return None


def resolve_timeout() -> float:
    """Per-request HTTP timeout in seconds (default 60, clamped to 1..600)."""
    raw = get_provider_env("OMNIROUTE_WEB_TIMEOUT") or ""
    try:
        value = float(raw)
    except ValueError:
        return float(DEFAULT_TIMEOUT_SECONDS)
    if 0 < value <= 600:
        return value
    return float(DEFAULT_TIMEOUT_SECONDS)


def resolve_concurrency() -> int:
    """Maximum parallel fetches during ``extract()`` (default 4, clamped to 1..8)."""
    raw = get_provider_env("OMNIROUTE_EXTRACT_CONCURRENCY") or ""
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_EXTRACT_CONCURRENCY
    return max(1, min(value, 8))
