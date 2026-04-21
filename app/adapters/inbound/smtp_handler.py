"""Inbound SMTP adapter using aiosmtpd.

Receives raw MIME messages, parses them into the InboundEmail domain model,
and hands them off to an internal asyncio.Queue for async processing.
"""

import asyncio
import email
import email.policy
import hmac
import logging
import os
import uuid
from email.message import EmailMessage
import collections.abc

from aiosmtpd.controller import Controller
from aiosmtpd.smtp import AuthResult, Envelope, LoginPassword, Session, SMTP

from app.domain.models.email import Attachment, InboundEmail

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# MIME → Domain mapping
# ---------------------------------------------------------------------------

def _parse_attachments(msg: EmailMessage) -> tuple[Attachment, ...]:
    """Extract attachment parts from a MIME message."""
    attachments: list[Attachment] = []
    for part in msg.iter_attachments():
        payload: bytes = part.get_content()  # type: ignore[assignment]
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        attachments.append(
            Attachment(
                filename=part.get_filename() or "untitled",
                content_type=part.get_content_type(),
                content=payload,
                size=len(payload),
            )
        )
    return tuple(attachments)


def parse_to_domain(raw: bytes) -> InboundEmail:
    """Parse raw MIME bytes into the normalized InboundEmail domain model.

    Raises ``ValueError`` when critical fields are missing or the MIME
    structure cannot be decoded.
    """
    msg: EmailMessage = email.message_from_bytes(
        raw, policy=email.policy.default
    )  # type: ignore[assignment]

    sender: str = msg.get("From", "")
    recipients: list[str] = [
        addr.strip()
        for addr in (msg.get("To", "")).split(",")
        if addr.strip()
    ]
    cc_raw: str = msg.get("Cc", "") or ""
    if cc_raw:
        recipients.extend(
            addr.strip() for addr in cc_raw.split(",") if addr.strip()
        )

    subject: str = msg.get("Subject", "(no subject)")
    message_id: str = msg.get("Message-ID", "") or f"<{uuid.uuid4()}@local>"

    # Extract plain text and HTML bodies
    body_text: str | None = None
    body_html: str | None = None

    if msg.is_multipart():
        for part in msg.walk():
            ct = part.get_content_type()
            disp = str(part.get("Content-Disposition", ""))
            if "attachment" in disp:
                continue
            if ct == "text/plain" and body_text is None:
                body_text = part.get_content()  # type: ignore[assignment]
            elif ct == "text/html" and body_html is None:
                body_html = part.get_content()  # type: ignore[assignment]
    else:
        ct = msg.get_content_type()
        if ct == "text/plain":
            body_text = msg.get_content()  # type: ignore[assignment]
        elif ct == "text/html":
            body_html = msg.get_content()  # type: ignore[assignment]

    # Collect relevant headers (strip potentially sensitive auth headers)
    safe_headers: dict[str, str] = {}
    skip_headers = {"authorization", "dkim-signature", "x-google-smtp-source"}
    for key in msg.keys():
        if key.lower() not in skip_headers:
            safe_headers[key] = str(msg[key])

    return InboundEmail(
        message_id=message_id,
        sender=sender,
        recipients=tuple(recipients),
        subject=subject,
        body_text=body_text,
        body_html=body_html,
        headers=safe_headers,
        attachments=_parse_attachments(msg),
    )


# ---------------------------------------------------------------------------
# aiosmtpd handler
# ---------------------------------------------------------------------------

class SMTPInboundHandler:
    """aiosmtpd handler that parses MIME and enqueues domain messages.

    Parameters
    ----------
    queue:
        The ``asyncio.Queue[InboundEmail]`` shared with the delivery
        processor worker(s).
    loop:
        The **main** event loop.  aiosmtpd runs the handler in its own
        thread; ``loop.call_soon_threadsafe`` is required to safely
        cross the thread boundary and wake up the consumer coroutine.
    """

    def __init__(
        self,
        queue: asyncio.Queue[InboundEmail],
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        self._queue = queue
        self._loop = loop

    async def handle_RCPT(
        self,
        server: SMTP,
        session: Session,
        envelope: Envelope,
        address: str,
        rcpt_options: collections.abc.Sequence[str],
    ) -> str:
        envelope.rcpt_tos.append(address)
        return "250 OK"

    async def handle_DATA(
        self,
        server: SMTP,
        session: Session,
        envelope: Envelope,
    ) -> str:
        raw: bytes = envelope.original_content  # type: ignore[assignment]
        if not raw:
            logger.warning("Received empty DATA payload")
            return "550 Malformed message"

        try:
            domain_email = parse_to_domain(raw)
        except Exception as exc:
            logger.error("MIME parsing failed: %s", exc, exc_info=True)
            return "550 Malformed message"

        logger.info(
            "Accepted message %s from=%s to=%s",
            domain_email.message_id,
            domain_email.sender,
            domain_email.recipients,
        )

        # aiosmtpd runs in a separate thread with its own event loop.
        # call_soon_threadsafe is the only safe way to enqueue items into
        # the main event loop's Queue and wake up the delivery worker.
        self._loop.call_soon_threadsafe(self._queue.put_nowait, domain_email)
        return "250 Message accepted for delivery"


# ---------------------------------------------------------------------------
# Optional simple authenticator
# ---------------------------------------------------------------------------

def _authenticator(
    server: SMTP,
    session: Session,
    envelope: Envelope,
    mechanism: str,
    auth_data: LoginPassword,
) -> AuthResult:
    """Validate SMTP AUTH LOGIN credentials from environment variables.

    Returns an ``AuthResult`` indicating success or failure.
    """
    expected_user = os.environ.get("SMTP_AUTH_USER", "")
    expected_pass = os.environ.get("SMTP_AUTH_PASS", "")

    if not expected_user or not expected_pass:
        logger.warning("SMTP AUTH configured but no credentials in env")
        return AuthResult(success=False, handled=False)

    login = auth_data.login.decode("utf-8") if isinstance(auth_data.login, bytes) else auth_data.login
    password = auth_data.password.decode("utf-8") if isinstance(auth_data.password, bytes) else auth_data.password

    user_ok = hmac.compare_digest(login, expected_user)
    pass_ok = hmac.compare_digest(password, expected_pass)
    if user_ok and pass_ok:
        return AuthResult(success=True)
    return AuthResult(success=False, handled=False)


# ---------------------------------------------------------------------------
# Controller factory
# ---------------------------------------------------------------------------

def create_smtp_controller(
    queue: asyncio.Queue[InboundEmail],
    loop: asyncio.AbstractEventLoop,
    *,
    hostname: str | None = None,
    port: int | None = None,
    require_auth: bool = False,
) -> Controller:
    """Build and return an ``aiosmtpd.Controller`` ready to be started.

    The caller is responsible for calling ``controller.start()`` and
    ``controller.stop()`` as part of the application lifecycle.
    """
    hostname = hostname or os.environ.get("SMTP_HOSTNAME", "0.0.0.0")
    port = port if port is not None else int(os.environ.get("SMTP_PORT", "8025"))

    handler = SMTPInboundHandler(queue, loop)

    kwargs: dict = {
        "handler": handler,
        "hostname": hostname,
        "port": port,
    }
    if require_auth:
        kwargs["authenticator"] = _authenticator
        kwargs["auth_require_tls"] = os.environ.get("SMTP_AUTH_REQUIRE_TLS", "false").lower() == "true"

    controller = Controller(**kwargs)
    logger.info("SMTP controller configured on %s:%d", hostname, port)
    return controller
