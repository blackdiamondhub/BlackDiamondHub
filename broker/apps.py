from django.apps import AppConfig


def _retire_generations(sender, instance, **kwargs):
    from .tokens import retire_install

    retire_install(instance)


class BrokerConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "broker"
    verbose_name = "App broker"

    def ready(self):
        from django.db.models.signals import post_delete, post_save, pre_delete

        from . import remote
        from .models import AppInstall

        post_save.connect(remote.installs_changed, sender=AppInstall, dispatch_uid="broker_install_saved")
        post_delete.connect(remote.installs_changed, sender=AppInstall, dispatch_uid="broker_install_deleted")
        # Every way an install row goes retires its token generations (a reinstall gets a fresh token).
        pre_delete.connect(_retire_generations, sender=AppInstall, dispatch_uid="broker_install_retire")

        from . import shares

        post_delete.connect(shares.installs_deleted, sender=AppInstall, dispatch_uid="broker_install_shares")

        from hub import events

        if events.is_server():
            from . import events_bridge

            events_bridge.start()
