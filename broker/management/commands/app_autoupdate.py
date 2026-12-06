"""Update container apps to their newest catalog version.

Run every half hour by the container entrypoint with ``--nightly``, which only
acts between 03:00 and 03:59 hub time and only for apps with auto-update on.
An update that asks for new permissions is left for an admin to approve.
"""
from datetime import datetime
from zoneinfo import ZoneInfo

from django.core.management.base import BaseCommand

from broker import catalog, services, supervisor

NIGHT_HOUR = 3


def local_hour():
    """The hour where the hub is (its location's time zone), else UTC."""
    try:
        from bdh_sdk.location import location
        zone = ZoneInfo(location().timezone)
    except Exception:
        zone = ZoneInfo("UTC")
    return datetime.now(zone).hour


class Command(BaseCommand):
    help = "Update container apps that have a newer catalog version."

    def add_arguments(self, parser):
        parser.add_argument("--nightly", action="store_true",
                            help="Only run during the 03:00 hour, and only for auto-update apps.")
        parser.add_argument("--all", action="store_true",
                            help="Include apps with auto-update off.")
        parser.add_argument("--timeout", type=float, default=services.INSTALL_TIMEOUT)

    def handle(self, *args, nightly, all, timeout, **opts):
        if supervisor.enabled():
            # Every pass: settle Home Assistant access an update left pending
            # (it timed out, the hub restarted, or the supervisor rolled back).
            try:
                services.settle_pending_access()
            except Exception as exc:  # noqa: BLE001 - never stops the version pass
                self.stderr.write(f"settling Home Assistant access failed: {exc}")
            # And the version each app really runs: a supervisor's own
            # rollback after an update was promoted takes its HA writes away.
            try:
                services.reconcile_all()
            except Exception as exc:  # noqa: BLE001 - never stops the version pass
                self.stderr.write(f"reconciling Home Assistant access failed: {exc}")
            # Every pass, at any hour: tell a supervisor that applies new builds
            # in its own 03:00 window each app's auto-update setting and the
            # hub's time zone (a settings sync; versions and pins stay). Does
            # nothing for an older or unreachable supervisor (#505).
            try:
                synced = services.backfill_auto_update()
            except Exception as exc:  # noqa: BLE001 - never stops the version pass
                self.stderr.write(f"auto-update sync failed: {exc}")
            else:
                if synced and not nightly:
                    self.stdout.write("synced auto-update: " + ", ".join(synced))
        if nightly and local_hour() != NIGHT_HOUR:
            return
        if not supervisor.enabled():
            if not nightly:
                self.stdout.write("supervisor not configured; nothing to do")
            return
        try:
            # Always revalidate (a cheap ETag 304 when unchanged): a cached copy
            # that is still "fresh" can miss a release published minutes ago.
            catalog.refresh(force=True)
        except Exception as exc:  # a stale catalog is still worth checking
            self.stderr.write(f"catalog refresh failed: {exc}")
        # The supervisor's views say which apps are pinned after a rollback:
        # those are never updated here (#505). Only a supervisor confirmed OLD
        # (no pins) or NEW with its app list goes ahead; one that can't be
        # asked, or can't list its apps, is asked again on the next pass.
        try:
            views = services.bulk_views()
        except services.ViewsUnavailable as exc:
            self.stderr.write(f"skipped: {exc}")
            return
        # New builds stay the supervisor's to apply in its own window, except for apps whose builds the
        # hub drives (connectors: their token is paired with their build), which only this pass moves.
        results = services.update_all(only_auto=nightly or not all, timeout=timeout, views=views, builds=False,
                                      hub_driven=nightly, by="nightly" if nightly else "")
        for app_id, outcome in results.items():
            self.stdout.write(f"{app_id}: {outcome}")
        if not results and not nightly:
            self.stdout.write("everything is up to date")
