"""Remove an app: its container (bdh-supervisor) and the hub's record of it."""
from django.core.management.base import BaseCommand, CommandError

from broker import services, supervisor


class Command(BaseCommand):
    help = "Uninstall an app (with --purge, delete its data too)."

    def add_arguments(self, parser):
        parser.add_argument("app_id")
        parser.add_argument("--purge", action="store_true", help="Delete the app's data volume as well.")
        parser.add_argument("--remove-appliances", action="store_true",
                            help="Remove its appliances and their history (default: keep them, with no connector).")

    def handle(self, *args, app_id, purge, remove_appliances, **opts):
        choice = services.REMOVE if remove_appliances else services.KEEP
        try:
            result = services.uninstall(app_id, purge=purge, appliances=choice)
        except (services.ServiceError, supervisor.SupervisorError) as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(f"{app_id}: uninstalled{' and its data deleted' if result.get('purged_data') else ''}")
        outcome = result.get("appliances") or {}
        if outcome.get("kept"):
            self.stdout.write(f"appliances kept with no connector: {', '.join(outcome['kept'])}")
        if outcome.get("removed"):
            self.stdout.write(f"appliances removed: {', '.join(outcome['removed'])}")
        if outcome.get("still_removing"):
            self.stdout.write(f"still being removed (the hub keeps trying): {', '.join(outcome['still_removing'])}")
