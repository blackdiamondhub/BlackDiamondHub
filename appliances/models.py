"""Appliances that connector apps read for the hub (docs/appliances-design.md)."""
from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils import timezone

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
    # M5 (appliances.register): the connector app that proposed it and its own id for it (never the key,
    # which is the hub's). Blank for one an admin added by hand.
    source_app = models.CharField(max_length=64, blank=True, default="", db_default="")
    local_id = models.CharField(max_length=128, blank=True, default="", db_default="")
    # When an admin connected it (M5). New rows get it from Python; a row the previous image inserts
    # (which doesn't know the column) gets NULL from the database and is fenced until an admin connects
    # it (fail closed: bindings._tickets).
    approved_at = models.DateTimeField(null=True, blank=True, default=timezone.now)
    # The connector's dynamic allowed sets (appliances.describe), checked against the contract.
    descriptor = models.JSONField(null=True, blank=True)

    objects = ApplianceQuerySet.as_manager()

    class Meta:
        ordering = ["name", "key"]
        constraints = [models.UniqueConstraint(fields=["source_app", "local_id"], condition=~Q(local_id=""),
                                               name="appliance_local_id_once")]

    @classmethod
    def lock_children(cls, using, pks):
        """Auth epoch, binding, mapping, the control rows, incident, then delivery, each in pk order: the
        order an apply and a command take them."""
        for model, field in ((AuthEpoch, "appliance"), (Binding, "appliance"), (Mapping, "appliance"),
                             (ControlApproval, "appliance"),
                             (Command, "appliance"), (CommandAttempt, "command__appliance"),
                             (Intent, "appliance"), (ControlOverride, "appliance"), (Incident, "appliance"),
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
    # Who acknowledged it (M8): a user id, as ``ControlOverride.cleared_by_id``; null for the hub page's
    # rows from before it, and for the previous image's acks (it doesn't know the column).
    acknowledged_by_id = models.IntegerField(null=True, blank=True)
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


# -- control (docs/apps-and-connectors-design.md §5, §14.3; M3) ---------------------------------------------
#
# Rollback rule: these are new tables only, no column is added to an existing table, and none of their
# references to an existing table is a database constraint (``db_constraint=False``, or a plain id
# column), so the previous image still deletes appliances and uninstalls connectors on this schema
# (tests/test_control_rollback_schema.py). What it leaves behind is swept by
# ``appliances.control.pipeline.sweep_orphans`` on the worker tick. The cascades below are Django's,
# taken in ``Appliance.lock_children`` order.

def _no_db(to, **kw):
    return models.ForeignKey(to, db_constraint=False, **kw)


class ControlApproval(LockFirstDelete):
    """An admin allowed the hub to command an appliance through its connector. Valid only while it
    matches the binding's current (binding, mapping version, spec digest): anything that changes them,
    including the previous image, invalidates it (``control.policy.approval_ok``)."""

    objects = LockFirstQuerySet.as_manager()
    appliance = _no_db(Appliance, on_delete=models.CASCADE, related_name="+")
    binding_id = models.BigIntegerField()
    mapping_version = models.PositiveIntegerField()
    spec_digest = models.CharField(max_length=64)
    roles = models.JSONField(default=list, blank=True)  # the command roles allowed, sorted
    approved_by_id = models.IntegerField(null=True, blank=True)
    approved_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoked_by_id = models.IntegerField(null=True, blank=True)
    # M5 H2: which transport it allows (control.common.transport_for). An execute approval has no mapping
    # (mapping_version 0); ``spec_digest`` is the effective contract's authority digest
    # (registry.authority_digest) and ``controls`` the control names it allows. The previous image never
    # reads these: an execute approval with no Mapping reads "renew" there (fails closed).
    transport = models.CharField(max_length=16, default="inhub_esphome", db_default="inhub_esphome")
    controls = models.JSONField(default=list, blank=True, db_default=[])

    class Meta:
        constraints = [models.UniqueConstraint(fields=["appliance"], condition=Q(revoked_at__isnull=True),
                                               name="one_live_control_approval")]


class AuthEpoch(LockFirstDelete):
    """S15 ``auth_epoch``: bumped in the same transaction as anything that could narrow who may command
    the appliance. Shared with M5 (its ``appliances.preflight``); one row per appliance, created on
    first use."""

    # Shaped as M5's plan has it (S15; M5's appliances.preflight reads it too). This PR makes it: 0009 seeds a
    # row for each appliance there was, epoch.ensure() makes one with each new appliance and at approval.
    # A missing row reads as authority_changed. No database FK (rollback rule, M5 plan §5): the previous
    # image deletes appliances without knowing this table.
    objects = LockFirstQuerySet.as_manager()
    appliance = models.OneToOneField(Appliance, on_delete=models.CASCADE, primary_key=True, related_name="+",
                                     db_constraint=False)
    auth_epoch = models.BigIntegerField(default=0)
    updated = models.DateTimeField(auto_now=True)


class Command(LockFirstDelete):
    """One command (S2). ``refused`` promises nothing was sent; ``failed`` means something was or may
    have been. Its state is final once ``settled_at`` is set and is never rewritten."""

    objects = LockFirstQuerySet.as_manager()
    command_id = models.UUIDField(primary_key=True)
    correlation_id = models.UUIDField()
    appliance = _no_db(Appliance, on_delete=models.CASCADE, related_name="+")
    binding_id = models.BigIntegerField(null=True, blank=True)
    install_id = models.IntegerField(null=True, blank=True)  # the submitting install (None: the hub UI)
    app_id = models.CharField(max_length=64, blank=True)
    mapping_version = models.PositiveIntegerField(default=0)
    contract = models.CharField(max_length=80)
    control = models.CharField(max_length=40)
    value = models.JSONField(null=True)
    kind = models.CharField(max_length=8)  # state | action
    principal_class = models.CharField(max_length=8)  # guest | admin | hub
    via = models.CharField(max_length=8)  # screen | voice | tool | page | hub
    user_id = models.IntegerField(null=True, blank=True)
    label = models.CharField(max_length=80, blank=True)  # who, in plain words ("Stefan", "Guest")
    origin = models.CharField(max_length=8)  # ui | broker | hub
    confirmation_id = models.UUIDField(null=True, blank=True, unique=True)  # S14
    binding_gen = models.BigIntegerField()  # S15.2: captured once at accept, never refreshed
    auth_epoch = models.BigIntegerField()
    ticket_hash = models.CharField(max_length=64, blank=True)
    forced = models.BooleanField(default=False)
    transport = models.CharField(max_length=16, blank=True)  # inhub_esphome | execute
    state = models.CharField(max_length=12)
    reason = models.CharField(max_length=32, blank=True)
    value_observed = models.JSONField(null=True, blank=True)
    observed_at = models.DateTimeField(null=True, blank=True)
    issued_at = models.DateTimeField()
    send_by = models.DateTimeField()
    observe_by = models.DateTimeField(null=True, blank=True)
    dispatched_at = models.DateTimeField(null=True, blank=True)
    settled_at = models.DateTimeField(null=True, blank=True)
    # The one write permit (S4): set once by compare-and-set from NULL, never cleared.
    permit_attempt = models.UUIDField(null=True, blank=True)
    permitted_at = models.DateTimeField(null=True, blank=True)
    # An app's command (M3 PR2): the token generation it was submitted with (its result is pushed only to
    # that generation), the app's name at accept (the "Who" column keeps it after a rename or uninstall),
    # and the principal behind its ticket: re-validated in the final check until ``principal_until``,
    # the session key kept encrypted (appliances.control.principals) and cleared once the command ends.
    install_gen = models.PositiveIntegerField(null=True, blank=True)
    app_name = models.CharField(max_length=80, blank=True, default="", db_default="")
    principal_until = models.DateTimeField(null=True, blank=True)
    principal_ref = models.TextField(blank=True, default="", db_default="")
    # M5 H2: the effective contract's authority digest at accept (execute: re-checked at the permit), and
    # why the hub refused it when the reason alone doesn't say (``paused``: quiesced; results render it).
    authority = models.CharField(max_length=64, blank=True, default="", db_default="")
    cause = models.CharField(max_length=16, blank=True, default="", db_default="")
    # M5 H2 §13.5: how it settles, frozen at accept from the same effective contract the authority check
    # used (A value match, B attempt-bound only, C no sensor), and the observe rule (sensor, equals|changes,
    # within, tolerance). Settlement, recovery and results read these, never the live contract.
    settle_class = models.CharField(max_length=1, blank=True, default="", db_default="")
    observe_rule = models.JSONField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=["appliance", "control", "issued_at"], name="command_control_issued"),
                   models.Index(fields=["state", "observe_by"], name="command_state_observe"),
                   models.Index(fields=["install_id", "appliance", "state"], name="command_install_open")]

    @classmethod
    def lock_children(cls, using, pks):
        """Its attempts, then the intents that point at it (SET_NULL), in pk order."""
        for model, field in ((CommandAttempt, "command"), (Intent, "command")):
            list(model._base_manager.using(using).select_for_update(of=("self",))
                 .filter(**{f"{field}__in": pks}).order_by("pk").values_list("pk", flat=True))


class CommandAttempt(LockFirstDelete):
    """One try at sending a command: the physical-send ledger. The caps count it, the startup sweep
    reads it, and nothing ever re-sends an old row."""

    objects = LockFirstQuerySet.as_manager()
    attempt_id = models.UUIDField(primary_key=True)
    command = models.ForeignKey(Command, on_delete=models.CASCADE, related_name="attempts")
    n = models.PositiveSmallIntegerField()
    binding_id = models.BigIntegerField()
    mapping_version = models.PositiveIntegerField()
    image = models.CharField(max_length=300, blank=True)
    served = models.JSONField(default=list, blank=True)
    transport = models.CharField(max_length=16)
    role = models.CharField(max_length=40, blank=True)  # the mapping role the translation writes to
    outcome = models.CharField(max_length=10)  # claimed | sending | sent | not_sent | uncertain
    reason = models.CharField(max_length=32, blank=True)
    claimed_at = models.DateTimeField()
    send_by = models.DateTimeField()
    preflight_at = models.DateTimeField(null=True, blank=True)
    link_session = models.BigIntegerField(null=True, blank=True)
    seq_at_send = models.BigIntegerField(null=True, blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    host = models.CharField(max_length=80, blank=True)
    # M5 H2: the process boot that handed it off (pipeline.BOOT): start-up recovery takes only an
    # earlier boot's ``sending`` attempts, never one a live dispatcher is waiting on.
    boot = models.CharField(max_length=32, blank=True, default="", db_default="")
    # M5 H2 §13.4: the execute-result level the connector's generation declared at this attempt's preflight
    # (``execute_results: 2``: it may answer ``confirmed``). 1 for every 0.66 connector.
    results_level = models.PositiveSmallIntegerField(default=1, db_default=1)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["command", "n"], name="attempt_n_once"),
                       # The in-hub transport claims a command once, ever (pipeline.dispatch).
                       models.UniqueConstraint(fields=["command"], condition=Q(transport="inhub_esphome"),
                                               name="attempt_inhub_once"),
                       # M5 H2: so does execute, and no attempt of either transport follows an execute one.
                       models.UniqueConstraint(fields=["command"], condition=Q(transport="execute"),
                                               name="attempt_execute_once"),
                       models.CheckConstraint(condition=~Q(transport="execute") | Q(n=1),
                                              name="attempt_execute_first")]
        indexes = [models.Index(fields=["outcome", "sent_at"], name="attempt_outcome_sent")]


class CommandRequest(models.Model):
    """A caller's request id (S2, §5.7): the same (scope, request_id) gives the same command for 24 h."""

    scope = models.CharField(max_length=24)  # app:<install pk> | ui:<user pk>
    request_id = models.CharField(max_length=64)
    payload_digest = models.CharField(max_length=64)
    # M8 (plan §2.3.1): SHA-256 of the caller (uid, class, vid); "" for a row from before it, which is never
    # replayed (its caller can't be proven). A DB default, so the previous image's INSERT still succeeds.
    caller = models.CharField(max_length=64, blank=True, default="", db_default="")
    command = models.ForeignKey(Command, on_delete=models.CASCADE, related_name="+")
    expires = models.DateTimeField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=["scope", "request_id"], name="request_id_once")]


class Intent(LockFirstDelete):
    """What someone asked a ``kind: state`` control to be, for 24 h (§5.8). Active: the newest
    unended one whose window is open."""

    objects = LockFirstQuerySet.as_manager()
    appliance = _no_db(Appliance, on_delete=models.CASCADE, related_name="+")
    control = models.CharField(max_length=40)
    value = models.JSONField(null=True)
    source = models.CharField(max_length=8)  # admin | guest | hub
    label = models.CharField(max_length=80, blank=True)
    start = models.DateTimeField()
    until = models.DateTimeField()
    command = models.ForeignKey(Command, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    ended_at = models.DateTimeField(null=True, blank=True)
    ended_how = models.CharField(max_length=16, blank=True)

    class Meta:
        indexes = [models.Index(fields=["appliance", "control", "until"], name="intent_control_until")]


class ControlOverride(LockFirstDelete):
    """Changed at the appliance against an active intent (§5.8, §7.5): the banner until someone picks
    Set back or Keep, or an admin command clears it."""

    SET_BACK, KEEP, ADMIN_COMMAND = "set_back", "keep", "admin_command"

    objects = LockFirstQuerySet.as_manager()
    appliance = _no_db(Appliance, on_delete=models.CASCADE, related_name="+")
    control = models.CharField(max_length=40)
    value_reported = models.JSONField(null=True)
    value_intended = models.JSONField(null=True)
    since = models.DateTimeField()
    cleared_at = models.DateTimeField(null=True, blank=True)
    cleared_by_id = models.IntegerField(null=True, blank=True)
    cleared_how = models.CharField(max_length=16, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["appliance", "control"], condition=Q(cleared_at__isnull=True),
                                               name="one_live_override")]

# -- M8: the Appliances app's view (plan §2.2–§2.4) -----------------------------------------------------

class ViewRev(models.Model):
    """One row (pk 1): the revision of everything an app's ``appliances.view`` shows. Every writer bumps it
    in its own transaction (the ``appliances_feed`` triggers, at commit: ``appliances.feed``), so a view read in one snapshot includes every
    change up to its ``rev``."""

    rev = models.BigIntegerField(default=0, db_default=0)


class PendingChange(models.Model):
    """The keys install ``install`` hasn't been told about yet (``_appliances/changed``, plan §2.4): written
    with the change, sent and cleared by the broker worker after commit. ``all_keys``: send ``"*"``.

    Locked only after ``ViewRev`` (the commit-time fold), or alone (the flusher's clear): an uninstall never
    deletes it (no cascade); the fold that the uninstall's own commit runs drops the rows of gone installs.
    One lock order, so a report and an uninstall can't deadlock (r1 M2)."""

    install = models.OneToOneField("broker.AppInstall", on_delete=models.DO_NOTHING, db_constraint=False,
                                   related_name="+")
    keys = models.JSONField(default=list)
    all_keys = models.BooleanField(default=False)
    # Appliance keys ("" the hub's own) whose change a tile's status line depends on (f2, plan §2.10): the
    # flusher invalidates the install's status for the roles that can see them. Merged like ``keys``.
    status_keys = models.JSONField(default=list, db_default=[])
    rev = models.BigIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)


class FeedTouch(models.Model):
    """What one open transaction changed in what ``appliances.view`` shows (plan §2.4): written by the
    tables' own triggers (``appliances.feed``), folded into ``ViewRev`` and ``PendingChange`` and deleted
    at that transaction's commit. Empty between transactions. ``key``: an appliance, ``""`` the hub's own
    incidents, ``"*"`` anything that can change which appliances someone sees."""

    tx = models.BigIntegerField()
    key = models.CharField(max_length=64)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["tx", "key"], name="feed_touch_once")]


class ActionReceipt(models.Model):
    """An admin action's request id (plan §2.3.1): the same (scope, request_id) from the same caller with
    the same op and args gets the same answer for 24 h; anyone else gets ``request_id_reused``."""

    scope = models.CharField(max_length=24)  # inst:<install pk>
    request_id = models.CharField(max_length=64)
    op = models.CharField(max_length=40)
    payload_digest = models.CharField(max_length=64)
    caller = models.CharField(max_length=64)
    key = models.CharField(max_length=64, blank=True)  # the appliance, for the authority recheck
    state = models.CharField(max_length=24)
    result = models.JSONField(default=dict)
    created = models.DateTimeField()
    expires = models.DateTimeField(db_index=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["scope", "request_id"], name="action_request_once")]

# -- M5: the contract registry and proposals (appliances.registry, appliances.connector_ops) ---------------
# New tables only, with no database FK to a table the previous image knows (rollback rule, plan §5).

class ApplianceContract(models.Model):
    """An extension contract (``petkit.feeder/1``) as the admitted image declared it: one row per id, the
    schema in use. Base types aren't stored (they are the hub's SDK's)."""

    id = models.CharField(max_length=48, primary_key=True)
    minor = models.PositiveIntegerField(default=0)
    extends = models.CharField(max_length=48)
    owner_app_id = models.CharField(max_length=64)
    schema = models.JSONField()
    digest = models.CharField(max_length=64)
    sensitivity = models.CharField(max_length=12, default="normal")
    first_seen = models.DateTimeField()
    updated = models.DateTimeField()


class ContractApproval(models.Model):
    """An extension schema approved for one verified image (plan §12.6): admission admits an image only
    when each (image digest, schema digest) it declares has a row. Never deleted (a rollback to a build
    approved before is admitted at once). ``approved_by_id`` None: approved automatically (nothing in it
    widens anyone's authority)."""

    app_id = models.CharField(max_length=64)
    image_digest = models.CharField(max_length=300)
    schema_digest = models.CharField(max_length=64)
    contract_id = models.CharField(max_length=48)
    schema = models.JSONField(default=dict)
    approved_by_id = models.IntegerField(null=True, blank=True)
    approved_at = models.DateTimeField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=["image_digest", "schema_digest"],
                                               name="contract_approval_once")]
        indexes = [models.Index(fields=["contract_id", "schema_digest"], name="contract_approval_schema")]


class ApplianceProposal(models.Model):
    """An appliance a connector found (``appliances.register``), waiting for an admin to Connect or Ignore
    it in Settings → Connectors. Not an appliance yet: no readings, incidents or commands. ``appliance_id``
    names an existing appliance of the same (app, local id) that Connect binds again."""

    app_id = models.CharField(max_length=64)
    install_id = models.IntegerField()  # the install that proposed it (no DB FK: rollback rule)
    publisher = models.CharField(max_length=100, blank=True)
    local_id = models.CharField(max_length=128)
    type = models.CharField(max_length=48)  # the base type
    contract = models.CharField(max_length=48)  # the extension id, or the base type
    name = models.CharField(max_length=80)
    identity = models.JSONField(default=dict, blank=True)
    appliance_id = models.BigIntegerField(null=True, blank=True)
    created = models.DateTimeField()
    updated = models.DateTimeField()

    class Meta:
        ordering = ["app_id", "name", "local_id"]
        constraints = [models.UniqueConstraint(fields=["app_id", "local_id"], name="proposal_once")]
        indexes = [models.Index(fields=["install_id"], name="proposal_install")]


class IgnoredProposal(models.Model):
    """An admin's Ignore: the app's (local id) is never proposed again. Kept across a reinstall. ``name``:
    what it was called, for the Ignored list once its proposal is gone (an uninstall)."""

    app_id = models.CharField(max_length=64)
    local_id = models.CharField(max_length=128)
    name = models.CharField(max_length=80, blank=True, default="")
    ignored_at = models.DateTimeField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=["app_id", "local_id"], name="ignored_proposal_once")]


# -- M5 H2: the execute path (appliances.control.execute_path, .quiesce, .confirm) -------------------------
# New tables only, no database FK (rollback rule): the previous image ignores them.

class AttemptEvidence(models.Model):
    """A connector's report bound to one execute attempt (S16.3): stored in the transaction that applies
    the report, under the appliance's lock, after the binding and token re-check. Kept whatever the
    command's state; only reconciliation of an open command reads it."""

    attempt_id = models.UUIDField()
    command_id = models.UUIDField()
    install_id = models.IntegerField()
    binding_gen = models.BigIntegerField()
    observed_at = models.DateTimeField()
    values = models.JSONField(default=dict)
    received_at = models.DateTimeField()
    # §13.3: the reporting build (image digest) and where it came from: ``attempt`` (a report naming the
    # attempt, classes A and B) or ``reading`` (an ordinary report of the frozen sensor, class A only).
    build = models.CharField(max_length=300, blank=True, default="")
    source = models.CharField(max_length=8, default="attempt")

    ATTEMPT, READING = "attempt", "reading"

    class Meta:
        constraints = [models.UniqueConstraint(fields=["attempt_id", "observed_at", "source"],
                                               name="evidence_once")]
        indexes = [models.Index(fields=["command_id"], name="evidence_command")]


class SettleNote(models.Model):
    """§13.5(b): what an auto-admitted connector build changed in how its controls' results are settled,
    shown once under that connector in Settings → Connectors. One per install; the next build replaces it.
    ``changes``: ``[{"control", "label", "kind": "to_app"|"to_hub"|"rule"}]``."""

    install_id = models.IntegerField(unique=True)
    image = models.CharField(max_length=300, blank=True, default="")
    version = models.CharField(max_length=40, blank=True, default="")
    changes = models.JSONField(default=list)
    created = models.DateTimeField()
    dismissed_at = models.DateTimeField(null=True, blank=True)


class ControlPause(models.Model):
    """``manage.py appliances_quiesce``: one row (pk 1) while connector control is paused. Survives a hub
    start and an image change; only ``appliances_quiesce --off`` deletes it."""

    id = models.PositiveSmallIntegerField(primary_key=True, default=1)
    paused_at = models.DateTimeField()
    by = models.CharField(max_length=80, blank=True)


class ConsumerReasons(models.Model):
    """The reason set an install's token generation said it understands (``reasons: 2`` on a consumer
    op): what an asynchronous result push for that generation may carry (results.wire_reason)."""

    install_id = models.IntegerField()
    generation = models.PositiveIntegerField()
    level = models.PositiveSmallIntegerField(default=1)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["install_id", "generation"], name="consumer_reasons_once")]


class Confirmation(models.Model):
    """S14: a person confirmed one command on the hub's own sheet. Prepared from an app frame, redeemed
    once within :data:`~appliances.control.confirm.TTL` by the same session for the same value."""

    PENDING, USED, CANCELLED = "pending", "used", "cancelled"

    id = models.UUIDField(primary_key=True)
    session_hash = models.CharField(max_length=64)
    user_id = models.IntegerField(null=True, blank=True)
    principal_class = models.CharField(max_length=8)
    principal_ref = models.TextField(blank=True, default="")
    install_id = models.IntegerField()
    install_gen = models.PositiveIntegerField(null=True, blank=True)
    binding_gen = models.BigIntegerField()
    auth_epoch = models.BigIntegerField()
    appliance_key = models.CharField(max_length=64)
    control = models.CharField(max_length=40)
    value = models.JSONField(null=True)
    value_digest = models.CharField(max_length=64)
    request_id = models.CharField(max_length=64)
    state = models.CharField(max_length=10, default=PENDING)
    expires = models.DateTimeField()
    created = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)
    command_id = models.UUIDField(null=True, blank=True)
    #: The authority digest of the contract the sheet, the value and the epoch were read from (one snapshot,
    #: under the appliance's lock). The redeem requires the effective contract to still have it.
    authority = models.CharField(max_length=64, blank=True, default="")
