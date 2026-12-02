"""Backfill appliance history from Home Assistant: ``manage.py appliance_backfill water-heater``."""
from django.core.management.base import BaseCommand, CommandError

from appliances import backfill
from appliances.models import Appliance


class Command(BaseCommand):
    help = "Backfill an appliance's history from Home Assistant (recorder history and hourly statistics)."

    def add_arguments(self, parser):
        parser.add_argument("key", help="appliance key, e.g. water-heater")
        parser.add_argument("--days", type=int, default=backfill.DEFAULT_DAYS,
                            help="how far back to look for recorder history (default %(default)s)")
        parser.add_argument("--no-stats", action="store_true", help="skip HA's hourly long-term statistics")

    def handle(self, key, days, no_stats, **_):
        appliance = Appliance.objects.select_related("install", "mapping").filter(key=key).first()
        if appliance is None:
            raise CommandError(f"no appliance {key!r}")
        try:
            summary = backfill.run(appliance, days=days, stats=not no_stats, log_line=self.stdout.write)
        except (backfill.BackfillError, backfill.connector.ConnectorError, backfill.ha.HAError) as exc:
            raise CommandError(str(exc)) from None
        self.stdout.write(self.style.SUCCESS(
            "done: {decodes} readings replayed -> {obs} obs, {events} events; {stats_rows} hourly statistics rows "
            "(history {history_from} .. {history_to})".format(**summary)))
