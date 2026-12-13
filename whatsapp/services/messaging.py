
import os
import mimetypes
import uuid
import json
import logging
import urllib.error
import urllib.request

from django.conf import settings
from django.core.files import File
from django.db import transaction
from django.utils import timezone

from whatsapp.models import WhatsAppConversation, WhatsAppMessage
from whatsapp.services.file_validation import validate_uploaded_file

logger = logging.getLogger(__name__)


class WhatsAppAPIError(Exception):
    pass


def ensure_customer_service_window(conversation):
    """
    Require a recent inbound customer message before sending
    a normal WhatsApp message.
    """
    last_inbound = conversation.last_inbound_message_at

    if last_inbound is None:
        raise WhatsAppAPIError(
            "Cannot send a normal message: no recent inbound "
            "customer message is recorded. Use an approved template."
        )

    elapsed = timezone.now() - last_inbound

    if elapsed.total_seconds() >= 24 * 60 * 60:
        raise WhatsAppAPIError(
            "The 24-hour WhatsApp customer-service window has expired. "
            "Use an approved template message."
        )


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

    ensure_customer_service_window(conversation)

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


def send_whatsapp_file(
    conversation,
    shared_file,
    sender_type,
    sender_user=None,
):
    """
    Upload a stored SharedFile to WhatsApp and send it
    to the linked client.
    """

    if sender_type not in ("admin", "provider", "ai"):
        raise ValueError("Invalid outbound sender type.")

    ensure_customer_service_window(conversation)

    token = settings.WHATSAPP_ACCESS_TOKEN
    phone_id = settings.WHATSAPP_PHONE_NUMBER_ID
    version = settings.WHATSAPP_API_VERSION

    if not token or not phone_id or not version:
        raise WhatsAppAPIError(
            "WhatsApp API credentials are not configured."
        )

    upload_url = (
        f"https://graph.facebook.com/{version}/"
        f"{phone_id}/media"
    )

    boundary = uuid.uuid4().hex

    try:
        shared_file.file.open("rb")

        validation_file = File(
            shared_file.file,
            name=shared_file.file_name,
        )

        file_info = validate_uploaded_file(validation_file)
        mime_type = file_info["mime_type"]
        message_type = file_info["message_type"]

        file_content = shared_file.file.read()

    except ValueError as error:
        raise WhatsAppAPIError(str(error)) from error

    except Exception as error:
        logger.exception("Could not validate or read shared file.")
        raise WhatsAppAPIError(
            "Could not validate or read the stored file."
        ) from error

    finally:
        try:
            shared_file.file.close()
        except Exception:
            pass

    filename = os.path.basename(shared_file.file_name)
    filename = (
        filename
        .replace('"', "'")
        .replace("\r", "")
        .replace("\n", "")
    )
    if not filename:
        filename = "shared_file"

    parts = [
        f"--{boundary}\r\n".encode(),
        (
            f'Content-Disposition: form-data; name="messaging_product"\r\n'
            f"\r\nwhatsapp\r\n"
        ).encode(),
        f"--{boundary}\r\n".encode(),
        (
            f'Content-Disposition: form-data; name="type"\r\n'
            f"\r\n{mime_type}\r\n"
        ).encode(),
        f"--{boundary}\r\n".encode(),
        (
            f'Content-Disposition: form-data; name="file"; '
            f'filename="{filename}"\r\n'
            f"Content-Type: {mime_type}\r\n\r\n"
        ).encode(),
        file_content,
        b"\r\n",
        f"--{boundary}--\r\n".encode(),
    ]

    upload_request = urllib.request.Request(
        upload_url,
        data=b"".join(parts),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(
            upload_request, timeout=60
        ) as response:
            upload_result = json.loads(
                response.read().decode("utf-8")
            )

    except urllib.error.HTTPError as error:
        error_body = error.read().decode("utf-8", errors="replace")
        logger.error(
            "WhatsApp media upload failed: HTTP %s: %s",
            error.code,
            error_body,
        )
        raise WhatsAppAPIError(
            f"Media upload rejected (HTTP {error.code})."
        ) from error

    except urllib.error.URLError as error:
        logger.exception("WhatsApp media upload connection failed.")
        raise WhatsAppAPIError(
            "Could not connect to WhatsApp media API."
        ) from error

    media_id = upload_result.get("id")

    if not media_id:
        raise WhatsAppAPIError(
            "Meta did not return a media ID."
        )

    media_payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": conversation.client.phone_number,
        "type": message_type,
        message_type: {
            "id": media_id,
        },
    }

    if message_type == "document":
        media_payload["document"]["filename"] = filename

    if message_type in ("image", "video", "document"):
        media_payload[message_type]["caption"] = filename

    messages_url = (
        f"https://graph.facebook.com/{version}/"
        f"{phone_id}/messages"
    )

    send_request = urllib.request.Request(
        messages_url,
        data=json.dumps(media_payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(
            send_request, timeout=30
        ) as response:
            result = json.loads(
                response.read().decode("utf-8")
            )

    except urllib.error.HTTPError as error:
        error_body = error.read().decode("utf-8", errors="replace")
        logger.error(
            "WhatsApp file message failed: HTTP %s: %s",
            error.code,
            error_body,
        )
        raise WhatsAppAPIError(
            f"WhatsApp rejected the file message (HTTP {error.code})."
        ) from error

    except urllib.error.URLError as error:
        logger.exception("WhatsApp file message connection failed.")
        raise WhatsAppAPIError(
            "Could not connect to WhatsApp messages API."
        ) from error

    messages = result.get("messages", [])

    if not messages or not messages[0].get("id"):
        raise WhatsAppAPIError(
            "Meta did not return a WhatsApp message ID."
        )

    message = WhatsAppMessage.objects.create(
        conversation=conversation,
        sender_type=sender_type,
        sender_user=sender_user,
        body=filename,
        message_type=message_type,
        direction="outbound",
        shared_file=shared_file,
        whatsapp_message_id=messages[0]["id"],
        status="sent",
        metadata={
            "upload": upload_result,
            "message": result,
        },
    )

    WhatsAppConversation.objects.filter(
        pk=conversation.pk
    ).update(last_activity_at=timezone.now())

    return message
