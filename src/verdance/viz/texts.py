"""The dashboard's wording in every language it speaks.

One JSON file per language in `locales/`, from a key to a text with
`{placeholders}`. To add a language, copy `en.json`, name it by its two-letter
code and translate the right-hand side; it then appears in the dashboard's menu.
Texts are whole sentences or stand after a colon, so none depends on the grammar
of another.
"""

import json
from datetime import date
from functools import lru_cache
from pathlib import Path

LOCALES = Path(__file__).parent / "locales"
DEFAULT_LANGUAGE = "en"


@lru_cache
def _load(language: str) -> dict[str, str]:
    return json.loads((LOCALES / f"{language}.json").read_text(encoding="utf-8"))


LANGUAGES = {path.stem: _load(path.stem)["language.name"] for path in sorted(LOCALES.glob("*.json"))}
"""Every language there is a file for: code -> the name its speakers call it by."""


class Texts:
    """Looks up the wording of one language: `t("label.tree_count", m=50)`."""

    def __init__(self, language: str = DEFAULT_LANGUAGE):
        self.language = language
        self._texts = _load(language)

    def __call__(self, key: str, **values) -> str:
        return self._texts[key].format(**values)

    def keys(self):
        """Every key there is a text for."""
        return self._texts.keys()

    def page(self) -> dict[str, str]:
        """The texts the page itself puts on screen, with their placeholders."""
        return {k: v for k, v in self._texts.items() if k.startswith("ui.")}

    def date(self, iso: str) -> str:
        """An ISO date written out; anything else is returned as it is."""
        try:
            d = date.fromisoformat(str(iso))
        except ValueError:
            return str(iso)
        month = self("date.months").split("|")[d.month - 1]
        return self("date.first_day" if d.day == 1 else "date.day", day=d.day, month=month, year=d.year)


@lru_cache
def texts(language: str = DEFAULT_LANGUAGE) -> Texts:
    """The texts of a language in `LANGUAGES`."""
    return Texts(language)


def pick_language(wanted: str | None) -> str:
    """The first language of a comma-separated list, such as a browser's `es-CO,es,en`, that there is a file for."""
    for tag in (wanted or "").split(","):
        code = tag.split(";")[0].strip().lower().replace("_", "-").split("-")[0]
        if code in LANGUAGES:
            return code
    return DEFAULT_LANGUAGE
