"""App shares: files a provider app publishes for the apps an admin granted.

A share is declared in the provider's manifest (``shares``) and published as
immutable revisions, each one main file plus image attachments, stored as
blobs in the database. Consumers read it with ``shares.open`` once the admin
has granted them (Settings → Apps → <provider> → Sharing). See the broker ops
in broker/rpc.py and the attachment view in broker/views.py.

A share that declares a ``contract`` (broker/contracts) is a typed dataset: an
``application/json`` main file validated against the contract when published,
only by its allowed providers, and read by every app granted the permission
``reads:<contract>``. Those are never authorised through ``ShareGrant``.
"""
import base64
import hashlib
import io
import json
import logging
import re
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.utils import timezone

from . import catalog, contracts
from .models import AppInstall, ShareBlob, ShareGrant, ShareRevision

log = logging.getLogger(__name__)

NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
MIME_RE = re.compile(r"[a-z]+/[a-z0-9.+-]+")
KEY_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}")
SHA_RE = re.compile(r"[0-9a-f]{64}")
MAX_TITLE = 80

MAX_BLOB = 6 * 1024 * 1024
MAX_CALENDAR = 2 * 1024 * 1024
QUOTA = 50 * 1024 * 1024
MAX_MISSING = 500
MAX_ATTACHMENTS = 200
MAX_SIDE = 4096
MAX_PIXELS = 16 * 1024 * 1024
KEEP = 2
PENDING_FOR = timedelta(hours=1)

CALENDAR = "text/calendar"
JSON = "application/json"
IMAGES = {"image/jpeg": "JPEG", "image/png": "PNG", "image/webp": "WEBP"}
TYPES = frozenset({CALENDAR, JSON, *IMAGES})
# At most one publish of a contract share per this long (the SDK coalesces).
PUBLISH_EVERY = timedelta(seconds=60)


class ShareError(Exception):
    """Carries an OpError code (``invalid``, ``too_large``, ...)."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def attachment_path(sha):
    return f"/apps/_share/{sha}"


# --- manifests -------------------------------------------------------------------

def declared(manifest):
    """The valid ``shares`` in ``manifest`` (older SDKs send none); bad entries
    are skipped rather than breaking the app."""
    out, seen = [], set()
    entries = (manifest or {}).get("shares") if isinstance(manifest, dict) else None
    if not isinstance(entries, list):
        return out
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name, mime, title = entry.get("name"), entry.get("type"), entry.get("title")
        contract = entry.get("contract")
        if (not isinstance(name, str) or not NAME_RE.fullmatch(name) or name in seen
                or not isinstance(mime, str) or not MIME_RE.fullmatch(mime)
                or not isinstance(title, str) or not 1 <= len(title) <= MAX_TITLE):
            continue
        # Contract shares are JSON, and JSON only travels in contract shares.
        if contract is not None and (not isinstance(contract, str) or not contracts.ID_RE.match(contract)):
            continue
        if (contract is None) == (mime == JSON):
            continue
        seen.add(name)
        out.append({"name": name, "type": mime, "title": title, "contract": contract})
    return out


def reads(manifest):
    entries = (manifest or {}).get("reads") if isinstance(manifest, dict) else None
    if not isinstance(entries, list):
        return set()
    return {m for m in entries if isinstance(m, str) and MIME_RE.fullmatch(m)}


def declaration(install, name):
    for share in declared(install.manifest if install else None):
        if share["name"] == name:
            return share
    return None


# --- blobs -------------------------------------------------------------------------

def _check_image(mime, data):
    """``(width, height)`` if ``data`` really is a ``mime`` image of a sane size."""
    from PIL import Image, UnidentifiedImageError

    try:
        with Image.open(io.BytesIO(data)) as img:
            fmt, (width, height) = img.format, img.size
            if fmt != IMAGES[mime]:
                raise ShareError("invalid", f"data is not {mime}")
            if width > MAX_SIDE or height > MAX_SIDE or width * height > MAX_PIXELS:
                raise ShareError("invalid", f"image is {width}x{height}; at most {MAX_SIDE} a side "
                                            f"and {MAX_PIXELS} pixels")
            img.verify()
        with Image.open(io.BytesIO(data)) as img:
            img.load()
    except ShareError:
        raise
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError, Image.DecompressionBombError) as exc:
        raise ShareError("invalid", f"not a valid {mime} image: {exc}") from None
    return width, height


def used(owner):
    return ShareBlob.objects.filter(owner=owner).aggregate(n=Sum("size"))["n"] or 0


def missing(owner, hashes):
    if (not isinstance(hashes, list) or len(hashes) > MAX_MISSING
            or not all(isinstance(h, str) and SHA_RE.fullmatch(h) for h in hashes)):
        raise ShareError("invalid", f"sha256 must be a list of at most {MAX_MISSING} hex digests")
    have = set(ShareBlob.objects.filter(owner=owner, sha256__in=hashes).values_list("sha256", flat=True))
    return [h for h in dict.fromkeys(hashes) if h not in have]


def put_blob(owner, mime, data):
    """Store ``data`` for ``owner``; returns its sha256."""
    if mime not in TYPES:
        raise ShareError("invalid", f"unsupported type {mime!r}")
    if len(data) > MAX_BLOB:
        raise ShareError("too_large", f"blobs are at most {MAX_BLOB} bytes")
    sha = hashlib.sha256(data).hexdigest()
    stored = ShareBlob.objects.filter(owner=owner, sha256=sha).values_list("mime", flat=True).first()
    if stored == mime:
        return sha
    if stored:
        raise ShareError("invalid", f"already stored as {stored}")
    width = height = None
    if mime == JSON:
        if len(data) > contracts.MAX_BYTES:
            raise ShareError("too_large", f"application/json is at most {contracts.MAX_BYTES} bytes")
        try:
            json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise ShareError("invalid", "application/json must be valid UTF-8 JSON") from None
    elif mime == CALENDAR:
        if len(data) > MAX_CALENDAR:
            raise ShareError("too_large", f"text/calendar is at most {MAX_CALENDAR} bytes")
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            raise ShareError("invalid", "text/calendar must be UTF-8") from None
    else:
        width, height = _check_image(mime, data)
    if used(owner) + len(data) > QUOTA:
        gc()
        if used(owner) + len(data) > QUOTA:
            raise ShareError("too_large", f"shares of {owner} would exceed {QUOTA // (1024 * 1024)} MB")
    try:
        with transaction.atomic():
            ShareBlob.objects.create(sha256=sha, owner=owner, mime=mime, size=len(data), data=data,
                                     width=width, height=height)
    except IntegrityError:
        pass  # the same bytes arrived concurrently
    return sha


# --- revisions ------------------------------------------------------------------

def latest(provider, name):
    return ShareRevision.objects.filter(provider=provider, name=name).order_by("-revision").first()


def publish(install, name, main, attachments, expected_revision):
    """Publish a new revision of ``install``'s share ``name``; returns its number.
    Notifies the provider and granted consumers, then collects garbage, after commit."""
    from . import events_bridge

    if not isinstance(name, str):
        raise ShareError("invalid", "name must be a string")
    share = declaration(install, name)
    if share is None:
        raise ShareError("invalid", f"share {name!r} isn't declared in the app's manifest")
    if not isinstance(main, str) or not SHA_RE.fullmatch(main):
        raise ShareError("invalid", "main must be a sha256 hex digest")
    if attachments is None:
        attachments = {}
    if not isinstance(attachments, dict):
        raise ShareError("invalid", "attachments must be an object")
    if len(attachments) > MAX_ATTACHMENTS:
        raise ShareError("invalid", f"at most {MAX_ATTACHMENTS} attachments")
    contract = None
    if share["contract"]:
        contract = contracts.get(share["contract"])
        if contract is None:
            raise ShareError("invalid", f"this hub has no contract {share['contract']}")
        # The publisher is whoever the install token says, never the payload.
        if not contract.allows(install.app_id):
            raise ShareError("forbidden", f"{install.app_id} isn't an allowed provider of {contract.id}")
        if attachments:
            raise ShareError("invalid", "contract shares have no attachments")
    for key, sha in attachments.items():
        if not KEY_RE.fullmatch(key):
            raise ShareError("invalid", f"bad attachment key {key!r}")
        if not isinstance(sha, str) or not SHA_RE.fullmatch(sha):
            raise ShareError("invalid", f"attachment {key!r} must be a sha256 hex digest")
    if expected_revision is not None and (isinstance(expected_revision, bool)
                                          or not isinstance(expected_revision, int)):
        raise ShareError("invalid", "expected_revision must be an integer or null")
    owner = install.app_id
    if contract is not None:
        last = latest(owner, name)
        if last is not None and last.created > timezone.now() - PUBLISH_EVERY:
            raise ShareError("rate_limited", f"{name} was published less than "
                                             f"{int(PUBLISH_EVERY.total_seconds())} s ago")
    try:
        with transaction.atomic():
            wanted = {main, *attachments.values()}
            # Locked so a concurrent gc() can't delete them under this revision.
            blobs = {b.sha256: b for b in ShareBlob.objects.select_for_update()
                     .filter(owner=owner, sha256__in=wanted).only("id", "sha256", "mime")}
            blob = blobs.get(main)
            if blob is None or blob.mime != share["type"]:
                raise ShareError("invalid", f"main must be one of your own {share['type']} blobs")
            if contract is not None:
                try:
                    contracts.check(contract, bytes(blob.data))
                except ValueError as exc:
                    raise ShareError("invalid", f"doesn't match {contract.id}: {exc}") from None
            for key, sha in attachments.items():
                att = blobs.get(sha)
                if att is None or att.mime not in IMAGES:
                    raise ShareError("invalid", f"attachment {key!r} must be one of your own image blobs")
            current = latest(owner, name)
            number = current.revision if current else 0
            if expected_revision is not None and expected_revision != number:
                raise ShareError("invalid", f"conflict: the share is at revision {number}, "
                                            f"not {expected_revision}")
            row = ShareRevision.objects.create(provider=owner, name=name, revision=number + 1, main_sha=blob,
                                               attachments=dict(attachments))
    except IntegrityError:
        raise ShareError("invalid", "conflict: another publish of this share won") from None
    revision = number + 1

    def after():
        try:
            if contract is not None:
                recipients = [owner, *readers(contract, owner)]
                events_bridge.notify_share(owner, name, revision, recipients, contract.id, row.pk)
            else:
                recipients = [owner, *ShareGrant.objects.filter(provider=owner, name=name)
                              .exclude(consumer=owner).values_list("consumer", flat=True)]
                events_bridge.notify_share(owner, name, revision, recipients)
        except Exception:
            log.exception("couldn't notify consumers of %s/%s", owner, name)
        try:
            gc()
        except Exception:
            log.exception("share gc failed")

    transaction.on_commit(after)
    return revision


def granted(consumer, provider, name):
    return ShareGrant.objects.filter(consumer=consumer, provider=provider, name=name).exists()


def _installs():
    return {i.app_id: i for i in AppInstall.objects.all()}


def may_read(consumer, provider, share):
    """Whether install ``consumer`` may read ``provider``'s contract ``share``:
    it holds ``reads:<contract>`` and ``provider`` is an allowed provider."""
    contract = contracts.get(share.get("contract")) if share else None
    return (contract is not None and contract.allows(provider)
            and contract.id in contracts.readable(consumer))


def readers(contract, provider, installs=None):
    """The installed apps (but ``provider``) that may read ``provider``'s ``contract``."""
    if not contract.allows(provider):
        return []
    installs = _installs() if installs is None else installs
    return sorted(app_id for app_id, i in installs.items()
                  if app_id != provider and contract.id in contracts.readable(i))


def reads_changed(app_id, before):
    """Tell ``app_id`` about the contract shares it gained or lost (``before`` is
    its :func:`contracts.readable` set before the change), so a running app
    reacts to an approval or a revoke now instead of at its next wake."""
    from . import events_bridge

    installs = _installs()
    install = installs.get(app_id)
    changed = set(before) ^ contracts.readable(install)
    if install is None or not changed:
        return
    for provider, other in installs.items():
        if provider == app_id:
            continue
        for share in declared(other.manifest):
            contract = contracts.get(share.get("contract"))
            if contract is None or contract.id not in changed or not contract.allows(provider):
                continue
            row = latest(provider, share["name"])
            if row is not None:
                events_bridge.notify_share(provider, share["name"], row.revision, [app_id], contract.id, row.pk)


def _contract_pairs(install, installs):
    """``(provider, name)`` of every contract share ``install`` may read."""
    wanted = contracts.readable(install)
    if not wanted:
        return set()
    out = set()
    for provider, other in installs.items():
        if provider == install.app_id:
            continue
        for share in declared(other.manifest):
            if share["contract"] in wanted and may_read(install, provider, share):
                out.add((provider, share["name"]))
    return out


def list_for(install):
    """The caller's own shares, the file shares granted to it and the contract
    datasets its ``reads:`` permissions cover."""
    installs = _installs()
    pairs = {(install.app_id, s["name"]) for s in declared(install.manifest)}
    pairs |= set(ShareGrant.objects.filter(consumer=install.app_id).values_list("provider", "name"))
    pairs |= _contract_pairs(install, installs)
    out = []
    for provider, name in sorted(pairs):
        share = declaration(installs.get(provider), name)
        if share is None:
            continue
        # A ShareGrant never authorises a contract share.
        if share["contract"] and provider != install.app_id and not may_read(install, provider, share):
            continue
        rev = latest(provider, name)
        out.append({"provider": provider, "provider_title": catalog.display_name(installs[provider]),
                    "name": name, "title": share["title"], "type": share["type"],
                    "contract": share["contract"], "revision": rev.revision if rev else 0,
                    "rev": rev.pk if rev else 0, "updated": rev.created if rev else None})
    return out


def _token(value, name):
    if value is not None and (isinstance(value, bool) or not isinstance(value, int)):
        raise ShareError("invalid", f"{name} must be an integer or null")


def open_share(install, provider, name, if_revision, if_rev=None):
    if not isinstance(provider, str) or not isinstance(name, str):
        raise ShareError("invalid", "provider and name must be strings")
    _token(if_revision, "if_revision")
    _token(if_rev, "if_rev")
    share = declaration(AppInstall.objects.filter(app_id=provider).first(), name)
    if provider != install.app_id:
        if share is not None and share["contract"]:
            allowed = may_read(install, provider, share)
        else:
            # Gone providers answer not_found to apps that could read datasets at all.
            allowed = granted(install.app_id, provider, name) or (share is None and contracts.readable(install))
        if not allowed:
            raise ShareError("forbidden", f"{provider}/{name} isn't shared with {install.app_id}")
    rev = latest(provider, name) if share else None
    if rev is None:
        raise ShareError("not_found", f"no share {provider}/{name}")
    if if_rev == rev.pk or (if_rev is None and if_revision == rev.revision):
        return {"revision": rev.revision, "rev": rev.pk, "not_modified": True}
    return {"revision": rev.revision, "rev": rev.pk, "type": share["type"], "title": share["title"],
            "contract": share["contract"],
            "data_b64": base64.b64encode(bytes(rev.main_sha.data)).decode("ascii"),
            "attachments": {k: attachment_path(sha) for k, sha in (rev.attachments or {}).items()}}


def _audience(provider, name, installs):
    """The installed apps that may see ``provider``'s share ``name``: the
    provider and the consumers granted that very name."""
    consumers = ShareGrant.objects.filter(provider=provider, name=name).values_list("consumer", flat=True)
    return [provider] + sorted(c for c in set(consumers) if c in installs and c != provider)


def blob_for(sha, who):
    """``(blob, guest_capable)`` for the image ``sha`` if ``who`` (a
    :class:`hub.guest_access.Principal`) may see it, else None (#470).

    A request is served only through an authorising ``(provider, name)``:
    the provider owns an image blob ``sha`` (bytes shared by two providers are
    two candidates), still declares ``name`` as a non-contract share, and the
    **latest** revision of it lists ``sha`` as an attachment. Its audience is
    the provider plus the consumers granted ``name``; ``who`` must be allowed
    to use one of them (guest_access). ``guest_capable`` says a guest could
    use one too, so the response may be revalidated from a private cache.

    Everything but guest_access's short cache (``CACHE_TTL``) is read live,
    so a revoke applies to new requests within that. Never wakes an app.
    The blob's ``data`` is deferred (a 304 doesn't need it)."""
    from hub import guest_access

    if not isinstance(sha, str) or not SHA_RE.fullmatch(sha):
        return None
    rows = {b.owner: b for b in ShareBlob.objects.filter(sha256=sha, mime__in=list(IMAGES)).defer("data")}
    if not rows:
        return None
    installs = {i.app_id: i for i in AppInstall.objects.filter(app_id__in=list(rows))}
    every = set(AppInstall.objects.values_list("app_id", flat=True))
    found = None
    for provider in sorted(rows):
        install = installs.get(provider)
        if install is None:
            continue
        for share in declared(install.manifest):
            if share["contract"] is not None:
                continue
            rev = latest(provider, share["name"])
            if rev is None or sha not in (rev.attachments or {}).values():
                continue
            audience = _audience(provider, share["name"], every)
            # Only catalog installs count for guests: an install whose id
            # collides with an in-process app doesn't inherit its access.
            guest_ok = [a for a in audience if guest_access.catalog_guest_can_use(a)]
            if not (who.admin or guest_ok):
                continue
            if guest_ok:
                return rows[provider], True
            found = found or (rows[provider], False)
    return found


# --- garbage collection and cleanup ----------------------------------------------

def _referenced():
    """``(main blob ids, {(owner, sha)})`` that kept revisions use."""
    mains, atts = set(), set()
    for main_id, provider, attachments in ShareRevision.objects.values_list("main_sha_id", "provider", "attachments"):
        mains.add(main_id)
        atts.update((provider, sha) for sha in (attachments or {}).values() if isinstance(sha, str))
    return mains, atts


def gc(now=None):
    """Drop revisions older than the previous one, then blobs no kept revision
    uses that are older than an hour (younger ones may be a publish in progress).
    Returns ``(revisions, blobs)`` deleted."""
    now = now or timezone.now()
    revisions = 0
    keys = ShareRevision.objects.values_list("provider", "name").distinct()
    for provider, name in keys:
        keep = list(ShareRevision.objects.filter(provider=provider, name=name)
                    .order_by("-revision").values_list("revision", flat=True)[:KEEP])
        if keep:
            revisions += ShareRevision.objects.filter(provider=provider, name=name,
                                                      revision__lt=min(keep)).delete()[0]
    blobs = 0
    with transaction.atomic():
        candidates = list(ShareBlob.objects.select_for_update(skip_locked=True)
                          .filter(created__lt=now - PENDING_FOR).values_list("id", "owner", "sha256"))
        if candidates:
            # Read after locking, so a publish that committed meanwhile counts.
            mains, atts = _referenced()
            doomed = [pk for pk, owner, sha in candidates if pk not in mains and (owner, sha) not in atts]
            if doomed:
                blobs = ShareBlob.objects.filter(id__in=doomed).only("id").delete()[0]
    if revisions or blobs:
        log.info("share gc: %d revisions, %d blobs", revisions, blobs)
    return revisions, blobs


def forget(app_id):
    """``app_id`` was uninstalled: drop its shares (as provider) and grants."""
    with transaction.atomic():
        ShareRevision.objects.filter(provider=app_id).delete()
        ShareBlob.objects.filter(owner=app_id).only("id").delete()
        ShareGrant.objects.filter(provider=app_id).delete()
        ShareGrant.objects.filter(consumer=app_id).delete()


def installs_deleted(sender, instance, **kwargs):
    try:
        forget(instance.app_id)
    except Exception:
        log.exception("couldn't clean up the shares of %s", instance.app_id)
