"""
core/i18n.py — Localisation JSON légère pour l'UI et les messages maîtrisés.
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from PySide6.QtCore import QLocale, Qt
from PySide6.QtWidgets import (
    QAbstractButton,
    QComboBox,
    QGroupBox,
    QLineEdit,
    QPlainTextEdit,
    QTabWidget,
    QTableWidget,
    QTextEdit,
    QWidget,
)

from core.lang_tags import Rfc5646LanguageTags


_LOCALES_PATH = Path(__file__).parent.parent / "locales.json"
_FALLBACK_LANGUAGE = "eng"
_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")
_HEADER_SOURCE_ROLE = int(Qt.ItemDataRole.UserRole) + 913
_COMBO_SOURCE_ROLE = int(Qt.ItemDataRole.UserRole) + 914

_current_language = _FALLBACK_LANGUAGE
_catalog_cache: dict[str, dict[str, str]] | None = None


class _SafeFormatDict(dict[str, Any]):
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def _catalog() -> dict[str, dict[str, str]]:
    global _catalog_cache
    if _catalog_cache is not None:
        return _catalog_cache
    if not _LOCALES_PATH.exists():
        _catalog_cache = {}
        return _catalog_cache
    data = json.loads(_LOCALES_PATH.read_text(encoding="utf-8"))
    _catalog_cache = {
        str(key): {str(lang).lower(): str(value) for lang, value in values.items()}
        for key, values in data.items()
        if isinstance(values, dict)
    }
    return _catalog_cache


def refresh_catalog() -> None:
    global _catalog_cache
    _catalog_cache = None
    _pattern_templates.cache_clear()


def normalize_language(code: str | None) -> str:
    if not code:
        return _FALLBACK_LANGUAGE
    raw = code.strip()
    if not raw:
        return _FALLBACK_LANGUAGE
    if len(raw) == 3:
        ietf = Rfc5646LanguageTags.from_iso639_2(raw)
        if ietf:
            canonical = Rfc5646LanguageTags.to_iso639_2(ietf) or raw.lower()
            return canonical.lower()
    normalized = Rfc5646LanguageTags.from_locale_name(raw)
    return normalized or _FALLBACK_LANGUAGE


def set_current_language(code: str | None) -> str:
    global _current_language
    _current_language = normalize_language(code)
    return _current_language


def install_qt_translations(language: str | None = None) -> bool:
    """Traductions propres à Qt dans la langue de l'application : boutons standard des boîtes de dialogue
    (Oui, Non, Annuler…), menus contextuels des champs de saisie. Sans effet hors application Qt ou en
    anglais ; la traduction précédente est remplacée. True si une traduction est installée."""
    from PySide6.QtCore import QCoreApplication, QLibraryInfo, QTranslator

    app = QCoreApplication.instance()
    if app is None:
        return False
    previous = getattr(app, "_muxiveo_qt_translator", None)
    if previous is not None:
        app.removeTranslator(previous)
        app._muxiveo_qt_translator = None  # type: ignore[attr-defined]
    tag = Rfc5646LanguageTags.from_iso639_2(normalize_language(language or _current_language)) or ""
    primary = tag.split("-")[0].lower()
    if not primary or primary == "en":
        return False
    import PySide6

    translator = QTranslator(app)
    folders = (QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath),
               str(Path(PySide6.__file__).parent / "Qt" / "translations"))
    for folder in folders:
        if translator.load(f"qtbase_{primary}", folder):
            app.installTranslator(translator)
            app._muxiveo_qt_translator = translator  # type: ignore[attr-defined]
            return True
    return False


def current_language() -> str:
    return _current_language


def available_languages() -> list[tuple[str, str]]:
    codes: set[str] = set()
    for values in _catalog().values():
        codes.update(str(code).lower() for code in values)

    normalized_codes: set[str] = set()
    for code in codes:
        normalized = normalize_language(code)
        if len(normalized) == 3 and Rfc5646LanguageTags.from_iso639_2(normalized):
            normalized_codes.add(normalized)

    if not normalized_codes:
        normalized_codes = {"fra", "eng"}

    items: list[tuple[str, str]] = []
    for code in sorted(normalized_codes):
        ietf = Rfc5646LanguageTags.from_iso639_2(code) or code
        locale = QLocale(ietf)
        native = locale.nativeLanguageName().strip()
        if code == "eng":
            native = "English"
        elif not native:
            native = QLocale.languageToString(locale.language()).strip()
        if not native:
            native = Rfc5646LanguageTags.iso639_2_name(code) or code
        name = native[:1].upper() + native[1:] if native else code
        items.append((code, name))

    return sorted(items, key=lambda item: item[1].lower())


def _lookup_template(template: str, language: str) -> str:
    values = _catalog().get(template)
    if not values:
        return template
    return (
        values.get(language)
        or values.get(_FALLBACK_LANGUAGE)
        or values.get("fra")
        or next(iter(values.values()), template)
    )


def _compiled_pattern(template: str) -> re.Pattern[str] | None:
    matches = list(_PLACEHOLDER_RE.finditer(template))
    if not matches:
        return None

    parts: list[str] = []
    seen: set[str] = set()
    cursor = 0
    for match in matches:
        name = match.group(1)
        parts.append(re.escape(template[cursor:match.start()]))
        # Paramètre répété : même valeur aux deux endroits (référence arrière, un groupe nommé par paramètre).
        parts.append(f"(?P={name})" if name in seen else f"(?P<{name}>.+?)")
        seen.add(name)
        cursor = match.end()
    parts.append(re.escape(template[cursor:]))
    # DOTALL : un paramètre peut porter un détail sur plusieurs lignes (sortie d'outil).
    return re.compile("^" + "".join(parts) + "$", re.DOTALL)


@lru_cache(maxsize=1)
def _pattern_templates() -> tuple[tuple[str, re.Pattern[str]], ...]:
    """Gabarits à paramètres du catalogue et leur motif, compilés une seule fois (un cache borné recompilait tout
    le catalogue à chaque traduction dès qu'il dépassait sa taille)."""
    compiled = ((template, _compiled_pattern(template)) for template in _catalog())
    # Le plus de texte fixe d'abord : un gabarit fait surtout de paramètres (« {lang_name} {codec} {channels} … »)
    # correspond à presque tout message et masquerait un gabarit précis.
    return tuple(sorted(((template, pattern) for template, pattern in compiled if pattern is not None),
                        key=lambda item: -len(_PLACEHOLDER_RE.sub("", item[0]))))


def translate_text(text: str, language: str | None = None, **kwargs: Any) -> str:
    if not text:
        return text

    lang = normalize_language(language or _current_language)

    if kwargs:
        template = _lookup_template(text, lang)
        payload = _SafeFormatDict({k: str(v) for k, v in kwargs.items()})
        return template.format_map(payload)

    if text in _catalog():
        return _lookup_template(text, lang)

    for template, pattern in _pattern_templates():
        match = pattern.fullmatch(text)
        if match is None:
            continue
        translated = _lookup_template(template, lang)
        payload = _SafeFormatDict(match.groupdict())
        return translated.format_map(payload)

    return text


def _translated_source(widget: QWidget, property_name: str, current_value: str) -> str:
    prop_key = f"_i18n_source_{property_name}"
    source = widget.property(prop_key)
    if source is None:
        widget.setProperty(prop_key, current_value)
        source = current_value
    return str(source)


def _translate_widget_property(
    widget: QWidget,
    getter_name: str,
    setter_name: str,
    property_name: str,
) -> None:
    if widget.property("_i18n_skip"):
        return
    getter = getattr(widget, getter_name, None)
    setter = getattr(widget, setter_name, None)
    if getter is None or setter is None:
        return
    current = getter()
    if not isinstance(current, str) or not current:
        return
    source = _translated_source(widget, property_name, current)
    setter(translate_text(source))


def _translate_table_headers(table: QTableWidget) -> None:
    for column in range(table.columnCount()):
        item = table.horizontalHeaderItem(column)
        if item is None:
            continue
        source = item.data(_HEADER_SOURCE_ROLE) or item.text()
        if not source:
            continue
        item.setData(_HEADER_SOURCE_ROLE, source)
        item.setText(translate_text(str(source)))


def _translate_combo_items(combo: QComboBox) -> None:
    for index in range(combo.count()):
        source = combo.itemData(index, _COMBO_SOURCE_ROLE) or combo.itemText(index)
        if not source:
            continue
        combo.setItemData(index, source, _COMBO_SOURCE_ROLE)
        combo.setItemText(index, translate_text(str(source)))


def _translate_tab_titles(tabs: QTabWidget) -> None:
    prop_key = "_i18n_tab_sources"
    count = tabs.count()
    sources_prop = tabs.property(prop_key)
    sources = list(sources_prop) if isinstance(sources_prop, list) else []

    if len(sources) < count:
        for index in range(len(sources), count):
            sources.append(tabs.tabText(index))
    elif len(sources) > count:
        sources = sources[:count]

    for index in range(count):
        source = sources[index] or tabs.tabText(index)
        if not source:
            continue
        sources[index] = source
        tabs.setTabText(index, translate_text(str(source)).replace("&", "&&"))

    tabs.setProperty(prop_key, sources)


def apply_translations(root: QWidget) -> None:
    widgets = [root]
    widgets.extend(root.findChildren(QWidget))

    for widget in widgets:
        _translate_widget_property(widget, "windowTitle", "setWindowTitle", "window_title")
        _translate_widget_property(widget, "toolTip", "setToolTip", "tool_tip")

        if isinstance(widget, QAbstractButton):
            _translate_widget_property(widget, "text", "setText", "text")

        if isinstance(widget, QGroupBox):
            _translate_widget_property(widget, "title", "setTitle", "title")

        if widget.__class__.__name__ == "QLabel":
            _translate_widget_property(widget, "text", "setText", "text")

        if isinstance(widget, QLineEdit):
            _translate_widget_property(widget, "placeholderText", "setPlaceholderText", "placeholder")

        if isinstance(widget, (QPlainTextEdit, QTextEdit)):
            _translate_widget_property(widget, "placeholderText", "setPlaceholderText", "placeholder")

        if isinstance(widget, QComboBox):
            _translate_combo_items(widget)

        if isinstance(widget, QTabWidget):
            _translate_tab_titles(widget)

        if isinstance(widget, QTableWidget):
            _translate_table_headers(widget)
