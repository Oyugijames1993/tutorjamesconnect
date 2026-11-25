# accounts/admin.py
from django.contrib import admin
from django.contrib.auth.admin import UserAdmin
from .models import CustomUser, ProviderProfile, OTP


@admin.register(CustomUser)
class CustomUserAdmin(UserAdmin):

    list_display = [
        'display_name', 'client_id', 'username', 'email',
        'phone_number', 'role', 'is_verified', 'is_staff'
    ]

    list_filter = ['role', 'is_verified']
    search_fields = ['username', 'email', 'phone_number', 'client_id']
    ordering = ['-created_at']
    readonly_fields = ['client_id', 'created_at']

    fieldsets = UserAdmin.fieldsets + (
        ('TutorJamesConnect', {
            'fields': ('role', 'phone_number', 'client_id', 'is_verified'),
        }),
    )

    add_fieldsets = UserAdmin.add_fieldsets + (
        ('TutorJamesConnect', {
            'fields': ('role', 'phone_number', 'is_verified'),
        }),
    )

    def has_delete_permission(self, request, obj=None):
        if obj and obj.role == 'super_admin':
            return False
        return super().has_delete_permission(request, obj)

    def save_model(self, request, obj, form, change):
        if change:
            original = CustomUser.objects.get(pk=obj.pk)

            if original.role == 'super_admin':
                obj.role = 'super_admin'
                obj.is_active = True
                obj.is_staff = True
                obj.is_superuser = True

        super().save_model(request, obj, form, change)

    def delete_model(self, request, obj):
        if obj.role == 'super_admin':
            raise PermissionError(
                "The super administrator account cannot be deleted."
            )
        super().delete_model(request, obj)

    def delete_queryset(self, request, queryset):
        if queryset.filter(role='super_admin').exists():
            raise PermissionError(
                "The super administrator account cannot be deleted."
            )
        super().delete_queryset(request, queryset)


@admin.register(ProviderProfile)
class ProviderProfileAdmin(admin.ModelAdmin):
    list_display  = ['user', 'specialisation', 'rate_min', 'rate_max', 'is_available']
    search_fields = ['user__username', 'user__email', 'specialisation']
    list_filter   = ['is_available']


@admin.register(OTP)
class OTPAdmin(admin.ModelAdmin):
    list_display  = ['user', 'code', 'created_at', 'is_used']
    list_filter   = ['is_used']
    search_fields = ['user__username', 'user__email']
    readonly_fields = ['created_at']
