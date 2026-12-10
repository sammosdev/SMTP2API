"""Tests for SMTPInboundHandler and parse_to_domain envelope/Bcc handling."""

import asyncio
import os
import ssl
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from tests._stubs import install_stubs

install_stubs()

import app.adapters.inbound.smtp_handler as smtp_handler_mod  # noqa: E402
from app.adapters.inbound.smtp_handler import (  # noqa: E402
    SMTPInboundHandler,
    _authenticator,
    create_smtp_controller,
    parse_to_domain,
)


class _ImmediateLoop:
    def call_soon_threadsafe(self, callback, *args):
        return callback(*args)


class TestParseToDomainAndHandleData(unittest.TestCase):
    def test_handle_data_preserves_bcc_from_envelope_rcpt_tos(self) -> None:
        raw = (
            b"From: sender@example.com\r\n"
            b"To: alice@example.com\r\n"
            b"Subject: Hello\r\n"
            b"\r\n"
            b"Body text\r\n"
        )
        queue: asyncio.Queue = asyncio.Queue()
        handler = SMTPInboundHandler(queue, _ImmediateLoop())  # type: ignore[arg-type]
        envelope = SimpleNamespace(
            original_content=raw,
            mail_from="sender@example.com",
            rcpt_tos=["alice@example.com", "secret@example.com"],
        )

        resp = asyncio.run(handler.handle_DATA(None, None, envelope))  # type: ignore[arg-type]

        self.assertEqual(resp, "250 Message accepted for delivery")
        msg = queue.get_nowait()
        self.assertEqual(msg.recipients, ("alice@example.com",))
        self.assertEqual(msg.bcc, ("secret@example.com",))

    def test_case_insensitive_dedup_between_to_header_and_envelope(self) -> None:
        raw = (
            b"From: sender@example.com\r\n"
            b"To: Bob <Bob@Example.com>\r\n"
            b"Subject: Case check\r\n"
            b"\r\n"
            b"Hi\r\n"
        )
        msg = parse_to_domain(
            raw,
            mail_from="sender@example.com",
            rcpt_tos=["bob@example.com"],
        )
        self.assertEqual(msg.recipients, ("Bob <Bob@Example.com>",))
        self.assertEqual(msg.bcc, ())

    def test_handle_data_falls_back_to_envelope_when_from_and_to_missing(self) -> None:
        raw = b"Subject: Minimal\r\n\r\nBody only\r\n"
        queue: asyncio.Queue = asyncio.Queue()
        handler = SMTPInboundHandler(queue, _ImmediateLoop())  # type: ignore[arg-type]
        envelope = SimpleNamespace(
            original_content=raw,
            mail_from="bot@example.com",
            rcpt_tos=["user@example.com"],
        )

        resp = asyncio.run(handler.handle_DATA(None, None, envelope))  # type: ignore[arg-type]

        self.assertEqual(resp, "250 Message accepted for delivery")
        msg = queue.get_nowait()
        self.assertEqual(msg.sender, "bot@example.com")
        self.assertEqual(msg.recipients, ("user@example.com",))
        self.assertEqual(msg.bcc, ())

    def test_pure_bcc_header_message_succeeds_without_to_header(self) -> None:
        raw = (
            b"From: sender@example.com\r\n"
            b"Bcc: secret@example.com\r\n"
            b"Subject: Pure Bcc\r\n"
            b"\r\n"
            b"Secret note\r\n"
        )
        msg = parse_to_domain(
            raw,
            mail_from="sender@example.com",
            rcpt_tos=["secret@example.com"],
        )
        self.assertEqual(msg.recipients, ())
        self.assertEqual(msg.bcc, ("secret@example.com",))
        self.assertNotIn("Bcc", msg.headers)
        self.assertNotIn("bcc", {k.lower() for k in msg.headers})

    def test_display_name_with_comma_parsed_as_single_recipient(self) -> None:
        raw = (
            b'From: sender@example.com\r\n'
            b'To: "Doe, Jane" <jane@example.com>\r\n'
            b'Subject: Comma\r\n'
            b'\r\n'
            b'Hi\r\n'
        )
        msg = parse_to_domain(raw)
        self.assertEqual(len(msg.recipients), 1)
        self.assertIn("jane@example.com", msg.recipients[0])

    def test_missing_both_header_and_envelope_raises_value_error(self) -> None:
        raw = b"Subject: Empty\r\n\r\nHi\r\n"
        with self.assertRaises(ValueError):
            parse_to_domain(raw)

    def test_uppercase_content_disposition_attachment_not_used_as_body(self) -> None:
        raw = (
            b"From: a@example.com\r\n"
            b"To: b@example.com\r\n"
            b"Subject: Test\r\n"
            b"MIME-Version: 1.0\r\n"
            b'Content-Type: multipart/mixed; boundary="B"\r\n'
            b"\r\n"
            b"--B\r\n"
            b"Content-Type: text/plain\r\n"
            b'Content-Disposition: ATTACHMENT; filename="note.txt"\r\n'
            b"\r\n"
            b"attached text\r\n"
            b"--B\r\n"
            b"Content-Type: text/plain\r\n"
            b"\r\n"
            b"real body\r\n"
            b"--B--\r\n"
        )
        msg = parse_to_domain(raw)
        self.assertEqual(msg.body_text, "real body")
        self.assertEqual(len(msg.attachments), 1)
        self.assertEqual(msg.attachments[0].filename, "note.txt")
        self.assertEqual(msg.attachments[0].content, b"attached text")

    def test_rfc822_eml_attachment_parsed_as_bytes_without_leaking_body(self) -> None:
        raw = (
            b"From: a@example.com\r\n"
            b"To: b@example.com\r\n"
            b"Subject: Fwd\r\n"
            b"MIME-Version: 1.0\r\n"
            b'Content-Type: multipart/mixed; boundary="B"\r\n'
            b"\r\n"
            b"--B\r\n"
            b"Content-Type: text/html\r\n"
            b"\r\n"
            b"<p>See attached</p>\r\n"
            b"--B\r\n"
            b"Content-Type: message/rfc822\r\n"
            b'Content-Disposition: attachment; filename="fwd.eml"\r\n'
            b"\r\n"
            b"From: orig@example.com\r\n"
            b"To: a@example.com\r\n"
            b"Subject: Orig\r\n"
            b"\r\n"
            b"inner text\r\n"
            b"--B--\r\n"
        )
        msg = parse_to_domain(raw)
        self.assertIsNone(msg.body_text)
        self.assertIn("<p>See attached</p>", msg.body_html or "")
        self.assertEqual(len(msg.attachments), 1)
        att = msg.attachments[0]
        self.assertEqual(att.filename, "fwd.eml")
        self.assertEqual(att.content_type, "message/rfc822")
        self.assertIsInstance(att.content, bytes)
        self.assertIn(b"inner text", att.content)
        self.assertEqual(att.size, len(att.content))


class TestCreateSmtpControllerTLS(unittest.TestCase):
    def _make_fake_controller_cls(self, captured: list[dict]):
        class _FakeController:
            def __init__(self, **kwargs):
                captured.append(kwargs)

        return _FakeController

    def test_require_tls_without_certs_raises_value_error(self) -> None:
        captured: list[dict] = []
        env = {"SMTP_AUTH_REQUIRE_TLS": "true"}
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(smtp_handler_mod, "Controller", self._make_fake_controller_cls(captured)),
            self.assertRaises(ValueError),
        ):
            create_smtp_controller(asyncio.Queue(), _ImmediateLoop(), require_auth=True)  # type: ignore[arg-type]

    def test_partial_tls_config_raises_value_error(self) -> None:
        captured: list[dict] = []
        env = {"SMTP_TLS_CERT_PATH": "/tmp/smtp.crt"}
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(smtp_handler_mod, "Controller", self._make_fake_controller_cls(captured)),
            self.assertRaises(ValueError),
        ):
            create_smtp_controller(asyncio.Queue(), _ImmediateLoop(), require_auth=False)  # type: ignore[arg-type]

    def test_require_tls_with_certs_configures_ssl_context(self) -> None:
        captured: list[dict] = []
        loaded: list[tuple[str, str]] = []

        class _FakeSSLContext(ssl.SSLContext):
            def load_cert_chain(self, certfile, keyfile=None, password=None):
                loaded.append((str(certfile), str(keyfile)))

        env = {
            "SMTP_AUTH_REQUIRE_TLS": "true",
            "SMTP_TLS_CERT_PATH": "/app/secrets/smtp.crt",
            "SMTP_TLS_KEY_PATH": "/app/secrets/smtp.key",
        }
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(smtp_handler_mod, "Controller", self._make_fake_controller_cls(captured)),
            patch.object(smtp_handler_mod.ssl, "SSLContext", _FakeSSLContext, create=True),
        ):
            create_smtp_controller(asyncio.Queue(), _ImmediateLoop(), require_auth=True)  # type: ignore[arg-type]

        self.assertEqual(loaded, [("/app/secrets/smtp.crt", "/app/secrets/smtp.key")])
        self.assertTrue(captured[0]["auth_require_tls"])
        self.assertIsInstance(captured[0]["tls_context"], ssl.SSLContext)

    def test_auth_without_require_tls_succeeds_without_certs(self) -> None:
        captured: list[dict] = []
        env = {"SMTP_AUTH_REQUIRE_TLS": "false"}
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(smtp_handler_mod, "Controller", self._make_fake_controller_cls(captured)),
        ):
            create_smtp_controller(asyncio.Queue(), _ImmediateLoop(), require_auth=True)  # type: ignore[arg-type]

        self.assertFalse(captured[0]["auth_require_tls"])
        self.assertNotIn("tls_context", captured[0])


class _StubAuthResult:
    def __init__(self, *, success: bool = False, handled: bool = True):
        self.success = success
        self.handled = handled


class TestAuthenticator(unittest.TestCase):
    def _call_auth(self, login, password):
        env = {"SMTP_AUTH_USER": "smtp", "SMTP_AUTH_PASS": "secret"}
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(smtp_handler_mod, "AuthResult", _StubAuthResult),
        ):
            return _authenticator(None, None, None, "LOGIN", SimpleNamespace(login=login, password=password))  # type: ignore[arg-type]

    def test_non_utf8_login_bytes_rejected_cleanly(self) -> None:
        res = self._call_auth(b"\xff\xfe", b"secret")
        self.assertFalse(res.success)
        self.assertFalse(res.handled)

    def test_non_utf8_password_bytes_rejected_cleanly(self) -> None:
        res = self._call_auth(b"smtp", b"\x80\x81")
        self.assertFalse(res.success)
        self.assertFalse(res.handled)

    def test_valid_utf8_bytes_accepted(self) -> None:
        res = self._call_auth(b"smtp", b"secret")
        self.assertTrue(res.success)

    def test_wrong_password_rejected(self) -> None:
        res = self._call_auth(b"smtp", b"wrong")
        self.assertFalse(res.success)
        self.assertFalse(res.handled)


if __name__ == "__main__":
    unittest.main()
