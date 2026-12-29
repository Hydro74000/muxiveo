"""Corrections typographiques d'un texte reconnu par OCR : une règle, un cas corrigé et un cas laissé tel quel."""
from __future__ import annotations

import pytest

from core.subtitles.ocr_rules import corrected_lines


def _corrected(language: str, *lines: str, unsure: str = "", confidence: float = 0.6) -> tuple[str, ...]:
    """Lignes corrigées : caractères de ``unsure`` lus à ``confidence``, les autres à 0,99."""
    return corrected_lines([(line, [confidence if char in unsure else 0.99 for char in line]) for line in lines],
                           language)


@pytest.mark.parametrize(("language", "read", "expected"), [
    ("fra", "Quoi！", "Quoi!"),
    ("fra", "Où ça？ Là：ici", "Où ça? Là:ici"),
    ("jpn", "何！？", "何！？"),  # ponctuation d'usage
    ("ron", "Şi ţara", "Și țara"),
    ("tur", "Şimdi", "Şimdi"),  # cédille turque
    ("hin", "नहीं |", "नहीं।"),
    ("hin", "नहीं । हां|", "नहीं। हां।"),
    ("eng", "a | b", "a | b"),
])
def test_forms_absent_from_the_language_are_replaced_even_when_read_with_confidence(
        language: str, read: str, expected: str) -> None:
    assert _corrected(language, read) == (expected,)


@pytest.mark.parametrize(("language", "read", "unsure", "expected"), [
    ("fra", "I'homme et I'eau", "I", "l'homme et l'eau"),
    ("fra", "lls sont là", "l", "Ils sont là"),
    ("fra", "ll arrive", "l", "Il arrive"),
    ("fra", "Louis II a dit", "I", "Louis II a dit"),
    ("ita", "I'amico", "I", "l'amico"),
    ("eng", "l'm here and l know", "l", "I'm here and I know"),
    ("eng", "You'l see", "l", "You'll see"),
    ("spa", "no, Ilegó tarde", "I", "no, llegó tarde"),
    ("ukr", "мoва", "o", "мова"),  # « o » latin dans un mot cyrillique
    ("ukr", "Лokшина", "ok", "Локшина"),
])
def test_twin_letters_are_replaced_only_when_read_without_confidence(
        language: str, read: str, unsure: str, expected: str) -> None:
    assert _corrected(language, read, unsure=unsure) == (expected,)
    assert _corrected(language, read) == (read,)


def test_a_word_mixing_alphabets_is_corrected_only_when_every_latin_letter_has_a_twin() -> None:
    assert _corrected("ukr", "OK, 3breхав", unsure="OKbre") == ("OK, 3breхав",)


def test_french_cedilla_is_capital_only_where_a_sentence_starts() -> None:
    assert _corrected("fra", "ça va ? ça va.", "- ça alors", unsure="ç") == ("Ça va ? Ça va.", "- Ça alors")
    assert _corrected("fra", "Je veux", "ça et ça", unsure="ç") == ("Je veux", "ça et ça")
    assert _corrected("fra", "ça va") == ("ça va",)


def test_music_notes_missing_from_the_models_are_restored() -> None:
    assert _corrected("eng", "J Rollin' fast J", unsure="J") == ("♪ Rollin' fast ♪",)
    assert _corrected("eng", "And then someday", "I'll be there S", unsure="S") == \
        ("♪ And then someday", "I'll be there ♪")
    # Chanson ouverte par une note : la dernière lettre isolée en est une aussi, même lue avec assurance.
    assert corrected_lines([("J My God,", [0.4] + [0.99] * 8), ("ain't right S", [0.99] * 13)], "eng") == \
        ("♪ My God,", "ain't right ♪")
    assert _corrected("eng", "s Worry s", unsure="s") == ("♪ Worry ♪",)
    assert _corrected("eng", "S ...worry?S", unsure="S") == ("♪ ...worry? ♪",)
    assert _corrected("eng", "CAL:", "Why do I... S", unsure="S") == ("CAL:", "♪ Why do I... ♪")
    # Vraie lettre isolée (lue avec assurance), chanson annoncée par une phrase, dialogue : rien d'ajouté.
    assert _corrected("eng", "Agent J", unsure="J", confidence=0.85) == ("Agent J",)
    assert _corrected("eng", "He sings:", "♪ la la ♪") == ("He sings:", "♪ la la ♪")
    assert _corrected("eng", "- Hey", "- la la ♪") == ("- Hey", "- la la ♪")


@pytest.mark.parametrize(("lines", "expected"), [
    (("Vamos!",), ("¡Vamos!",)),
    (("Hola. No puede", "ser! Ven."), ("Hola. ¡No puede", "ser! Ven.")),
    (("-Corre!", "-Ya voy!"), ("-¡Corre!", "-¡Ya voy!")),
    (("¡Vamos!",), ("¡Vamos!",)),
    (("¿Qué? Nada.",), ("¿Qué? Nada.",)),
    (("17.000! Esos tipos",), ("¡17.000! Esos tipos",)),  # point d'un nombre, d'une abréviation : pas une phrase
    (("Corre, Sr. Solo!",), ("¡Corre, Sr. Solo!",)),
    (("y se fue!",), ("y se fue!",)),  # phrase commencée dans l'image précédente
])
def test_spanish_opening_mark_heads_the_sentence_closed_by_an_exclamation(
        lines: tuple[str, ...], expected: tuple[str, ...]) -> None:
    assert _corrected("spa", *lines) == expected
    assert _corrected("eng", *lines) == lines


def test_unknown_confidences_only_allow_forms_absent_from_the_language() -> None:
    assert corrected_lines([("I'homme！", ())], "fra") == ("I'homme!",)
    assert corrected_lines([], "fra") == ()


def test_true_letters_spaces_and_opened_sentences_are_kept():
    """Vraies lettres isolées (0,97 au moins par le moteur), espace après un crochet, « ¡ » lu avant une abréviation."""
    assert _corrected("eng", "This is Agent J") == ("This is Agent J",)
    for text in ("[ Door closes]", "( sighs)"):
        assert _corrected("eng", text, unsure=" ") == (text,)
    assert _corrected("ces", "S tebou.", unsure="S") == ("S tebou.",)
    for text in ("¡Gracias, Lic. García!", "¡Felicidades, Ing. García!", "¡Hola... amigo!", "¡Ven. Corre!"):
        assert _corrected("spa", text) == (text,)
    assert _corrected("spa", "Gracias, Lic. García!") == ("¡Gracias, Lic. García!",)
    assert _corrected("spa", "¡Hola! Ven!") == ("¡Hola! ¡Ven!",)
