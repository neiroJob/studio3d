"""Content-versioned frontend assets for the browser cache."""

from functools import lru_cache
from hashlib import sha256
from pathlib import Path

from django import template
from django.conf import settings
from django.contrib.staticfiles import finders
from django.templatetags.static import static

register = template.Library()


def _asset_version(path):
    source = finders.find(path)
    return sha256(Path(source).read_bytes()).hexdigest()[:16] if source else None


# Production workers are restarted with each immutable application build.
_cached_asset_version = lru_cache(maxsize=64)(_asset_version)


@register.simple_tag
def studio_static(path):
    version = _asset_version(path) if settings.DEBUG else _cached_asset_version(path)
    url = static(path)
    if not version:
        return url
    separator = "&" if "?" in url else "?"
    return f"{url}{separator}v={version}"
