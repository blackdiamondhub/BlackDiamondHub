"""Tile icon checks shared by ``hub_smoke`` and the tests.

The tile icon rule (``ui-surfaces`` rule 5): a 64x64 rounded tinted gradient
with a white glyph, and the gradient's top stop must give white at least 2:1
contrast (WCAG relative luminance), or the glyph washes out on a wall screen.
"""
import re

MIN_WHITE_CONTRAST = 2.0

_GRADIENT = re.compile(r"<linearGradient\b.*?</linearGradient>", re.IGNORECASE | re.DOTALL)
_STOP = re.compile(r"<stop\b[^>]*>", re.IGNORECASE)
_COLOR = re.compile(r"""stop-color\s*[:=]\s*["']?\s*(#[0-9a-fA-F]{3,8}|rgb\([^)]*\))""", re.IGNORECASE)


def _rgb(text):
    text = text.strip()
    if text.startswith("#"):
        h = text[1:]
        if len(h) in (3, 4):
            h = "".join(c * 2 for c in h[:3])
        if len(h) not in (6, 8):
            return None
        return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))
    nums = re.findall(r"[\d.]+", text)
    return tuple(int(float(n)) for n in nums[:3]) if len(nums) >= 3 else None


def luminance(rgb):
    def chan(c):
        c = c / 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = (chan(c) for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def white_contrast(rgb):
    return 1.05 / (luminance(rgb) + 0.05)


def top_stop(svg):
    """The first stop colour of the icon's first linear gradient, or None."""
    gradient = _GRADIENT.search(svg or "")
    if not gradient:
        return None
    stop = _STOP.search(gradient.group(0))
    color = _COLOR.search(stop.group(0)) if stop else None
    return _rgb(color.group(1)) if color else None


def contrast_problem(svg):
    """Why the icon's top gradient stop is too light for its white glyph, or ""."""
    rgb = top_stop(svg)
    if rgb is None:
        return ""  # no gradient to check (an older or photo icon)
    ratio = white_contrast(rgb)
    if ratio < MIN_WHITE_CONTRAST:
        return (f"top gradient stop #{''.join(f'{c:02x}' for c in rgb)} gives white {ratio:.2f}:1 "
                f"(needs {MIN_WHITE_CONTRAST:.0f}:1)")
    return ""
