"""Install or update a container app from the catalog (run by bdh-supervisor)."""
from django.core.management.base import BaseCommand, CommandError

from broker import catalog, services, supervisor


class Command(BaseCommand):
    help = "Install (or update) a container app from the app catalog."

    def create_parser(self, prog_name, subcommand, **kwargs):
        # Our --version (the app's) replaces Django's.
        return super().create_parser(prog_name, subcommand, conflict_handler="resolve", **kwargs)

    def add_arguments(self, parser):
        parser.add_argument("app_id")
        parser.add_argument("--version", dest="app_version", help="Catalog version (default: newest usable).")
        parser.add_argument("--network", choices=services.NETWORKS,
                            help="Network to approve (default: what the version asks for).")
        lan = parser.add_mutually_exclusive_group()
        lan.add_argument("--allow-lan", dest="allow_lan", action="store_true", default=None,
                         help="Let a network=lan app reach the LAN.")
        lan.add_argument("--no-allow-lan", dest="allow_lan", action="store_false")
        parser.add_argument("--approve", action="store_true",
                            help="Approve an update that asks for more permissions, network or companions.")
        parser.add_argument("--no-wait", action="store_true", help="Don't wait for the install to finish.")
        parser.add_argument("--timeout", type=float, default=services.INSTALL_TIMEOUT)

    def handle(self, *args, app_id, app_version, network, allow_lan, approve, no_wait, timeout, **opts):
        try:
            record = services.install(app_id, app_version, network=network, allow_lan=allow_lan,
                                      approve=approve, wait=not no_wait, timeout=timeout)
        except services.ReapprovalRequired as exc:
            raise CommandError(f"{exc}\nRun again with --approve to grant it.") from exc
        except (services.ServiceError, catalog.CatalogError, supervisor.SupervisorError) as exc:
            raise CommandError(str(exc)) from exc
        state = "requested" if no_wait else ("ready" if record.manifest_current else "installed (manifest pending)")
        self.stdout.write(f"{record.app_id} {record.version}: {state} on port {record.port} "
                          f"(slot {record.slot}, network {record.approved_network or 'none'}"
                          f"{', LAN allowed' if record.allow_lan else ''})")
        if record.upstream:
            self.stdout.write(f"  upstream {record.upstream}")
        from broker import grants
        from hub_settings import ha

        if grants.needs_ha(record.requested_permissions) and not ha.instances():
            self.stderr.write(f"Warning: {app_id} works through Home Assistant, which isn't set up "
                              "on this hub (Settings › Home Assistant).")
        if approve:
            self._approve_types(record, no_wait)

    def _approve_types(self, record, no_wait):
        """--approve is the admin's consent: it also approves the appliance types holding the build this
        install put in place (what Settings -> Apps -> <app> -> Manage would), and says what it approved.
        Bound to that build: when another one runs by now, nothing is approved."""
        from appliances import approval, bindings

        image = record.manifest_image
        if no_wait or not record.manifest_current or not image:
            self.stdout.write("  appliance types: not checked yet (the build isn't verified); approve any "
                              "on Settings › Apps › Manage, or run this again")
            return
        snap, outcome = approval.approve(record, None, via="manage.py app_install --approve", expect_image=image)
        if outcome == approval.NOTHING:
            return
        if outcome == approval.REFUSED:
            raise CommandError(f"{record.app_id}: build …{image[-12:]} can't be approved: {snap.refused}")
        if outcome in (approval.CHANGED, bindings.MISMATCH):
            raise CommandError(f"{record.app_id}: another build than the one installed runs now; nothing "
                               "approved for it. Run this again")
        if outcome == approval.BUSY:
            raise CommandError(f"{record.app_id}: another operation holds the app; nothing approved. Run this "
                               "again")
        for cid, changes in snap.review:
            self.stdout.write(f"  approved {cid} for build …{image[-12:]}: {', '.join(changes)}")
        state = {"admitted": "admitted", "unchanged": "admitted", bindings.RETOKENED: "admitted"}.get(
            outcome, "approved; admitted once the hub has checked the build")
        self.stdout.write(f"  appliance types: {state}")