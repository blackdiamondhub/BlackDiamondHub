"""Break-glass MCP token management from the server: list, revoke one, revoke all.

Tokens are created only in Settings → MCP access (shown once there).
"""
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from hub_mcp.models import McpClient


class Command(BaseCommand):
    help = "List or revoke MCP clients (create them in Settings → MCP access)."

    def add_arguments(self, parser):
        sub = parser.add_subparsers(dest="action", required=True)
        sub.add_parser("list", help="Every client, newest first.")
        revoke = sub.add_parser("revoke", help="Revoke one client by its public id.")
        revoke.add_argument("public_id")
        sub.add_parser("revoke-all", help="Revoke every active client.")

    def handle(self, *args, action, **opts):
        now = timezone.now()
        if action == "list":
            for c in McpClient.objects.order_by("-created"):
                state = "revoked" if c.revoked_at else ("expired" if c.expires_at <= now else "active")
                last = c.last_used_at.isoformat(timespec="seconds") if c.last_used_at else "never"
                self.stdout.write(f"{c.public_id}  {state:7}  {','.join(c.scopes):40}  "
                                  f"expires {c.expires_at:%Y-%m-%d}  last used {last} {c.last_ip or ''}  {c.name}")
            return
        if action == "revoke":
            client = McpClient.objects.filter(public_id=opts["public_id"]).first()
            if client is None:
                raise CommandError(f"no MCP client {opts['public_id']}")
            if client.revoked_at is None:
                client.revoked_at = now
                client.save(update_fields=["revoked_at"])
            self.stdout.write(f"revoked {client.public_id} ({client.name})")
            return
        count = McpClient.objects.filter(revoked_at__isnull=True).update(revoked_at=now)
        self.stdout.write(f"revoked {count} client(s)")
