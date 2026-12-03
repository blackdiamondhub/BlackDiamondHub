from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from . import resources


class HostResourceTests(SimpleTestCase):
    def test_ram_uses_reclaimable_available_memory_not_just_free_memory(self):
        content = "MemTotal: 4194304 kB\nMemFree: 65536 kB\nMemAvailable: 3145728 kB\n"
        with patch("hub_settings.resources.Path.read_text", return_value=content):
            self.assertEqual(resources.memory(), {"total_mb": 4096, "used_mb": 1024, "available_mb": 3072})

    def test_missing_or_invalid_ram_is_explicitly_unavailable(self):
        for content in ("MemTotal: 4194304 kB\n", "MemTotal: 0 kB\nMemAvailable: 1 kB\n",
                        "MemTotal: 10 kB\nMemAvailable: bad kB\n"):
            with self.subTest(content=content), \
                    patch("hub_settings.resources.Path.read_text", return_value=content), \
                    self.assertLogs("hub_settings.resources", level="WARNING"):
                self.assertIsNone(resources.memory())
        with patch("hub_settings.resources.Path.read_text", side_effect=OSError("unavailable")), \
                self.assertLogs("hub_settings.resources", level="WARNING"):
            self.assertIsNone(resources.memory())

    def test_disk_available_excludes_filesystem_reserved_space(self):
        usage = SimpleNamespace(total=60 * 1024 * resources.MB, used=35 * 1024 * resources.MB,
                                free=23 * 1024 * resources.MB)
        with patch("hub_settings.resources.shutil.disk_usage", return_value=usage):
            self.assertEqual(resources.disk(), {"total_mb": 61440, "used_mb": 35840, "available_mb": 23552})
        with patch("hub_settings.resources.shutil.disk_usage", side_effect=OSError("unavailable")), \
                self.assertLogs("hub_settings.resources", level="WARNING"):
            self.assertIsNone(resources.disk())

    def test_small_host_keeps_at_least_one_gb_outside_app_budget(self):
        with patch.object(resources, "memory", return_value={"total_mb": 1536}), \
                patch.object(resources, "disk", return_value=None), \
                patch.object(resources, "budget_mb", return_value=256):
            allocation = resources.snapshot([])["allocation"]
        self.assertEqual((allocation["reserved_mb"], allocation["maximum_mb"]), (1024, 512))
