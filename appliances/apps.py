from django.apps import AppConfig


class AppliancesConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "appliances"
    verbose_name = "Appliances"

    def ready(self):
        import os

        from hub import events

        if not events.is_server():
            return
        # The entrypoint also runs a daphne for MCP; one source worker per hub is enough.
        if os.environ.get("BDH_PROCESS", "") not in ("", "web"):
            return
        if os.environ.get("APPLIANCES_WORKER", "").strip().lower() in ("0", "off", "false", "no"):
            return
        from . import worker

        worker.start()
