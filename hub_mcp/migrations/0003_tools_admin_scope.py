"""Renames the "tools:owner" token scope to "tools:admin"."""
from django.db import migrations

OLD, NEW = "tools:owner", "tools:admin"


def rename(old, new):
    def run(apps, schema_editor):
        McpClient = apps.get_model("hub_mcp", "McpClient")
        for client in McpClient.objects.all().only("id", "scopes"):
            scopes = client.scopes if isinstance(client.scopes, list) else []
            if old in scopes:
                McpClient.objects.filter(pk=client.pk).update(
                    scopes=list(dict.fromkeys(new if s == old else s for s in scopes)))
    return run


class Migration(migrations.Migration):

    dependencies = [
        ("hub_mcp", "0002_mcpclient_create_nonce"),
    ]

    operations = [
        migrations.RunPython(rename(OLD, NEW), rename(NEW, OLD)),
    ]