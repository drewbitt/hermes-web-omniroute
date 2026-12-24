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
import urllib.parse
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
_MAX_READ_BYTES = 2_000_000
_VERSION = "0.2.1"
_USER_AGENT = f"hermes-web-omniroute/{_VERSION}"


class _NoCrossHostRedirect(urllib.request.HTTPRedirectHandler):
    """Follow same-host redirects; drop Authorization when the host changes."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        old_host = urllib.parse.urlparse(req.full_url).netloc.lower()
        new = urllib.parse.urlparse(newurl)
        if new.scheme not in ("http", "https"):
            raise urllib.error.URLError(f"refusing redirect to {new.scheme!r} URL")
        if new.netloc and old_host and new.netloc.lower() != old_host:
            headers = {k: v for k, v in headers.items() if k.lower() != "authorization"}
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_NoCrossHostRedirect)


def _validate_base_url(base: str) -> str:
    parsed = urllib.parse.urlparse(base)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise RuntimeError(
            f"Invalid OMNIROUTE_BASE_URL {base!r}: expected http(s)://host[:port]/api/v1"
        )
    return base


def _route_label(route: Optional[Tuple[str, str]]) -> str:
    return f"{route[0]}={route[1]}" if route else "auto"


def _post_json(path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    """POST JSON to OmniRoute and return the parsed body; raise RuntimeError on failure."""
    token = resolve_token()
    if not token:
        raise RuntimeError(
            "OmniRoute token missing: set OMNIROUTE_API_KEY (or OMNIROUTE_CLIENT_KEY)"
        )
    base = _validate_base_url(resolve_base_url())
    request = urllib.request.Request(
        f"{base}{path}",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": _USER_AGENT,
        },
        method="POST",
    )
    try:
        with _OPENER.open(request, timeout=resolve_timeout()) as response:
            raw = response.read(_MAX_READ_BYTES + 1)
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read(500).decode("utf-8", "replace")
        finally:
            exc.close()
        raise RuntimeError(f"OmniRoute HTTP {exc.code} on {path}: {body}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"OmniRoute request failed on {path}: {exc.reason}") from exc
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise RuntimeError(f"OmniRoute returned non-JSON on {path}") from exc
    if not isinstance(parsed, dict):
        raise RuntimeError(f"OmniRoute returned unexpected JSON on {path}")
    error = parsed.get("error")
    if error:
        message = error.get("message") if isinstance(error, dict) else str(error)
        raise RuntimeError(f"OmniRoute error on {path}: {message or 'unknown error'}")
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


def _as_text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ("" if value is None else str(value))


def _search_hits(body: Dict[str, Any]) -> List[Dict[str, Any]]:
    results = body.get("results")
    if not isinstance(results, list):
        raise RuntimeError("OmniRoute search response missing results list")
    hits: List[Dict[str, Any]] = []
    for index, item in enumerate(results, start=1):
        if not isinstance(item, dict):
            continue
        description = _as_text(
            item.get("snippet") or item.get("description") or item.get("content")
        )
        if len(description) > _DESCRIPTION_LIMIT:
            description = description[:_DESCRIPTION_LIMIT].rstrip() + "…"
        position = item.get("position")
        if not isinstance(position, int):
            position = index
        hits.append(
            {
                "title": _as_text(item.get("title")),
                "url": _as_text(item.get("url")),
                "description": description,
                "position": position,
            }
        )
    return hits


def _extract_document(requested_url: str, body: Dict[str, Any]) -> Dict[str, Any]:
    content = body.get("content")
    content = content if isinstance(content, str) else ""
    if not content.strip():
        raise RuntimeError("OmniRoute returned empty content")
    metadata = dict(body["metadata"]) if isinstance(body.get("metadata"), dict) else {}
    metadata.setdefault("sourceURL", requested_url)
    title = body.get("title") or metadata.get("title") or ""
    for key in ("provider", "links", "screenshot_url"):
        if body.get(key):
            metadata[key] = body[key]
    return {
        "url": body.get("url") or requested_url,
        "title": title if isinstance(title, str) else str(title),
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
        # Env is profile-scoped (.env); the picker must not mark the provider
        # unconfigured when the optional base URL prompt is left blank.
        return {
            "name": self.display_name,
            "badge": "gateway",
            "tag": "Web search + page extraction through your OmniRoute gateway; saved search/fetch combos give ordered provider fallback.",
            "env_vars": [],
        }

    def search(self, query: str, limit: int = 5) -> Dict[str, Any]:
        query = (query or "").strip()
        if not query:
            return {"success": False, "error": "Query is required and must be non-empty"}
        started = time.monotonic()
        route: Optional[Tuple[str, str]] = None
        try:
            route = resolve_route("search")
            payload = _build_search_payload(query, limit, route)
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
        started = time.monotonic()
        try:
            route = resolve_route("fetch")
            workers = min(resolve_concurrency(), len(cleaned))
        except Exception as exc:  # config/secret-scope failure: per-URL errors, never raise
            return [_extract_error(u, str(exc)) for u in cleaned]

        def one(url: str) -> Dict[str, Any]:
            payload: Dict[str, Any] = {"url": url}
            if route:
                payload[route[0]] = route[1]
            try:
                body = _post_json("/web/fetch", payload)
                return _extract_document(url, body)
            except Exception as exc:  # per-URL failure never aborts the batch
                return _extract_error(url, str(exc))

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
