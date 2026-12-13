from unittest.mock import patch, Mock

from django.test import TestCase
from rest_framework.test import APIRequestFactory, force_authenticate
from django.core.files.uploadedfile import SimpleUploadedFile

from accounts.models import CustomUser
from chat.models import ChatRoom, SharedFile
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
