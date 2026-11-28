
import json
import logging
import urllib.error
import urllib.request

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from whatsapp.models import WhatsAppConversation, WhatsAppMessage

logger = logging.getLogger(__name__)


class WhatsAppAPIError(Exception):
    pass


def send_whatsapp_text(
    conversation,
    body,
    sender_type,
    sender_user=None,
):
    """
    Send a text message to a WhatsApp client
    and save it after Meta confirms acceptance.
    """

    if sender_type not in ("admin", "provider", "ai"):
        raise ValueError("Invalid outbound sender type.")

    if not body or not body.strip():
        raise ValueError("Message cannot be empty.")

    token = settings.WHATSAPP_ACCESS_TOKEN
    phone_id = settings.WHATSAPP_PHONE_NUMBER_ID
    version = settings.WHATSAPP_API_VERSION

    if not token or not phone_id or not version:
        raise WhatsAppAPIError(
            "WhatsApp API credentials are not configured."
        )

    phone_number = conversation.client.phone_number

    url = (
        f"https://graph.facebook.com/{version}/"
        f"{phone_id}/messages"
    )

    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": phone_number,
        "type": "text",
        "text": {
            "preview_url": False,
            "body": body.strip(),
        },
    }

    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            result = json.loads(response.read().decode("utf-8"))

    except urllib.error.HTTPError as error:
        error_body = error.read().decode("utf-8", errors="replace")
        logger.error(
            "WhatsApp API returned HTTP %s: %s",
            error.code,
            error_body,
        )
        raise WhatsAppAPIError(
            f"Meta rejected the message (HTTP {error.code})."
        ) from error

    except urllib.error.URLError as error:
        logger.exception("WhatsApp API connection failed.")
        raise WhatsAppAPIError(
            "Could not connect to WhatsApp API."
        ) from error

    messages = result.get("messages", [])

    if not messages or not messages[0].get("id"):
        raise WhatsAppAPIError(
            "Meta did not return a WhatsApp message ID."
        )

    message_id = messages[0]["id"]

    with transaction.atomic():
        message = WhatsAppMessage.objects.create(
            conversation=conversation,
            sender_type=sender_type,
            sender_user=sender_user,
            body=body.strip(),
            message_type="text",
            direction="outbound",
            whatsapp_message_id=message_id,
            status="sent",
            metadata=result,
        )

        WhatsAppConversation.objects.filter(
            pk=conversation.pk
        ).update(last_activity_at=timezone.now())

    return message
