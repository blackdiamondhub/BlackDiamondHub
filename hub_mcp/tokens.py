"""MCP tokens: ``bdhmcp_<public id>_<secret>``.

The public id (8 hex) finds the client; only ``sha256(secret)`` is stored and
compared in constant time. A 256-bit random secret needs no slow KDF, and the
hash isn't keyed with ``SECRET_KEY`` so rotating that doesn't revoke clients.
Nothing is cached: revoking takes effect on the next request.
"""
import base64
import hashlib
import hmac
import re
import secrets
from datetime import timedelta

from django.utils import timezone

PREFIX = "bdhmcp_"
TOKEN_RE = re.compile(r"^bdhmcp_([0-9a-f]{8})_([A-Za-z0-9_-]{43})$")

SUPPORT_READ = "support:read"
LOGS_READ = "logs:read"
TOOLS_ADMIN = "tools:admin"
# Its name before the hub said "admin"; stored tokens are migrated (0003).
LEGACY_TOOLS_ADMIN = "tools:owner"
APPS_WRITE = "apps:write"
OCCUPANCY = "occupancy:control"
SCOPES = (SUPPORT_READ, LOGS_READ, TOOLS_ADMIN, APPS_WRITE, OCCUPANCY)
SCOPE_LABELS = {
    SUPPORT_READ: "Hub and app status, versions, catalog, audit trail",
    LOGS_READ: "Logs of the hub and the log apps (redacted)",
    TOOLS_ADMIN: "Admin home tools (lights, scenes...)",
    APPS_WRITE: "Upgrade, downgrade, reinstall and restart installed apps",
    OCCUPANCY: "Tell apps the lodge is away, preparing or home, and read their progress",
}
# Scopes that change things: creating a token with one needs the password again.
WRITE_SCOPES = frozenset({TOOLS_ADMIN, APPS_WRITE, OCCUPANCY})
# No "everything" preset: reading logs (where injected text lands) and writing
# belong in different server entries.
PRESETS = {
    "read": ("Read (bdh-read)", (SUPPORT_READ, LOGS_READ)),
    "admin": ("Admin (bdh-admin)", (SUPPORT_READ, TOOLS_ADMIN, APPS_WRITE)),
    "occupancy": ("Occupancy (lodge modes)", (OCCUPANCY,)),
}
EXPIRY_DAYS = (30, 90, 180, 365)
DEFAULT_EXPIRY_DAYS = 180
LAST_USED_EVERY = 60  # seconds between last_used_at/last_ip writes


def hash_secret(secret):
    return hashlib.sha256(secret.encode()).hexdigest()


def mint(name, scopes, *, days=DEFAULT_EXPIRY_DAYS, user=None, nonce=None):
    """A new client and its token (shown once, never stored)."""
    from .models import McpClient

    if days not in EXPIRY_DAYS:
        raise ValueError(f"expiry must be one of {EXPIRY_DAYS} days")
    while True:
        public_id = secrets.token_hex(4)
        if not McpClient.objects.filter(public_id=public_id).exists():
            break
    secret = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip("=")
    client = McpClient.objects.create(
        public_id=public_id, name=name[:60], secret_hash=hash_secret(secret), scopes=list(scopes),
        created_by=user, expires_at=timezone.now() + timedelta(days=days), create_nonce=nonce)
    return client, f"{PREFIX}{public_id}_{secret}"


def bearer(header):
    scheme, _, token = (header or "").partition(" ")
    return token.strip() if scheme.lower() == "bearer" else ""


def verify(token, now=None):
    """``(client, "", client)`` for a usable token, else ``(None, reason, known)``.

    ``known`` is the client a revoked or expired token belongs to (for the audit
    trail, like the reason); callers answer every failure the same.
    """
    from .models import McpClient

    if not token:
        return None, "no token", None
    match = TOKEN_RE.match(token)
    if not match:
        return None, "malformed token", None
    public_id, secret = match.groups()
    client = McpClient.objects.filter(public_id=public_id).first()
    # Hash anyway, so an unknown id takes as long as a wrong secret.
    presented = hash_secret(secret)
    if client is None:
        return None, "unknown client", None
    if not hmac.compare_digest(client.secret_hash, presented):
        return None, "wrong secret", None
    now = now or timezone.now()
    if client.revoked_at is not None:
        return None, "revoked", client
    if client.expires_at <= now:
        return None, "expired", client
    return client, "", client


def touch(client, ip, now=None):
    """Record use, at most once a minute per client."""
    from .models import McpClient

    now = now or timezone.now()
    if client.last_used_at and (now - client.last_used_at).total_seconds() < LAST_USED_EVERY \
            and client.last_ip == ip:
        return
    McpClient.objects.filter(pk=client.pk).update(last_used_at=now, last_ip=ip)
    client.last_used_at, client.last_ip = now, ip
