"""0003 renames the "tools:owner" scope of stored tokens to "tools:admin"."""
import importlib
from datetime import timedelta

from django.apps import apps
from django.test import TestCase
from django.utils import timezone

from hub_mcp.models import McpClient
from hub_mcp.tokens import SCOPES, TOOLS_ADMIN


class ToolsAdminScopeTests(TestCase):
    def test_migration_and_save_rename_the_old_scope(self):
        client = McpClient.objects.create(public_id="abcd1234", name="old", secret_hash="0" * 64, scopes=["support:read"],
                                          expires_at=timezone.now() + timedelta(days=1))
        McpClient.objects.filter(pk=client.pk).update(scopes=["support:read", "tools:owner"])
        importlib.import_module("hub_mcp.migrations.0003_tools_admin_scope").rename("tools:owner", "tools:admin")(apps, None)
        client.refresh_from_db()
        self.assertEqual(client.scopes, ["support:read", TOOLS_ADMIN])
        # Saving with the old name (an older caller) keeps working.
        client.scopes = ["tools:owner"]
        client.save()
        self.assertEqual(client.scopes, [TOOLS_ADMIN])
        self.assertNotIn("tools:owner", SCOPES)