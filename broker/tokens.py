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


def next_generation(app_id, current=None, *, image):
    """A token generation ``app_id`` never had, recorded as issued, for build ``image``, before it is
    returned. The only generator of generations. ``current`` (the generation it replaces) is accepted
    for the callers' common signature; a draw never depends on it.

    A generation identifies ONE build: ``image`` is the image digest the token is minted for (""
    when there is none yet). Any image change on a connector mints a new one, once per attempt, before
    the supervisor is asked for the build (``broker.services._mint_for_build``: update and rebuild; a
    rollback goes back to the generation minted for the build it restores); a swap the hub didn't drive
    (an older supervisor) is re-minted on admission (``appliances.bindings.admit_running``). A
    connector's own write commits only if its token's generation was minted for the image approved now
    (:func:`still_current`).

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
                IssuedGeneration.objects.create(app_id=app_id, generation=n, image=image or "")
        except IntegrityError:
            continue
        return n
    raise NoGeneration(f"no free token generation for {app_id}")


def image_of(app_id, generation):
    """The build ``app_id``'s ``generation`` was minted for ("" when unknown: an older image made it)."""
    if not generation:
        return ""
    return (IssuedGeneration.objects.filter(app_id=app_id, generation=generation)
            .values_list("image", flat=True).first() or "")


def build_of(install):
    """The build a new generation for ``install`` (same build: a rotation) is minted for: the admitted
    image, else the one staged for its first admission."""
    return install.admitted_image or install.pending_image or ""


def record(app_id, *generations):
    """Record ``generations`` of ``app_id`` as issued (idempotent): for ones an older image made, so one
    recorded here is ``legacy`` (a draw records its own when it is made)."""
    for g in generations:
        if g:
            try:
                with transaction.atomic():
                    IssuedGeneration.objects.get_or_create(app_id=app_id, generation=g,
                                                           defaults={"legacy": True})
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
    """A new generation for ``install``, minted for the build it runs (a rotation keeps the build).
    Returns ``(old, new)``; the caller writes it with :func:`switch_generation`."""
    return install.generation, next_generation(install.app_id, install.generation, image=build_of(install))


GENERATION_FIELDS = ("generation", "settings_pending", "previous_generation")
# Fields that move with an install's token generation, written only in the same write
# (:func:`switch_generation` ``also=``): Home Assistant access's swap and the generation it belongs to.
WITH_GENERATION = ("pending_access", "ha_generation")


def switch_generation(record, new, *, pending=True, previous=None, also=None):
    """THE writer of an existing install's token generation (a guard test keeps it the only one; a new row
    draws its first in ``AppInstall.save``). The caller holds the install's identity locks
    (``appliances.bindings.lock_identity``) in a transaction; ``new`` is a generation already recorded for
    the app (minted by :func:`next_generation`, or an existing one a rollback goes back to, which keeps the
    build it was minted for: nothing is minted or overwritten).

    ``pending`` (every change the app may not have seen yet): through ``settings_pending`` until the app is
    seen using ``new`` (:func:`confirm_token`). Meanwhile ``previous`` (default: the token the app runs
    now: the previous one while a change is pending already, else the current one) stays accepted for
    calls. ``pending=False`` only for a change the app never saw (one put back because it was never sent)
    or an app the hub doesn't run in a container (nothing to confirm it).

    This is the one place a generation changes, so a field that must move with it is written here, in
    the same write: ``also`` sets :data:`WITH_GENERATION` fields (HA access's swap: its fence, promotion
    or put-back). Without them, HA access bound to a generation (``ha_generation``) follows a new one
    that stands at once (nothing pending, no HA swap pending); a pending one gets it when it is
    confirmed (:func:`confirm_token`), so until then only the token the app runs has it."""
    extra = dict(also or {})
    unknown = set(extra) - set(WITH_GENERATION)
    if unknown:
        raise ValueError(f"not written with a generation: {sorted(unknown)}")
    if pending:
        if previous is None:
            previous = (record.previous_generation if record.settings_pending and record.previous_generation
                        else record.generation)
        if previous == new:
            pending, previous = False, None  # back on the token the app runs: nothing to confirm
    else:
        previous = None
    swap = extra["pending_access"] if "pending_access" in extra else record.pending_access
    if ("ha_generation" not in extra and not pending and not swap and record.ha_generation is not None
            and record.ha_generation != new):
        extra["ha_generation"] = new
    record.generation, record.settings_pending, record.previous_generation = new, bool(pending), previous
    for name, value in extra.items():
        setattr(record, name, value)
    record.save(update_fields=[*GENERATION_FIELDS, *extra, "updated"])
    return record


def copy_generation(dst, src):
    """Bring a caller's in-memory copy ``dst`` of an install up to date with ``src`` (a row written by
    :func:`switch_generation`), with the fields written with it. Writes nothing."""
    for name in (*GENERATION_FIELDS, *WITH_GENERATION):
        setattr(dst, name, getattr(src, name))
    return dst


def note_admitted(row, generation):
    """``generation`` is now the only token of install ``row`` (locked by the caller): when it was minted
    for the admitted build, a rollback to that build restores it, never one rotated away
    (``AdmittedBuild``)."""
    if row.admitted_image and minted_for(row, generation, row.admitted_image):
        from .models import AdmittedBuild

        AdmittedBuild.note(row, row.admitted_image, row.publisher, generation)


def token_for(install):
    return app_token(settings.SECRET_KEY, install.app_id, install.generation)


def token_id(app_id, generation):
    """A short, non-secret id of ``app_id``'s token for ``generation``: what
    the supervisor reports (``token_id``) for the token its container runs."""
    return hashlib.sha256(app_token(settings.SECRET_KEY, app_id, generation).encode()).hexdigest()[:16]


def fingerprint(token):
    """A one-way fingerprint of an app token, as the supervisor computes it for the container that
    answered a dispatch (``bdh_supervisor.driver.token_fingerprint``): the hub compares the two without
    the token leaving either side. "" for no token."""
    if not token:
        return ""
    return hashlib.sha256(b"bdh-token-fp:" + token.encode()).hexdigest()[:32]


def accepted_fingerprints(install, image=None):
    """The fingerprints of the tokens ``install`` may run now (:func:`signing_tokens`: the current one,
    and the one a pending change replaces), read from the row. With ``image``, only those whose
    generation was minted for that build (:func:`minted_for`)."""
    return {fingerprint(token) for token, generation in signing_tokens(install)
            if image is None or minted_for(install, generation, image)}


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


def confirm_token(install, generation, *, presented=False):
    """The app was seen using ``generation``'s token (it accepted a call signed
    with it, or signed one of its own): the pending change is in place, and
    the token it replaced stops working. Only if that is still the pending one.
    A supervisor's acknowledgement of the settings is not this: it may not
    have restarted the app yet.

    While an update swaps the app's Home Assistant access (``pending_access``
    for this generation), nothing is retired. Only the container itself
    presenting the new token on its own call to the broker (``presented``)
    is noted (``seen``): that is the activation evidence the swap's settle
    (broker.services.settle_ha_access) needs before it promotes the new
    access and retires the old token. A hub-to-app call it accepted is not
    (that is the hub's own signature, not the container's credential).
    Otherwise HA access, if bound to a generation, follows the token that
    is now the only one.

    Retiring a token changes the identity a connector's writes are committed
    against, so it takes the same locks every such change takes first
    (``appliances.bindings.lock_identity``: the install, its appliances, their
    bindings): a write that authenticated with the retired token either
    committed before, or is refused at its commit (``bindings.auth_ok``)."""
    from appliances.bindings import lock_identity

    done, fields = 0, {}
    with transaction.atomic():
        if not AppInstall.objects.filter(pk=install.pk, generation=generation, settings_pending=True).exists():
            return False
        # The guest list before the install (plan §2): this may run inside a manifest refresh's
        # transaction (remote.send_signed's token retry), which goes on to take the list for on_manifest;
        # taking it first here keeps every writer on the Settings order (GuestShares, then the install).
        from hub import guest_access

        guest_access.lock_list(by="token")
        row = lock_identity(install.pk)
        if row is None or row.generation != generation or not row.settings_pending:
            return False
        pending = row.pending_access
        if pending and pending.get("generation") == generation:
            if presented and not pending.get("seen"):
                row.pending_access = {**pending, "seen": True}
                row.save(update_fields=["pending_access"])
            return False
        fields = {"settings_pending": False, "previous_generation": None}
        if row.ha_generation is not None and not pending:
            fields["ha_generation"] = generation
        done = AppInstall.objects.filter(pk=install.pk, generation=generation, settings_pending=True).update(
            **fields)  # the previous one was recorded when drawn
        if done:
            # The admitted build now runs a new token of its own (a rotation, or its admission's): a
            # rollback to it restores this generation, never one rotated away.
            note_admitted(row, generation)
    if done and install.generation == generation:
        install.settings_pending, install.previous_generation = False, None
        if "ha_generation" in fields:
            install.ha_generation = generation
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
        # Which container's token this is: Home Assistant access is bound to
        # it during an update (broker.ha_policy.grants_for_call); and who this
        # request is from, to the write that commits it (appliances:
        # bindings.auth_ok): the generation and fingerprint of the token it was signed with.
        found.auth_generation = found.generation if current else found.previous_generation
        found.auth = (found.auth_generation, fingerprint(token))
    if found is not None and current and found.settings_pending:
        # The app signs with its new token: it runs it, so the change is
        # confirmed and the one it replaced retired (#505).
        confirm_token(found, found.generation, presented=True)
    return found


def still_current(install_id, auth, build=True):
    """Whether ``auth`` (``(generation, fingerprint)`` from :func:`authenticate`) is still a token
    install ``install_id`` may run, AND that generation was minted for the build approved for it now
    (:func:`minted_for`): a token identifies one build, so a request signed before a rebuild is never
    committed as the new build's (``build=False`` leaves that out, to tell the two refusals apart).
    Read from the row now. The caller holds a lock that serialises it with
    :func:`confirm_token`, rotations and admissions (an active binding of the install)."""
    if not auth or len(auth) != 2 or not auth[0] or not auth[1]:
        return False
    row = AppInstall.objects.filter(pk=install_id).first()
    if row is None or not row.enabled:
        return False
    if not any(g == auth[0] and hmac.compare_digest(fingerprint(t), auth[1]) for t, g in signing_tokens(row)):
        return False
    return minted_for(row, auth[0]) if build else True


def approved_build(row):
    """The build install ``row`` is approved to run: "" for an app the hub doesn't run in a container,
    None when none is (held, disabled)."""
    from appliances.bindings import _ticket_image

    return _ticket_image(row.runtime, row.enabled, row.manifest_image, row.admitted_image)


def minted_for(row, generation, image=None):
    """Whether ``generation`` of install ``row`` was minted for ``image`` (default: the build approved
    for it now, :func:`approved_build`). Always true for an app the hub doesn't run in a container."""
    from .services import _same_build

    build = approved_build(row) if image is None else image
    if build is None:
        return False
    if build == "" and not row.is_container:
        return True
    return _same_build(image_of(row.app_id, generation), build)
