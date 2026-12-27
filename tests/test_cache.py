"""Integration test for Redis response caching on POST /chat.

Usage:
    python tests/test_cache.py

Requires:
    - Redis reachable at REDIS_URL (default redis://127.0.0.1:6379/0)
    - The API server running at BASE_URL (default http://127.0.0.1:8000)

The test clears its own cache key and the localhost rate-limit window first, then:
  1. Sends "What is Ohm's Law?"             -> expects X-Cache: MISS (LLM call).
  2. Sends the same message again           -> expects X-Cache: HIT, faster, identical reply.
  3. Sends "  WHAT IS OHM'S LAW?  "         -> expects X-Cache: HIT on the same entry.
"""

import os
import sys
import time
from pathlib import Path

import httpx
import redis
from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from cache import build_cache_key  # noqa: E402

load_dotenv()

BASE_URL = os.getenv("BASE_URL", "http://127.0.0.1:8000").rstrip("/")
REDIS_URL = os.getenv("REDIS_URL") or "redis://127.0.0.1:6379/0"
CONFIGURED_TTL = int(os.getenv("CACHE_TTL_SECONDS", "3600"))

MESSAGE = "What is Ohm's Law?"
VARIANT = "  WHAT IS OHM'S LAW?  "


def post_chat(client: httpx.Client, message: str) -> tuple[httpx.Response, float]:
    started = time.perf_counter()
    response = client.post(f"{BASE_URL}/chat", json={"message": message})
    elapsed = time.perf_counter() - started
    return response, elapsed


def main() -> int:
    with httpx.Client(timeout=90.0) as client:
        health = client.get(f"{BASE_URL}/health")
        health.raise_for_status()
        model = health.json()["model"]

        r = redis.from_url(REDIS_URL, decode_responses=True)
        key = build_cache_key(MESSAGE, model)
        variant_key = build_cache_key(VARIANT, model)
        assert variant_key == key, "normalized variant must map to the same cache key"
        # Fresh cache entry for this test + fresh localhost rate-limit window.
        r.delete(key, "ratelimit:127.0.0.1")
        print(f"model    : {model}")
        print(f"cache key: {key}\n")

        first, miss_seconds = post_chat(client, MESSAGE)
        miss_header = first.headers.get("x-cache")
        print(
            f"1) {MESSAGE!r}: HTTP {first.status_code}, "
            f"X-Cache: {miss_header}, {miss_seconds * 1000:.1f} ms"
        )
        assert first.status_code == 200, f"first request failed: {first.status_code} {first.text}"
        assert miss_header == "MISS", f"expected X-Cache: MISS, got {miss_header!r}"
        reply_first = first.json()["reply"]

        second, hit_seconds = post_chat(client, MESSAGE)
        hit_header = second.headers.get("x-cache")
        print(
            f"2) {MESSAGE!r}: HTTP {second.status_code}, "
            f"X-Cache: {hit_header}, {hit_seconds * 1000:.1f} ms"
        )
        assert second.status_code == 200, f"second request failed: {second.status_code} {second.text}"
        assert hit_header == "HIT", f"expected X-Cache: HIT, got {hit_header!r}"
        reply_second = second.json()["reply"]
        assert reply_second == reply_first, "cached reply text differs from the original reply"
        assert hit_seconds < miss_seconds, (
            f"expected cache HIT ({hit_seconds:.3f}s) to be faster than "
            f"MISS ({miss_seconds:.3f}s)"
        )

        third, variant_seconds = post_chat(client, VARIANT)
        variant_header = third.headers.get("x-cache")
        print(
            f"3) {VARIANT!r}: HTTP {third.status_code}, "
            f"X-Cache: {variant_header}, {variant_seconds * 1000:.1f} ms"
        )
        assert third.status_code == 200, f"variant request failed: {third.status_code} {third.text}"
        assert variant_header == "HIT", (
            f"normalized variant should hit the same cache entry, got {variant_header!r}"
        )
        reply_third = third.json()["reply"]
        assert reply_third == reply_first, "variant reply text differs from the cached reply"

        ttl = r.ttl(key)
        r.close()
        print(f"\ncache TTL remaining: {ttl}s (configured {CONFIGURED_TTL}s)")
        assert 0 < ttl <= CONFIGURED_TTL, f"unexpected cache TTL {ttl}s"

    print(f"status codes: {[first.status_code, second.status_code, third.status_code]}")
    print(f"X-Cache     : {[miss_header, hit_header, variant_header]}")
    print(
        f"timings     : MISS={miss_seconds * 1000:.1f} ms, "
        f"HIT={hit_seconds * 1000:.1f} ms, "
        f"normalized-variant HIT={variant_seconds * 1000:.1f} ms"
    )
    print("PASS: MISS -> HIT, HIT was faster, replies identical, normalized variant hit the same entry.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
