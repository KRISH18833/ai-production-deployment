"""Integration test for per-IP Redis sliding-window rate limiting on POST /chat.

Usage:
    python tests/test_ratelimit.py

Requires:
    - Redis reachable at REDIS_URL (default redis://127.0.0.1:6379/0)
    - The API server running at BASE_URL (default http://127.0.0.1:8000)
      with RATE_LIMIT_PER_MINUTE=10 (the default)

The test sends 12 rapid requests from the same client IP and asserts that
requests 1-10 return HTTP 200 and requests 11-12 return HTTP 429.

Start with a fresh window for the test IP (no /chat calls from it in the last
60 seconds; e.g. `redis-cli --scan --pattern 'ratelimit:*' | xargs redis-cli del`).
"""

import os
import sys

import httpx

BASE_URL = os.getenv("BASE_URL", "http://127.0.0.1:8000").rstrip("/")
LIMIT = 10
TOTAL_REQUESTS = 12
EXPECTED_STATUSES = [200] * LIMIT + [429] * (TOTAL_REQUESTS - LIMIT)


def main() -> int:
    statuses: list[int] = []
    problems: list[str] = []

    with httpx.Client(timeout=90.0) as client:
        for i in range(1, TOTAL_REQUESTS + 1):
            try:
                response = client.post(
                    f"{BASE_URL}/chat",
                    json={"message": "Reply with the single word: ok"},
                )
            except httpx.HTTPError as exc:
                print(f"request {i:2d}: ERROR {type(exc).__name__}: {exc}")
                return 1

            statuses.append(response.status_code)
            print(f"request {i:2d}: HTTP {response.status_code}")

            if response.status_code == 429:
                body = response.json()
                retry_after_header = response.headers.get("Retry-After")
                if body.get("error") != "rate_limit_exceeded":
                    problems.append(f"request {i}: unexpected 429 body {body!r}")
                retry_after = body.get("retry_after_seconds")
                if not isinstance(retry_after, int) or retry_after <= 0:
                    problems.append(f"request {i}: bad retry_after_seconds {retry_after!r}")
                elif retry_after_header != str(retry_after):
                    problems.append(
                        f"request {i}: Retry-After header {retry_after_header!r} "
                        f"!= retry_after_seconds {retry_after!r}"
                    )

    print(f"\nstatus codes: {statuses}")
    assert statuses == EXPECTED_STATUSES, (
        f"expected {EXPECTED_STATUSES}, got {statuses}"
    )
    assert not problems, "; ".join(problems)

    print("PASS: requests 1-10 returned 200 and requests 11-12 returned 429.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
