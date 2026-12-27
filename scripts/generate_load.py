"""Mixed-workload load generator for the live POST /chat endpoint.

Workload:
  1. 25 distinct questions, each sent once
  2. the same 5 questions repeated once each
  3. one burst of 12 identical requests from a single IP (to trigger the 429)

Each request's status, X-Cache header, latency, and conversation_id (plus
phase, source IP, message, and Retry-After) are written to
reports/load_results.csv.

Usage:
    python scripts/generate_load.py [--base-url URL] [--output PATH]

Rate limiting note: the local server defaults to RATE_LIMIT_PER_MINUTE=10 per
IP per 60 seconds. When --base-url is a loopback URL, this script uses a fresh
random 127.x.y.z block so that each distinct question and its repeat come from
their own loopback source IP, and the 12-request burst comes from one dedicated
loopback IP. That keeps the 429s confined to the burst. Use --single-source-ip
to send everything from the default single source IP instead (useful against a
server with a higher limit or behind a trusted proxy).
"""

from __future__ import annotations

import argparse
import csv
import ipaddress
import math
import secrets
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BASE_URL = "http://127.0.0.1:8000"
DEFAULT_OUTPUT = PROJECT_ROOT / "reports" / "load_results.csv"

QUESTIONS: list[str] = [
    "State Newton's first law of motion in one sentence.",
    "What is the SI unit of electrical resistance?",
    "Define velocity and give its SI unit.",
    "What is the chemical formula for water?",
    "Explain the difference between AC and DC current in one sentence.",
    "What does Kirchhoff's current law state?",
    "Define kinetic energy and give its SI unit.",
    "What is the standard value of acceleration due to gravity on Earth?",
    "Explain the function of a diode in a circuit.",
    "What is the Pythagorean theorem?",
    "Define wavelength and give its SI unit.",
    "What is the difference between a conductor and an insulator?",
    "State the first law of thermodynamics.",
    "What is the binary representation of the decimal number 10?",
    "Explain what a pointer is in C programming.",
    "What is the derivative of x squared with respect to x?",
    "Define electric current and give its SI unit.",
    "What is the purpose of a capacitor in a circuit?",
    "State Newton's third law of motion.",
    "What is the atomic number of carbon?",
    "Explain the difference between a stack and a queue.",
    "What is the SI unit of force?",
    "Define frequency and give its SI unit.",
    "What does the central limit theorem state briefly?",
    "Explain the difference between == and === in JavaScript.",
]

REPEAT_COUNT = 5
BURST_COUNT = 12
BURST_MESSAGE = "Burst test: state the SI unit of power in one sentence."

CSV_FIELDS = [
    "phase",
    "phase_index",
    "overall_index",
    "source_ip",
    "message",
    "status",
    "x_cache",
    "latency_ms",
    "retry_after",
    "conversation_id",
]


def _is_loopback_url(base_url: str) -> bool:
    host = (urlparse(base_url).hostname or "").strip().lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _new_loopback_block() -> str:
    """Return a fresh random 127.a.b prefix (1 <= a,b <= 254)."""
    return f"127.{secrets.randbelow(254) + 1}.{secrets.randbelow(254) + 1}"


class ClientPool:
    """Create one HTTP client per source IP (or one default client)."""

    def __init__(self, timeout: float) -> None:
        self.timeout = timeout
        self._clients: dict[str, httpx.Client] = {}

    def get(self, source_ip: str | None) -> httpx.Client:
        key = source_ip or ""
        client = self._clients.get(key)
        if client is None:
            if source_ip:
                transport = httpx.HTTPTransport(local_address=source_ip)
                client = httpx.Client(timeout=self.timeout, transport=transport)
            else:
                client = httpx.Client(timeout=self.timeout)
            self._clients[key] = client
        return client

    def close(self) -> None:
        for client in self._clients.values():
            client.close()
        self._clients.clear()


def send_chat(
    client: httpx.Client,
    url: str,
    *,
    phase: str,
    phase_index: int,
    overall_index: int,
    source_ip: str,
    message: str,
) -> dict[str, Any]:
    started = time.perf_counter()
    status = 0
    x_cache = ""
    retry_after = ""
    conversation_id = ""
    try:
        response = client.post(url, json={"message": message})
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        status = response.status_code
        x_cache = response.headers.get("x-cache", "") or ""
        retry_after = response.headers.get("retry-after", "") or ""
        try:
            payload = response.json()
            if isinstance(payload, dict) and payload.get("conversation_id") is not None:
                conversation_id = str(payload["conversation_id"])
        except ValueError:
            pass
    except httpx.HTTPError as exc:
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        print(
            f"WARNING: {phase} #{phase_index} request failed: "
            f"{type(exc).__name__}: {exc}",
            file=sys.stderr,
        )

    return {
        "phase": phase,
        "phase_index": phase_index,
        "overall_index": overall_index,
        "source_ip": source_ip,
        "message": message,
        "status": status,
        "x_cache": x_cache,
        "latency_ms": f"{elapsed_ms:.3f}",
        "retry_after": retry_after,
        "conversation_id": conversation_id,
    }


def _counts(rows: list[dict[str, Any]], field: str) -> dict[Any, int]:
    return dict(sorted(Counter(row[field] for row in rows).items(), key=lambda kv: str(kv[0])))


def _display_path(path: Path) -> str:
    try:
        return path.resolve().relative_to(PROJECT_ROOT).as_posix()
    except ValueError:
        return str(path)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Send the mixed /chat load workload and write reports/load_results.csv."
    )
    parser.add_argument(
        "--base-url",
        default=DEFAULT_BASE_URL,
        help=f"API base URL (default: {DEFAULT_BASE_URL})",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="CSV output path (default: reports/load_results.csv)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=90.0,
        help="per-request HTTP timeout in seconds (default: 90)",
    )
    parser.add_argument(
        "--delay-seconds",
        type=float,
        default=0.0,
        metavar="D",
        help=(
            "optional pause after each distinct request and before the burst "
            "(default: 0; e.g. 3.5 keeps 26 real LLM calls under a 15 RPM "
            "upstream Gemini quota)"
        ),
    )
    source_group = parser.add_mutually_exclusive_group()
    source_group.add_argument(
        "--spread-source-ips",
        dest="spread",
        action="store_true",
        default=None,
        help=(
            "use distinct loopback source IPs per question and a dedicated burst IP "
            "(only valid against a loopback server)"
        ),
    )
    source_group.add_argument(
        "--single-source-ip",
        dest="spread",
        action="store_false",
        help="send every request from the default single source IP",
    )
    args = parser.parse_args()
    if not math.isfinite(args.delay_seconds) or args.delay_seconds < 0:
        parser.error("--delay-seconds must be a non-negative number")

    base_url = args.base_url.rstrip("/")
    chat_url = f"{base_url}/chat"
    output_path = Path(args.output).expanduser() if args.output else DEFAULT_OUTPUT

    loopback = _is_loopback_url(base_url)
    spread = loopback if args.spread is None else args.spread
    if spread and not loopback:
        parser.error(
            "--spread-source-ips requires a loopback --base-url "
            "(127.0.0.0/8 or localhost); omit it for remote servers"
        )

    if spread:
        block = _new_loopback_block()
        question_ips = [f"{block}.{index + 1}" for index in range(len(QUESTIONS))]
        burst_ip = f"{block}.200"
        burst_source: str | None = burst_ip
        mode_text = (
            f"spread loopback IPs {question_ips[0]}..{question_ips[-1]}, "
            f"burst {burst_ip}"
        )
    else:
        question_ips = ["default"] * len(QUESTIONS)
        burst_ip = "default"
        burst_source = None
        mode_text = "single default source IP"

    print(f"base URL : {base_url}")
    print(f"source   : {mode_text}")
    print(f"workload : {len(QUESTIONS)} distinct, {REPEAT_COUNT} repeated, {BURST_COUNT} burst")
    if args.delay_seconds:
        print(f"pacing   : {args.delay_seconds:g} s pause after each distinct request")
    print()

    rows: list[dict[str, Any]] = []
    pool = ClientPool(args.timeout)
    overall_index = 0
    try:
        # 1) 25 distinct questions, each sent once.
        for index, message in enumerate(QUESTIONS, start=1):
            overall_index += 1
            source_ip = question_ips[index - 1]
            row = send_chat(
                pool.get(None if not spread else source_ip),
                chat_url,
                phase="distinct",
                phase_index=index,
                overall_index=overall_index,
                source_ip=source_ip,
                message=message,
            )
            rows.append(row)
            print(
                f"distinct #{index:02d}: HTTP {row['status']} "
                f"X-Cache={row['x_cache'] or '-'} {float(row['latency_ms']):.1f} ms"
            )
            if args.delay_seconds:
                time.sleep(args.delay_seconds)

        # 2) The same 5 questions repeated once each.
        for index in range(1, REPEAT_COUNT + 1):
            overall_index += 1
            message = QUESTIONS[index - 1]
            source_ip = question_ips[index - 1]
            row = send_chat(
                pool.get(None if not spread else source_ip),
                chat_url,
                phase="repeat",
                phase_index=index,
                overall_index=overall_index,
                source_ip=source_ip,
                message=message,
            )
            rows.append(row)
            print(
                f"repeat   #{index:02d}: HTTP {row['status']} "
                f"X-Cache={row['x_cache'] or '-'} {float(row['latency_ms']):.1f} ms"
            )

        # 3) One burst of 12 identical requests from one IP.
        burst_client = pool.get(burst_source)
        for index in range(1, BURST_COUNT + 1):
            overall_index += 1
            row = send_chat(
                burst_client,
                chat_url,
                phase="burst",
                phase_index=index,
                overall_index=overall_index,
                source_ip=burst_ip,
                message=BURST_MESSAGE,
            )
            rows.append(row)
            retry = f" Retry-After={row['retry_after']}" if row["retry_after"] else ""
            print(
                f"burst    #{index:02d}: HTTP {row['status']} "
                f"X-Cache={row['x_cache'] or '-'} {float(row['latency_ms']):.1f} ms{retry}"
            )
    finally:
        pool.close()

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS)
        writer.writeheader()
        writer.writerows(rows)

    print()
    for phase in ("distinct", "repeat", "burst"):
        phase_rows = [row for row in rows if row["phase"] == phase]
        print(
            f"{phase:8s}: {len(phase_rows)} requests | "
            f"statuses={_counts(phase_rows, 'status')} | "
            f"X-Cache={_counts(phase_rows, 'x_cache')}"
        )

    print()
    distinct_by_index = {
        row["phase_index"]: row for row in rows if row["phase"] == "distinct"
    }
    print("Repeated questions (initial MISS -> repeated HIT):")
    for row in (row for row in rows if row["phase"] == "repeat"):
        initial = distinct_by_index[row["phase_index"]]
        print(
            f"  Q{row['phase_index']}: "
            f"initial HTTP {initial['status']} {initial['x_cache']} "
            f"{float(initial['latency_ms']):.1f} ms -> "
            f"repeated HTTP {row['status']} {row['x_cache']} "
            f"{float(row['latency_ms']):.1f} ms"
        )

    burst_rows = [row for row in rows if row["phase"] == "burst"]
    print()
    print(f"Burst requests (source IP {burst_ip}):")
    for row in burst_rows:
        retry = f" Retry-After={row['retry_after']}" if row["retry_after"] else ""
        print(
            f"  #{row['phase_index']:02d} HTTP {row['status']} "
            f"X-Cache={row['x_cache'] or '-'} {float(row['latency_ms']):.1f} ms{retry}"
        )
    if not any(row["status"] == 429 for row in burst_rows):
        print(
            "NOTE: the burst did not trigger any 429 (server limit may be higher than 10/min "
            "or the source IP had remaining window capacity).",
            file=sys.stderr,
        )

    print()
    print(f"Saved {len(rows)} rows to {_display_path(output_path)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
