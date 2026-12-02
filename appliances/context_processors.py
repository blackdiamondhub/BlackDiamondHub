def _has_appliances():
    from .models import Appliance

    try:
        return Appliance.objects.exists()
    except Exception:  # noqa: BLE001 - e.g. before the migration has run
        return False


def nav(request):
    # A callable, so the query only runs where a template asks (the admin's menu).
    return {"has_appliances": _has_appliances}
