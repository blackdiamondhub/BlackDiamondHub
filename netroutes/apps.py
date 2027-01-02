from django.apps import AppConfig


class NetroutesConfig(AppConfig):
    name = "netroutes"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self):
        from . import ops

        ops.register()
