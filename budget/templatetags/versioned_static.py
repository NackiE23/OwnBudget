"""Адреса статичного файлу з версією, щоб браузер не тримав стару копію після оновлення."""

import os

from django import template
from django.conf import settings
from django.contrib.staticfiles import finders
from django.contrib.staticfiles.storage import staticfiles_storage
from django.templatetags.static import static

register = template.Library()


@register.simple_tag
def versioned_static(path: str) -> str:
    # На хостингу версію беремо з файлу після collectstatic, бо саме його віддає сервер.
    file = finders.find(path) if settings.DEBUG else staticfiles_storage.path(path)
    try:
        version = int(os.path.getmtime(file))
    except (OSError, TypeError):
        return static(path)
    return f"{static(path)}?v={version}"
