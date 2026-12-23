from django import forms
from django.contrib import admin

from .models import AppSetting


def _account_locked(app_id, key):
    """Whether ``app_id``'s ``key`` is one of its installed connector's account settings. Those only change
    through Settings, under the install-row fence that keeps ``cred_rev`` honest (review A2)."""
    from broker.models import AppInstall

    from .account import account_keys

    install = AppInstall.objects.filter(app_id=app_id).first()
    return install is not None and key in account_keys(install)


class AppSettingForm(forms.ModelForm):
    class Meta:
        model = AppSetting
        fields = "__all__"

    def clean(self):
        data = super().clean()
        if _account_locked(data.get("app_id"), data.get("key")):
            raise forms.ValidationError("This is a connector's sign-in setting: change it on its Settings page.")
        return data


@admin.register(AppSetting)
class AppSettingAdmin(admin.ModelAdmin):
    form = AppSettingForm
    list_display = ("app_id", "key", "value", "updated_at", "updated_by")
    list_filter = ("app_id",)
    readonly_fields = ("updated_at", "updated_by")

    def has_change_permission(self, request, obj=None):
        if obj is not None and _account_locked(obj.app_id, obj.key):
            return False  # shown read-only
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        if obj is not None and _account_locked(obj.app_id, obj.key):
            return False
        return super().has_delete_permission(request, obj)

    def delete_queryset(self, request, queryset):
        # Bulk delete: the confirmation already refuses a locked row; never delete one regardless.
        keep = [r.pk for r in queryset if _account_locked(r.app_id, r.key)]
        queryset.exclude(pk__in=keep).delete()
