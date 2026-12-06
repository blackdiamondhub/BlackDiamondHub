"""The connection (egress) report: what each app's internet connections were.

Rows arrive from the hub's gateway (``gateway.egress_report``, see
``egress.ingest``) as hourly rollups and are kept per hub-local day for 90
days. Names and addresses live only in these tables and the admin card;
they never go to logs, the audit log or a phone push.
"""
from django.db import models

# What the gateway reports.
KINDS = ("connect", "http", "proxy")
OK = "ok"
THROTTLED = "throttled"
OUTCOMES = (OK, "refused_none", "blocked_port", "unresolved", "private_addr", "connect_failed", "bad_request",
            THROTTLED)

# EgressDomain.status
CATALOG, REVIEWED, NEW, UNSEEDED = "catalog", "reviewed", "new", "unseeded"
STATUSES = (CATALOG, REVIEWED, NEW, UNSEEDED)

# EgressNotice.kind
NEW_DOMAIN, MISMATCH, DNS_LEAK, LOCAL_NAME = "new_domain", "mismatch", "dns_leak", "local_name"

# EgressPushBatch.state
GATHERING, SENDING, SENT, FAILED, AMBIGUOUS = "gathering", "sending", "sent", "failed", "ambiguous"

# GatewayGap.kind
GAP_LOST, GAP_RESTART, GAP_OVERFLOW = "lost", "restart", "overflow"


class GatewayReport(models.Model):
    """One chunk the gateway delivered: the dedupe ledger and the freshness
    clock (heartbeats included). Kept 7 days."""

    boot = models.CharField(max_length=32)
    seq = models.BigIntegerField()
    sealed_at = models.DateTimeField()
    received = models.DateTimeField(db_index=True)
    rev = models.CharField(max_length=64, blank=True)
    rows = models.IntegerField(default=0)
    conns = models.BigIntegerField(default=0)
    overflow = models.BigIntegerField(default=0)
    spill = models.JSONField(default=dict)
    lost = models.JSONField(default=list)
    stats = models.JSONField(default=dict)
    paused = models.BooleanField(default=False)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["boot", "seq"], name="egress_report_boot_seq")]


class GatewayGap(models.Model):
    """A stretch the report can't vouch for (counts only, no names)."""

    kind = models.CharField(max_length=16)
    start = models.DateTimeField(db_index=True)
    end = models.DateTimeField()
    app_id = models.CharField(max_length=64, blank=True)  # "" = the whole hub
    conns = models.BigIntegerField(default=0)
    created = models.DateTimeField(auto_now_add=True)


class EgressHost(models.Model):
    """One (app build, day, kind, host, name sent, port, outcome): the 90-day store."""

    app_id = models.CharField(max_length=64)
    install = models.CharField(max_length=16, blank=True)
    version = models.CharField(max_length=64, blank=True)
    digest = models.CharField(max_length=71, blank=True)
    day = models.DateField()
    kind = models.CharField(max_length=8)
    host = models.CharField(max_length=253)
    sni = models.CharField(max_length=253, blank=True)
    port = models.IntegerField()
    outcome = models.CharField(max_length=16)
    domain = models.CharField(max_length=253)
    addrs = models.JSONField(default=list)
    conns = models.BigIntegerField(default=0)
    up = models.BigIntegerField(default=0)
    down = models.BigIntegerField(default=0)
    first_seen = models.DateTimeField()
    last_seen = models.DateTimeField()
    mismatch = models.BooleanField(default=False)
    ech = models.BooleanField(default=False)

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=["app_id", "install", "version", "digest", "day", "kind", "host", "sni", "port", "outcome"],
            name="egress_host_key")]
        indexes = [models.Index(fields=["app_id", "day"], name="egress_host_app_day"),
                   models.Index(fields=["app_id", "domain"], name="egress_host_app_domain"),
                   models.Index(fields=["day"], name="egress_host_day")]


class EgressCount(models.Model):
    """Per-day key counters behind the cardinality caps (``app:<id>``, ``hub``;
    ``domains:<id>`` uses day 1970-01-01)."""

    scope = models.CharField(max_length=80)
    day = models.DateField()
    keys = models.IntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["scope", "day"], name="egress_count_scope_day")]


class EgressDomain(models.Model):
    """What the hub knows about one domain an app talks to. Survives uninstall."""

    app_id = models.CharField(max_length=64)
    domain = models.CharField(max_length=253)
    status = models.CharField(max_length=16)
    from_seed = models.BooleanField(default=False)
    first_seen = models.DateTimeField()
    last_seen = models.DateTimeField()
    reviewed_by = models.CharField(max_length=150, blank=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["app_id", "domain"], name="egress_domain_key")]


class EgressMismatchClear(models.Model):
    """A (host asked for, name connected) pair an admin said looks fine: it never notifies again."""

    app_id = models.CharField(max_length=64)
    host = models.CharField(max_length=253)
    sni = models.CharField(max_length=253, blank=True)
    cleared_by = models.CharField(max_length=150, blank=True)
    cleared_at = models.DateTimeField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=["app_id", "host", "sni"], name="egress_clear_key")]


class EgressPushBatch(models.Model):
    """The hub's one connection push a day. ``send_date`` is set at claim and
    unique, so at most one is ever sent per hub-local date."""

    opened_at = models.DateTimeField()
    due_at = models.DateTimeField()
    state = models.CharField(max_length=12, default=GATHERING)
    send_date = models.DateField(null=True, blank=True, unique=True)
    claimed_at = models.DateTimeField(null=True, blank=True)
    claimed_by = models.CharField(max_length=64, blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    attempts = models.IntegerField(default=0)
    detail = models.CharField(max_length=64, blank=True)

    class Meta:
        # One batch gathers at a time, whichever worker raises the notice.
        constraints = [models.UniqueConstraint(fields=["state"], condition=models.Q(state=GATHERING),
                                               name="egress_push_one_gathering")]


class EgressNotice(models.Model):
    """Something on an app's card that wants a look (the push carries counts only)."""

    app_id = models.CharField(max_length=64, db_index=True)
    kind = models.CharField(max_length=12)
    domain = models.CharField(max_length=253, blank=True)
    host = models.CharField(max_length=253, blank=True)
    sni = models.CharField(max_length=253, blank=True)
    count = models.IntegerField(default=1)
    pushable = models.BooleanField(default=True)
    created = models.DateTimeField(db_index=True)
    acked_by = models.CharField(max_length=150, blank=True)
    acked_at = models.DateTimeField(null=True, blank=True)
    batch = models.ForeignKey(EgressPushBatch, null=True, blank=True, on_delete=models.SET_NULL,
                              related_name="notices")


class EgressState(models.Model):
    """One row (pk=1): the hub-wide switches and cached checks."""

    reporting = models.BooleanField(default=True)
    reporting_changed = models.DateTimeField(null=True, blank=True)
    reporting_by = models.CharField(max_length=150, blank=True)
    dns_state = models.CharField(max_length=12, default="unknown")
    dns_checked = models.DateTimeField(null=True, blank=True)
    baseline = models.JSONField(default=dict)
    baseline_fetched = models.DateTimeField(null=True, blank=True)

    @classmethod
    def get(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    @classmethod
    def locked(cls):
        """The row, locked for this transaction (ingest and the on/off switch
        both take it, so a switch never lands half-way through a chunk)."""
        cls.get()
        return cls.objects.select_for_update().get(pk=1)


class EgressPurge(models.Model):
    """An uninstall with "delete data": the app's report goes, and rows from
    before ``purged_at`` that arrive later (still in the gateway's buffer, or
    resent) are dropped. ``done`` once the delete has gone through; the waker
    retries it until then. Kept 90 days."""

    app_id = models.CharField(max_length=64, unique=True)
    purged_at = models.DateTimeField()
    done = models.BooleanField(default=False)
    attempts = models.IntegerField(default=0)


class EgressAction(models.Model):
    """One Looks fine, so its Undo reverses exactly that and only once.
    ``undo`` holds what it changed (ids and the values before); names stay
    in the report tables. Kept a day."""

    nonce = models.CharField(max_length=32, unique=True)
    app_id = models.CharField(max_length=64)
    created = models.DateTimeField(db_index=True)
    by = models.CharField(max_length=150, blank=True)
    undo = models.JSONField(default=dict)
    undone = models.DateTimeField(null=True, blank=True)
