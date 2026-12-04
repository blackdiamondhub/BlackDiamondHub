"""Verify shared apps' manifests against the images they run (#469).

Guests only see a shared app while its stored manifest was fetched from the
image the supervisor runs now (``hub.guest_access``); manifests stored before
#469 are trusted until checked. After an update or a rebuild a shared app
waits for that; this fetches the manifest again for each one waiting. Only
running apps, unless ``--wake``.
"""
from django.core.management.base import BaseCommand

from broker import remote, supervisor
from broker.models import AppInstall
from hub import guest_access


class Command(BaseCommand):
    help = "Verify shared apps' manifests against the images they run."

    def add_arguments(self, parser):
        parser.add_argument("--wake", action="store_true", help="start stopped on-demand apps to check them")

    def handle(self, *args, wake=False, **opts):
        if not supervisor.enabled():
            self.stdout.write("no supervisor: nothing to verify")
            return
        waiting = guest_access.needs_verify()
        for app_id in waiting:
            install = AppInstall.objects.filter(app_id=app_id, enabled=True).first()
            if install is None:
                continue
            try:
                remote.fetch_manifest(install, wake=wake)
            except remote.RemoteError as exc:
                self.stderr.write(f"{app_id}: {exc}")
                continue
            self.stdout.write(f"{app_id}: {'verified' if install.manifest_image else 'not verified yet'}")
        if waiting:
            remote.installs_changed()
        else:
            self.stdout.write("nothing waiting")
