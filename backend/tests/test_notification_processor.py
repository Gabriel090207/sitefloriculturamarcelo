import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app.services import notification_processor as processor


class MemoryFirestore:
    def __init__(self):
        self.data = {}
        self.lock = threading.Lock()
        self.local = threading.local()

    def collection(self, name):
        return Query(self, name)

    def transaction(self):
        return SimpleNamespace(db=self, update=lambda ref, data: self.data[ref.key].update(data))


class Query:
    def __init__(self, db, name, filters=(), ordering=None, limit=None):
        self.db, self.name = db, name
        self.filters, self.ordering, self.maximum = filters, ordering, limit

    def document(self, key):
        return Document(self.db, (self.name, key))

    def where(self, *, filter):
        return Query(self.db, self.name, (*self.filters, filter), self.ordering, self.maximum)

    def order_by(self, field):
        return Query(self.db, self.name, self.filters, field, self.maximum)

    def limit(self, amount):
        return Query(self.db, self.name, self.filters, self.ordering, amount)

    def stream(self):
        def matches(row, condition):
            value = row.get(condition.field_path)
            if condition.op_string == "==":
                return value == condition.value
            return value is not None and value <= condition.value

        rows = [
            (key, row) for (name, key), row in self.db.data.items()
            if name == self.name and all(matches(row, condition) for condition in self.filters)
        ]
        if self.ordering:
            rows.sort(key=lambda pair: pair[1][self.ordering])
        return [self.document(key).get() for key, _ in rows[:self.maximum]]


class Document:
    def __init__(self, db, key):
        self.db, self.key = db, key

    def get(self, transaction=None):
        row = self.db.data.get(self.key)
        return SimpleNamespace(
            id=self.key[1], exists=row is not None, reference=self, to_dict=lambda: dict(row)
        )


def transactional(fn):
    def run(transaction, *args):
        with transaction.db.lock:
            transaction.db.local.inside = True
            try:
                return fn(transaction, *args)
            finally:
                transaction.db.local.inside = False
    return run


class NotificationProcessorTest(unittest.TestCase):
    def setUp(self):
        self.db = MemoryFirestore()
        self.now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.order = {
            "order_origin": "totem", "payment_status": "paid", "payment_id": "example",
            "notification_delivery_mode": processor.QUEUE_DELIVERY_MODE,
            "customer_phone": "(92) 99999-0000", "total": 200, "status": "Pronto",
        }
        self.db.data["orders", "example"] = self.order.copy()
        self.email = Mock(return_value="email-ref")
        self.whatsapp = Mock(return_value="whatsapp-ref")
        for target, replacement in [
            ("app.services.notification_processor.firestore.transactional", transactional),
            ("requests.post", Mock(side_effect=AssertionError("unexpected HTTP"))),
        ]:
            guard = patch(target, replacement)
            mocked = guard.start()
            self.addCleanup(guard.stop)
            if target == "requests.post":
                self.addCleanup(mocked.assert_not_called)

    def executor(self):
        return processor.NotificationProcessor(
            self.db, senders={"email": self.email, "whatsapp": self.whatsapp},
            admin_email="pedidos@example.test", clock=lambda: self.now,
        )

    def task(self, key="email", **changes):
        row = {
            "channel": "email", "message_type": "admin_order", "recipient": "pedidos@example.test",
            "payment_id": "example", "delivery_mode": processor.QUEUE_DELIVERY_MODE,
            "status": "pending", "attempt_count": 0, "next_attempt_at": self.now,
        }
        self.db.data["notification_tasks", key] = row
        row.update(changes)
        return row

    def test_accept_then_record_delivery(self):
        row = self.task()
        executor = self.executor()
        self.assertEqual(executor.eligible_task_ids(), ["email"])
        self.assertEqual(executor.process("email"), "accepted")
        self.assertEqual(row["attempt_count"], 1)
        self.assertEqual(row["provider_message_id"], "email-ref")
        self.assertFalse(executor.record_delivery("email", "unrelated"))
        self.assertTrue(executor.record_delivery("email", "email-ref"))
        self.assertTrue(executor.record_delivery("email", "email-ref"))
        self.assertEqual(row["status"], "delivered")
        self.assertIsNone(executor.process("email"))
        self.email.assert_called_once()
        self.assertEqual(self.db.data["orders", "example"], self.order)

    def test_legacy_and_blocked_are_ineligible(self):
        self.task("legacy").pop("delivery_mode")
        self.task("blocked", status="blocked", recipient=None)
        executor = self.executor()
        self.assertEqual(executor.eligible_task_ids(), [])
        self.assertIsNone(executor.process("legacy"))
        self.assertIsNone(executor.process("blocked"))
        self.email.assert_not_called()

    def test_all_channels_block_orders_outside_queue_mode(self):
        order = self.db.data["orders", "example"]
        cases = [
            ("email", "admin_order", "pedidos@example.test"),
            ("whatsapp", "admin_order", "5592984388231"),
            ("whatsapp", "customer_confirmation", "5592999990000"),
        ]
        for mode in ("legacy", None, "other_mode"):
            if mode is None:
                order.pop("notification_delivery_mode")
            else:
                order["notification_delivery_mode"] = mode
            for channel, message_type, recipient in cases:
                with self.subTest(mode=mode, channel=channel, message_type=message_type):
                    row = self.task(channel=channel, message_type=message_type, recipient=recipient)
                    self.assertEqual(self.executor().process("email"), "blocked")
                    self.assertEqual(row["last_error_code"], "order_not_in_notification_queue")
                    self.assertEqual(row["attempt_count"], 1)
                    self.assertIsNone(row["next_attempt_at"])
                    self.assertIsNone(self.executor().process("email"))
        self.email.assert_not_called()
        self.whatsapp.assert_not_called()

    def test_concurrent_reservation_and_no_send_inside_transaction(self):
        self.task()
        started = threading.Event()
        release = threading.Event()

        def send(*args):
            self.assertFalse(self.db.local.inside)
            started.set()
            release.wait(timeout=3)
            return "email-ref"

        self.email.side_effect = send
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(self.executor().process, "email")
            self.assertTrue(started.wait(timeout=3))
            try:
                self.assertIsNone(pool.submit(self.executor().process, "email").result(timeout=3))
            finally:
                release.set()
            self.assertEqual(first.result(timeout=3), "accepted")
        self.email.assert_called_once()

    def test_failures_are_independent_and_only_known_rejection_retries(self):
        email = self.task()
        whatsapp = self.task("wa", channel="whatsapp", recipient="5592984388231")
        buyer = self.task("buyer", channel="whatsapp", message_type="customer_confirmation",
                          recipient="5592999990000")
        self.email.side_effect = processor.RetryableNotificationFailure("private body")
        self.whatsapp.side_effect = [processor.PermanentNotificationFailure("private body"), "buyer-ref"]
        executor = self.executor()
        self.assertEqual(executor.process("email"), "pending")
        self.assertEqual(email["next_attempt_at"], self.now + timedelta(minutes=1))
        self.assertIsNone(executor.process("email"))
        self.assertEqual(executor.process("wa"), "failed")
        self.assertEqual(executor.process("buyer"), "accepted")
        self.assertEqual(buyer["provider_message_id"], "buyer-ref")
        self.assertNotIn("private body", str((email, whatsapp)))

    def test_timeout_is_uncertain_and_restart_does_not_resend(self):
        row = self.task()
        self.email.side_effect = TimeoutError("private body")
        self.assertEqual(self.executor().process("email"), "uncertain")
        self.assertIsNone(self.executor().process("email"))
        self.assertIsNone(row["next_attempt_at"])
        self.assertNotIn("private body", str(row))
        self.email.assert_called_once()

    def test_expired_reservation_stays_uncertain(self):
        row = self.task(status="processing", lease_owner="previous",
                        lease_expires_at=self.now - timedelta(seconds=1))
        self.assertEqual(self.executor().expire_reservations(), 1)
        self.assertEqual(row["status"], "uncertain")
        self.assertIsNone(self.executor().process("email"))
        self.assertEqual(self.executor().expire_reservations(), 0)
        self.email.assert_not_called()

    def test_expired_reservation_can_record_original_result(self):
        row = self.task()

        def send(*args):
            self.now += timedelta(minutes=3)
            self.assertEqual(self.executor().expire_reservations(), 1)
            self.assertIsNone(self.executor().process("email"))
            return "email-ref"

        self.email.side_effect = send
        self.assertEqual(self.executor().process("email"), "accepted")
        self.assertEqual(row["provider_message_id"], "email-ref")
        self.email.assert_called_once()

    def test_invalid_recipient_is_blocked(self):
        for key, address in (("missing", None), ("invalid", "bad"), ("other", "other@example.test")):
            self.task(key, recipient=address)
            self.assertEqual(self.executor().process(key), "blocked")
        self.email.assert_not_called()

    def test_admin_self_copy_is_blocked(self):
        self.task("wa", channel="whatsapp", recipient="5592981230907")
        self.assertEqual(self.executor().process("wa"), "blocked")
        self.whatsapp.assert_not_called()

    def test_missing_provider_id_is_uncertain(self):
        self.task()
        self.email.return_value = ""
        self.assertEqual(self.executor().process("email"), "uncertain")
        self.assertEqual(self.executor().eligible_task_ids(), [])

    def test_bounded_retries(self):
        row = self.task(attempt_count=4)
        self.email.side_effect = processor.RetryableNotificationFailure()
        self.assertEqual(self.executor().process("email"), "failed")
        self.assertEqual(row["attempt_count"], 5)
        self.assertIsNone(row["next_attempt_at"])


if __name__ == "__main__":
    unittest.main()
