"""OmniRoute web search + web extract provider for Hermes Agent.

Calls an OmniRoute instance's search gateway:

* ``POST {OMNIROUTE_BASE_URL}/search`` — ranked results (JSON)
* ``POST {OMNIROUTE_BASE_URL}/web/fetch`` — page content (markdown)

Routing is chosen per request by :func:`config.resolve_route`: a saved combo
(``model``) beats a provider pin (``provider``) beats OmniRoute's auto-select.
Point both endpoints at one combo (for example ``hermes-search``: Keenable ->
Parallel -> Exa -> Firecrawl) and OmniRoute applies its ordered fallback and
quota handling before Hermes sees the result.
"""
from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Tuple

from agent.web_search_provider import WebSearchProvider

from .config import (
    resolve_base_url,
    resolve_concurrency,
    resolve_route,
    resolve_timeout,
    resolve_token,
)

logger = logging.getLogger(__name__)

_DESCRIPTION_LIMIT = 800
_MAX_RESULTS = 100
_VERSION = "0.2.0"


def _route_label(route: Optional[Tuple[str, str]]) -> str:
    return f"{route[0]}={route[1]}" if route else "auto"


def _post_json(path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    """POST JSON to OmniRoute and return the parsed body; raise RuntimeError on failure."""
    token = resolve_token()
    if not token:
        raise RuntimeError(
            "OmniRoute token missing: set OMNIROUTE_API_KEY (or OMNIROUTE_CLIENT_KEY)"
        )
    request = urllib.request.Request(
        f"{resolve_base_url()}{path}",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": f"hermes-web-omniroute/{_VERSION}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=resolve_timeout()) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        body = exc.read()[:500].decode("utf-8", "replace")
        raise RuntimeError(f"OmniRoute HTTP {exc.code} on {path}: {body}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"OmniRoute request failed on {path}: {exc.reason}") from exc
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise RuntimeError(f"OmniRoute returned non-JSON on {path}") from exc
    if not isinstance(parsed, dict):
        raise RuntimeError(f"OmniRoute returned unexpected JSON on {path}")
    if isinstance(parsed.get("error"), dict):
        message = parsed["error"].get("message") or "unknown error"
        raise RuntimeError(f"OmniRoute error on {path}: {message}")
    return parsed


def _build_search_payload(
    query: str, limit: Any, route: Optional[Tuple[str, str]]
) -> Dict[str, Any]:
    try:
        count = int(limit)
    except (TypeError, ValueError):
        count = 5
    payload: Dict[str, Any] = {"query": query, "max_results": max(1, min(count, _MAX_RESULTS))}
    if route:
        payload[route[0]] = route[1]
    return payload


def _search_hits(body: Dict[str, Any]) -> List[Dict[str, Any]]:
    hits: List[Dict[str, Any]] = []
    for index, item in enumerate(body.get("results") or [], start=1):
        if not isinstance(item, dict):
            continue
        description = (
            item.get("snippet") or item.get("description") or item.get("content") or ""
        ).strip()
        if len(description) > _DESCRIPTION_LIMIT:
            description = description[:_DESCRIPTION_LIMIT].rstrip() + "…"
        hits.append(
            {
                "title": item.get("title") or "",
                "url": item.get("url") or "",
                "description": description,
                "position": item.get("position") if item.get("position") is not None else index,
            }
        )
    return hits


def _extract_document(url: str, body: Dict[str, Any]) -> Dict[str, Any]:
    content = body.get("content") or ""
    metadata = dict(body["metadata"]) if isinstance(body.get("metadata"), dict) else {}
    title = body.get("title") or metadata.get("title") or ""
    for key in ("provider", "links", "screenshot_url"):
        if body.get(key):
            metadata[key] = body[key]
    return {
        "url": body.get("url") or url,
        "title": title,
        "content": content,
        "raw_content": content,
        "metadata": metadata,
    }


def _extract_error(url: str, message: str) -> Dict[str, Any]:
    return {"url": url, "title": "", "content": "", "raw_content": "", "error": message}


class OmniRouteWebSearchProvider(WebSearchProvider):
    """Hermes web search + extract provider backed by an OmniRoute gateway."""

    @property
    def name(self) -> str:
        return "omniroute"

    @property
    def display_name(self) -> str:
        return "OmniRoute"

    def supports_extract(self) -> bool:
        return True

    def is_available(self) -> bool:
        return bool(resolve_token())

    def get_setup_schema(self) -> Dict[str, Any]:
        return {
            "name": self.display_name,
            "badge": "gateway",
            "tag": "Web search + page extraction through your OmniRoute gateway; saved search/fetch combos give ordered provider fallback.",
            "env_vars": [
                {
                    "key": "OMNIROUTE_API_KEY",
                    "prompt": "OmniRoute API key (falls back to OMNIROUTE_CLIENT_KEY)",
                    "url": "",
                },
                {
                    "key": "OMNIROUTE_BASE_URL",
                    "prompt": "OmniRoute API root (default http://localhost:20128/api/v1)",
                    "url": "",
                },
            ],
        }

    def search(self, query: str, limit: int = 5) -> Dict[str, Any]:
        query = (query or "").strip()
        if not query:
            return {"success": False, "error": "Query is required and must be non-empty"}
        route = resolve_route("search")
        payload = _build_search_payload(query, limit, route)
        started = time.monotonic()
        try:
            body = _post_json("/search", payload)
            if not isinstance(body, dict):
                raise RuntimeError("OmniRoute returned unexpected JSON on /search")
            hits = _search_hits(body)
        except Exception as exc:  # provider contract: failures are returned as data
            logger.warning("OmniRoute search failed (%s): %s", _route_label(route), exc)
            return {"success": False, "error": str(exc)}
        logger.info(
            "OmniRoute search via %s: %d hit(s), served by %s, %.2fs",
            _route_label(route),
            len(hits),
            body.get("provider") or "?",
            time.monotonic() - started,
        )
        return {"success": True, "data": {"web": hits}}

    def extract(self, urls: Any, **kwargs: Any) -> List[Dict[str, Any]]:
        if isinstance(urls, str):
            urls = [urls]
        cleaned = [u.strip() for u in (urls or []) if isinstance(u, str) and u.strip()]
        if not cleaned:
            return []
        route = resolve_route("fetch")

        def one(url: str) -> Dict[str, Any]:
            payload: Dict[str, Any] = {"url": url}
            if route:
                payload[route[0]] = route[1]
            try:
                body = _post_json("/web/fetch", payload)
            except Exception as exc:  # per-URL failure never aborts the batch
                return _extract_error(url, str(exc))
            return _extract_document(url, body)

        started = time.monotonic()
        workers = min(resolve_concurrency(), len(cleaned))
        if workers <= 1:
            results = [one(url) for url in cleaned]
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                results = list(pool.map(one, cleaned))
        failed = sum(1 for item in results if "error" in item)
        logger.info(
            "OmniRoute extract via %s: %d URL(s), %d ok, %d error, %.2fs",
            _route_label(route),
            len(cleaned),
            len(cleaned) - failed,
            failed,
            time.monotonic() - started,
        )
        return results
