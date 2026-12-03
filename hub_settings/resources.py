"""Host capacity and the persistent app-memory admission budget."""
import logging
import shutil
from pathlib import Path

from django.conf import settings

from . import store
from .models import AppSetting

log = logging.getLogger(__name__)

MB = 1024 * 1024
DEFAULT_MEMORY_MB = 96
BUDGET_KEY = "app_memory_budget_mb"


def memory():
    # Linux exposes host RAM here, including when the hub runs in Docker.
    try:
        values = {}
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, _, value = line.partition(":")
            if key in ("MemTotal", "MemAvailable"):
                values[key] = int(value.split()[0]) // 1024
        total, available = values["MemTotal"], values["MemAvailable"]
        if total <= 0 or not 0 <= available <= total:
            raise ValueError("invalid memory totals")
        return {"total_mb": total, "used_mb": total - available, "available_mb": available}
    except (OSError, KeyError, ValueError, IndexError) as exc:
        log.warning("RAM statistics unavailable: %s", exc)
        return None


def disk():
    try:
        usage = shutil.disk_usage(settings.BASE_DIR)
        return {"total_mb": usage.total // MB, "used_mb": usage.used // MB,
                "available_mb": usage.free // MB}
    except OSError as exc:
        log.warning("Disk statistics unavailable: %s", exc)
        return None


def budget_mb():
    # Admission and Settings must see edits made by other workers immediately.
    return int(store.saved("hub").get(BUDGET_KEY,
               getattr(settings, "BDH_APP_MEMORY_BUDGET_MB", 1400) or 1400))


def allocated_mb(records):
    return sum(r.memory_mb or DEFAULT_MEMORY_MB for r in records)


def snapshot(records):
    ram = memory()
    reserved = max(1024, (ram["total_mb"] + 2) // 3) if ram else None
    maximum = max(0, ram["total_mb"] - reserved) if ram else None
    budget, allocated = budget_mb(), allocated_mb(records)
    return {"ram": ram, "disk": disk(), "allocation": {
        "budget_mb": budget, "allocated_mb": allocated,
        "remaining_mb": max(0, budget - allocated), "over_mb": max(0, allocated - budget),
        "reserved_mb": reserved, "maximum_mb": maximum,
    }}


def save_budget(value, records, *, user):
    try:
        value = int(value)
    except (ValueError, TypeError) as exc:
        raise ValueError("Enter a whole number of MB for the app memory budget.") from exc
    current = snapshot(records)["allocation"]
    maximum = current["maximum_mb"]
    if maximum is None:
        raise ValueError("RAM capacity is unavailable. The app memory budget hasn't changed.")
    if value < max(1, current["allocated_mb"]):
        raise ValueError(f"The budget must cover the {current['allocated_mb']:,} MB already allocated to apps.")
    if value > maximum:
        raise ValueError(f"The maximum app budget is {maximum:,} MB, keeping "
                         f"{current['reserved_mb']:,} MB for the hub and system services.")
    AppSetting.objects.update_or_create(
        app_id="hub", key=BUDGET_KEY, defaults={"value": value, "updated_by": user})
