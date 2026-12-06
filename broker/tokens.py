"""App tokens: derived from SECRET_KEY, so the hub stores only a generation."""
import hashlib
import hmac
import secrets

from bdh_sdk.identity import app_token
from django.conf import settings
from django.db import IntegrityError, transaction

from .models import AppInstall, IssuedGeneration, is_reserved

# Generations are drawn at random from this range. It starts above any generation an install made
# before this rule could have reached (they started at 1 and rotated by +1), and ends at the column's
# limit (a Postgres integer), so a draw never overflows.
GENERATION_MIN = 2 ** 24
GENERATION_MAX = 2 ** 31 - 1
DRAWS = 64

# Tests replace this.
randbelow = secrets.randbelow


class NoGeneration(RuntimeError):
    """No free generation after :data:`DRAWS` draws (never in practice)."""


def _draw():
    return GENERATION_MIN + randbelow(GENERATION_MAX - GENERATION_MIN + 1)


def reserve_generation(app_id):
    """A token generation ``app_id`` never had, recorded as issued before it is returned. The only
    generator of generations.

    One rule for every path that makes a token (a new install row, a rotation by the services or the
    CLI, with or without a change pending): the draw is inserted into ``IssuedGeneration``, whose
    ``(app_id, generation)`` is unique, in a savepoint. A collision (with any generation issued before,
    including ones rotated away from long ago, or a concurrent draw) rolls the savepoint back and draws
    again. Two writers can never both get one generation, and nothing has to remember to retire one
    later (a confirmation, a put-back or an uninstall that is interrupted loses nothing). Generations
    the install row holds that an older hub image made (unrecorded) are recorded first."""
    _record_held(app_id)
    for _ in range(DRAWS):
        n = _draw()
        if not GENERATION_MIN <= n <= GENERATION_MAX:
            continue
        try:
            with transaction.atomic():
                IssuedGeneration.objects.create(app_id=app_id, generation=n)
        except IntegrityError:
            continue
        return n
    raise NoGeneration(f"no free token generation for {app_id}")


def record(app_id, *generations):
    """Record ``generations`` of ``app_id`` as issued (idempotent): for ones an older image made."""
    for g in generations:
        if g:
            try:
                with transaction.atomic():
                    IssuedGeneration.objects.get_or_create(app_id=app_id, generation=g)
            except IntegrityError:
                pass  # recorded meanwhile


def _record_held(app_id):
    for gen, prev in AppInstall.objects.filter(app_id=app_id).values_list("generation", "previous_generation"):
        record(app_id, gen, prev)


def record_install(install):
    """Before ``install``'s row is deleted: its generations stay issued (each was recorded when drawn;
    this covers ones an older image made)."""
    record(install.app_id, install.generation, install.previous_generation)


def rotate(install):
    """A new generation for ``install`` (the caller holds its lease or row lock and saves it).
    Returns ``(old, new)``. While a change is pending the caller keeps ``previous_generation`` (the one
    the app runs): the one replaced was recorded when drawn, so it is never issued again."""
    return install.generation, reserve_generation(install.app_id)


def token_for(install):
    return app_token(settings.SECRET_KEY, install.app_id, install.generation)


def fingerprint(token):
    """A one-way fingerprint of an app token, as the supervisor computes it for the container that
    answered a dispatch (``bdh_supervisor.driver.token_fingerprint``): the hub compares the two without
    the token leaving either side. "" for no token."""
    if not token:
        return ""
    return hashlib.sha256(b"bdh-token-fp:" + token.encode()).hexdigest()[:32]


def accepted_fingerprints(install):
    """The fingerprints of the tokens ``install`` may run now (:func:`signing_tokens`: the current one,
    and the one a pending change replaces), read from the row."""
    return {fingerprint(token) for token, _generation in signing_tokens(install)}


def previous_token(install):
    """The token a pending change replaces (#505): still accepted until the
    change is confirmed, so the app isn't locked out meanwhile; "" otherwise."""
    if not install.settings_pending or not install.previous_generation:
        return ""
    return app_token(settings.SECRET_KEY, install.app_id, install.previous_generation)


def signing_tokens(install):
    """``[(token, generation), ...]`` to sign a hub→app call with, in order (#505).

    While a token change is pending the app may still run the previous token,
    so that is tried first and the new one once after an auth refusal
    (:func:`confirm_token`). Read from the row, not the cached install: a
    change made in another process is seen at once.
    """
    pk = getattr(install, "pk", None)
    row = (AppInstall.objects.filter(pk=pk)
           .values("generation", "settings_pending", "previous_generation").first()) if pk else None
    if row is None:
        row = {"generation": install.generation,
               "settings_pending": getattr(install, "settings_pending", False),
               "previous_generation": getattr(install, "previous_generation", None)}
    new = (app_token(settings.SECRET_KEY, install.app_id, row["generation"]), row["generation"])
    previous = row["previous_generation"]
    if row["settings_pending"] and previous:
        return [(app_token(settings.SECRET_KEY, install.app_id, previous), previous), new]
    return [new]


def confirm_token(install, generation):
    """The app was seen using ``generation``'s token (it accepted a call signed
    with it, or signed one of its own): the pending change is in place, and
    the token it replaced stops working. Only if that is still the pending one.
    A supervisor's acknowledgement of the settings is not this: it may not
    have restarted the app yet.

    Retiring a token changes the identity a connector's writes are committed
    against, so it takes the same locks every such change takes first
    (``appliances.bindings.lock_identity``: the install, its appliances, their
    bindings): a write that authenticated with the retired token either
    committed before, or is refused at its commit (``bindings.auth_ok``)."""
    from appliances.bindings import lock_identity

    with transaction.atomic():
        if not AppInstall.objects.filter(pk=install.pk, generation=generation, settings_pending=True).exists():
            return False
        lock_identity(install.pk)
        done = AppInstall.objects.filter(pk=install.pk, generation=generation, settings_pending=True).update(
            settings_pending=False, previous_generation=None)  # the previous one was recorded when drawn
    if done and install.generation == generation:
        install.settings_pending, install.previous_generation = False, None
    return bool(done)


def bearer(header):
    scheme, _, token = (header or "").partition(" ")
    return token.strip() if scheme.lower() == "bearer" else ""


def authenticate(token):
    """The enabled install ``token`` belongs to, or None.

    The SDK's client sends only the token, so every enabled app is checked
    (there are a handful), each with a constant-time compare. While a token
    change is pending, the token it replaces is accepted too (#505).
    """
    if not token:
        return None
    found, current = None, False
    for install in AppInstall.objects.filter(enabled=True):
        if is_reserved(install.app_id):
            continue
        if hmac.compare_digest(token_for(install), token):
            found, current = install, True
        previous = previous_token(install)
        if previous and hmac.compare_digest(previous, token):
            found, current = install, False
    if found is not None:
        # Who this request is from, to the write that commits it (appliances: bindings.auth_ok): the
        # generation and fingerprint of the token it was signed with.
        found.auth = (found.generation if current else found.previous_generation, fingerprint(token))
    if found is not None and current and found.settings_pending:
        # The app signs with its new token: it runs it, so the change is
        # confirmed and the one it replaced retired (#505).
        confirm_token(found, found.generation)
    return found


def still_current(install_id, auth):
    """Whether ``auth`` (``(generation, fingerprint)`` from :func:`authenticate`) is still a token
    install ``install_id`` may run, read from its row now. The caller holds a lock that serialises it
    with :func:`confirm_token` and rotations (an active binding of the install)."""
    if not auth or len(auth) != 2 or not auth[0] or not auth[1]:
        return False
    row = AppInstall.objects.filter(pk=install_id).first()
    if row is None or not row.enabled:
        return False
    return any(g == auth[0] and hmac.compare_digest(fingerprint(t), auth[1]) for t, g in signing_tokens(row))
