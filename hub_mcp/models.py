"""MCP clients (bearer tokens) and the audit trail of every MCP request."""
from datetime import timedelta

from django.conf import settings
from django.db import models, transaction
from django.utils import timezone

AUDIT_KEEP = 50_000
AUDIT_DAYS = 90
AUDIT_TRIM_EVERY = 500


class McpClient(models.Model):
    """One MCP token. Only ``sha256(secret)`` is stored; rows are never deleted
    (the audit trail points at them), revoking sets ``revoked_at``."""

    public_id = models.CharField(max_length=8, unique=True)
    name = models.CharField(max_length=60)
    secret_hash = models.CharField(max_length=64)
    scopes = models.JSONField(default=list)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT,
                                   related_name="+")
    created = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    last_ip = models.GenericIPAddressField(null=True, blank=True)
    # The Settings form's one-time nonce, so a resubmitted create can't mint a second token.
    create_nonce = models.CharField(max_length=32, null=True, blank=True, unique=True, editable=False)

    class Meta:
        ordering = ["-created"]

    def __str__(self):
        return f"{self.name} ({self.public_id})"

    def __repr__(self):
        return f"<McpClient {self.public_id}>"

    def save(self, *args, **kwargs):
        from .tokens import LEGACY_TOOLS_ADMIN, SCOPES, TOOLS_ADMIN

        if isinstance(self.scopes, list):
            self.scopes = [TOOLS_ADMIN if s == LEGACY_TOOLS_ADMIN else s for s in self.scopes]
        unknown = set(self.scopes or ()) - set(SCOPES)
        if unknown or not isinstance(self.scopes, list):
            raise ValueError(f"unknown MCP scopes: {sorted(unknown)}")
        self.scopes = [s for s in SCOPES if s in self.scopes]
        super().save(*args, **kwargs)

    @property
    def active(self):
        return self.revoked_at is None and self.expires_at > timezone.now()

    @property
    def expiring_soon(self):
        return self.active and self.expires_at - timezone.now() < timedelta(days=14)


class McpAuditEntry(models.Model):
    """One row per MCP request (unauthenticated and network refusals throttled
    per peer). ``args`` are redacted before they are saved."""

    OUTCOMES = ("ok", "error", "denied", "unauthenticated", "refused_network", "rate_limited")

    client = models.ForeignKey(McpClient, null=True, blank=True, on_delete=models.PROTECT, related_name="audit")
    ip = models.GenericIPAddressField(null=True, blank=True)
    method = models.CharField(max_length=40, blank=True)
    tool = models.CharField(max_length=60, blank=True)
    target = models.CharField(max_length=160, blank=True)
    args = models.JSONField(null=True, blank=True)
    outcome = models.CharField(max_length=20)
    detail = models.CharField(max_length=300, blank=True)
    result_bytes = models.PositiveIntegerField(default=0)
    result_summary = models.CharField(max_length=300, blank=True)
    duration_ms = models.PositiveIntegerField(default=0)
    created = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-id"]
        verbose_name_plural = "MCP audit entries"

    def __str__(self):
        return f"{self.method} {self.tool} {self.outcome}"

    @property
    def is_write(self):
        from . import registry

        tool = registry.get(self.tool)
        return bool(tool and not tool.read_only)

    def save(self, *args, **kwargs):
        new = self.pk is None
        super().save(*args, **kwargs)
        if new and self.pk % AUDIT_TRIM_EVERY == 0:
            self.trim()

    @classmethod
    def trim(cls, keep=AUDIT_KEEP, days=AUDIT_DAYS):
        with transaction.atomic():
            cls.objects.filter(created__lt=timezone.now() - timedelta(days=days)).delete()
            cutoff = list(cls.objects.order_by("-id").values_list("id", flat=True)[keep:keep + 1])
            if cutoff:
                cls.objects.filter(id__lte=cutoff[0]).delete()
