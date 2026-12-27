# ai-production-deployment

Production-hardened LLM API chatbot: per-IP Redis sliding-window rate limiting returning 429, Redis response caching for identical requests with expiry, per-call token and cost logging by model, and an aggregate spend endpoint. Deployed live with evidence of each protection.

Live URL: **<https://ai-production-deployment.onrender.com>**

## Status

Based on [`valentius-llm-chatbot`](https://github.com/KRISH18833/valentius-llm-chatbot) with its chat behavior unchanged:

- `GET /` — serves the StudyBuddy chat UI (not rate limited)
- `POST /chat` — Gemini-backed multi-turn chat, with per-IP Redis sliding-window rate limiting (`ratelimit.py`), Redis response caching (`cache.py`), and per-call token/cost logging (`cost.py`)
- `GET /admin/costs` — aggregate token usage and estimated cost (Bearer-protected; not rate limited)
- `GET /health` — health/model info (not rate limited)

All four protections described above are implemented and verified locally and on the live Render deployment (<https://ai-production-deployment.onrender.com>); see [`reports/EVIDENCE.md`](reports/EVIDENCE.md) for local evidence and [`reports/LIVE_DEPLOYMENT.md`](reports/LIVE_DEPLOYMENT.md) for live checks.

Rate limiting returns `429` with `{"error":"rate_limit_exceeded","retry_after_seconds":N}` and a `Retry-After` header once a client IP exceeds `RATE_LIMIT_PER_MINUTE` requests in a 60-second sliding window (Redis key `ratelimit:{ip}`). If Redis is unreachable the limiter fails open and logs a warning. `X-Forwarded-For` is honored only when `TRUST_PROXY=true`.

## Response caching

`POST /chat` caches successful replies in Redis and reports the outcome in the `X-Cache` response header (`HIT` or `MISS` on every `/chat` response, including errors, `429`s, and bypassed requests).

- **Cache key**: `cache:chat:{sha256("{GEMINI_MODEL}:{normalized_message}")}`, where the message is normalized by stripping leading/trailing whitespace and lowercasing. Because the model name is part of the hash, changing `GEMINI_MODEL` never serves an answer produced by a different model.
- **Single-turn only**: only requests **without** a `conversation_id` are looked up in / written to the cache.
- **Conversation bypass**: if a request carries a `conversation_id`, the cache is bypassed entirely (no lookup, no store) because the reply depends on that conversation's history. These requests call Gemini normally and return `X-Cache: MISS`.
- **On a hit**: the cached reply is returned immediately, Gemini is skipped, and the header is `X-Cache: HIT`.
- **On a miss**: Gemini is called; only a successful, non-empty reply is stored with TTL `CACHE_TTL_SECONDS` (default `3600`). Errors and `429`s are never cached.
- **Fail-open Redis**: if Redis is unreachable for a cache read or write, a warning is logged and the request proceeds through the normal LLM call (returning `X-Cache: MISS`).

Rate limiting runs before the cache check, so cached replies still count against the per-IP `/chat` limit.

## Cost tracking

Every real Gemini call made by `/chat` (i.e. a cache miss that reaches Gemini) appends one JSON record to the Redis list `costlog`. Cache hits and rate-limited `429` responses are **never** logged.

Each record contains:

| Field | Description |
|---|---|
| `timestamp` | UTC ISO-8601 timestamp when the call completed |
| `model` | Model used (`GEMINI_MODEL`) |
| `endpoint` | `"/chat"` |
| `conversation_id` | Conversation ID used for the call (or `null` if none) |
| `prompt_tokens` | Gemini `usage_metadata.prompt_token_count` |
| `completion_tokens` | Gemini `usage_metadata.candidates_token_count` |
| `total_tokens` | Gemini `usage_metadata.total_token_count` |
| `estimated_cost_usd` | `prompt_tokens * input_rate / 1e6 + completion_tokens * output_rate / 1e6`, or `null` if the model is not priced |
| `ip` | Client IP (same resolution as the rate limiter) |

**Pricing** lives in the `PRICING` dict in `cost.py` (USD per 1M tokens, Gemini Developer API Standard paid tier). Source: <https://ai.google.dev/gemini-api/docs/pricing>, checked **2026-12-27**:

| Model | Input ($/1M tokens) | Output ($/1M tokens) |
|---|---|---|
| `gemini-3.5-flash-lite` | 0.30 | 2.50 |

If the model is not present in `PRICING`, `estimated_cost_usd` is logged as `null` and a warning is emitted (no cost is guessed). Cost logging fails open: if Redis is unreachable, a warning is logged and the chat reply is still returned.

## Aggregate spend endpoint

`GET /admin/costs` aggregates the `costlog` list.

- **Auth**: send `Authorization: Bearer <ADMIN_TOKEN>`. Returns `503` if `ADMIN_TOKEN` is unset on the server and `401` if the token is missing or wrong.
- **Filters** (optional, mutually exclusive):
  - `since=<ISO-8601 timestamp>` — only records at or after that time (naive timestamps are treated as UTC, trailing `Z` accepted).
  - `hours=N` — only records from the last `N` hours.
  - Neither supplied → all records. Invalid filters return `400`.

```powershell
curl.exe -s -H "Authorization: Bearer <ADMIN_TOKEN>" "http://127.0.0.1:8000/admin/costs?hours=24"
```

Response shape:

```json
{
  "total_requests": 1,
  "total_prompt_tokens": 24,
  "total_completion_tokens": 18,
  "total_estimated_cost_usd": 0.0000522,
  "by_model": {
    "gemini-3.5-flash-lite": {
      "total_requests": 1,
      "total_prompt_tokens": 24,
      "total_completion_tokens": 18,
      "total_tokens": 42,
      "total_estimated_cost_usd": 0.0000522
    }
  }
}
```

If the cost log cannot be read from Redis, the endpoint returns `503`.

## Configuration

Copy `.env.example` to `.env` and set the values:

```env
GEMINI_API_KEY=your_gemini_api_key_here
REDIS_URL=redis://127.0.0.1:6379/0
RATE_LIMIT_PER_MINUTE=10
TRUST_PROXY=false
CACHE_TTL_SECONDS=3600
ADMIN_TOKEN=your_admin_token_here
GEMINI_MODEL=gemini-3.5-flash-lite
```

Generate a strong `ADMIN_TOKEN`, e.g.:

```powershell
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

`.env` is git-ignored and must never be committed.

## Deploy on Render

Live deployment: **<https://ai-production-deployment.onrender.com>** (Blueprint `ai-production-deployment`; verified checks in [`reports/LIVE_DEPLOYMENT.md`](reports/LIVE_DEPLOYMENT.md)).

The repository includes a [`render.yaml`](render.yaml) Blueprint that provisions:

- a free Python web service `ai-production-deployment` (region `singapore`) started with
  `uvicorn main:app --host 0.0.0.0 --port $PORT`
- a free Render Key Value (Redis-compatible) instance `ai-production-redis`, internal-only,
  wired into `REDIS_URL` via `fromService` (no localhost Redis in production)

To deploy: in the Render Dashboard choose **New → Blueprint**, connect this repository, and
enter values for the two `sync: false` secrets when prompted.

Environment variables on the host:

| Variable | Value |
|---|---|
| `GEMINI_API_KEY` | `<your_gemini_api_key>` (secret, enter in Render Dashboard) |
| `ADMIN_TOKEN` | `<your_admin_token>` (secret, enter in Render Dashboard) |
| `GEMINI_MODEL` | `gemini-3.5-flash-lite` |
| `REDIS_URL` | wired automatically from `ai-production-redis` (`redis://red-...` internal URL) |
| `RATE_LIMIT_PER_MINUTE` | `10` |
| `TRUST_PROXY` | `true` (Render terminates the public connection and forwards the client IP) |
| `CACHE_TTL_SECONDS` | `3600` |
| `PYTHON_VERSION` | `3.12.8` |

The rate limiter (`ratelimit:*` keys), response cache (`cache:chat:*` keys), and cost log
(`costlog` list) all use the hosted Render Key Value `REDIS_URL`, never `127.0.0.1`.

## Run locally

```powershell
python -m venv venv
.\venv\Scripts\Activate.ps1
pip install -r requirements.txt
uvicorn main:app --host 127.0.0.1 --port 8000
```

## Quick test

```powershell
curl.exe -s http://127.0.0.1:8000/health
curl.exe -s -X POST http://127.0.0.1:8000/chat -H "Content-Type: application/json" -d "{\"message\":\"What is Ohm's Law?\"}"
python tests/test_ratelimit.py   # needs a running server + Redis and a fresh 60s window
python tests/test_cache.py       # needs a running server + Redis
python tests/test_cost.py        # needs a running server + Redis + ADMIN_TOKEN in .env
```

## Evidence and reporting scripts

```powershell
python scripts/cost_report.py                # last 24h by model + by hour; writes reports/cost_summary.md
python scripts/cost_report.py --hours 1      # custom lookback window
python scripts/generate_load.py --base-url http://127.0.0.1:8000
python scripts/generate_load.py --base-url http://127.0.0.1:8000 --delay-seconds 3.5
```

- `scripts/cost_report.py` reads the Redis `costlog` list (same `REDIS_URL`), prints totals grouped by model and by UTC hour, and writes the same report to `reports/cost_summary.md`.
- `scripts/generate_load.py` sends 25 distinct questions, repeats 5 of them, then sends a 12-request identical burst from one IP, recording status, `X-Cache`, latency, `Retry-After`, and `conversation_id` per request in `reports/load_results.csv`. Against a loopback `--base-url` it spreads the distinct questions/repeats across fresh loopback source IPs so the default 10/min per-IP limit is only tripped by the burst; pass `--single-source-ip` to disable that. `--delay-seconds` optionally paces the real LLM calls (e.g. `3.5` to stay under a 15 RPM upstream Gemini quota).
- Local evidence captured from actual runs is in `reports/EVIDENCE.md` (rate limiting, caching, cost tracking, fail-open logs, known limitations).
