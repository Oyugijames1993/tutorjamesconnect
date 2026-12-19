
from django.db import models, transaction


class WhatsAppClientCounter(models.Model):
    value = models.PositiveIntegerField(default=0)


class WhatsAppClient(models.Model):
    client_number = models.CharField(
        max_length=20,
        unique=True,
        editable=False
    )
    phone_number = models.CharField(
        max_length=20,
        unique=True
    )
    display_name = models.CharField(
        max_length=150,
        blank=True
    )
    referral_code = models.CharField(
        max_length=30,
        unique=True,
        blank=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    is_active = models.BooleanField(default=True)

    def save(self, *args, **kwargs):
        if not self.client_number:
            with transaction.atomic():
                counter, _ = (
                    WhatsAppClientCounter.objects
                    .select_for_update()
                    .get_or_create(pk=1)
                )
                counter.value += 1
                counter.save()

                self.client_number = f"WA{counter.value:03d}"
                self.referral_code = (
                    f"TutorJames{int(self.client_number[2:])}"
                )

                super().save(*args, **kwargs)
        else:
            if not self.referral_code:
                self.referral_code = (
                    f"TutorJames{int(self.client_number[2:])}"
                )

            super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.client_number} - {self.phone_number}"


from chat.models import ChatRoom


class WhatsAppRoomMember(models.Model):
    room = models.ForeignKey(
        ChatRoom,
        on_delete=models.CASCADE,
        related_name='whatsapp_members'
    )
    client = models.ForeignKey(
        WhatsAppClient,
        on_delete=models.CASCADE,
        related_name='room_memberships'
    )
    linked_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['room', 'client'],
                name='unique_whatsapp_client_per_room'
            ),
            models.UniqueConstraint(
                fields=['client'],
                name='unique_whatsapp_client_room'
            )
        ]

    def __str__(self):
        return f"{self.client.client_number} in {self.room.name}"


class WhatsAppConversation(models.Model):
    STATUS_CHOICES = [
        ('new', 'New'),
        ('admin_handling', 'Admin Handling'),
        ('assigned', 'Provider Assigned'),
    ]

    client = models.OneToOneField(
        WhatsAppClient,
        on_delete=models.CASCADE,
        related_name='conversation'
    )

    admin = models.ForeignKey(
        'accounts.CustomUser',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='managed_whatsapp_conversations'
    )

    providers = models.ManyToManyField(
        'accounts.CustomUser',
        blank=True,
        related_name='assigned_whatsapp_conversations',
        limit_choices_to={'role': 'provider'}
    )

    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default='new'
    )

    created_at = models.DateTimeField(auto_now_add=True)
    last_activity_at = models.DateTimeField(auto_now=True)
    last_inbound_message_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return (
            f"{self.client.client_number} - "
            f"{self.get_status_display()}"
        )


class WhatsAppMessage(models.Model):
    SENDER_CHOICES = [
        ('client', 'Client'),
        ('admin', 'Admin'),
        ('provider', 'Provider'),
        ('ai', 'AI Assistant'),
    ]

    DIRECTION_CHOICES = [
        ('inbound', 'Inbound'),
        ('outbound', 'Outbound'),
    ]

    conversation = models.ForeignKey(
        WhatsAppConversation,
        on_delete=models.CASCADE,
        related_name='messages'
    )

    sender_type = models.CharField(
        max_length=10,
        choices=SENDER_CHOICES
    )

    sender_user = models.ForeignKey(
        'accounts.CustomUser',
        on_delete=models.SET_NULL,
        null=True,
        blank=True
    )

    body = models.TextField(blank=True)

    message_type = models.CharField(
        max_length=30,
        default='text'
    )

    direction = models.CharField(
        max_length=10,
        choices=DIRECTION_CHOICES
    )

    whatsapp_message_id = models.CharField(
        max_length=255,
        unique=True,
        null=True,
        blank=True
    )

    status = models.CharField(
        max_length=20,
        default='received'
    )

    metadata = models.JSONField(default=dict, blank=True)

    shared_file = models.ForeignKey(
        'chat.SharedFile',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='whatsapp_messages',
    )

    timestamp = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['timestamp']

    def __str__(self):
        return f"{self.sender_type}: {self.body[:50]}"



class AdministratorPermission(models.Model):
    PERMISSION_CHOICES = [
        ('can_claim_conversations', 'Claim Conversations'),
        ('can_assign_providers', 'Assign Service Providers'),
        ('can_remove_providers', 'Remove Service Providers'),
        ('can_reassign_conversations', 'Reassign Conversations'),
        ('can_approve_files', 'Approve Files'),
        ('can_manage_service_providers', 'Manage Service Providers'),
    ]

    administrator = models.ForeignKey(
        'accounts.CustomUser',
        on_delete=models.CASCADE,
        related_name='delegated_permissions',
        limit_choices_to={'role': 'admin'}
    )

    permission = models.CharField(
        max_length=50,
        choices=PERMISSION_CHOICES
    )

    granted_by = models.ForeignKey(
        'accounts.CustomUser',
        on_delete=models.PROTECT,
        related_name='permissions_granted'
    )

    granted_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['administrator', 'permission'],
                name='unique_admin_delegated_permission'
            )
        ]

    def __str__(self):
        return f"{self.administrator} - {self.permission}"


class WhatsAppReferral(models.Model):
    referrer = models.ForeignKey(
        WhatsAppClient,
        on_delete=models.PROTECT,
        related_name='referrals_made',
    )
    referred = models.OneToOneField(
        WhatsAppClient,
        on_delete=models.PROTECT,
        related_name='referral_source',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    discount_given = models.BooleanField(default=False)
    discount_given_at = models.DateTimeField(null=True, blank=True)
    discount_given_by = models.ForeignKey(
        'accounts.CustomUser',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='whatsapp_discounts_given',
    )

    class Meta:
        ordering = ['-created_at']
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(referrer=models.F('referred')),
                name='whatsapp_referral_not_self',
            ),
        ]

    def __str__(self):
        return (
            f"{self.referrer.client_number} → "
            f"{self.referred.client_number}"
        )
