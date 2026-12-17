from unittest.mock import patch, Mock
from channels.testing import WebsocketCommunicator
from channels.db import database_sync_to_async
from channels.routing import URLRouter
from chat.routing import websocket_urlpatterns

from django.test import TestCase, TransactionTestCase, override_settings
from rest_framework.test import APIRequestFactory, force_authenticate
from django.core.files.uploadedfile import SimpleUploadedFile

from accounts.models import CustomUser
from chat.models import ChatRoom, SharedFile, Message
from chat.file_sharing_views import (
    _send_file_to_whatsapp,
    UploadFileView,
    retry_pending_whatsapp_files,
)
from whatsapp.models import (
    WhatsAppClient,
    WhatsAppRoomMember,
    WhatsAppConversation,
)
from whatsapp.services.messaging import WhatsAppAPIError


class WhatsAppFileDeliveryTests(TestCase):

    def setUp(self):
        self.admin = CustomUser.objects.create_user(
            username="test_admin",
            email="admin@test.com",
            password="testpass123",
            role="admin",
        )

        self.room = ChatRoom.objects.create(
            name="Test Room",
            admin=self.admin,
        )

        self.client = WhatsAppClient.objects.create(
            phone_number="254700000001",
            display_name="Test Client",
        )

        WhatsAppRoomMember.objects.create(
            room=self.room,
            client=self.client,
        )

        self.conversation = WhatsAppConversation.objects.create(
            client=self.client,
        )

        self.shared_file = SharedFile.objects.create(
            room=self.room,
            sender=self.admin,
            file=SimpleUploadedFile(
                "test.pdf",
                b"test content",
                content_type="application/pdf",
            ),
            file_name="test.pdf",
            file_size=12,
            status="direct",
            whatsapp_delivery_status="pending",
        )

    @patch("chat.file_sharing_views.send_whatsapp_file")
    def test_successful_delivery(self, mock_send):
        mock_send.return_value = Mock()

        result = _send_file_to_whatsapp(self.shared_file)

        self.shared_file.refresh_from_db()

        self.assertIsNotNone(result)
        self.assertEqual(self.shared_file.whatsapp_delivery_status, "sent")
        self.assertIsNotNone(self.shared_file.whatsapp_sent_at)
        self.assertEqual(self.shared_file.whatsapp_delivery_error, "")

    @patch("chat.file_sharing_views.send_whatsapp_file")
    def test_closed_service_window_sets_pending(self, mock_send):
        mock_send.side_effect = WhatsAppAPIError(
            "The 24-hour customer service window has expired."
        )

        _send_file_to_whatsapp(self.shared_file)

        self.shared_file.refresh_from_db()

        self.assertEqual(self.shared_file.whatsapp_delivery_status, "pending")

    @patch("chat.file_sharing_views.send_whatsapp_file")
    def test_general_api_error_sets_failed(self, mock_send):
        mock_send.side_effect = WhatsAppAPIError(
            "WhatsApp rejected the file message."
        )

        _send_file_to_whatsapp(self.shared_file)

        self.shared_file.refresh_from_db()

        self.assertEqual(self.shared_file.whatsapp_delivery_status, "failed")

    @patch("chat.file_sharing_views._send_file_to_whatsapp")
    def test_retry_only_processes_pending_approved_or_direct_files(
        self,
        mock_send,
    ):
        approved_file = SharedFile.objects.create(
            room=self.room,
            sender=self.admin,
            file=SimpleUploadedFile("approved.pdf", b"approved"),
            file_name="approved.pdf",
            status="approved",
            whatsapp_delivery_status="pending",
        )

        SharedFile.objects.create(
            room=self.room,
            sender=self.admin,
            file=SimpleUploadedFile("failed.pdf", b"failed"),
            file_name="failed.pdf",
            status="direct",
            whatsapp_delivery_status="failed",
        )

        retry_pending_whatsapp_files(self.room.id)

        self.assertEqual(mock_send.call_count, 2)

        retried_ids = {
            call.args[0].id for call in mock_send.call_args_list
        }

        self.assertEqual(
            retried_ids,
            {self.shared_file.id, approved_file.id},
        )

    @patch("chat.file_sharing_views.send_push_to_user")
    @patch("chat.file_sharing_views.send_push_to_users")
    @patch("chat.file_sharing_views._push_to_group")
    @patch("chat.file_sharing_views._send_file_to_whatsapp")
    def test_super_admin_upload_bypasses_approval(
        self,
        mock_send_whatsapp,
        mock_push_group,
        mock_push_users,
        mock_push_user,
    ):
        super_admin = CustomUser.objects.create_user(
            username="test_super_admin",
            email="superadmin@test.com",
            password="testpass123",
            role="super_admin",
        )

        factory = APIRequestFactory()
        request = factory.post(
            f"/chat/rooms/{self.room.id}/upload-file/",
            {
                "file": SimpleUploadedFile(
                    "super_admin_test.txt",
                    b"Valid UTF-8 test content",
                    content_type="text/plain",
                ),
            },
            format="multipart",
        )
        force_authenticate(request, user=super_admin)

        response = UploadFileView.as_view()(
            request,
            room_id=self.room.id,
        )

        self.assertEqual(response.status_code, 201)

        uploaded_file = SharedFile.objects.get(
            file_name="super_admin_test.txt"
        )

        self.assertEqual(uploaded_file.status, "direct")
        mock_send_whatsapp.assert_called_once_with(uploaded_file)


class MessageVisibilityTests(TestCase):

    def setUp(self):
        self.admin = CustomUser.objects.create_user(
            username="visibility_admin",
            email="visibility_admin@test.com",
            password="testpass123",
            role="admin",
        )

        self.super_admin = CustomUser.objects.create_user(
            username="visibility_superadmin",
            email="visibility_superadmin@test.com",
            password="testpass123",
            role="super_admin",
        )

        self.client_user = CustomUser.objects.create_user(
            username="visibility_client",
            email="visibility_client@test.com",
            password="testpass123",
            role="client",
        )

        self.provider = CustomUser.objects.create_user(
            username="visibility_provider",
            email="visibility_provider@test.com",
            password="testpass123",
            role="provider",
        )

        self.other_client = CustomUser.objects.create_user(
            username="visibility_other_client",
            email="visibility_other_client@test.com",
            password="testpass123",
            role="client",
        )

        self.room = ChatRoom.objects.create(
            name="Visibility Test Room",
            client=self.client_user,
            admin=self.admin,
        )

        from chat.models import ProviderMembership
        self.membership = ProviderMembership.objects.create(
            room=self.room,
            provider=self.provider,
        )

        self.everyone_message = Message.objects.create(
            room=self.room,
            sender=self.admin,
            body="General announcement",
            status="sent",
            target="everyone",
        )

        self.admin_only_message = Message.objects.create(
            room=self.room,
            sender=self.admin,
            body="Private price discussion",
            status="sent",
            target="admin",
        )

        self.client_own_admin_message = Message.objects.create(
            room=self.room,
            sender=self.client_user,
            body="My private pricing question",
            status="sent",
            target="admin",
        )

        self.provider_own_admin_message = Message.objects.create(
            room=self.room,
            sender=self.provider,
            body="My private pricing response",
            status="sent",
            target="admin",
        )

        self.other_client_message = Message.objects.create(
            room=self.room,
            sender=self.other_client,
            body="Another client's private message",
            status="sent",
            target="admin",
        )

    def get_message_ids(self, user):
        from rest_framework.test import APIRequestFactory, force_authenticate
        from chat.views import MessageListView

        factory = APIRequestFactory()
        request = factory.get(
            f"/chat/rooms/{self.room.pk}/messages/"
        )
        force_authenticate(request, user=user)

        response = MessageListView.as_view()(
            request,
            room_id=self.room.pk,
        )

        self.assertEqual(response.status_code, 200)
        return {item["id"] for item in response.data}

    def test_client_sees_general_and_own_admin_only_messages(self):
        visible = self.get_message_ids(self.client_user)

        self.assertIn(self.everyone_message.id, visible)
        self.assertIn(self.client_own_admin_message.id, visible)
        self.assertNotIn(self.admin_only_message.id, visible)
        self.assertNotIn(self.provider_own_admin_message.id, visible)
        self.assertNotIn(self.other_client_message.id, visible)

    def test_provider_sees_general_and_own_admin_only_messages(self):
        visible = self.get_message_ids(self.provider)

        self.assertIn(self.everyone_message.id, visible)
        self.assertIn(self.provider_own_admin_message.id, visible)
        self.assertNotIn(self.admin_only_message.id, visible)
        self.assertNotIn(self.client_own_admin_message.id, visible)
        self.assertNotIn(self.other_client_message.id, visible)

    def test_admin_sees_all_admin_only_messages(self):
        visible = self.get_message_ids(self.admin)

        self.assertIn(self.admin_only_message.id, visible)
        self.assertIn(self.client_own_admin_message.id, visible)
        self.assertIn(self.provider_own_admin_message.id, visible)
        self.assertIn(self.other_client_message.id, visible)

    def test_super_admin_sees_all_admin_only_messages(self):
        visible = self.get_message_ids(self.super_admin)

        self.assertIn(self.admin_only_message.id, visible)
        self.assertIn(self.client_own_admin_message.id, visible)
        self.assertIn(self.provider_own_admin_message.id, visible)
        self.assertIn(self.other_client_message.id, visible)


@override_settings(
    CHANNEL_LAYERS={
        "default": {
            "BACKEND": "channels.layers.InMemoryChannelLayer",
        }
    }
)
class WebSocketMessageVisibilityTests(TransactionTestCase):

    def setUp(self):
        from chat.models import ProviderMembership

        self.admin = CustomUser.objects.create_user(
            username="ws_visibility_admin",
            email="ws_visibility_admin@test.com",
            password="testpass123",
            role="admin",
        )

        self.super_admin = CustomUser.objects.create_user(
            username="ws_visibility_superadmin",
            email="ws_visibility_superadmin@test.com",
            password="testpass123",
            role="super_admin",
        )

        self.client_user = CustomUser.objects.create_user(
            username="ws_visibility_client",
            email="ws_visibility_client@test.com",
            password="testpass123",
            role="client",
        )

        self.provider = CustomUser.objects.create_user(
            username="ws_visibility_provider",
            email="ws_visibility_provider@test.com",
            password="testpass123",
            role="provider",
        )

        self.other_client = CustomUser.objects.create_user(
            username="ws_visibility_other_client",
            email="ws_visibility_other_client@test.com",
            password="testpass123",
            role="client",
        )

        self.room = ChatRoom.objects.create(
            name="WebSocket Visibility Test Room",
            client=self.client_user,
            admin=self.admin,
        )

        ProviderMembership.objects.create(
            room=self.room,
            provider=self.provider,
        )

        self.everyone_message = Message.objects.create(
            room=self.room,
            sender=self.admin,
            body="General announcement",
            status="sent",
            target="everyone",
        )

        self.admin_only_message = Message.objects.create(
            room=self.room,
            sender=self.admin,
            body="Private admin discussion",
            status="sent",
            target="admin",
        )

        self.client_own_admin_message = Message.objects.create(
            room=self.room,
            sender=self.client_user,
            body="Client private question",
            status="sent",
            target="admin",
        )

        self.provider_own_admin_message = Message.objects.create(
            room=self.room,
            sender=self.provider,
            body="Provider private response",
            status="sent",
            target="admin",
        )

        self.other_client_message = Message.objects.create(
            room=self.room,
            sender=self.other_client,
            body="Another client's private message",
            status="sent",
            target="admin",
        )

    async def get_visible_message_ids(self, user):
        application = URLRouter(websocket_urlpatterns)

        async def authenticated_application(scope, receive, send):
            scope = dict(scope)
            scope["user"] = user
            await application(scope, receive, send)

        communicator = WebsocketCommunicator(
            authenticated_application,
            f"/ws/chat/{self.room.pk}/",
        )

        connected, _ = await communicator.connect()
        self.assertTrue(connected, "WebSocket connection was rejected.")

        visible_ids = set()

        try:
            while True:
                event = await communicator.receive_json_from(timeout=3)

                if event.get("type") == "presence_snapshot":
                    break

                if event.get("type") == "message":
                    visible_ids.add(event["id"])

        finally:
            await communicator.disconnect()

        return visible_ids

    async def test_client_visibility(self):
        visible = await self.get_visible_message_ids(self.client_user)

        self.assertIn(self.everyone_message.id, visible)
        self.assertIn(self.client_own_admin_message.id, visible)
        self.assertNotIn(self.admin_only_message.id, visible)
        self.assertNotIn(self.provider_own_admin_message.id, visible)
        self.assertNotIn(self.other_client_message.id, visible)

    async def test_provider_visibility(self):
        visible = await self.get_visible_message_ids(self.provider)

        self.assertIn(self.everyone_message.id, visible)
        self.assertIn(self.provider_own_admin_message.id, visible)
        self.assertNotIn(self.admin_only_message.id, visible)
        self.assertNotIn(self.client_own_admin_message.id, visible)
        self.assertNotIn(self.other_client_message.id, visible)

    async def test_admin_visibility(self):
        visible = await self.get_visible_message_ids(self.admin)

        self.assertIn(self.admin_only_message.id, visible)
        self.assertIn(self.client_own_admin_message.id, visible)
        self.assertIn(self.provider_own_admin_message.id, visible)
        self.assertIn(self.other_client_message.id, visible)

    async def test_super_admin_visibility(self):
        visible = await self.get_visible_message_ids(self.super_admin)

        self.assertIn(self.admin_only_message.id, visible)
        self.assertIn(self.client_own_admin_message.id, visible)
        self.assertIn(self.provider_own_admin_message.id, visible)
        self.assertIn(self.other_client_message.id, visible)


@override_settings(
    CHANNEL_LAYERS={
        "default": {
            "BACKEND": "channels.layers.InMemoryChannelLayer",
        }
    }
)
class ProfessionalismModerationTests(TransactionTestCase):

    def setUp(self):
        from chat.models import ProviderMembership

        self.admin = CustomUser.objects.create_user(
            username="professionalism_admin",
            email="professionalism_admin@test.com",
            password="testpass123",
            role="admin",
        )

        self.provider = CustomUser.objects.create_user(
            username="professionalism_provider",
            email="professionalism_provider@test.com",
            password="testpass123",
            role="provider",
        )

        self.client_user = CustomUser.objects.create_user(
            username="professionalism_client",
            email="professionalism_client@test.com",
            password="testpass123",
            role="client",
        )

        self.room = ChatRoom.objects.create(
            name="Professionalism Test Room",
            client=self.client_user,
            admin=self.admin,
        )

        ProviderMembership.objects.create(
            room=self.room,
            provider=self.provider,
        )

    async def connect_provider(self):
        application = URLRouter(websocket_urlpatterns)

        async def authenticated_application(scope, receive, send):
            scope = dict(scope)
            scope["user"] = self.provider
            await application(scope, receive, send)

        communicator = WebsocketCommunicator(
            authenticated_application,
            f"/ws/chat/{self.room.pk}/",
        )

        connected, _ = await communicator.connect()
        self.assertTrue(connected, "Provider WebSocket connection failed.")

        # Consume the initial presence snapshot.
        await self.receive_event(communicator, "presence_snapshot")

        return communicator

    async def receive_event(self, communicator, expected_type):
        while True:
            event = await communicator.receive_json_from(timeout=5)
            if event.get("type") == expected_type:
                return event

    @patch("chat.consumers.assess_professionalism")
    async def test_professional_message_is_delivered(self, mock_assess):
        from unittest.mock import AsyncMock

        mock_assess.side_effect = None
        mock_assess.return_value = {
            "classification": "professional",
            "reason": "",
            "suggested_text": "",
        }

        communicator = await self.connect_provider()

        try:
            await communicator.send_json_to({
                "body": "Please let me know when the work is ready.",
                "target": "everyone",
            })

            event = await self.receive_event(communicator, "message")

            self.assertEqual(event["type"], "message")
            self.assertEqual(
                event["body"],
                "Please let me know when the work is ready.",
            )
            self.assertEqual(
                await database_sync_to_async(
                    lambda: Message.objects.filter(
                        room=self.room,
                        body="Please let me know when the work is ready.",
                        status="sent",
                    ).count()
                )(),
                1,
            )
        finally:
            await communicator.disconnect()

    @patch("chat.consumers.assess_professionalism")
    async def test_slightly_unprofessional_message_waits_for_confirmation(
        self, mock_assess
    ):
        mock_assess.return_value = {
            "classification": "slightly_unprofessional",
            "reason": "The wording sounds dismissive.",
            "suggested_text": "Please follow the agreed instructions.",
        }

        communicator = await self.connect_provider()
        original = "Just do what I told you."

        try:
            await communicator.send_json_to({
                "body": original,
                "target": "everyone",
            })

            event = await self.receive_event(communicator, "professionalism_warning")

            self.assertEqual(event["type"], "professionalism_warning")
            self.assertEqual(event["original"], original)
            self.assertEqual(
                event["suggested_text"],
                "Please follow the agreed instructions.",
            )
            self.assertTrue(event["confirmation_token"])

            self.assertFalse(
                await database_sync_to_async(
                    lambda: Message.objects.filter(
                        room=self.room, body=original
                    ).exists()
                )()
            )
        finally:
            await communicator.disconnect()

    @patch("chat.consumers.assess_professionalism")
    async def test_confirmation_delivers_original_once(self, mock_assess):
        mock_assess.return_value = {
            "classification": "slightly_unprofessional",
            "reason": "The wording sounds dismissive.",
            "suggested_text": "Please follow the agreed instructions.",
        }

        communicator = await self.connect_provider()
        original = "Just do what I told you."

        try:
            await communicator.send_json_to({
                "body": original,
                "target": "everyone",
            })

            warning = await self.receive_event(communicator, "professionalism_warning")
            self.assertEqual(warning["type"], "professionalism_warning")

            await communicator.send_json_to({
                "body": original,
                "target": warning["target"],
                "confirmation_token": warning["confirmation_token"],
            })

            event = await self.receive_event(communicator, "message")

            self.assertEqual(event["type"], "message")
            self.assertEqual(event["body"], original)

            self.assertEqual(
                await database_sync_to_async(
                    lambda: Message.objects.filter(
                        room=self.room,
                        body=original,
                        status="sent",
                    ).count()
                )(),
                1,
            )

            # A confirmation token must not be reusable.
            await communicator.send_json_to({
                "body": original,
                "target": warning["target"],
                "confirmation_token": warning["confirmation_token"],
            })

            error = await self.receive_event(communicator, "error")
            self.assertEqual(error["type"], "error")

            self.assertEqual(
                await database_sync_to_async(
                    lambda: Message.objects.filter(
                        room=self.room,
                        body=original,
                        status="sent",
                    ).count()
                )(),
                1,
            )
        finally:
            await communicator.disconnect()

    @patch("chat.consumers.send_push_to_users")
    @patch("chat.consumers.assess_professionalism")
    async def test_abusive_message_is_held_for_admin_review(
        self, mock_assess, mock_push
    ):
        mock_assess.return_value = {
            "classification": "abusive",
            "reason": "The message contains a severe personal insult.",
            "suggested_text": "",
        }

        communicator = await self.connect_provider()
        abusive_text = "You are completely worthless."

        try:
            await communicator.send_json_to({
                "body": abusive_text,
                "target": "everyone",
            })

            event = await communicator.receive_json_from(timeout=3)

            self.assertEqual(event["type"], "message")
            self.assertEqual(event["status"], "pending")

            held_status, held_flagged, held_reason = (
                await database_sync_to_async(
                    lambda: (
                        lambda message: (
                            message.status,
                            message.flagged,
                            message.flag_reason,
                        )
                    )(
                        Message.objects.get(
                            room=self.room,
                            body=abusive_text,
                        )
                    )
                )()
            )

            self.assertEqual(held_status, "pending")
            self.assertTrue(held_flagged)
            self.assertIn("AI professionalism review", held_reason)

            mock_push.assert_called()
        finally:
            await communicator.disconnect()
