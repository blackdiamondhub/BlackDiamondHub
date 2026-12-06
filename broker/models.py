"""Apps that run in their own container, and what the broker let them do."""
import uuid

from django.db import models, transaction

from . import conf

AUDIT_KEEP = 2000
AUDIT_TRIM_EVERY = 100

# Ids the hub itself owns data under (vault secrets, AppSetting rows, Django app
# labels). An app installed as one of these would read the hub's secrets and
# settings, so no install may use them.
RESERVED_APP_IDS = frozenset({
    "hub", "settings", "hub_settings", "display", "broker", "hub_mcp",
    "admin", "auth", "contenttypes", "sessions", "messages", "staticfiles",
    "channels", "daphne", "social_django",
})


def is_reserved(app_id):
    return str(app_id or "").strip().lower().replace("-", "_") in RESERVED_APP_IDS


class AppInstall(models.Model):
    """One container app. Its token is derived from SECRET_KEY, ``app_id`` and
    ``generation``; bump the generation to rotate it.

    ``runtime`` says who runs it: ``container`` apps are installed from the
    catalog and run by bdh-supervisor (see broker/services.py), ``external``
    ones are wherever ``upstream`` points (``broker_app``)."""

    EXTERNAL = "external"
    CONTAINER = "container"
    RUNTIMES = [(EXTERNAL, "External"), (CONTAINER, "Container (bdh-supervisor)")]

    app_id = models.SlugField(max_length=64, unique=True)
    runtime = models.CharField(max_length=16, choices=RUNTIMES, default=EXTERNAL)
    version = models.CharField(max_length=64, blank=True)
    generation = models.PositiveIntegerField(default=1)
    port = models.PositiveIntegerField(unique=True, help_text="Public port the hub proxies to this app.")
    upstream = models.CharField(max_length=200, blank=True,
                                help_text='Where the container listens, e.g. "http://127.0.0.1:9201".')
    network = models.CharField(max_length=32, blank=True)
    lifecycle = models.CharField(max_length=32, blank=True)
    memory_mb = models.PositiveIntegerField(null=True, blank=True)
    requested_permissions = models.JSONField(default=list, blank=True)
    granted_permissions = models.JSONField(default=list, blank=True)
    # What the admin approved for a container app; an update asking for more
    # (permissions, network, companions) waits for a new approval.
    approved_network = models.CharField(max_length=16, blank=True)
    allow_lan = models.BooleanField(default=False)
    approved_companions = models.JSONField(default=list, blank=True)
    enabled = models.BooleanField(default=True)
    auto_update = models.BooleanField(default=True, help_text="Install new catalog versions overnight.")
    manifest = models.JSONField(null=True, blank=True)
    manifest_fetched_at = models.DateTimeField(null=True, blank=True)
    version_changed = models.DateTimeField(null=True, blank=True, help_text="When an update last changed the version.")
    # Each install or update of the container is a new attempt: a finish or a
    # manifest fetch for an older attempt never writes to this row.
    install_attempt = models.UUIDField(default=uuid.uuid4)
    # The supervisor's image ref the stored manifest was fetched from. Guests
    # only see the app while it matches the running image (hub.guest_access).
    manifest_image = models.CharField(max_length=300, null=True, blank=True)
    # "Show to guests" ticked on the install screen, for that attempt only.
    guest_opt_in = models.BooleanField(default=False)
    guest_opt_in_attempt = models.UUIDField(null=True, blank=True)
    # A settings sync carrying a new token went out but wasn't confirmed: the
    # supervisor may run either token, so app_autoupdate sends it again (#505).
    settings_pending = models.BooleanField(
        default=False,
        help_text="A settings sync (a new token) was sent but not confirmed; resent until it is.")
    # While that change is pending the app may still run the token it replaces,
    # so the hub accepts both until it is confirmed (or put back).
    previous_generation = models.PositiveIntegerField(
        null=True, blank=True,
        help_text="While a token change is pending, the generation it replaces (still accepted).")
    # Scoped Home Assistant writes (broker/ha_policy.py).
    # Legacy (unscoped) ha.call grants an install held before it moved to a
    # version asking for scoped ones: still in force until the admin saves
    # the scoped list on Manage, then dropped. Never added by any admin path.
    # Nullable (no DB default needed): an older hub image that doesn't know
    # the column can still insert rows after a downgrade.
    ha_held = models.JSONField(default=list, blank=True, null=True)
    # An update that changes HA access: {"generation", "version", "old",
    # "requested", "granted", "held"}. The old access stays in force for the
    # old container's token; calls with the new token are refused (not_ready)
    # until the new container is healthy and this is promoted.
    pending_access = models.JSONField(null=True, blank=True)
    # The token generation the current HA access belongs to (None: any).
    ha_generation = models.PositiveIntegerField(null=True, blank=True)
    # The build (image digest) the app's Home Assistant access is bound to:
    # a container running another build (the supervisor's own rollback to an
    # older one) gets no writes until the hub adopts it (a catalog build of
    # the same version) or the admin approves again (services.ha_access_now).
    # Nullable, so an older hub image can still insert rows.
    ha_image = models.CharField(max_length=300, null=True, blank=True)
    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["port"]

    def __str__(self):
        return self.app_id

    @property
    def grants(self):
        """Effective grants: what the manifest asks for and an admin approved."""
        requested = set(self.requested_permissions or ())
        return frozenset(p for p in self.granted_permissions or () if p in requested)

    @property
    def manifest_current(self):
        """Whether ``manifest`` is this version's (and, for a container the
        supervisor runs, this build's: ``manifest_image`` is the image it runs
        now). An update keeps the old one (so the app's pages stay up) until
        the new version's arrives. When the supervisor can't say (or isn't
        configured) only the version is checked."""
        if self.manifest is None:
            return False
        got = self.manifest.get("version")
        if self.version and got and got != self.version:
            return False
        if self.is_container:
            from . import remote

            live = remote.live_image(self)
            if live and live != "off" and live != self.manifest_image:
                return False
        return True

    @property
    def is_container(self):
        return self.runtime == self.CONTAINER

    @property
    def slot(self):
        """The supervisor's slot: the app's index among the app ports."""
        return self.port - conf.app_port_base()

    @property
    def cookie_prefix(self):
        return f"bdh_{self.app_id.replace('-', '_')}_"

    @property
    def cookie_names(self):
        """The app's own cookies (as the SDK runtime names them). Matched exactly:
        a prefix match would hand app ``a`` the cookies of app ``a_b``."""
        return frozenset({self.cookie_prefix + "session", self.cookie_prefix + "csrf"})

    @staticmethod
    def cookie_key(app_id):
        """Ids that differ only by ``-``/``_`` share cookie names, so only one may exist."""
        return app_id.replace("-", "_")

    @staticmethod
    def free_port():
        used = set(AppInstall.objects.values_list("port", flat=True))
        base = conf.app_port_base()
        for port in range(base, base + conf.app_port_count()):
            if port not in used:
                return port
        raise ValueError("no free app port; raise APP_PORTS")

    def save(self, *args, **kwargs):
        if is_reserved(self.app_id):
            raise ValueError(f"{self.app_id!r} is reserved for the hub")
        if not self.port:
            self.port = self.free_port()
        # Positional arguments too (Django's order): save(False, False) is a full save.
        given = {**dict(zip(("force_insert", "force_update", "using", "update_fields"), args)), **kwargs}
        if not self._state.adding and given.get("update_fields") is None and not given.get("force_insert"):
            # An existing row is only ever saved field by field (#505): a full
            # save of a loaded copy would write back a manifest (or a token
            # generation, or a setting) another process has replaced since.
            raise TypeError("AppInstall.save() of an existing row needs update_fields")
        fields = given.get("update_fields")
        with transaction.atomic():
            if self._state.adding:
                # A new install (a reinstall too) starts above every
                # generation this app id ever had: an old token stays dead.
                self.generation = max(self.generation or 1, mark_generation(self.app_id, 0, bump=False) + 1)
            super().save(*args, **kwargs)
            if fields is None or "generation" in fields:
                mark_generation(self.app_id, self.generation)

    MANIFEST_FIELDS = ("manifest", "manifest_image", "manifest_fetched_at")


class AppSubscription(models.Model):
    """What an app last asked the hub to deliver to it, so a hub restart doesn't
    lose it. ``kind`` is ``events`` (``payload`` = the pattern list) for now;
    ``instance`` lets later kinds keep one set per Home Assistant instance."""

    EVENTS = "events"

    app_id = models.CharField(max_length=64, db_index=True)
    kind = models.CharField(max_length=16)
    instance = models.CharField(max_length=64, blank=True)
    payload = models.JSONField(default=list)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["app_id", "kind", "instance"],
                                               name="broker_appsubscription_unique")]

    def __str__(self):
        return f"{self.app_id} {self.kind}{f' {self.instance}' if self.instance else ''}"


class ShareBlob(models.Model):
    """A file a provider app uploaded for its shares (see broker/shares.py),
    content-addressed by ``sha256`` per owner: two apps uploading the same
    bytes each get their own copy, so neither can affect the other's."""

    sha256 = models.CharField(max_length=64, db_index=True)
    mime = models.CharField(max_length=100)
    size = models.PositiveIntegerField()
    data = models.BinaryField()
    width = models.PositiveIntegerField(null=True, blank=True)
    height = models.PositiveIntegerField(null=True, blank=True)
    owner = models.CharField(max_length=64)
    created = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["owner", "sha256"], name="broker_shareblob_unique")]

    def __str__(self):
        return f"{self.owner} {self.sha256[:12]} {self.mime}"


class ShareRevision(models.Model):
    """One published revision of a provider's share: a main file plus image
    attachments (``{key: sha256}``, blobs of the same owner). Only the latest
    two are kept."""

    provider = models.CharField(max_length=64)
    name = models.CharField(max_length=40)
    revision = models.PositiveIntegerField()
    main_sha = models.ForeignKey(ShareBlob, on_delete=models.PROTECT, related_name="+")
    attachments = models.JSONField(default=dict, blank=True)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["provider", "name", "revision"],
                                               name="broker_sharerevision_unique")]
        indexes = [models.Index(fields=["provider", "name", "-revision"], name="broker_sharerev_latest")]

    def __str__(self):
        return f"{self.provider}/{self.name} r{self.revision}"


class ShareGrant(models.Model):
    """The admin let ``consumer`` read ``provider``'s share ``name``."""

    consumer = models.CharField(max_length=64, db_index=True)
    provider = models.CharField(max_length=64)
    name = models.CharField(max_length=40)
    granted_by = models.CharField(max_length=150, blank=True)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["consumer", "provider", "name"],
                                               name="broker_sharegrant_unique")]
        indexes = [models.Index(fields=["provider", "name"], name="broker_sharegrant_share")]

    def __str__(self):
        return f"{self.consumer} reads {self.provider}/{self.name}"


class AppLease(models.Model):
    """Who is installing, updating or uninstalling an app right now (see ``broker.leases``).

    One row per app while an operation runs. ``boot_id`` says which hub start
    took it and ``heartbeat`` that the holder is still alive; only the holder
    of ``token`` may change the app or let it go.
    """

    app_id = models.CharField(max_length=64, unique=True)
    op = models.CharField(max_length=32)
    token = models.CharField(max_length=32)
    boot_id = models.CharField(max_length=64)
    heartbeat = models.DateTimeField()
    holder = models.CharField(max_length=120, blank=True)
    created = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.app_id} {self.op} ({self.holder})"


class AuditEntry(models.Model):
    """What an app asked the broker for (denials and changes, not every read)."""

    app_id = models.CharField(max_length=64, db_index=True)
    op = models.CharField(max_length=64)
    allowed = models.BooleanField()
    detail = models.CharField(max_length=500, blank=True)
    created = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-id"]
        verbose_name_plural = "audit entries"

    def __str__(self):
        return f"{self.app_id} {self.op} {'ok' if self.allowed else 'denied'}"

    @classmethod
    def record(cls, app_id, op, allowed, detail=""):
        entry = cls.objects.create(app_id=app_id, op=op, allowed=allowed, detail=str(detail)[:500])
        if entry.pk % AUDIT_TRIM_EVERY == 0:
            cls.trim()
        return entry

    @classmethod
    def trim(cls, keep=AUDIT_KEEP):
        with transaction.atomic():
            cutoff = list(cls.objects.order_by("-id").values_list("id", flat=True)[keep:keep + 1])
            if cutoff:
                cls.objects.filter(id__lte=cutoff[0]).delete()


# --- scoped Home Assistant writes (broker/ha_policy.py) ------------------------

class HaPolicyState(models.Model):
    """The hub's HA write policy (one row, pk 1). ``mode``: ``off``, ``log``
    (legacy grants run as before and are recorded) or ``enforce``. Scoped
    grants are enforced in every mode. ``legacy_accept`` off blocks installing
    any version with an unscoped ``ha.call`` grant."""

    MODES = [("off", "Off"), ("log", "Record"), ("enforce", "Block")]

    mode = models.CharField(max_length=8, choices=MODES, default="log")
    legacy_accept = models.BooleanField(default=True)
    changed_by = models.CharField(max_length=150, blank=True)
    changed_at = models.DateTimeField(null=True, blank=True)
    # When the hub last entered log mode: the gate's 7 days count from here
    # (any other setting change doesn't move it).
    log_since = models.DateTimeField(null=True, blank=True)


class HaTargetPick(models.Model):
    """An entity the admin chose for an install's ``pick:<glob>`` grant (or a
    scene approved under ``approve:scene``), on one HA instance."""

    install = models.ForeignKey(AppInstall, on_delete=models.CASCADE, related_name="ha_picks")
    instance = models.CharField(max_length=40)
    cap = models.CharField(max_length=120)
    target = models.CharField(max_length=255)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["install", "instance", "cap", "target"],
                                               name="broker_hatargetpick_unique")]

    def __str__(self):
        return f"{self.install_id} {self.cap} {self.target}"


class HaPickState(models.Model):
    """Per install, HA instance and cap: whether picks were seeded (once,
    ever) and when the admin confirmed them. The same cap on two instances
    is two lists, saved independently."""

    install = models.ForeignKey(AppInstall, on_delete=models.CASCADE, related_name="ha_pick_states")
    instance = models.CharField(max_length=40, default="")
    cap = models.CharField(max_length=120)
    seeded_from = models.CharField(max_length=64, blank=True)
    # The reviewed seeds HA has, waiting for the admin's Save: never used to
    # authorize a call (HaTargetPick rows are what Save confirmed).
    proposed = models.JSONField(default=list, blank=True)
    missing = models.JSONField(default=list, blank=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    confirmed_by = models.CharField(max_length=150, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["install", "instance", "cap"],
                                               name="broker_hapickstate_inst_unique")]


class AppGenerationMark(models.Model):
    """The highest token generation ever issued for an app id (kept across
    uninstalls, never lowered): a generation is never issued twice, so the
    token of an abandoned swap or an earlier install stays invalid."""

    app_id = models.CharField(max_length=64, unique=True)
    high = models.PositiveIntegerField(default=0)


def mark_generation(app_id, generation, *, bump=True):
    """The app id's generation high-water mark, raised to ``generation``
    first when ``bump`` (never lowered). Returns it."""
    if not bump:
        return AppGenerationMark.objects.filter(app_id=app_id).values_list("high", flat=True).first() or 0
    with transaction.atomic():
        mark, _ = AppGenerationMark.objects.select_for_update().get_or_create(app_id=app_id)
        if generation > mark.high:
            mark.high = generation
            mark.save(update_fields=["high"])
        return mark.high


def next_generation(app_id, current):
    """A generation never issued for ``app_id`` before, above ``current``
    (recorded as issued at once, even if the change that wanted it is put
    back)."""
    with transaction.atomic():
        mark, _ = AppGenerationMark.objects.select_for_update().get_or_create(app_id=app_id)
        mark.high = max(mark.high, current) + 1
        mark.save(update_fields=["high"])
        return mark.high


class HaSceneApproval(models.Model):
    """A scene the admin allowed, with the hash of what it reached then: a
    scene that now reaches something else is refused (``changed``)."""

    install = models.ForeignKey(AppInstall, on_delete=models.CASCADE, related_name="ha_scenes")
    instance = models.CharField(max_length=40)
    scene = models.CharField(max_length=255)
    members_hash = models.CharField(max_length=64)
    members = models.JSONField(default=list, blank=True)
    approved_by = models.CharField(max_length=150, blank=True)
    approved_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["install", "instance", "scene"],
                                               name="broker_hasceneapproval_unique")]


class HaTargetUse(models.Model):
    """What an app aimed its HA writes at (capped; "Last used" on Manage)."""

    app_id = models.CharField(max_length=64, db_index=True)
    instance = models.CharField(max_length=40)
    domain = models.CharField(max_length=64)
    service = models.CharField(max_length=64)
    target = models.CharField(max_length=255)
    would_refuse = models.BooleanField(default=False)
    reason = models.CharField(max_length=32, blank=True)
    policy_version = models.PositiveIntegerField()
    first_seen = models.DateTimeField(auto_now_add=True)
    last_seen = models.DateTimeField(auto_now=True)
    count = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=["app_id", "instance", "domain", "service", "target", "would_refuse", "reason",
                    "policy_version"], name="broker_hatargetuse_unique")]


class HaShadowCount(models.Model):
    """Per app, local day, policy version and kind: calls and what the policy
    said. Kinds: ``legacy``, ``scoped``, ``migration`` and ``path:<name>``.
    Feeds the gate to Block."""

    app_id = models.CharField(max_length=64, db_index=True)
    day = models.DateField(db_index=True)
    policy_version = models.PositiveIntegerField()
    kind = models.CharField(max_length=64)
    # ha_policy.revision(): the install's version and approval the call ran
    # under (the gate counts coverage only under the current one).
    revision = models.CharField(max_length=16, blank=True, default="")
    calls = models.PositiveIntegerField(default=0)
    would_refuse = models.PositiveIntegerField(default=0)
    eval_errors = models.PositiveIntegerField(default=0)
    telemetry_gaps = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["app_id", "day", "policy_version", "kind", "revision"],
                                               name="broker_hashadowcount_unique")]


class HaDeclinedGrant(models.Model):
    """A limited ``ha.call`` permission the admin left off: Save on Manage
    never grants it; ticking it on again (install, update or Manage) removes
    this row."""

    install = models.ForeignKey(AppInstall, on_delete=models.CASCADE, related_name="ha_declined")
    permission = models.CharField(max_length=255)
    at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["install", "permission"],
                                               name="broker_hadeclinedgrant_unique")]


class HaGateWaiver(models.Model):
    """The admin's "Block anyway" for one piece of coverage evidence the gate
    hasn't seen: ``path`` "" for an app not seen calling at all, else one
    declared path not seen. Bound to the app's evidence ``revision``
    (ha_policy.revision): a new version, build or approval needs a new one.
    It never covers refusals, gaps or a legacy grant. Undo deletes it."""

    app_id = models.CharField(max_length=64)
    path = models.CharField(max_length=64, blank=True, default="", db_default="")
    revision = models.CharField(max_length=32, blank=True, default="", db_default="")
    by = models.CharField(max_length=150, blank=True)
    at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["app_id", "path", "revision"],
                                               name="broker_hagatewaiver_unique")]
