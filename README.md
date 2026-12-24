# hermes-web-omniroute

Hermes Agent `web_search` / `web_extract` backend backed by an
[OmniRoute](https://github.com/cheaper-inference/OmniRoute) gateway.

Hermes gains OmniRoute's search gateway as a normal provider: saved search and
fetch combos give ordered provider fallback (for example Keenable -> Parallel ->
Exa -> Firecrawl), plus OmniRoute's cache and analytics, without any change to
the `web_search` / `web_extract` tools.

## What it does

| Hermes capability | OmniRoute endpoint | Routing field |
|---|---|---|
| `web_search` | `POST {base}/search` | `model` (saved combo) or `provider` |
| `web_extract` | `POST {base}/web/fetch` | `model` (saved combo) or `provider` |

The provider registers as `omniroute`. Pick it as the search and/or extract
backend:

```yaml
web:
  search_backend: omniroute
  extract_backend: omniroute
```

## Install

From the Hermes plugin manager:

```bash
hermes plugins install https://github.com/drewbitt/hermes-web-omniroute
hermes plugins enable web-omniroute
```

Or copy the repository into the Hermes plugins directory and enable it.

Requires Hermes >= 0.19 and an OmniRoute instance with at least one configured
search (and fetch) provider from `/dashboard/providers`.

## Configure

All settings are environment variables; `OMNIROUTE_*` may live in the Hermes
profile `.env`.

| Variable | Required | Meaning |
|---|---|---|
| `OMNIROUTE_API_KEY` | yes* | Bearer token for OmniRoute's gateway. Falls back to `OMNIROUTE_CLIENT_KEY` (the key Hermes already uses for model traffic). |
| `OMNIROUTE_BASE_URL` | no | OmniRoute API root ending in `/api/v1`. Default `http://localhost:20128/api/v1`. |
| `OMNIROUTE_SEARCH_COMBO` | no | Saved OmniRoute combo name for search, sent as `model` (e.g. `hermes-search`). |
| `OMNIROUTE_SEARCH_PROVIDER` | no | Pin one search provider (e.g. `keenable-search`), sent as `provider`. |
| `OMNIROUTE_FETCH_COMBO` | no | Saved combo name for page fetch, sent as `model`. |
| `OMNIROUTE_FETCH_PROVIDER` | no | Pin one fetch provider. |
| `OMNIROUTE_WEB_TIMEOUT` | no | Per-request timeout in seconds (default 30, clamped 1–600). |
| `OMNIROUTE_EXTRACT_CONCURRENCY` | no | Max parallel page fetches in `extract()` (default 4, clamped 1–8). |

\* or `OMNIROUTE_CLIENT_KEY`. The provider is "available" when either is set.

Set these in the profile `.env` (the Hermes provider picker does not prompt for
them; the base URL and token are optional in the sense that defaults/aliases exist).

Routing precedence per capability: **combo (`model`) > provider pin
(`provider`) > OmniRoute auto-select**. A request never sends both `model` and
`provider`; OmniRoute rejects that pair.

## Save-combo routing

Create a combo in OmniRoute with capability routes, then point both env vars at
it. A search and fetch priority chain looks like:

```json
{
  "name": "hermes-search",
  "models": [],
  "routes": {
    "search": {
      "models": [
        "keenable-search/web",
        "parallel-search/web",
        "exa-search/web",
        "firecrawl/web"
      ],
      "strategy": "priority"
    },
    "web-fetch": {
      "models": [
        "keenable-search/web",
        "parallel-search/web",
        "firecrawl/web"
      ],
      "strategy": "priority"
    }
  }
}
```

Then:

```bash
export OMNIROUTE_BASE_URL=http://192.168.4.36:20128/api/v1
export OMNIROUTE_CLIENT_KEY=...          # or OMNIROUTE_API_KEY
export OMNIROUTE_SEARCH_COMBO=hermes-search
export OMNIROUTE_FETCH_COMBO=hermes-search
```

With a combo set, OmniRoute tries targets in order and falls through on
failure or quota exhaustion; the returned result names the provider that served
it. Combos can be chat-less (`models: []` plus capability routes — send both in
one PUT so OmniRoute's validator sees the route targets).

Without a combo, OmniRoute's auto-select picks the cheapest *credentialed*
provider — a cost-0 provider is fallback-only and does not displace a
configured paid one — so pin a combo or provider when order matters.

## Notes

- Search results are mapped to Hermes' `{title, url, description, position}`
  rows (snippets truncated to 800 characters); extract returns one document per
  URL with `content`/`raw_content` markdown and `metadata.provider`.
- A failing URL in `extract()` reports its error in that URL's entry and does
  not abort the rest of the batch.
- The token stays in the environment or profile `.env`; it is never written to
  config or logs.
- Verified against OmniRoute 3.8.x (`/api/v1/search` `model` combos, capability
  routes for `search` and `web-fetch`).
- Hermes' shared search cache key does not include backend routing settings. If you change
  combos/providers or run profiles with different routes, set `web.cache_enabled: false`.

## Development

```bash
python3 -m unittest discover -s tests -v
```

The tests stub the Hermes base class and run a local HTTP server in place of
OmniRoute; no Hermes install or network access is needed.

## License

MIT
