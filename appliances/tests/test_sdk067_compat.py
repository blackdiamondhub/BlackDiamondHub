"""A hub on SDK 0.67 keeps every contract an app built on 0.66 shipped (M8 ruling 1).

0.67 requires ``observe`` on a ControlDef. 0.66's ``to_dict`` always wrote the key (null or a dict), so an
installed app's manifest and the hub's stored approvals still parse; and the schema digest the hub approved
them by is the same, so no admitted authority is lost. The schema and digest below are what bdh-sdk 0.66.0b4
wrote, frozen here byte for byte."""
import json
from types import SimpleNamespace
from unittest import mock

from bdh_sdk import appliance_contracts as contracts
from django.test import SimpleTestCase

from appliances import registry

#: bdh-sdk 0.66.0b4: ``json.dumps(ext.to_dict(), sort_keys=True)`` for a feeder extension with an observed
#: state control and an unobserved action.
SCHEMA_066 = json.loads(
    '{"controls": {"petkit_light": {"alert_external": false, "guest": true, "kind": "state", "label": "Light", '
    '"observe": {"equals": "value", "sensor": "petkit_light_on", "within": 30}, "type": "bool"}, '
    '"petkit_reset": {"alert_external": false, "guest": false, "kind": "action", "label": "Reset desiccant", '
    '"observe": null, "type": "bool"}}, "extends": "pet_feeder/1", "id": "petkit.feeder/1", "minor": 2, '
    '"owner": "petkit", "rate": {}, "sensitivity": "normal", "sensors": {"petkit_desiccant_days": '
    '{"kind": "num", "required": false, "unit": ""}, "petkit_light_on": {"kind": "bool", "required": false, '
    '"unit": ""}}, "title": "PetKit feeder"}')
#: ``schema_digest`` of it under 0.66.0b4.
DIGEST_066 = "42dc9e69ace55c3469cf62c51e5de52b66162a842c8d8d7276b6e49e0cf1fc9c"


class Sdk066ManifestTests(SimpleTestCase):
    def test_a_066_schema_parses_and_keeps_its_digest(self):
        c = contracts.Contract.from_dict(SCHEMA_066)
        contracts.validate_extension(c, "petkit")
        self.assertEqual(contracts.schema_digest(c), DIGEST_066)
        self.assertEqual(c.to_dict(), SCHEMA_066)
        self.assertEqual(c.controls["petkit_light"].observe["sensor"], "petkit_light_on")
        self.assertIsNone(c.controls["petkit_reset"].observe)

    def test_the_registry_still_reads_a_stored_066_schema(self):
        with mock.patch.object(registry, "_row", return_value=SimpleNamespace(schema=SCHEMA_066)):
            got = registry.stored("petkit.feeder/1")
        self.assertIsNotNone(got)
        self.assertEqual(contracts.schema_digest(got), DIGEST_066)

    def test_only_a_schema_without_the_key_is_refused(self):
        # The boundary 0.67 draws: a control dict with no observe key (never written by 0.66) is refused.
        bare = json.loads(json.dumps(SCHEMA_066))
        del bare["controls"]["petkit_reset"]["observe"]
        with self.assertRaises(ValueError):
            contracts.Contract.from_dict(bare)