from django.conf import settings
from django.db import models
from django.utils import timezone


class AppSetting(models.Model):
    """A value saved on the Settings page for one app's declared Setting.

    It wins over the environment when the app reads the setting with
    ``bdh_sdk.settings.app_setting``. Deleting the row falls back to the
    environment or the declared default again.
    """

    app_id = models.CharField(max_length=64)
    key = models.CharField(max_length=64)
    value = models.JSONField()
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["app_id", "key"], name="hub_settings_unique_app_key"),
        ]
        ordering = ["app_id", "key"]

    def __str__(self):
        return f"{self.app_id}.{self.key} = {self.value!r}"


class AppState(models.Model):
    """Something an app remembers between runs, via ``bdh_sdk.storage.app_state``."""

    app_id = models.CharField(max_length=64)
    key = models.CharField(max_length=128)
    value = models.JSONField()
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["app_id", "key"], name="hub_settings_unique_state_key"),
        ]
        ordering = ["app_id", "key"]

    def __str__(self):
        return f"{self.app_id}.{self.key} = {self.value!r}"


class AppSecret(models.Model):
    """One app's secret, encrypted with AES-256-GCM (see :mod:`hub_settings.vault`).

    Only ever read through the vault: the key isn't in the database and the
    ciphertext is bound to ``app_id|name``.
    """

    app_id = models.CharField(max_length=64)
    name = models.CharField(max_length=64)
    key_id = models.CharField(max_length=32)
    nonce = models.BinaryField()
    ciphertext = models.BinaryField()
    # The rotation counter of a versioned secret (bdh_sdk.secrets.set(rev=)); None for every other.
    rev = models.BigIntegerField(null=True, blank=True)
    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["app_id", "name"], name="hub_settings_unique_secret"),
        ]
        ordering = ["app_id", "name"]

    def vault_aad(self):
        """What the ciphertext is bound to; :func:`hub_settings.vault.rotate` re-encrypts by it."""
        return self.app_id, self.name

    def __str__(self):
        return f"{self.app_id}.{self.name} (secret)"

    def __repr__(self):
        return f"<AppSecret {self.app_id}.{self.name}>"


class HAInstance(models.Model):
    """A Home Assistant instance apps can reach through ``bdh_sdk.ha``.

    The id is what apps pass as ``instance=`` and the prefix of the instance's
    event topics (``<id>/state/<entity_id>``), so it can't change once saved.
    The access token lives in the vault (``hub_settings.ha.token_name``).
    With no rows apps have no Home Assistant.
    """

    id = models.CharField(primary_key=True, max_length=40)
    name = models.CharField(max_length=80)
    site = models.CharField(max_length=80, blank=True)
    url = models.URLField(max_length=200)
    is_default = models.BooleanField(default=False)
    order = models.PositiveIntegerField(default=0)
    updated = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )

    class Meta:
        ordering = ["order", "name"]
        verbose_name = "Home Assistant instance"

    def __str__(self):
        return f"{self.name} ({self.id})"


class SpeechClip(models.Model):
    """A message spoken once by the hub's speech engine, kept so it's never made again.

    ``key`` is the sha256 of engine, voice and text (``hub_settings.speech.clip_key``).
    Clips unused for 90 days are deleted by ``manage.py speech_prune``.
    """

    SPEECH, ANNOUNCE, CUSTOM = "speech", "announce", "custom"
    KINDS = [(SPEECH, "Speech"), (ANNOUNCE, "Chime and speech"), (CUSTOM, "App clip")]

    key = models.CharField(primary_key=True, max_length=64)
    kind = models.CharField(max_length=16, choices=KINDS, default=SPEECH)
    engine = models.CharField(max_length=16)
    voice = models.CharField(max_length=80, blank=True)
    text = models.TextField()
    audio = models.BinaryField()
    content_type = models.CharField(max_length=40)
    created = models.DateTimeField(auto_now_add=True)
    last_used = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["-last_used"]

    def __str__(self):
        return f"{self.engine} {self.voice or '-'}: {self.text[:40]}"


class Speaker(models.Model):
    """A speaker the hub plays on (``hub_settings.speakers``).

    ``native_id`` is ``sonos:<RINCON uid>``, ``alexa:<HA instance>:<entity>``
    or ``ha:<HA instance>:<entity>``. ``legacy_id`` is the Home Assistant
    entity id apps saved before the hub had its own speakers (default
    instance only); it is kept when HA goes away so those ids keep working.
    ``ha_instance``/``ha_entity`` are the HA route to the speaker, used when
    the direct one fails. A speaker that disappears goes offline; rows are
    only deleted when they turn out not to be this site's (another
    household's Sonos, another HA instance's speakers) or not a room (a
    satellite, sub or stereo-pair secondary), or a Sonos this site's
    topology never had or hasn't had for a week. ``household`` is a Sonos
    room's household id; ``aliases`` are other ids that mean this room: the
    hidden members (``sonos:<uid>``) and their HA entities. ``enabled`` is
    the admin's "Offer for announcements" switch: off, apps don't see the
    speaker and nothing plays on it. Refreshes keep it; a row that is
    pruned and found again starts enabled.
    """

    SONOS, ALEXA, HA = "sonos", "alexa", "ha"
    KINDS = [(SONOS, "Sonos"), (ALEXA, "Alexa"), (HA, "Home Assistant")]

    native_id = models.CharField(max_length=200, unique=True)
    kind = models.CharField(max_length=16, choices=KINDS)
    driver = models.CharField(max_length=16)
    name = models.CharField(max_length=200)
    legacy_id = models.CharField(max_length=200, null=True, blank=True, db_index=True)
    caps = models.JSONField(default=dict)
    online = models.BooleanField(default=True)
    last_seen = models.DateTimeField(null=True, blank=True)
    address = models.CharField(max_length=64, blank=True)
    ha_instance = models.CharField(max_length=64, blank=True)
    ha_entity = models.CharField(max_length=200, blank=True)
    household = models.CharField(max_length=64, blank=True)
    aliases = models.JSONField(default=list, blank=True)
    enabled = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return f"{self.name} ({self.native_id})"


class ScreenSpeakerSetting(models.Model):
    """The "Offer for announcements" switch of a wall screen speaker (``display:<public_id>``, #597).

    Screen speakers aren't :class:`Speaker` rows: they are made from the enrolled
    ``wallscreens.WallScreen`` rows (:mod:`hub_settings.speakers.inventory`), so an
    older hub image never sees them. No foreign key, and a screen with no row is on.
    """

    public_id = models.CharField(max_length=32, unique=True)
    enabled = models.BooleanField(default=True)

    def __str__(self):
        return f"display:{self.public_id} ({'on' if self.enabled else 'off'})"


class AssistantSwitch(models.Model):
    """One change of the voice assistant's on/off switch (``hub.assistant_switch``).

    The newest row is the switch's state; no rows means on. ``source`` says
    where the change came from (``screen``, ``admin``, ``mcp``, ``app:<id>``),
    ``actor`` which screen or admin account (never a guest's name).
    """

    at = models.DateTimeField(default=timezone.now, db_index=True)
    enabled = models.BooleanField()
    source = models.CharField(max_length=40)
    actor = models.CharField(max_length=150, blank=True)
    reason = models.CharField(max_length=120, blank=True)

    class Meta:
        ordering = ["-at", "-id"]

    def __str__(self):
        return f"{'on' if self.enabled else 'off'} by {self.source} at {self.at:%Y-%m-%d %H:%M}"


class GuestShares(models.Model):
    """The apps guests can use (#469): one row, pk 1. Read and written only
    through ``hub.guest_access``.

    The row is also the marker that the guest list was seeded: with no row,
    guests get no app at all (fail closed). ``revision`` goes up on every
    change, so a stale Settings form can't undo someone else's save.
    """

    apps = models.JSONField(default=list)
    # M8 (plan §2.5): the connectors whose appliances guests can see, ``[[install pk, publisher], ...]``.
    # Distinct from ``apps`` (the apps guests can use), in the same row so one lock covers both. Null (the
    # previous image's INSERT, or never saved) means none.
    appliance_connectors = models.JSONField(null=True, blank=True)
    revision = models.PositiveIntegerField(default=0)
    seeded_at = models.DateTimeField(null=True, blank=True)
    seed = models.JSONField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.CharField(max_length=150, blank=True)

    def __str__(self):
        return f"guests see {len(self.apps or ())} apps (revision {self.revision})"


class Preference(models.Model):
    """A standing household preference (Settings → Preferences, ``hub_settings.prefs``).

    Only :mod:`hub_settings.prefs` and the staff Settings views touch this
    model (a test enforces it). ``scope`` is ``household`` for now (guest or
    stay preferences later) and every read filters on it. ``source`` says who
    added it: ``settings:<admin>`` or ``voice:<admin>@<screen>``.
    """

    DIET = "diet"
    LIKES = "likes"
    GENERAL = "general"
    KINDS = [(DIET, "Diet & allergies"), (LIKES, "Likes & dislikes"), (GENERAL, "General")]
    HOUSEHOLD = "household"

    text = models.CharField(max_length=120)
    kind = models.CharField(max_length=16, choices=KINDS, default=GENERAL)
    scope = models.CharField(max_length=64, default=HOUSEHOLD, db_index=True)
    source = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["kind", "created_at", "id"]

    def __str__(self):
        return f"{self.kind}: {self.text}"


class AccountChallenge(models.Model):
    """One account-card button the hub rendered (plan §1.7.1): a tap is honoured only by consuming its
    row: one ``UPDATE`` matching every field, an unexpired ``expires_at`` and no ``consumed_at`` sets
    ``consumed_at``. A redraw never changes an existing row (who it was rendered for, its expiry, whether
    it was used), so a challenge the app hands out again is never re-armed or moved to another session.
    Rows are swept a day after they expire. Only the hash of the challenge is kept. A save of the app's
    account settings deletes its rows."""

    challenge_hash = models.CharField(max_length=64, unique=True)
    app_id = models.CharField(max_length=64)
    install_pk = models.BigIntegerField()
    image_digest = models.CharField(max_length=255, blank=True, default="")
    purpose = models.CharField(max_length=16)
    stage = models.CharField(max_length=8, blank=True, default="")
    user_id = models.BigIntegerField()
    session_hash = models.CharField(max_length=64)
    cred_rev = models.CharField(max_length=64)
    created_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField()
    consumed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=["app_id"], name="hub_setting_app_id_7c1f0e_idx"),
                   models.Index(fields=["expires_at"], name="hub_setting_expires_4b2d9a_idx")]
