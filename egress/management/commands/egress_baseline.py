"""Share what this hub learned about an app's normal connections.

    manage.py egress_baseline --export [app ...]
    manage.py egress_baseline --refresh

``--export`` prints a catalog fragment in the ``egress-baseline.json`` shape:
for each app, the domains the catalog already lists plus the ones an admin
marked "Looks fine" on this hub. The lead turns it into a catalog PR, which is
how the two hubs come to share a baseline. It is meant for review, so it
carries domains (canonical, registrable) and nothing an app sent verbatim.
``--refresh`` fetches the catalog's file now instead of on the hourly tick.
"""
import json

from django.core.management.base import BaseCommand, CommandError

from egress import baseline
from egress import names as N
from egress.models import CATALOG, REVIEWED, EgressDomain


def fragment(app_ids=None):
    listed = baseline.current()
    qs = EgressDomain.objects.filter(status__in=(CATALOG, REVIEWED))
    if app_ids:
        qs = qs.filter(app_id__in=app_ids)
    apps = {}
    for app_id, domain in qs.values_list("app_id", "domain"):
        if domain in N.SENTINELS or N.is_ip(domain):
            continue  # addresses and placeholders never go in a shared list
        apps.setdefault(app_id, set()).add(domain)
    for app_id, domains in listed.items():
        if not app_ids or app_id in app_ids:
            apps.setdefault(app_id, set()).update(domains)
    return {"v": 1, "apps": {a: {"domains": sorted(d), "note": ""} for a, d in sorted(apps.items()) if d}}


class Command(BaseCommand):
    help = "Export reviewed connection domains as a catalog egress-baseline.json fragment, or refresh the baseline."

    def add_arguments(self, parser):
        group = parser.add_mutually_exclusive_group(required=True)
        group.add_argument("--export", action="store_true", help="print the fragment (JSON)")
        group.add_argument("--refresh", action="store_true", help="fetch the catalog's baseline now")
        parser.add_argument("apps", nargs="*", help="app ids (default: every app)")

    def handle(self, *args, **opts):
        for app_id in opts["apps"]:
            if not N.valid_app(app_id):
                raise CommandError(f"not an app id: {app_id!r}")
        if opts["refresh"]:
            self.stdout.write(baseline.refresh(force=True))
            return
        self.stdout.write(json.dumps(fragment(opts["apps"] or None), indent=2, sort_keys=True))
