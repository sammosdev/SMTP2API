"""Application entry point.

Wires the SMTP inbound adapter to the Gmail egress adapter via an
asyncio.Queue and runs the event loop until a shutdown signal is received.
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

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
# Silence the aiosmtpd internal logger to suppress healthcheck noise
logging.getLogger("mail.log").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)


async def _delivery_worker(
    queue: asyncio.Queue[InboundEmail],
    client: GmailClient,
) -> None:
    """Consume InboundEmail objects from the queue and forward via Gmail."""
    while True:
        email_msg = await queue.get()
        try:
            result = await client.send(email_msg)
            logger.info(
                "Delivered message id=%s to %s",
                result.get("id"),
                email_msg.recipients,
            )
        except GmailSendError as exc:
            if exc.retryable:
                logger.warning("Retryable Gmail error; re-queuing: %s", exc)
                await queue.put(email_msg)
            else:
                logger.error("Permanent delivery failure for %s: %s", email_msg.message_id, exc)
        except Exception as exc:
            logger.exception(
                "CRITICAL: delivery worker crashed for message %s — "
                "check credentials and token",
                email_msg.message_id,
            )
        finally:
            queue.task_done()


async def main() -> None:
    logger.info("smtp2api version %s starting", __version__)
    queue: asyncio.Queue[InboundEmail] = asyncio.Queue()

    cred_manager = GmailCredentialManager()
    gmail_client = GmailClient(cred_manager)

    require_auth = os.environ.get("SMTP_REQUIRE_AUTH", "false").lower() == "true"
    controller = create_smtp_controller(queue, require_auth=require_auth)
    controller.start()
    logger.info("SMTP server started")

    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()

    def _shutdown() -> None:
        logger.info("Shutdown signal received")
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, _shutdown)

    worker = asyncio.create_task(_delivery_worker(queue, gmail_client))

    await stop_event.wait()

    worker.cancel()
    try:
        await worker
    except asyncio.CancelledError:
        pass

    controller.stop()
    logger.info("SMTP server stopped")


if __name__ == "__main__":
    asyncio.run(main())
