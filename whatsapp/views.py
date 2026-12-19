
import os
import json
import logging
import mimetypes
import re
import requests
from urllib.parse import urlparse, urlencode

from django.conf import settings
from django.core.files.base import ContentFile

from django.http import HttpResponse, JsonResponse, HttpResponseRedirect
from django.views.decorators.csrf import csrf_exempt
from django.db import transaction
from django.utils import timezone

from .models import (
    WhatsAppClient,
    WhatsAppConversation,
    WhatsAppMessage,
    WhatsAppRoomMember,
    WhatsAppReferral,
)

from chat.models import ChatRoom, SharedFile, next_client_room_name

logger = logging.getLogger(__name__)


def download_whatsapp_media(media_id, message_type, media_data):
    """
    Download incoming WhatsApp media through Meta's Graph API.
    Returns (ContentFile, filename, content_type, file_size).
    """

    limits = {
        'image': 5 * 1024 * 1024,
        'audio': 16 * 1024 * 1024,
        'video': 16 * 1024 * 1024,
        'document': 100 * 1024 * 1024,
        'sticker': 500 * 1024,
    }

    max_size = limits.get(message_type)

    if not max_size:
        raise ValueError(f"Unsupported WhatsApp media type: {message_type}")

    token = settings.WHATSAPP_ACCESS_TOKEN
    version = settings.WHATSAPP_API_VERSION

    if not token:
        raise ValueError("WhatsApp access token is not configured.")

    headers = {'Authorization': f'Bearer {token}'}

    metadata_url = f"https://graph.facebook.com/{version}/{media_id}"

    response = requests.get(
        metadata_url,
        headers=headers,
        timeout=30,
    )
    response.raise_for_status()

    metadata = response.json()
    media_url = metadata.get('url')

    if not media_url:
        raise ValueError("Meta did not return a media download URL.")

    parsed_url = urlparse(media_url)
    hostname = (parsed_url.hostname or "").lower()

    trusted_hosts = (
        hostname == "lookaside.fbsbx.com"
        or hostname.endswith(".fbcdn.net")
        or hostname == "graph.facebook.com"
        or hostname.endswith(".facebook.com")
    )

    if parsed_url.scheme != "https" or not trusted_hosts:
        raise ValueError("Untrusted WhatsApp media download URL.")

    content_type = (
        metadata.get('mime_type')
        or media_data.get('mime_type')
        or 'application/octet-stream'
    )

    reported_size = int(metadata.get('file_size') or 0)

    if reported_size > max_size:
        raise ValueError("WhatsApp media exceeds the permitted size.")

    filename = (
        media_data.get('filename')
        or f"{media_id}{mimetypes.guess_extension(content_type) or '.bin'}"
    )

    filename = re.sub(r'[^A-Za-z0-9._-]', '_', filename)
    filename = filename[:200] or f"{media_id}.bin"

    chunks = []
    total_size = 0

    with requests.get(
        media_url,
        headers=headers,
        stream=True,
        timeout=(15, 60),
    ) as download:
        download.raise_for_status()

        for chunk in download.iter_content(chunk_size=64 * 1024):
            if not chunk:
                continue

            total_size += len(chunk)

            if total_size > max_size:
                raise ValueError("Downloaded WhatsApp media exceeds size limit.")

            chunks.append(chunk)

    if total_size == 0:
        raise ValueError("Downloaded WhatsApp media is empty.")

    if reported_size and total_size != reported_size:
        raise ValueError("Downloaded media size does not match Meta metadata.")

    uploaded_file = ContentFile(b''.join(chunks), name=filename)

    return uploaded_file, filename, content_type, total_size


def process_whatsapp_status(status_data):
    """
    Process WhatsApp delivery-status updates from Meta.
    """

    whatsapp_message_id = status_data.get('id')
    new_status = status_data.get('status')

    if not whatsapp_message_id or not new_status:
        logger.warning("WhatsApp status update missing ID or status.")
        return

    allowed_statuses = {'sent', 'delivered', 'read', 'failed'}

    if new_status not in allowed_statuses:
        logger.warning("Unknown WhatsApp message status: %s", new_status)
        return

    try:
        message = WhatsAppMessage.objects.get(
            whatsapp_message_id=whatsapp_message_id,
            direction='outbound'
        )

        message.status = new_status
        message.metadata = {
            **(message.metadata or {}),
            'latest_status_update': status_data
        }

        message.save(update_fields=['status', 'metadata'])

        if message.shared_file_id:
            shared_file = message.shared_file
            shared_file.whatsapp_delivery_status = new_status

            if new_status == 'failed':
                shared_file.whatsapp_delivery_error = str(
                    status_data.get('errors', [])
                )
            else:
                shared_file.whatsapp_delivery_error = ''

            shared_file.save(update_fields=[
                'whatsapp_delivery_status',
                'whatsapp_delivery_error',
            ])

        logger.info(
            "WhatsApp message status updated: message=%s, status=%s",
            whatsapp_message_id,
            new_status
        )

    except WhatsAppMessage.DoesNotExist:
        logger.warning(
            "WhatsApp status received for unknown message: %s",
            whatsapp_message_id
        )

    except Exception:
        logger.exception("Failed to process WhatsApp status update.")
        raise



def create_whatsapp_shared_file(room, client, message, message_type):
    """
    Download incoming WhatsApp media and save it through SharedFile.
    """

    if room.status == 'closed':
        logger.warning("WhatsApp file ignored: room %s is closed.", room.id)
        return None

    if not room.files_enabled:
        logger.warning("WhatsApp file ignored: files disabled in room %s.", room.id)
        return None

    media_data = message.get(message_type, {})
    media_id = media_data.get('id')

    if not media_id:
        raise ValueError(f"WhatsApp {message_type} message has no media ID.")

    uploaded_file, filename, content_type, file_size = (
        download_whatsapp_media(media_id, message_type, media_data)
    )

    needs_approval = room.client_files_need_approval
    file_status = 'pending' if needs_approval else 'direct'

    shared = SharedFile.objects.create(
        room=room,
        sender=None,
        whatsapp_sender=client,
        file=uploaded_file,
        file_name=filename,
        file_size=file_size,
        status=file_status
    )

    sender_name = client.display_name or client.client_number

    from chat.file_sharing_views import (
        _format_size,
        _push_to_group,
        _room_everyone,
    )
    from accounts.push import send_push_to_users
    from accounts.models import CustomUser

    file_size_display = _format_size(shared.file_size)
    file_url = shared.file.url

    if needs_approval:

        def notify_pending_file():
            try:
                _push_to_group('admin_pending', {
                    'type': 'pending_file',
                    'id': shared.id,
                    'file_name': shared.file_name,
                    'file_size': file_size_display,
                    'file_url': file_url,
                    'sender': sender_name,
                    'room_id': room.id,
                    'room_name': room.name,
                })

                _push_to_group(f'chat_{room.id}', {
                    'type': 'pending_file_room',
                    'id': shared.id,
                    'file_name': shared.file_name,
                    'file_size': file_size_display,
                    'sender': sender_name,
                    'sender_id': None,
                    'role': 'client',
                    'time': shared.uploaded_at.isoformat(),
                })

                send_push_to_users(
                    CustomUser.objects.filter(role='admin'),
                    title=f'File needs approval — {room.name}',
                    body=f'{sender_name} sent {shared.file_name}',
                    sound_type='pending',
                    url=f'/chat/{room.id}',
                )

            except Exception:
                logger.exception(
                    "Failed to notify admins about WhatsApp file %s",
                    shared.id
                )

        transaction.on_commit(notify_pending_file)

    else:

        def notify_direct_file():
            try:
                _push_to_group(f'chat_{room.id}', {
                    'type': 'file_approved',
                    'id': shared.id,
                    'file_name': shared.file_name,
                    'file_size': file_size_display,
                    'file_url': file_url,
                    'sender': sender_name,
                    'sender_client_facing': sender_name,
                    'role': 'client',
                    'time': shared.uploaded_at.isoformat(),
                })

                everyone = _room_everyone(room)

                client_recipients = [
                    recipient for recipient in everyone
                    if recipient.role == 'client'
                ]

                non_client_recipients = [
                    recipient for recipient in everyone
                    if recipient.role != 'client'
                ]

                if client_recipients:
                    send_push_to_users(
                        client_recipients,
                        title=f'{sender_name} — {room.name}',
                        body=f'Shared a file: {shared.file_name}',
                        sound_type='message',
                        url=f'/chat/{room.id}',
                    )

                if non_client_recipients:
                    send_push_to_users(
                        non_client_recipients,
                        title=f'{sender_name} — {room.name}',
                        body=f'Shared a file: {shared.file_name}',
                        sound_type='message',
                        url=f'/chat/{room.id}',
                    )

            except Exception:
                logger.exception(
                    "Failed to notify room about WhatsApp file %s",
                    shared.id
                )

        transaction.on_commit(notify_direct_file)

    logger.info(
        "WhatsApp file saved: file=%s room=%s status=%s",
        shared.id,
        room.id,
        file_status
    )

    return shared


@csrf_exempt
def whatsapp_webhook(request):

    # STEP 1: Meta webhook verification
    if request.method == 'GET':

        mode = request.GET.get('hub.mode')
        token = request.GET.get('hub.verify_token')
        challenge = request.GET.get('hub.challenge')

        verify_token = os.environ.get('WHATSAPP_VERIFY_TOKEN')

        if mode == 'subscribe' and token == verify_token:
            return HttpResponse(challenge, status=200)

        return HttpResponse('Verification failed', status=403)

    # STEP 2: Receive incoming WhatsApp messages
    elif request.method == 'POST':

        try:
            payload = json.loads(request.body.decode('utf-8'))

        except (json.JSONDecodeError, UnicodeDecodeError):
            return JsonResponse(
                {'status': 'invalid JSON'},
                status=400
            )

        logger.info("WhatsApp webhook event received.")

        # STEP 3: Extract incoming messages
        for entry in payload.get('entry', []):

            for change in entry.get('changes', []):

                value = change.get('value', {})

                # Process outgoing WhatsApp message status updates
                statuses = value.get('statuses', [])

                for status_data in statuses:
                    process_whatsapp_status(status_data)

                contacts = value.get('contacts', [])
                messages = value.get('messages', [])

                # Map WhatsApp phone numbers to display names
                contact_names = {
                    contact.get('wa_id'): (
                        contact.get('profile', {}).get('name', '')
                    )
                    for contact in contacts
                }

                for message in messages:

                    sender = message.get('from')
                    message_type = message.get('type')
                    whatsapp_message_id = message.get('id')

                    if not sender or not whatsapp_message_id:
                        logger.warning(
                            "Incoming WhatsApp message missing sender or ID."
                        )
                        continue

                    # STEP 4: Extract message content
                    body = ''

                    if message_type == 'text':
                        body = message.get('text', {}).get('body', '')

                    elif message_type == 'button':
                        body = message.get('button', {}).get('text', '')

                    elif message_type == 'interactive':
                        interactive = message.get('interactive', {})

                        button_reply = interactive.get('button_reply', {})
                        list_reply = interactive.get('list_reply', {})

                        body = (
                            button_reply.get('title')
                            or list_reply.get('title')
                            or ''
                        )

                    elif message_type in (
                        'image', 'audio', 'video', 'document', 'sticker'
                    ):
                        media_data = message.get(message_type, {})
                        body = media_data.get('caption', '') or ''

                    # STEP 5: Save client, conversation and message
                    try:
                        with transaction.atomic():

                            client, created = (
                                WhatsAppClient.objects.get_or_create(
                                    phone_number=sender,
                                    defaults={
                                        'display_name': contact_names.get(
                                            sender, ''
                                        )
                                    }
                                )
                            )

                            # Update display name if Meta supplies one
                            display_name = contact_names.get(sender)

                            if display_name and (
                                client.display_name != display_name
                            ):
                                client.display_name = display_name
                                client.save(update_fields=['display_name'])

                            # Lock the client to prevent duplicate room creation
                            # if multiple WhatsApp webhooks arrive together.
                            client = WhatsAppClient.objects.select_for_update().get(
                                pk=client.pk
                            )

                            # Find the client's permanent ChatRoom.
                            room_membership = (
                                WhatsAppRoomMember.objects
                                .select_related('room')
                                .filter(client=client)
                                .first()
                            )

                            # Create the room only for a first-time client.
                            if not room_membership:
                                room = ChatRoom.objects.create(
                                    name=next_client_room_name(),
                                    client=None
                                )

                                room_membership = (
                                    WhatsAppRoomMember.objects.create(
                                        room=room,
                                        client=client
                                    )
                                )

                                logger.info(
                                    "Permanent WhatsApp ChatRoom created: "
                                    "client=%s, room=%s",
                                    client.client_number,
                                    room.name
                                )
                            else:
                                room = room_membership.room

                            # Prevent duplicate messages when Meta retries
                            # the same webhook event.
                            existing_message = (
                                WhatsAppMessage.objects.filter(
                                    whatsapp_message_id=whatsapp_message_id
                                ).first()
                            )

                            if existing_message:
                                continue

                            # Process referral attribution from the client's
                            # first inbound WhatsApp message only.
                            referral_match = re.search(
                                r'(?im)^[ \t]*(TutorJames\d+)[ \t]*$',
                                body or '',
                            )

                            if referral_match:
                                referral_code = referral_match.group(1)

                                has_previous_inbound = (
                                    WhatsAppMessage.objects.filter(
                                        conversation__client=client,
                                        direction='inbound',
                                    ).exists()
                                )

                                if not has_previous_inbound:
                                    referrer = (
                                        WhatsAppClient.objects.filter(
                                            referral_code__iexact=referral_code,
                                            is_active=True,
                                        ).first()
                                    )

                                    if referrer and referrer.pk != client.pk:
                                        WhatsAppReferral.objects.get_or_create(
                                            referred=client,
                                            defaults={'referrer': referrer},
                                        )

                                        logger.info(
                                            "WhatsApp referral recorded: "
                                            "referrer=%s, referred=%s",
                                            referrer.client_number,
                                            client.client_number,
                                        )

                                    # Remove a recognized referral-code line
                                    # from the message shown in the chat.
                                    body = re.sub(
                                        r'(?im)^[ \t]*TutorJames\d+[ \t]*(?:\r?\n|$)',
                                        '',
                                        body,
                                    ).strip()

                            # Find the client's latest open conversation
                            conversation = (
                                WhatsAppConversation.objects
                                .filter(
                                    client=client
                                )
                                .exclude(status='closed')
                                .order_by('-created_at')
                                .first()
                            )

                            # Create a new conversation if necessary
                            if not conversation:
                                conversation = (
                                    WhatsAppConversation.objects.create(
                                        client=client,
                                        status='new'
                                    )
                                )

                            # Save incoming message
                            wa_message = WhatsAppMessage.objects.create(
                                conversation=conversation,
                                sender_type='client',
                                body=body,
                                message_type=message_type or 'unknown',
                                direction='inbound',
                                whatsapp_message_id=whatsapp_message_id,
                                status='received',
                                metadata=message
                            )

                            # Download and save incoming WhatsApp attachments.
                            if message_type in (
                                'image', 'audio', 'video', 'document', 'sticker'
                            ):
                                create_whatsapp_shared_file(
                                    room=room,
                                    client=client,
                                    message=message,
                                    message_type=message_type
                                )

                            now = timezone.now()
                            conversation.last_activity_at = now
                            conversation.last_inbound_message_at = now
                            conversation.save(
                                update_fields=[
                                    'last_activity_at',
                                    'last_inbound_message_at',
                                ]
                            )

                            # Prepare live WhatsApp broadcast.
                            # Room membership controls provider visibility.
                            def broadcast_whatsapp_message():
                                try:
                                    from asgiref.sync import async_to_sync
                                    from channels.layers import get_channel_layer

                                    channel_layer = get_channel_layer()

                                    if channel_layer:
                                        async_to_sync(channel_layer.group_send)(
                                            f'chat_{room.id}',
                                            {
                                                'type': 'whatsapp_message',
                                                'id': f'wa_{wa_message.id}',
                                                'body': wa_message.body,
                                                'sender': (
                                                    client.display_name
                                                    or client.client_number
                                                ),
                                                'status': wa_message.status,
                                                'message_type': wa_message.message_type,
                                                'time': wa_message.timestamp.isoformat(),
                                            }
                                        )
                                except Exception:
                                    logger.exception(
                                        "Failed to broadcast WhatsApp message: %s",
                                        wa_message.id
                                    )

                            # Broadcast only after the database commits.
                            transaction.on_commit(
                                broadcast_whatsapp_message
                            )

                            def retry_pending_files():
                                try:
                                    from chat.file_sharing_views import (
                                        retry_pending_whatsapp_files,
                                    )
                                    retry_pending_whatsapp_files(room.id)
                                except Exception:
                                    logger.exception(
                                        "Failed to retry pending WhatsApp files "
                                        "for room %s",
                                        room.id,
                                    )

                            transaction.on_commit(retry_pending_files)

                            logger.info(
                                "WhatsApp message saved: client=%s, "
                                "conversation=%s, type=%s",
                                client.client_number,
                                conversation.id,
                                message_type
                            )

                    except Exception:
                        logger.exception(
                            "Failed to process incoming WhatsApp message."
                        )
                        return JsonResponse(
                            {'status': 'message processing failed'},
                            status=500
                        )

        # STEP 6: Acknowledge receipt to Meta
        return JsonResponse({'status': 'received'}, status=200)

    return HttpResponse('Method not allowed', status=405)




def referral_redirect(request, referral_code):
    """Redirect a referral link to WhatsApp with its attribution code."""
    from django.http import Http404

    client = WhatsAppClient.objects.filter(
        referral_code__iexact=referral_code,
        is_active=True,
    ).first()

    if not client:
        raise Http404("Referral link not found.")

    business_number = getattr(
        settings,
        "WHATSAPP_BUSINESS_NUMBER",
        "254180499019",
    )

    message = f"Hello tutor James\n{client.referral_code}"
    whatsapp_url = (
        f"https://wa.me/{business_number}?"
        f"{urlencode({'text': message})}"
    )

    return HttpResponseRedirect(whatsapp_url)
