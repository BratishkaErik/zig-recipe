"""GNU gettext localization using Python stdlib (`gettext`)."""

from __future__ import annotations

import gettext
import locale
import os
from importlib import resources

DOMAIN = "zig-recipe"
DEFAULT_LANGUAGE = "en"


def _locale_dir() -> str:
    return str(resources.files("zig_recipe.locale"))


def _languages_from_env() -> list[str] | None:
    """Resolve preferred languages from `ZIG_RECIPE_LANG`, POSIX vars, or OS locale."""
    explicit = os.environ.get("ZIG_RECIPE_LANG")
    if explicit is not None:
        cleaned = explicit.strip()
        upper = cleaned.upper()
        if not cleaned or upper in ("C", "POSIX") or upper.startswith(("C.", "POSIX.")):
            return [DEFAULT_LANGUAGE]
        return [cleaned]

    for var in ("LC_ALL", "LC_MESSAGES", "LANGUAGE", "LANG"):
        val = os.environ.get(var)
        if val:
            upper = val.upper()
            if upper in ("C", "POSIX") or upper.startswith(("C.", "POSIX.")):
                return [DEFAULT_LANGUAGE]
            return val.split(":")

    try:
        sys_locale = locale.getlocale()[0]
    except ValueError:
        sys_locale = None
    return [sys_locale] if sys_locale else None


def _load_translation(languages: list[str] | None) -> gettext.NullTranslations:
    return gettext.translation(
        DOMAIN,
        localedir=_locale_dir(),
        languages=languages,
        fallback=True,
    )


_translation: gettext.NullTranslations = _load_translation(_languages_from_env())


def set_language(lang: str | None) -> None:
    """Switch active language (`None` re-detects from environment)."""
    global _translation
    if lang is None:
        _translation = _load_translation(_languages_from_env())
    else:
        cleaned = lang.strip()
        langs = (
            [DEFAULT_LANGUAGE] if not cleaned or cleaned.upper() in ("C", "POSIX") else [cleaned]
        )
        _translation = _load_translation(langs)


def _(message: str) -> str:
    """Translate `message` using the active gettext catalog."""
    return _translation.gettext(message)


def ngettext(singular: str, plural: str, n: int) -> str:
    """Translate a singular/plural pair using the active gettext catalog."""
    return _translation.ngettext(singular, plural, n)
