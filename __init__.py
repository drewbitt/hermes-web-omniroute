"""Hermes plugin registration for the OmniRoute web search + extract provider."""
from __future__ import annotations

from .provider import OmniRouteWebSearchProvider


def register(ctx) -> None:
    ctx.register_web_search_provider(OmniRouteWebSearchProvider())
