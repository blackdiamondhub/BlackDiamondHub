"""Layout checks shared by the Selenium suites (see phone_layout.js).

check_layout() looks at the page as it is now; check_scrolled() also scrolls
every scroller (the page and any inner one) to its middle and its end and
checks again, since a pinned bar or a scroll hint can cover what scrolls under it.
"""
from pathlib import Path

JS = (Path(__file__).with_name("phone_layout.js")).read_text()
KEYS = ("covered", "clipped", "hit", "missing", "cut")

SCROLLERS = """
const out = [document.scrollingElement];
[document.body, ...document.querySelectorAll('body *')].forEach(e => {
    const oy = getComputedStyle(e).overflowY;
    if ((oy === 'auto' || oy === 'scroll') && e.scrollHeight - e.clientHeight > 8 && e.clientHeight > 0) out.push(e);
});
return [...new Set(out)].filter(e => e.scrollHeight - e.clientHeight > 8);
"""


def check_layout(driver, expect=()):
    """``{"covered", "clipped", "hit", "missing", "cut", "controls"}`` for the page as it is now."""
    return driver.execute_script("return (" + JS + ")(arguments[0])", list(expect))


FRAMES = """
const done = arguments[arguments.length - 1];
requestAnimationFrame(() => requestAnimationFrame(() => done()));
"""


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
