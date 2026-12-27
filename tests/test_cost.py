"""Integration test for per-call cost logging and GET /admin/costs.

Usage:
    python tests/test_cost.py

Requires:
    - Redis reachable at REDIS_URL (default redis://127.0.0.1:6379/0)
    - The API server running at BASE_URL (default http://127.0.0.1:8000)
    - ADMIN_TOKEN set in .env (loaded below and by the server)

Flow:
  1. Make one fresh (uncached) call -> costlog gains exactly one record with
     nonzero prompt/completion/total token counts.
  2. Make the same call again (cache hit) -> costlog length does not change.
  3. GET /admin/costs without a token -> 401; with the Bearer token -> 200 and
     an aggregate matching the costlog.
"""

import json
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import redis
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
from cost import COSTLOG_KEY  # noqa: E402

load_dotenv(PROJECT_ROOT / ".env")

BASE_URL = os.getenv("BASE_URL", "http://127.0.0.1:8000").rstrip("/")
REDIS_URL = os.getenv("REDIS_URL") or "redis://127.0.0.1:6379/0"
ADMIN_TOKEN = os.getenv("ADMIN_TOKEN", "")

REQUIRED_FIELDS = {
    "timestamp",
    "model",
    "endpoint",
    "conversation_id",
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "estimated_cost_usd",
    "ip",
}


def main() -> int:
    if not ADMIN_TOKEN:
        print("FAILED: ADMIN_TOKEN is not set in .env")
        return 1

    r = redis.from_url(REDIS_URL, decode_responses=True)
    # Fresh localhost rate-limit window so earlier tests cannot cause a 429.
    r.delete("ratelimit:127.0.0.1")

    # Unique message guarantees an uncached (real LLM) call on every run.
    message = f"State Ohm's law in one short sentence. (cost test {uuid.uuid4().hex[:10]})"

    with httpx.Client(timeout=90.0) as client:
        log_before = r.llen(COSTLOG_KEY)

        # 1) Fresh call -> exactly one new cost record.
        first = client.post(f"{BASE_URL}/chat", json={"message": message})
        print(f"1) fresh call : HTTP {first.status_code}, X-Cache: {first.headers.get('x-cache')}")
        assert first.status_code == 200, f"fresh call failed: {first.status_code} {first.text}"
        assert first.headers.get("x-cache") == "MISS", "fresh message must be a cache MISS"

        log_after_first = r.llen(COSTLOG_KEY)
        print(f"   costlog length: {log_before} -> {log_after_first}")
        assert log_after_first == log_before + 1, (
            f"expected exactly one new costlog record, got {log_after_first - log_before}"
        )

        raw_record = r.lindex(COSTLOG_KEY, -1)
        record = json.loads(raw_record)
        print(
            "   new record: "
            f"model={record.get('model')!r} endpoint={record.get('endpoint')!r} "
            f"prompt_tokens={record.get('prompt_tokens')} "
            f"completion_tokens={record.get('completion_tokens')} "
            f"total_tokens={record.get('total_tokens')} "
            f"estimated_cost_usd={record.get('estimated_cost_usd')} "
            f"conversation_id={record.get('conversation_id')!r} ip={record.get('ip')!r}"
        )

        missing = REQUIRED_FIELDS - set(record)
        assert not missing, f"cost record missing fields: {sorted(missing)}"
        datetime.fromisoformat(record["timestamp"])  # valid ISO timestamp
        assert record["endpoint"] == "/chat"
        assert record["conversation_id"] == first.json()["conversation_id"]
        assert record["prompt_tokens"] > 0, "prompt_tokens must be nonzero"
        assert record["completion_tokens"] > 0, "completion_tokens must be nonzero"
        assert record["total_tokens"] > 0, "total_tokens must be nonzero"
        assert isinstance(record["estimated_cost_usd"], (int, float)), (
            "estimated_cost_usd should be numeric for a priced model"
        )
        assert record["estimated_cost_usd"] > 0

        # 2) Same call again (cache hit) -> no new cost record.
        second = client.post(f"{BASE_URL}/chat", json={"message": message})
        print(f"2) cached call: HTTP {second.status_code}, X-Cache: {second.headers.get('x-cache')}")
        assert second.status_code == 200, f"cached call failed: {second.status_code} {second.text}"
        assert second.headers.get("x-cache") == "HIT", "identical call should be a cache HIT"
        assert second.json()["reply"] == first.json()["reply"]

        log_after_second = r.llen(COSTLOG_KEY)
        print(f"   costlog length: {log_after_first} -> {log_after_second}")
        assert log_after_second == log_after_first, "cache hit must not add a costlog record"

        # 3) /admin/costs auth: 401 without token, 200 with Bearer token.
        print("3) GET /admin/costs")
        no_token = client.get(f"{BASE_URL}/admin/costs")
        print(f"   without token : HTTP {no_token.status_code}")
        assert no_token.status_code == 401, f"expected 401 without token, got {no_token.status_code}"

        wrong_token = client.get(
            f"{BASE_URL}/admin/costs",
            headers={"Authorization": "Bearer definitely-wrong-token"},
        )
        print(f"   wrong token   : HTTP {wrong_token.status_code}")
        assert wrong_token.status_code == 401, f"expected 401 with wrong token, got {wrong_token.status_code}"

        auth_headers = {"Authorization": f"Bearer {ADMIN_TOKEN}"}
        authed = client.get(f"{BASE_URL}/admin/costs", headers=auth_headers)
        print(f"   with token    : HTTP {authed.status_code}")
        assert authed.status_code == 200, f"expected 200 with token, got {authed.status_code}: {authed.text}"

        summary = authed.json()
        print("   aggregate (all time):")
        print(json.dumps(summary, indent=2))
        assert summary["total_requests"] == log_after_second, (
            f"admin total_requests {summary['total_requests']} != costlog length {log_after_second}"
        )
        for key in (
            "total_requests",
            "total_prompt_tokens",
            "total_completion_tokens",
            "total_estimated_cost_usd",
            "by_model",
        ):
            assert key in summary, f"missing {key!r} in /admin/costs response"
        assert record["model"] in summary["by_model"], "by_model missing the called model"
        bucket = summary["by_model"][record["model"]]
        assert bucket["total_requests"] >= 1
        assert summary["total_prompt_tokens"] >= record["prompt_tokens"]
        assert summary["total_completion_tokens"] >= record["completion_tokens"]
        assert summary["total_estimated_cost_usd"] > 0

        # Filter checks: hours=N and since=<ISO> should both include this run.
        recent = client.get(f"{BASE_URL}/admin/costs?hours=1", headers=auth_headers)
        print(f"   ?hours=1      : HTTP {recent.status_code}, total_requests={recent.json().get('total_requests')}")
        assert recent.status_code == 200
        assert recent.json()["total_requests"] >= 1

        since = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        since_resp = client.get(
            f"{BASE_URL}/admin/costs",
            params={"since": since},
            headers=auth_headers,
        )
        print(f"   ?since=...    : HTTP {since_resp.status_code}, total_requests={since_resp.json().get('total_requests')}")
        assert since_resp.status_code == 200
        assert since_resp.json()["total_requests"] >= 1

    r.close()
    print(
        "\nPASS: fresh call logged exactly one record, cache hit logged none, "
        "/admin/costs returned 401 without a token and 200 with it."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
