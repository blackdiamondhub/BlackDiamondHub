"""No browser test races a hold button's timers.

The shared hold (bdh/hold.js, from bdh-sdk) takes a press only on a button that is one of its
own ([data-bdh-hold]) once the script is on the page, and moves through its states on timers
(a result resets to idle by itself). A test that presses before then, or reads its state at a
moment it picked, passes or fails on the runner's speed. (The hub's own hold, which ignored a
press in its first 300 ms and showed it as ``data-armed``, is gone; its attributes stay listed
so they can't come back unchecked.) The rules, checked over every test file that drives a
browser:

1. Presses go through the press helpers. A pointer or touch press (``click_and_hold``, a W3C
   ``pointer_down``, CDP ``Input.dispatchMouseEvent``/``Input.dispatchTouchEvent``) is made only
   in ``HomeEditUiTest.press_down`` or ``HomeEditUiTest.touch`` in hub/tests/test_home_edit_ui.py
   (those, not anything of the same name), and each calls ``arm_if_hold`` first, as a plain
   statement: at run time that finds the exact point the press lands on and waits for the hold
   button there, if any, to take presses. So which element a test presses, what it is called, and what
   ran before do not matter; tests can't get the order wrong. (What a helper forwards is not
   checked: this catches honest mistakes, not hostile helpers.)
2. A hold button's state (``data-hold``; the old ``data-state``, ``data-armed``) is read only
   inside a wait (``WebDriverWait(...).until(...)``), from Python or from JS. A wait returns at
   once if the state is already there, so this costs nothing and removes "read it after a sleep"
   in every statement shape. Writes are fine, and so are ``HOLD_RIG`` and ``HOLD_LOG``, module
   scripts that record every change on their own clock. Other attributes that only start with
   data-hold (``data-hold-ms``, ``data-hold-variant``...) are settings, not state.
3. Inside a ``held(...)`` block, nothing after a fixed ``time.sleep``/``.pause`` checks the hold
   label ("Keep holding", the "\u2026 2" countdown): wait for the state, then read it. Other
   text checks after a sleep are fine.

Not covered: keyboard presses (Space/Enter) and events a test dispatches from JS.
"""
import ast
import re
from pathlib import Path

from django.test import SimpleTestCase

ROOT = Path(__file__).resolve().parents[2]
PRESSES = {"click_and_hold", "pointer_down"}
CDP_PRESS = re.compile(r"^Input\.dispatch(?:Mouse|Touch)Event$")
HELPER_FILE, HELPER_CLASS = "hub/tests/test_home_edit_ui.py", "HomeEditUiTest"
PRESS_HELPERS = {"press_down", "touch"}
GUARD = "arm_if_hold"
WAITS = {"until", "until_not"}
STATE_ATTRS = {"data-hold", "data-state", "data-armed"}
GETTERS = {"get_attribute", "get_dom_attribute", "get_property"}
# A read in JS or CSS: getAttribute/hasAttribute, dataset.x (not an assignment), [data-x...];
# not data-hold-ms and the like.
STATE_JS = re.compile(r"""(?:get|has)Attribute\(\s*['"]data-(?:hold|state|armed)['"]"""
                      r"""|\bdataset\.(?:hold|state|armed)\b(?!\s*=(?!=))|\[data-(?:hold|state|armed)(?![\w-])""")
SCRIPTS_ON_THEIR_OWN_CLOCK = {"HOLD_RIG", "HOLD_LOG"}
HOLD_LABEL = re.compile("Keep holding|\u2026 ?\\[?[12]")
FIXED_WAITS = {"sleep", "pause"}


def _name(call):
    f = call.func
    return f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else ""


def _is_press(node):
    if not isinstance(node, ast.Call):
        return False
    if _name(node) in PRESSES:
        return True
    return (_name(node) == "execute_cdp_cmd" and node.args and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str) and bool(CDP_PRESS.match(node.args[0].value)))


def _is_state_read(node):
    if isinstance(node, ast.Call) and _name(node) in GETTERS and node.args:
        a = node.args[0]
        return isinstance(a, ast.Constant) and a.value in STATE_ATTRS
    return isinstance(node, ast.Constant) and isinstance(node.value, str) and bool(STATE_JS.search(node.value))


def problems(source, filename=HELPER_FILE):
    tree = ast.parse(source)
    parent = {c: n for n in ast.walk(tree) for c in ast.iter_child_nodes(n)}

    def chain(node):
        while node in parent:
            yield node, parent[node]
            node = parent[node]

    def function(node):
        return next((p for _, p in chain(node) if isinstance(p, (ast.FunctionDef, ast.AsyncFunctionDef))), None)

    def helper(fn):
        # One of the real helpers: a method straight in HomeEditUiTest, itself straight in its module.
        cls = parent.get(fn)
        return (fn is not None and fn.name in PRESS_HELPERS and filename == HELPER_FILE
                and isinstance(cls, ast.ClassDef) and cls.name == HELPER_CLASS and parent.get(cls) is tree)

    def guard(stmt):
        value = stmt.value if isinstance(stmt, (ast.Expr, ast.Assign)) else None
        return isinstance(value, ast.Call) and _name(value) == GUARD

    found = []
    for node in ast.walk(tree):
        fn = function(node)
        where = f"{filename}:{getattr(node, 'lineno', 0)} {fn.name if fn else '<module>'}"
        if isinstance(node, ast.With) and any(isinstance(i.context_expr, ast.Call) and _name(i.context_expr) == "held"
                                              for i in node.items):
            slept = False
            for stmt in node.body:
                if slept and any(isinstance(n, ast.Constant) and isinstance(n.value, str) and HOLD_LABEL.search(n.value)
                                 for n in ast.walk(stmt)):
                    found.append(f"{filename}:{stmt.lineno} {fn.name if fn else '<module>'}: "
                                 "HOLD3 checks the hold label after a fixed sleep")
                slept = slept or any(isinstance(n, ast.Call) and _name(n) in FIXED_WAITS for n in ast.walk(stmt))
        if _is_press(node):
            if not helper(fn):
                found.append(f"{where}: HOLD1 presses outside {HELPER_CLASS}.press_down/touch()")
                continue
            # The guard: a plain statement in the helper's own body, before the one that presses.
            stmt = next(c for c, p in chain(node) if p is fn)
            if not any(guard(s) for s in fn.body[:fn.body.index(stmt)]):
                found.append(f"{where}: HOLD1 press helper does not call {GUARD}() first")
        elif _is_state_read(node):
            in_wait = any(isinstance(p, ast.Call) and _name(p) in WAITS and c is not p.func for c, p in chain(node))
            own_clock = any(isinstance(p, ast.Assign) and parent.get(p) is tree
                            and any(isinstance(t, ast.Name) and t.id in SCRIPTS_ON_THEIR_OWN_CLOCK for t in p.targets)
                            for _, p in chain(node))
            if not (in_wait or own_clock):
                found.append(f"{where}: HOLD2 reads a hold button's state outside a wait")
    return sorted(set(found))


def browser_tests():
    for path in sorted(ROOT.rglob("test*.py")):
        if any(p in path.parts for p in ("node_modules", ".venv", "venv", "site-packages")):
            continue
        text = path.read_text(encoding="utf-8")
        if "selenium" in text and path.name != Path(__file__).name:
            yield path, text


def _test(body):
    return "def test_x(self):\n" + "".join("    " + line + "\n" for line in body.strip().splitlines())


def _in_class(body, name=HELPER_CLASS):
    return f"class {name}(SeleniumTestCase):\n" + "".join("    " + line + "\n" for line in body.strip().splitlines())


GUARDED_PRESS_DOWN = """
def press_down(self, element):
    x, y = self.arm_if_hold(element)
    chain = ActionChains(self.browser)
    chain.w3c_actions.pointer_action.move_to_location(x, y)
    chain.click_and_hold().perform()
"""


# Shapes the rules must flag, with the rule. The first ones are what an earlier, statement-shape
# version of this lint let through.
FLAGGED = {
    "press with click_and_hold(element)": ("HOLD1", _test("""
ActionChains(self.browser).click_and_hold(button).perform()
""")),
    "press after a wait on a different button": ("HOLD1", _test("""
self.wait_armed(other)
ActionChains(self.browser).move_to_element(button).click_and_hold().perform()
""")),
    "press after a wait that may not run": ("HOLD1", _test("""
if again:
    self.wait_armed(button)
ActionChains(self.browser).move_to_element(button).click_and_hold().perform()
""")),
    "W3C pointer_down": ("HOLD1", _test("""
a = ActionBuilder(self.browser)
a.pointer_action.move_to(button).pointer_down()
a.perform()
""")),
    "CDP mouse press": ("HOLD1", _test("""
self.browser.execute_cdp_cmd("Input.dispatchMouseEvent", {"type": "mousePressed", "x": 5, "y": 5})
""")),
    "press helper without the guard": ("HOLD1", _in_class("""
def press_down(self, element):
    ActionChains(self.browser).move_to_element(element).click_and_hold().perform()
""")),
    "press helper guarded only in a branch": ("HOLD1", _in_class("""
def press_down(self, element):
    if element.tag_name == "button":
        self.arm_if_hold(element)
    ActionChains(self.browser).move_to_element(element).click_and_hold().perform()
""")),
    "press helper guarded after the press": ("HOLD1", _in_class("""
def touch(self, kind, x=0, y=0):
    self.browser.execute_cdp_cmd("Input.dispatchTouchEvent", {"type": kind, "touchPoints": []})
    self.arm_if_hold((x, y))
""")),
    # Only the real helpers may press: not one of the same name somewhere else.
    "a guarded press_down in another module": ("HOLD1", _in_class(GUARDED_PRESS_DOWN), "hub/tests/test_other_ui.py"),
    "a guarded press_down in another class": ("HOLD1", _in_class(GUARDED_PRESS_DOWN, "OtherUiTest")),
    "a guarded press_down at module level": ("HOLD1", GUARDED_PRESS_DOWN),
    "a guarded press_down inside a test": ("HOLD1", _in_class(_test(GUARDED_PRESS_DOWN))),
    "state read into a local": ("HOLD2", _test("""
self.press(button, 0.6)
s = button.get_attribute("data-state")
self.assertEqual(s, "idle")
""")),
    "state helper outside a wait": ("HOLD2", _test("""
state = lambda b: b.get_attribute("data-state")  # noqa: E731
time.sleep(0.3)
self.assertEqual(state(button), "idle")
""")),
    "POST check first, then the state": ("HOLD2", _test("""
self.press(button, 0.6)
time.sleep(0.3)
self.assertEqual(posts(), 0)
self.assertEqual(button.get_attribute("data-state"), "idle")
""")),
    "bare assert": ("HOLD2", _test("""
time.sleep(0.3)
assert button.get_dom_attribute("data-state") == "idle"
""")),
    "data-hold read into a local": ("HOLD2", _test("""
self.press(button, 0.6)
time.sleep(0.3)
self.assertEqual(button.get_attribute("data-hold"), "idle")
""")),
    "data-hold read in JS": ("HOLD2", _test("""
got = self.js("return [arguments[0].dataset.hold, arguments[0].textContent]", button)
""")),
    "data-hold in a selector": ("HOLD2", _test("""
self.assertTrue(self.browser.find_elements(By.CSS_SELECTOR, '.bdh-hold[data-hold="pending"]'))
""")),
    "data-hold read by getAttribute": ("HOLD2", _test("""
self.assertEqual(self.js("return arguments[0].getAttribute('data-hold')", button), "ok")
""")),
    "armed read once": ("HOLD2", _test("""
self.assertIsNotNone(button.get_attribute("data-armed"))
""")),
    "state read in JS": ("HOLD2", _test("""
self.assertEqual(self.js("return arguments[0].dataset.state", button), "idle")
""")),
    "state read in a selector": ("HOLD2", _test("""
self.assertTrue(self.browser.find_elements(By.CSS_SELECTOR, '.bdh-hold[data-state="pending"]'))
""")),
    "the rig's reads anywhere else": ("HOLD2", """
PROBE = "return document.querySelector('.bdh-hold').getAttribute('data-state')"
"""),
    # Any data-state, not only a hold button's: in this repo only hold.js sets it, and whatever
    # sets it, a wait is the right way to read it.
    "another widget's data-state after a sleep": ("HOLD2", _test("""
time.sleep(0.3)
self.assertEqual(dialog.get_attribute("data-state"), "open")
""")),
    # The countdown race from #502: a held button's label read at a moment the test picked.
    "hold label after a sleep in held()": ("HOLD3", _test("""
with self.held(button):
    time.sleep(0.3)
    assert "Keep holding" in button.text
""")),
    "countdown after a sleep in held()": ("HOLD3", _test("""
with self.held(button):
    time.sleep(0.3)
    label = button.text
    self.assertRegex(label, "\\u2026 [12]$")
""")),
}
PASSING = {
    "presses through the helpers, on any element, armed or not": _test("""
self.press(button, 0.6)
self.press(ok_button, 0.2)
self.hold(self.already_armed_button())
with self.held(tile):
    time.sleep(0.8)
    ActionChains(self.browser).move_by_offset(200, 0).perform()
button.click()
"""),
    "the real press helper, guarded": _in_class(GUARDED_PRESS_DOWN),
    "the real touch helper, guarded": _in_class("""
def touch(self, kind, x=0, y=0):
    self.arm_if_hold((x, y) if kind == "touchStart" else None)
    self.browser.execute_cdp_cmd("Input.dispatchTouchEvent", {"type": kind, "touchPoints": []})
"""),
    "hold label read once the state says so": _test("""
with self.held(button):
    self.wait_state(button, "holding")
    label = button.text
self.assertRegex(label, "^Keep holding\\u2026 [12]$")
"""),
    "other text after a sleep in held()": _test("""
with self.held(cell):
    time.sleep(0.8)
    self.assertEqual(menu.text, "Edit home screen")
"""),
    "a gesture's own pause before release": _test("""
ActionChains(self.browser).pause(0.6).release().perform()
self.assertEqual(len(self.browser.find_elements(By.CSS_SELECTOR, ".bdh-hold")), 1)
"""),
    "a no-POST window after waiting for the state": _test("""
self.press(button, 0.6)
self.wait_state(button, "idle")
time.sleep(0.3)
self.assertEqual(posts(), 0)
"""),
    "state read in a wait, from Python and JS": _test("""
WebDriverWait(self.browser, 3).until(lambda d: button.get_attribute("data-state") == "holding")
WebDriverWait(self.browser, 3).until(lambda d: d.execute_script("return arguments[0].dataset.armed !== undefined", button))
WebDriverWait(self.browser, 3).until_not(lambda d: d.find_elements(By.CSS_SELECTOR, '[data-state="pending"]'))
"""),
    "data-hold read in a wait": _test("""
WebDriverWait(self.browser, 3).until(lambda d: button.get_attribute("data-hold") == "pending")
WebDriverWait(self.browser, 3).until(lambda d: d.execute_script("return arguments[0].dataset.hold === 'ok'", button))
"""),
    "the hold's settings, not its state": _test("""
self.assertEqual(button.get_attribute("data-hold-ms"), "1500")
self.assertEqual(button.get_attribute("data-hold-variant"), "bar")
self.js("return document.querySelector('[data-hold-tone=danger]').dataset.holdMs")
self.browser.find_elements(By.CSS_SELECTOR, ".he-menu [data-hold-variant]")
"""),
    "data-hold writes": _test("""
self.js("bdh.hold.state(arguments[0], 'err', {label: 'Not uninstalled', reset: 0})", button)
self.js("arguments[0].dataset.hold = 'err'", button)
"""),
    "the log, on its own clock": """
HOLD_LOG = "new MutationObserver(() => log.push(b.getAttribute('data-hold'))).observe(b, {attributes: true});"
""",
    "state writes": _test("""
self.js("arguments[0].dataset.state = 'err'", button)
self.js("arguments[0].setAttribute('data-state', 'err')", button)
"""),
    "the rig, on its own clock": """
HOLD_RIG = "const yes = b.getAttribute('data-state') === 'holding'; b.hasAttribute('data-armed');"
""",
}


def rules(source, filename=HELPER_FILE):
    return sorted({p.split(" ")[2] for p in problems(source, filename)})


class HoldLintTest(SimpleTestCase):
    def test_no_browser_test_races_a_hold_button(self):
        seen = 0
        found = []
        for path, text in browser_tests():
            seen += 1
            found += problems(text, path.relative_to(ROOT).as_posix())
        self.assertGreater(seen, 0, "found no browser tests to check")
        self.assertEqual(found, [])

    def test_it_flags_each_racy_shape(self):
        for label, (rule, source, *filename) in FLAGGED.items():
            with self.subTest(label):
                self.assertEqual(rules(source, *filename), [rule])

    def test_it_passes_the_safe_shapes(self):
        for label, source in PASSING.items():
            with self.subTest(label):
                self.assertEqual(problems(source), [])

    def test_the_hold_tests_use_the_guarded_helpers(self):
        # The rules only bite if the helpers they point at exist and are the guarded kind.
        text = (ROOT / "hub/tests/test_home_edit_ui.py").read_text(encoding="utf-8")
        tree = ast.parse(text)
        defined = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
        self.assertLessEqual(PRESS_HELPERS | {GUARD, "wait_armed", "wait_state", "held"}, defined)
        self.assertTrue(any(_is_press(n) for n in ast.walk(tree)), "the hold tests press nothing")
