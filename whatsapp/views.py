
import os
import json
import logging

from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.db import transaction
from django.utils import timezone

from .models import (
    WhatsAppClient,
    WhatsAppConversation,
    WhatsAppMessage,
    WhatsAppRoomMember,
)

from chat.models import ChatRoom, next_client_room_name

logger = logging.getLogger(__name__)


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

                            conversation.last_activity_at = timezone.now()
                            conversation.save(
                                update_fields=['last_activity_at']
                            )

                            # Prepare live WhatsApp broadcast.
                            # Providers must be assigned to both the
                            # conversation and the current room.
                            from django.db.models import Q
                            from chat.models import ProviderMembership

                            assigned_provider_ids = set(
                                conversation.providers.values_list(
                                    'id', flat=True
                                )
                            )
                            room_provider_ids = set(
                                room.providers.values_list(
                                    'id', flat=True
                                )
                            )

                            eligible_provider_ids = (
                                assigned_provider_ids & room_provider_ids
                            )

                            allowed_provider_ids = list(
                                ProviderMembership.objects.filter(
                                    room=room,
                                    provider_id__in=eligible_provider_ids,
                                    joined_at__lte=wa_message.timestamp,
                                )
                                .filter(
                                    Q(left_at__isnull=True) |
                                    Q(left_at__gte=wa_message.timestamp)
                                )
                                .values_list('provider_id', flat=True)
                                .distinct()
                            )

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
                                                'allowed_provider_ids': allowed_provider_ids,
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
                        raise

        # STEP 6: Acknowledge receipt to Meta
        return JsonResponse({'status': 'received'}, status=200)

    return HttpResponse('Method not allowed', status=405)


