"""The release-gate tools: the vendored list and its updater, the baseline export, and the data files in git."""
import io
import json
import subprocess
from pathlib import Path

from django.core.management import call_command
from django.test import SimpleTestCase, TestCase

from egress import baseline, psl, psl_update
from egress.models import CATALOG, NEW, REVIEWED, EgressDomain

DATA = Path(psl.__file__).resolve().parent / "data"
REPO = DATA.parents[1]


class VendoredListTests(SimpleTestCase):
    def test_upstream_vectors_pass_on_the_vendored_list(self):
        n = psl_update.check_vectors((DATA / "public_suffix_list.dat").read_text("utf-8"),
                                     (DATA / "test_psl.txt").read_text("utf-8"))
        self.assertGreaterEqual(n, 50)

    def test_provenance_matches_the_file(self):
        import hashlib

        meta = json.loads((DATA / "psl.json").read_text())
        text = (DATA / "public_suffix_list.dat").read_bytes()
        self.assertEqual(meta["sha256"], hashlib.sha256(text).hexdigest())
        self.assertEqual(meta["version"], psl_update.version_of(text.decode("utf-8")))
        self.assertTrue(meta["commit"])

    def test_a_broken_list_fails_the_vectors(self):
        text = (DATA / "public_suffix_list.dat").read_text("utf-8") + "\nexample.com\n"  # a rule that isn't there
        with self.assertRaises(AssertionError):
            psl_update.check_vectors(text, (DATA / "test_psl.txt").read_text("utf-8"))

    def test_preview_lists_regrouped_baseline_domains(self):
        old = "// VERSION: a\ncom\nuk\nco.uk\n"
        new = "// VERSION: b\ncom\nuk\nco.uk\nexample.com\n"
        out = psl_update.preview(old, new, {"v": 1, "apps": {"weather": {"domains": ["api.example.com",
                                                                                     "bbc.co.uk"]}}})
        self.assertIn("Rules added: 1, removed: 0.", out)
        self.assertIn("| weather | api.example.com | example.com | api.example.com |", out)
        self.assertNotIn("bbc.co.uk |", out)
        self.assertIn("couldn't be read", psl_update.preview(old, new, None))
        self.assertIn("No baseline domain regroups.", psl_update.preview(old, old, {"v": 1, "apps": {}}))

    def test_the_data_files_are_tracked(self):
        # *.json is ignored repo-wide: the list's provenance and the name
        # vectors must not be (a clean checkout would lose them).
        files = ["egress/data/psl.json", "egress/data/names_vectors.json", "egress/data/public_suffix_list.dat",
                 "egress/data/test_psl.txt", "egress/tests/data/s2_posts.json"]
        try:
            out = subprocess.run(["git", "check-ignore", "--no-index", *files], cwd=REPO, capture_output=True,
                                 text=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            self.skipTest("no git here")
        if out.returncode not in (0, 1):
            self.skipTest("not a git checkout")
        self.assertEqual(out.stdout.strip(), "", "ignored by .gitignore")

    def test_the_monthly_update_workflow_exists(self):
        wf = (REPO / ".github" / "workflows" / "psl-update.yml").read_text("utf-8")
        self.assertIn("schedule:", wf)
        self.assertIn("python -m egress.psl_update", wf)


class ExportTests(TestCase):
    def test_export_carries_listed_and_reviewed_domains_only(self):
        baseline.apply({"weather": frozenset({"openweathermap.org"})})
        now = __import__("django.utils.timezone", fromlist=["now"]).now()
        for app, domain, status in (("weather", "example.net", REVIEWED), ("weather", "tracker.example", NEW),
                                    ("weather", "203.0.113.9", REVIEWED), ("frame", "unsplash.com", REVIEWED),
                                    ("frame", "(other)", CATALOG)):
            EgressDomain.objects.create(app_id=app, domain=domain, status=status, first_seen=now, last_seen=now)
        out = io.StringIO()
        call_command("egress_baseline", "--export", stdout=out)
        data = json.loads(out.getvalue())
        self.assertEqual(data["v"], 1)
        self.assertEqual(data["apps"]["weather"]["domains"], ["example.net", "openweathermap.org"])
        self.assertEqual(data["apps"]["frame"]["domains"], ["unsplash.com"])
        out = io.StringIO()
        call_command("egress_baseline", "--export", "frame", stdout=out)
        self.assertEqual(list(json.loads(out.getvalue())["apps"]), ["frame"])

    def test_bad_app_id(self):
        from django.core.management.base import CommandError

        with self.assertRaises(CommandError):
            call_command("egress_baseline", "--export", "../etc", stdout=io.StringIO())
