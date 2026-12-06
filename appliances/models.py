"""Appliances that connector apps read for the hub (docs/appliances-design.md)."""
from django.conf import settings
from django.db import models
from django.db.models import Q

from broker.models import LockFirstDelete, LockFirstQuerySet

UNKNOWN = "unknown"

OPEN, ACKNOWLEDGED, RESOLVED, SNOOZED = "open", "acknowledged", "resolved", "snoozed"
INCIDENT_STATES = [(s, s) for s in (OPEN, ACKNOWLEDGED, RESOLVED, SNOOZED)]
LIVE_STATES = (OPEN, ACKNOWLEDGED, SNOOZED)

PENDING, DELIVERED, FAILED, CANCELLED = "pending", "delivered", "failed", "cancelled"
# Claimed by one outbox pass and being sent now (outbox.run_due); recovered to pending when its claim expires.
SENDING = "sending"
DELIVERY_STATES = [(s, s) for s in (PENDING, SENDING, DELIVERED, FAILED, CANCELLED)]

RECENT_EVENTS = 20


class ApplianceQuerySet(LockFirstQuerySet):
    def bound(self):
        from .bindings import ACTIVE

        return self.filter(ACTIVE)

    def unbound(self):
        from .bindings import ACTIVE

        return self.filter(~ACTIVE)


class Appliance(LockFirstDelete):
    key = models.SlugField(max_length=64, unique=True, help_text="Stable id the connector reports under.")
    # The connector that serves it is its active Binding (appliances.bindings). This column is a shadow of
    # that, kept for one stable release so the previous image still runs on this schema; only
    # appliances.bindings reads or writes it (appliances/tests/test_bindings_guard.py). PROTECT: an
    # appliance only goes through appliances.remove.
    legacy_install = models.ForeignKey("broker.AppInstall", on_delete=models.PROTECT, null=True, blank=True,
                                       db_column="install_id", related_name="+")
    # Set while a removal is pending or retrying (appliances.remove): silent and fenced meanwhile.
    remove_requested_at = models.DateTimeField(null=True, blank=True)
    # Set once the removal may delete history: at once for "Delete appliance"; for an uninstall's
    # "Remove them", only after the supervisor confirmed the app is gone (appliances.remove).
    remove_confirmed_at = models.DateTimeField(null=True, blank=True)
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

    objects = ApplianceQuerySet.as_manager()

    class Meta:
        ordering = ["name", "key"]

    @classmethod
    def lock_children(cls, using, pks):
        """Binding, mapping, incident, then delivery, each in pk order: the order an apply takes them."""
        for model, field in ((Binding, "appliance"), (Mapping, "appliance"), (Incident, "appliance"),
                             (Delivery, "incident__appliance")):
            list(model._base_manager.using(using).select_for_update(of=("self",))
                 .filter(**{f"{field}__in": pks}).order_by("pk").values_list("pk", flat=True))

    def __str__(self):
        return self.name


class Binding(LockFirstDelete):
    """Which connector install served an appliance, over which interval. At most one is active (``until``
    is null). History series don't carry it: a binding is a time interval on the appliance."""

    objects = LockFirstQuerySet.as_manager()

    UNINSTALL, REBIND, REMOVED, PUBLISHER_CHANGED = "uninstall", "rebind", "removed", "publisher_changed"
    BACKFILL, ADDED, REINSTALL, ADMIN = "backfill", "added", "reinstall", "admin"

    appliance = models.ForeignKey(Appliance, on_delete=models.CASCADE, related_name="bindings")
    install = models.ForeignKey("broker.AppInstall", on_delete=models.SET_NULL, null=True, blank=True,
                                related_name="bindings")
    app_id = models.CharField(max_length=64)  # kept after the install row is gone
    publisher = models.CharField(max_length=100, blank=True)  # "" = unknown
    image = models.CharField(max_length=300, blank=True)
    contract = models.CharField(max_length=48)
    sources = models.JSONField(default=dict, blank=True)
    spec_digest = models.CharField(max_length=64, blank=True)
    since = models.DateTimeField()
    until = models.DateTimeField(null=True, blank=True)
    ended = models.CharField(max_length=24, blank=True)
    approval = models.CharField(max_length=16)
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                    related_name="+")

    class Meta:
        ordering = ["-since", "-pk"]
        constraints = [
            models.UniqueConstraint(fields=["appliance"], condition=Q(until__isnull=True), name="one_active_binding"),
            models.CheckConstraint(condition=Q(until__isnull=True) | Q(until__gte=models.F("since")),
                                   name="binding_interval"),
            models.CheckConstraint(condition=Q(until__isnull=False) | Q(install__isnull=False),
                                   name="active_binding_has_install"),
        ]
        indexes = [models.Index(fields=["app_id", "until"], name="binding_app_until")]

    @property
    def active(self):
        return self.until is None


class Mapping(LockFirstDelete):
    objects = LockFirstQuerySet.as_manager()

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


class Incident(LockFirstDelete):
    objects = LockFirstQuerySet.as_manager()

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


class Delivery(LockFirstDelete):
    objects = LockFirstQuerySet.as_manager()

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
    claim_id = models.UUIDField(null=True, blank=True)
    claim_until = models.DateTimeField(null=True, blank=True)
    # Set when a claimed send is handed to the sender: before that the claim is only a reservation,
    # which recovery returns to pending without counting an attempt.
    handed_at = models.DateTimeField(null=True, blank=True)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["incident", "channel", "seq"], name="delivery_once")]
        ordering = ["-created"]
