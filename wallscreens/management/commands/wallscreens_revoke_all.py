"""Sign every wall screen out for good: delete each session a wall screen's
kiosk app is managing, and withdraw every grant.

Run it before rolling the hub back to an image without wall screens (before
setting HUB_IMAGE_TAG): that image doesn't hold kiosk sessions to their
lease, so a screen signed in now would stay signed in there with no end.
"""
from django.contrib.sessions.models import Session
from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import F

from wallscreens import core
from wallscreens.models import ScreenGrant, ScreenLease


class Command(BaseCommand):
    help = "Sign every wall screen out: delete the kiosk sessions and withdraw every grant."

    def handle(self, *args, **options):
        with transaction.atomic():
            leases = list(ScreenLease.objects.select_for_update().order_by("pk"))
            keys = {lease.session_key for lease in leases if lease.session_key}
            grants = ScreenGrant.objects.filter(state=ScreenGrant.PENDING).update(
                state=ScreenGrant.CANCELLED, detail="revoked")
            ScreenLease.objects.filter(pk__in=[lease.pk for lease in leases]).update(
                session_key="", principal=None, actor=None, reason="", stay_id="", since=None, expires=None,
                generation=F("generation") + 1)
            # Any session a screen's app tied to it, signed in or not, lease or no lease.
            for session in Session.objects.iterator():
                try:
                    if session.get_decoded().get(core.SESSION_DEVICE):
                        keys.add(session.session_key)
                except Exception:
                    continue
            deleted, _ = Session.objects.filter(session_key__in=keys).delete()
        from hub import alerts

        for key in keys:
            alerts.signed_out(key)
        core.audit("wall_revoke_all", True, f"Signed every wall screen out ({deleted} sessions)",
                   outcome="revoked")
        self.stdout.write(f"Deleted {deleted} wall screen session(s); withdrew {grants} grant(s).")
