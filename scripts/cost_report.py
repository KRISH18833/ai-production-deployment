"""Spend summary for the Redis ``costlog`` list.

Reads per-call token/cost records written by cost.py, keeps the last N hours
(default 24), prints totals grouped by model and by hour (UTC), and writes the
same plain-text report to reports/cost_summary.md.

Usage:
    python scripts/cost_report.py [--hours N]
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import redis
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT = PROJECT_ROOT / "reports" / "cost_summary.md"
COSTLOG_KEY = "costlog"
DEFAULT_REDIS_URL = "redis://127.0.0.1:6379/0"
DEFAULT_HOURS = 24.0


def parse_timestamp(value: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp into an aware UTC datetime, or None."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _empty_bucket() -> dict[str, Any]:
    return {
        "requests": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "cost_usd": 0.0,
        "unpriced": 0,
    }


def _as_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    return 0


def _add_to_bucket(bucket: dict[str, Any], record: dict[str, Any]) -> None:
    bucket["requests"] += 1
    bucket["prompt_tokens"] += _as_int(record.get("prompt_tokens"))
    bucket["completion_tokens"] += _as_int(record.get("completion_tokens"))
    bucket["total_tokens"] += _as_int(record.get("total_tokens"))
    raw_cost = record.get("estimated_cost_usd")
    if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool):
        bucket["cost_usd"] += float(raw_cost)
    else:
        bucket["unpriced"] += 1


def _format_cost(bucket: dict[str, Any]) -> str:
    text = f"${bucket['cost_usd']:.6f}"
    if bucket["unpriced"]:
        text += f" (+{bucket['unpriced']} unpriced)"
    return text


def _render_table(headers: list[str], rows: list[list[str]], right_align: set[int]) -> str:
    widths = [len(header) for header in headers]
    for row in rows:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], len(cell))

    def format_row(row: list[str]) -> str:
        cells = []
        for index, cell in enumerate(row):
            if index in right_align:
                cells.append(cell.rjust(widths[index]))
            else:
                cells.append(cell.ljust(widths[index]))
        return "  ".join(cells).rstrip()

    lines = [format_row(headers), "  ".join("-" * width for width in widths)]
    lines.extend(format_row(row) for row in rows)
    return "\n".join(lines)


def build_report(hours: float, now: datetime | None = None) -> tuple[str, int, int]:
    """Read costlog from Redis and return (plain_text_report, in_window, total)."""
    load_dotenv(PROJECT_ROOT / ".env")
    redis_url = os.getenv("REDIS_URL") or DEFAULT_REDIS_URL
    generated_at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    cutoff = generated_at - timedelta(hours=hours)

    client = redis.from_url(
        redis_url,
        decode_responses=True,
        socket_connect_timeout=2.0,
        socket_timeout=2.0,
    )
    try:
        raw_records = client.lrange(COSTLOG_KEY, 0, -1)
    finally:
        client.close()

    by_model: dict[str, dict[str, Any]] = defaultdict(_empty_bucket)
    by_hour: dict[str, dict[str, Any]] = defaultdict(_empty_bucket)
    totals = _empty_bucket()
    skipped_old = 0
    skipped_bad = 0
    in_window = 0

    for raw in raw_records:
        try:
            record = json.loads(raw)
        except (TypeError, ValueError):
            skipped_bad += 1
            continue
        if not isinstance(record, dict):
            skipped_bad += 1
            continue

        timestamp = parse_timestamp(record.get("timestamp"))
        if timestamp is None:
            skipped_bad += 1
            continue
        if timestamp < cutoff:
            skipped_old += 1
            continue

        in_window += 1
        model = str(record.get("model") or "unknown")
        hour_key = timestamp.strftime("%Y-%m-%d %H:00")
        _add_to_bucket(by_model[model], record)
        _add_to_bucket(by_hour[hour_key], record)
        _add_to_bucket(totals, record)

    headers = [
        "Model",
        "Requests",
        "Prompt tokens",
        "Completion tokens",
        "Total tokens",
        "Est. cost (USD)",
    ]
    right = {1, 2, 3, 4, 5}
    model_rows = [
        [
            model,
            str(bucket["requests"]),
            str(bucket["prompt_tokens"]),
            str(bucket["completion_tokens"]),
            str(bucket["total_tokens"]),
            _format_cost(bucket),
        ]
        for model, bucket in sorted(by_model.items())
    ]
    model_rows.append(
        [
            "TOTAL",
            str(totals["requests"]),
            str(totals["prompt_tokens"]),
            str(totals["completion_tokens"]),
            str(totals["total_tokens"]),
            _format_cost(totals),
        ]
    )

    hour_headers = [
        "Hour (UTC)",
        "Requests",
        "Prompt tokens",
        "Completion tokens",
        "Total tokens",
        "Est. cost (USD)",
    ]
    hour_rows = [
        [
            hour,
            str(bucket["requests"]),
            str(bucket["prompt_tokens"]),
            str(bucket["completion_tokens"]),
            str(bucket["total_tokens"]),
            _format_cost(bucket),
        ]
        for hour, bucket in sorted(by_hour.items())
    ]
    hour_rows.append(
        [
            "TOTAL",
            str(totals["requests"]),
            str(totals["prompt_tokens"]),
            str(totals["completion_tokens"]),
            str(totals["total_tokens"]),
            _format_cost(totals),
        ]
    )

    lines = [
        f"Cost summary - last {hours:g} hours",
        f"Generated (UTC): {generated_at.isoformat()}",
        f"Window start (UTC): {cutoff.isoformat()}",
        f"Source: Redis list '{COSTLOG_KEY}'",
        (
            f"Records: {in_window} in window / {len(raw_records)} total"
            + (f" ({skipped_old} older than window skipped)" if skipped_old else "")
            + (f" ({skipped_bad} malformed skipped)" if skipped_bad else "")
        ),
    ]
    if totals["unpriced"]:
        lines.append(
            f"Unpriced records in window: {totals['unpriced']} "
            "(estimated_cost_usd was null; excluded from cost totals)"
        )

    lines.extend(
        [
            "",
            "By model",
            _render_table(headers, model_rows, right),
            "",
            "By hour (UTC)",
            _render_table(hour_headers, hour_rows, right),
        ]
    )
    if in_window == 0:
        lines.extend(["", "No costlog records in this window."])

    return "\n".join(lines), in_window, len(raw_records)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Summarize Redis costlog usage/cost by model and by hour (UTC)."
    )
    parser.add_argument(
        "--hours",
        type=float,
        default=DEFAULT_HOURS,
        metavar="N",
        help="lookback window in hours (default: 24)",
    )
    args = parser.parse_args()
    if not math.isfinite(args.hours) or args.hours <= 0:
        parser.error("--hours must be a positive number")

    try:
        report, _, _ = build_report(args.hours)
    except Exception as exc:
        print(
            f"ERROR: cannot read Redis list '{COSTLOG_KEY}': "
            f"{type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return 1

    DEFAULT_OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    DEFAULT_OUTPUT.write_text(report + "\n", encoding="utf-8")
    print(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
