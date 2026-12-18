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


class LockFirstQuerySet(models.QuerySet):
    """A delete that locks the rows it deletes first, in pk order, before its cascade touches any child
    row: the order every other path takes (install, then appliance, then binding, mapping, incident and
    delivery; appliances/bindings.py). Without it Django updates and deletes the children first and the
    parent last, the reverse, and can deadlock with a live apply (appliances/tests/lockorder.py)."""

    def delete(self):
        """Deletes exactly the rows it locked that still match: the pks the predicate selects now are
        locked, the predicate is read again under the locks (a row changed meanwhile so that it no longer
        matches is left alone), and only that locked set is deleted, so a row inserted, or changed to
        match, after the lock is never deleted unlocked."""
        with transaction.atomic(using=self.db):
            base = self.model._base_manager.using(self.db)
            pks = list(base.select_for_update().filter(pk__in=list(self.values_list("pk", flat=True)))
                       .order_by("pk").values_list("pk", flat=True))
            locked = sorted(self.filter(pk__in=pks).values_list("pk", flat=True)) if pks else []
            self.model.lock_children(self.db, locked)
            return models.QuerySet.delete(base.filter(pk__in=locked))

    delete.alters_data = True
    delete.queryset_only = True


class LockFirstDelete(models.Model):
    """Same for ``instance.delete()``."""

    class Meta:
        abstract = True

    @classmethod
    def lock_children(cls, using, pks):
        """Lock the rows the cascade will write, in the lock order, once ``pks`` are locked: Django
        deletes grandchildren before children (a delivery before its binding)."""

    def delete(self, using=None, keep_parents=False):
        using = using or self._state.db or "default"
        with transaction.atomic(using=using):
            pks = list(type(self)._base_manager.using(using).select_for_update().filter(pk=self.pk)
                       .values_list("pk", flat=True))
            type(self).lock_children(using, pks)
            return super().delete(using=using, keep_parents=keep_parents)

    delete.alters_data = True


class AppInstall(LockFirstDelete):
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

    objects = LockFirstQuerySet.as_manager()
    version = models.CharField(max_length=64, blank=True)
    # The token's generation. Drawn by tokens.next_generation when the row is created or the token
    # rotated, and recorded then (IssuedGeneration): never given to this app id twice.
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
    # The hub turned the app's Home Assistant writes off itself (reconcile_running: the supervisor
    # runs a version or build the access wasn't approved for): {"at", "strings", "from", "to"} for
    # Manage and the Apps list to say so, until an admin saves its access again. Nullable, so an
    # older hub image can still insert rows.
    ha_dropped = models.JSONField(null=True, blank=True)
    # Its Home Assistant writes are paused: the build it runs can't be verified yet (services._binding:
    # UNVERIFIED), its access stays stored. {"since", "checks": the app_autoupdate sweeps that found it
    # still paused since}, for Manage (any) and the Apps list (from the second check) to say so; cleared
    # when the hub can tell. Nullable, so an older hub image can still insert rows (#584).
    ha_paused = models.JSONField(null=True, blank=True)
    # Provenance (appliances.bindings, admission): the GitHub account of the app's repo per the catalog
    # read that admitted the image it RUNS, "" when unknown (installed before this was kept), and that
    # image. An update stages its admission in pending_* and it is promoted only once the manifest is
    # verified against that very image (remote.fetch_manifest), so a failed or ambiguous update leaves
    # the running image's admission in place. DB defaults, so an older image's INSERT (which omits them)
    # works.
    publisher = models.CharField(max_length=100, blank=True, default="", db_default="")
    admitted_image = models.CharField(max_length=300, blank=True, default="", db_default="")
    pending_publisher = models.CharField(max_length=100, blank=True, default="", db_default="")
    pending_image = models.CharField(max_length=300, blank=True, default="", db_default="")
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
        if self._state.adding and not getattr(self, "_generation_reserved", False):
            # A new row never starts on a generation this app id had before (a reinstall's token
            # would otherwise be the uninstalled one's). Minted for the build it is installed with.
            from .tokens import build_of, next_generation

            self.generation = next_generation(self.app_id, image=build_of(self))
            self._generation_reserved = True
        if not self._state.adding and given.get("update_fields") is None and not given.get("force_insert"):
            # An existing row is only ever saved field by field (#505): a full
            # save of a loaded copy would write back a manifest (or a token
            # generation, or a setting) another process has replaced since.
            raise TypeError("AppInstall.save() of an existing row needs update_fields")
        super().save(*args, **kwargs)

    MANIFEST_FIELDS = ("manifest", "manifest_image", "manifest_fetched_at")


class IssuedGeneration(models.Model):
    """A token generation an app id was given (recorded when drawn, by tokens.next_generation): it is
    never given to that app id again, so a reinstall or a rotation always gets a fresh token. ``image``
    is the build it was minted for: a generation identifies one build ("" when an older image made it).
    A DB default, so an older image's INSERT (which omits it) works."""

    app_id = models.CharField(max_length=64)
    generation = models.PositiveIntegerField()
    image = models.CharField(max_length=300, blank=True, default="", db_default="")
    issued_at = models.DateTimeField(auto_now_add=True)
    # An older hub image (before provenance) made this generation; its ``image`` is what the hub recorded
    # for it, not what it was minted for. Set only by migration 0018 and :func:`broker.tokens.record`,
    # never by a draw (``next_generation``); cleared when it is adopted for a build
    # (``broker.services._grandfather``), so the exception is used at most once.
    legacy = models.BooleanField(default=False, db_default=False)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["app_id", "generation"], name="issued_generation_once")]


class AdmittedBuild(models.Model):
    """Proof of admission (append-only): ``install`` admitted build ``image`` from ``publisher`` and ran it
    with the token of ``generation`` (minted for that build; None when the hub never recorded one). Written
    only where admission succeeds (``appliances.bindings.admit_running``) and where the admitted build is
    seen using a new token of its own (``broker.tokens.confirm_token``: a rotation), never for an attempt
    the supervisor refused. A rollback restores a build's generation and publisher from here
    (``broker.services.rollback``); with no record it substitutes nothing and the restored build is
    admitted only through the catalog.

    ``install`` has no database constraint, so the previous hub image, which doesn't know this table, can
    still delete an install after an image rollback (its rows then point at an id never used again)."""

    install = models.ForeignKey("AppInstall", on_delete=models.CASCADE, db_constraint=False,
                                related_name="admitted_builds")
    app_id = models.CharField(max_length=64)
    image = models.CharField(max_length=300)
    publisher = models.CharField(max_length=100, blank=True, default="")
    generation = models.PositiveIntegerField(null=True, blank=True)
    admitted_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["install", "-id"], name="admitted_build_newest")]

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise ValueError("an admission record is never changed")
        super().save(*args, **kwargs)

    @classmethod
    def note(cls, install, image, publisher, generation):
        """Append a record unless the newest one for this build says the same already."""
        newest = cls.latest(install, image)
        if newest is not None and (newest.publisher, newest.generation) == (publisher or "", generation):
            return newest
        return cls.objects.create(install_id=install.pk, app_id=install.app_id, image=image,
                                  publisher=publisher or "", generation=generation)

    @classmethod
    def latest(cls, install, image):
        """The newest record of ``install`` admitting ``image`` (by digest), or None."""
        from .services import _same_build

        for row in cls.objects.filter(install_id=install.pk).order_by("-id"):
            if _same_build(row.image, image):
                return row
        return None


class PendingOp(models.Model):
    """The hub's journal of image-changing supervisor requests whose outcome isn't final yet (hub M2).

    Written and committed BEFORE the request is sent (``broker.oplog.begin``, never inside a transaction),
    so it survives a hub restart; deleted once the outcome is final: the reply came, or the supervisor's
    record of the operation says ``applied``, ``refused`` or ``dead``. Anything that re-pairs an app's token
    or rolls it back first settles every row of that app (``broker.oplog.settle``) and holds while one
    can't be settled: a request still on its way could otherwise land after the hub re-paired. No foreign
    key: the previous hub image, which doesn't know this table, runs unchanged on this schema."""

    app_id = models.CharField(max_length=64, db_index=True)
    op = models.CharField(max_length=64, unique=True)
    kind = models.CharField(max_length=16)
    image = models.CharField(max_length=300, blank=True, default="")
    generation = models.PositiveIntegerField(null=True, blank=True)
    created = models.DateTimeField(auto_now_add=True)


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


class TicketUse(models.Model):
    """A spent principal ticket (seam S5): SHA-256 of its ``tid``, never the ticket. A page ticket is
    single use; the spend is in the command's accept transaction, so a rollback leaves the ticket
    unspent. Pruned once it would have expired anyway."""

    tid_hash = models.CharField(max_length=64, primary_key=True)
    app_id = models.CharField(max_length=64)
    expires = models.DateTimeField(db_index=True)
    # M8: page, read, action or status (``broker.tickets``); a DB default, so the previous image's INSERT
    # (which spends page tickets only) still succeeds.
    kind = models.CharField(max_length=8, default="page", db_default="page")


class WakeState(models.Model):
    """The flagged-wake cap for one install (plan §2.10): at most one hub-originated wake per
    ``broker.wake.WINDOW``; events inside the window are coalesced into one deferred wake. No DB FK (the
    previous image deletes installs without knowing this table); a row whose install is gone is pruned."""

    install = models.OneToOneField("AppInstall", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    last_wake_at = models.DateTimeField(null=True, blank=True)
    deferred_until = models.DateTimeField(null=True, blank=True)
    deferred_gen = models.PositiveIntegerField(null=True, blank=True)
    deferred_event = models.CharField(max_length=64, blank=True, default="", db_default="")
    coalesced = models.PositiveIntegerField(default=0, db_default=0)
    #: What the deferred wake is for: None = unscoped (a time-driven status read), else ``{check: [keys]}``,
    #: each ``check`` a dotted function ``(install, keys) -> bool`` asked again when it runs (``broker.wake``).
    deferred_scope = models.JSONField(null=True, blank=True)
    #: The wake being run (``broker.wake.run_due``): its request, a token, and how often it was tried. Kept
    #: until it is finished, so a restart mid-wake runs it again once ``claimed_until`` has passed.
    claim = models.JSONField(null=True, blank=True)
    claimed_until = models.DateTimeField(null=True, blank=True)
