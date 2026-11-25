
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction

from whatsapp.models import AdministratorPermission


def is_super_admin(user):
    return (
        user
        and user.is_authenticated
        and user.is_active
        and user.role == 'super_admin'
    )


def has_admin_permission(user, permission):
    if not user or not user.is_authenticated or not user.is_active:
        return False

    if is_super_admin(user):
        return True

    if user.role != 'admin':
        return False

    return AdministratorPermission.objects.filter(
        administrator=user,
        permission=permission
    ).exists()


@transaction.atomic
def grant_permission(super_admin, administrator, permission):
    """Only the super administrator can delegate permissions."""

    if not is_super_admin(super_admin):
        raise PermissionDenied(
            "Only the super administrator can grant permissions."
        )

    if not administrator.is_active or administrator.role != 'admin':
        raise ValidationError(
            "The selected user must be an active administrator."
        )

    valid_permissions = dict(
        AdministratorPermission.PERMISSION_CHOICES
    )

    if permission not in valid_permissions:
        raise ValidationError("Invalid administrator permission.")

    record, created = AdministratorPermission.objects.get_or_create(
        administrator=administrator,
        permission=permission,
        defaults={'granted_by': super_admin}
    )

    return record


@transaction.atomic
def revoke_permission(super_admin, administrator, permission):
    """Only the super administrator can revoke permissions."""

    if not is_super_admin(super_admin):
        raise PermissionDenied(
            "Only the super administrator can revoke permissions."
        )

    deleted, _ = AdministratorPermission.objects.filter(
        administrator=administrator,
        permission=permission
    ).delete()

    return deleted > 0


