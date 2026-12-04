from django.apps import AppConfig


def _signed_out(sender, request=None, user=None, **kwargs):
    """Sign-out (#469): drop cached identities and re-check this session's pop-ups.
    Django sends this before it flushes the session, so the key is still here."""
    from broker import visitor

    from . import alerts

    visitor.clear()
    key = getattr(getattr(request, "session", None), "session_key", None)
    if key:
        alerts.signed_out(key)


class HubConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "hub"
    verbose_name = "Black Diamond Hub platform"

    def ready(self):
        from bdh_sdk.alerts import set_sender

        from . import alerts

        set_sender(alerts.send, alerts.dismiss)

        from django.contrib.auth.signals import user_logged_out

        user_logged_out.connect(_signed_out, dispatch_uid="hub.guest_access.signed_out")

        from django.conf import settings

        from . import events

        if events.should_start():
            events.start(settings.HUB_EVENT_SOURCES)
            events.sync_instances(delay=2)
        if events.is_server():
            from . import waker

            waker.start()
