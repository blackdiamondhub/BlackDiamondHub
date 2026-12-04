"""Show what the guest-share seed (#469) computes on this hub, without writing.

    manage.py guest_seed --dry-run [--json]

Runs migration 0012's own ``seed_inputs`` and ``compute_seed`` inside one
READ ONLY transaction that is rolled back, and prints the seed, the reasons,
skipped and eligible-but-unseeded apps, and the difference from the saved
list. It has no write mode.
"""
import importlib
import json

from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction

from broker.models import AppInstall
from hub_settings.models import AppSetting, GuestShares

MIGRATION = "hub_settings.migrations.0012_guest_shares"


def dry_run():
    migration = importlib.import_module(MIGRATION)
    with transaction.atomic():
        if connection.vendor == "postgresql":
            with connection.cursor() as cur:
                cur.execute("SET TRANSACTION READ ONLY")
        rows, raw = migration.seed_inputs(AppInstall, AppSetting)
        seed = migration.compute_seed(rows, raw)
        row = GuestShares.objects.filter(pk=1).first()
        transaction.set_rollback(True)
    saved = None if row is None else sorted(row.apps or ())
    out = {
        "seed": seed["apps"],
        "reasons": seed["reasons"],
        "skipped": seed["skipped"],
        "eligible_not_seeded": sorted(set(seed["eligible"]) - set(seed["apps"])),
        "sources": seed["sources"],
        "sha256": seed["sha256"],
        "saved": saved,
        "only_in_seed": None if saved is None else sorted(set(seed["apps"]) - set(saved)),
        "only_saved": None if saved is None else sorted(set(saved) - set(seed["apps"])),
    }
    return out


class Command(BaseCommand):
    help = "Print the guest-share seed this hub would compute (read-only)."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Required: this command never writes.")
        parser.add_argument("--json", action="store_true", help="Print JSON.")

    def handle(self, *args, **opts):
        if not opts["dry_run"]:
            raise CommandError("guest_seed only has --dry-run; the seed is written by migration 0012.")
        out = dry_run()
        if opts["json"]:
            self.stdout.write(json.dumps(out, indent=1, sort_keys=True))
            return
        self.stdout.write(f"seed ({len(out['seed'])}): {', '.join(out['seed']) or '-'}")
        for app_id in out["seed"]:
            self.stdout.write(f"  {app_id}: {', '.join(out['reasons'][app_id])}")
        for app_id, why in sorted(out["skipped"].items()):
            self.stdout.write(f"skipped {app_id}: {why}")
        self.stdout.write(f"eligible, not seeded: {', '.join(out['eligible_not_seeded']) or '-'}")
        self.stdout.write(f"settings: {out['sources']}  v1 sha256 {out['sha256'][:16]}")
        if out["saved"] is None:
            self.stdout.write("no saved list yet (guests get no app until it exists)")
        else:
            self.stdout.write(f"saved ({len(out['saved'])}); only in seed: {out['only_in_seed'] or '-'}; "
                              f"only saved: {out['only_saved'] or '-'}")
