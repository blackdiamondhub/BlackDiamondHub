"""Layout checks shared by the Selenium suites (see phone_layout.js).

check_layout() looks at the page as it is now; check_scrolled() also scrolls
every scroller (the page and any inner one) to its middle and its end and
checks again, since a pinned bar or a scroll hint can cover what scrolls under it.
"""
import re
from pathlib import Path

JS = (Path(__file__).with_name("phone_layout.js")).read_text()
KEYS = ("covered", "clipped", "hit", "missing", "cut")

# phone_layout.js's holdTurns()/putTurnsBack() (a text-free box turning in place is measured
# as laid out; see its section 3), for checks of one hold that share its rule (#528).
TURNS_IN_PLACE = re.search(r"// turns-in-place: start\r?\n(.*?)// turns-in-place: end", JS, re.S).group(1)

SCROLLERS = """
const out = [document.scrollingElement];
[document.body, ...document.querySelectorAll('body *')].forEach(e => {
    const oy = getComputedStyle(e).overflowY;
    if ((oy === 'auto' || oy === 'scroll') && e.scrollHeight - e.clientHeight > 8 && e.clientHeight > 0) out.push(e);
});
return [...new Set(out)].filter(e => e.scrollHeight - e.clientHeight > 8);
"""


def check_layout(driver, expect=()):
    """``{"covered", "clipped", "hit", "missing", "cut", "small", "controls"}`` for the page as it is now.
    ``small`` (tap boxes under 48x48) isn't in KEYS: callers that hold a page to it ask for it."""
    return driver.execute_script("return (" + JS + ")(arguments[0])", list(expect))


FRAMES = """
const done = arguments[arguments.length - 1];
requestAnimationFrame(() => requestAnimationFrame(() => done()));
"""

# Rescan (scrollhint.js would on its 1 s timer), then wait until every hint
# has settled: fully faded in if it is on (a finite 0.3 s transition), gone
# if not (no transition), and its class, opacity and place unchanged over two
# frames. The chevron inside bounces forever, so page animations never stop
# and can't be what we wait for.
SCROLL_HINTS_SETTLED = """
const done = arguments[arguments.length - 1], limit = arguments[0];
const hints = () => [...document.querySelectorAll('.hub-scroll-hint')];
const snap = () => hints().map(h => {
    const r = h.getBoundingClientRect();
    return [h.className, getComputedStyle(h).opacity, r.left, r.top, r.width, r.height].join(' ');
}).join('|');
const settled = () => hints().every(h => {
    const o = parseFloat(getComputedStyle(h).opacity);
    return h.classList.contains('on') ? o === 1 : o === 0;
});
(document.fonts ? document.fonts.ready : Promise.resolve()).then(() => {
    if (window.hubScrollHint) window.hubScrollHint.refresh();
    const start = performance.now();
    let last = null;
    (function tick() {
        requestAnimationFrame(() => {
            const now = snap();
            if (settled() && now === last) return done(null);
            if (performance.now() - start > limit) return done(now || '(no hints)');
            last = now;
            tick();
        });
    })();
});
"""


def wait_for_scroll_hints(driver, limit_ms=5000):
    """Wait (at most ``limit_ms``) until the page's scroll hints are placed
    and done fading; fail if they don't settle."""
    driver.set_script_timeout(limit_ms / 1000 + 10)
    unsettled = driver.execute_async_script(SCROLL_HINTS_SETTLED, limit_ms)
    if unsettled is not None:
        raise AssertionError(f"scroll hints didn't settle within {limit_ms} ms: {unsettled}")


def check_scrolled(driver, expect=(), settle=None):
    """{state: problems} at rest and with each scroller at its middle and end.
    After each scroll it waits two frames (what is painted next, once the
    scroll hint has moved), then calls ``settle`` if given."""
    out = {}
    report = check_layout(driver, expect)
    if problems(report):
        out["at rest"] = problems(report)
    for i, el in enumerate(driver.execute_script(SCROLLERS)):
        for where in ("middle", "end"):
            driver.execute_script(
                "const e = arguments[0]; e.scrollTop = arguments[1] === 'end' ? e.scrollHeight"
                " : (e.scrollHeight - e.clientHeight) / 2", el, where)
            driver.execute_async_script(FRAMES)
            if settle:
                settle()
            found = problems(check_layout(driver), ("covered", "hit"))
            if found:
                out[f"scroller {i} at its {where}"] = found
        driver.execute_script("arguments[0].scrollTop = 0", el)
    return out


def problems(report, keys=KEYS):
    return {k: report[k] for k in keys if report.get(k)}
