import unittest
from datetime import datetime, timezone
from unittest.mock import Mock, patch

import requests

from app.services import email_resend, notification_adapters, whatsapp_zapi
from app.services.notification_processor import QUEUE_DELIVERY_MODE
from test_notification_processor import MemoryFirestore, transactional


class NotificationAdaptersTest(unittest.TestCase):
    def setUp(self):
        self.db = MemoryFirestore()
        self.order = {
            "payment_id": "fixture", "order_origin": "totem", "payment_status": "paid",
            "notification_delivery_mode": QUEUE_DELIVERY_MODE,
            "payment_method": "pix", "customer_name": "Ana Exemplo", "customer_phone": "(92) 99999-0000",
            "hall": "Sala 1 - Planalto", "tribute": "<Saudade>",
            "items": [{"title": "Buquê", "quantity": 2, "unit_price": 12.5}], "total": 25,
            "cpf": "private-cpf", "token": "private-card-token",
        }
        self.db.data["orders", "fixture"] = self.order
        self.start_patch("app.services.notification_processor.firestore.transactional", transactional)
        self.start_patch("app.services.email_resend.RESEND_API_KEY", "fake-api-key")
        self.start_patch("app.services.email_resend.FROM_EMAIL", "sender@example.test")
        self.start_patch("app.services.email_resend.TO_EMAIL", "admin@example.test")
        self.start_patch("app.services.whatsapp_zapi.INSTANCE_ID", "fake-instance")
        self.start_patch("app.services.whatsapp_zapi.INSTANCE_TOKEN", "fake-instance-token")
        self.start_patch("app.services.whatsapp_zapi.CLIENT_TOKEN", "fake-client-token")
        self.http = self.start_patch("requests.post", Mock())
        self.executor = notification_adapters.build_notification_processor(self.db)
        self.assertEqual(self.http.call_count, 0)

    def start_patch(self, path, replacement):
        guard = patch(path, replacement)
        result = guard.start()
        self.addCleanup(guard.stop)
        return result

    def task(self, key, **changes):
        row = {
            "payment_id": "fixture", "channel": "email", "message_type": "admin_order",
            "recipient": "admin@example.test", "status": "pending", "attempt_count": 0,
            "delivery_mode": QUEUE_DELIVERY_MODE, "next_attempt_at": datetime(2025, 1, 1, tzinfo=timezone.utc),
            **changes,
        }
        self.db.data["notification_tasks", key] = row
        return row

    def response(self, status, payload):
        return Mock(status_code=status, text="private-response", json=Mock(return_value=payload))

    def test_email_uses_persisted_pix_order(self):
        row = self.task("email")
        self.http.return_value = self.response(200, {"id": "mail-id"})
        self.assertEqual(self.executor.process("email"), "accepted")
        args, kwargs = self.http.call_args
        self.assertEqual(args, (email_resend.RESEND_URL,))
        self.assertEqual(kwargs["json"]["to"], ["admin@example.test"])
        html = kwargs["json"]["html"]
        for value in ("PIX", "Sala 1 - Planalto", "&lt;Saudade&gt;", "R$ 25,00"):
            self.assertIn(value, html)
        self.assertNotIn("private-", html)
        self.assertFalse(kwargs["allow_redirects"])
        self.assertEqual(row["provider_message_id"], "mail-id")
        self.assertIsNone(self.executor.process("email"))
        self.http.assert_called_once()

    def test_whatsapp_admin_and_buyer_use_distinct_formats(self):
        self.order["payment_method"] = "credit_card"
        admin = self.task("admin", channel="whatsapp", recipient="5592984388231")
        buyer = self.task("buyer", channel="whatsapp", recipient="5592999990000",
                          message_type="customer_confirmation")
        self.http.side_effect = [
            self.response(200, {"messageId": "admin-id", "zaapId": "queue-id"}),
            self.response(201, {"messageId": "buyer-id"}),
        ]
        self.assertEqual(self.executor.process("admin"), "accepted")
        self.assertEqual(self.executor.process("buyer"), "accepted")
        calls = self.http.call_args_list
        self.assertTrue(all(call.args[0].endswith("/send-text") for call in calls))
        admin_body, buyer_body = (call.kwargs["json"] for call in calls)
        self.assertEqual(admin_body["phone"], "5592984388231")
        self.assertEqual(buyer_body["phone"], "5592999990000")
        self.assertIn("Cartão de crédito", admin_body["message"])
        self.assertIn("Subtotal: R$ 25,00", admin_body["message"])
        self.assertIn("Olá, Ana Exemplo!", buyer_body["message"])
        self.assertNotIn("Subtotal", buyer_body["message"])
        self.assertNotIn("private-", str([admin_body, buyer_body]))
        self.assertEqual((admin["provider_message_id"], buyer["provider_message_id"]), ("admin-id", "buyer-id"))

    def test_ineligible_or_unauthorized_tasks_do_not_reach_adapters(self):
        self.task("legacy").pop("delivery_mode")
        self.task("bad", recipient="wrong@example.test")
        self.task("self-copy", channel="whatsapp", recipient="5592981230907")
        self.assertIsNone(self.executor.process("legacy"))
        self.assertEqual(self.executor.process("bad"), "blocked")
        self.assertEqual(self.executor.process("self-copy"), "blocked")
        self.http.assert_not_called()

    def test_independent_provider_failures(self):
        rows = [self.task("email"), self.task("wa", channel="whatsapp", recipient="5592984388231"),
                self.task("buyer", channel="whatsapp", recipient="5592999990000",
                          message_type="customer_confirmation")]
        self.http.side_effect = [self.response(429, {}), self.response(403, {}),
                                 self.response(200, {"messageId": "accepted"})]
        self.assertEqual(self.executor.process("email"), "pending")
        self.assertEqual(self.executor.process("wa"), "failed")
        self.assertEqual(self.executor.process("buyer"), "accepted")
        self.assertNotIn("private-response", str(rows))
        self.assertEqual(self.http.call_count, 3)

    def test_ambiguous_responses_are_never_retried(self):
        missing = self.task("missing")
        timeout = self.task("timeout", channel="whatsapp", recipient="5592984388231")
        server = self.task("server")
        self.http.side_effect = [self.response(200, {}), requests.Timeout("private-response"),
                                 self.response(503, {"id": "possibly-accepted"})]
        for key in ("missing", "timeout", "server"):
            self.assertEqual(self.executor.process(key), "uncertain")
            self.assertIsNone(self.executor.process(key))
        self.assertEqual(self.http.call_count, 3)
        self.assertTrue(all(row["next_attempt_at"] is None for row in (missing, timeout, server)))
        self.assertNotIn("private-response", str((missing, timeout, server)))

    def test_legacy_transports_keep_original_contract(self):
        self.http.side_effect = [self.response(201, {"id": "legacy-mail"}),
                                 self.response(200, {"messageId": "legacy-wa"})]
        self.assertEqual(email_resend.send_email("Assunto", "HTML"), {"id": "legacy-mail"})
        self.assertEqual(whatsapp_zapi.send_whatsapp_message_to("(92) 99999-0000", "Texto"),
                         {"messageId": "legacy-wa"})
        email_call, wa_call = self.http.call_args_list
        self.assertEqual(email_call.kwargs["json"]["to"], ["admin@example.test"])
        self.assertEqual(wa_call.kwargs["json"]["phone"], "5592999990000")
        self.assertTrue(all("allow_redirects" not in call.kwargs for call in (email_call, wa_call)))
