"""Tests for Gmail token status check, HTTP /status server, and CLI."""

import asyncio
import contextlib
import io
import json
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests._stubs import install_stubs

install_stubs()

import app.main as app_main  # noqa: E402
from app.adapters.outbound.gmail_client import GmailCredentialManager, GmailSendError  # noqa: E402
from app.domain.models.email import InboundEmail  # noqa: E402


class _FakeUrlResponse:
    def __init__(self, payload: dict) -> None:
        self._data = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class TestGmailCredentialStatus(unittest.TestCase):
    def test_check_status_missing_token_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mgr = GmailCredentialManager(
                token_path=str(Path(tmp) / "missing_token.json"),
                credentials_path=str(Path(tmp) / "creds.json"),
            )
            res = mgr.check_status()
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "missing_token")

    def test_check_status_valid_token_posts_form_body_and_verifies_scope(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            token_path = Path(tmp) / "token.json"
            token_path.write_text("{}")
            mgr = GmailCredentialManager(token_path=str(token_path))
            fake_creds = SimpleNamespace(valid=True, expired=False, token="secret-tok", refresh_token="rt")
            seen_reqs: list = []

            def _fake_urlopen(req, timeout=5.0):
                seen_reqs.append((req, timeout))
                return _FakeUrlResponse(
                    {
                        "scope": "https://www.googleapis.com/auth/gmail.send",
                        "expires_in": "3500",
                    }
                )

            with (
                patch("app.adapters.outbound.gmail_client.Credentials") as creds_cls,
                patch("app.adapters.outbound.gmail_client.urllib.request.urlopen", side_effect=_fake_urlopen),
            ):
                creds_cls.from_authorized_user_file.return_value = fake_creds
                res = mgr.check_status(timeout=3.0)

        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["expires_in"], 3500)
        self.assertEqual(len(seen_reqs), 1)
        req, timeout = seen_reqs[0]
        self.assertEqual(req.full_url, "https://oauth2.googleapis.com/tokeninfo")
        self.assertEqual(req.data, b"access_token=secret-tok")
        self.assertEqual(timeout, 3.0)

    def test_check_status_refreshes_expired_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            token_path = Path(tmp) / "token.json"
            token_path.write_text("{}")
            mgr = GmailCredentialManager(token_path=str(token_path))
            refreshed = {"called": False}

            class _ExpiredCreds:
                valid = False
                expired = True
                token = "old-tok"
                refresh_token = "rt"

                def refresh(self, _request) -> None:
                    refreshed["called"] = True
                    self.valid = True
                    self.expired = False
                    self.token = "new-tok"

                def to_json(self) -> str:
                    return '{"token": "new-tok"}'

            fake_creds = _ExpiredCreds()
            with (
                patch("app.adapters.outbound.gmail_client.Credentials") as creds_cls,
                patch(
                    "app.adapters.outbound.gmail_client.urllib.request.urlopen",
                    return_value=_FakeUrlResponse(
                        {"scope": "https://www.googleapis.com/auth/gmail.send", "expires_in": "3600"}
                    ),
                ),
            ):
                creds_cls.from_authorized_user_file.return_value = fake_creds
                res = mgr.check_status()

            self.assertTrue(refreshed["called"])
            self.assertTrue(res["ok"])
            self.assertEqual(json.loads(token_path.read_text())["token"], "new-tok")

    def test_check_status_revoked_token_http_error_does_not_leak_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            token_path = Path(tmp) / "token.json"
            token_path.write_text("{}")
            mgr = GmailCredentialManager(token_path=str(token_path))
            fake_creds = SimpleNamespace(valid=True, expired=False, token="secret-tok", refresh_token="rt")
            http_err = urllib.error.HTTPError(
                "https://oauth2.googleapis.com/tokeninfo",
                400,
                "Bad Request",
                None,
                io.BytesIO(b'{"error_description": "Invalid Value"}'),
            )
            with (
                patch("app.adapters.outbound.gmail_client.Credentials") as creds_cls,
                patch("app.adapters.outbound.gmail_client.urllib.request.urlopen", side_effect=http_err),
            ):
                creds_cls.from_authorized_user_file.return_value = fake_creds
                res = mgr.check_status()

        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "invalid_token")
        self.assertNotIn("secret-tok", str(res))

    def test_check_status_missing_scope(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            token_path = Path(tmp) / "token.json"
            token_path.write_text("{}")
            mgr = GmailCredentialManager(token_path=str(token_path))
            fake_creds = SimpleNamespace(valid=True, expired=False, token="secret-tok", refresh_token="rt")
            with (
                patch("app.adapters.outbound.gmail_client.Credentials") as creds_cls,
                patch(
                    "app.adapters.outbound.gmail_client.urllib.request.urlopen",
                    return_value=_FakeUrlResponse({"scope": "email", "expires_in": "100"}),
                ),
            ):
                creds_cls.from_authorized_user_file.return_value = fake_creds
                res = mgr.check_status()

        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "missing_scope")

    def test_check_status_unreachable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            token_path = Path(tmp) / "token.json"
            token_path.write_text("{}")
            mgr = GmailCredentialManager(token_path=str(token_path))
            fake_creds = SimpleNamespace(valid=True, expired=False, token="secret-tok", refresh_token="rt")
            with (
                patch("app.adapters.outbound.gmail_client.Credentials") as creds_cls,
                patch(
                    "app.adapters.outbound.gmail_client.urllib.request.urlopen",
                    side_effect=urllib.error.URLError("dns fail"),
                ),
            ):
                creds_cls.from_authorized_user_file.return_value = fake_creds
                res = mgr.check_status()

        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "unreachable")

    def test_get_credentials_waits_for_lock(self) -> None:
        mgr = GmailCredentialManager(token_path="/tmp/t.json", credentials_path="/tmp/c.json")
        fake_creds = SimpleNamespace(valid=True, expired=False, token="tok", refresh_token="rt")
        mgr._creds = fake_creds  # type: ignore[assignment]
        results: list = []

        def _worker() -> None:
            results.append(mgr.get_credentials())

        with mgr._lock:
            thread = threading.Thread(target=_worker)
            thread.start()
            time.sleep(0.05)
            self.assertTrue(thread.is_alive())

        thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(results, [fake_creds])

    def test_check_status_5xx_and_429_reported_as_unreachable(self) -> None:
        for code in (429, 500, 503):
            with self.subTest(status_code=code):
                with tempfile.TemporaryDirectory() as tmp:
                    token_path = Path(tmp) / "token.json"
                    token_path.write_text("{}")
                    mgr = GmailCredentialManager(token_path=str(token_path))
                    fake_creds = SimpleNamespace(valid=True, expired=False, token="secret-tok", refresh_token="rt")
                    http_err = urllib.error.HTTPError(
                        "https://oauth2.googleapis.com/tokeninfo",
                        code,
                        "Err",
                        None,  # type: ignore[arg-type]
                        io.BytesIO(b"err"),
                    )
                    with (
                        patch("app.adapters.outbound.gmail_client.Credentials") as creds_cls,
                        patch("app.adapters.outbound.gmail_client.urllib.request.urlopen", side_effect=http_err),
                    ):
                        creds_cls.from_authorized_user_file.return_value = fake_creds
                        res = mgr.check_status()

                self.assertFalse(res["ok"])
                self.assertEqual(res["status"], "unreachable")

    def test_check_status_non_json_response_reported_as_unreachable(self) -> None:
        class _HtmlResp:
            def read(self) -> bytes:
                return b"<html>502 Bad Gateway</html>"

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        with tempfile.TemporaryDirectory() as tmp:
            token_path = Path(tmp) / "token.json"
            token_path.write_text("{}")
            mgr = GmailCredentialManager(token_path=str(token_path))
            fake_creds = SimpleNamespace(valid=True, expired=False, token="secret-tok", refresh_token="rt")
            with (
                patch("app.adapters.outbound.gmail_client.Credentials") as creds_cls,
                patch("app.adapters.outbound.gmail_client.urllib.request.urlopen", return_value=_HtmlResp()),
            ):
                creds_cls.from_authorized_user_file.return_value = fake_creds
                res = mgr.check_status()

        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "unreachable")

    def test_check_status_refresh_failed_clears_cached_creds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            token_path = Path(tmp) / "token.json"
            token_path.write_text("{}")
            mgr = GmailCredentialManager(token_path=str(token_path))

            class _FailingCreds:
                valid = False
                expired = True
                token = "old-tok"
                refresh_token = "rt"

                def refresh(self, _request) -> None:
                    raise RuntimeError("revoked grant")

            mgr._creds = _FailingCreds()  # type: ignore[assignment]
            res = mgr.check_status()

        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "refresh_failed")
        self.assertIsNone(mgr._creds)

    def test_check_status_expired_without_refresh_token(self) -> None:
        mgr = GmailCredentialManager(token_path="/tmp/t.json")
        mgr._creds = SimpleNamespace(valid=False, expired=True, token="old-tok", refresh_token=None)  # type: ignore[assignment]
        res = mgr.check_status()

        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "expired")


class TestStatusHttpAndCli(unittest.TestCase):
    def test_status_server_returns_200_and_cli_exits_0_when_healthy(self) -> None:
        from app.status import DeliveryStats, start_status_server
        from app.status import main as status_cli

        async def run() -> tuple[int, str, int, str]:
            queue: asyncio.Queue = asyncio.Queue()
            await queue.put("pending-item")
            stats = DeliveryStats(sent=3, failed=1, retrying=2)
            cred_mgr = SimpleNamespace(check_status=lambda: {"ok": True, "status": "ok", "expires_in": 2520})
            server = await start_status_server(queue, cred_mgr, stats, host="127.0.0.1", port=0)
            port = server.sockets[0].getsockname()[1]
            url = f"http://127.0.0.1:{port}/status"
            try:
                out_human = io.StringIO()
                with contextlib.redirect_stdout(out_human):
                    rc_human = await asyncio.to_thread(status_cli, ["--url", url])

                out_json = io.StringIO()
                with contextlib.redirect_stdout(out_json):
                    rc_json = await asyncio.to_thread(status_cli, ["--url", url, "--json"])
                return rc_human, out_human.getvalue(), rc_json, out_json.getvalue()
            finally:
                server.close()
                await server.wait_closed()

        rc_human, human_text, rc_json, json_text = asyncio.run(run())
        self.assertEqual(rc_human, 0)
        self.assertIn("Gmail API: OK", human_text)
        self.assertIn("queued=1  retrying=2  sent=3  failed=1", human_text)
        self.assertEqual(rc_json, 0)
        payload = json.loads(json_text)
        self.assertTrue(payload["gmail"]["ok"])
        self.assertEqual(payload["emails"], {"queued": 1, "retrying": 2, "sent": 3, "failed": 1})

    def test_status_server_returns_503_and_cli_still_prints_status_with_exit_1(self) -> None:
        from app.status import DeliveryStats, start_status_server
        from app.status import main as status_cli

        async def run() -> tuple[int, str]:
            queue: asyncio.Queue = asyncio.Queue()
            stats = DeliveryStats()
            cred_mgr = SimpleNamespace(
                check_status=lambda: {
                    "ok": False,
                    "status": "invalid_token",
                    "error": "Token rejected by Google (HTTP 400)",
                }
            )
            server = await start_status_server(queue, cred_mgr, stats, host="127.0.0.1", port=0)
            port = server.sockets[0].getsockname()[1]
            url = f"http://127.0.0.1:{port}/status"
            try:
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = await asyncio.to_thread(status_cli, ["--url", url])
                return rc, out.getvalue()
            finally:
                server.close()
                await server.wait_closed()

        rc, text = asyncio.run(run())
        self.assertEqual(rc, 1)
        self.assertIn("Gmail API: ERROR", text)
        self.assertIn("sent=0", text)

    def test_status_server_returns_404_for_unknown_path(self) -> None:
        from app.status import DeliveryStats, start_status_server

        async def run() -> bytes:
            server = await start_status_server(
                asyncio.Queue(),
                SimpleNamespace(check_status=lambda: {"ok": True, "status": "ok", "expires_in": 100}),
                DeliveryStats(),
                host="127.0.0.1",
                port=0,
            )
            port = server.sockets[0].getsockname()[1]
            try:
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                writer.write(b"GET /nope HTTP/1.1\r\nHost: localhost\r\n\r\n")
                await writer.drain()
                resp = await reader.read()
                writer.close()
                await writer.wait_closed()
                return resp
            finally:
                server.close()
                await server.wait_closed()

        resp = asyncio.run(run())
        self.assertTrue(resp.startswith(b"HTTP/1.1 404"))

    def test_cli_returns_1_when_server_unreachable(self) -> None:
        from app.status import main as status_cli

        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = status_cli(["--url", f"http://127.0.0.1:{port}/status"])
        self.assertEqual(rc, 1)
        self.assertIn("unreachable", err.getvalue().lower())

    def test_status_server_drains_request_headers_before_closing(self) -> None:
        from app.status import DeliveryStats, start_status_server

        async def run() -> bytes:
            server = await start_status_server(
                asyncio.Queue(),
                SimpleNamespace(check_status=lambda: {"ok": True, "status": "ok", "expires_in": 100}),
                DeliveryStats(),
                host="127.0.0.1",
                port=0,
            )
            port = server.sockets[0].getsockname()[1]
            try:
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                writer.write(b"GET /status HTTP/1.1\r\n")
                await writer.drain()
                with self.assertRaises(TimeoutError):
                    await asyncio.wait_for(reader.read(1), timeout=0.05)
                writer.write(b"Host: localhost\r\nX-Test: 1\r\n\r\n")
                await writer.drain()
                resp = await reader.read()
                writer.close()
                await writer.wait_closed()
                return resp
            finally:
                server.close()
                await server.wait_closed()

        resp = asyncio.run(run())
        self.assertTrue(resp.startswith(b"HTTP/1.1 200 OK"))

    def test_cli_returns_1_on_non_json_response(self) -> None:
        from app.status import main as status_cli

        class _HtmlResp:
            def read(self) -> bytes:
                return b"<html>not json</html>"

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        err = io.StringIO()
        with (
            patch("app.status.urllib.request.urlopen", return_value=_HtmlResp()),
            contextlib.redirect_stderr(err),
        ):
            rc = status_cli(["--url", "http://127.0.0.1:8080/status"])

        self.assertEqual(rc, 1)
        self.assertIn("invalid status response", err.getvalue().lower())


class TestDeliveryWorkerStats(unittest.TestCase):
    def test_worker_tracks_sent_failed_and_last_timestamps(self) -> None:
        from app.status import DeliveryStats

        async def run() -> DeliveryStats:
            stats = DeliveryStats()

            class _Client:
                async def send(self, email_msg: InboundEmail) -> dict:
                    if email_msg.message_id == "<ok@test>":
                        return {"id": "g-1"}
                    if email_msg.message_id == "<perm@test>":
                        raise GmailSendError("bad request", retryable=False, status_code=400)
                    raise RuntimeError("boom")

            queue: asyncio.Queue[InboundEmail] = asyncio.Queue()
            for mid in ("<ok@test>", "<perm@test>", "<boom@test>"):
                await queue.put(
                    InboundEmail(
                        message_id=mid,
                        sender="a@example.com",
                        recipients=("b@example.com",),
                        subject="hi",
                        body_text="hello",
                    )
                )

            worker = asyncio.create_task(app_main._delivery_worker(queue, _Client(), stats))  # type: ignore[arg-type]
            await asyncio.wait_for(queue.join(), timeout=2.0)
            worker.cancel()
            try:
                await worker
            except asyncio.CancelledError:
                pass
            return stats

        stats = asyncio.run(run())
        self.assertEqual(stats.sent, 1)
        self.assertEqual(stats.failed, 2)
        self.assertEqual(stats.retrying, 0)
        self.assertIsNotNone(stats.last_sent_at)
        self.assertIsNotNone(stats.last_error)

    def test_worker_tracks_retrying_count_and_resets_to_zero(self) -> None:
        from app.status import DeliveryStats

        async def run() -> tuple[int, str | None, DeliveryStats]:
            stats = DeliveryStats()
            attempts = 0
            sleep_started = asyncio.Event()
            release_sleep = asyncio.Event()

            class _Client:
                async def send(self, _email_msg: InboundEmail) -> dict:
                    nonlocal attempts
                    attempts += 1
                    if attempts == 1:
                        raise GmailSendError("rate limit", retryable=True, status_code=429)
                    return {"id": "g-retry-ok"}

            async def gated_sleep(_delay: float) -> None:
                sleep_started.set()
                await release_sleep.wait()

            queue: asyncio.Queue[InboundEmail] = asyncio.Queue()
            await queue.put(
                InboundEmail(
                    message_id="<retry@test>",
                    sender="a@example.com",
                    recipients=("b@example.com",),
                    subject="hi",
                    body_text="hello",
                )
            )

            with patch("app.main.asyncio.sleep", side_effect=gated_sleep):
                worker = asyncio.create_task(app_main._delivery_worker(queue, _Client(), stats))  # type: ignore[arg-type]
                await asyncio.wait_for(sleep_started.wait(), timeout=2.0)
                mid_retrying = stats.retrying
                mid_error = stats.last_error
                release_sleep.set()
                await asyncio.wait_for(queue.join(), timeout=2.0)
                worker.cancel()
                try:
                    await worker
                except asyncio.CancelledError:
                    pass
            return mid_retrying, mid_error, stats

        mid_retrying, mid_error, stats = asyncio.run(run())
        self.assertEqual(mid_retrying, 1)
        self.assertIn("rate limit", mid_error or "")
        self.assertEqual(stats.retrying, 0)
        self.assertEqual(stats.sent, 1)
        self.assertEqual(stats.failed, 0)


if __name__ == "__main__":
    unittest.main()
