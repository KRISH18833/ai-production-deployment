"""Per-call token usage and cost tracking for real Gemini API calls."""

import json
import logging
import os
from datetime import datetime, timedelta, timezone

from redis.asyncio import Redis

logger = logging.getLogger(__name__)

COSTLOG_KEY = "costlog"
DEFAULT_REDIS_URL = "redis://127.0.0.1:6379/0"

# Gemini Developer API list pricing, Standard (paid) tier, in USD per 1M tokens.
# Source: https://ai.google.dev/gemini-api/docs/pricing
# Checked: 2026-12-27
#   gemini-3.5-flash-lite: input $0.30 (text/image/video/audio), output $2.50
PRICING: dict[str, dict[str, float]] = {
    "gemini-3.5-flash-lite": {"input": 0.30, "output": 2.50},
}

_clients: dict[str, Redis] = {}


def _redis_url() -> str:
    return os.getenv("REDIS_URL") or DEFAULT_REDIS_URL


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


def estimate_cost_usd(
    model: str, prompt_tokens: int, completion_tokens: int
) -> float | None:
    """
    Estimate the USD cost of a single call from PRICING.

    Returns None (and logs a warning) when the model has no pricing entry;
    costs are never guessed for unpriced models.
    """
    rates = PRICING.get(model)
    if rates is None:
        logger.warning(
            "No pricing configured for model %r; estimated_cost_usd will be null",
            model,
        )
        return None
    return (
        prompt_tokens * rates["input"] / 1e6
        + completion_tokens * rates["output"] / 1e6
    )


def extract_usage(response: object) -> tuple[int, int, int]:
    """Read (prompt, completion, total) token counts from a Gemini response."""
    usage = getattr(response, "usage_metadata", None)
    if usage is None:
        logger.warning(
            "Gemini response has no usage_metadata; logging zero token counts"
        )
        return 0, 0, 0
    prompt_tokens = int(getattr(usage, "prompt_token_count", None) or 0)
    completion_tokens = int(getattr(usage, "candidates_token_count", None) or 0)
    total_tokens = int(getattr(usage, "total_token_count", None) or 0)
    return prompt_tokens, completion_tokens, total_tokens


async def log_gemini_call(
    response: object,
    *,
    model: str,
    endpoint: str,
    conversation_id: str | None,
    ip: str,
) -> dict:
    """
    Append one JSON record for a real Gemini call to the Redis list "costlog".

    Fails open: if Redis is unreachable, logs a warning and returns the record
    without raising, so the chat reply is still returned to the client.
    """
    prompt_tokens, completion_tokens, total_tokens = extract_usage(response)
    record = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "model": model,
        "endpoint": endpoint,
        "conversation_id": conversation_id,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "estimated_cost_usd": estimate_cost_usd(
            model, prompt_tokens, completion_tokens
        ),
        "ip": ip,
    }
    try:
        await _get_client().rpush(COSTLOG_KEY, json.dumps(record))
    except Exception as exc:
        logger.warning(
            "Cost logging unavailable (%s: %s); reply returned without logging cost",
            type(exc).__name__,
            exc,
        )
    return record


def _parse_iso_timestamp(value: str) -> datetime:
    """Parse an ISO-8601 timestamp (accepts trailing 'Z'); assumes UTC if naive."""
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except (AttributeError, ValueError) as exc:
        raise ValueError(
            f"Invalid ISO-8601 timestamp: {value!r}"
        ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _resolve_cutoff(since: str | None, hours: float | None) -> datetime | None:
    if since is not None and hours is not None:
        raise ValueError("Provide either 'since' or 'hours', not both.")
    if since is not None:
        return _parse_iso_timestamp(since)
    if hours is not None:
        if hours < 0:
            raise ValueError("'hours' must be non-negative.")
        return datetime.now(timezone.utc) - timedelta(hours=hours)
    return None


async def summarize_costs(
    since: str | None = None, hours: float | None = None
) -> dict:
    """
    Aggregate records from the Redis list "costlog", optionally filtered by
    since=<ISO-8601 timestamp> or hours=<lookback window>.
    """
    cutoff = _resolve_cutoff(since, hours)
    try:
        raw_records = await _get_client().lrange(COSTLOG_KEY, 0, -1)
    except Exception as exc:
        logger.warning(
            "Cost log unavailable (%s: %s); cannot build summary",
            type(exc).__name__,
            exc,
        )
        raise

    summary: dict = {
        "total_requests": 0,
        "total_prompt_tokens": 0,
        "total_completion_tokens": 0,
        "total_estimated_cost_usd": 0.0,
        "by_model": {},
    }

    for raw in raw_records:
        try:
            record = json.loads(raw)
        except (TypeError, ValueError):
            logger.warning("Skipping malformed costlog record")
            continue
        if not isinstance(record, dict):
            logger.warning("Skipping non-object costlog record")
            continue

        if cutoff is not None:
            ts_raw = record.get("timestamp")
            if not isinstance(ts_raw, str):
                continue
            try:
                ts = _parse_iso_timestamp(ts_raw)
            except ValueError:
                logger.warning("Skipping costlog record with invalid timestamp")
                continue
            if ts < cutoff:
                continue

        model = str(record.get("model") or "unknown")
        prompt_tokens = int(record.get("prompt_tokens") or 0)
        completion_tokens = int(record.get("completion_tokens") or 0)
        total_tokens = int(record.get("total_tokens") or 0)
        raw_cost = record.get("estimated_cost_usd")
        cost_usd = float(raw_cost) if isinstance(raw_cost, (int, float)) else 0.0

        bucket = summary["by_model"].setdefault(
            model,
            {
                "total_requests": 0,
                "total_prompt_tokens": 0,
                "total_completion_tokens": 0,
                "total_tokens": 0,
                "total_estimated_cost_usd": 0.0,
            },
        )
        summary["total_requests"] += 1
        summary["total_prompt_tokens"] += prompt_tokens
        summary["total_completion_tokens"] += completion_tokens
        summary["total_estimated_cost_usd"] += cost_usd
        bucket["total_requests"] += 1
        bucket["total_prompt_tokens"] += prompt_tokens
        bucket["total_completion_tokens"] += completion_tokens
        bucket["total_tokens"] += total_tokens
        bucket["total_estimated_cost_usd"] += cost_usd

    return summary
