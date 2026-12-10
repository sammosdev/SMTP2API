"""Tests for GmailClient HTTP error retry classification."""

import base64
import email
import unittest

from tests._stubs import install_stubs

install_stubs()

from googleapiclient.errors import HttpError  # noqa: E402

from app.adapters.outbound.gmail_client import (  # noqa: E402
    GmailClient,
    GmailCredentialManager,
    GmailSendError,
)
from app.domain.models.email import Attachment, InboundEmail  # noqa: E402


class _FakeResp(dict):
    def __init__(self, status_code: int):
        super().__init__(status=str(status_code))
        self.status = status_code
        self.reason = "err"


def _make_failing_service(status_code: int) -> object:
    class _Execute:
        def execute(self):
            raise HttpError(_FakeResp(status_code), b"err")

    class _Messages:
        def send(self, userId, body):
            return _Execute()

    class _Users:
        def messages(self):
            return _Messages()

    class _Service:
        def users(self):
            return _Users()

    return _Service()


class TestGmailClientRetryClassification(unittest.TestCase):
    def _send_with_status(self, status_code: int) -> GmailSendError:
        client = GmailClient(GmailCredentialManager(token_path="/tmp/t.json", credentials_path="/tmp/c.json"))
        client._service = _make_failing_service(status_code)
        email_msg = InboundEmail(
            message_id="<1@test>",
            sender="a@example.com",
            recipients=("b@example.com",),
            subject="hi",
            body_text="hello",
        )
        with self.assertRaises(GmailSendError) as ctx:
            client._send_sync(email_msg)
        return ctx.exception

    def test_5xx_errors_are_retryable(self) -> None:
        for code in (500, 502, 503, 504):
            with self.subTest(status_code=code):
                exc = self._send_with_status(code)
                self.assertTrue(exc.retryable, f"Expected HTTP {code} to be retryable")
                self.assertEqual(exc.status_code, code)

    def test_4xx_client_errors_except_401_429_are_not_retryable(self) -> None:
        for code in (400, 403, 404, 405, 422):
            with self.subTest(status_code=code):
                exc = self._send_with_status(code)
                self.assertFalse(exc.retryable, f"Expected HTTP {code} to not be retryable")
                self.assertEqual(exc.status_code, code)

    def test_401_and_429_are_retryable(self) -> None:
        for code in (401, 429):
            with self.subTest(status_code=code):
                exc = self._send_with_status(code)
                self.assertTrue(exc.retryable, f"Expected HTTP {code} to be retryable")
                self.assertEqual(exc.status_code, code)

    def test_build_mime_sets_bcc_header_without_leaking_to_to(self) -> None:
        client = GmailClient(GmailCredentialManager(token_path="/tmp/t.json", credentials_path="/tmp/c.json"))
        email_msg = InboundEmail(
            message_id="<2@test>",
            sender="a@example.com",
            recipients=("alice@example.com",),
            bcc=("secret@example.com",),
            subject="hi",
            body_text="hello",
        )
        raw_b64 = client._build_mime(email_msg)
        parsed = email.message_from_bytes(base64.urlsafe_b64decode(raw_b64))
        self.assertEqual(parsed["To"], "alice@example.com")
        self.assertEqual(parsed["Bcc"], "secret@example.com")

    def test_build_mime_pure_bcc_omits_to_header(self) -> None:
        client = GmailClient(GmailCredentialManager(token_path="/tmp/t.json", credentials_path="/tmp/c.json"))
        email_msg = InboundEmail(
            message_id="<3@test>",
            sender="a@example.com",
            recipients=(),
            bcc=("secret@example.com",),
            subject="hi",
            body_text="hello",
        )
        raw_b64 = client._build_mime(email_msg)
        parsed = email.message_from_bytes(base64.urlsafe_b64decode(raw_b64))
        self.assertIsNone(parsed["To"])
        self.assertEqual(parsed["Bcc"], "secret@example.com")

    def test_build_mime_forwards_safe_headers_and_skips_managed(self) -> None:
        client = GmailClient(GmailCredentialManager(token_path="/tmp/t.json", credentials_path="/tmp/c.json"))
        email_msg = InboundEmail(
            message_id="<4@test>",
            sender="a@example.com",
            recipients=("b@example.com",),
            subject="hi",
            body_text="hello",
            headers={
                "Reply-To": "support@example.com",
                "In-Reply-To": "<0@test>",
                "References": "<0@test>",
                "X-Request-ID": "req-123",
                "From": "spoof@example.com",
                "To": "spoof@example.com",
                "Cc": "cc@example.com",
                "Bcc": "bcc@example.com",
                "Subject": "spoofed",
                "Message-ID": "<spoof@test>",
                "Content-Type": "text/html",
                "Content-Transfer-Encoding": "base64",
                "Content-Disposition": "attachment",
                "MIME-Version": "9.9",
            },
        )
        raw_b64 = client._build_mime(email_msg)
        parsed = email.message_from_bytes(base64.urlsafe_b64decode(raw_b64))
        self.assertEqual(parsed["Reply-To"], "support@example.com")
        self.assertEqual(parsed["In-Reply-To"], "<0@test>")
        self.assertEqual(parsed["References"], "<0@test>")
        self.assertEqual(parsed["X-Request-ID"], "req-123")
        self.assertEqual(parsed["From"], "a@example.com")
        self.assertEqual(parsed["To"], "b@example.com")
        self.assertIsNone(parsed["Cc"])
        self.assertIsNone(parsed["Bcc"])
        self.assertEqual(parsed["Subject"], "hi")
        self.assertEqual(parsed["Message-ID"], "<4@test>")
        self.assertEqual(len(parsed.get_all("Content-Type")), 1)
        self.assertEqual(len(parsed.get_all("MIME-Version")), 1)

    def test_build_mime_prevents_header_injection(self) -> None:
        client = GmailClient(GmailCredentialManager(token_path="/tmp/t.json", credentials_path="/tmp/c.json"))
        email_msg = InboundEmail(
            message_id="<5@test>",
            sender="a@example.com",
            recipients=("b@example.com",),
            subject="hi",
            body_text="hello",
            headers={
                "Reply-To": "support@example.com\r\nInjected: evil",
                "Bad\r\nHeader": "value",
            },
        )
        raw_b64 = client._build_mime(email_msg)
        parsed = email.message_from_bytes(base64.urlsafe_b64decode(raw_b64))
        self.assertIsNone(parsed["Injected"])
        self.assertIsNone(parsed["Bad"])
        self.assertEqual(parsed["Reply-To"], "support@example.com Injected: evil")

    def test_build_mime_multipart_with_text_html_and_attachment(self) -> None:
        client = GmailClient(GmailCredentialManager(token_path="/tmp/t.json", credentials_path="/tmp/c.json"))
        email_msg = InboundEmail(
            message_id="<6@test>",
            sender="a@example.com",
            recipients=("b@example.com",),
            subject="report",
            body_text="plain body",
            body_html="<p>html body</p>",
            attachments=(
                Attachment(
                    filename="report.pdf",
                    content_type="application/pdf",
                    content=b"%PDF-1.4",
                    size=8,
                ),
            ),
        )
        raw_b64 = client._build_mime(email_msg)
        parsed = email.message_from_bytes(base64.urlsafe_b64decode(raw_b64))
        self.assertEqual(parsed.get_content_type(), "multipart/mixed")
        parts = parsed.get_payload()
        self.assertEqual(len(parts), 2)
        self.assertEqual(parts[0].get_content_type(), "multipart/alternative")
        self.assertEqual(parts[1].get_content_type(), "application/pdf")
        self.assertEqual(parts[1].get_filename(), "report.pdf")
        self.assertEqual(parts[1].get_payload(decode=True), b"%PDF-1.4")


if __name__ == "__main__":
    unittest.main()
