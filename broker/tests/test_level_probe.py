"""The supervisor's hub-level probe (``GET /_broker/level``) is never an app's activity.

bdh-supervisor's ``fence_hub_level`` asks it on every reconcile pass (about every
15 s) while an app with ``min_hub > 0`` runs, with no credential. If it counted
as activity it would keep on-demand apps awake and refresh their trust window
for as long as they run. tests/e2e/stack_test.py relies on this to leave the
probe out of the app traffic it watches.
"""
import json
from unittest import mock

from django.test import TestCase

from broker import lifecycle, supervisor
from broker.models import AppInstall, AuditEntry

from .base import auth, make_install, reset_broker

LEVEL = "/_broker/level"


class LevelProbeNotAppActivityTests(TestCase):
    def setUp(self):
        reset_broker()
        self.addCleanup(reset_broker)
        self.app = make_install()
        p = mock.patch.object(lifecycle, "managed", return_value=True)
        p.start()
        self.addCleanup(p.stop)
        # Any supervisor call (activity, start, a running check) would be app-scoped.
        self.sup = []
        for name in ("activity", "aactivity", "start", "astart"):
            p = mock.patch.object(supervisor, name, side_effect=lambda *a, _n=name, **k: self.sup.append(_n))
            p.start()
            self.addCleanup(p.stop)

    def marks(self):
        return dict(lifecycle._running_until), dict(lifecycle._last_activity)

    def row(self):
        return AppInstall.objects.filter(pk=self.app.pk).values().get()

    def test_the_probe_never_refreshes_an_app(self):
        before, audits = self.row(), AuditEntry.objects.count()
        # As the supervisor sends it (no credential), and even carrying an app's token.
        for headers in ({}, {"HTTP_AUTHORIZATION": auth(self.app)}):
            for method in (self.client.get, self.client.head):
                resp = method(LEVEL, SERVER_PORT="8099", **headers)
                self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.marks(), ({}, {}))
        self.assertEqual(self.sup, [])
        self.assertEqual(AuditEntry.objects.count(), audits)
        self.assertEqual(self.row(), before)

    def test_negative_control_an_app_call_does(self):
        resp = self.client.post("/_broker/rpc/state.keys", json.dumps({"app": self.app.app_id}), SERVER_PORT="8099",
                                content_type="application/json", HTTP_AUTHORIZATION=auth(self.app))
        self.assertNotEqual(resp.status_code, 403, resp.content)  # authenticated as the app
        self.assertIn(self.app.app_id, self.marks()[0])
