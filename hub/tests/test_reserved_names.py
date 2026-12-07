"""No form control may be named like a property of its form.

``<input name="action">`` (or ``id="action"``) makes ``form.action`` that
input, in every script on the page, whatever the access style: the Off hold
once posted to "[object HTMLInputElement]". So no control in a hub template,
or a template the SDK ships to apps, may carry a reserved ``name`` or ``id``,
whether or not a script reads that property today. Controls are input,
select, textarea, button, output, fieldset, object, img, and any element
tied to a form with ``form=``. Scripts that build markup are scanned too.
"""
import importlib.util
import re
from pathlib import Path

from django import forms
from django.apps import apps
from django.test import SimpleTestCase

from .test_holds import ROOT, ui_files

# HTMLFormElement's own members, then the Element/Node/HTMLElement members a
# script is likely to read off a form.
RESERVED = frozenset("""
    acceptCharset action autocomplete checkValidity elements encoding enctype length method name
    noValidate rel relList reportValidity requestSubmit reset submit target
    id className classList style dataset hidden title lang dir tagName nodeName nodeType
    parentNode parentElement children childNodes firstChild lastChild attributes ownerDocument
    innerHTML outerHTML textContent innerText querySelector querySelectorAll getAttribute
    setAttribute removeAttribute hasAttribute addEventListener removeEventListener dispatchEvent
    closest contains matches focus blur click onsubmit onreset
""".split())
CONTROLS = {"input", "select", "textarea", "button", "output", "fieldset", "object", "img"}
TEMPLATE_COMMENTS = re.compile(r"\{#.*?#\}|\{%\s*comment\s*%\}.*?\{%\s*endcomment\s*%\}|<!--.*?-->", re.S)
TAG = re.compile(r"""<([a-zA-Z][a-zA-Z0-9-]*)\b((?:[^<>"']|"[^"]*"|'[^']*')*)>""", re.S)
ATTR = re.compile(r"""(?<![\w:.-])(name|id|form)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+))""", re.I)
# Scripts that set a name or id on an element they build.
JS_SET = re.compile(r"""setAttribute\(\s*['"](name|id)['"]\s*,\s*['"]([A-Za-z]+)['"]\s*\)""")


def reserved_controls(text):
    """``[(line, tag, attr, value)]`` for each control in ``text`` named or id'd like a form property."""
    text = TEMPLATE_COMMENTS.sub(lambda m: "\n" * m.group(0).count("\n"), text)
    found = []
    for m in TAG.finditer(text):
        tag = m.group(1).lower()
        attrs = {}
        for a in ATTR.finditer(m.group(2)):
            attrs.setdefault(a.group(1).lower(), next(v for v in a.groups()[1:] if v is not None))
        if tag not in CONTROLS and "form" not in attrs:
            continue
        for key in ("name", "id"):
            if attrs.get(key) in RESERVED:
                found.append((text.count("\n", 0, m.start()) + 1, tag, key, attrs[key]))
    for m in JS_SET.finditer(text):
        if m.group(2) in RESERVED:
            found.append((text.count("\n", 0, m.start()) + 1, "script", m.group(1), m.group(2)))
    return found


def sdk_files():
    """Templates and scripts the installed bdh-sdk ships to every app."""
    spec = importlib.util.find_spec("bdh_sdk")
    if spec is None or not spec.submodule_search_locations:
        return
    for base in spec.submodule_search_locations:
        for path in sorted(Path(base).rglob("*")):
            if path.suffix in (".html", ".js") and path.is_file() and not path.name.endswith(".min.js"):
                yield f"bdh_sdk/{path.relative_to(base).as_posix()}", path.read_text(encoding="utf-8", errors="replace")


class ReservedNameTest(SimpleTestCase):
    def test_no_hub_control_is_named_like_a_form_property(self):
        found = {rel: hits for rel, text in ui_files() if (hits := reserved_controls(text))}
        self.assertEqual(found, {}, "rename these controls (and what reads them): they hide a form property")

    def test_no_sdk_template_names_a_control_like_a_form_property(self):
        files = list(sdk_files())
        self.assertTrue(any(rel.endswith(".html") for rel, _ in files), "bdh_sdk ships no templates?")
        found = {rel: hits for rel, text in files if (hits := reserved_controls(text))}
        self.assertEqual(found, {})

    def test_no_hub_form_has_a_reserved_field(self):
        from django.urls import get_resolver

        get_resolver().url_patterns  # imports every view, and so every form the hub renders
        mine = {c.name.split(".")[0] for c in apps.get_app_configs() if Path(c.path).is_relative_to(ROOT)}
        seen, todo, found = set(), [forms.BaseForm], []
        while todo:
            cls = todo.pop()
            for sub in cls.__subclasses__():
                if sub in seen:
                    continue
                seen.add(sub)
                todo.append(sub)
                if sub.__module__.split(".")[0] in mine:
                    found += [f"{sub.__module__}.{sub.__name__}.{f}" for f in sub.base_fields if f in RESERVED]
        self.assertEqual(found, [])

    def test_names_the_hub_renders_from_data_are_not_reserved(self):
        # details.html names each identity field's input after it.
        from appliances import identity

        self.assertEqual(sorted(set(identity.NAMES) & RESERVED), [])

    def test_the_scan_catches_each_way_and_passes_the_rest(self):
        self.assertEqual(reserved_controls('<input type="hidden" name="action" value="x">'),
                         [(1, "input", "name", "action")])
        self.assertEqual(reserved_controls("<button id='reset'>Reset</button>"), [(1, "button", "id", "reset")])
        self.assertEqual(reserved_controls('<select name=method></select>'), [(1, "select", "name", "method")])
        self.assertEqual(reserved_controls('<div form="f" name="submit"></div>'), [(1, "div", "name", "submit")])
        self.assertEqual(reserved_controls('<p>\n<textarea\n  name="elements"></textarea>'),
                         [(2, "textarea", "name", "elements")])
        self.assertEqual(reserved_controls("b.setAttribute('name', 'target');"), [(1, "script", "name", "target")])
        # Not a control, not reserved, a comment, or a property read in a script: all pass.
        self.assertEqual(reserved_controls('<form id="hm-form" name="x" action="/a/"></form>'), [])
        self.assertEqual(reserved_controls('<div id="name"></div><input name="op" data-name="action">'), [])
        self.assertEqual(reserved_controls('{# <input name="action"> #}<!-- <input name="id"> -->'), [])
        self.assertEqual(reserved_controls("<script>if (message.action === 'x') f.getAttribute('action');</script>"), [])
        self.assertEqual(reserved_controls('<input name="{{ field.name }}" value="{{ form.action }}">'), [])
