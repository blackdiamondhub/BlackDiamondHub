from django.apps import AppConfig


class HubMcpConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "hub_mcp"
    verbose_name = "MCP server"

    def ready(self):
        from . import logfiles

        logfiles.install()
