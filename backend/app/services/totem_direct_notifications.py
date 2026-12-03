import logging
import os

from firebase_admin import firestore

from .email_resend import format_totem_order_email
from .notification_adapters import _send_email, _send_whatsapp
from .notification_processor import PermanentNotificationFailure, RetryableNotificationFailure
from .totem_notifications import _normalize_email, _normalize_phone
from .whatsapp_zapi import format_totem_admin_message, format_totem_customer_message


logger = logging.getLogger(__name__)
SELF_NUMBER = "5592981230907"
ADMIN_NUMBER = "5592984388231"


def plan_totem_notifications(order: dict, admin_email: str | None) -> dict[str, dict]:
    self_enabled = os.getenv("TOTEM_NOTIFICATION_SELF_COPY_ENABLED", "").strip().lower() == "true"
    buyer_phone = _normalize_phone(order.get("customer_phone"))
    if buyer_phone == SELF_NUMBER and not self_enabled:
        buyer_phone = None
    recipients = {
        "admin_email": _normalize_email(admin_email),
        "admin_whatsapp": ADMIN_NUMBER,
        "admin_self_copy": SELF_NUMBER if self_enabled else None,
        "buyer_whatsapp": buyer_phone,
    }
    return {
        name: {
            "recipient": recipient,
            "status": "pending" if recipient else "blocked",
            "created_at": firestore.SERVER_TIMESTAMP,
        }
        for name, recipient in recipients.items()
    }


def _claim(db, ref, recipient: str) -> bool:
    @firestore.transactional
    def claim(transaction):
        snapshot = ref.get(transaction=transaction)
        record = snapshot.to_dict() if snapshot.exists else {}
        if record.get("status") != "pending" or record.get("recipient") != recipient:
            return False
        transaction.update(ref, {"status": "sending", "started_at": firestore.SERVER_TIMESTAMP})
        return True

    return claim(db.transaction())


def send_totem_notifications(db, order: dict, attempts: dict[str, dict]) -> None:
    """Run once in FastAPI's background thread after the approved order commits."""
    order_ref = db.collection("orders").document(order["payment_id"])
    senders = {
        "admin_email": (format_totem_order_email, _send_email),
        "admin_whatsapp": (format_totem_admin_message, _send_whatsapp),
        "admin_self_copy": (format_totem_admin_message, _send_whatsapp),
        "buyer_whatsapp": (format_totem_customer_message, _send_whatsapp),
    }
    for name, attempt in attempts.items():
        recipient = attempt["recipient"]
        if not recipient:
            continue
        try:
            ref = order_ref.collection("notification_attempts").document(name)
            if not _claim(db, ref, recipient):
                continue
            formatter, send = senders[name]
            provider_id = None
            try:
                message = formatter(order)
            except Exception:
                status, error = "failed", "format_failed"
            else:
                try:
                    provider_id = send(recipient, message)
                    status, error = ("accepted", None) if provider_id else ("uncertain", "provider_id_missing")
                except (PermanentNotificationFailure, RetryableNotificationFailure):
                    status, error = "failed", "provider_rejected"
                except Exception:
                    status, error = "uncertain", "send_outcome_unknown"
            ref.update({
                "status": status,
                "error_code": error,
                "provider_message_id": provider_id,
                "finished_at": firestore.SERVER_TIMESTAMP,
            })
        except Exception:
            # A failed write after sending leaves the reservation in place.
            logger.warning("Não foi possível registrar uma tentativa de notificação do totem.")
