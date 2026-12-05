"""Home screen sections in edit mode (hub/static/hub/home_edit.js), in a real browser.

Rename a section in place, make a new one, move a tile to a section from its
menu, remove a section a person made, and keep an empty one out of sight
outside edit mode: on the wall screen (1920 x 1080, with the hub's own
keyboard) and on a phone (390 x 844).
"""
import time

from django.contrib.auth.models import User
from django.test import tag
from selenium.webdriver.common.actions.action_builder import ActionBuilder
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import WebDriverWait

from BlackDiamondHub.tests import FULL_HOMEPAGE
from hub.modes import tiles_for_mode
from hub_settings.models import AppSetting
from tests.selenium_helpers import SeleniumTestCase, login_via_browser, wait_for_paint

# The module, not its TestCase: one bound to a name here would run here too.
from . import test_home_edit_ui as edit_ui

SPY = edit_ui.SPY

WALL = (1920, 1080, False)
PHONE = (390, 844, True)
DUP = "There\u2019s already a section called \u201c{}\u201d."


def stored_groups():
    return AppSetting.objects.get(key="home_layout").value["groups"]


@tag("selenium")
@FULL_HOMEPAGE
class HomeSectionsUiTest(SeleniumTestCase):
    # The home editor tests' press helpers: every press goes through them (test_selenium_hold_lint).
    js = edit_ui.HomeEditUiTest.js
    tiles = edit_ui.HomeEditUiTest.tiles
    hold = edit_ui.HomeEditUiTest.hold
    arm_if_hold = edit_ui.HomeEditUiTest.arm_if_hold
    press_down = edit_ui.HomeEditUiTest.press_down
    held = edit_ui.HomeEditUiTest.held
    wait_armed = edit_ui.HomeEditUiTest.wait_armed
    menu_rows = edit_ui.HomeEditUiTest.menu_rows
    bar_button = edit_ui.HomeEditUiTest.bar_button

    def first_tile(self, key):
        """The first tile shown in section ``key`` (not the lodge card)."""
        return next(c for c in self.pane(key).find_elements(By.CSS_SELECTOR, ".hub-cell[data-tile-id]")
                    if c.is_displayed() and c.get_attribute("data-tile-id") != "hub:lodge")

    def setUp(self):
        super().setUp()
        self.browser.delete_all_cookies()
        User.objects.create_superuser("admin", "a@example.com", "pw-12345")
        self.logged_in = False

    def tearDown(self):
        self.js("window.hubEdit && hubEdit._leave(); try { localStorage.removeItem('hub-kb'); } catch (e) {}")
        self.size(WALL)
        super().tearDown()

    def size(self, size):
        width, height, mobile = size
        self.browser.execute_cdp_cmd("Emulation.setDeviceMetricsOverride", {
            "width": width, "height": height, "deviceScaleFactor": 1, "mobile": mobile})

    def home(self, size, keyboard=False):
        """The home screen at ``size``, signed in as an admin; the hub keyboard on if asked."""
        self.size(size)
        if not self.logged_in:
            login_via_browser(self.browser, self.live_server_url, "admin", "pw-12345")
            self.logged_in = True
        self.browser.get(self.live_server_url + "/")
        self.js("localStorage.setItem('hub-kb', arguments[0] ? 'on' : 'off')", keyboard)
        self.browser.get(self.live_server_url + "/")
        wait_for_paint(self.browser)
        WebDriverWait(self.browser, 10).until(lambda d: d.execute_script("return !!window.hubEdit"))
        self.browser.execute_script(SPY)

    def enter_edit(self):
        self.hold(self.tiles()[0])
        next(r for r in self.menu_rows() if r.text.strip() == "Edit home screen").click()
        self.wait_editing(True)

    def wait_editing(self, on):
        WebDriverWait(self.browser, 5).until(
            lambda d: d.execute_script("return document.body.classList.contains('hub-editing')") == on)

    def done(self):
        saves = self.js("return window.__saves.length")
        self.bar_button("Done").click()
        WebDriverWait(self.browser, 10).until(lambda d: d.execute_script("return window.__saves.length") > saves)
        self.assertEqual(self.js("return window.__saves")[-1][1], 200)
        self.wait_editing(False)

    def sections(self):
        return self.js("return hubEdit._sections()")

    def keys(self):
        return [s["key"] for s in self.sections()]

    def pane(self, key):
        return self.browser.find_element(By.ID, f"hub-pane-{key}")

    def title(self, key):
        return self.pane(key).find_element(By.CSS_SELECTOR, ".hub-pane-title")

    def shown_title(self, key):
        return self.js("return arguments[0].textContent.trim()", self.title(key))

    def card(self):
        return WebDriverWait(self.browser, 5).until(
            lambda d: next((c for c in d.find_elements(By.CSS_SELECTOR, ".he-rename") if c.is_displayed()), None))

    def no_card(self):
        WebDriverWait(self.browser, 5).until(lambda d: not d.find_elements(By.CSS_SELECTOR, ".he-rename"))

    def type_name(self, text):
        field = self.card().find_element(By.CSS_SELECTOR, ".he-rename-in")
        field.send_keys(Keys.CONTROL, "a")
        field.send_keys(Keys.DELETE)
        if text:
            field.send_keys(text)
        return field

    def error(self):
        err = self.card().find_element(By.CSS_SELECTOR, ".he-rename-err")
        return self.js("return arguments[0].hidden ? '' : arguments[0].textContent.trim()", err)

    def scroll_to(self, element):
        # Let any scroll the page started (a smooth one to a section) end first, or it wins.
        self.settle()
        self.js("arguments[0].scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'})", element)
        self.settle()

    def settle(self):
        where = ("const v = document.getElementById('hub-view'), e = document.scrollingElement;"
                 "return [v ? v.scrollLeft : 0, e.scrollTop, document.body.scrollTop].join();")
        last = [None]

        def still(d):
            now = d.execute_script(where)
            same, last[0] = now == last[0], now
            return same
        time.sleep(0.1)
        WebDriverWait(self.browser, 5, poll_frequency=0.15).until(still)

    def add_button(self):
        """+ New section: a pill in the bar on the wall, a full-width button after the last section on a phone."""
        for b in self.browser.find_elements(By.CSS_SELECTOR, ".he-pill-add, .he-addsec"):
            if b.is_displayed():
                self.scroll_to(b)
                return b
        raise AssertionError("no + New section button on screen")

    def go_key(self):
        """The hub keyboard's Done key (the keyboard draws its keys again as they change)."""
        return WebDriverWait(self.browser, 5).until(
            lambda d: next((k for k in d.find_elements(By.CSS_SELECTOR, ".hub-kb .hub-kb-key.go") if k.is_displayed()), None))

    def go_off(self):
        return "is-off" in self.go_key().get_attribute("class")

    def tile_menu(self, cell):
        """A tile's menu in edit mode (a tap)."""
        self.scroll_to(cell)
        cell.click()
        return self.menu_rows()

    def move_rows(self, cell):
        next(r for r in self.tile_menu(cell) if r.text.strip().startswith("Move to section")).click()
        WebDriverWait(self.browser, 5).until(lambda d: d.find_elements(By.CSS_SELECTOR, ".he-menu.is-move"))
        return self.menu_rows()

    def assert_frame_still(self, bar_left):
        """On the wall only the section row scrolls: never the page frame around it.

        A frame that can be scrolled (overflow: hidden) is moved by the browser when a
        field off to the side takes focus or the keyboard brings it into view, and the
        edit bar and section names slide off the screen with it.
        """
        self.settle()
        time.sleep(0.5)
        wrap = "return document.querySelector('.content-wrapper')"
        self.assertEqual(self.js(wrap + ".scrollLeft"), 0)
        self.assertEqual(self.js(wrap + ".scrollTop"), 0)
        self.js("const w = document.querySelector('.content-wrapper'); w.scrollLeft = 300; w.scrollTop = 300;")
        self.assertEqual(self.js(wrap + ".scrollLeft"), 0, "the page frame can be scrolled")
        self.assertEqual(self.js(wrap + ".scrollTop"), 0, "the page frame can be scrolled")
        self.assertEqual(self.js("return document.querySelector('.he-bar').getBoundingClientRect().left"), bar_left)

    def assert_target(self, element, what):
        size = element.size
        self.assertGreaterEqual(size["height"], 48, what)
        self.assertGreaterEqual(size["width"], 48, what)

    # --- the tests ---------------------------------------------------------------------

    def test_rename_in_place_refuses_blank_and_duplicate_names(self):
        for size in (WALL, PHONE):
            with self.subTest(size=size):
                AppSetting.objects.filter(key="home_layout").delete()
                wall = size is WALL
                self.home(size, keyboard=wall)
                if wall:
                    self.enter_edit()
                else:
                    self.js("hubEdit._enter()")
                    self.wait_editing(True)
                more = self.title("lodge")
                self.scroll_to(more)
                self.assert_target(more, "section name")
                more.click()
                card = self.card()
                field = card.find_element(By.CSS_SELECTOR, ".he-rename-in")
                ok = card.find_element(By.CSS_SELECTOR, ".he-rename-ok")
                inside = self.shown_title("lodge")
                self.assertEqual(field.get_attribute("value"), inside)
                self.assertEqual(field.get_attribute("maxlength"), "40")
                self.assertTrue(self.js("return document.activeElement === arguments[0]", field))
                self.assert_target(ok, "keep name")
                if wall:
                    self.assertFalse(self.go_off())
                # Another section's name, in other case and spacing.
                outside = next(s["title"] for s in self.sections() if s["key"] == "mountain")
                self.type_name("  " + outside.upper() + " ")
                self.assertEqual(self.error(), DUP.format(outside))
                self.assertFalse(ok.is_enabled())
                self.assertEqual(field.get_attribute("aria-invalid"), "true")
                if wall:
                    self.assertTrue(self.go_off())
                    self.go_key().click()  # the keyboard's Done does nothing while the name can't be used
                field.send_keys(Keys.ENTER)
                self.assertTrue(self.card().is_displayed())
                self.type_name("   ")
                self.assertEqual(self.error(), "Give this section a name.")
                self.assertFalse(ok.is_enabled())
                # Esc puts the name back.
                field.send_keys(Keys.ESCAPE)
                self.no_card()
                self.assertTrue(self.js("return document.body.classList.contains('hub-editing')"))
                self.assertEqual(self.shown_title("lodge"), inside)
                # A good name: the check (or the keyboard's Done) keeps it, tidied.
                self.scroll_to(self.title("lodge"))
                self.title("lodge").click()
                self.type_name("Gear   room ")
                self.assertEqual(self.error(), "")
                if wall:
                    self.assertFalse(self.go_off())
                    self.go_key().click()
                else:
                    self.card().find_element(By.CSS_SELECTOR, ".he-rename-ok").click()
                self.no_card()
                self.assertEqual(self.shown_title("lodge"), "Gear room")
                pills = self.js("return [...document.querySelectorAll('.he-pills button[data-key]')]"
                                ".map(b => [b.dataset.key, b.textContent.trim()])")
                self.assertIn(["lodge", "Gear room"], pills)
                # Undo takes the rename back, a step at a time.
                self.bar_button("Undo").click()
                self.assertEqual(self.shown_title("lodge"), inside)
                self.scroll_to(self.title("lodge"))
                self.title("lodge").click()
                self.type_name("Gear room")
                field = self.card().find_element(By.CSS_SELECTOR, ".he-rename-in")
                field.send_keys(Keys.ENTER)
                self.no_card()
                self.done()
                self.assertEqual(next(g["title"] for g in stored_groups() if g["key"] == "lodge"), "Gear room")
                self.home(size)
                self.assertEqual(self.shown_title("lodge"), "Gear room")

    def test_new_section_move_to_section_and_remove(self):
        for size in (WALL, PHONE):
            with self.subTest(size=size):
                AppSetting.objects.filter(key="home_layout").delete()
                wall = size is WALL
                self.home(size, keyboard=wall)
                self.js("hubEdit._enter()")
                self.wait_editing(True)
                before = self.keys()
                add = self.add_button()
                self.assert_target(add, "+ New section")
                bar = self.js("return document.querySelector('.he-bar').getBoundingClientRect().left")
                add.click()
                card = self.card()
                if wall:
                    self.assert_frame_still(bar)
                field = card.find_element(By.CSS_SELECTOR, ".he-rename-in")
                self.assertEqual(field.get_attribute("value"), "New section")
                field.send_keys(Keys.ENTER)
                self.no_card()
                new = [k for k in self.keys() if k not in before]
                self.assertEqual(len(new), 1)
                new = new[0]
                self.assertTrue(self.pane(new).is_displayed())
                # Empty, it's a drop box with a way to remove it; a built-in one has none.
                rm = self.pane(new).find_element(By.CSS_SELECTOR, ".he-empty .he-rm")
                self.assertTrue(rm.is_displayed())
                self.assert_target(rm, "Remove section")
                self.assertFalse(self.browser.find_elements(By.CSS_SELECTOR, "#hub-pane-more .he-rm"))
                # Move a tile into it from the tile's menu.
                cell = self.first_tile("lodge")
                tile_id = cell.get_attribute("data-tile-id")
                rows = self.move_rows(cell)
                here = [r for r in rows if r.get_attribute("aria-current") == "true"]
                self.assertEqual([r.get_attribute("data-key") for r in here], ["lodge"])
                self.assertIn("Here now", here[0].text)
                for r in rows:
                    self.assert_target(r, r.text)
                next(r for r in rows if r.get_attribute("data-key") == new).click()
                WebDriverWait(self.browser, 5).until(lambda d: not d.find_elements(By.CSS_SELECTOR, ".he-menu"))
                self.assertTrue(self.pane(new).find_elements(By.CSS_SELECTOR, f'.hub-cell[data-tile-id="{tile_id}"]'))
                self.assertFalse(self.pane(new).find_elements(By.CSS_SELECTOR, ".he-empty"))
                # Move to + New section: a second new section with the tile in it, its name open.
                cell = self.pane(new).find_element(By.CSS_SELECTOR, f'.hub-cell[data-tile-id="{tile_id}"]')
                next(r for r in self.move_rows(cell) if "he-row-add" in r.get_attribute("class")).click()
                field = self.card().find_element(By.CSS_SELECTOR, ".he-rename-in")
                self.assertEqual(field.get_attribute("value"), "New section 2")
                field.send_keys(Keys.ESCAPE)
                self.no_card()
                second = [k for k in self.keys() if k not in before and k != new][0]
                self.assertTrue(self.pane(second).find_elements(By.CSS_SELECTOR, f'.hub-cell[data-tile-id="{tile_id}"]'))
                # The first is empty again; remove it with one tap, and Undo brings it back.
                rm = self.pane(new).find_element(By.CSS_SELECTOR, ".he-rm")
                self.scroll_to(rm)
                rm.click()
                WebDriverWait(self.browser, 5).until(lambda d: not d.find_elements(By.ID, f"hub-pane-{new}"))
                self.assertNotIn(new, self.keys())
                self.bar_button("Undo").click()
                WebDriverWait(self.browser, 5).until(lambda d: d.find_elements(By.ID, f"hub-pane-{new}"))
                rm = self.pane(new).find_element(By.CSS_SELECTOR, ".he-rm")
                self.scroll_to(rm)
                rm.click()
                WebDriverWait(self.browser, 5).until(lambda d: not d.find_elements(By.ID, f"hub-pane-{new}"))
                self.done()
                saved = {g["key"]: g for g in stored_groups()}
                self.assertNotIn(new, saved)
                self.assertEqual(saved[second]["title"], "New section 2")
                self.assertEqual([t["id"] for t in saved[second]["tiles"]], [tile_id])
                self.home(size)
                self.assertTrue(self.pane(second).is_displayed())

    def test_an_empty_section_shows_only_in_edit_mode(self):
        for size in (WALL, PHONE):
            with self.subTest(size=size):
                AppSetting.objects.filter(key="home_layout").delete()
                self.home(size)
                self.js("hubEdit._enter()")
                self.wait_editing(True)
                self.add_button().click()
                self.card().find_element(By.CSS_SELECTOR, ".he-rename-in").send_keys(Keys.ENTER)
                self.no_card()
                key = self.keys()[-1]
                self.done()
                self.assertEqual(stored_groups()[-1]["key"], key)
                self.assertEqual(stored_groups()[-1]["tiles"], [])
                visible = "const p = document.getElementById('hub-pane-' + arguments[0]);" \
                          "return !!p && !p.hidden && p.getClientRects().length > 0;"
                self.assertFalse(self.js(visible, key))
                self.home(size)
                self.assertFalse(self.js(visible, key))
                self.js("hubEdit._enter()")
                self.wait_editing(True)
                self.assertTrue(self.js(visible, key))
                self.assertTrue(self.pane(key).find_element(By.CSS_SELECTOR, ".he-empty").is_displayed())
                self.bar_button("Cancel").click()
                self.wait_editing(False)
                self.assertFalse(self.js(visible, key))

    def test_holding_a_section_name_opens_its_menu(self):
        for size in (WALL, PHONE):
            with self.subTest(size=size):
                AppSetting.objects.filter(key="home_layout").delete()
                self.home(size)
                title = self.title("lodge")
                self.scroll_to(title)
                self.hold(title)
                rows = self.menu_rows()
                self.assertTrue(self.browser.find_element(By.CSS_SELECTOR, ".he-head-menu").is_displayed())
                self.assertEqual([r.text.strip() for r in rows], ["Rename section", "Edit home screen"])
                for r in rows:
                    self.assert_target(r, r.text)
                self.assertEqual(self.browser.current_url.rstrip("/"), self.live_server_url)
                rows[0].click()
                self.wait_editing(True)
                field = self.card().find_element(By.CSS_SELECTOR, ".he-rename-in")
                self.assertEqual(field.get_attribute("value"), self.sections()[[s["key"] for s in self.sections()].index("lodge")]["title"])
                field.send_keys(Keys.ESCAPE)
                self.no_card()
                self.bar_button("Cancel").click()
                self.wait_editing(False)

    def test_the_rename_card_is_whole_on_the_wall_for_every_section(self):
        """However narrow or far right a section is, its whole rename card and the check show."""
        AppSetting.objects.filter(key="home_layout").delete()
        self.home(WALL, keyboard=True)
        self.js("hubEdit._enter()")
        self.wait_editing(True)
        self.add_button().click()  # a new section is the last and the narrowest
        self.assert_card_on_screen("new section")
        self.card().find_element(By.CSS_SELECTOR, ".he-rename-in").send_keys(Keys.ENTER)
        self.no_card()
        for start in ("first", "last"):
            for key in self.keys():
                # Reach the section as a person would: from the row where it is, or its pill.
                self.js("document.getElementById('hub-view').scrollLeft = arguments[0] === 'first' ? 0 : 1e6", start)
                self.settle()
                title = self.title(key)
                r = self.js("return arguments[0].getBoundingClientRect().toJSON()", title)
                if r["left"] < 0 or r["right"] > 1920:
                    self.browser.find_element(By.CSS_SELECTOR, f'.he-pills button[data-key="{key}"]').click()
                    self.settle()
                title.click()
                self.assert_card_on_screen(f"{key} from the {start}")
                self.card().find_element(By.CSS_SELECTOR, ".he-rename-in").send_keys(Keys.ESCAPE)
                self.no_card()

    def assert_card_on_screen(self, what):
        card = self.card()
        self.settle()
        r = self.js("return arguments[0].getBoundingClientRect().toJSON()", card)
        self.assertGreaterEqual(r["left"], 0, what)
        self.assertLessEqual(r["right"], 1920, what)
        ok = card.find_element(By.CSS_SELECTOR, ".he-rename-ok")
        self.assertTrue(self.js(
            "const b = arguments[0].getBoundingClientRect();"
            "return arguments[0].contains(document.elementFromPoint(b.left + b.width / 2, b.top + b.height / 2));", ok), what)

    def test_at_most_twelve_sections(self):
        AppSetting.objects.filter(key="home_layout").delete()
        self.home(WALL)
        self.js("hubEdit._enter()")
        self.wait_editing(True)
        while len(self.keys()) < 12:
            self.add_button().click()
            self.card().find_element(By.CSS_SELECTOR, ".he-rename-in").send_keys(Keys.ENTER)
            self.no_card()
        names = [s["title"] for s in self.sections()]
        self.assertEqual(len(set(n.lower() for n in names)), 12)
        self.assertFalse(self.browser.find_element(By.CSS_SELECTOR, ".he-pill-add").is_enabled())
        cell = self.first_tile("lodge")
        add = next(r for r in self.move_rows(cell) if "he-row-add" in r.get_attribute("class"))
        self.assertFalse(add.is_enabled())
        self.assertEqual(add.text.strip(), "At most 12 sections")
        pill = self.browser.find_element(By.CSS_SELECTOR, ".he-pill-add")
        self.assertEqual(pill.text.strip(), "At most 12 sections")
        self.js("document.querySelector('.he-scrim').dispatchEvent(new PointerEvent('pointerdown', {bubbles: true}))")
        # Asked anyway (a key, a script): the neutral tone, not a warning.
        self.js("document.querySelector('.he-pill-add').disabled = false")
        self.js("document.querySelector('.he-pill-add').click()")
        self.assertEqual(self.toast(), ["tone-info", "There can be at most 12 sections."])
        self.done()
        self.assertEqual(len(stored_groups()), 12)

    # --- with the wall keyboard open; names that can't be used; the phone -------------------

    def toast(self):
        """The toast showing now: [its tone class, its text]."""
        return WebDriverWait(self.browser, 5).until(lambda d: d.execute_script(
            "const t = [...document.querySelectorAll('.bdh-toast')].pop();"
            "return t ? [[...t.classList].find(c => c.startsWith('tone-')), t.textContent.trim()] : null;"))

    def no_toast(self):
        return not self.js("return document.querySelectorAll('.bdh-toast').length")

    def open_rename(self, key):
        """Tap section ``key``'s name, reaching it as a person would (its pill on the wall)."""
        title = self.title(key)
        r = self.js("return arguments[0].getBoundingClientRect().toJSON()", title)
        if self.js("return innerWidth") > 600:
            if r["left"] < 0 or r["right"] > self.js("return innerWidth"):
                self.browser.find_element(By.CSS_SELECTOR, f'.he-pills button[data-key="{key}"]').click()
                WebDriverWait(self.browser, 5).until(lambda d: d.execute_script(
                    "const r = arguments[0].getBoundingClientRect(); return r.left >= 0 && r.right <= innerWidth;", title))
                self.settle()
        else:
            self.scroll_to(title)
        title.click()
        return self.card()

    def test_the_wall_keyboard_leaves_the_names_and_the_edit_bar_in_view(self):
        AppSetting.objects.filter(key="home_layout").delete()
        self.home(WALL, keyboard=True)
        self.js("hubEdit._enter()")
        self.wait_editing(True)
        self.add_button().click()  # a short new section at the end
        self.card().find_element(By.CSS_SELECTOR, ".he-rename-in").send_keys(Keys.ENTER)
        self.no_card()
        frame_bottom = self.js("return document.querySelector('.content-wrapper').getBoundingClientRect().bottom")
        for key in self.keys():
            with self.subTest(key=key):
                self.open_rename(key)
                self.go_key()
                self.settle()
                kb_top = self.js("return document.querySelector('.hub-kb').getBoundingClientRect().top")
                self.assertLess(kb_top, 1080)
                # The frame ends at the keyboard (the tiles keep their size: rows are cut off).
                self.assertLessEqual(self.js(
                    "return document.querySelector('.content-wrapper').getBoundingClientRect().bottom"), kb_top + 1)
                # Every name box and the card sit wholly below the 62 px top bar.
                tops = self.js("return [...document.querySelectorAll('.hub-pane:not([hidden]) .hub-pane-title')]"
                               ".filter(t => t.getClientRects().length)"
                               ".map(t => [t.closest('.hub-pane').dataset.group, t.getBoundingClientRect().top])")
                for group, top in tops:
                    self.assertGreaterEqual(top, 62, group)
                card = self.js("return arguments[0].getBoundingClientRect().toJSON()", self.card())
                self.assertGreaterEqual(card["top"], 62)
                self.assertLessEqual(card["bottom"], kb_top)
                # The card sits over its own section's name (fitted after the sections shrank).
                head = self.js("return arguments[0].querySelector('h2').getBoundingClientRect().toJSON()", self.pane(key))
                self.assertLessEqual(card["left"], head["left"] + 1, key)
                self.assertGreater(card["right"], head["left"] + 40, key)
                self.assertLessEqual(card["right"], 1920)
                # Every edit bar button that's in view is above the keyboard and takes a tap.
                found = self.js(
                    "const kb = arguments[0], out = [];"
                    "for (const b of document.querySelectorAll('.he-bar button')) {"
                    "  if (!b.getClientRects().length) continue;"
                    "  const r = b.getBoundingClientRect(), strip = b.closest('.he-pills');"
                    "  if (strip) { const s = strip.getBoundingClientRect();"
                    "    if (r.left < s.left || r.right > s.right) continue; }"
                    "  const x = r.left + r.width / 2, y = r.top + r.height / 2, hit = document.elementFromPoint(x, y);"
                    "  out.push([b.textContent.trim(), r.bottom <= kb, !!hit && b.contains(hit)]);"
                    "} return out;", kb_top)
                labels = [f[0] for f in found]
                for want in ("Undo", "Cancel", "Done"):
                    self.assertIn(want, labels)
                for label, above, tappable in found:
                    self.assertTrue(above, f"{label} is under the keyboard")
                    self.assertTrue(tappable, f"{label} is covered")
                self.card().find_element(By.CSS_SELECTOR, ".he-rename-in").send_keys(Keys.ESCAPE)
                self.no_card()
        # Closed, the frame gets its room back.
        self.assertEqual(self.js("return document.querySelector('.content-wrapper').getBoundingClientRect().bottom"),
                         frame_bottom)

    # The page as laid out: every drawn tile's and empty box's size, each section
    # name's height and distance from the top, the tile labels that break inside a
    # word, and the empty boxes whose parts leave the box or overlap.
    LAYOUT_JS = r"""
        // Layout size, not the drawn box: edit mode wiggles the tiles (a transform).
        const size = (e) => [e.offsetWidth, e.offsetHeight];
        const out = {cells: {}, heads: {}, broken: [], boxes: [], kinds: [], fonts: {}};
        for (const c of document.querySelectorAll('.hub-pane .hub-cell[data-tile-id], .hub-pane .he-empty')) {
            if (!c.getClientRects().length) continue;
            const id = c.getAttribute('data-tile-id') || 'empty:' + c.getAttribute('data-key');
            out.cells[id] = size(c);
        }
        for (const p of document.querySelectorAll('.hub-pane')) {
            const h = p.querySelector('h2');
            if (!h || !h.getClientRects().length) continue;
            const r = h.getBoundingClientRect();
            out.heads[p.dataset.group] = [Math.round(r.top * 10) / 10, Math.round(r.height * 10) / 10];
        }
        // A word split over two lines has a line box on each.
        const words = (el) => {
            const bad = [], walk = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
            for (let n = walk.nextNode(); n; n = walk.nextNode()) {
                for (const m of n.data.matchAll(/\S+/g)) {
                    const range = document.createRange();
                    range.setStart(n, m.index);
                    range.setEnd(n, m.index + m[0].length);
                    const tops = new Set([...range.getClientRects()].filter(r => r.width > 0).map(r => Math.round(r.top)));
                    if (tops.size > 1) bad.push(m[0]);
                }
            }
            return bad;
        };
        for (const t of document.querySelectorAll('.hub-pane .hub-cell .hub-tile-title, .hub-pane .he-empty > *')) {
            if (!t.getClientRects().length) continue;
            const bad = words(t);
            if (bad.length) out.broken.push(t.textContent.trim() + ' (' + bad.join(', ') + ')');
            const cell = t.closest('[data-tile-id]');
            const id = cell ? cell.getAttribute('data-tile-id') : 'empty:' + t.closest('.he-empty').getAttribute('data-key');
            out.fonts[id + ':' + t.className] = getComputedStyle(t).fontSize;
        }
        for (const box of document.querySelectorAll('.hub-pane .he-empty')) {
            if (!box.getClientRects().length) continue;
            const b = box.getBoundingClientRect(), parts = [...box.children].filter(e => e.getClientRects().length);
            const rects = parts.map(e => e.getBoundingClientRect());
            const name = box.getAttribute('data-key');
            rects.forEach((r, i) => {
                if (r.left < b.left || r.right > b.right || r.top < b.top || r.bottom > b.bottom)
                    out.boxes.push(name + ': ' + parts[i].className + ' leaves the box');
                rects.slice(i + 1).forEach((o, j) => {
                    if (r.left < o.right && o.left < r.right && r.top < o.bottom && o.top < r.bottom)
                        out.boxes.push(name + ': ' + parts[i].className + ' overlaps ' + parts[i + 1 + j].className);
                });
            });
            out.kinds.push(name + (box.querySelector('.he-rm') ? ':remove' : ':builtin'));
        }
        return out;
    """

    def test_the_wall_keyboard_never_resizes_the_tiles(self):
        """Opening the hub keyboard shrinks the frame, never the tiles, the empty boxes or their text.

        The class of bug: the cell size followed the room left above the keyboard,
        so renaming a section on the wall squeezed every tile to ~75 px, broke
        labels mid-word ("Rest/aura/nts") and pushed an empty section's "Drag apps
        here" into its Remove section button.
        """
        AppSetting.objects.filter(key="home_layout").delete()
        self.home(WALL, keyboard=True)
        self.js("hubEdit._enter()")
        self.wait_editing(True)
        # An empty section a person made (hint and Remove section), and an empty built-in one.
        self.add_button().click()
        self.card().find_element(By.CSS_SELECTOR, ".he-rename-in").send_keys(Keys.ENTER)
        self.no_card()
        new = self.keys()[-1]
        for cell in [c for c in self.pane("more").find_elements(By.CSS_SELECTOR, ".hub-cell[data-tile-id]")
                     if c.is_displayed()]:
            next(r for r in self.move_rows(cell) if r.get_attribute("data-key") == "lodge").click()
            WebDriverWait(self.browser, 5).until(lambda d: not d.find_elements(By.CSS_SELECTOR, ".he-menu"))
        self.settle()

        def layout(what):
            got = self.js(self.LAYOUT_JS)
            self.assertEqual(got["broken"], [], f"{what}: a tile label breaks inside a word")
            self.assertEqual(got["boxes"], [], f"{what}: an empty box's hint and Remove button don't fit")
            self.assertIn(f"{new}:remove", got["kinds"], what)
            self.assertIn("more:builtin", got["kinds"], what)
            return got

        closed = layout("keyboard closed")
        self.assertEqual(closed["cells"][f"empty:{new}"], closed["cells"]["empty:more"])
        for key in ("lodge", new, "more", "mountain"):
            with self.subTest(key=key):
                self.open_rename(key)
                self.go_key()
                self.settle()
                opened = layout(f"renaming {key}")
                self.assertEqual(opened["cells"], closed["cells"], "a tile or empty box changed size")
                self.assertEqual(opened["fonts"], closed["fonts"], "a label changed size")
                self.assertEqual(opened["heads"], closed["heads"], "the section names moved")
                self.card().find_element(By.CSS_SELECTOR, ".he-rename-in").send_keys(Keys.ESCAPE)
                self.no_card()
        self.assertEqual(self.js(self.LAYOUT_JS)["cells"], closed["cells"])

    def test_a_name_the_server_refuses_says_why(self):
        """The page compares names loosely (no casefold); the server's refusal is shown as what it is."""
        AppSetting.objects.filter(key="home_layout").delete()
        self.home(WALL)
        self.js("hubEdit._enter()")
        self.wait_editing(True)
        for key, name in (("lodge", "Straße"), ("more", "STRASSE")):
            self.open_rename(key)
            self.type_name(name)
            self.assertEqual(self.error(), "")
            self.card().find_element(By.CSS_SELECTOR, ".he-rename-in").send_keys(Keys.ENTER)
            self.no_card()
        saves = self.js("return window.__saves.length")
        self.bar_button("Done").click()
        WebDriverWait(self.browser, 10).until(lambda d: d.execute_script("return window.__saves.length") > saves)
        self.assertEqual(self.js("return window.__saves")[-1][1], 400)
        self.assertEqual(self.toast()[1], DUP.format("Straße"))
        self.assertTrue(self.js("return document.body.classList.contains('hub-editing')"))
        self.assertFalse(AppSetting.objects.filter(key="home_layout").exists())

    def test_a_name_that_cannot_be_used_is_put_back_and_says_why(self):
        for size in (WALL, PHONE):
            with self.subTest(size=size):
                AppSetting.objects.filter(key="home_layout").delete()
                wall = size is WALL
                self.home(size, keyboard=wall)
                self.js("hubEdit._enter()")
                self.wait_editing(True)
                inside = self.shown_title("lodge")
                outside = self.shown_title("mountain")
                # A tap outside with another section's name.
                self.open_rename("lodge")
                self.type_name(" " + outside.lower())
                self.js("document.querySelector('.bdh-toasts') && document.querySelector('.bdh-toasts').replaceChildren()")
                spot = self.js("const r = document.querySelector('.he-rename').getBoundingClientRect();"
                               "return [Math.round(r.left + 20), Math.round(r.bottom + 30)]")
                tap = ActionBuilder(self.browser)
                tap.pointer_action.move_to_location(*spot)
                tap.pointer_action.click()
                tap.perform()
                self.no_card()
                self.assertEqual(self.shown_title("lodge"), inside)
                self.assertEqual(self.toast(), [
                    "tone-info", f"Kept the name \u201c{inside}\u201d: there\u2019s already a section called \u201c{outside}\u201d."])
                self.assertFalse(self.browser.find_elements(By.CSS_SELECTOR, ".he-menu"))
                # The bar's Done with no name: put back, said, and edit mode ends (nothing changed).
                self.open_rename("lodge")
                self.type_name("")
                self.bar_button("Done").click()
                self.wait_editing(False)
                self.assertEqual(self.shown_title("lodge"), inside)
                self.assertEqual(self.toast(), ["tone-info", f"Kept the name \u201c{inside}\u201d: a section needs a name."])
                # Esc stays silent.
                self.js("hubEdit._enter()")
                self.wait_editing(True)
                self.js("document.querySelector('.bdh-toasts') && document.querySelector('.bdh-toasts').replaceChildren()")
                self.open_rename("lodge")
                self.type_name("")
                self.card().find_element(By.CSS_SELECTOR, ".he-rename-in").send_keys(Keys.ESCAPE)
                self.no_card()
                time.sleep(0.3)
                self.assertTrue(self.no_toast())
                self.bar_button("Cancel").click()
                self.wait_editing(False)

    def test_on_a_phone_the_name_goes_to_the_top_before_the_keyboard(self):
        AppSetting.objects.filter(key="home_layout").delete()
        self.home(PHONE)
        self.js("hubEdit._enter()")
        self.wait_editing(True)
        keys = self.keys()
        for key in (keys[len(keys) // 2], keys[-1]):
            with self.subTest(key=key):
                # The page scrolls on the body (base.html), not the window: start from the top.
                self.js("document.body.scrollTop = 0; document.scrollingElement.scrollTop = 0;")
                self.settle()
                self.open_rename(key)
                self.settle()
                card = self.js("return arguments[0].getBoundingClientRect().toJSON()", self.card())
                self.assertGreaterEqual(card["top"], 62, key)
                # Just under the top bar (scroll_to left it mid-screen), clear of the keyboard.
                self.assertLessEqual(card["top"], 110, key)
                self.assertLessEqual(card["bottom"], 480, key)
                self.card().find_element(By.CSS_SELECTOR, ".he-rename-in").send_keys(Keys.ESCAPE)
                self.no_card()
                self.assertEqual(self.js("return document.getElementById('hub-sections').style.paddingBottom"), "")

    def test_removing_a_section_whose_only_tile_is_not_drawn(self):
        """After a reload, a section holding only the hidden lodge card can go; the card goes home."""
        from hub import layout_store
        from hub.home_edit import model

        for size in (WALL, PHONE):
            with self.subTest(size=size):
                AppSetting.objects.filter(key="home_layout").delete()
                groups = model({})["groups"]
                for g in groups:
                    g["tiles"] = [t for t in g["tiles"] if t["id"] != "hub:lodge"]
                groups.append({"key": "g-lodge", "title": "Lodge card", "tiles": [{"id": "hub:lodge", "size": "l"}]})
                layout_store.write(layout_store.NONE, {"groups": groups})
                self.home(size)
                self.assertFalse(self.browser.find_elements(By.CSS_SELECTOR, '[data-tile-id="hub:lodge"]'))
                self.js("hubEdit._enter()")
                self.wait_editing(True)
                rm = self.pane("g-lodge").find_element(By.CSS_SELECTOR, ".he-empty .he-rm")
                self.scroll_to(rm)
                rm.click()
                WebDriverWait(self.browser, 5).until(lambda d: not d.find_elements(By.ID, "hub-pane-g-lodge"))
                self.done()
                self.assertNotIn("g-lodge", [g["key"] for g in stored_groups()])
                placed = {t["id"]: key for key, _t, items in
                          tiles_for_mode(None, include_empty=True, layout={"groups": stored_groups()}) for t in items}
                self.assertEqual(placed["hub:lodge"], "lodge")
