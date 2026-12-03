from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from firebase_admin import firestore

from .email_resend import format_totem_order_email
from .totem_notifications import QUEUE_DELIVERY_MODE, _normalize_email, _normalize_phone
from .whatsapp_zapi import format_totem_admin_message, format_totem_customer_message


class RetryableNotificationFailure(Exception):
    """The sender knows the provider did not accept the message."""


class PermanentNotificationFailure(Exception):
    """The sender knows the message was rejected and should not be retried."""


class NotificationProcessor:
    def __init__(
        self,
        db,
        *,
        senders: Mapping[str, Callable[[str, str], str]],
        admin_email: str | None,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ):
        self.db = db
        self.tasks = db.collection("notification_tasks")
        self.senders = senders
        self.admin_email = _normalize_email(admin_email)
        self.clock = clock

    def _active_tasks(self):
        return self.tasks.where(filter=firestore.FieldFilter("delivery_mode", "==", QUEUE_DELIVERY_MODE))

    def eligible_task_ids(self, limit: int = 20, *, timeout: float | None = None) -> list[str]:
        query = (
            self._active_tasks()
            .where(filter=firestore.FieldFilter("status", "==", "pending"))
            .where(filter=firestore.FieldFilter("next_attempt_at", "<=", self.clock()))
            .order_by("next_attempt_at")
            .limit(limit)
        )
        stream = query.stream(retry=None, timeout=timeout) if timeout is not None else query.stream()
        return [snapshot.id for snapshot in stream]

    def process(self, task_id: str) -> str | None:
        ref = self.tasks.document(task_id)
        owner = uuid4().hex
        task = self._reserve(ref, owner)
        if task is None:
            return None

        try:
            status, error, provider_id, next_attempt = self._send(task)
        except Exception:
            # Unknown transport failures can occur after the provider accepted the message.
            status, error, provider_id, next_attempt = "uncertain", "send_outcome_unknown", None, None

        @firestore.transactional
        def finish(transaction):
            snapshot = ref.get(transaction=transaction)
            current = snapshot.to_dict() if snapshot.exists else {}
            if current.get("lease_owner") != owner or current.get("status") not in ("processing", "uncertain"):
                return None
            transaction.update(ref, {
                "status": status,
                "last_error_code": error,
                "provider_message_id": provider_id,
                "next_attempt_at": next_attempt,
                "lease_owner": None,
                "lease_expires_at": None,
                "updated_at": self.clock(),
            })
            return status

        return finish(self.db.transaction())

    def _reserve(self, ref, owner: str) -> dict | None:
        @firestore.transactional
        def reserve(transaction):
            snapshot = ref.get(transaction=transaction)
            task = snapshot.to_dict() if snapshot.exists else {}
            if task.get("delivery_mode") != QUEUE_DELIVERY_MODE or task.get("status") != "pending":
                return None
            now = self.clock()
            due = task.get("next_attempt_at")
            if due is None or due > now:
                return None
            attempt = task["attempt_count"] + 1
            transaction.update(ref, {
                "status": "processing",
                "attempt_count": attempt,
                "lease_owner": owner,
                "lease_expires_at": now + timedelta(minutes=2),
                "updated_at": now,
            })
            return {**task, "attempt_count": attempt}

        return reserve(self.db.transaction())

    def _send(self, task: dict) -> tuple[str, str | None, str | None, datetime | None]:
        channel = task["channel"]
        message_type = task["message_type"]
        recipient = task.get("recipient")
        snapshot = self.db.collection("orders").document(task["payment_id"]).get()
        order = snapshot.to_dict() if snapshot.exists else {}
        if order.get("order_origin") != "totem" or order.get("payment_status") != "paid":
            return "blocked", "paid_totem_order_required", None, None
        if order.get("notification_delivery_mode") != QUEUE_DELIVERY_MODE:
            return "blocked", "order_not_in_notification_queue", None, None

        if (channel, message_type) == ("email", "admin_order"):
            authorized, formatter = self.admin_email, format_totem_order_email
        elif (channel, message_type) == ("whatsapp", "admin_order"):
            authorized, formatter = "5592984388231", format_totem_admin_message
        elif (channel, message_type) == ("whatsapp", "customer_confirmation"):
            authorized, formatter = _normalize_phone(order.get("customer_phone")), format_totem_customer_message
        else:
            return "blocked", "unsupported_notification", None, None

        if not authorized or recipient != authorized:
            return "blocked", "recipient_not_authorized", None, None
        sender = self.senders.get(channel)
        if sender is None:
            return "blocked", "sender_unavailable", None, None

        try:
            message = formatter(order)
        except Exception:
            return "failed", "format_failed", None, None
        try:
            provider_id = sender(recipient, message)
        except RetryableNotificationFailure:
            attempt = task["attempt_count"]
            if attempt >= 5:
                return "failed", "retry_limit_reached", None, None
            retry_at = self.clock() + timedelta(minutes=2 ** (attempt - 1))
            return "pending", "provider_retryable", None, retry_at
        except PermanentNotificationFailure:
            return "failed", "provider_rejected", None, None
        if not isinstance(provider_id, str) or not provider_id.strip():
            return "uncertain", "provider_id_missing", None, None
        return "accepted", None, provider_id, None

    def expire_reservations(self, limit: int = 20, *, timeout: float | None = None) -> int:
        query = (
            self._active_tasks()
            .where(filter=firestore.FieldFilter("status", "==", "processing"))
            .where(filter=firestore.FieldFilter("lease_expires_at", "<=", self.clock()))
            .order_by("lease_expires_at")
            .limit(limit)
        )

        @firestore.transactional
        def expire(transaction, ref):
            snapshot = ref.get(transaction=transaction)
            task = snapshot.to_dict() if snapshot.exists else {}
            now = self.clock()
            expires = task.get("lease_expires_at")
            if (task.get("delivery_mode") != QUEUE_DELIVERY_MODE or task.get("status") != "processing"
                    or expires is None or expires > now):
                return False
            # The original execution may still report an outcome; another execution cannot send.
            transaction.update(ref, {
                "status": "uncertain",
                "last_error_code": "lease_expired",
                "next_attempt_at": None,
                "lease_expires_at": None,
                "updated_at": now,
            })
            return True

        stream = query.stream(retry=None, timeout=timeout) if timeout is not None else query.stream()
        return sum(expire(self.db.transaction(), snapshot.reference) for snapshot in stream)

    def record_delivery(self, task_id: str, provider_id: str) -> bool:
        """Record a delivery event that the caller has authenticated and correlated."""
        ref = self.tasks.document(task_id)

        @firestore.transactional
        def deliver(transaction):
            snapshot = ref.get(transaction=transaction)
            task = snapshot.to_dict() if snapshot.exists else {}
            if (task.get("delivery_mode") != QUEUE_DELIVERY_MODE or not provider_id
                    or task.get("provider_message_id") != provider_id):
                return False
            if task.get("status") == "delivered":
                return True
            if task.get("status") != "accepted":
                return False
            transaction.update(ref, {"status": "delivered", "delivered_at": self.clock()})
            return True

        return deliver(self.db.transaction())
