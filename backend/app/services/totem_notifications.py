import hashlib
import json
import os
import re
from datetime import datetime, timezone

from firebase_admin import firestore

QUEUE_DELIVERY_MODE = "totem_queue_v1"
LEGACY_DELIVERY_MODE = "legacy"


def totem_notification_queue_enabled() -> bool:
    return os.getenv("TOTEM_NOTIFICATION_QUEUE_ENABLED", "").strip().lower() == "true"


def _normalize_email(value: str | None) -> str | None:
    email = (value or "").strip()
    if not re.fullmatch(r"[^\s@,;<>]+@[^\s@,;<>]+\.[^\s@,;<>]+", email):
        return None
    local, domain = email.rsplit("@", 1)
    return f"{local}@{domain.lower()}"


def _normalize_phone(value: object) -> str | None:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9+() .-]+", value):
        return None
    digits = re.sub(r"[^0-9]", "", value)
    if value.lstrip().startswith("+") or len(digits) in (12, 13):
        if not digits.startswith("55"):
            return None
        digits = digits[2:]
    if not re.fullmatch(r"[1-9][0-9](?:9[0-9]{8}|[2-5][0-9]{7})", digits):
        return None
    return f"55{digits}"


def _notification_tasks(order: dict, admin_email: str | None) -> dict[str, dict]:
    payment_id = order["payment_id"]
    now = datetime.now(timezone.utc)
    targets = (
        ("email", "admin_order", _normalize_email(admin_email), "admin_email_unavailable"),
        ("whatsapp", "admin_order", "5592984388231", None),
        ("whatsapp", "customer_confirmation", _normalize_phone(order.get("customer_phone")), "customer_phone_invalid"),
    )
    tasks = {}
    for channel, message_type, recipient, blocked_reason in targets:
        identity = json.dumps([payment_id, channel, message_type, recipient])
        task_id = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        tasks[task_id] = {
            "payment_id": payment_id,
            "channel": channel,
            "message_type": message_type,
            "recipient": recipient,
            "status": "pending" if recipient else "blocked",
            "attempt_count": 0,
            "created_at": now,
            "next_attempt_at": now if recipient else None,
            "provider_message_id": None,
            "lease_owner": None,
            "lease_expires_at": None,
            "last_error_code": None if recipient else blocked_reason,
        }
    return tasks


def persist_totem_order(
    db, order: dict, *, enqueue: bool, admin_email: str | None, queue_enabled: bool = False,
    direct_attempts: dict[str, dict] | None = None,
) -> bool:
    order_ref = db.collection("orders").document(order["payment_id"])
    if direct_attempts is not None and enqueue:
        raise ValueError("Modos de notificação incompatíveis.")
    tasks = _notification_tasks(order, admin_email) if enqueue else {}
    task_collection = db.collection("notification_tasks")

    if enqueue or direct_attempts is not None:
        mode = QUEUE_DELIVERY_MODE if queue_enabled else LEGACY_DELIVERY_MODE
        order = {**order, "notification_delivery_mode": mode}
        if queue_enabled:
            for task in tasks.values():
                task["delivery_mode"] = QUEUE_DELIVERY_MODE

    @firestore.transactional
    def create_order(transaction):
        if order_ref.get(transaction=transaction).exists:
            return False

        transaction.create(order_ref, order)
        for task_id, task in tasks.items():
            transaction.create(task_collection.document(task_id), task)
        for name, attempt in (direct_attempts or {}).items():
            transaction.create(order_ref.collection("notification_attempts").document(name), attempt)
        return True

    return create_order(db.transaction())
