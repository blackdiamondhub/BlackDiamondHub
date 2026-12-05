"""Tile icon checks shared by ``hub_smoke`` and the tests.

The tile icon rule (``ui-surfaces`` rule 5): a 64x64 rounded tinted gradient
with a white glyph, and the gradient's top stop must give white at least 2:1
contrast (WCAG relative luminance), or the glyph washes out on a wall screen.

Colours are read as hex (``#rgb``, ``#rgba``, ``#rrggbb``, ``#rrggbbaa``) or
``rgb()``/``rgba()`` with numbers or percentages. Anything else (a colour
name, ``currentColor``, ``var()``) is reported as unsupported rather than
guessed at, so a light icon can't pass by being unreadable.

Every app's conventional icon (``<app>/static/<app>/hub/icon.svg``) is checked
too, tiles or not: the catalog draws it for tile-less apps (#482).
"""
import re

MIN_WHITE_CONTRAST = 2.0

# A gradient element, closed (<linearGradient ...>...</linearGradient>) or
# self-closing (<linearGradient ... href="#base"/>, which has no stops of its own).
_GRADIENT = re.compile(r"<linearGradient\b(?:[^>]*/>|.*?</linearGradient>)", re.IGNORECASE | re.DOTALL)
_STOP = re.compile(r"<stop\b[^>]*>", re.IGNORECASE)
_COLOR = re.compile(r"""stop-color\s*[:=]\s*["']?\s*([^"';>]+)""", re.IGNORECASE)
_HEX = re.compile(r"#([0-9a-fA-F]{3,4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})")
_FUNC = re.compile(r"rgba?\(\s*([^)]*)\)", re.IGNORECASE)
_PART = re.compile(r"^([+-]?(?:\d+\.?\d*|\.\d+))(%?)$")


class UnsupportedColor(ValueError):
    pass


def _channel(token):
    m = _PART.match(token)
    if not m:
        raise UnsupportedColor(token)
    value = float(m.group(1)) / 100 * 255 if m.group(2) else float(m.group(1))
    return max(0, min(255, int(value + 0.5)))  # CSS rounds half up


def parse_color(text):
    """``(r, g, b)`` for a hex or ``rgb()``/``rgba()`` colour; raises ``UnsupportedColor``."""
    text = (text or "").strip()
    m = _HEX.fullmatch(text)
    if m:
        h = m.group(1)
        if len(h) in (3, 4):
            h = "".join(c * 2 for c in h[:3])
        return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))
    m = _FUNC.fullmatch(text)
    if m:
        parts = [p for p in re.split(r"[\s,/]+", m.group(1).strip()) if p]
        if len(parts) in (3, 4):
            return tuple(_channel(p) for p in parts[:3])
    raise UnsupportedColor(text)


def luminance(rgb):
    def chan(c):
        c = c / 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = (chan(c) for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def white_contrast(rgb):
    return 1.05 / (luminance(rgb) + 0.05)


def top_stop_text(svg):
    """The first stop colour of the icon's first linear gradient, as written.

    None when the icon has no linear gradient (nothing to check); "" when it
    has one but the top stop's colour isn't written on the stop (a CSS class,
    an inherited colour, no stops, an ``href``/``xlink:href`` to another
    gradient, closed or self-closing), which
    ``contrast_problem`` reports as unsupported rather than passing."""
    gradient = _GRADIENT.search(svg or "")
    if not gradient:
        return None
    stop = _STOP.search(gradient.group(0))
    color = _COLOR.search(stop.group(0)) if stop else None
    return color.group(1).strip() if color else ""


def top_stop(svg):
    """The top stop as ``(r, g, b)``, or None (no gradient, or a colour we can't read)."""
    text = top_stop_text(svg)
    try:
        return parse_color(text) if text is not None else None
    except UnsupportedColor:
        return None


def contrast_problem(svg):
    """Why the icon's top gradient stop is too light (or unreadable) for its white glyph, or ""."""
    text = top_stop_text(svg)
    if text is None:
        return ""  # no gradient to check (an older or photo icon)
    if not text:
        return ("top gradient stop colour can't be determined (set stop-color on the first <stop>, "
                "in hex or rgb(), not through a class)")
    try:
        rgb = parse_color(text)
    except UnsupportedColor:
        return f"top gradient stop colour {text!r} is unsupported (use hex or rgb())"
    ratio = white_contrast(rgb)
    if ratio < MIN_WHITE_CONTRAST:
        return (f"top gradient stop #{''.join(f'{c:02x}' for c in rgb)} gives white {ratio:.2f}:1 "
                f"(needs {MIN_WHITE_CONTRAST:.0f}:1)")
    return ""


def conventional_icon(spec):
    """The static path of an app's catalog icon: ``<app>/hub/icon.svg``."""
    return f"{spec.id}/hub/icon.svg"


def spec_icon_problems(spec, find):
    """Problems with a spec's icons: every tile's ``icon``/``icon_on`` must be
    found, and every SVG among them plus the conventional ``hub/icon.svg``
    (tiles or not) must pass ``contrast_problem``. ``find`` is
    ``django.contrib.staticfiles.finders.find``."""
    problems, checked = [], set()

    def check(label, path, found):
        if found and str(found).lower().endswith(".svg") and str(found) not in checked:
            checked.add(str(found))
            with open(found, encoding="utf-8", errors="replace") as f:
                problem = contrast_problem(f.read())
            if problem:
                problems.append(f"{spec.id}: {label} {path!r}: {problem}")

    for tile in spec.tiles or ():
        for attr in ("icon", "icon_on"):
            path = getattr(tile, attr, "")
            found = find(path) if path else None
            if (path or attr == "icon") and not found:
                problems.append(f"{spec.id}: {attr} {path!r} not found")
            else:
                check(attr, path, found)
    path = conventional_icon(spec)
    check("icon", path, find(path))
    return problems