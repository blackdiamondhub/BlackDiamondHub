"""Phone layout checks shared by the Selenium suites (see phone_layout.js)."""
from pathlib import Path

JS = (Path(__file__).with_name("phone_layout.js")).read_text()


def check_layout(driver):
    """``{"covered", "clipped", "hit", "controls"}`` for the page as it is now."""
    return driver.execute_script("return (" + JS + ")()")


def problems(report, keys=("covered", "clipped", "hit")):
    return {k: report[k] for k in keys if report[k]}
