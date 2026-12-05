import base64
import functools
import mimetypes

from django import template
from django.contrib.staticfiles import finders
from django.contrib.staticfiles.storage import staticfiles_storage
from django.templatetags.static import static

register = template.Library()

# Icons bigger than this stay links: inlining them would bloat every home page.
INLINE_MAX = 32 * 1024


@register.filter
def app_name(app):
    """What to call an app (``broker.names``): give it an ``AppInstall`` or an
    app id. Plain text; autoescaping applies as for any other value."""
    from broker import names

    if hasattr(app, "app_id"):
        return names.install_name(app)
    return names.name_for(str(app or ""))


@register.filter
def tile_icon(icon):
    """A tile icon's URL: container apps' icons are already URLs on the hub,
    in-process apps' are static file paths."""
    icon = str(icon or "")
    if not icon:
        return ""
    if icon.startswith(("/", "http://", "https://")):
        return icon
    return static(icon)


@register.filter
def tile_icon_inline(icon):
    """``tile_icon``, but as a ``data:`` URI when the hub already has the file,
    so the home page draws its icons with the page instead of popping them in
    after it. Falls back to the URL (the next home page inlines it)."""
    url = tile_icon(icon)
    icon = str(icon or "")
    if not icon or icon.startswith(("http://", "https://")):
        return url
    if icon.startswith("/"):
        from broker.views import cached_static

        hit = cached_static(icon)
    else:
        hit = _static_file(icon)
    if not hit:
        return url
    body, content_type = hit
    content_type = content_type.split(";")[0].strip()
    if not content_type.startswith("image/") or len(body) > INLINE_MAX:
        return url
    return f"data:{content_type};base64,{base64.b64encode(body).decode('ascii')}"


@functools.lru_cache(maxsize=256)
def _static_file(name):
    """An in-process app's icon from the hub's static files (fixed per image)."""
    content_type = mimetypes.guess_type(name)[0] or ""
    try:
        with staticfiles_storage.open(name) as f:
            return f.read(INLINE_MAX + 1), content_type
    except Exception:
        pass
    path = finders.find(name)
    if not path:
        return None
    with open(path, "rb") as f:
        return f.read(INLINE_MAX + 1), content_type
