"""``{% load navpath %}{% navpath "Settings" "Connectors" %}``: the hub's one path builder in templates."""
from django import template

from hub import navpath as _navpath

register = template.Library()


@register.simple_tag(name="navpath")
def navpath(*parts):
    return _navpath.path(*parts)