from functools import lru_cache

from django import template
from PIL import ImageColor

register = template.Library()

@register.filter(name='has_group')
def has_group(user, group_name):
    if not user.is_authenticated:
        return False
    return user.groups.filter(name=group_name).exists()

def _luminancia(rgb):
    def canal(v):
        v = v / 255
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4
    r, g, b = (canal(v) for v in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


@lru_cache(maxsize=None)
def _fondo_suave(color):
    try:
        base = ImageColor.getrgb(color.strip())[:3]
    except (ValueError, AttributeError):
        return color
    blanco = 0.40
    while True:
        rgb = tuple(round(v + (255 - v) * blanco) for v in base)
        # contraste con texto negro de al menos 7:1
        if (_luminancia(rgb) + 0.05) / 0.05 >= 7 or blanco >= 1:
            return '#%02x%02x%02x' % rgb
        blanco += 0.01


@register.filter(name='fondo_suave')
def fondo_suave(color):
    """Color de estado (nombre .NET/CSS o #hex) mezclado con blanco para usarlo de fondo con texto negro."""
    return _fondo_suave(color) if color else color
