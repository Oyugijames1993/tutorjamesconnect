
from django.contrib import admin

from .models import (
    WhatsAppClient,
    WhatsAppConversation,
    WhatsAppMessage,
)


@admin.register(WhatsAppClient)
class WhatsAppClientAdmin(admin.ModelAdmin):
    list_display = (
        'client_number',
        'phone_number',
        'display_name',
        'created_at',
        'is_active',
    )
    search_fields = (
        'client_number',
        'phone_number',
        'display_name',
    )
    list_filter = ('is_active',)


@admin.register(WhatsAppConversation)
class WhatsAppConversationAdmin(admin.ModelAdmin):
    list_display = (
        'id',
        'client',
        'admin',
        'status',
        'created_at',
        'last_activity_at',
    )
    list_filter = ('status',)
    search_fields = (
        'client__client_number',
        'client__phone_number',
        'client__display_name',
    )


@admin.register(WhatsAppMessage)
class WhatsAppMessageAdmin(admin.ModelAdmin):
    list_display = (
        'id',
        'conversation',
        'sender_type',
        'direction',
        'message_type',
        'status',
        'timestamp',
    )
    list_filter = (
        'sender_type',
        'direction',
        'message_type',
        'status',
    )
    search_fields = (
        'body',
        'whatsapp_message_id',
    )
    readonly_fields = ('timestamp',)

