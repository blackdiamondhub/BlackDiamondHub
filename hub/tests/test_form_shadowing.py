"""A form control named like a form property hides that property from scripts.

``<input name="action">`` makes ``form.action`` that input, so a hold that
posted to ``off.action`` fetched "[object HTMLInputElement]" and never turned
anything off. In a template whose script reads one of these properties, no
control may carry that name; read ``form.getAttribute('action')`` (or rename
the control) instead.
"""
import re

from django.test import SimpleTestCase

from .test_holds import COMMENTS, ui_files

PROPS = ("action", "method", "submit", "reset", "elements", "target", "enctype", "requestSubmit")
SCRIPT = re.compile(r"<script\b[^>]*>(.*?)</script>", re.S | re.I)
READ = re.compile(r"\.(%s)\b(?!\s*=[^=])" % "|".join(PROPS))
NAMED = re.compile(r"""\bname\s*=\s*["'](%s)["']""" % "|".join(PROPS))


def shadowed(text):
    """The form properties ``text``'s scripts read that a control in it also names."""
    scripts = " ".join(SCRIPT.findall(COMMENTS.sub("", text)))
    read = set(READ.findall(scripts))
    return sorted(read & set(NAMED.findall(text)))


class FormShadowingTest(SimpleTestCase):
    def test_no_script_reads_a_form_property_a_control_shadows(self):
        found = {rel: names for rel, text in ui_files() if rel.endswith(".html") and (names := shadowed(text))}
        self.assertEqual(found, {}, "read these with form.getAttribute(...) or rename the control")

    def test_the_scan_sees_a_shadowed_read(self):
        bad = '<form id="f"><input type="hidden" name="action" value="x"></form><script>fetch(f.action)</script>'
        self.assertEqual(shadowed(bad), ["action"])
        self.assertEqual(shadowed(bad.replace("f.action", "f.getAttribute('action')")), [])
        # A Django template variable outside a script isn't a read.
        self.assertEqual(shadowed('<input name="action" value="{{ posted.action }}">'), [])
