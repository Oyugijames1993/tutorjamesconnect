
from django.db import transaction
from django.core.exceptions import ValidationError

from whatsapp.models import WhatsAppConversation


@transaction.atomic
def claim_conversation(conversation_id, admin_user):
    """
    Assign a WhatsApp conversation to the first administrator
    who successfully claims it.

    Other administrators can still view and supervise it.
    """

    if not admin_user.is_authenticated:
        raise ValidationError("Authentication is required.")

    if admin_user.role != "admin":
        raise ValidationError(
            "Only administrators can claim conversations."
        )

    try:
        conversation = (
            WhatsAppConversation.objects
            .select_for_update()
            .get(pk=conversation_id)
        )
    except WhatsAppConversation.DoesNotExist:
        raise ValidationError("Conversation does not exist.")

    # Another administrator has already claimed it.
    if conversation.admin_id:
        if conversation.admin_id == admin_user.id:
            return conversation

        raise ValidationError(
            "This conversation has already been claimed "
            "by another administrator."
        )

    conversation.admin = admin_user
    conversation.status = "admin_handling"

    conversation.save(
        update_fields=["admin", "status"]
    )

    # Synchronize the responsible administrator with the permanent room.
    from whatsapp.models import WhatsAppRoomMember

    membership = (
        WhatsAppRoomMember.objects
        .select_related("room")
        .filter(client=conversation.client)
        .first()
    )

    if membership:
        membership.room.admin = admin_user
        membership.room.save(update_fields=["admin"])

    return conversation


def release_conversation(conversation_id, admin_user):
    """
    Allow the responsible administrator to release a conversation
    back into the shared administrator inbox.
    """

    if not admin_user.is_authenticated:
        raise ValidationError("Authentication is required.")

    if admin_user.role != "admin":
        raise ValidationError(
            "Only administrators can release conversations."
        )

    with transaction.atomic():
        try:
            conversation = (
                WhatsAppConversation.objects
                .select_for_update()
                .get(pk=conversation_id)
            )
        except WhatsAppConversation.DoesNotExist:
            raise ValidationError("Conversation does not exist.")

        if conversation.admin_id != admin_user.id:
            raise ValidationError(
                "Only the responsible administrator can "
                "release this conversation."
            )

        conversation.admin = None
        conversation.status = "new"

        conversation.save(
            update_fields=["admin", "status"]
        )

        # Release the administrator assignment on the permanent room too.
        from whatsapp.models import WhatsAppRoomMember

        membership = (
            WhatsAppRoomMember.objects
            .select_related("room")
            .filter(client=conversation.client)
            .first()
        )

        if membership:
            membership.room.admin = None
            membership.room.save(update_fields=["admin"])

        return conversation
