from unittest import mock

from django.test import TransactionTestCase

from broker.models import AuditEntry
from broker.ratelimit import limiter
from hub_settings import vault
from hub_settings.models import AppSecret, AppSetting

from .base import make_install, manifest
from .test_rpc import RpcTestCase

VALUE = "hunter2-sekrit-value"


class SecretsRpcTests(RpcTestCase):
    def setUp(self):
        super().setUp()
        vault.set_provider(vault.StaticKeyProvider(("k1", b"\x07" * 32)))
        self.addCleanup(vault.set_provider, None)
        self.other = make_install("other", upstream="http://127.0.0.1:9202")

    def test_round_trip(self):
        self.assertEqual(self.ok("secrets.get", {"name": "pw"}), {"found": False, "value": None})
        self.assertIsNone(self.ok("secrets.set", {"name": "pw", "value": VALUE}))
        self.assertEqual(self.ok("secrets.get", {"name": "pw"}), {"found": True, "value": VALUE})
        self.assertEqual(vault.get_secret("cams", "pw"), VALUE)
        self.ok("secrets.delete", {"name": "pw"})
        self.assertFalse(AppSecret.objects.exists())

    def test_ownership_comes_from_the_token(self):
        vault.set_secret("other", "pw", "theirs")
        # App "cams" naming another app gets (and writes) its own secret, never theirs.
        self.assertEqual(self.ok("secrets.get", {"name": "pw", "app": "other"}), {"found": False, "value": None})
        self.ok("secrets.set", {"name": "pw", "value": VALUE, "app": "other"})
        self.ok("secrets.delete", {"name": "pw", "app": "other"})
        self.assertEqual(vault.get_secret("other", "pw"), "theirs")
        self.assertEqual(self.ok("secrets.get", {"name": "pw"}, install=self.other)["value"], "theirs")

    def test_no_app_can_be_the_hub(self):
        from broker import services
        from broker.models import AppInstall

        for app_id in ("hub", "Hub", "settings", "hub-settings", "display", "hub_mcp", "auth"):
            with self.subTest(app_id=app_id):
                with self.assertRaises(ValueError):
                    make_install(app_id, upstream="http://127.0.0.1:9299")
                with self.assertRaises(services.ServiceError):
                    services.install(app_id)
        # A row that got the id anyway (bypassing save) is never authenticated,
        # so its token can't read the hub's own secrets (e.g. the speech key).
        vault.set_secret("hub", "speech_azure_key", VALUE)
        AppInstall.objects.filter(pk=self.other.pk).update(app_id="hub")
        self.other.refresh_from_db()
        self.refused("secrets.get", {"name": "speech_azure_key"}, install=self.other)

    def test_audit_has_the_name_never_the_value(self):
        self.ok("secrets.set", {"name": "pw", "value": VALUE})
        self.ok("secrets.get", {"name": "pw"})
        self.refused("secrets.set", {"name": "pw", "value": ""}, code="invalid", status=400)
        entries = AuditEntry.objects.filter(op__startswith="secrets.")
        self.assertEqual(entries.count(), 3)
        for entry in entries:
            self.assertEqual(entry.app_id, "cams")
            self.assertNotIn(VALUE, entry.detail)
            self.assertIn("pw", entry.detail)

    def test_bad_input(self):
        self.refused("secrets.get", {"name": "../x"}, code="invalid", status=400)
        self.refused("secrets.set", {"name": "pw", "value": 5}, code="invalid", status=400)
        self.refused("secrets.set", {"name": "pw", "value": "x" * 9000}, code="invalid", status=400)

    def test_no_key_is_a_clean_error(self):
        vault.set_secret("cams", "pw", VALUE)
        vault.set_provider(vault.StaticKeyProvider(("k2", b"\x08" * 32)))
        resp = self.refused("secrets.get", {"name": "pw"}, code="error", status=500)
        self.assertNotIn(VALUE, resp.content.decode())

    def test_rate_limited(self):
        self.assertEqual(sum(limiter.allow("cams", "secrets.set", now=100.0) for _ in range(10)), 5)
        with mock.patch("broker.ratelimit.time.monotonic", return_value=1000.0):
            statuses = [self.call("secrets.get", {"name": "pw"}).status_code for _ in range(25)]
        self.assertEqual(statuses[:20], [200] * 20)
        self.assertIn(429, statuses[20:])

def account_manifest(app_id="ge"):
    m = manifest(id=app_id)
    m["hooks"] = ["account", "account_accept"]
    m["settings"] = [{"key": "email", "label": "Email", "type": "str"},
                     {"key": "password", "label": "Password", "type": "secret"}]
    m["account_settings"] = ["email", "password"]
    return m


class FencedSecretsTests(RpcTestCase):
    """secrets.get_record and the fenced secrets.set (plan §1.4)."""

    def setUp(self):
        super().setUp()
        vault.set_provider(vault.StaticKeyProvider(("k1", b"\x07" * 32)))
        self.addCleanup(vault.set_provider, None)
        self.ge = make_install("ge", manifest=account_manifest(), upstream="http://127.0.0.1:9203")
        patcher = mock.patch.object(limiter, "allow", return_value=True)  # many writes per test
        patcher.start()
        self.addCleanup(patcher.stop)

    def fenced(self, value, rev=None, cred_rev=None, install=None):
        body = {"name": "session_a", "value": value}
        if rev is not None:
            body["rev"] = rev
        if cred_rev is not None:
            body["cred_rev"] = cred_rev
        return self.ok("secrets.set", body, install=install or self.ge)

    def record(self, name="session_a", install=None):
        return self.ok("secrets.get_record", {"name": name}, install=install or self.ge)

    def test_get_record_when_unset_and_set(self):
        rec = self.record()
        self.assertEqual({k: rec[k] for k in ("found", "value", "rev", "fenced")},
                         {"found": False, "value": None, "rev": None, "fenced": True})
        self.assertRegex(rec["cred_rev"], r"^[0-9a-f]{64}$")
        self.fenced("t1", rev=3)
        rec = self.record()
        self.assertEqual((rec["found"], rec["value"], rec["rev"]), (True, "t1", 3))

    def test_cred_rev_is_empty_for_an_app_without_account_settings(self):
        self.assertEqual(self.ok("secrets.get_record", {"name": "x"})["cred_rev"], "")

    def test_the_rev_table(self):
        self.assertEqual(self.fenced("t1", rev=1), {"result": "written", "rev": 1})
        self.assertEqual(self.fenced("t1", rev=1), {"result": "same", "rev": 1})
        self.assertEqual(self.fenced("other", rev=1), {"result": "conflict", "rev": 1})
        self.assertEqual(self.fenced("t2", rev=2), {"result": "written", "rev": 2})
        self.assertEqual(self.fenced("old", rev=1), {"result": "conflict", "rev": 2})
        self.assertEqual(vault.get_record("ge", "session_a"), ("t2", 2))

    def test_an_unversioned_row_is_overwritten_and_a_plain_set_clears_the_rev(self):
        self.ok("secrets.set", {"name": "session_a", "value": "plain"}, install=self.ge)
        self.assertEqual(self.fenced("t5", rev=5), {"result": "written", "rev": 5})
        self.assertIsNone(self.ok("secrets.set", {"name": "session_a", "value": "plain2"}, install=self.ge))
        self.assertEqual(vault.get_record("ge", "session_a"), ("plain2", None))

    def test_cred_changed_writes_nothing(self):
        before = self.record()["cred_rev"]
        self.assertEqual(self.fenced("t1", rev=1, cred_rev=before), {"result": "written", "rev": 1})
        vault.set_secret("ge", "password", "new password")  # what a Settings save does
        after = self.record()["cred_rev"]
        self.assertNotEqual(before, after)
        self.assertEqual(self.fenced("t2", rev=2, cred_rev=before), {"result": "cred_changed"})
        self.assertEqual(vault.get_record("ge", "session_a"), ("t1", 1))
        self.assertEqual(self.fenced("t2", rev=2, cred_rev=after), {"result": "written", "rev": 2})

    def test_every_save_of_a_key_is_a_new_cred_rev_and_other_keys_are_not(self):
        seen = {self.record()["cred_rev"]}
        vault.set_secret("ge", "password", "same")
        seen.add(self.record()["cred_rev"])
        vault.set_secret("ge", "password", "same")  # same value, new nonce
        seen.add(self.record()["cred_rev"])
        AppSetting.objects.create(app_id="ge", key="email", value="a@example.com")
        seen.add(self.record()["cred_rev"])
        self.assertEqual(len(seen), 4)
        AppSetting.objects.create(app_id="ge", key="volume", value=5)
        vault.set_secret("ge", "unrelated", "x")
        self.assertIn(self.record()["cred_rev"], seen)

    def test_bad_fence_arguments(self):
        for rev in (0, -1, True, "1", 1.5):
            with self.subTest(rev=rev):
                self.refused("secrets.set", {"name": "s", "value": "v", "rev": rev}, code="invalid", status=400,
                             install=self.ge)
        self.refused("secrets.set", {"name": "s", "value": "v", "cred_rev": 5}, code="invalid", status=400,
                     install=self.ge)
        self.assertFalse(AppSecret.objects.filter(app_id="ge").exists())

    def test_a_versioned_secret_cant_be_deleted(self):
        self.fenced("t1", rev=4)
        resp = self.refused("secrets.delete", {"name": "session_a"}, code="versioned", status=409, install=self.ge)
        self.assertNotIn("t1", resp.content.decode())
        self.assertEqual(vault.get_record("ge", "session_a"), ("t1", 4))
        with self.assertRaises(vault.Versioned):
            vault.delete_secret("ge", "session_a")
        # Unversioned secrets delete as always.
        self.ok("secrets.set", {"name": "plain", "value": "v"}, install=self.ge)
        self.ok("secrets.delete", {"name": "plain"}, install=self.ge)
        self.assertFalse(AppSecret.objects.filter(app_id="ge", name="plain").exists())

    def test_a_fenced_write_after_the_install_is_gone_is_refused(self):
        from broker.models import AppInstall

        AppInstall.objects.filter(pk=self.ge.pk).delete()
        resp = self.call("secrets.set", {"name": "session_a", "value": "late", "rev": 1}, install=self.ge)
        self.assertIn(resp.status_code, (403, 404))
        self.assertFalse(AppSecret.objects.filter(app_id="ge").exists())

    def test_audit_names_only(self):
        self.fenced("tok-value-xyz", rev=1)
        self.record()
        for entry in AuditEntry.objects.filter(op__startswith="secrets."):
            self.assertNotIn("tok-value-xyz", entry.detail)


class GetRecordFenceTests(TransactionTestCase):
    """get_record reads the value and cred_rev under the install-row lock a Settings save holds (A7), so a
    concurrent save can never pair the old password with the new cred_rev."""

    def setUp(self):
        vault.set_provider(vault.StaticKeyProvider(("k1", b"\x07" * 32)))
        self.addCleanup(vault.set_provider, None)
        self.ge = make_install("ge", manifest=account_manifest(), upstream="http://127.0.0.1:9203")
        vault.set_secret("ge", "password", "old password")

    def test_a_concurrent_settings_save_is_read_whole_or_not_at_all(self):
        import threading

        from django.db import connection, transaction

        from broker import rpc
        from broker.models import AppInstall
        from hub_settings import account

        locked, release, got = threading.Event(), threading.Event(), {}

        def save():  # what app_settings does: the install row, then the write, in one transaction
            try:
                with transaction.atomic():
                    list(AppInstall.objects.select_for_update().filter(pk=self.ge.pk))
                    vault.set_secret("ge", "password", "new password")
                    locked.set()
                    release.wait(10)
            finally:
                connection.close()

        def read():
            try:
                got["rec"] = rpc.secrets_get_record(self.ge, None, {"name": "password"})
            finally:
                connection.close()

        saver = threading.Thread(target=save)
        saver.start()
        self.assertTrue(locked.wait(10))
        reader = threading.Thread(target=read)
        reader.start()
        reader.join(0.5)
        self.assertTrue(reader.is_alive(), "get_record read past an uncommitted Settings save")
        release.set()
        saver.join(10)
        reader.join(10)
        rec = got["rec"]
        self.assertEqual(rec["value"], "new password")
        self.assertEqual(rec["cred_rev"], account.install_cred_rev(self.ge))
