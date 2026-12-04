from django.apps import AppConfig


class E2eProbeConfig(AppConfig):
    name = "e2e_probe"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self):
        from .plugin import VARIANT

        if VARIANT is None:
            # Push for every visitor the hub admits (stack_test.py's guest checks).
            from bdh_sdk import push

            push.authorize(lambda request: ["e2e_probe/#"])
        if VARIANT and VARIANT.get("subscribe"):
            from bdh_sdk import events

            from .views import record_event

            for pattern in VARIANT["subscribe"]:
                events.subscribe(pattern, record_event)