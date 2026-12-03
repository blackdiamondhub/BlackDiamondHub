"""Appliances that connector apps read for the hub (docs/appliances-design.md)."""
from django.conf import settings
from django.db import models
from django.db.models import Q

UNKNOWN = "unknown"

OPEN, ACKNOWLEDGED, RESOLVED, SNOOZED = "open", "acknowledged", "resolved", "snoozed"
INCIDENT_STATES = [(s, s) for s in (OPEN, ACKNOWLEDGED, RESOLVED, SNOOZED)]
LIVE_STATES = (OPEN, ACKNOWLEDGED, SNOOZED)

PENDING, DELIVERED, FAILED, CANCELLED = "pending", "delivered", "failed", "cancelled"
DELIVERY_STATES = [(s, s) for s in (PENDING, DELIVERED, FAILED, CANCELLED)]

RECENT_EVENTS = 20


class Appliance(models.Model):
    key = models.SlugField(max_length=64, unique=True, help_text="Stable id the connector reports under.")
    # PROTECT: an appliance only goes through appliances.remove (it's the hub's, not the connector's).
    install = models.ForeignKey("broker.AppInstall", on_delete=models.PROTECT, related_name="appliances")
    type = models.CharField(max_length=48)
    name = models.CharField(max_length=80)
    created = models.DateTimeField(auto_now_add=True)
    verdict = models.CharField(max_length=12, default=UNKNOWN)
    headline = models.CharField(max_length=400, blank=True)
    verdict_at = models.DateTimeField(null=True, blank=True)
    # Newest first, at most RECENT_EVENTS; the full stream goes to history later.
    recent_events = models.JSONField(default=list, blank=True)
    # What the device last said about itself (bdh_sdk IDENTITY_FIELDS) and the staff's edits, which win
    # (a blank edit hides the field). See appliances.identity.
    identity = models.JSONField(default=dict, blank=True)
    identity_staff = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["name", "key"]

    def __str__(self):
        return self.name


class Mapping(models.Model):
    appliance = models.OneToOneField(Appliance, on_delete=models.CASCADE, related_name="mapping")
    version = models.PositiveIntegerField(default=0, help_text="Bumped on every approval.")
    esphome_host = models.CharField(max_length=200, blank=True)
    esphome_port = models.PositiveIntegerField(default=6053)
    esphome_key_secret = models.CharField(max_length=100, blank=True,
                                          help_text="Vault name (owner hub) of the API encryption key; blank = plaintext.")
    ha_instance = models.CharField(max_length=64, blank=True)
    ha_device = models.CharField(max_length=64, blank=True)
    roles = models.JSONField(default=dict, blank=True)  # role -> {"ha_entity", "esphome_object_id"}
    spec = models.JSONField(default=dict, blank=True)  # the connector's MappingSpec when approved
    approved_at = models.DateTimeField(null=True, blank=True)
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                    related_name="+")
    # Kept up to date by the source worker.
    source = models.CharField(max_length=12, blank=True)  # esphome | ha | "" (none)
    alive_at = models.FloatField(null=True, blank=True)  # epoch: the live source was last known current
    source_down_since = models.DateTimeField(null=True, blank=True)  # neither ESPHome nor HA usable
    role_seen = models.JSONField(default=dict, blank=True)  # role -> {"at": epoch, "ok": bool}
    last_error = models.CharField(max_length=300, blank=True)
    device_info = models.JSONField(default=dict, blank=True)  # the ESPHome board's own DeviceInfo

    @property
    def approved(self):
        return self.approved_at is not None and self.version > 0


class CurrentValue(models.Model):
    appliance = models.ForeignKey(Appliance, on_delete=models.CASCADE, related_name="values")
    sensor = models.CharField(max_length=40)
    value = models.JSONField(null=True, blank=True)
    observed_at = models.DateTimeField()
    source = models.CharField(max_length=12)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["appliance", "sensor"], name="appliance_value_once")]
        ordering = ["sensor"]


class ActiveSignal(models.Model):
    appliance = models.ForeignKey(Appliance, on_delete=models.CASCADE, related_name="signals")
    code = models.CharField(max_length=40)
    family = models.CharField(max_length=40)
    severity = models.CharField(max_length=12)
    text = models.CharField(max_length=300, blank=True)
    guest_text = models.CharField(max_length=300, blank=True)
    howto = models.JSONField(null=True, blank=True)
    facts = models.JSONField(default=dict, blank=True)
    explains = models.JSONField(default=list, blank=True)
    since = models.DateTimeField()
    updated = models.DateTimeField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=["appliance", "code"], name="appliance_signal_once")]
        ordering = ["code"]


class Incident(models.Model):
    # Null for a parent grouping several appliances' incidents.
    appliance = models.ForeignKey(Appliance, null=True, blank=True, on_delete=models.CASCADE,
                                  related_name="incidents")
    family = models.CharField(max_length=40)
    severity = models.CharField(max_length=12)
    state = models.CharField(max_length=16, choices=INCIDENT_STATES, default=OPEN)
    headline = models.CharField(max_length=400)
    text = models.TextField(blank=True)
    howto = models.JSONField(null=True, blank=True)
    evidence = models.JSONField(default=list, blank=True)  # timeline, oldest first, bounded
    hidden = models.BooleanField(default=False, help_text="Explained by another incident's root cause.")
    hidden_by = models.CharField(max_length=40, blank=True)
    opened_at = models.DateTimeField()
    acknowledged_at = models.DateTimeField(null=True, blank=True)
    clear_since = models.DateTimeField(null=True, blank=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    parent = models.ForeignKey("self", null=True, blank=True, on_delete=models.SET_NULL, related_name="children")
    source_key = models.CharField(max_length=200, blank=True)  # shared dependencies, for grouping

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=["appliance", "family"], condition=Q(state__in=LIVE_STATES) & Q(appliance__isnull=False),
            name="one_live_incident_per_family")]
        ordering = ["-opened_at"]

    @property
    def live(self):
        return self.state in LIVE_STATES


class Delivery(models.Model):
    incident = models.ForeignKey(Incident, null=True, blank=True, on_delete=models.CASCADE,
                                 related_name="deliveries")
    channel = models.CharField(max_length=16, default="phone")
    seq = models.PositiveIntegerField(default=1)
    # Idempotency: "inc:<id>:<channel>:<seq>" or "summary:<iso week>".
    key = models.CharField(max_length=80, unique=True)
    reason = models.CharField(max_length=16)  # open | worse | reminder | summary
    title = models.CharField(max_length=120)
    message = models.TextField()
    priority = models.CharField(max_length=12, default="default")
    due_at = models.DateTimeField()
    attempts = models.PositiveIntegerField(default=0)
    status = models.CharField(max_length=12, choices=DELIVERY_STATES, default=PENDING)
    delivered_at = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=200, blank=True)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["incident", "channel", "seq"], name="delivery_once")]
        ordering = ["-created"]
