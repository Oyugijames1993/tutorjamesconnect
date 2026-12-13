import logging
import mimetypes
from whatsapp.services.file_validation import validate_uploaded_file
from whatsapp.models import WhatsAppRoomMember, WhatsAppConversation
from whatsapp.services.messaging import send_whatsapp_file, WhatsAppAPIError
import os
from django.utils import timezone
from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from rest_framework.parsers import MultiPartParser, FormParser
from rest_framework import status
from channels.layers import get_channel_layer
from asgiref.sync import async_to_sync

from .models import ChatRoom, SharedFile
from accounts.push import send_push_to_user, send_push_to_users


logger = logging.getLogger(__name__)


def _format_size(n_bytes):
    if n_bytes < 1024:
        return f"{n_bytes} B"
    if n_bytes < 1024 ** 2:
        return f"{n_bytes // 1024} KB"
    return f"{n_bytes / 1024 ** 2:.1f} MB"


def _push_to_group(group_name, payload):
    channel_layer = get_channel_layer()
    async_to_sync(channel_layer.group_send)(group_name, payload)


def _is_room_member(room, user):
    return room.is_member(user)


def _room_everyone(room, exclude_id=None):
    """Users currently entitled to receive file notifications in this room."""
    from accounts.models import CustomUser
    from .models import ProviderMembership

    people = list(
        CustomUser.objects.filter(role__in=['admin', 'super_admin'])
    )

    if room.client_id:
        people.append(room.client)

    people.extend(room.extra_clients.all())

    active_provider_ids = ProviderMembership.objects.filter(
        room=room,
        left_at__isnull=True,
    ).values_list('provider_id', flat=True).distinct()

    people.extend(
        CustomUser.objects.filter(
            id__in=active_provider_ids,
            role='provider',
        )
    )

    unique_people = {person.id: person for person in people}

    if exclude_id is not None:
        unique_people.pop(exclude_id, None)

    return list(unique_people.values())


def _send_file_to_whatsapp(shared):
    """
    Forward an approved/direct app-uploaded file to the linked
    WhatsApp client and persist its delivery state.
    """
    if not shared.sender_id:
        return None

    sender = shared.sender

    if sender.role not in ("admin", "super_admin", "provider"):
        return None

    try:
        membership = (
            WhatsAppRoomMember.objects
            .select_related("client")
            .get(room=shared.room)
        )

        conversation = WhatsAppConversation.objects.get(
            client=membership.client
        )

        sender_type = (
            "provider" if sender.role == "provider" else "admin"
        )

        message = send_whatsapp_file(
            conversation=conversation,
            shared_file=shared,
            sender_type=sender_type,
            sender_user=sender,
        )

        shared.whatsapp_delivery_status = "sent"
        shared.whatsapp_sent_at = timezone.now()
        shared.whatsapp_delivery_error = ""
        shared.save(update_fields=[
            "whatsapp_delivery_status",
            "whatsapp_sent_at",
            "whatsapp_delivery_error",
        ])

        return message

    except WhatsAppAPIError as error:
        error_text = str(error)
        window_closed = (
            "24-hour" in error_text.lower()
            or "no recent inbound" in error_text.lower()
        )

        shared.whatsapp_delivery_status = (
            "pending" if window_closed else "failed"
        )
        shared.whatsapp_delivery_error = error_text
        shared.save(update_fields=[
            "whatsapp_delivery_status",
            "whatsapp_delivery_error",
        ])

        logger.exception(
            "WhatsApp delivery failed for SharedFile %s.",
            shared.id,
        )

    except WhatsAppRoomMember.DoesNotExist:
        error_text = "No WhatsApp client is linked to this room."
        logger.warning("%s Room: %s", error_text, shared.room_id)
        shared.whatsapp_delivery_status = "failed"
        shared.whatsapp_delivery_error = error_text
        shared.save(update_fields=[
            "whatsapp_delivery_status",
            "whatsapp_delivery_error",
        ])

    except WhatsAppRoomMember.MultipleObjectsReturned:
        error_text = "Multiple WhatsApp clients are linked to this room."
        logger.error("%s Room: %s", error_text, shared.room_id)
        shared.whatsapp_delivery_status = "failed"
        shared.whatsapp_delivery_error = error_text
        shared.save(update_fields=[
            "whatsapp_delivery_status",
            "whatsapp_delivery_error",
        ])

    except WhatsAppConversation.DoesNotExist:
        error_text = "No WhatsApp conversation exists for the linked client."
        logger.warning("%s Room: %s", error_text, shared.room_id)
        shared.whatsapp_delivery_status = "failed"
        shared.whatsapp_delivery_error = error_text
        shared.save(update_fields=[
            "whatsapp_delivery_status",
            "whatsapp_delivery_error",
        ])

    except Exception as error:
        logger.exception(
            "Unexpected error forwarding SharedFile %s to WhatsApp.",
            shared.id,
        )
        shared.whatsapp_delivery_status = "failed"
        shared.whatsapp_delivery_error = str(error)
        shared.save(update_fields=[
            "whatsapp_delivery_status",
            "whatsapp_delivery_error",
        ])

    return None


def retry_pending_whatsapp_files(room_id):
    """
    Retry approved/direct app-uploaded files awaiting WhatsApp delivery.
    Called after a new inbound WhatsApp message reopens the service window.
    """
    pending_files = (
        SharedFile.objects
        .filter(
            room_id=room_id,
            status__in=("approved", "direct"),
            whatsapp_delivery_status="pending",
            sender__isnull=False,
        )
        .select_related("sender", "room")
        .order_by("uploaded_at")
    )

    for shared in pending_files:
        _send_file_to_whatsapp(shared)


class UploadFileView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes     = [MultiPartParser, FormParser]

    def post(self, request, room_id):
        room = get_object_or_404(ChatRoom, pk=room_id)
        user = request.user

        if not _is_room_member(room, user):
            return Response({'error': 'Not a room member.'}, status=403)

        if room.status == 'closed':
            return Response({'error': 'Room is closed.'}, status=400)

        if not room.files_enabled:
            return Response({'error': 'File sharing is disabled for this room.'}, status=400)

        uploaded = request.FILES.get('file')
        if not uploaded:
            return Response({'error': 'No file provided.'}, status=400)

        try:
            file_info = validate_uploaded_file(uploaded)
            file_type = file_info["message_type"]
        except ValueError as exc:
            return Response({'error': str(exc)}, status=400)

        needs_approval = True
        if user.role in ('admin', 'super_admin'):
            needs_approval = False
        elif user.role == 'client' and not room.client_files_need_approval:
            needs_approval = False
        elif user.role == 'provider' and not room.provider_files_need_approval:
            needs_approval = False

        file_status = 'pending' if needs_approval else 'direct'

        shared = SharedFile.objects.create(
            room      = room,
            sender    = user,
            file      = uploaded,
            file_name = uploaded.name,
            file_size = uploaded.size,
            status    = file_status,
        )

        if needs_approval:
            # Admin-only URL — safe, this group only ever has admin sockets in it.
            admin_preview_url = shared.file.url

            # Global admin notification (badge/pending list, regardless of which room they're viewing)
            _push_to_group('admin_pending', {
                'type':      'pending_file',
                'id':        shared.id,
                'file_name': shared.file_name,
                'file_size': _format_size(shared.file_size),
                'file_url':  admin_preview_url,
                'sender':    user.display_name,
                'room_id':   room.id,
                'room_name': room.name,
            })

            # Notify the room itself — visible only to the uploader (their own bubble)
            # and any admin currently viewing this room. Everyone else's socket
            # will silently ignore this event (see ChatConsumer.pending_file_room).
            _push_to_group(f'chat_{room.id}', {
                'type':      'pending_file_room',
                'id':        shared.id,
                'file_name': shared.file_name,
                'file_size': _format_size(shared.file_size),
                'sender':    user.display_name,
                'sender_id': user.id,
                'role':      user.role,
                'time':      shared.uploaded_at.isoformat(),
            })

            from accounts.models import CustomUser
            send_push_to_users(
                CustomUser.objects.filter(role='admin').exclude(id=user.id),
                title=f'File needs approval — {room.name}',
                body=f'{user.display_name} uploaded {shared.file_name}',
                sound_type='pending',
                url=f'/chat/{room.id}',
            )

            return Response({
                'detail':  'File uploaded and pending admin approval.',
                'file_id': shared.id,
                'status':  'pending',
            }, status=status.HTTP_201_CREATED)

        # Forward directly approved app uploads to the linked WhatsApp client.
        _send_file_to_whatsapp(shared)

        _push_to_group(f'chat_{room.id}', {
            'type':      'file_approved',
            'id':        shared.id,
            'file_name': shared.file_name,
            'file_size': _format_size(shared.file_size),
            'file_url':  shared.file.url,
            'sender':    user.display_name,
            'sender_client_facing': user.client_facing_name,
            'role':      user.role,
            'time':      shared.uploaded_at.isoformat(),
        })
        everyone = _room_everyone(room, exclude_id=user.id)
        client_recipients     = [r for r in everyone if r.role == 'client']
        non_client_recipients = [r for r in everyone if r.role != 'client']
        if client_recipients:
            send_push_to_users(
                client_recipients,
                title=f'{user.client_facing_name} — {room.name}',
                body=f'Shared a file: {shared.file_name}',
                sound_type='message',
                url=f'/chat/{room.id}',
            )
        if non_client_recipients:
            send_push_to_users(
                non_client_recipients,
                title=f'{user.display_name} — {room.name}',
                body=f'Shared a file: {shared.file_name}',
                sound_type='message',
                url=f'/chat/{room.id}',
            )
        return Response({
            'detail': 'File shared in room.',
            'file_id': shared.id,
            'status': shared.status,
            'whatsapp_delivery_status': shared.whatsapp_delivery_status,
            'whatsapp_delivery_error': shared.whatsapp_delivery_error,
        }, status=status.HTTP_201_CREATED)


class ApproveFileView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, file_id):
        if request.user.role not in ['admin', 'super_admin']:
            return Response({'error': 'Admin only.'}, status=403)

        with transaction.atomic():
            shared = get_object_or_404(
                SharedFile.objects.select_for_update(),
                pk=file_id,
                status='pending',
            )
            shared.status = 'approved'
            shared.approved_at = timezone.now()
            shared.save()

        # Forward approved app-uploaded files to the linked WhatsApp client.
        _send_file_to_whatsapp(shared)

        try:
            file_url = shared.file.url
        except Exception:
            file_url = ''

        if shared.sender_id:
            sender_name = shared.sender.display_name
            sender_client_facing = shared.sender.client_facing_name
            sender_role = shared.sender.role
        else:
            sender_name = (
                shared.whatsapp_sender.display_name
                or shared.whatsapp_sender.client_number
            )
            sender_client_facing = sender_name
            sender_role = 'client'

        _push_to_group(f'chat_{shared.room_id}', {
            'type':      'file_approved',
            'id':        shared.id,
            'file_name': shared.file_name,
            'file_size': _format_size(shared.file_size),
            'file_url':  file_url,
            'sender':    sender_name,
            'sender_client_facing': sender_client_facing,
            'role':      sender_role,
            'time':      shared.approved_at.isoformat(),
        })
        send_push_to_users(
            _room_everyone(shared.room, exclude_id=request.user.id),
            title=f'File approved — {shared.room.name}',
            body=f'{shared.file_name} is now visible in the room',
            sound_type='message',
            url=f'/chat/{shared.room_id}',
        )

        return Response({
            'detail': 'File approved and shared in room.',
            'file_id': shared.id,
            'status': shared.status,
            'whatsapp_delivery_status': shared.whatsapp_delivery_status,
            'whatsapp_delivery_error': shared.whatsapp_delivery_error,
        })


class RejectFileView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, file_id):
        if request.user.role not in ['admin', 'super_admin']:
            return Response({'error': 'Admin only.'}, status=403)

        shared = get_object_or_404(SharedFile, pk=file_id, status='pending')
        shared.status = 'rejected'
        shared.save()

        sender_name = (
            shared.sender.display_name
            if shared.sender_id
            else (
                shared.whatsapp_sender.display_name
                or shared.whatsapp_sender.client_number
            )
        )

        # WhatsApp pending files are admin-only.
        # Do not expose their rejection to providers or other room members.
        if shared.sender_id:
            _push_to_group(f'chat_{shared.room_id}', {
                'type':    'system_message',
                'message': f'A file from {sender_name} was not approved.',
            })

        # Resolve the pending bubble for an app uploader.
        # WhatsApp clients have no app socket, so only admins receive this event.
        _push_to_group(f'chat_{shared.room_id}', {
            'type':      'file_rejected',
            'id':        shared.id,
            'sender_id': shared.sender_id,
        })

        if shared.sender_id:
            send_push_to_user(
                shared.sender,
                title=f'File rejected — {shared.room.name}',
                body=f'{shared.file_name} was not approved',
                sound_type='message',
                url=f'/chat/{shared.room_id}',
            )

        return Response({'detail': 'File rejected.'})

