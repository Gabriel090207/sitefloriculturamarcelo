import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app import notification_worker as worker


class NotificationWorkerTest(unittest.TestCase):
    def test_webhook_flag_does_not_authorize_real_worker(self):
        with patch.dict(os.environ, {"TOTEM_NOTIFICATION_QUEUE_ENABLED": "true"}, clear=True):
            with patch.object(worker, "get_firestore") as client, redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(worker.main(["--run-real"]), 1)
                client.assert_not_called()
                self.assertIn(worker.REAL_WORKER_FLAG, errors.getvalue())

    def test_real_mode_rejects_emulator_and_missing_dependencies(self):
        for extra, expected in [
            ({"FIRESTORE_EMULATOR_HOST": "127.0.0.1:18819"}, "FIRESTORE_EMULATOR_HOST"),
            ({}, "FIREBASE_SERVICE_ACCOUNT"),
        ]:
            with self.subTest(extra=extra):
                with patch.dict(os.environ, {worker.REAL_WORKER_FLAG: "true", **extra}, clear=True):
                    with patch.object(worker, "get_firestore") as client, redirect_stderr(io.StringIO()) as errors:
                        self.assertEqual(worker.main(["--run-real"]), 1)
                        client.assert_not_called()
                        self.assertIn(expected, errors.getvalue())

    def test_real_startup_validates_credential_project_before_using_firestore(self):
        config = {
            worker.REAL_WORKER_FLAG: "true",
            worker.REAL_WORKER_PROJECT: "expected-test-project",
            "FIREBASE_SERVICE_ACCOUNT": '{"project_id":"other-project","private_key":"sensitive-fixture"}',
        }
        with patch.dict(os.environ, config, clear=True):
            with patch.multiple(worker.email_resend, RESEND_API_KEY="fake", FROM_EMAIL="sender@example.test",
                                TO_EMAIL="admin@example.test"):
                with patch.multiple(worker.whatsapp_zapi, INSTANCE_ID="fake", INSTANCE_TOKEN="fake", CLIENT_TOKEN="fake"):
                    with patch.object(worker, "get_firestore") as client:
                        with self.assertRaisesRegex(worker.WorkerConfigurationError, worker.REAL_WORKER_PROJECT):
                            worker._real_client()
                        client.assert_not_called()

    def test_rejects_missing_or_non_loopback_host_before_creating_client(self):
        for host in ("", "firestore.googleapis.com:443", "127.0.0.1:65536", "localhost:8080"):
            with self.subTest(host=host), patch.dict(os.environ, {"FIRESTORE_EMULATOR_HOST": host}):
                with patch.object(worker, "Client") as client, patch.object(worker.socket, "create_connection") as socket:
                    with redirect_stderr(io.StringIO()):
                        self.assertEqual(worker.main([]), 1)
                    client.assert_not_called()
                    socket.assert_not_called()

    def test_unavailable_emulator_aborts_before_client_creation(self):
        with patch.dict(os.environ, {"FIRESTORE_EMULATOR_HOST": "127.0.0.1:18819"}):
            with patch.object(worker.socket, "create_connection", side_effect=OSError("private detail")):
                with patch.object(worker, "Client") as client, redirect_stderr(io.StringIO()) as errors:
                    self.assertEqual(worker.main([]), 1)
                client.assert_not_called()
                self.assertNotIn("private detail", errors.getvalue())

    def test_one_read_only_round_reports_only_counts(self):
        db = Mock()
        aggregate = db.collection.return_value.where.return_value.count.return_value
        aggregate.get.return_value = [[SimpleNamespace(value=3)]]
        with patch.object(worker, "_emulator_client", return_value=db):
            with patch.object(worker, "NotificationProcessor") as processor, patch("requests.post") as http:
                instance = processor.return_value
                instance.eligible_task_ids.return_value = ["fixture-private"]
                with redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(worker.main(["--limit", "2"]), 0)
                self.assertEqual(json.loads(output.getvalue()), {
                    "mode": "dry-run", "limit": 2, "eligible_in_round": 1,
                    "counts_by_status": dict.fromkeys(worker.TASK_STATES, 3),
                })
                instance.eligible_task_ids.assert_called_once_with(2, timeout=worker.QUERY_TIMEOUT)
                instance.process.assert_not_called()
                instance.expire_reservations.assert_not_called()
                db.transaction.assert_not_called()
                db.close.assert_called_once()
                http.assert_not_called()
        self.assertEqual(aggregate.get.call_count, len(worker.TASK_STATES))

    def test_simulation_requires_local_emulator_before_creating_client(self):
        with patch.dict(os.environ, {"FIRESTORE_EMULATOR_HOST": "firestore.googleapis.com:443"}):
            with patch.object(worker, "Client") as client, redirect_stderr(io.StringIO()):
                self.assertEqual(worker.main(["--simulate-processing"]), 1)
                client.assert_not_called()

    def test_simulation_rejects_client_for_another_project(self):
        db = Mock(project="other-project", _emulator_host="127.0.0.1:18819")
        with patch.dict(os.environ, {"FIRESTORE_EMULATOR_HOST": "127.0.0.1:18819"}):
            with self.assertRaises(ValueError):
                worker._simulate_queue(db, limit=1, outcome="accepted")
        db.collection.assert_not_called()

    def test_fake_adapters_never_make_http_requests(self):
        with patch("requests.post") as http:
            self.assertTrue(worker._simulated_sender("accepted")("unused", "unused").startswith("simulated-"))
            for outcome, error in [
                ("transient", worker.RetryableNotificationFailure),
                ("permanent", worker.PermanentNotificationFailure),
                ("uncertain", TimeoutError),
            ]:
                with self.subTest(outcome=outcome), self.assertRaises(error):
                    worker._simulated_sender(outcome)("unused", "unused")
            http.assert_not_called()

    def test_continuous_mode_queries_immediately_and_separates_expiration(self):
        now = [0.0]
        polls, sweeps = [], []
        processor = Mock()
        processor.eligible_task_ids.side_effect = lambda *a, **kw: polls.append(now[0]) or []
        processor.expire_reservations.side_effect = lambda *a, **kw: sweeps.append(now[0]) or 0
        with patch.object(worker, "_simulation_processor", return_value=processor):
            with patch.object(worker, "monotonic", side_effect=lambda: now[0]):
                with patch.object(worker, "sleep", side_effect=lambda seconds: now.__setitem__(0, now[0] + seconds)):
                    with redirect_stdout(io.StringIO()):
                        result = worker._continuous_simulation(
                            Mock(), limit=2, outcome="accepted", poll_interval=10,
                            reservation_interval=6, max_rounds=3,
                        )
        self.assertEqual(polls, [0, 10, 20])
        self.assertEqual(sweeps, [0, 6, 12, 18])
        self.assertEqual(result["rounds"], 3)
        processor.process.assert_not_called()

    def test_signal_finishes_current_task_without_starting_next(self):
        for sig in (worker.signal.SIGINT, worker.signal.SIGTERM):
            with self.subTest(sig=sig):
                processor = Mock()
                processor.eligible_task_ids.return_value = ["first", "second"]
                handlers = {}

                def register(signum, handler):
                    previous = handlers.get(signum, worker.signal.SIG_DFL)
                    handlers[signum] = handler
                    return previous

                def complete(_task_id):
                    handlers[sig](sig, None)
                    return "accepted"

                processor.process.side_effect = complete
                with patch.object(worker, "_simulation_processor", return_value=processor):
                    with patch.object(worker.signal, "signal", side_effect=register), redirect_stdout(io.StringIO()):
                        result = worker._continuous_simulation(
                            Mock(), limit=2, outcome="accepted", poll_interval=10,
                            reservation_interval=60, max_rounds=None,
                        )
                processor.process.assert_called_once_with("first")
                processor.expire_reservations.assert_not_called()
                self.assertTrue(result["stopped_by_signal"])
                self.assertEqual(result["results"], {"accepted": 1})
