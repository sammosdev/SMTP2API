from dataclasses import dataclass, field
from datetime import datetime, timezone


@dataclass(frozen=True)
class Attachment:
    """Represents a file attached to an email."""
    filename: str
    content_type: str
    content: bytes
    size: int


@dataclass(frozen=True)
class InboundEmail:
    """
    Normalized domain model for an incoming email message.
    This model is agnostic of the transport layer (SMTP/MIME).
    """
    message_id: str
    sender: str
    recipients: tuple[str, ...]
    subject: str
    body_text: str | None = None
    body_html: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    attachments: tuple[Attachment, ...] = field(default_factory=tuple)
    bcc: tuple[str, ...] = field(default_factory=tuple)
    received_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def __post_init__(self):
        # Basic validation
        if not self.sender:
            raise ValueError("Sender is required")
        if not self.recipients and not self.bcc:
            raise ValueError("At least one recipient is required")
