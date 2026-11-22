import requests

from . import email_resend, whatsapp_zapi
from .notification_processor import (
    NotificationProcessor,
    PermanentNotificationFailure,
    RetryableNotificationFailure,
)


class UncertainNotificationOutcome(Exception):
    """The provider may have accepted the request."""


def _accepted_id(response: requests.Response, field: str) -> str:
    status = response.status_code
    if status == 429:
        raise RetryableNotificationFailure("provider_rate_limited")
    if status in (400, 401, 403, 404, 405, 413, 415, 422):
        raise PermanentNotificationFailure("provider_rejected")
    if not 200 <= status < 300:
        raise UncertainNotificationOutcome("provider_outcome_unknown")

    try:
        payload = response.json()
    except ValueError:
        return ""
    value = payload.get(field) if isinstance(payload, dict) else None
    return value.strip() if isinstance(value, str) else ""


def _send_email(recipient: str, html: str) -> str:
    if not email_resend.RESEND_API_KEY or not email_resend.FROM_EMAIL:
        raise PermanentNotificationFailure("email_not_configured")
    try:
        response = email_resend._post_email(
            recipient, "🌸 Novo pedido confirmado – Valle das Flores", html, allow_redirects=False
        )
    except requests.RequestException:
        raise UncertainNotificationOutcome("email_transport_outcome_unknown") from None
    return _accepted_id(response, "id")


def _send_whatsapp(recipient: str, message: str) -> str:
    if not (whatsapp_zapi.INSTANCE_ID and whatsapp_zapi.INSTANCE_TOKEN and whatsapp_zapi.CLIENT_TOKEN):
        raise PermanentNotificationFailure("whatsapp_not_configured")
    try:
        response = whatsapp_zapi._post_text(recipient, message, allow_redirects=False)
    except requests.RequestException:
        raise UncertainNotificationOutcome("whatsapp_transport_outcome_unknown") from None
    return _accepted_id(response, "messageId")


def build_notification_processor(db) -> NotificationProcessor:
    """Wire queue senders for future explicit execution; constructing this object does not send."""
    return NotificationProcessor(
        db,
        senders={"email": _send_email, "whatsapp": _send_whatsapp},
        admin_email=email_resend.TO_EMAIL,
    )
