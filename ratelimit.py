"""Per-IP Redis sliding-window rate limiting for the /chat endpoint."""

import logging
import os
import time
import uuid

from fastapi import Request
from redis.asyncio import Redis

logger = logging.getLogger(__name__)

WINDOW_SECONDS = 60
WINDOW_MS = WINDOW_SECONDS * 1000
DEFAULT_REDIS_URL = "redis://127.0.0.1:6379/0"
DEFAULT_RATE_LIMIT_PER_MINUTE = 10

# Remove sorted-set entries older than the window, count what remains, and add
# the current timestamp only if the count is still under the limit. Runs
# atomically in Redis so concurrent requests cannot exceed the limit.
_SLIDING_WINDOW_LUA = """
local key = KEYS[1]
local now_ms = tonumber(ARGV[1])
local window_ms = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local member = ARGV[4]

redis.call('ZREMRANGEBYSCORE', key, '-inf', now_ms - window_ms)
if redis.call('ZCARD', key) < limit then
    redis.call('ZADD', key, now_ms, member)
    redis.call('PEXPIRE', key, window_ms)
    return {1, 0}
end

local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
local retry_after = math.ceil(window_ms / 1000)
if oldest[2] then
    retry_after = math.ceil((window_ms - (now_ms - tonumber(oldest[2]))) / 1000)
    if retry_after < 1 then
        retry_after = 1
    end
end
return {0, retry_after}
"""

_clients: dict[str, Redis] = {}


def _redis_url() -> str:
    return os.getenv("REDIS_URL") or DEFAULT_REDIS_URL


def _rate_limit_per_minute() -> int:
    return int(os.getenv("RATE_LIMIT_PER_MINUTE", str(DEFAULT_RATE_LIMIT_PER_MINUTE)))


def _trust_proxy() -> bool:
    return os.getenv("TRUST_PROXY", "false").strip().lower() == "true"


def _get_client() -> Redis:
    url = _redis_url()
    client = _clients.get(url)
    if client is None:
        client = Redis.from_url(
            url,
            decode_responses=True,
            socket_connect_timeout=1.0,
            socket_timeout=1.0,
        )
        _clients[url] = client
    return client


def get_client_ip(request: Request) -> str:
    """Resolve the client IP; X-Forwarded-For is honored only if TRUST_PROXY=true."""
    if _trust_proxy():
        forwarded_for = request.headers.get("x-forwarded-for", "")
        first_hop = forwarded_for.split(",")[0].strip()
        if first_hop:
            return first_hop
    return request.client.host if request.client else "unknown"


async def check_rate_limit(request: Request) -> int | None:
    """
    Apply the per-IP sliding-window limit for a /chat request.

    Returns None when the request is allowed (and records it in the window),
    or the number of seconds to wait when the limit is exceeded. Fails open
    (returns None) with a warning if Redis is unreachable.
    """
    ip = get_client_ip(request)
    key = f"ratelimit:{ip}"
    now_ms = int(time.time() * 1000)
    member = f"{now_ms}:{uuid.uuid4().hex}"
    limit = _rate_limit_per_minute()

    try:
        allowed, retry_after = await _get_client().eval(
            _SLIDING_WINDOW_LUA, 1, key, now_ms, WINDOW_MS, limit, member
        )
    except Exception as exc:
        logger.warning(
            "Rate limiter unavailable (%s: %s); failing open for %s",
            type(exc).__name__,
            exc,
            ip,
        )
        return None

    if int(allowed) == 1:
        return None
    return int(retry_after)
