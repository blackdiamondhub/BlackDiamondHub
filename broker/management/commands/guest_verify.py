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
opened it (bdh-app-announcements#13). Apps whose last accepted manifest puts
something on the home screen (quick actions, tiles, a tile status) go first,
then the rest. Within each group the pick rotates from pass to pass, so one
that won't start doesn't keep the others waiting.
"""
import time

from django.core.management.base import BaseCommand

from broker import remote, supervisor
from broker.models import AppInstall, AuditEntry
from hub import guest_access

#: How often the hub runs a pass (``docker/entrypoint.sh``): the ``--wake-idle`` rotation steps once per pass.
PASS_EVERY = 900

VERIFIED, STOPPED, FAILED = "verified", "stopped", "failed"

#: Hooks whose results the hub shows on the home screen: quick actions and tile status lines.
HOME_HOOKS = ("shortcuts", "status")


def on_home(install):
    """Whether ``install``'s last accepted manifest puts something on the home screen (quick actions, tiles
    or a tile status). Read from the manifest alone, so no app is special."""
    m = install.manifest if isinstance(install.manifest, dict) else {}
    hooks = m.get("hooks") or ()
    return bool(m.get("tiles")) or any(h in hooks for h in HOME_HOOKS)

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
            if self._verify(install, wake=wake or app_id in legacy) == STOPPED:
                asleep.append(install)
        if wake_idle and asleep:
            self._wake_one(asleep)
        if waiting:
            remote.installs_changed()
        else:
            self.stdout.write("nothing waiting")

    def _verify(self, install, wake):
        """Fetch ``install``'s manifest: :data:`VERIFIED`, :data:`STOPPED` (found asleep) or :data:`FAILED`."""
        try:
            remote.fetch_manifest(install, wake=wake)
        except remote.RemoteError as exc:
            self.stderr.write(f"{install.app_id}: not verified yet: {exc}")
            return STOPPED if isinstance(exc, remote.Stopped) else FAILED
        self.stdout.write(f"{install.app_id}: verified")
        return VERIFIED

    def _wake_one(self, asleep):
        """Start one of the ``asleep`` on-demand apps the supervisor has idle, and verify it."""
        views = guest_access.supervisor_views()
        if not isinstance(views, dict):
            return
        idle = [i for i in asleep if remote.can_sleep(i)
                and (views.get(i.app_id) or {}).get("desired") == "idle"]
        if not idle:
            return
        # Apps on the home screen first: their quick actions and tile status are what's missing.
        pool = [i for i in idle if on_home(i)] or idle
        install = pool[int(time.time() // PASS_EVERY) % len(pool)]
        with remote.waking(if_desired="idle"):
            ok = self._verify(install, wake=True) == VERIFIED
        AuditEntry.record(install.app_id, "app.wake", ok,
                          "actor=hub; reason=verify_build; " + ("verified" if ok else "not verified"))
        if ok:
            from appliances import bindings

            from broker import leases

            try:
                # A rebuild the supervisor made on its own: the hub admits it, or holds it, now (as on a start).
                bindings.admit_running(install)
            except leases.Busy:
                pass  # the operation holding the app admits it
