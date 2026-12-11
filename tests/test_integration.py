"""End-to-end integration tests using real aiosmtpd and smtplib over loopback TCP."""

import asyncio
import os
import smtplib
import socket
import unittest
from email.message import EmailMessage
from unittest.mock import patch

import pytest

import app.main as app_main
from app.adapters.inbound.smtp_handler import create_smtp_controller
from app.domain.models.email import InboundEmail

pytestmark = pytest.mark.integration


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class TestSMTPIntegration(unittest.TestCase):
    def test_smtp_to_delivery_worker_end_to_end(self) -> None:
        async def run() -> list[InboundEmail]:
            delivered: list[InboundEmail] = []

            class _FakeClient:
                async def send(self, email_msg: InboundEmail) -> dict[str, str]:
                    delivered.append(email_msg)
                    return {"id": "integration-msg-1"}

            queue: asyncio.Queue[InboundEmail] = asyncio.Queue()
            loop = asyncio.get_running_loop()
            port = _free_port()
            controller = create_smtp_controller(queue, loop, hostname="127.0.0.1", port=port, require_auth=False)
            controller.start()
            worker = asyncio.create_task(app_main._delivery_worker(queue, _FakeClient()))  # type: ignore[arg-type]

            try:

                def _send_via_smtp() -> None:
                    msg = EmailMessage()
                    msg["From"] = "sender@example.com"
                    msg["To"] = "visible@example.com"
                    msg["Subject"] = "Integration Test"
                    msg.set_content("hello integration")
                    msg.add_attachment(
                        b"report-bytes",
                        maintype="text",
                        subtype="plain",
                        filename="report.txt",
                    )
                    with smtplib.SMTP("127.0.0.1", port, timeout=5) as client:
                        client.send_message(
                            msg,
                            from_addr="sender@example.com",
                            to_addrs=["visible@example.com", "secret@example.com"],
                        )

                await asyncio.to_thread(_send_via_smtp)
                await asyncio.wait_for(queue.join(), timeout=5.0)
            finally:
                worker.cancel()
                try:
                    await worker
                except asyncio.CancelledError:
                    pass
                controller.stop()

            return delivered

        delivered = asyncio.run(run())
        self.assertEqual(len(delivered), 1)
        email_msg = delivered[0]
        self.assertEqual(email_msg.sender, "sender@example.com")
        self.assertEqual(email_msg.recipients, ("visible@example.com",))
        self.assertEqual(email_msg.bcc, ("secret@example.com",))
        self.assertEqual(email_msg.subject, "Integration Test")
        self.assertIn("hello integration", email_msg.body_text or "")
        self.assertEqual(len(email_msg.attachments), 1)
        self.assertEqual(email_msg.attachments[0].filename, "report.txt")
        self.assertEqual(email_msg.attachments[0].content, b"report-bytes")

    def test_smtp_auth_enforced_over_tcp(self) -> None:
        async def run() -> InboundEmail:
            queue: asyncio.Queue[InboundEmail] = asyncio.Queue()
            loop = asyncio.get_running_loop()
            env = {
                "SMTP_AUTH_USER": "ciuser",
                "SMTP_AUTH_PASS": "cipass",
                "SMTP_AUTH_REQUIRE_TLS": "false",
            }
            with patch.dict(os.environ, env, clear=False):
                port = _free_port()
                controller = create_smtp_controller(queue, loop, hostname="127.0.0.1", port=port, require_auth=True)
                controller.start()
                try:

                    def _exercise_auth() -> None:
                        with smtplib.SMTP("127.0.0.1", port, timeout=5) as client:
                            with self.assertRaises(smtplib.SMTPAuthenticationError):
                                client.login("ciuser", "wrong")

                        with smtplib.SMTP("127.0.0.1", port, timeout=5) as client:
                            client.login("ciuser", "cipass")
                            client.sendmail(
                                "sender@example.com",
                                ["rcpt@example.com"],
                                "From: sender@example.com\r\nTo: rcpt@example.com\r\nSubject: Auth OK\r\n\r\nBody\r\n",
                            )

                    await asyncio.to_thread(_exercise_auth)
                    return await asyncio.wait_for(queue.get(), timeout=5.0)
                finally:
                    controller.stop()

        msg = asyncio.run(run())
        self.assertEqual(msg.sender, "sender@example.com")
        self.assertEqual(msg.recipients, ("rcpt@example.com",))
        self.assertEqual(msg.subject, "Auth OK")


if __name__ == "__main__":
    unittest.main()
