
# Create your models here.

from django.db import models
from django.db import transaction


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

                super().save(*args, **kwargs)
        else:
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
            )
        ]

    def __str__(self):
        return f"{self.client.client_number} in {self.room.name}"
