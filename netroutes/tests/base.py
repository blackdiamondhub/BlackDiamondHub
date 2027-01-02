"""The shared set-up: Sun Peaks' route pinned and mapped, the key in the vault, a fake console, the
device_control install granted ``unifi.route:tvs_via_usa`` and an admin's session."""
import json
import uuid
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from appliances.tests.test_consumer import consumer_install, session_for
from broker import tickets, visitor
from broker.tests.base import auth, reset_broker
from hub_settings import vault
from netroutes import core, ops
from netroutes.models import RouteConfig, RouteOp, RouteTv

from . import fixtures as fx

PERM = "unifi.route:" + fx.ROUTE


def configure(routes_pinned=True, tvs=True):
    cfg = RouteConfig.objects.create(name=fx.ROUTE, cert_sha256=fx.PIN)
    if routes_pinned:
        cfg.route_id, cfg.iface_id, cfg.placeholder_mac = fx.TV_ID, fx.IFACE, fx.SONOS
        cfg.vlan_route_id, cfg.vlan_network_id = fx.VLAN_ID, fx.VLAN_NET
        cfg.save()
    if tvs:
        for key, mac in (("office", fx.OFFICE), ("master_bedroom", fx.MASTER), ("basement_master", fx.BASEMENT)):
            RouteTv.objects.create(route=cfg, key=key, macs=[mac])
    vault.set_secret(core.VAULT_OWNER, core.KEY_NAME, fx.KEY)
    return cfg


class Setup:
    """Mixed into a TestCase or TransactionTestCase."""

    def set_up_route(self, **kw):
        over = override_settings(HUB_NETWORK_ROUTES=fx.SITE_TABLES)
        over.enable()
        self.addCleanup(over.disable)
        reset_broker()
        self.addCleanup(reset_broker)
        ops.register()  # another suite's clean-up may have emptied the mint's registry
        vault.set_provider(vault.StaticKeyProvider(("k1", b"\x07" * 32)))
        self.addCleanup(vault.set_provider, None)
        self.fake = fx.FakeConsole()
        patcher = mock.patch.object(core, "console", self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.cfg = configure(**kw)
        self.admin = get_user_model().objects.create_user("stefan", is_staff=True, first_name="Stefan")
        self.app = consumer_install("device_control", perms=(PERM,), first_party=False)
        self.sk = session_for(self.admin)

    def cfg_version(self):
        return RouteConfig.objects.get(name=fx.ROUTE).cfg_version

    def mint(self, tv="office", on=True, rid=None, sk=None, uid="admin", cfg=None, install=None, route=fx.ROUTE):
        install = install or self.app
        install.refresh_from_db()
        sk = sk or self.sk
        rid = rid or uuid.uuid4().hex[:16]
        args = {"route": route, "tv": tv, "on": on, "cfg": self.cfg_version() if cfg is None else cfg}
        ticket = tickets.mint_action(app_id=install.app_id, install_pk=install.pk, generation=install.generation,
                                     session_key=sk, user_id=self.admin.pk if uid == "admin" else uid,
                                     vid=visitor.vid(sk), op=ops.OP_SET, args=args, request_id=rid)
        return {"route": route, "tv": tv, "on": on, "ticket": ticket, "vid": visitor.vid(sk), "request_id": rid}

    def rpc(self, op, payload, install=None):
        install = install or self.app
        install.refresh_from_db()
        return self.client.post(f"/_broker/rpc/{op}", json.dumps(payload), content_type="application/json",
                                SERVER_PORT="8099", HTTP_AUTHORIZATION=auth(install))

    def set(self, payload, install=None):
        return self.rpc(ops.OP_SET, payload, install)

    def ok(self, resp):
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()["result"]

    def refused(self, resp, code, status=None):
        self.assertNotEqual(resp.status_code, 200, resp.content)
        if status is not None:
            self.assertEqual(resp.status_code, status, resp.content)
        self.assertEqual(resp.json()["error"]["code"], code, resp.content)

    def toggle(self, tv="office", on=True):
        return self.ok(self.set(self.mint(tv, on)))

    def last_op(self):
        return RouteOp.objects.filter(kind="set").order_by("-pk").first()


class Base(Setup, TestCase):
    def setUp(self):
        super().setUp()
        self.set_up_route()
