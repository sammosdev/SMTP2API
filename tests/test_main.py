"""Tests for delivery worker timeout retries and graceful shutdown drain."""

import asyncio
import os
import unittest
from unittest.mock import patch

from tests._stubs import install_stubs

install_stubs()

import app.main as app_main  # noqa: E402
from app.adapters.outbound.gmail_client import GmailSendError  # noqa: E402
from app.domain.models.email import InboundEmail  # noqa: E402


def _sample_email(msg_id: str = "<1@test>") -> InboundEmail:
    return InboundEmail(
        message_id=msg_id,
        sender="a@example.com",
        recipients=("b@example.com",),
        subject="hi",
        body_text="hello",
    )


class TestDeliveryWorkerAndShutdown(unittest.TestCase):
    def test_delivery_worker_retries_on_timeout_then_succeeds(self) -> None:
        async def run() -> int:
            calls = 0

            class _Client:
                async def send(self, email_msg: InboundEmail) -> dict:
                    nonlocal calls
                    calls += 1
                    if calls == 1:
                        raise TimeoutError()
                    return {"id": "ok-1"}

            queue: asyncio.Queue[InboundEmail] = asyncio.Queue()
            await queue.put(_sample_email("<timeout-retry@test>"))

            real_sleep = asyncio.sleep

            async def fast_sleep(_delay: float) -> None:
                await real_sleep(0)

            with patch("app.main.asyncio.sleep", side_effect=fast_sleep):
                worker = asyncio.create_task(app_main._delivery_worker(queue, _Client()))  # type: ignore[arg-type]
                await asyncio.wait_for(queue.join(), timeout=2.0)
                worker.cancel()
                try:
                    await worker
                except asyncio.CancelledError:
                    pass
            return calls

        self.assertEqual(asyncio.run(run()), 2)

    def test_delivery_worker_drops_after_max_timeout_retries(self) -> None:
        async def run() -> int:
            calls = 0

            class _Client:
                async def send(self, email_msg: InboundEmail) -> dict:
                    nonlocal calls
                    calls += 1
                    raise TimeoutError()

            queue: asyncio.Queue[InboundEmail] = asyncio.Queue()
            await queue.put(_sample_email("<timeout-drop@test>"))

            real_sleep = asyncio.sleep

            async def fast_sleep(_delay: float) -> None:
                await real_sleep(0)

            with patch("app.main.asyncio.sleep", side_effect=fast_sleep):
                worker = asyncio.create_task(app_main._delivery_worker(queue, _Client()))  # type: ignore[arg-type]
                await asyncio.wait_for(queue.join(), timeout=2.0)
                worker.cancel()
                try:
                    await worker
                except asyncio.CancelledError:
                    pass
            return calls

        self.assertEqual(asyncio.run(run()), app_main._MAX_DELIVERY_RETRIES + 1)

    def test_main_stops_controller_and_drains_queue_on_shutdown(self) -> None:
        async def run() -> tuple[list[str], list[str]]:
            events: list[str] = []
            delivered: list[str] = []
            real_sleep = asyncio.sleep

            class _FakeController:
                def start(self) -> None:
                    events.append("start")

                def stop(self) -> None:
                    events.append("stop")

            class _SlowClient:
                def __init__(self, _cred_mgr) -> None:
                    pass

                async def send(self, email_msg: InboundEmail) -> dict:
                    await real_sleep(0.02)
                    delivered.append(email_msg.message_id)
                    events.append(f"delivered:{email_msg.message_id}")
                    return {"id": email_msg.message_id}

            queue_ref: list[asyncio.Queue[InboundEmail]] = []

            def _fake_create_controller(queue, loop, require_auth=False):
                queue_ref.append(queue)
                return _FakeController()

            loop = asyncio.get_running_loop()
            signal_handlers: list = []

            def _capture_signal_handler(_sig, cb):
                signal_handlers.append(cb)

            async def _trigger_shutdown() -> None:
                await real_sleep(0.01)
                queue_ref[0].put_nowait(_sample_email("<1@test>"))
                queue_ref[0].put_nowait(_sample_email("<2@test>"))
                signal_handlers[0]()

            with (
                patch.dict(os.environ, {"STATUS_PORT": "0"}),
                patch.object(app_main, "GmailClient", _SlowClient),
                patch.object(app_main, "create_smtp_controller", _fake_create_controller),
                patch.object(loop, "add_signal_handler", _capture_signal_handler),
            ):
                trigger = asyncio.create_task(_trigger_shutdown())
                await asyncio.wait_for(app_main.main(object()), timeout=2.0)  # type: ignore[arg-type]
                await trigger

            return events, delivered

        events, delivered = asyncio.run(run())
        self.assertEqual(delivered, ["<1@test>", "<2@test>"])
        self.assertIn("stop", events)
        self.assertLess(events.index("stop"), events.index("delivered:<2@test>"))

    def test_main_shutdown_respects_drain_timeout(self) -> None:
        async def run() -> None:
            real_sleep = asyncio.sleep

            class _FakeController:
                def start(self) -> None:
                    pass

                def stop(self) -> None:
                    pass

            class _StuckClient:
                def __init__(self, _cred_mgr) -> None:
                    pass

                async def send(self, email_msg: InboundEmail) -> dict:
                    await real_sleep(10.0)
                    return {"id": "never"}

            queue_ref: list[asyncio.Queue[InboundEmail]] = []

            def _fake_create_controller(queue, loop, require_auth=False):
                queue_ref.append(queue)
                return _FakeController()

            loop = asyncio.get_running_loop()
            signal_handlers: list = []

            async def _trigger_shutdown() -> None:
                await real_sleep(0.01)
                queue_ref[0].put_nowait(_sample_email("<stuck@test>"))
                signal_handlers[0]()

            with (
                patch.dict(os.environ, {"STATUS_PORT": "0"}),
                patch.object(app_main, "GmailClient", _StuckClient),
                patch.object(app_main, "create_smtp_controller", _fake_create_controller),
                patch.object(app_main, "_SHUTDOWN_DRAIN_TIMEOUT", 0.05, create=True),
                patch.object(loop, "add_signal_handler", lambda _sig, cb: signal_handlers.append(cb)),
            ):
                trigger = asyncio.create_task(_trigger_shutdown())
                await asyncio.wait_for(app_main.main(object()), timeout=1.0)  # type: ignore[arg-type]
                await trigger

        asyncio.run(run())

    def test_retry_backoff_does_not_block_other_queued_messages(self) -> None:
        async def run() -> list[str]:
            delivered: list[str] = []
            a_attempts = 0
            b_delivered = asyncio.Event()
            release_retry = asyncio.Event()

            class _Client:
                async def send(self, email_msg: InboundEmail) -> dict:
                    nonlocal a_attempts
                    if email_msg.message_id == "<A@test>":
                        a_attempts += 1
                        if a_attempts == 1:
                            raise GmailSendError("rate limit", retryable=True, status_code=429)
                    delivered.append(email_msg.message_id)
                    if email_msg.message_id == "<B@test>":
                        b_delivered.set()
                    return {"id": email_msg.message_id}

            queue: asyncio.Queue[InboundEmail] = asyncio.Queue()
            await queue.put(_sample_email("<A@test>"))
            await queue.put(_sample_email("<B@test>"))

            async def gated_sleep(_delay: float) -> None:
                await release_retry.wait()

            with patch("app.main.asyncio.sleep", side_effect=gated_sleep):
                worker = asyncio.create_task(app_main._delivery_worker(queue, _Client()))  # type: ignore[arg-type]
                await asyncio.wait_for(b_delivered.wait(), timeout=0.5)
                release_retry.set()
                await asyncio.wait_for(queue.join(), timeout=1.0)
                worker.cancel()
                try:
                    await worker
                except asyncio.CancelledError:
                    pass
            return delivered

        self.assertEqual(asyncio.run(run()), ["<B@test>", "<A@test>"])

    def test_cancelling_worker_cancels_pending_retry_tasks(self) -> None:
        async def run() -> bool:
            sleep_started = asyncio.Event()
            retry_cancelled = False

            class _Client:
                async def send(self, email_msg: InboundEmail) -> dict:
                    raise GmailSendError("rate limit", retryable=True, status_code=429)

            queue: asyncio.Queue[InboundEmail] = asyncio.Queue()
            await queue.put(_sample_email("<cancel@test>"))

            async def blocking_sleep(_delay: float) -> None:
                nonlocal retry_cancelled
                sleep_started.set()
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    retry_cancelled = True
                    raise

            with patch("app.main.asyncio.sleep", side_effect=blocking_sleep):
                worker = asyncio.create_task(app_main._delivery_worker(queue, _Client()))  # type: ignore[arg-type]
                await asyncio.wait_for(sleep_started.wait(), timeout=0.5)
                worker.cancel()
                try:
                    await asyncio.wait_for(worker, timeout=0.5)
                except asyncio.CancelledError:
                    pass
            return retry_cancelled

        self.assertTrue(asyncio.run(run()))

    def _run_two_phase_retry_leak_check(self, msg_id: str, terminal_exc: Exception) -> int:
        async def run() -> int:
            phase = 1
            phase1_calls = 0
            phase2_calls = 0

            class _Client:
                async def send(self, email_msg: InboundEmail) -> dict:
                    nonlocal phase1_calls, phase2_calls
                    if phase == 1:
                        phase1_calls += 1
                        if phase1_calls == 1:
                            raise GmailSendError("rate limit", retryable=True, status_code=429)
                        raise terminal_exc
                    phase2_calls += 1
                    raise GmailSendError("rate limit", retryable=True, status_code=429)

            queue: asyncio.Queue[InboundEmail] = asyncio.Queue()
            real_sleep = asyncio.sleep

            async def fast_sleep(_delay: float) -> None:
                await real_sleep(0)

            with patch("app.main.asyncio.sleep", side_effect=fast_sleep):
                worker = asyncio.create_task(app_main._delivery_worker(queue, _Client()))  # type: ignore[arg-type]
                await queue.put(_sample_email(msg_id))
                await asyncio.wait_for(queue.join(), timeout=2.0)

                phase = 2
                await queue.put(_sample_email(msg_id))
                await asyncio.wait_for(queue.join(), timeout=2.0)

                worker.cancel()
                try:
                    await worker
                except asyncio.CancelledError:
                    pass
            return phase2_calls

        return asyncio.run(run())

    def test_retry_count_cleared_after_permanent_failure(self) -> None:
        calls = self._run_two_phase_retry_leak_check(
            "<perm@test>",
            GmailSendError("bad request", retryable=False, status_code=400),
        )
        self.assertEqual(calls, app_main._MAX_DELIVERY_RETRIES + 1)

    def test_retry_count_cleared_after_unexpected_exception(self) -> None:
        calls = self._run_two_phase_retry_leak_check("<boom@test>", RuntimeError("boom"))
        self.assertEqual(calls, app_main._MAX_DELIVERY_RETRIES + 1)

    def test_main_stops_controller_if_status_server_fails_to_start(self) -> None:
        events: list[str] = []

        class _FakeController:
            def start(self) -> None:
                events.append("start")

            def stop(self) -> None:
                events.append("stop")

        class _FakeClient:
            def __init__(self, _cred_mgr) -> None:
                pass

        async def _failing_status_server(*_args, **_kwargs):
            raise OSError("Address already in use")

        with (
            patch.object(app_main, "GmailClient", _FakeClient),
            patch.object(app_main, "create_smtp_controller", lambda *_a, **_kw: _FakeController()),
            patch.object(app_main, "start_status_server", _failing_status_server),
        ):
            with self.assertRaises(OSError):
                asyncio.run(app_main.main(object()))  # type: ignore[arg-type]

        self.assertEqual(events, ["start", "stop"])


if __name__ == "__main__":
    unittest.main()
