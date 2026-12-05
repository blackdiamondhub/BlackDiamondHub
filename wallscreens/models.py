import secrets

from django.conf import settings
from django.db import models


def new_public_id():
    return secrets.token_hex(8)


class WallScreen(models.Model):
    """A BDH Display an admin set up for remote sign-in at the screen itself.

    The screen holds a secret in the kiosk app (never in page JS); the hub keeps
    only its SHA-256. ``public_id`` names the screen in its session and requests.
    """

    public_id = models.CharField(max_length=32, unique=True, default=new_public_id)
    name = models.CharField(max_length=60)
    secret_hash = models.CharField(max_length=64)
    created = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                   on_delete=models.SET_NULL, related_name="+")
    last_ip = models.CharField(max_length=64, blank=True)
    last_seen = models.DateTimeField(null=True, blank=True)
    app_version = models.CharField(max_length=32, blank=True)

    class Meta:
        ordering = ["name", "id"]

    def __str__(self):
        return self.name


class ScreenLease(models.Model):
    """Who a wall screen is signed in as, and until when (one row per screen).

    ``session_key`` blank means signed out. A session that names this screen
    (``core.SESSION_DEVICE``) is only signed in while it is this row's
    ``session_key`` and ``expires`` hasn't passed: the middleware, the app
    proxy and the sockets all check that, so a stay's sign-in ends at checkout
    even across a restart. ``generation`` goes up on every sign-out, so a
    grant issued before it can't be redeemed after it.
    """

    MANUAL, STAY, LOCAL = "manual", "stay", "local"

    screen = models.OneToOneField(WallScreen, on_delete=models.CASCADE, related_name="lease")
    session_key = models.CharField(max_length=40, blank=True, default="")
    principal = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                  on_delete=models.SET_NULL, related_name="+")
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                              on_delete=models.SET_NULL, related_name="+")
    reason = models.CharField(max_length=10, blank=True)
    stay_id = models.CharField(max_length=64, blank=True)
    since = models.DateTimeField(null=True, blank=True)
    expires = models.DateTimeField(null=True, blank=True)
    generation = models.PositiveIntegerField(default=0)
    # A manual sign-out during an admin stay sticks for that stay (the rule doesn't sign it back in).
    vetoed_stay_id = models.CharField(max_length=64, blank=True)
    # The last sign-out, for the row's meta line.
    out_at = models.DateTimeField(null=True, blank=True)
    out_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                               on_delete=models.SET_NULL, related_name="+")

    @property
    def signed_in(self):
        return bool(self.session_key)


class ScreenGrant(models.Model):
    """A one-use sign-in for one screen's live page, sent on its own socket.

    Only the token's SHA-256 is stored. It is bound to the screen, the socket's
    channel, address and pre-sign-in session, and the lease generation. The
    hub withdraws it after ``answer_by`` so Settings can say "Not signed in".
    """

    PENDING, REDEEMED, NO_REPLY, OFFLINE, ALREADY, FAILED, CANCELLED = (
        "pending", "redeemed", "no_reply", "offline", "already", "failed", "cancelled")

    op = models.CharField(max_length=32, unique=True)
    token_hash = models.CharField(max_length=64, unique=True)
    screen = models.ForeignKey(WallScreen, on_delete=models.CASCADE, related_name="grants")
    channel = models.CharField(max_length=200)
    session_key = models.CharField(max_length=40)
    ip = models.CharField(max_length=64)
    generation = models.PositiveIntegerField()
    principal = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                              on_delete=models.SET_NULL, related_name="+")
    reason = models.CharField(max_length=10)
    stay_id = models.CharField(max_length=64, blank=True)
    stay_ends = models.DateTimeField(null=True, blank=True)
    created = models.DateTimeField()
    expires = models.DateTimeField()
    answer_by = models.DateTimeField()
    state = models.CharField(max_length=12, default=PENDING)
    detail = models.CharField(max_length=150, blank=True)

    class Meta:
        indexes = [models.Index(fields=["screen", "state"])]


class EnrollCode(models.Model):
    """A one-use code for setting up the screen an admin is signed in at."""

    code_hash = models.CharField(max_length=64, unique=True)
    session_key = models.CharField(max_length=40)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    name = models.CharField(max_length=60)
    expires = models.DateTimeField()
    used = models.BooleanField(default=False)
