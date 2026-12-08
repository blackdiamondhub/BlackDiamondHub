"""``manage.py appliances_quiesce [--off]``: pause connector control before a hub rollback (M5 H2 §11).

Run it before rolling the hub back past an execute-capable build, then roll back, and after the re-upgrade
run ``--off``. It blocks new permits; it can't recall one already issued (that connector may still make
its one vendor write; its command ends "Not confirmed" and is never repeated).
"""
from django.core.management.base import BaseCommand

from appliances.control import quiesce


class Command(BaseCommand):
    help = "Pause appliance control by connector apps (before a hub rollback); --off turns it back on."

    def add_arguments(self, parser):
        parser.add_argument("--off", action="store_true", help="Turn appliance control back on.")

    def handle(self, *args, **opts):
        if opts["off"]:
            was = quiesce.resume()
            self.stdout.write("Appliance control is on." if was else "Appliance control wasn't paused.")
            return
        at = quiesce.pause("manage.py")
        counts = quiesce.end_open()
        self.stdout.write(f"Appliance control paused at {at.isoformat()}. Open commands ended: "
                          f"{counts['not_sent']} not sent, {counts['not_confirmed']} not confirmed "
                          f"(a permit was issued), {counts['refused']} refused before sending.")
