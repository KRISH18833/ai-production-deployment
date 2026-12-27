# Evidence Report - ai-production-deployment (local verification)

Generated: 2026-12-27 (UTC)

Environment: local FastAPI server at `http://127.0.0.1:8000` (single uvicorn process), Redis at `127.0.0.1:6379`, model `gemini-3.5-flash-lite`, `RATE_LIMIT_PER_MINUTE=10`, `CACHE_TTL_SECONDS=3600`.

All numbers below are taken from actual command output captured on 2026-12-27, from `reports/load_results.csv`, `reports/cost_summary.md`, and the Redis `costlog` list. No values are invented.

**Load workload note.** `scripts/generate_load.py` was run against the local server as:

```powershell
.\venv\Scripts\python.exe scripts\generate_load.py --base-url http://127.0.0.1:8000 --delay-seconds 3.5
```

The script ran in its default loopback spread mode (base URL is `127.0.0.1`): the 25 distinct questions used source IPs `127.114.199.1` through `127.114.199.25` (each question and its repeat use the same source IP), and the 12-request burst used one dedicated IP, `127.114.199.200`. This keeps the server's default 10 requests/minute per-IP limiter from tripping before the burst. `--delay-seconds 3.5` paces the 25 real Gemini calls plus the burst's first call so the upstream Gemini free-tier rate limit does not produce non-local 429s. All 42 requests (42 data rows + header = 43 lines) are in `reports/load_results.csv`.

## 1. Rate limiting

`POST /chat` enforces a per-IP Redis sliding window of 10 requests per 60 seconds. Requests beyond the limit return HTTP `429`, a `Retry-After` header, and `{"error":"rate_limit_exceeded","retry_after_seconds":N}`.

### 12-request burst from one IP

Burst phase of `scripts/generate_load.py` (source IP `127.114.199.200`), 12 identical requests for `"Burst test: state the SI unit of power in one sentence."`:

| # | HTTP status | X-Cache | Latency (ms) | Retry-After (s) |
|---:|---:|---|---:|---:|
| 1 | 200 | MISS | 1330.1 | - |
| 2 | 200 | HIT | 2.6 | - |
| 3 | 200 | HIT | 2.3 | - |
| 4 | 200 | HIT | 2.3 | - |
| 5 | 200 | HIT | 2.4 | - |
| 6 | 200 | HIT | 2.3 | - |
| 7 | 200 | HIT | 2.5 | - |
| 8 | 200 | HIT | 2.5 | - |
| 9 | 200 | HIT | 2.5 | - |
| 10 | 200 | HIT | 2.1 | - |
| 11 | 429 | MISS | 1.8 | 59 |
| 12 | 429 | MISS | 1.8 | 59 |

Result: requests 1-10 returned `200` (request 1 was a cache `MISS` that populated the entry; requests 2-10 were cache `HIT`s), and requests 11-12 returned `429` with `Retry-After: 59`. The burst confirms that cached responses still count toward the per-IP rate limit: requests 2-10 were served from cache, and request 11 was rejected.

### `tests/test_ratelimit.py` output

Command: `.\venv\Scripts\python.exe tests\test_ratelimit.py` (exit code 0, fresh `ratelimit:127.0.0.1` window):

```text
request  1: HTTP 200
request  2: HTTP 200
request  3: HTTP 200
request  4: HTTP 200
request  5: HTTP 200
request  6: HTTP 200
request  7: HTTP 200
request  8: HTTP 200
request  9: HTTP 200
request 10: HTTP 200
request 11: HTTP 429
request 12: HTTP 429

status codes: [200, 200, 200, 200, 200, 200, 200, 200, 200, 200, 429, 429]
PASS: requests 1-10 returned 200 and requests 11-12 returned 429.
```

## 2. Caching

Single-turn requests (no `conversation_id`) cache successful replies in Redis under `cache:chat:{sha256("{GEMINI_MODEL}:{message.strip().lower()}")}` with TTL `CACHE_TTL_SECONDS=3600`. Every `/chat` response carries `X-Cache: HIT` or `X-Cache: MISS`.

### MISS vs HIT latencies for the repeated questions

The first 5 of the 25 distinct questions were repeated once each after the distinct phase. All rows below are HTTP `200`.

| Question | Initial (MISS) latency | Repeated (HIT) latency | Speedup |
|---|---:|---:|---:|
| Q1: State Newton's first law of motion in one sentence. | 1670.5 ms | 31.0 ms | 54x |
| Q2: What is the SI unit of electrical resistance? | 1575.7 ms | 30.0 ms | 53x |
| Q3: Define velocity and give its SI unit. | 1157.3 ms | 5.3 ms | 217x |
| Q4: What is the chemical formula for water? | 1028.2 ms | 26.1 ms | 39x |
| Q5: Explain the difference between AC and DC current in one sentence. | 2198.3 ms | 3.9 ms | 560x |

Hit rates and latency summary from `reports/load_results.csv` (42 requests total):

| Scope | HITs | Hit rate | Notes |
|---|---:|---:|---|
| Distinct phase | 0 / 25 | 0.0% | all 25 fresh questions were `MISS` (`200`) |
| Repeated phase | 5 / 5 | 100.0% | every repeated question was a `HIT` (`200`) |
| Burst phase (non-429) | 9 / 10 | 90.0% | request 1 populated the cache; requests 2-10 were `HIT`; requests 11-12 were `429` |
| Overall (all 42 requests) | 14 / 42 | 33.3% | 14 `MISS`, 14 `HIT`, 2 rate-limited `429` (which carry `X-Cache: MISS`) |
| Overall excluding 429s | 14 / 40 | 35.0% | 26 `MISS`, 14 `HIT` |

- Repeated questions, average initial `MISS` latency: **1526.0 ms**.
- Repeated questions, average repeated `HIT` latency: **19.3 ms** (average speedup about **79x**).
- All HTTP `200` responses: `MISS` n=26, average **1704.4 ms** (min 740.9, max 2860.1); `HIT` n=14, average **8.4 ms** (min 2.1, max 31.0).
- `reports/load_results.csv` records `phase, phase_index, overall_index, source_ip, message, status, x_cache, latency_ms, retry_after, conversation_id` for each request. All 40 responses with HTTP `200` have a non-empty `conversation_id`; the 2 `429` rows have an empty `conversation_id` because no chat response body was returned. All 25 distinct questions returned unique `conversation_id`s.

### `tests/test_cache.py` output

Command: `.\venv\Scripts\python.exe tests\test_cache.py` (exit code 0):

```text
model    : gemini-3.5-flash-lite
cache key: cache:chat:e04f6751acf818cf3bf78169b6c8cf391997a2bb0c26702a4e7608cca5135043

1) "What is Ohm's Law?": HTTP 200, X-Cache: MISS, 1360.5 ms
2) "What is Ohm's Law?": HTTP 200, X-Cache: HIT, 2.4 ms
3) "  WHAT IS OHM'S LAW?  ": HTTP 200, X-Cache: HIT, 2.1 ms

cache TTL remaining: 3600s (configured 3600s)
status codes: [200, 200, 200]
X-Cache     : ['MISS', 'HIT', 'HIT']
timings     : MISS=1360.5 ms, HIT=2.4 ms, normalized-variant HIT=2.1 ms
PASS: MISS -> HIT, HIT was faster, replies identical, normalized variant hit the same entry.
```

## 3. Cost tracking

Every real Gemini call made by `/chat` appends one JSON record to the Redis list `costlog`; cache hits and rate-limited `429` responses do not reach Gemini and are not logged. (If Redis is unreachable, the call still succeeds and the logging warning is shown in section 4.) The local `costlog` held **45 records** at snapshot time, covering all real calls made during setup/tests and the load run.

Pricing in `cost.py` (`PRICING`, USD per 1M tokens; source <https://ai.google.dev/gemini-api/docs/pricing>, checked **2026-12-27**, Gemini Developer API Standard paid tier):

| Model | Input ($/1M tokens) | Output ($/1M tokens) |
|---|---:|---:|
| `gemini-3.5-flash-lite` | 0.30 | 2.50 |

### Sample `costlog` record

Raw record from Redis for burst request #1 (the only real Gemini call in the 12-request burst; burst requests #2-10 were cache hits and #11-12 were `429`, so none of those were logged):

```json
{"timestamp": "2026-12-27T08:03:59.668211+00:00", "model": "gemini-3.5-flash-lite", "endpoint": "/chat", "conversation_id": "df81747a-f1be-49c1-93d1-74cf5140e400", "prompt_tokens": 97, "completion_tokens": 56, "total_tokens": 153, "estimated_cost_usd": 0.0001691, "ip": "127.114.199.200"}
```

### Cost math for that call

```text
estimated_cost_usd = prompt_tokens * input_rate / 1e6 + completion_tokens * output_rate / 1e6
                   = 97 * 0.30 / 1e6 + 56 * 2.50 / 1e6
                   = 0.0000291 + 0.00014
                   = 0.0001691 USD

total_tokens = 97 + 56 = 153
```

This matches `estimated_cost_usd: 0.0001691` and `total_tokens: 153` in the record above.

### `GET /admin/costs` JSON

Without a token: HTTP `401` `{"detail":"Invalid or missing admin token."}`. With `Authorization: Bearer <ADMIN_TOKEN>`: HTTP `200`. The same JSON was returned with `?hours=24` because all 45 records fall inside the last 24 hours.

```json
{
  "total_requests": 45,
  "total_prompt_tokens": 4236,
  "total_completion_tokens": 5183,
  "total_estimated_cost_usd": 0.014228300000000001,
  "by_model": {
    "gemini-3.5-flash-lite": {
      "total_requests": 45,
      "total_prompt_tokens": 4236,
      "total_completion_tokens": 5183,
      "total_tokens": 9419,
      "total_estimated_cost_usd": 0.014228300000000001
    }
  }
}
```

`total_requests` (45) matches the `costlog` list length (45).

### `scripts/cost_report.py` output (last 24 hours)

Command: `.\venv\Scripts\python.exe scripts\cost_report.py` (default `--hours 24`, exit code 0). The same text was written to `reports/cost_summary.md`.

```text
Cost summary - last 24 hours
Generated (UTC): 2026-12-27T08:04:33.840010+00:00
Window start (UTC): 2026-12-26T08:04:33.840010+00:00
Source: Redis list 'costlog'
Records: 45 in window / 45 total

By model
Model                  Requests  Prompt tokens  Completion tokens  Total tokens  Est. cost (USD)
---------------------  --------  -------------  -----------------  ------------  ---------------
gemini-3.5-flash-lite        45           4236               5183          9419        $0.014228
TOTAL                        45           4236               5183          9419        $0.014228

By hour (UTC)
Hour (UTC)        Requests  Prompt tokens  Completion tokens  Total tokens  Est. cost (USD)
----------------  --------  -------------  -----------------  ------------  ---------------
2026-12-27 07:00         8            772                663          1435        $0.001889
2026-12-27 08:00        37           3464               4520          7984        $0.012339
TOTAL                   45           4236               5183          9419        $0.014228
```

## 4. Fail-open behavior

A throwaway server instance was started on `http://127.0.0.1:8001` with `REDIS_URL=redis://127.0.0.1:6399/0` (unreachable); the real Redis at `127.0.0.1:6379` was left untouched.

Request body:

```json
{"message":"Fail-open evidence check 97aa889d. Reply with the single word: ok."}
```

Result: `POST /chat` returned **HTTP 200** after 5.360938 s with body:

```json
{"reply":"ok","conversation_id":"ea7e0ad3-a32c-4ae6-8c2b-b1d8e611a78e"}
```

The real Redis `costlog` length was 45 before and 45 after. The throwaway server was stopped and port 8001 was freed.

Log lines emitted by the throwaway server's stderr (the three fail-open protections each warn and continue; the response cache logs one line on read and one on write):

```text
Rate limiter unavailable (TimeoutError: Timeout connecting to server); failing open for 127.0.0.1
Response cache unavailable on GET (TimeoutError: Timeout connecting to server); calling the LLM normally
Cost logging unavailable (TimeoutError: Timeout connecting to server); reply returned without logging cost
Response cache unavailable on SET (TimeoutError: Timeout connecting to server); reply not cached
```

## 5. Known limitations

- **In-memory conversation history**: `conversation_store` is a per-process Python dict. Histories are lost on restart, are not shared across workers or instances, and entries are never evicted when a conversation ends (only each history's length is bounded by `MAX_HISTORY_MESSAGES`).
- **Single-instance rate limiter verification**: the sliding-window state lives in Redis keyed per client IP, but the evidence was collected against a single local uvicorn instance. Multi-instance/load-balanced behavior and proxy deployments were not exercised; `X-Forwarded-For` is honored only when `TRUST_PROXY=true`, and if Redis is unreachable the limiter fails open (requests are allowed with a warning).
- **Pricing table must be updated manually**: `PRICING` in `cost.py` is a hard-coded table (Gemini Developer API Standard tier, checked 2026-12-27). Price changes and new models require a code edit; an unpriced model logs `estimated_cost_usd: null` plus a warning and is never guessed.
- **Cache skipped for multi-turn requests**: any request carrying a `conversation_id` bypasses the cache entirely (no lookup, no store) because the reply depends on that conversation's history. Such requests always call Gemini (`X-Cache: MISS`) and are logged to `costlog`.
