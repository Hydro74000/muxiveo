"""Corrections typographiques d'un texte reconnu par OCR : signes que les modèles n'ont pas (« ♪ », « ¡ », « । ») et
lettres jumelles (I / l, ç / Ç). Règles tirées des erreurs du banc B5, limitées aux caractères peu sûrs (sauf formes
qui n'existent pas dans la langue) : aucune des lignes justes du banc n'est modifiée."""
from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass

#: Un caractère lu avec au moins cette confiance n'est jamais remplacé ; « ♪ », absent des modèles, est toujours lu avec
#: moins d'assurance qu'une vraie lettre (≤ 0,70 au banc).
SURE_CONFIDENCE = 0.9
_NOTE_CONFIDENCE = 0.75
_ALWAYS = 2.0  # forme qui n'existe pas dans la langue : remplacée même lue avec confiance
_WIDE = {"jpn", "kor", "zho", "yue"}  # ponctuation pleine largeur d'usage
_ASCII = str.maketrans("！？：；，（）", "!?:;,()")
_COMMA_BELOW = str.maketrans("şţŞŢ", "șțȘȚ")
_DANDA = {"hin", "mar", "nep"}
_S_WORD = {"ces", "slk", "slv", "hrv", "bos", "srp", "pol"}  # « s » y est un mot (« avec »), jamais une note en tête
_CYRILLIC = {"rus", "ukr", "bel", "bul", "mkd"}
_TWINS = str.maketrans("aeocpxykmtzABEKMHOPCTX", "аеосрхукмтзАВЕКМНОРСТХ")
_LATIN_WORD = re.compile(r"[A-Za-z]")
_CYRILLIC_WORD = re.compile(r"[\u0400-\u04ff]")
_END = ".!?…:"  # fin de phrase, avant une majuscule
#: Point qui ne ferme pas une phrase espagnole : nombre (« 17.000 »), abréviation (« Sr. »).
_SPANISH_DOT = re.compile(r"\.(?=\w)|\b(?:[Ss]r(?:t?a)?|[Dd]ra?|Sto|Sta|St|Mrs?|Ms|Prof|Gral|Cap|Tte|Lic|Ing|Arq|Excmo|[A-Z])\.")
#: Lettres jumelles : (motif, texte) du groupe « x », dans les seules langues où la forme lue n'existe pas.
_LETTERS: dict[str, tuple[tuple[str, str], ...]] = {
    "fra": ((r"\b(?P<x>I)(?=['’]\w)", "l"), (r"\b(?P<x>lls|IIs)\b", "Ils"), (r"\b(?P<x>ll)\b", "Il"),
            (r"(?:^|[.!?…-] ?)(?P<x>II)(?= [a-zà-ÿ])", "Il")),
    "ita": ((r"\b(?P<x>I)(?=['’]\w)", "l"),),
    "cat": ((r"\b(?P<x>I)(?=['’]\w)", "l"),),
    "eng": ((r"\b(?P<x>l)(?=['’](?:m|ll|ve|d)\b)", "I"), (r"(?<![\w'’])(?P<x>l)(?![\w'’])", "I"),
            (r"\b(?:I|[Yy]ou|[Hh]e|[Ss]he|[Ii]t|[Ww]e|[Tt]hey|[Tt]hat|[Tt]here|[Ww]ho)['’](?P<x>l)\b", "ll")),
    "spa": ((r"(?<=[a-záéíóúñ,] )(?P<x>I)(?=l[aeiouáéíóú])", "l"),),
}


@dataclass
class _Line:
    """Ligne et confiance de chacun de ses caractères, modifiées ensemble."""

    text: str
    confidences: list[float]

    def replace(self, pattern: str, new: str | Callable[[str], str], *, below: float = SURE_CONFIDENCE) -> None:
        """Groupe « x » de chaque occurrence remplacé si un de ses caractères est lu sous ``below``."""
        for match in reversed(list(re.finditer(pattern, self.text))):
            start, end = match.span("x")
            read = self.confidences[start:end]
            if min(read) < below:
                text = new if isinstance(new, str) else new(match.group("x"))
                self.text = self.text[:start] + text + self.text[end:]
                self.confidences[start:end] = [min(read)] * len(text)


def corrected_lines(lines: Sequence[tuple[str, Sequence[float]]], language: str) -> tuple[str, ...]:
    """Lignes d'une image (texte, confiance de chaque caractère), de haut en bas, corrigées pour ``language`` (clé
    :func:`core.lang_tags.language_key`). Confiances inconnues : caractères tenus pour sûrs."""
    state = [_Line(text, list(chars) if len(chars) == len(text) else [1.0] * len(text)) for text, chars in lines]
    for line in state:
        if language not in _WIDE:
            line.replace("(?P<x>[！？：；，（）])", lambda read: read.translate(_ASCII), below=_ALWAYS)
        if language == "ron":
            line.replace("(?P<x>[şţŞŢ])", lambda read: read.translate(_COMMA_BELOW), below=_ALWAYS)
        if language in _DANDA:
            line.replace(r"(?P<x>\s*[|।])(?=\s|$)", "।", below=_ALWAYS)
        if language in _CYRILLIC:
            _cyrillic_words(line)
        for pattern, new in _LETTERS.get(language, ()):
            line.replace(pattern, new)
    if language == "fra":
        _capital_cedilla(state)
    _music_notes(state, "J" if language in _S_WORD else "JSs")
    if language == "spa":
        _opening_marks(state)
    return tuple(line.text for line in state)


def _cyrillic_words(line: _Line) -> None:
    """Lettres latines d'un mot en partie cyrillique, si toutes ont leur jumelle (sinon mot illisible, laissé)."""
    for word in re.finditer(r"\w+", line.text):
        text = word.group()
        fixed = text.translate(_TWINS)
        if _CYRILLIC_WORD.search(text) and not _LATIN_WORD.search(fixed):
            for index, (read, twin) in enumerate(zip(text, fixed), word.start()):
                if read != twin and line.confidences[index] < SURE_CONFIDENCE:
                    line.text = line.text[:index] + twin + line.text[index + 1:]


def _capital_cedilla(state: list[_Line]) -> None:
    """« ça » en tête de phrase : majuscule (même dessin que la minuscule, à la hauteur près)."""
    opened = True
    for line in state:
        line.replace(r"(?:(?<=[.!?…] )|(?<=^- )|(?<=^-)" + (r"|^" if opened else "") + r")(?P<x>ç)", "Ç")
        opened = line.text.rstrip().endswith(tuple(_END))


def _music_notes(state: list[_Line], leading: str) -> None:
    """« ♪ » lu « J » ou « S » isolé au bord d'une ligne (``leading`` : lettres admises en tête), ou laissé en blanc en
    tête d'une réplique que ferme une note. Une vraie lettre isolée est lue à 0,97 au moins ; une chanson ouverte par une
    note finit par une note, même lue avec assurance."""
    for line in state:
        line.replace(rf"^(?P<x>[{leading}])(?=\s|$)", "♪", below=_NOTE_CONFIDENCE)
        line.replace(r"(?<=\s)(?P<x>[JS])$", "♪", below=_NOTE_CONFIDENCE)
    sung = False
    for line in state:
        sung = sung or line.text.startswith("♪")
        if sung:
            line.replace(r"(?<=\s)(?P<x>[JS])$", "♪", below=_ALWAYS)
            line.replace(r"(?<=\s)(?P<x>s)$", "♪", below=_NOTE_CONFIDENCE)
            line.replace(r"(?<=[?!…,])(?P<x>[JS])$", " ♪", below=_ALWAYS)
        sung = sung and not line.text.endswith("♪")
    notes = sum(line.text.count("♪") for line in state)
    if notes != 1 or not state[-1].text.endswith(" ♪"):
        return
    first = next((line for line in state if not line.text.endswith(":")), state[-1])  # après le nom du chanteur
    first.replace(rf"^(?P<x>[{leading}])(?=\s)", "♪", below=_ALWAYS)
    if not first.text.startswith(("♪", "-", "[", "(")):
        first.text, first.confidences = "♪ " + first.text, [0.0, 0.0, *first.confidences]


def _opening_marks(state: list[_Line]) -> None:
    """« ¡ » (absent des modèles) rendu en tête de la phrase que ferme un « ! », si elle commence dans l'image et qu'un
    « ¡ » lu n'ouvre pas déjà ce « ! »."""
    start: tuple[_Line, int] | None = None
    marks: list[tuple[_Line, int]] = []
    fresh = True  # début de phrase attendu au prochain mot
    opened = False  # « ¡ » lu, pas encore refermé
    for line in state:
        inner = {match.end() - 1 for match in _SPANISH_DOT.finditer(line.text)}
        for index, char in enumerate(line.text):
            if index == 0 and line.text.startswith("-"):
                fresh = True
            if index in inner:
                continue
            if char == "¡":
                start, fresh, opened = None, False, True
            elif char == "!" and opened:
                start, fresh, opened = None, True, False
            elif opened:
                continue
            elif char in ".!?…":
                if char == "!" and start is not None:
                    marks.append(start)
                start, fresh = None, True
            elif fresh and (char.isalnum() or char in "¿\"«“"):
                start, fresh = ((line, index) if not char.islower() else None), False
    for line, index in reversed(marks):
        line.text = line.text[:index] + "¡" + line.text[index:]
        line.confidences.insert(index, 0.0)
