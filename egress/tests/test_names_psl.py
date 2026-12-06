"""The vendored name rules and Public Suffix List: same vectors as the gateway and the catalog."""
import hashlib
import json
import re
from pathlib import Path

from django.test import SimpleTestCase

from egress import names as N
from egress import psl

DATA = Path(__file__).resolve().parent.parent / "data"
CHECK = re.compile(r"^checkPublicSuffix\((null|'[^']*'), (null|'[^']*')\);")


def _arg(text):
    return None if text == "null" else text[1:-1]


class NamesTests(SimpleTestCase):
    def test_module_is_the_shared_copy(self):
        # One file vendored byte-for-byte into the gateway, the hub and the catalog.
        self.assertEqual(N.digest(), N.SHA)

    def test_shared_vectors(self):
        vectors = json.loads((DATA / "names_vectors.json").read_text(encoding="utf-8"))
        for given, want in vectors["host"]:
            with self.subTest(host=given):
                self.assertEqual(N.canonical_host(given), want)
        for given, default, want in vectors["authority"]:
            with self.subTest(authority=given):
                got = N.split_authority(given, default)
                self.assertEqual(list(got) if got else None, want)

    def test_sentinels_and_app_ids(self):
        for value in ("(invalid)", "(other)", "", "?"):
            self.assertTrue(N.valid_recorded(value))
        self.assertFalse(N.valid_recorded("Example.com"))  # recorded values are already canonical
        self.assertTrue(N.valid_app("weather"))
        self.assertTrue(N.valid_app("(unmapped)"))
        self.assertFalse(N.valid_app("Weather"))
        self.assertFalse(N.valid_app("a" * 65))


class PslTests(SimpleTestCase):
    def test_upstream_test_vectors(self):
        checked = 0
        for line in (DATA / "test_psl.txt").read_text(encoding="utf-8").splitlines():
            m = CHECK.match(line.strip())
            if not m:
                continue
            given, want = _arg(m.group(1)), _arg(m.group(2))
            host = N.canonical_host(given) if given is not None else None
            got = psl.registrable(host) if host else None
            with self.subTest(given=given):
                self.assertEqual(got, N.canonical_host(want) if want else None)
            checked += 1
        self.assertGreater(checked, 50)

    def test_provenance_matches_the_vendored_list(self):
        prov = psl.provenance()
        self.assertEqual(prov["sha256"], psl.list_sha256())
        self.assertEqual(prov["sections"], ["ICANN", "PRIVATE"])
        self.assertTrue(prov["version"] and prov["commit"])
        self.assertEqual(prov["sha256"], hashlib.sha256((DATA / "public_suffix_list.dat").read_bytes()).hexdigest())

    def test_grouping(self):
        self.assertEqual(psl.domain_of("api.openweathermap.org"), "openweathermap.org")
        self.assertEqual(psl.domain_of("www.example.co.uk"), "example.co.uk")
        # PRIVATE section: a shared host's tenant is its own domain.
        self.assertEqual(psl.domain_of("tenant-a.github.io"), "tenant-a.github.io")
        self.assertEqual(psl.domain_of("203.0.113.7"), "203.0.113.7")
        self.assertEqual(psl.domain_of("(other)"), "(other)")
        self.assertEqual(psl.domain_of("github.io"), "github.io")  # a suffix keeps its name
