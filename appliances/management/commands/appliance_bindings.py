"""Appliance connectors: ``manage.py appliance_bindings --check`` (what stops an image rollback) or
``--reconcile`` (repair the shadow column after the previous image ran on this schema)."""
from django.core.management.base import BaseCommand, CommandError

from appliances import bindings


class Command(BaseCommand):
    help = "Check or repair which connector reads each appliance (before and after an image rollback)."

    def add_arguments(self, parser):
        mode = parser.add_mutually_exclusive_group(required=True)
        mode.add_argument("--check", action="store_true",
                          help="List what would stop a rollback to the previous hub image; exit 1 if anything does.")
        mode.add_argument("--reconcile", action="store_true",
                          help="Make the shadow connector column agree with the connectors (never ends one).")

    def handle(self, *args, check, reconcile, **opts):
        from appliances.control import gate

        self.stdout.write(f"device_writes: {gate.describe()}")
        if reconcile:
            did = bindings.reconcile()
            for line in did:
                self.stdout.write(line)
            self.stdout.write(f"reconcile: {len(did)} change(s)")
            return
        problems = bindings.check()
        for line in problems:
            self.stdout.write(line)
        if problems:
            raise CommandError(f"{len(problems)} problem(s): a rollback to the previous image is not safe yet")
        self.stdout.write("ok: every appliance has a connector and the column agrees; a rollback is safe")
