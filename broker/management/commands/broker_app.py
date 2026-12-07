"""Add, change or remove a container app's install record and print its token."""
from django.core.management.base import BaseCommand, CommandError

from broker import leases, remote, services
from broker.models import AppInstall
from broker.tokens import token_for


class Command(BaseCommand):
    help = "Add/update/remove a container app (AppInstall) and print its broker token."

    def add_arguments(self, parser):
        parser.add_argument("app_id")
        parser.add_argument("--upstream", help='Where the container listens, e.g. "http://127.0.0.1:9201".')
        parser.add_argument("--app-version", dest="app_version")
        parser.add_argument("--grant", action="append", default=None,
                            help="Grant a permission (repeatable); replaces the granted set.")
        parser.add_argument("--grant-requested", action="store_true",
                            help="Grant everything the manifest requests.")
        parser.add_argument("--request", action="append", default=None,
                            help="Set requested permissions by hand (repeatable), before a manifest exists.")
        toggle = parser.add_mutually_exclusive_group()
        toggle.add_argument("--enable", action="store_true")
        toggle.add_argument("--disable", action="store_true")
        parser.add_argument("--rotate", action="store_true", help="Change the token (a new generation).")
        parser.add_argument("--refresh", action="store_true", help="Fetch the manifest now.")
        parser.add_argument("--remove", action="store_true",
                            help="Remove the record. Its appliances are kept, with no connector.")
        parser.add_argument("--remove-appliances", action="store_true",
                            help="With --remove: remove its appliances and their history too.")

    def handle(self, *args, app_id, **opts):
        install = AppInstall.objects.filter(app_id=app_id).first()
        if opts["remove_appliances"] and not opts["remove"]:
            raise CommandError("--remove-appliances needs --remove")
        if opts["remove"]:
            if install is None:
                raise CommandError(f"no app {app_id}")
            self._remove(install, opts["remove_appliances"])
            return
        if install is None:
            key = AppInstall.cookie_key(app_id)
            clash = next((i.app_id for i in AppInstall.objects.all()
                          if AppInstall.cookie_key(i.app_id) == key), None)
            if clash:
                raise CommandError(f"{app_id} clashes with installed app {clash}")
            install = AppInstall(app_id=app_id)
        from bdh_sdk.plugins import permission_problem

        for p in (opts["request"] or []) + (opts["grant"] or []):
            problem = permission_problem(p)
            if problem is not None:
                raise CommandError(f"{p}: {problem}")
        holdings = services._ha_holdings(install) if install.pk else ()
        if opts["upstream"] is not None:
            install.upstream = opts["upstream"]
        if opts["app_version"] is not None:
            install.version = opts["app_version"]
        if opts["request"] is not None:
            install.requested_permissions = sorted(set(opts["request"]))
        if opts["grant"] is not None:
            install.granted_permissions = sorted(set(opts["grant"]))
        if opts["grant_requested"]:
            install.granted_permissions = sorted(set(install.requested_permissions or ()))
        # The same rules as every other writer: an unlimited ha.call string is
        # granted only if the app already held it, or while the hub still
        # accepts such grants on a new record.
        from broker import ha_policy

        services.apply_access(install, holdings if install.pk else (
            install.granted_permissions if ha_policy.accepts_legacy() else ()))
        if opts["enable"]:
            install.enabled = True
        if opts["disable"]:
            install.enabled = False
        if opts["rotate"] and install.pk is not None:
            # Through the same service as Settings → Apps → Manage: under the app's lease, and for a
            # container the new token stands only once the supervisor was sent it (it recreates the
            # container with it). Refused (nothing changed) when that can't be done now.
            from broker import supervisor

            try:
                services.rotate_token(app_id)
            except services.OutcomeUnknown as exc:
                raise CommandError(f"{app_id}: the new token was sent but not confirmed ({exc}); the hub sends it "
                                   "again. Check Settings → Apps → Manage.") from exc
            except (services.ServiceError, supervisor.SupervisorError, leases.LeaseError) as exc:
                raise CommandError(f"{app_id}: the token wasn't changed: {exc}. Change it on Settings → Apps → "
                                   "Manage.") from exc
            # The token as rotate_token wrote it (tokens.switch_generation is its only writer).
            install.refresh_from_db(fields=["generation", "settings_pending", "previous_generation"])
        try:
            install.full_clean(exclude=["port"])
        except Exception as exc:
            raise CommandError(str(exc))
        if install.pk is None:
            install.save()  # draws a fresh generation (AppInstall.save)
        else:
            # Only what this command sets: never the manifest another process wrote. Any change here (a
            # grant, a request, a disable) may narrow what it could command: under the identity lock, its
            # commandable set and the new grants' cover are bumped first, in the Settings writers' order
            # (the guest list, then the install: plan §2), so a command accepted before is refused at its
            # final check (r1 H3).
            from django.db import transaction

            from appliances import bindings
            from appliances.control import access
            from hub import guest_access

            with transaction.atomic():
                guest_access.lock_list(by="cli")
                bindings.lock_identity(install.pk, extra=access.cover(access.perms(install)))
                install.save(update_fields=[
                    "upstream", "version", "requested_permissions", "granted_permissions", "ha_held",
                    "enabled", "updated"])
        if opts["refresh"]:
            try:
                remote.fetch_manifest(install)
            except remote.RemoteError as exc:
                self.stderr.write(f"manifest: {exc}")
            remote.installs_changed()
        self.stdout.write(f"app_id={install.app_id}")
        self.stdout.write(f"port={install.port}")
        self.stdout.write(f"upstream={install.upstream}")
        self.stdout.write(f"enabled={install.enabled}")
        self.stdout.write(f"grants={','.join(sorted(install.grants))}")
        self.stdout.write(f"BDH_APP_TOKEN={token_for(install)}")

    def _remove(self, install, remove_appliances):
        """Like an uninstall (without the container): under the app's lease, its appliances lose their
        connector (or are removed), then the record goes."""
        from appliances import bindings, remove

        app_id = install.app_id
        with leases.held(app_id, "uninstall"):
            keys = list(bindings.bound_to(install).values_list("key", flat=True))
            with bindings.history_fence(keys), leases.fence():
                install = AppInstall.objects.filter(pk=install.pk).first()
                if install is None:
                    raise CommandError(f"no app {app_id}")
                if remove_appliances and bindings.bound_to(install).exists():
                    try:
                        remove.store.ping()
                    except Exception as exc:  # noqa: BLE001
                        raise CommandError(f"not removed: the history database didn't answer ({exc})") from exc
                summary, marked = services._settle_appliances(
                    app_id, install, services.REMOVE if remove_appliances else services.KEEP, services.EXPECT_ANY)
                kept = summary["kept"]
            with bindings.history_fence(keys), leases.fence():
                install = AppInstall.objects.filter(pk=install.pk).first()
                if install is not None:
                    # As an uninstall's: under the identity lock (its commandable set bumped first, r1 H3)
                    # in the Settings writers' order, then its connections, guest entry and row go.
                    services.finish_local_uninstall(install)
            # The record is gone (this command has no container to delete): the prepared removals may
            # delete history now.
            remove.confirm(marked)
        if marked:
            removed, pending = remove.finish_pending(pks=marked, force=True)
            self.stdout.write(f"appliances removed: {', '.join(removed) or '-'}; still removing: {', '.join(pending) or '-'}")
        if kept:
            self.stdout.write(f"appliances kept with no connector: {', '.join(kept)}")
        self.stdout.write(f"removed {app_id}")
