from django.apps import AppConfig


class WallScreensConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "wallscreens"
    verbose_name = "Wall screens"

    def ready(self):
        from django.contrib.auth.signals import user_logged_in, user_logged_out

        from . import core

        user_logged_in.connect(core.signed_in_locally, dispatch_uid="wallscreens.signed_in_locally")
        user_logged_out.connect(core.signed_out_locally, dispatch_uid="wallscreens.signed_out_locally")
