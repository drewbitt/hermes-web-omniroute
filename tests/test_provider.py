"""Unit tests for the OmniRoute web search + extract provider.

Runs standalone (no Hermes install required): the Hermes base class and
``get_provider_env`` are stubbed before the plugin package is imported, and a
local HTTP server stands in for OmniRoute.
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import threading
import types
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# --- stub the Hermes surface the plugin imports ------------------------------
_agent = types.ModuleType("agent")
_ws = types.ModuleType("agent.web_search_provider")


class _WebSearchProvider:
    pass


def _get_provider_env(name: str) -> str:
    return os.environ.get(name, "").strip()


_ws.WebSearchProvider = _WebSearchProvider
_ws.get_provider_env = _get_provider_env
sys.modules.setdefault("agent", _agent)
sys.modules["agent.web_search_provider"] = _ws

_spec = importlib.util.spec_from_file_location(
    "omniroute_plugin", ROOT / "__init__.py", submodule_search_locations=[str(ROOT)]
)
_plugin = importlib.util.module_from_spec(_spec)
sys.modules["omniroute_plugin"] = _plugin
assert _spec.loader is not None
_spec.loader.exec_module(_plugin)

provider_mod = sys.modules["omniroute_plugin.provider"]


class _Handler(BaseHTTPRequestHandler):
    requests: list = []
    fetch_fail_urls: set = set()

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length) or b"{}")
        type(self).requests.append(
            {"path": self.path, "headers": dict(self.headers), "payload": payload}
        )
        if self.path.endswith("/search"):
            if payload.get("query") == "boom":
                self._json(500, {"error": {"message": "upstream exploded"}})
                return
            body = {
                "provider": "keenable-search",
                "results": [
                    {
                        "title": "Result one",
                        "url": "https://example.com/one",
                        "snippet": "first snippet",
                        "position": 1,
                    },
                    {
                        "title": "Result two",
                        "url": "https://example.com/two",
                        "description": "second description",
                    },
                ],
            }
            self._json(200, body)
            return
        if self.path.endswith("/web/fetch"):
            url = payload.get("url", "")
            if url in type(self).fetch_fail_urls:
                self._json(400, {"error": {"message": "fetch blocked"}})
                return
            self._json(
                200,
                {
                    "provider": "keenable-search",
                    "url": url,
                    "content": "# Page\n\nBody text",
                    "metadata": {"title": "Page title"},
                    "links": ["https://example.com/a"],
                },
            )
            return
        self._json(404, {"error": {"message": "not found"}})

    def _json(self, status: int, body: dict) -> None:
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args):  # silence test output
        return


class OmniRouteProviderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        _Handler.requests.clear()
        _Handler.fetch_fail_urls = set()
        self.env_backup = dict(os.environ)
        for key in list(os.environ):
            if key.startswith("OMNIROUTE_"):
                del os.environ[key]
        os.environ["OMNIROUTE_BASE_URL"] = f"http://127.0.0.1:{self.port}/api/v1"
        os.environ["OMNIROUTE_API_KEY"] = "test-token"
        self.provider = provider_mod.OmniRouteWebSearchProvider()

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.env_backup)

    # --- search -------------------------------------------------------------
    def test_search_maps_results_and_sends_combo_as_model(self):
        os.environ["OMNIROUTE_SEARCH_COMBO"] = "hermes-search"
        os.environ["OMNIROUTE_SEARCH_PROVIDER"] = "tavily-search"  # combo wins
        out = self.provider.search("vector database", 3)
        self.assertTrue(out["success"])
        hits = out["data"]["web"]
        self.assertEqual(len(hits), 2)
        self.assertEqual(hits[0], {
            "title": "Result one",
            "url": "https://example.com/one",
            "description": "first snippet",
            "position": 1,
        })
        self.assertEqual(hits[1]["position"], 2)
        req = _Handler.requests[0]
        self.assertEqual(req["path"], "/api/v1/search")
        self.assertEqual(req["payload"], {
            "query": "vector database",
            "max_results": 3,
            "model": "hermes-search",
        })
        self.assertNotIn("provider", req["payload"])
        self.assertEqual(req["headers"]["Authorization"], "Bearer test-token")

    def test_search_provider_pin_used_without_combo(self):
        os.environ["OMNIROUTE_SEARCH_PROVIDER"] = "tavily-search"
        out = self.provider.search("q", 5)
        self.assertTrue(out["success"])
        self.assertEqual(_Handler.requests[0]["payload"]["provider"], "tavily-search")
        self.assertNotIn("model", _Handler.requests[0]["payload"])

    def test_search_auto_leaves_routing_unset(self):
        self.assertTrue(self.provider.search("q", 5)["success"])
        payload = _Handler.requests[0]["payload"]
        self.assertNotIn("model", payload)
        self.assertNotIn("provider", payload)

    def test_search_returns_failure_on_http_error(self):
        out = self.provider.search("boom", 2)
        self.assertFalse(out["success"])
        self.assertIn("HTTP 500", out["error"])

    def test_search_requires_non_empty_query(self):
        out = self.provider.search("   ", 2)
        self.assertFalse(out["success"])
        self.assertEqual(_Handler.requests, [])

    # --- extract ------------------------------------------------------------
    def test_extract_maps_documents_and_per_url_errors(self):
        os.environ["OMNIROUTE_FETCH_COMBO"] = "hermes-search"
        _Handler.fetch_fail_urls = {"https://example.com/bad"}
        out = self.provider.extract(["https://example.com/good", "https://example.com/bad"])
        self.assertEqual(len(out), 2)
        good, bad = out
        self.assertEqual(good["url"], "https://example.com/good")
        self.assertEqual(good["title"], "Page title")
        self.assertEqual(good["content"], "# Page\n\nBody text")
        self.assertEqual(good["raw_content"], good["content"])
        self.assertEqual(good["metadata"]["provider"], "keenable-search")
        self.assertEqual(good["metadata"]["links"], ["https://example.com/a"])
        self.assertIn("error", bad)
        self.assertIn("HTTP 400", bad["error"])
        sent = [r for r in _Handler.requests if r["path"] == "/api/v1/web/fetch"]
        self.assertEqual(len(sent), 2)
        for req in sent:
            self.assertEqual(req["payload"]["model"], "hermes-search")
        self.assertEqual(
            {req["payload"]["url"] for req in sent},
            {"https://example.com/good", "https://example.com/bad"},
        )

    # --- config / availability ---------------------------------------------
    def test_token_falls_back_to_hermes_client_key(self):
        del os.environ["OMNIROUTE_API_KEY"]
        self.assertFalse(self.provider.is_available())
        os.environ["OMNIROUTE_CLIENT_KEY"] = "sk-client"
        self.assertTrue(self.provider.is_available())
        self.assertTrue(self.provider.search("q", 1)["success"])
        self.assertEqual(_Handler.requests[0]["headers"]["Authorization"], "Bearer sk-client")

    def test_missing_token_fails_search_with_clear_error(self):
        del os.environ["OMNIROUTE_API_KEY"]
        out = self.provider.search("q", 1)
        self.assertFalse(out["success"])
        self.assertIn("OMNIROUTE_API_KEY", out["error"])

    def test_register_registers_provider_named_omniroute(self):
        captured = []

        class Ctx:
            def register_web_search_provider(self, provider):
                captured.append(provider)

        _plugin.register(Ctx())
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0].name, "omniroute")
        self.assertTrue(captured[0].supports_extract())

    # --- refactor / performance additions ------------------------------------
    def test_extract_runs_concurrently_and_preserves_order(self):
        urls = [f"https://example.com/{i}" for i in range(6)]
        out = self.provider.extract(urls)
        self.assertEqual([item["url"] for item in out], urls)
        self.assertTrue(all("content" in item and "error" not in item for item in out))

    def test_search_clamps_invalid_limit(self):
        self.provider.search("q", "not-a-number")
        self.assertEqual(_Handler.requests[0]["payload"]["max_results"], 5)
        self.provider.search("q", 10_000)
        self.assertEqual(_Handler.requests[-1]["payload"]["max_results"], 100)

    def test_concurrency_setting_resolution(self):
        cfg = sys.modules["omniroute_plugin.config"]
        os.environ.pop("OMNIROUTE_EXTRACT_CONCURRENCY", None)
        self.assertEqual(cfg.resolve_concurrency(), 4)
        os.environ["OMNIROUTE_EXTRACT_CONCURRENCY"] = "0"
        self.assertEqual(cfg.resolve_concurrency(), 1)
        os.environ["OMNIROUTE_EXTRACT_CONCURRENCY"] = "99"
        self.assertEqual(cfg.resolve_concurrency(), 8)
        os.environ["OMNIROUTE_EXTRACT_CONCURRENCY"] = "nope"
        self.assertEqual(cfg.resolve_concurrency(), 4)

    def test_extract_sends_fetch_provider_pin(self):
        os.environ["OMNIROUTE_FETCH_PROVIDER"] = "tavily-search"
        out = self.provider.extract(["https://example.com/one"])
        self.assertEqual(len(out), 1)
        self.assertEqual(_Handler.requests[0]["payload"]["provider"], "tavily-search")
        self.assertNotIn("model", _Handler.requests[0]["payload"])

    def test_search_rejects_non_dict_json_body(self):
        # The handler returns a list for /search-list; emulate a bad upstream body
        original = provider_mod._post_json
        provider_mod._post_json = lambda path, payload: ["not", "a", "dict"]
        try:
            out = self.provider.search("q", 1)
        finally:
            provider_mod._post_json = original
        self.assertFalse(out["success"])
        self.assertIn("unexpected JSON", out["error"])

    # --- review follow-ups ----------------------------------------------------
    def test_extract_sets_source_url_for_cache_keying(self):
        original = provider_mod._post_json
        provider_mod._post_json = lambda path, payload: {
            "url": "https://final.example/x",
            "content": "body",
            "metadata": {"title": "t"},
        }
        try:
            out = self.provider.extract(["https://start.example/x"])
        finally:
            provider_mod._post_json = original
        self.assertEqual(out[0]["url"], "https://final.example/x")
        self.assertEqual(out[0]["metadata"]["sourceURL"], "https://start.example/x")

    def test_extract_is_actually_concurrent(self):
        import threading
        import time as _time

        lock = threading.Lock()
        active = {"now": 0, "max": 0}

        def fake_post(path, payload):
            with lock:
                active["now"] += 1
                active["max"] = max(active["max"], active["now"])
            _time.sleep(0.05)
            with lock:
                active["now"] -= 1
            return {"url": payload["url"], "content": "x"}

        original = provider_mod._post_json
        provider_mod._post_json = fake_post
        try:
            out = self.provider.extract([f"https://example.com/{i}" for i in range(6)])
        finally:
            provider_mod._post_json = original
        self.assertEqual(len(out), 6)
        self.assertGreaterEqual(active["max"], 2)

    def test_extract_empty_content_is_an_error_entry(self):
        original = provider_mod._post_json
        provider_mod._post_json = lambda path, payload: {"url": payload["url"], "content": ""}
        try:
            out = self.provider.extract(["https://example.com/a"])
        finally:
            provider_mod._post_json = original
        self.assertIn("error", out[0])

    def test_route_resolution_failure_returns_data_not_raise(self):
        original = provider_mod.resolve_route
        provider_mod.resolve_route = lambda kind: (_ for _ in ()).throw(RuntimeError("no scope"))
        try:
            out = self.provider.search("q", 1)
            ext = self.provider.extract(["https://example.com/a"])
        finally:
            provider_mod.resolve_route = original
        self.assertFalse(out["success"])
        self.assertIn("no scope", out["error"])
        self.assertIn("no scope", ext[0]["error"])

    def test_search_coerces_non_string_fields(self):
        original = provider_mod._post_json
        provider_mod._post_json = lambda path, payload: {
            "results": [{"title": 123, "url": None, "snippet": 5, "position": "first"}]
        }
        try:
            out = self.provider.search("q", 1)
        finally:
            provider_mod._post_json = original
        self.assertTrue(out["success"])
        hit = out["data"]["web"][0]
        self.assertEqual(hit["title"], "123")
        self.assertEqual(hit["url"], "")
        self.assertEqual(hit["description"], "5")
        self.assertEqual(hit["position"], 1)

    def test_version_matches_plugin_manifest(self):
        import re

        manifest = (ROOT / "plugin.yaml").read_text()
        match = re.search(r'^version:\s*"?([^"\n]+)"?\s*$', manifest, re.M)
        self.assertIsNotNone(match)
        self.assertEqual(provider_mod._VERSION, match.group(1))


if __name__ == "__main__":
    unittest.main()
