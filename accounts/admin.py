from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as DjangoUserAdmin
from django.http import HttpRequest, HttpResponseNotFound
from django.urls import path

from .models import User


@admin.register(User)
class UserAdmin(DjangoUserAdmin):
    fieldsets = DjangoUserAdmin.fieldsets + (
        (
            "Request Hub",
            {
                "fields": (
                    "role",
                    "phone_number",
                    "profile_photo",
                    "profile_completed",
                )
            },
        ),
    )
    list_display = ("username", "email", "role", "is_active", "profile_completed")
    list_filter = ("role", "is_active")


class QuarantinedUserAdmin(UserAdmin):
    """Isolated admin site only. Never bind the image field to the account form."""

    fieldsets = DjangoUserAdmin.fieldsets + (
        ("Request Hub", {"fields": ("role", "phone_number", "profile_completed")}),
    )

    def get_urls(self):
        return [
            path('<int:target_id>/photo/', self.admin_site.admin_view(self.photo_view), name='accounts_user_photo'),
            *super().get_urls(),
        ]

    def photo_view(self, request, target_id):
        from .profile_quarantine import profile_photo_request

        target = self.get_object(request, str(target_id))
        if target is None or not self.has_change_permission(request, target):
            return HttpResponseNotFound()
        return profile_photo_request(request, target=target, photo_admin=self)

    def can_change_photo(self, actor, target):
        # The current Django admin policy depends on the user and object, not a stored browser session.
        request = HttpRequest()
        request.user = actor
        request.method = 'PUT'
        return (self.admin_site.has_permission(request) and self.has_change_permission(request, target)
                and self.get_queryset(request).filter(pk=target.pk).exists())

    def save_model(self, request, obj, form, change):
        if change:
            fields = [field.name for field in obj._meta.concrete_fields
                      if field.name in form.fields and not field.primary_key and field.name != 'profile_photo']
            obj.save(update_fields=fields)
        else:
            super().save_model(request, obj, form, change)
