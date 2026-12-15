"""Verify apps' manifests against the images they run (#469).

Guests only see a shared app while its stored manifest was fetched from the
image the supervisor runs now (``hub.guest_access``), and until then the hub
holds the app (``broker.remote.dispatchable``): no home shortcut, status line
or setting choice of it is shown. After an update or a rebuild an app waits
for that; this fetches the manifest again for each one waiting
(``guest_access.needs_verify``). A running app is checked on every pass; a
stopped one when it next starts (``broker.remote.verify_later``).

``--wake-legacy`` (once, shortly after the hub starts) also starts the shared
apps that were never verified (from the guest list's migration, R-4) one at a
time, so on-demand apps don't stay hidden from guests until someone opens them
as an admin; each goes back to sleep on its own when idle. A guest's request
never wakes an app to verify it. ``--wake`` starts every app waiting.

``--wake-idle`` (every pass) starts at most one stopped on-demand app that is
waiting, and only while the supervisor has it idle (``if_desired="idle"``: an
admin's stop or a crash backoff stands). Without it an app the supervisor
rebuilt while it slept stayed held, its home shortcuts gone, until someone
opened it (bdh-app-announcements#13).

- **The start, then the check.** The hub asks the supervisor for the start
  itself (one conditional start, never a second one from the transport's
  retry), then fetches the manifest without waking. An app someone started
  meanwhile isn't started again. Each is audited on its own: ``app.wake`` for
  a start the hub sent, ``app.verify`` for the check.
- **Which app.** Apps whose last accepted manifest puts something on the home
  screen (quick actions, tiles, a tile status) go first, then the rest; read
  from the manifest alone, so no app is special. One whose start or check
  failed in the last :data:`BACKOFF_PASSES` passes goes last, so it can't
  keep the others waiting. Within a group the pick rotates from pass to pass.
"""
import time
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from broker import remote, supervisor
from broker.models import AppInstall, AuditEntry
from hub import guest_access

#: How often the hub runs a pass (``docker/entrypoint.sh``): the ``--wake-idle`` rotation steps once per pass.
PASS_EVERY = 900
#: An app whose start or check failed goes last for this many passes.
BACKOFF_PASSES = 4

VERIFIED, STOPPED, FAILED = "verified", "stopped", "failed"
WAKE, VERIFY = "app.wake", "app.verify"
#: Starts this command for every audit entry it writes (and the backoff reads).
AUDIT = "actor=hub; reason=verify_build"

#: Hooks whose results the hub shows on the home screen: quick actions and tile status lines.
HOME_HOOKS = ("shortcuts", "status")


def on_home(install):
    """Whether ``install``'s last accepted manifest puts something on the home screen (quick actions, tiles
    or a tile status). Read from the manifest alone, so no app is special."""
    m = install.manifest if isinstance(install.manifest, dict) else {}
    hooks = m.get("hooks") or ()
    return bool(m.get("tiles")) or any(h in hooks for h in HOME_HOOKS)


def failed_lately(install):
    """Whether this command's last start or check of ``install`` (within :data:`BACKOFF_PASSES` passes)
    failed. Read from the audit log: each pass is its own process."""
    since = timezone.now() - timedelta(seconds=BACKOFF_PASSES * PASS_EVERY)
    last = (AuditEntry.objects.filter(app_id=install.app_id, op__in=(WAKE, VERIFY), detail__startswith=AUDIT,
                                      created__gte=since)
            .order_by("-id").values_list("allowed", flat=True).first())
    return last is False


def pick(idle, now=None):
    """The one app of ``idle`` this pass starts (see the module docstring)."""
    fresh = [i for i in idle if not failed_lately(i)]
    pool = [i for i in fresh if on_home(i)] or fresh or idle
    turn = int((time.time() if now is None else now) // PASS_EVERY)
    return pool[turn % len(pool)]


class Command(BaseCommand):
    help = "Verify apps' manifests against the images they run."

    def add_arguments(self, parser):
        parser.add_argument("--wake", action="store_true", help="start stopped on-demand apps to check them")
        parser.add_argument("--wake-legacy", action="store_true",
                            help="start shared apps that were never verified (once, at start-up)")
        parser.add_argument("--wake-idle", action="store_true",
                            help="start one stopped, idle on-demand app per pass to check it")

    def handle(self, *args, wake=False, wake_legacy=False, wake_idle=False, **opts):
        if not supervisor.enabled():
            self.stdout.write("no supervisor: nothing to verify")
            return
        waiting = guest_access.needs_verify()
        legacy = set(guest_access.legacy_shared()) if wake_legacy else set()
        asleep = []
        for app_id in waiting:
            install = AppInstall.objects.filter(app_id=app_id, enabled=True).first()
            if install is None:
                continue
            if self._verify(install, wake=wake or app_id in legacy)[0] == STOPPED:
                asleep.append(install)
        if wake_idle and asleep:
            self._wake_one(asleep)
        if waiting:
            remote.installs_changed()
        else:
            self.stdout.write("nothing waiting")

    def _verify(self, install, wake):
        """Fetch ``install``'s manifest: (:data:`VERIFIED`, :data:`STOPPED` or :data:`FAILED`, why)."""
        try:
            remote.fetch_manifest(install, wake=wake)
        except remote.RemoteError as exc:
            self.stderr.write(f"{install.app_id}: not verified yet: {exc}")
            return (STOPPED if isinstance(exc, remote.Stopped) else FAILED), str(exc)
        self.stdout.write(f"{install.app_id}: verified")
        return VERIFIED, ""

    def _wake_one(self, asleep):
        """Start one of the ``asleep`` on-demand apps the supervisor has idle, then verify it."""
        views = guest_access.supervisor_views()
        if not isinstance(views, dict):
            return
        idle = [i for i in asleep if remote.can_sleep(i)
                and (views.get(i.app_id) or {}).get("desired") == "idle"]
        if not idle:
            return
        install = pick(idle)
        if not self._start(install):
            return
        outcome, why = self._verify(install, wake=False)
        ok = outcome == VERIFIED
        AuditEntry.record(install.app_id, VERIFY, ok, f"{AUDIT}; " + ("verified" if ok else f"not verified: {why}"))
        if ok:
            from appliances import bindings

            from broker import leases

            try:
                # A rebuild the supervisor made on its own: the hub admits it, or holds it, now (as on a start).
                bindings.admit_running(install)
            except leases.Busy:
                pass  # the operation holding the app admits it

    def _start(self, install):
        """Start ``install`` on the condition it is still idle; True once it runs. Audits a start the hub
        sent; one already running (someone opened it meanwhile) isn't started or audited as a hub wake."""
        app_id = install.app_id
        try:
            if supervisor.get_app(app_id).get("running") is True:
                return True
        except supervisor.SupervisorError as exc:
            self.stderr.write(f"{app_id}: not started: {exc}")
            return False
        try:
            view = supervisor.start(app_id, wait=True, if_desired="idle")
        except supervisor.NotSent as exc:
            self.stderr.write(f"{app_id}: not started: {exc}")
            return False
        except supervisor.SupervisorError as exc:
            # Sent: refused (an admin's stop won, an old supervisor), or its answer was lost.
            self.stderr.write(f"{app_id}: not started: {exc}")
            AuditEntry.record(app_id, WAKE, False, f"{AUDIT}; not started: {exc}")
            return False
        if view.get("healthy") is False:
            AuditEntry.record(app_id, WAKE, False, f"{AUDIT}; started, not healthy")
            return False
        AuditEntry.record(app_id, WAKE, True, f"{AUDIT}; started")
        return True