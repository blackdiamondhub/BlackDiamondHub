from django import template
from django.middleware.csrf import get_token
from django.urls import NoReverseMatch, reverse
from django.utils.safestring import mark_safe

register = template.Library()

# The burn-in shift: one offset per browser tab (sessionStorage, so two tabs never
# trade theirs), kept across page loads and picked again every BURN_EVERY_MS.
BURN_KEY = "bdh-burn-shift"
BURN_EVERY_MS = 3 * 60 * 1000
# The largest shift, in px, up and left only (a positive one would make the page scroll).
BURN_SHIFT = 6
# What the offset moves. In <head> with the restore: a stylesheet at the end of <body>
# applies after the first paint, so the page would paint unshifted and then jump.
BURN_RULES = (".content-wrapper{position:relative;left:var(--bx,0);top:var(--by,0)}"
              ".navbar.fixed-top{translate:var(--bx,0) var(--by,0)}")


def _config():
    from ..options import value
    from ..schedule import window

    try:
        return {"idle_minutes": value("idle_minutes"), "burn_in": value("burn_in"), "night": window(),
                "chime_volume": value("chime_volume")}
    except Exception:
        return {"idle_minutes": 10, "burn_in": True, "night": None, "chime_volume": 70}


@register.inclusion_tag("display/overlay.html", takes_context=True)
def screensaver(context):
    """The screensaver and burn-in shifter, on every page of the hub."""
    from ..connect import configured

    try:
        api = reverse("display_saver_api")
    except NoReverseMatch:  # display app not loaded
        return {"enabled": False}
    config = _config()
    if config["night"] and configured():
        config["sleep"] = reverse("display_sleep")
        # A pop-up turns the backlight back on (saver.js light()): a CSRF-checked post, and the token lives
        # in the session (CSRF_USE_SESSIONS), so the page gets it here.
        request = context.get("request")
        if request is not None:
            config["wake"] = reverse("display_wake")
            config["wake_token"] = reverse("display_wake_token")
            config["csrf"] = get_token(request)
    return {"enabled": True, "config": {**config, "api": api, "burn_key": BURN_KEY, "burn_every": BURN_EVERY_MS,
                                        "burn_shift": BURN_SHIFT}}


@register.simple_tag
def burn_in_restore():
    """In <head>: this tab's burn-in offset and the rules that apply it, both before the
    first paint, so a page load (signing in or out, any navigation) paints where the last
    page was. A tab with no offset yet, or an expired one, picks it here too: a fresh tab
    (the kiosk recreates its WebView after a renderer crash, with empty sessionStorage)
    would otherwise paint unshifted and move when saver.js picked. saver.js moves it on
    schedule."""
    try:
        reverse("display_saver_api")
    except NoReverseMatch:
        return ""
    if not _config()["burn_in"]:
        return ""
    return mark_safe(
        "<style>%s</style>" % BURN_RULES +
        "<script>try{var k='%s',s=JSON.parse(sessionStorage.getItem(k)||'null'),a=s?Date.now()-s.at:-1;"
        "if(!(a>=0&&a<%d)){var r=function(){return -Math.round(Math.random()*%d)};"
        "s={x:r(),y:r(),at:Date.now()};sessionStorage.setItem(k,JSON.stringify(s))}"
        "var d=document.documentElement.style;d.setProperty('--bx',s.x+'px');"
        "d.setProperty('--by',s.y+'px')}catch(e){}</script>" % (BURN_KEY, BURN_EVERY_MS, BURN_SHIFT))
