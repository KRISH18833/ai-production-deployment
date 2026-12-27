# Live Deployment - Render

Date: 2026-12-27 (UTC)

- **Public URL**: <https://ai-production-deployment.onrender.com>
- **Host**: Render free Web Service `ai-production-deployment` (Python 3.12.8, region `singapore`)
- **Blueprint**: `ai-production-deployment` (`exs-dcocjnek1f9s73bae7dg`), source `KRISH18833/ai-production-deployment` branch `main`
- **Initial deploy**: commit `0cd0a0a`, status **Live** (`Deploy succeeded | Live`, 55s build)
- **Start command**: `uvicorn main:app --host 0.0.0.0 --port $PORT`
- **Hosted Redis**: Render Key Value `ai-production-redis` (Valkey 8, free, `singapore`, internal-only), wired to `REDIS_URL` via `fromService` as `redis://red-dcock8l6e07s73acpvkg:6379` (no localhost Redis in production)

## Live checks

All requests were sent from one client to `https://ai-production-deployment.onrender.com`. After the first two `/chat` requests, the client waited 62 seconds so those calls aged out of the 60-second sliding window before the 12-request burst.

| Check | HTTP status | Latency | Notes |
|---|---:|---:|---|
| `GET /health` | 200 | 393.4 ms | `{"status":"ok","model":"gemini-3.5-flash-lite"}` |
| `POST /chat` (fresh message) | 200 | 2497.5 ms | `X-Cache: MISS` |
| `POST /chat` (same message again) | 200 | 101.9 ms | `X-Cache: HIT`, reply identical to the MISS reply |
| `GET /admin/costs` (no token) | 401 | 82.9 ms | `{"detail":"Invalid or missing admin token."}` |
| `GET /admin/costs` (Bearer token) | 200 | 72.3 ms | `total_requests=2`, prompt 215, completion 115, total tokens 330, cost `$0.000352` |

### 12-request burst (same message, one client)

| # | HTTP status | X-Cache | Latency | Retry-After |
|---:|---:|---|---:|---:|
| 1 | 200 | MISS | 3227.5 ms | - |
| 2 | 200 | HIT | 74.6 ms | - |
| 3 | 200 | HIT | 87.3 ms | - |
| 4 | 200 | HIT | 98.2 ms | - |
| 5 | 200 | HIT | 77.7 ms | - |
| 6 | 200 | HIT | 78.4 ms | - |
| 7 | 200 | HIT | 83.3 ms | - |
| 8 | 200 | HIT | 73.9 ms | - |
| 9 | 200 | HIT | 89.4 ms | - |
| 10 | 200 | HIT | 72.2 ms | - |
| 11 | 429 | MISS | 98.3 ms | 58 |
| 12 | 429 | MISS | 78.6 ms | 58 |

Result: 10 x `200`, then 2 x `429` with `Retry-After: 58`.

## Hosted Redis confirmation

- The Render environment for `ai-production-deployment` has `REDIS_URL=redis://red-dcock8l6e07s73acpvkg:6379`; the hostname belongs to the Blueprint-provisioned Render Key Value instance `ai-production-redis` (Valkey 8, internal-only), not `127.0.0.1`/`localhost`.
- All three Redis-backed features were exercised live through that environment: the sliding-window limiter (10 allowed, then 429), the response cache (`MISS` then `HIT`), and the cost log (`/admin/costs` total_requests=2 matching the two real Gemini calls: the fresh `/chat` and burst request #1; cache hits and 429s were not logged).
