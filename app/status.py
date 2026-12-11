"""Live status server and CLI (``python -m app.status``)."""

import argparse
import asyncio
import json
import logging
import os
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from app._version import __version__

logger = logging.getLogger(__name__)

_DEFAULT_STATUS_HOST = "127.0.0.1"
_DEFAULT_STATUS_PORT = 8080


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


@dataclass
class DeliveryStats:
    """In-memory delivery counters shared with the status endpoint."""

    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    sent: int = 0
    failed: int = 0
    retrying: int = 0
    last_sent_at: str | None = None
    last_error: str | None = None

    def record_sent(self) -> None:
        self.sent += 1
        self.last_sent_at = _utc_now_iso()

    def record_failure(self, error: str) -> None:
        self.failed += 1
        self.last_error = error

    def record_retry_error(self, error: str) -> None:
        self.last_error = error


def format_duration(seconds: int) -> str:
    """Format a non-negative number of seconds as a short human duration."""
    seconds = max(0, int(seconds))
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def format_status(data: dict[str, Any]) -> str:
    """Render status JSON into a compact terminal summary."""
    version = data.get("version", "unknown")
    uptime = format_duration(data.get("uptime_seconds", 0))
    gmail = data.get("gmail", {})
    if gmail.get("ok"):
        expires_in = format_duration(gmail.get("expires_in", 0))
        gmail_line = f"OK (token valid, expires in {expires_in})"
    else:
        reason = gmail.get("status", "unknown")
        err = gmail.get("error", "")
        gmail_line = f"ERROR ({reason}: {err})" if err else f"ERROR ({reason})"

    emails = data.get("emails", {})
    last_sent = data.get("last_sent_at") or "never"
    last_err = data.get("last_error") or "none"

    return "\n".join(
        [
            f"SMTP2API v{version} (uptime: {uptime})",
            f"Gmail API: {gmail_line}",
            (
                f"Emails:    queued={emails.get('queued', 0)}  "
                f"retrying={emails.get('retrying', 0)}  "
                f"sent={emails.get('sent', 0)}  "
                f"failed={emails.get('failed', 0)}"
            ),
            f"Last sent: {last_sent}",
            f"Last err:  {last_err}",
        ]
    )


def _build_payload(queue: asyncio.Queue[Any], gmail_status: dict[str, Any], stats: DeliveryStats) -> dict[str, Any]:
    uptime = int((datetime.now(UTC) - stats.started_at).total_seconds())
    return {
        "version": __version__,
        "uptime_seconds": max(0, uptime),
        "gmail": gmail_status,
        "emails": {
            "queued": queue.qsize(),
            "retrying": stats.retrying,
            "sent": stats.sent,
            "failed": stats.failed,
        },
        "last_sent_at": stats.last_sent_at,
        "last_error": stats.last_error,
    }


async def start_status_server(
    queue: asyncio.Queue[Any],
    cred_manager: Any,
    stats: DeliveryStats,
    *,
    host: str | None = None,
    port: int | None = None,
) -> asyncio.AbstractServer:
    """Start a localhost HTTP server exposing ``GET /status`` as JSON."""
    bind_host = host or os.environ.get("STATUS_HOST", _DEFAULT_STATUS_HOST)
    bind_port = port if port is not None else int(os.environ.get("STATUS_PORT", str(_DEFAULT_STATUS_PORT)))

    async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            try:
                request_line = await asyncio.wait_for(reader.readline(), timeout=2.0)
            except TimeoutError, ValueError, OSError:
                return
            if not request_line:
                return

            for _ in range(64):
                try:
                    header_line = await asyncio.wait_for(reader.readline(), timeout=2.0)
                except TimeoutError, ValueError, OSError:
                    return
                if not header_line or header_line in (b"\r\n", b"\n"):
                    break

            parts = request_line.decode("ascii", errors="replace").split()
            method = parts[0] if len(parts) >= 1 else ""
            path = parts[1].split("?", 1)[0] if len(parts) >= 2 else ""

            if method != "GET" or path != "/status":
                body = b'{"error":"not found"}\n'
                status_line = "HTTP/1.1 404 Not Found"
            else:
                try:
                    gmail_status = await asyncio.wait_for(
                        asyncio.to_thread(cred_manager.check_status),
                        timeout=8.0,
                    )
                except TimeoutError:
                    gmail_status = {"ok": False, "status": "timeout", "error": "Gmail check timed out"}
                payload = _build_payload(queue, gmail_status, stats)
                body = (json.dumps(payload) + "\n").encode("utf-8")
                status_line = "HTTP/1.1 200 OK" if gmail_status.get("ok") else "HTTP/1.1 503 Service Unavailable"

            headers = (
                f"{status_line}\r\n"
                "Content-Type: application/json\r\n"
                f"Content-Length: {len(body)}\r\n"
                "Connection: close\r\n"
                "\r\n"
            ).encode("ascii")
            writer.write(headers + body)
            await writer.drain()
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    server = await asyncio.start_server(_handle, bind_host, bind_port)
    actual_port = server.sockets[0].getsockname()[1] if server.sockets else bind_port
    logger.info("Status server listening on http://%s:%d/status", bind_host, actual_port)
    return server


def main(argv: list[str] | None = None) -> int:
    """Query the running SMTP2API status endpoint and print a summary."""
    default_host = os.environ.get("STATUS_HOST", _DEFAULT_STATUS_HOST)
    default_port = int(os.environ.get("STATUS_PORT", str(_DEFAULT_STATUS_PORT)))
    parser = argparse.ArgumentParser(prog="python -m app.status", description="Show live SMTP2API status")
    parser.add_argument("--json", action="store_true", help="Print raw JSON output")
    parser.add_argument(
        "--url",
        default=f"http://{default_host}:{default_port}/status",
        help="Status endpoint URL",
    )
    args = parser.parse_args(argv)

    raw_body: bytes
    try:
        with urllib.request.urlopen(args.url, timeout=10.0) as resp:
            raw_body = resp.read()
    except urllib.error.HTTPError as exc:
        raw_body = exc.read()
        exc.close()
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        print(f"SMTP2API unreachable at {args.url}: {exc}", file=sys.stderr)
        return 1

    try:
        data = json.loads(raw_body.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        print(f"Invalid status response from {args.url}: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(data, indent=2))
    else:
        print(format_status(data))
    return 0 if data.get("gmail", {}).get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
