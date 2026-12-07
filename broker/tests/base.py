"""Shared fixtures for the broker tests."""
import copy
import itertools
from unittest.mock import patch

from broker import events_bridge, lifecycle, remote, visitor
from broker.models import AppInstall
from broker.ratelimit import limiter
from broker import tokens
from broker.tokens import token_for

MANIFEST = {
    "id": "cams",
    "name": "Cameras",
    "version": "1.2.0",
    "tiles": [
        {"title": "Cameras", "url": "/cameras/", "url_name": "cameras:index", "icon": "cams/icon.png",
         "section": "lodge", "subtitle": "Live", "order": 5, "modes": ["admin", "guest"]},
        {"title": "Not a tile", "url": "//evil.example/", "url_name": "x", "icon": "", "section": "lodge"},
    ],
    "hooks": ["status", "shortcuts", "run_shortcut", "run_action"],
    "settings": [
        {"key": "grid", "label": "Grid size", "type": "int", "default": 2, "help": "", "minimum": 1,
         "maximum": 4, "unit": "", "choices": None, "dynamic_choices": False},
        {"key": "speaker", "label": "Speaker", "type": "choice", "default": "", "help": "",
         "minimum": None, "maximum": None, "unit": "", "choices": None, "dynamic_choices": True},
    ],
    "settings_pages": [{"title": "Camera setup", "url": "/cameras/setup/", "subtitle": "", "icon": "fas fa-video"}],
    "stat_keys": [],
    "provides": [],
    "permissions": ["ha.read:sensor.*", "ha.call:light.turn_on", "alerts", "events.subscribe:ha/state/sensor/#"],
}


def G(n):
    """The n-th generation drawn under :func:sequential_generations (1-based)."""
    return tokens.GENERATION_MIN + n - 1


def sequential_generations(test):
    """Token generations drawn in order (G(1), G(2), ...) instead of at random, for the rest of `test`."""
    counter = itertools.count()
    patcher = patch.object(tokens, "randbelow", lambda bound: next(counter))
    patcher.start()
    test.addCleanup(patcher.stop)


def skip_sleep(test):
    """``broker.services`` waits without sleeping for the rest of ``test``, but its clock moves on by
    each wait: a wait bounded by a deadline (``wait_installed`` riding out a supervisor that stays
    down) still ends at its deadline, at once, instead of spinning for the real timeout."""
    import time as real_time
    import types

    from broker import services

    offset = [0.0]

    def sleep(seconds):
        offset[0] += max(0.0, seconds)

    clock = types.SimpleNamespace(monotonic=lambda: real_time.monotonic() + offset[0], sleep=sleep)
    for name, value in (("sleep", sleep), ("time", clock)):
        patcher = patch.object(services, name, value)
        patcher.start()
        test.addCleanup(patcher.stop)


def save_all(install):
    """Save every field of an existing ``install``: tests set up rows this way;
    the hub itself never does (``AppInstall.save`` needs ``update_fields``)."""
    install.save(update_fields=[f.name for f in install._meta.concrete_fields if not f.primary_key])


def manifest(**changes):
    out = copy.deepcopy(MANIFEST)
    out.update(changes)
    return out


def make_install(app_id="cams", grants=None, requested=None, upstream="http://127.0.0.1:9201", **kw):
    m = kw.pop("manifest") if "manifest" in kw else manifest(id=app_id)
    requested = list((m or {}).get("permissions") or ()) if requested is None else requested
    if kw.get("runtime") == AppInstall.CONTAINER and kw.get("manifest_fetched_at") and m:
        kw.setdefault("manifest_image", TEST_IMAGE)  # fetched from the image the supervisor runs (see below)
    return AppInstall.objects.create(
        app_id=app_id, upstream=upstream, manifest=m, requested_permissions=requested,
        granted_permissions=list(requested if grants is None else grants), **kw)


def open_to_guests(test, *app_ids):
    """For suites about something else: guests may use ``app_ids`` (every app
    when none are named) as if shared and verified. Guest access itself is
    tested in ``hub/tests/test_guest_access.py`` and ``broker/tests/test_guest_gate.py``."""
    from unittest.mock import patch

    from hub import guest_access

    real = guest_access.guest_can_use
    patcher = patch.object(guest_access, "guest_can_use",
                           lambda app_id: (not app_ids or app_id in app_ids) or real(app_id))
    patcher.start()
    test.addCleanup(patcher.stop)


TEST_IMAGE = "img-test"


def admit(record, image, **fields):
    """For suites about something else: the hub admitted ``image`` for ``record`` (with ``fields``), as
    an install made for that build is: the generations it holds are minted for ``image`` (a token
    identifies one build, ``tokens.minted_for``). Returns the refreshed row."""
    from broker.models import AppInstall, IssuedGeneration

    AppInstall.objects.filter(pk=record.pk).update(admitted_image=image, **fields)
    record.refresh_from_db()
    for g in {record.generation, record.previous_generation} - {None, 0}:
        IssuedGeneration.objects.update_or_create(app_id=record.app_id, generation=g, defaults={"image": image})
    return record


def supervisor_runs_installs(test):
    """For suites about something else: the supervisor is up and runs each
    enabled catalog install at its version, from the image its manifest was
    verified against (``manifest_image``; give guest-usable rows
    :data:`TEST_IMAGE`). Without a supervisor guests get no catalog app at all
    (fail closed); that and the verification itself are tested in
    ``hub/tests/test_guest_access.py``."""
    from unittest.mock import patch

    from hub import guest_access

    def views():
        # Hooks run on worker threads, whose DB connection can't see this
        # test's uncommitted rows: use the installs the broker has loaded.
        rows = {row.app_id: row for row in remote._installs.values() if row.is_container and row.enabled}
        if not rows:
            rows = {row.app_id: row for row in AppInstall.objects.filter(runtime=AppInstall.CONTAINER, enabled=True)}
        return {row.app_id: {"app_id": row.app_id, "status": "installed", "installed_version": row.version,
                             "image": row.manifest_image or "", "upgrade_stage": None} for row in rows.values()}

    patcher = patch.object(guest_access, "supervisor_views", views)
    patcher.start()
    test.addCleanup(patcher.stop)


def auth(install):
    return f"Bearer {token_for(install)}"


def reset_broker():
    from broker import supervisor

    supervisor.forget_capabilities()
    remote.installs_changed()
    remote.forget_retries()
    lifecycle.reset()
    events_bridge.reset()
    limiter.reset()
    visitor.clear()

def start_logging(day):
    """The hub in log mode since ``day`` (a date, noon UTC): the gate's
    window starts there."""
    import datetime

    from broker.models import HaPolicyState

    since = datetime.datetime.combine(day, datetime.time(12), tzinfo=datetime.timezone.utc)
    HaPolicyState.objects.update_or_create(pk=1, defaults={"mode": "log", "log_since": since})
