"""Application entry point.

Wires the SMTP inbound adapter to the Gmail egress adapter via an
asyncio.Queue and runs the event loop until a shutdown signal is received.

OAuth2 credentials are validated synchronously at startup (before asyncio
takes over). If no token exists, the console authorization flow runs and
the user is prompted to paste an authorization code before the server
accepts any SMTP connections.
"""

import asyncio
import logging
import os
import signal

from app._version import __version__
from app.adapters.inbound.smtp_handler import create_smtp_controller
from app.adapters.outbound.gmail_client import (
    GmailClient,
    GmailCredentialManager,
    GmailSendError,
)
from app.domain.models.email import InboundEmail
from app.status import DeliveryStats, start_status_server

_log_level_str = os.environ.get("LOG_LEVEL", "INFO").upper()
_log_level = getattr(logging, _log_level_str, None)
if not isinstance(_log_level, int):
    print(f"WARNING: Unrecognized LOG_LEVEL={_log_level_str!r}, defaulting to INFO")
    _log_level = logging.INFO
logging.basicConfig(
    level=_log_level,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
# Silence the aiosmtpd internal logger to suppress healthcheck noise
logging.getLogger("mail.log").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)


_MAX_DELIVERY_RETRIES = 5
_SEND_TIMEOUT = 60.0
_SHUTDOWN_DRAIN_TIMEOUT = 30.0


async def _delivery_worker(
    queue: asyncio.Queue[InboundEmail],
    client: GmailClient,
    stats: DeliveryStats | None = None,
) -> None:
    """Consume InboundEmail objects from the queue and forward via Gmail."""
    _retry_counts: dict[str, int] = {}
    _retry_tasks: set[asyncio.Task[None]] = set()

    def _sync_retrying() -> None:
        if stats is not None:
            stats.retrying = len(_retry_tasks)

    async def _requeue_later(msg: InboundEmail, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
            await queue.put(msg)
        finally:
            queue.task_done()

    try:
        while True:
            email_msg = await queue.get()
            requeued = False
            logger.info(
                "Processing message %s from=%s to=%s",
                email_msg.message_id,
                email_msg.sender,
                email_msg.recipients,
            )
            try:
                result = await asyncio.wait_for(client.send(email_msg), timeout=_SEND_TIMEOUT)
                logger.info(
                    "Delivered message id=%s to %s",
                    result.get("id"),
                    email_msg.recipients,
                )
                if stats is not None:
                    stats.record_sent()
            except (TimeoutError, GmailSendError) as exc:
                is_timeout = isinstance(exc, TimeoutError)
                if isinstance(exc, TimeoutError) or exc.retryable:
                    retries = _retry_counts.get(email_msg.message_id, 0) + 1
                    if retries > _MAX_DELIVERY_RETRIES:
                        logger.error(
                            "Max retries (%d) exceeded for %s — dropping message",
                            _MAX_DELIVERY_RETRIES,
                            email_msg.message_id,
                        )
                        if stats is not None:
                            stats.record_failure(f"Max retries exceeded: {exc or 'timeout'}")
                    else:
                        delay = min(2**retries, 60)
                        reason = "Gmail API call timed out" if is_timeout else f"Retryable Gmail error: {exc}"
                        logger.warning(
                            "%s (attempt %d/%d); retrying in %ds",
                            reason,
                            retries,
                            _MAX_DELIVERY_RETRIES,
                            delay,
                        )
                        if stats is not None:
                            stats.record_retry_error(reason)
                        _retry_counts[email_msg.message_id] = retries
                        task = asyncio.create_task(_requeue_later(email_msg, delay))
                        _retry_tasks.add(task)
                        _sync_retrying()

                        def _on_retry_done(done: asyncio.Task[None]) -> None:
                            _retry_tasks.discard(done)
                            _sync_retrying()

                        task.add_done_callback(_on_retry_done)
                        requeued = True
                else:
                    logger.error("Permanent delivery failure for %s: %s", email_msg.message_id, exc)
                    if stats is not None:
                        stats.record_failure(str(exc))
            except Exception as exc:
                logger.exception(
                    "CRITICAL: delivery worker crashed for message %s — check credentials and token",
                    email_msg.message_id,
                )
                if stats is not None:
                    stats.record_failure(str(exc))
            finally:
                if not requeued:
                    _retry_counts.pop(email_msg.message_id, None)
                    queue.task_done()
    finally:
        pending = list(_retry_tasks)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        _sync_retrying()


def _ensure_credentials(cred_manager: GmailCredentialManager) -> None:
    """Run the OAuth2 flow synchronously before asyncio starts.

    This guarantees the interactive console prompt (URL + code entry) has
    full access to stdin/stdout and is never interrupted by the event loop
    or a concurrent async task.
    """
    logger.info("Verifying Gmail OAuth2 credentials...")
    try:
        cred_manager.get_credentials()
        logger.info("Gmail credentials OK")
    except FileNotFoundError as exc:
        logger.critical("%s", exc)
        raise SystemExit(1) from exc
    except Exception as exc:
        logger.critical("Failed to obtain Gmail credentials: %s", exc, exc_info=True)
        raise SystemExit(1) from exc


async def main(cred_manager: GmailCredentialManager) -> None:
    logger.info("smtp2api version %s starting", __version__)
    queue: asyncio.Queue[InboundEmail] = asyncio.Queue()
    stats = DeliveryStats()

    gmail_client = GmailClient(cred_manager)

    require_auth = os.environ.get("SMTP_REQUIRE_AUTH", "false").lower() == "true"
    loop = asyncio.get_running_loop()
    controller = create_smtp_controller(queue, loop, require_auth=require_auth)
    controller.start()
    logger.info("SMTP server started")

    try:
        status_server = await start_status_server(queue, cred_manager, stats)
    except Exception:
        controller.stop()
        raise

    stop_event = asyncio.Event()

    def _shutdown() -> None:
        logger.info("Shutdown signal received")
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, _shutdown)

    worker = asyncio.create_task(_delivery_worker(queue, gmail_client, stats))

    def _on_worker_done(task: asyncio.Task) -> None:
        if not task.cancelled() and task.exception() is not None:
            logger.critical(
                "Delivery worker task exited unexpectedly: %s",
                task.exception(),
                exc_info=task.exception(),
            )

    worker.add_done_callback(_on_worker_done)

    await stop_event.wait()

    controller.stop()
    logger.info("SMTP server stopped")

    # Flush call_soon_threadsafe(queue.put_nowait, ...) callbacks queued right before stop().
    await asyncio.sleep(0)
    if not worker.done():
        try:
            await asyncio.wait_for(queue.join(), timeout=_SHUTDOWN_DRAIN_TIMEOUT)
        except TimeoutError:
            logger.warning(
                "Shutdown drain timed out after %.1fs with %d message(s) remaining",
                _SHUTDOWN_DRAIN_TIMEOUT,
                queue.qsize(),
            )

    worker.cancel()
    try:
        await worker
    except asyncio.CancelledError:
        pass

    status_server.close()
    await status_server.wait_closed()


if __name__ == "__main__":
    _cred_manager = GmailCredentialManager()
    _ensure_credentials(_cred_manager)
    asyncio.run(main(_cred_manager))
