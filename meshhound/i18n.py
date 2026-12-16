"""Translations of the web pages (T-317): stdlib gettext catalogs, chosen per instance by the `language` setting.

Catalogs live in meshhound/locale/<lang>/LC_MESSAGES/meshhound.mo and are read once. English is the source language
and needs no catalog; a string a catalog doesn't have stays English. `_()` translates into the language of the
request being served (a ContextVar the web app sets), so code outside a request (the hub, the CLI, mesh and Apprise
messages, the event log) always gets English. `N_()` only marks a string for extraction; translate it where it's shown.

scripts/update-translations.sh extracts the strings into meshhound/locale/meshhound.pot and updates the catalogs.
"""

from __future__ import annotations

import gettext as _gettext
import os
from contextvars import ContextVar

DOMAIN = "meshhound"
LOCALE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "locale")
DEFAULT = "en"
# How each language names itself in the language picker (not translated: you look for your own language).
NAMES = {
    "en": "English",
    "de": "Deutsch",
    "es": "Español",
    "fr": "Français",
    "it": "Italiano",
    "nl": "Nederlands",
    "pl": "Polski",
    "pt": "Português",
    "sv": "Svenska",
}

_cache: dict[tuple[str, str], _gettext.NullTranslations] = {}
_languages: dict[str, dict[str, str]] = {}
_current: ContextVar[tuple[str, _gettext.NullTranslations]] = ContextVar(
    "meshhound_language", default=(DEFAULT, _gettext.NullTranslations())
)


def N_(message: str) -> str:
    """Mark a string for translation without translating it (module constants, translated where shown)."""
    return message


def available(locale_dir: str | None = None) -> dict[str, str]:
    """Languages that can be picked, code -> own name: English, plus every language that has a compiled catalog.
    The folder is looked at once; a new catalog shows up after a restart."""
    root = locale_dir or LOCALE_DIR
    if root in _languages:
        return _languages[root]
    out = {DEFAULT: NAMES[DEFAULT]}
    try:
        codes = sorted(os.listdir(root))
    except OSError:
        codes = []
    for code in codes:
        if os.path.isfile(os.path.join(root, code, "LC_MESSAGES", DOMAIN + ".mo")):
            out[code] = NAMES.get(code, code)
    _languages[root] = out
    return out


def translations(lang: str, locale_dir: str | None = None) -> _gettext.NullTranslations:
    """The catalog for `lang`, read from disk once. English, or a language without a catalog, translates nothing."""
    root = locale_dir or LOCALE_DIR
    key = (root, lang)
    if key not in _cache:
        if lang == DEFAULT or lang not in available(root):
            _cache[key] = _gettext.NullTranslations()
        else:
            _cache[key] = _gettext.translation(DOMAIN, root, languages=[lang], fallback=True)
    return _cache[key]


def activate(lang: str, locale_dir: str | None = None):
    """Use `lang` for the rest of this request (this context). Returns a token for `deactivate`."""
    known = lang if lang in available(locale_dir) else DEFAULT
    return _current.set((known, translations(known, locale_dir)))


def deactivate(token) -> None:
    _current.reset(token)


def current() -> str:
    """The language code of the request being served, for <html lang>."""
    return _current.get()[0]


def gettext(message: str, **values) -> str:
    """`message` in the current language, with %(name)s placeholders filled from `values`."""
    text = _current.get()[1].gettext(message)
    return text % values if values else text


def ngettext(singular: str, plural: str, num: int, **values) -> str:
    """The singular or plural form for `num` (available as %(num)s) in the current language."""
    values.setdefault("num", num)
    return _current.get()[1].ngettext(singular, plural, num) % values


_ = gettext


def lookup(message: str) -> str:
    """`message` in the current language, placeholders left as they are (Jinja's newstyle gettext fills them)."""
    return _current.get()[1].gettext(message)


def lookup_plural(singular: str, plural: str, num: int) -> str:
    """The singular or plural form for `num`, placeholders left as they are (for Jinja, as `lookup`). A count a page
    doesn't have (undefined) takes the plural form, as English does, instead of failing in a catalog's formula."""
    n = int(num) if isinstance(num, (int, float)) else 0
    return _current.get()[1].ngettext(singular, plural, n)


# Stored codes the pages show as words (monitor and radio states, delivery states, roles, importance). The database
# and the API keep the codes; only the pages translate them.
WORDS = {
    "up": N_("up"),
    "down": N_("down"),
    "pending": N_("pending"),
    "paused": N_("paused"),
    "unknown": N_("unknown"),
    "muted": N_("muted"),
    "off": N_("off"),
    "connecting": N_("connecting"),
    "connected": N_("connected"),
    "waiting": N_("waiting"),
    "error": N_("error"),
    "queued": N_("queued"),
    "sending": N_("sending"),
    "sent": N_("sent"),
    "acked": N_("acked"),
    "failed": N_("failed"),
    "dropped": N_("dropped"),
    "held": N_("held"),
    "summarized": N_("summarized"),
    "interrupted": N_("interrupted"),
    "admin": N_("admin"),
    "user": N_("user"),
    "critical": N_("critical"),
    "normal": N_("normal"),
    "info": N_("info"),
}


def word(code: object) -> str:
    """A stored code as a word in the current language; codes it doesn't know are shown as they are."""
    text = str(code if code is not None else "")
    return gettext(WORDS[text]) if text in WORDS else text
