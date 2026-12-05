from django.contrib import admin

from .models import AppInstall, AuditEntry


@admin.register(AppInstall)
class AppInstallAdmin(admin.ModelAdmin):
    list_display = ("app_id", "version", "port", "upstream", "enabled", "manifest_fetched_at")
    list_filter = ("enabled",)
    readonly_fields = ("manifest", "manifest_fetched_at", "manifest_image", "generation", "install_attempt",
                       "guest_opt_in_attempt", "created", "updated")

    def save_model(self, request, obj, form, change):
        if not change:
            return super().save_model(request, obj, form, change)
        # Only what the admin changed: the manifest, its image and the token
        # generation belong to the hub's own writers (#505).
        fields = [name for name in form.changed_data if name not in self.readonly_fields]
        obj.save(update_fields=[*fields, "updated"])


@admin.register(AuditEntry)
class AuditEntryAdmin(admin.ModelAdmin):
    list_display = ("created", "app_id", "op", "allowed", "detail")
    list_filter = ("allowed", "app_id", "op")
    readonly_fields = ("created", "app_id", "op", "allowed", "detail")
