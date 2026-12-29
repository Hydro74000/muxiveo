"""
tests/test_i18n.py — Régressions i18n des contrôles Qt.
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

from PySide6.QtWidgets import QComboBox, QTabWidget, QWidget

from core.i18n import apply_translations, set_current_language


_PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _locale_catalog() -> dict[str, dict[str, str]]:
    return json.loads((_PROJECT_ROOT / "locales.json").read_text(encoding="utf-8"))


def _call_name(node: ast.Call) -> str:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return ""


def _constant_string(node: ast.AST) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _is_translate_text_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    return _call_name(node) == "translate_text"


def _looks_user_facing(text: str) -> bool:
    if not text or text.strip() != text or len(text) <= 1:
        return False
    if text.startswith(("_", "Q", "color:", "#", "font", "background", "border", "padding", "margin")):
        return False
    return any(ch.isspace() for ch in text) or any(ch in text for ch in "éèêàùçÉÀôîû…?:«»")


def _assert_catalog_entries(strings: list[tuple[Path, int, str]]) -> None:
    catalog = _locale_catalog()
    missing = [
        f"{path.relative_to(_PROJECT_ROOT)}:{line}: {text!r}"
        for path, line, text in strings
        if text not in catalog or "fra" not in catalog[text] or "eng" not in catalog[text]
    ]
    assert missing == []


def test_i18n_translations_keep_the_parameters_of_their_source():
    """Un paramètre perdu ou renommé dans une traduction ferait disparaître sa valeur à l'écran."""
    parameters = re.compile(r"\{[A-Za-z_]\w*\}")
    wrong = [f"{language}: {source!r}" for source, values in _locale_catalog().items()
             for language, text in values.items() if set(parameters.findall(text)) != set(parameters.findall(source))]
    assert wrong == []


def test_i18n_catalog_covers_translate_text_literals():
    paths = [
        *(_PROJECT_ROOT / "core").rglob("*.py"),
        *(_PROJECT_ROOT / "ui").rglob("*.py"),
        *(_PROJECT_ROOT / "workers").rglob("*.py"),
        *(_PROJECT_ROOT / "cli").rglob("*.py"),
        _PROJECT_ROOT / "main.py",
        _PROJECT_ROOT / "launcher.py",
    ]
    strings: list[tuple[Path, int, str]] = []
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or _call_name(node) != "translate_text" or not node.args:
                continue
            text = _constant_string(node.args[0])
            if text is not None:
                strings.append((path, node.lineno, text))

    _assert_catalog_entries(strings)


def test_i18n_catalog_covers_known_qt_literal_sources():
    qt_constructors = {
        "QAction",
        "QCheckBox",
        "QGroupBox",
        "QLabel",
        "QPushButton",
        "QRadioButton",
        "QToolButton",
    }
    methods = {
        "addItem",
        "addTab",
        "setHeaderLabels",
        "setHorizontalHeaderLabels",
        "setPlaceholderText",
        "setStatusTip",
        "setText",
        "setTitle",
        "setToolTip",
        "setWindowTitle",
    }
    strings: list[tuple[Path, int, str]] = []
    for path in [*(_PROJECT_ROOT / "ui").rglob("*.py"), _PROJECT_ROOT / "main.py"]:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = _call_name(node)
            if isinstance(node.func, ast.Name) and name in qt_constructors and node.args:
                text = _constant_string(node.args[0])
                if text and _looks_user_facing(text) and not _is_translate_text_call(node.args[0]):
                    strings.append((path, node.lineno, text))
            if name in methods and node.args:
                values = node.args[0].elts if isinstance(node.args[0], (ast.List, ast.Tuple)) else [node.args[0]]
                for value in values:
                    text = _constant_string(value)
                    if text and _looks_user_facing(text) and not _is_translate_text_call(value):
                        strings.append((path, node.lineno, text))

    _assert_catalog_entries(strings)


def test_i18n_catalog_covers_settings_and_advanced_param_specs():
    strings: list[tuple[Path, int, str]] = []

    config_path = _PROJECT_ROOT / "core" / "config.py"
    config_tree = ast.parse(config_path.read_text(encoding="utf-8"), filename=str(config_path))
    for node in ast.walk(config_tree):
        if not isinstance(node, ast.Dict):
            continue
        for key_node, value_node in zip(node.keys, node.values):
            if (
                isinstance(key_node, ast.Constant)
                and key_node.value in {"title", "label", "description"}
                and isinstance(value_node, ast.Constant)
                and isinstance(value_node.value, str)
            ):
                strings.append((config_path, value_node.lineno, value_node.value))

    specs_path = _PROJECT_ROOT / "ui" / "dialogs" / "extra_params_dialog.py"
    specs_tree = ast.parse(specs_path.read_text(encoding="utf-8"), filename=str(specs_path))
    for node in ast.walk(specs_tree):
        if not isinstance(node, ast.Call):
            continue
        for keyword in node.keywords:
            if (
                keyword.arg in {"label", "tooltip", "title"}
                and isinstance(keyword.value, ast.Constant)
                and isinstance(keyword.value.value, str)
            ):
                strings.append((specs_path, keyword.value.lineno, keyword.value.value))

    _assert_catalog_entries(strings)


def test_apply_translations_translates_combobox_items_and_keeps_source(qt_app):
    root = QWidget()
    combo = QComboBox(root)
    combo.addItem("Parcourir…", "browse")
    combo.addItem("Réglages", "settings")

    set_current_language("eng")
    apply_translations(root)
    assert combo.itemText(0) == "Browse..."
    assert combo.itemText(1) == "Settings"

    set_current_language("fra")
    apply_translations(root)
    assert combo.itemText(0) == "Parcourir…"
    assert combo.itemText(1) == "Réglages"


def test_apply_translations_translates_tabwidget_titles_and_keeps_source(qt_app):
    root = QWidget()
    tabs = QTabWidget(root)
    tabs.addTab(QWidget(), "Réglages")
    tabs.addTab(QWidget(), "ENCODAGE")

    set_current_language("eng")
    apply_translations(root)
    assert tabs.tabText(0) == "Settings"
    assert tabs.tabText(1) == "ENCODING"

    set_current_language("fra")
    apply_translations(root)
    assert tabs.tabText(0) == "Réglages"
    assert tabs.tabText(1) == "ENCODAGE"


def test_apply_translations_escapes_tabwidget_ampersands(qt_app):
    root = QWidget()
    tabs = QTabWidget(root)
    tabs.addTab(QWidget(), "Sources & Audio")

    apply_translations(root)

    assert tabs.tabText(0) == "Sources && Audio"


def test_template_with_repeated_placeholder_matches_same_value() -> None:
    """Un paramètre répété dans un gabarit ne doit pas casser la compilation des motifs du catalogue."""
    from core.i18n import _compiled_pattern

    pattern = _compiled_pattern("Base {kind} attendue, Film 1 en {other} : choisissez {kind}.")
    assert pattern is not None
    match = pattern.fullmatch("Base HLG attendue, Film 1 en PQ : choisissez HLG.")
    assert match is not None and match.groupdict() == {"kind": "HLG", "other": "PQ"}
    assert pattern.fullmatch("Base HLG attendue, Film 1 en PQ : choisissez SDR.") is None


def test_catalog_patterns_are_compiled_once(monkeypatch) -> None:
    """Les motifs des gabarits à paramètres sont compilés une fois pour tout le catalogue : un cache borné plus
    petit que le catalogue recompilait tout à chaque traduction (démarrage de plusieurs secondes)."""
    import core.i18n as i18n

    i18n._pattern_templates()                           # catalogue compilé
    calls: list[str] = []
    original = i18n._compiled_pattern
    monkeypatch.setattr(i18n, "_compiled_pattern", lambda template: calls.append(template) or original(template))
    for _ in range(3):
        i18n.translate_text("Texte absent du catalogue 1234")
    assert calls == []


def test_parameter_templates_prefer_the_most_specific_and_accept_multiline_details() -> None:
    """Un gabarit fait surtout de paramètres ne masque pas un gabarit précis ; un détail sur plusieurs lignes (sortie
    d'outil) se traduit aussi."""
    from core.i18n import translate_text

    assert translate_text("Playlist Blu-ray modifiée depuis son inspection ; rechargez-la (flux 2 : AC3 inspecté).",
                          language="eng") == "Blu-ray playlist changed since it was inspected; reload it (stream 2: AC3 inspected)."
    assert translate_text("Préparation Dolby Vision de a.mpls impossible : un\ndeux", language="eng") == \
        "Dolby Vision preparation of a.mpls failed: un\ndeux"


def test_blu_ray_remux_messages_are_translated() -> None:
    """Messages émis par le lot A2 (repli de la synchro avancée, garde du disque, sonde de forme d'onde)."""
    from core.bluray_p7.space import _shortage
    from core.i18n import translate_text

    for message in (
        "Sync réelle audio avancée écartée : assemblage natif d'un Matroska, décalage simple exact (codec=dts, stream=2).",
        "Sync réelle audio avancée écartée : piste qui démarre après le début de sa source (codec=dts, stream=2) ; "
        "fallback offset.",
        "Départ de la piste illisible sur la playlist Blu-ray.",
        "/x/BDMV/STREAM/a.mkv désigne un fichier de structure Blu-ray ; rien n'a été écrit.",
        _shortage("passe", 3 * 1024**3, 1024**3),
    ):
        assert translate_text(message, language="eng") != message, message


def test_subtitle_reading_warnings_are_translated() -> None:
    """Avertissements de lecture des répliques, traduits dynamiquement par le Synchro Studio."""
    from core.subtitles.cues import IMAGE_SUBTITLES_UNSUPPORTED, READING_WARNINGS

    _assert_catalog_entries([(Path(__file__), 0, text) for text in (*READING_WARNINGS, IMAGE_SUBTITLES_UNSUPPORTED)])


def test_subtitle_sync_policy_messages_are_translated() -> None:
    """Avertissements de l'appariement et de la politique d'une mesure sous-titre (sous-titre image conservé),
    traduits dynamiquement par le panneau Conteneur."""
    from core.subtitles.match import MATCH_WARNINGS
    from core.workflows.sync_ownership import PROTECTED_WARNING

    _assert_catalog_entries([(Path(__file__), 0, text) for text in (PROTECTED_WARNING, *MATCH_WARNINGS)])
