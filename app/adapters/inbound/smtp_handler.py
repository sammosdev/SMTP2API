"""Inbound SMTP adapter using aiosmtpd.

Receives raw MIME messages, parses them into the InboundEmail domain model,
and hands them off to an internal asyncio.Queue for async processing.
"""

import asyncio
import email
import email.policy
import email.utils
import hmac
import logging
import os
import ssl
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


def parse_to_domain(
    raw: bytes,
    *,
    mail_from: str | None = None,
    rcpt_tos: collections.abc.Sequence[str] | None = None,
) -> InboundEmail:
    """Parse raw MIME bytes into the normalized InboundEmail domain model.

    Raises ``ValueError`` when critical fields are missing or the MIME
    structure cannot be decoded.
    """
    msg: EmailMessage = email.message_from_bytes(
        raw, policy=email.policy.default
    )  # type: ignore[assignment]

    sender: str = (msg.get("From", "") or "").strip() or (mail_from or "").strip()
    recipients: list[str] = []
    known_addrs: set[str] = set()
    for name, addr in email.utils.getaddresses(
        msg.get_all("To", []) + msg.get_all("Cc", [])
    ):
        addr = addr.strip()
        if not addr:
            continue
        recipients.append(email.utils.formataddr((name, addr)))
        known_addrs.add(addr.lower())

    bcc: list[str] = []
    seen_bcc: set[str] = set()
    for name, addr in email.utils.getaddresses(msg.get_all("Bcc", [])):
        addr = addr.strip()
        if not addr:
            continue
        low = addr.lower()
        if low not in known_addrs and low not in seen_bcc:
            bcc.append(email.utils.formataddr((name, addr)))
            seen_bcc.add(low)

    env_rcpts = [addr.strip() for addr in (rcpt_tos or ()) if addr and addr.strip()]
    if not recipients and env_rcpts:
        for addr in env_rcpts:
            low = addr.lower()
            if low not in seen_bcc:
                recipients.append(addr)
                known_addrs.add(low)
    else:
        for addr in env_rcpts:
            low = addr.lower()
            if low not in known_addrs and low not in seen_bcc:
                bcc.append(addr)
                seen_bcc.add(low)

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
    skip_headers = {"authorization", "bcc", "dkim-signature", "x-google-smtp-source"}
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
        bcc=tuple(bcc),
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
            domain_email = parse_to_domain(
                raw,
                mail_from=envelope.mail_from,
                rcpt_tos=envelope.rcpt_tos,
            )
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

    tls_cert = os.environ.get("SMTP_TLS_CERT_PATH", "").strip()
    tls_key = os.environ.get("SMTP_TLS_KEY_PATH", "").strip()
    if bool(tls_cert) != bool(tls_key):
        raise ValueError(
            "Both SMTP_TLS_CERT_PATH and SMTP_TLS_KEY_PATH must be set to enable STARTTLS"
        )
    if tls_cert and tls_key:
        tls_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls_context.load_cert_chain(certfile=tls_cert, keyfile=tls_key)
        kwargs["tls_context"] = tls_context

    if require_auth:
        auth_require_tls = os.environ.get("SMTP_AUTH_REQUIRE_TLS", "false").lower() == "true"
        if auth_require_tls and "tls_context" not in kwargs:
            raise ValueError(
                "SMTP_AUTH_REQUIRE_TLS=true requires SMTP_TLS_CERT_PATH and SMTP_TLS_KEY_PATH"
            )
        kwargs["authenticator"] = _authenticator
        kwargs["auth_require_tls"] = auth_require_tls

    controller = Controller(**kwargs)
    logger.info("SMTP controller configured on %s:%d", hostname, port)
    return controller
