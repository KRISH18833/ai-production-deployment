"""Redis response cache for single-turn POST /chat requests."""

import hashlib
import logging
import os

from redis.asyncio import Redis

logger = logging.getLogger(__name__)

DEFAULT_REDIS_URL = "redis://127.0.0.1:6379/0"
DEFAULT_CACHE_TTL_SECONDS = 3600

_clients: dict[str, Redis] = {}


def normalize_message(message: str) -> str:
    """Normalize a message for cache lookups: trim whitespace, lowercase."""
    return message.strip().lower()


def build_cache_key(message: str, model: str) -> str:
    """
    Build the Redis cache key for a single-turn message.

    Key format: cache:chat:{sha256("{model}:{normalized_message}")}
    The model name is part of the hash so switching GEMINI_MODEL never serves
    an answer produced by a different model.
    """
    normalized = normalize_message(message)
    digest = hashlib.sha256(f"{model}:{normalized}".encode("utf-8")).hexdigest()
    return f"cache:chat:{digest}"


def _redis_url() -> str:
    return os.getenv("REDIS_URL") or DEFAULT_REDIS_URL


def _cache_ttl_seconds() -> int:
    return int(os.getenv("CACHE_TTL_SECONDS", str(DEFAULT_CACHE_TTL_SECONDS)))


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


async def get_cached_reply(message: str, model: str) -> str | None:
    """
    Return the cached reply for a message/model pair, or None on a miss.

    Fails open: if Redis is unreachable, logs a warning and returns None so
    the caller proceeds with a normal LLM call.
    """
    key = build_cache_key(message, model)
    try:
        return await _get_client().get(key)
    except Exception as exc:
        logger.warning(
            "Response cache unavailable on GET (%s: %s); calling the LLM normally",
            type(exc).__name__,
            exc,
        )
        return None


async def store_cached_reply(message: str, model: str, reply: str) -> None:
    """
    Store a successful reply under the message/model cache key with a TTL.

    Fails open: if Redis is unreachable, logs a warning and returns without
    raising, so the already-generated reply is still returned to the client.
    """
    key = build_cache_key(message, model)
    ttl = _cache_ttl_seconds()
    if ttl <= 0:
        return
    try:
        await _get_client().set(key, reply, ex=ttl)
    except Exception as exc:
        logger.warning(
            "Response cache unavailable on SET (%s: %s); reply not cached",
            type(exc).__name__,
            exc,
        )
