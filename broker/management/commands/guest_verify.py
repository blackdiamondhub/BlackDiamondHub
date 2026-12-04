"""Verify apps' manifests against the images they run (#469).

Guests only see a shared app while its stored manifest was fetched from the
image the supervisor runs now (``hub.guest_access``). After an update or a
rebuild an app waits for that; this fetches the manifest again for each one
waiting (``guest_access.needs_verify``). Only running apps: a stopped one is
checked when it next starts (``broker.remote.verify_later``).

``--wake-legacy`` (once, shortly after the hub starts) also starts the shared
apps that were never verified (from the guest list's migration, R-4) one at a
time, so on-demand apps don't stay hidden from guests until someone opens them
as an admin; each goes back to sleep on its own when idle. A guest's request
never wakes an app to verify it. ``--wake`` starts every app waiting.
"""
from django.core.management.base import BaseCommand

from broker import remote, supervisor
from broker.models import AppInstall
from hub import guest_access


class Command(BaseCommand):
    help = "Verify apps' manifests against the images they run."

    def add_arguments(self, parser):
        parser.add_argument("--wake", action="store_true", help="start stopped on-demand apps to check them")
        parser.add_argument("--wake-legacy", action="store_true",
                            help="start shared apps that were never verified (once, at start-up)")

    def handle(self, *args, wake=False, wake_legacy=False, **opts):
        if not supervisor.enabled():
            self.stdout.write("no supervisor: nothing to verify")
            return
        waiting = guest_access.needs_verify()
        legacy = set(guest_access.legacy_shared()) if wake_legacy else set()
        for app_id in waiting:
            install = AppInstall.objects.filter(app_id=app_id, enabled=True).first()
            if install is None:
                continue
            try:
                remote.fetch_manifest(install, wake=wake or app_id in legacy)
            except remote.RemoteError as exc:
                self.stderr.write(f"{app_id}: not verified yet: {exc}")
                continue
            self.stdout.write(f"{app_id}: verified")
        if waiting:
            remote.installs_changed()
        else:
            self.stdout.write("nothing waiting")
