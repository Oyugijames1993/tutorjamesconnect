from django.shortcuts import render
from rest_framework import generics, status
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from django.shortcuts import get_object_or_404
from django.db.models import Q
from .models import ChatRoom, Message, SharedFile
from .serializers import ChatRoomSerializer, MessageSerializer
from .moderation import moderate_message, ACTION_SEND, ACTION_HOLD, ACTION_BLOCK, ACTION_REDIRECT_ADMIN


def _format_size(n_bytes):
    if n_bytes < 1024:
        return f"{n_bytes} B"
    if n_bytes < 1024 ** 2:
        return f"{n_bytes // 1024} KB"
    return f"{n_bytes / 1024 ** 2:.1f} MB"


class ChatRoomListView(generics.ListAPIView):
    serializer_class   = ChatRoomSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        user = self.request.user
        if user.role in ['admin', 'super_admin']:
            return ChatRoom.objects.all()
        if user.role == 'client':
            return ChatRoom.objects.filter(
                Q(client=user) | Q(extra_clients=user)
            ).distinct()
        if user.role == 'provider':
            return ChatRoom.objects.filter(providers=user)
        return ChatRoom.objects.none()


class ChatRoomCreateView(generics.CreateAPIView):
    serializer_class   = ChatRoomSerializer
    permission_classes = [IsAuthenticated]

    def create(self, request, *args, **kwargs):
        if request.user.role not in ['admin', 'super_admin']:
            return Response(
                {'error': 'Only admins can create rooms.'},
                status=status.HTTP_403_FORBIDDEN,
            )
        name      = request.data.get('name')
        client_id = request.data.get('client_id')
        from accounts.models import CustomUser
        client = get_object_or_404(CustomUser, pk=client_id, role='client')
        room   = ChatRoom.objects.create(
            name=name, client=client, admin=request.user
        )
        return Response(ChatRoomSerializer(room).data, status=status.HTTP_201_CREATED)


class MessageListView(generics.ListAPIView):
    serializer_class   = MessageSerializer
    permission_classes = [IsAuthenticated]
    def get_queryset(self):
        room_id = self.kwargs['room_id']
        room    = get_object_or_404(ChatRoom, pk=room_id)
        user    = self.request.user
        if not room.is_member(user):
            return Message.objects.none()
        qs = room.messages.filter(status__in=['sent', 'approved'])
        if user.role not in ('admin', 'super_admin'):
            qs = qs.filter(~Q(target='admin') | Q(sender=user))
        if user.role == 'provider':
            # Same membership-window scoping as the WebSocket history path
            # in consumers.py — never show messages sent while this
            # provider was removed from the room, even across multiple
            # remove/re-add cycles.
            from .models import ProviderMembership
            windows = list(
                ProviderMembership.objects
                .filter(room=room, provider=user)
                .values_list('joined_at', 'left_at')
            )
            visible_ids = [
                m.id for m in qs
                if m.sender_id == user.id or any(
                    joined <= m.timestamp and (left is None or m.timestamp <= left)
                    for joined, left in windows
                )
            ]
            qs = qs.filter(id__in=visible_ids)
        return qs


class SendMessageView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, room_id):
        room = get_object_or_404(ChatRoom, pk=room_id)
        user = request.user
        body = request.data.get('body', '').strip()

        if room.status == 'closed':
            return Response(
                {'error': 'This room is closed.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not room.is_member(user):
            return Response(
                {'error': 'You are not a member of this room.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        if not body:
            return Response(
                {'error': 'Message cannot be empty.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        action, reason = moderate_message(user.role, body)

        if action == ACTION_BLOCK:
            return Response(
                {'error': reason},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if action == ACTION_REDIRECT_ADMIN:
            msg = Message.objects.create(
                room=room,
                sender=user,
                body=body,
                status='sent',
                target='admin',
                flagged=bool(reason),
                flag_reason=reason or '',
            )
            return Response(
                MessageSerializer(msg).data,
                status=status.HTTP_201_CREATED,
            )

        if action == ACTION_HOLD:
            msg = Message.objects.create(
                room=room,
                sender=user,
                body=body,
                status='pending',
                flagged=True,
                flag_reason=reason,
            )
            return Response(
                {
                    'message': MessageSerializer(msg).data,
                    'warning': reason,
                },
                status=status.HTTP_201_CREATED,
            )

        msg = Message.objects.create(
            room=room,
            sender=user,
            body=body,
            status='sent',
        )
        return Response(
            MessageSerializer(msg).data,
            status=status.HTTP_201_CREATED,
        )


class PendingMessagesView(generics.ListAPIView):
    serializer_class   = MessageSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        if self.request.user.role not in ['admin', 'super_admin']:
            return Message.objects.none()
        return Message.objects.filter(status='pending').order_by('-timestamp')


class PendingFilesView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        if request.user.role not in ['admin', 'super_admin']:
            return Response({'error': 'Admin only.'}, status=403)

        files = SharedFile.objects.filter(
            status='pending'
        ).select_related(
            'sender', 'whatsapp_sender', 'room'
        ).order_by('-uploaded_at')

        data = []
        for f in files:
            if f.sender_id:
                sender_name = f.sender.display_name
            else:
                sender_name = (
                    f.whatsapp_sender.display_name
                    or f.whatsapp_sender.client_number
                )

            data.append({
                'id': f.id,
                'room': f.room.id,
                'room_name': f.room.name,
                'sender': {'display_name': sender_name},
                'file_name': f.file_name,
                'file_size_display': _format_size(f.file_size),
            })

        return Response(data)

class ApproveMessageView(APIView):
    permission_classes = [IsAuthenticated]
    def post(self, request, message_id):
        if request.user.role != 'admin':
            return Response(
                {'error': 'Only admins can approve messages.'},
                status=status.HTTP_403_FORBIDDEN,
            )
        msg = get_object_or_404(Message, pk=message_id, status='pending')
        msg.status = 'approved'
        msg.save()

        from channels.layers import get_channel_layer
        from asgiref.sync import async_to_sync
        channel_layer = get_channel_layer()
        async_to_sync(channel_layer.group_send)(
            f'chat_{msg.room_id}',
            {
                'type':      'message_approved',
                'id':        msg.id,
                'body':      msg.body,
                'sender':    msg.sender.display_name,
                'sender_id': msg.sender_id,
                'role':      msg.sender.role,
                'target':    msg.target,
                'time':      msg.timestamp.isoformat(),
            }
        )

        return Response(
            {
                'message': MessageSerializer(msg).data,
                'detail':  'Message approved and delivered to client.',
            }
        )
class RejectMessageView(APIView):
    permission_classes = [IsAuthenticated]
    def post(self, request, message_id):
        if request.user.role != 'admin':
            return Response(
                {'error': 'Only admins can reject messages.'},
                status=status.HTTP_403_FORBIDDEN,
            )
        # Kept in the database with status='rejected' rather than deleted —
        # this is deliberate: it's evidence admin can refer back to (e.g.
        # a provider repeatedly trying to share contact info), and both
        # admin and the original sender should still see it, tagged
        # "Rejected", rather than it silently vanishing.
        msg = get_object_or_404(Message, pk=message_id, status='pending')
        msg.status = 'rejected'
        msg.save()

        from channels.layers import get_channel_layer
        from asgiref.sync import async_to_sync
        channel_layer = get_channel_layer()
        async_to_sync(channel_layer.group_send)(
            f'chat_{msg.room_id}',
            {
                'type':      'message_rejected',
                'id':        msg.id,
                'body':      msg.body,
                'sender':    msg.sender.display_name,
                'sender_id': msg.sender_id,
                'role':      msg.sender.role,
                'target':    msg.target,
                'time':      msg.timestamp.isoformat(),
            }
        )

        return Response({'detail': 'Message rejected.'})
class CheckMessageView(APIView):
    """
    Dry-run moderation check — runs the same rules SendMessageView/the
    WebSocket consumer use, but saves nothing. Lets the app warn a
    provider BEFORE they actually send a message that's likely to get
    held for admin review (e.g. it looks like a phone number or social
    handle), so they can choose to proceed or rewrite it.
    """
    permission_classes = [IsAuthenticated]
    def post(self, request):
        body = request.data.get('body', '').strip()
        action, reason = moderate_message(request.user.role, body)
        return Response({'action': action, 'reason': reason})


class InviteProviderView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, room_id):
        if request.user.role not in ('admin', 'super_admin'):
            return Response(
                {'error': 'Only admins can invite providers.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        room = get_object_or_404(ChatRoom, pk=room_id)

        provider_id = request.data.get('provider_id')
        if not provider_id:
            return Response(
                {'error': 'provider_id is required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        from accounts.models import CustomUser
        from django.utils import timezone

        provider = get_object_or_404(CustomUser, pk=provider_id, role='provider')

        if room.providers.filter(id=provider.id).exists():
            return Response(
                {'error': 'Provider is already in this room.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        room.providers.add(provider)

        # Start a new membership window for this provider in this room.
        from .models import ProviderMembership
        ProviderMembership.objects.create(
            room=room,
            provider=provider,
        )

        # Keep WhatsApp conversation assignments synchronized.
        for membership in room.whatsapp_members.select_related('client'):
            from whatsapp.models import WhatsAppConversation

            conversation = WhatsAppConversation.objects.filter(
                client=membership.client
            ).first()

            if conversation:
                conversation.providers.add(provider)
                conversation.status = 'assigned'
                conversation.save(update_fields=['status'])

        room.status             = 'active'
        room.provider_joined_at = timezone.now()
        room.save()

        # No join message — provider identity is hidden from clients

        from accounts.push import send_push_to_user
        send_push_to_user(
            provider,
            title='Added to a new room',
            body=f'You\'ve been added to "{room.name}"',
            sound_type='message',
            url=f'/chat/{room.id}',
        )

        return Response(
            ChatRoomSerializer(room).data,
            status=status.HTTP_200_OK,
        )


class RemoveProviderView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, room_id):
        if request.user.role != 'admin':
            return Response(
                {'error': 'Only admins can remove providers.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        room = get_object_or_404(ChatRoom, pk=room_id)

        provider_id = request.data.get('provider_id')
        if not provider_id:
            return Response(
                {'error': 'provider_id is required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        from accounts.models import CustomUser

        provider = get_object_or_404(CustomUser, pk=provider_id, role='provider')

        if not room.providers.filter(id=provider.id).exists():
            return Response(
                {'error': 'Provider is not in this room.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        room.providers.remove(provider)

        # Keep WhatsApp conversation assignments synchronized.
        for membership in room.whatsapp_members.select_related('client'):
            from whatsapp.models import WhatsAppConversation

            conversation = WhatsAppConversation.objects.filter(
                client=membership.client
            ).first()

            if conversation:
                conversation.providers.remove(provider)

                if conversation.providers.exists():
                    conversation.status = 'assigned'
                else:
                    conversation.status = (
                        'admin_handling' if conversation.admin_id else 'new'
                    )

                conversation.save(update_fields=['status'])

        if room.providers.count() == 0:
            room.status = 'negotiating'
            room.save()

        # Close their open membership window so anything sent from this
        # point forward (until/unless they're re-added) is invisible to
        # them in message history.
        from django.utils import timezone
        from .models import ProviderMembership
        ProviderMembership.objects.filter(
            room=room, provider=provider, left_at__isnull=True
        ).update(left_at=timezone.now())

        # No removal message — provider identity is hidden from clients

        return Response(
            ChatRoomSerializer(room).data,
            status=status.HTTP_200_OK,
        )


class InviteClientView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, room_id):
        room = get_object_or_404(ChatRoom, pk=room_id)
        user = request.user

        if user.role == 'admin':
            client_id = request.data.get('client_id')
            if not client_id:
                return Response({'error': 'client_id is required.'}, status=400)
            from accounts.models import CustomUser
            invitee = get_object_or_404(CustomUser, pk=client_id, role='client')
        else:
            if not (user.id == room.client_id or
                    room.extra_clients.filter(id=user.id).exists()):
                return Response({'error': 'Not a room member.'}, status=403)

            phone_number = request.data.get('phone_number', '').strip()
            if not phone_number:
                return Response({'error': 'Phone number is required.'}, status=400)

            from accounts.models import CustomUser
            try:
                invitee = CustomUser.objects.get(
                    phone_number=phone_number,
                    role='client'
                )
            except CustomUser.DoesNotExist:
                return Response(
                    {'error': 'No client found with that phone number.'},
                    status=404
                )

        if room.status == 'closed':
            return Response({'error': 'Room is closed.'}, status=400)

        if invitee.id == room.client_id:
            return Response({'error': 'This client is already in the room.'}, status=400)

        if room.extra_clients.filter(id=invitee.id).exists():
            return Response({'error': 'This client is already in the room.'}, status=400)

        room.extra_clients.add(invitee)

        # No invite message — keep room activity private

        return Response(ChatRoomSerializer(room).data, status=200)


class RemoveClientView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, room_id):
        if request.user.role != 'admin':
            return Response({'error': 'Admin only.'}, status=403)

        room = get_object_or_404(ChatRoom, pk=room_id)

        client_id = request.data.get('client_id')
        if not client_id:
            return Response({'error': 'client_id is required.'}, status=400)

        from accounts.models import CustomUser

        client = get_object_or_404(CustomUser, pk=client_id, role='client')

        if not room.extra_clients.filter(id=client.id).exists():
            return Response({'error': 'Client is not in this room.'}, status=400)

        room.extra_clients.remove(client)

        # No removal message — keep room activity private

        return Response(ChatRoomSerializer(room).data, status=200)


class RoomSettingsView(APIView):
    permission_classes = [IsAuthenticated]

    def patch(self, request, room_id):
        if request.user.role != 'admin':
            return Response({'error': 'Admin only.'}, status=403)

        room = get_object_or_404(ChatRoom, pk=room_id)

        if 'provider_files_need_approval' in request.data:
            room.provider_files_need_approval = request.data['provider_files_need_approval']
        if 'client_files_need_approval' in request.data:
            room.client_files_need_approval = request.data['client_files_need_approval']
        if 'files_enabled' in request.data:
            room.files_enabled = request.data['files_enabled']
        if 'negotiation_mode' in request.data:
            room.negotiation_mode = request.data['negotiation_mode']

        room.save()
        return Response(ChatRoomSerializer(room).data)


class ImproveMessageWithAIView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        from django.conf import settings
        from openai import OpenAI, OpenAIError

        if request.user.role not in ('admin', 'super_admin', 'provider'):
            return Response(
                {'error': 'You are not permitted to use AI message suggestions.'},
                status=403
            )

        draft = request.data.get('draft', '')

        if not isinstance(draft, str) or not draft.strip():
            return Response({'error': 'Message draft is required.'}, status=400)

        draft = draft.strip()

        if len(draft) > 4000:
            return Response(
                {'error': 'Message draft cannot exceed 4,000 characters.'},
                status=400
            )

        if not settings.OPENAI_API_KEY:
            return Response(
                {'error': 'AI service is not configured.'},
                status=503
            )

        try:
            client = OpenAI(api_key=settings.OPENAI_API_KEY)

            response = client.chat.completions.create(
                model=settings.OPENAI_MODEL,
                messages=[
                    {
                        'role': 'system',
                        'content': (
                            'You are a professional communication assistant. '
                            'Rewrite the supplied draft to make it respectful, '
                            'clear, calm and professional. Preserve the original '
                            'meaning, facts, concerns, requests, boundaries and '
                            'negotiating position. Do not invent commitments or '
                            'facts. Do not make the sender unnecessarily apologetic '
                            'or submissive. Do not make them accept unreasonable '
                            'requests. Keep the message concise. If it is already '
                            'professional, make only necessary improvements. '
                            'Return only the improved message.'
                        )
                    },
                    {
                        'role': 'user',
                        'content': draft
                    }
                ],
                temperature=0.3,
                max_tokens=500,
                timeout=20
            )

            suggested_text = response.choices[0].message.content.strip()

            if not suggested_text:
                return Response(
                    {'error': 'AI did not return a suggestion. Your draft is unchanged.'},
                    status=502
                )

            return Response({'suggested_text': suggested_text}, status=200)

        except OpenAIError:
            return Response(
                {
                    'error': (
                        'AI suggestions are temporarily unavailable. '
                        'You can still send your original message.'
                    )
                },
                status=503
            )
