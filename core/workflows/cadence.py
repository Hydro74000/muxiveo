"""Module de détection et conversion de cadence audio/vidéo (PAL 25 FPS <-> Cinéma 23.976/24 FPS).

Fournit :
- Détection A : par les métadonnées vidéo (master vs donneur).
- Détection B : par régression linéaire acoustique (fallback si audio pur).
- Génération des filtres de transformation (atempo préservant la tonalité vs asetrate puriste).
"""
from __future__ import annotations

import math

from dataclasses import dataclass, replace
from enum import Enum
from fractions import Fraction
import re
from typing import Any


class CadenceType(str, Enum):
    NONE = "none"
    PAL_TO_FILM_23976 = "pal_to_film_23976"  # PAL 25.000 -> Film 23.976 (ralentit de ~4.1 %)
    PAL_TO_FILM_24 = "pal_to_film_24"        # PAL 25.000 -> Film 24.000 (ralentit de ~4.0 %)
    FILM_23976_TO_PAL = "film_23976_to_pal"  # Film 23.976 -> PAL 25.000 (accélère de ~4.27 %)
    FILM_24_TO_PAL = "film_24_to_pal"        # Film 24.000 -> PAL 25.000 (accélère de ~4.17 %)
    CUSTOM = "custom"


class CadenceAudioMethod(str, Enum):
    AUTO = "auto"          # Détection automatique par analyse de pitch et spectrale
    ATEMPO = "atempo"      # Préservation de la tonalité (time-stretching)
    ASETRATE = "asetrate"  # Hauteur cinéma d'origine avec variation de pitch (ré-échantillonnage)


@dataclass(frozen=True)
class CadenceMismatch:
    """Description d'une différence de cadence détectée entre deux sources."""
    cadence_type: CadenceType
    source_fps: float
    target_fps: float
    speed_factor: float          # Facteur multiplicateur de vitesse (ex: 24000/25025 ≈ 0.95904)
    confidence: float = 1.0      # Niveau de confiance (0.0 à 1.0)
    detection_method: str = "metadata"  # "metadata" ou "acoustic_slope"
    description: str = ""
    speed_ratio: str = ""        # Fraction exacte déduite à la volée des sources vidéo (ex: "24000/25025", "24/25")

    def __post_init__(self):
        if not self.description:
            percent = (self.speed_factor - 1.0) * 100.0
            sign = "+" if percent >= 0 else ""
            desc = f"{self.source_fps:.3f} -> {self.target_fps:.3f} FPS ({sign}{percent:.1f} %)"
            object.__setattr__(self, "description", desc)

    @property
    def time_stretch_ratio(self) -> float:
        """Ratio d'allongement temporel de la durée (1.0 / speed_factor)."""
        if self.speed_factor <= 0:
            return 1.0
        return 1.0 / self.speed_factor

    def inverse(self) -> CadenceMismatch:
        """Conversion réciproque (25 → 23,976 devient 23,976 → 25)."""
        reverse = {
            CadenceType.PAL_TO_FILM_23976: CadenceType.FILM_23976_TO_PAL,
            CadenceType.FILM_23976_TO_PAL: CadenceType.PAL_TO_FILM_23976,
            CadenceType.PAL_TO_FILM_24: CadenceType.FILM_24_TO_PAL,
            CadenceType.FILM_24_TO_PAL: CadenceType.PAL_TO_FILM_24,
        }
        ratio = ""
        if self.speed_ratio:
            try:
                ratio = str(1 / Fraction(self.speed_ratio))
            except (ValueError, ZeroDivisionError):
                ratio = ""
        return CadenceMismatch(
            cadence_type=reverse.get(self.cadence_type, self.cadence_type),
            source_fps=self.target_fps,
            target_fps=self.source_fps,
            speed_factor=1.0 / self.speed_factor if self.speed_factor > 0 else 1.0,
            confidence=self.confidence,
            detection_method=self.detection_method,
            speed_ratio=ratio,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "cadence_type": self.cadence_type.value,
            "source_fps": self.source_fps,
            "target_fps": self.target_fps,
            "speed_factor": self.speed_factor,
            "confidence": self.confidence,
            "detection_method": self.detection_method,
            "description": self.description,
            "speed_ratio": self.speed_ratio,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> CadenceMismatch:
        """Conversion lue d'un document : valeurs finies, vitesse et rapport exact positifs dont l'inverse est fini
        (``ValueError`` sinon ; un débordement ou un dénominateur nul ne devient jamais une vitesse infinie)."""
        values = {name: float(payload.get(name, default)) for name, default in (
            ("source_fps", 0.0), ("target_fps", 0.0), ("speed_factor", 1.0), ("confidence", 1.0))}
        if not all(math.isfinite(value) for value in values.values()) or not _invertible(values["speed_factor"]):
            raise ValueError("Conversion de cadence invalide : valeurs finies et vitesse positive requises.")
        speed_ratio = str(payload.get("speed_ratio", ""))
        if speed_ratio:
            try:
                ratio = float(Fraction(speed_ratio))
            except (ZeroDivisionError, OverflowError):
                ratio = math.inf
            if not _invertible(ratio):
                raise ValueError("Conversion de cadence invalide : rapport exact positif requis.")
        return cls(
            cadence_type=CadenceType(payload.get("cadence_type", "none")),
            detection_method=str(payload.get("detection_method", "metadata")),
            description=str(payload.get("description", "")),
            speed_ratio=speed_ratio,
            **values,
        )


def _invertible(value: float) -> bool:
    """Vitesse utilisable : finie, positive, d'inverse fini (rapport d'allongement de la durée)."""
    return math.isfinite(value) and value > 0 and math.isfinite(1.0 / value)


def active_cadence(mismatch: CadenceMismatch | None) -> CadenceMismatch | None:
    """La conversion si elle change la cadence, sinon None (absente ou de type « none »)."""
    return mismatch if mismatch is not None and getattr(mismatch, "cadence_type", None) not in (None, CadenceType.NONE) else None


def parse_framerate(value: str | float | int | None) -> float | None:
    """Convertit une chaîne ou fraction de framerate (ex: '24000/1001', '23.976025', '25/1') en float."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value) if value > 0 else None

    s = str(value).strip()
    s = re.sub(r"(?i)\s*fps\b", "", s).strip()
    if not s:
        return None

    if "/" in s:
        parts = s.split("/", 1)
        try:
            num = float(parts[0].strip())
            den = float(parts[1].strip())
            if den > 0 and num > 0:
                return num / den
            return None
        except (ValueError, ZeroDivisionError):
            return None

    try:
        val = float(s)
        return val if val > 0 else None
    except ValueError:
        return None


def parse_framerate_fraction(value: str | float | int | Fraction | None) -> Fraction | None:
    """Convertit une chaîne, fraction ou flottant en Fraction exacte (ex: '24000/1001', '25/1', 23.976)."""
    if value is None:
        return None
    if isinstance(value, Fraction):
        return value if value > 0 else None
    if isinstance(value, int):
        return Fraction(value, 1) if value > 0 else None
    if isinstance(value, float):
        if value <= 0:
            return None
        # Reconnaissance des cadences NTSC / Cinéma standard lorsque exprimées en float
        if abs(value - 23.976023976) < 0.002 or abs(value - 23.976) < 0.002:
            return Fraction(24000, 1001)
        if abs(value - 29.97002997) < 0.002 or abs(value - 29.97) < 0.002:
            return Fraction(30000, 1001)
        if abs(value - 59.94005994) < 0.002 or abs(value - 59.94) < 0.002:
            return Fraction(60000, 1001)
        if abs(value - 24.0) < 0.002:
            return Fraction(24, 1)
        if abs(value - 25.0) < 0.002:
            return Fraction(25, 1)
        return Fraction(value).limit_denominator(1001)

    s = str(value).strip()
    s = re.sub(r"(?i)\s*fps\b", "", s).strip()
    if not s:
        return None

    if "/" in s:
        parts = s.split("/", 1)
        try:
            num = int(float(parts[0].strip()))
            den = int(float(parts[1].strip()))
            if den > 0 and num > 0:
                frac = Fraction(num, den)
                # Artefact fréquent de ffprobe sur conteneurs MKV sans DefaultDuration explicite (1000 ms / 42 ms = 500/21 ≈ 23.81 FPS au lieu de 23.976)
                if frac == Fraction(500, 21) or abs(float(frac) - (500 / 21)) < 0.0001:
                    return Fraction(24000, 1001)
                return frac
            return None
        except (ValueError, ZeroDivisionError):
            return None

    try:
        val = float(s)
        return parse_framerate_fraction(val)
    except ValueError:
        return None


# Écart de vitesse maximal d'une vraie conversion de cadence (PAL ↔ cinéma : 4,1 % ; 1000/1001 : 0,1 %).
MAX_CADENCE_SPEED_CHANGE = 0.05


def detect_cadence_from_metadata(
    master_fps_val: str | float | Fraction | None,
    donor_fps_val: str | float | Fraction | None,
    tolerance: float = 0.01,
) -> CadenceMismatch | None:
    """Détection A : Calcule à la volée le ratio exact entre les cadences vidéo master et donneur."""
    m_frac = parse_framerate_fraction(master_fps_val)
    d_frac = parse_framerate_fraction(donor_fps_val)
    if not m_frac or not d_frac:
        return None

    m_fps = float(m_frac)
    d_fps = float(d_frac)

    # Si les deux framerates sont très proches, aucune conversion
    if abs(m_fps - d_fps) <= tolerance:
        return None

    # Ratio exact calculé directement à la volée depuis les cadences des sources (target / source) :
    speed_ratio = m_frac / d_frac
    speed_factor = float(speed_ratio)
    # Au-delà de quelques pour cent, l'écart vient de la structure de la vidéo (télécinéma 29,97 ↔ 23,976,
    # images entrelacées ou doublées 50 ↔ 25) : l'audio garde sa vitesse, aucune conversion n'est due.
    if abs(speed_factor - 1.0) > MAX_CADENCE_SPEED_CHANGE:
        return None

    # Catégorisation pour l'enum et l'UX
    cadence_type = CadenceType.CUSTOM
    if abs(d_fps - 25.0) <= 0.05:
        if abs(m_fps - 24.0) <= 0.01:
            cadence_type = CadenceType.PAL_TO_FILM_24
        elif abs(m_fps - 23.976025) <= 0.02 or abs(m_fps - 23.976) <= 0.02:
            cadence_type = CadenceType.PAL_TO_FILM_23976
    elif abs(m_fps - 25.0) <= 0.05:
        if abs(d_fps - 24.0) <= 0.01:
            cadence_type = CadenceType.FILM_24_TO_PAL
        elif abs(d_fps - 23.976025) <= 0.02 or abs(d_fps - 23.976) <= 0.02:
            cadence_type = CadenceType.FILM_23976_TO_PAL

    if cadence_type == CadenceType.PAL_TO_FILM_23976:
        description = "PAL 25 -> 23.976 FPS (+4,1 %)"
    elif cadence_type == CadenceType.PAL_TO_FILM_24:
        description = "PAL 25 -> 24.000 FPS (+4,0 %)"
    elif cadence_type == CadenceType.FILM_23976_TO_PAL:
        description = "23.976 -> PAL 25 FPS (-4,1 %)"
    elif cadence_type == CadenceType.FILM_24_TO_PAL:
        description = "24.000 -> PAL 25 FPS (-4,0 %)"
    else:
        stretch_pct = (1.0 / speed_factor - 1.0) * 100.0
        sign = "+" if stretch_pct >= 0 else ""
        desc_from = f"{d_fps:.3f}"
        desc_to = f"{m_fps:.3f}"
        description = f"{desc_from} -> {desc_to} FPS ({sign}{stretch_pct:.1f} %)"

    # Notation de fraction exacte pour atempo
    if speed_ratio == Fraction(24000, 25025):
        ratio_str = "24000/25025"
    elif speed_ratio == Fraction(25025, 24000):
        ratio_str = "25025/24000"
    elif speed_ratio == Fraction(24, 25):
        ratio_str = "24/25"
    elif speed_ratio == Fraction(25, 24):
        ratio_str = "25/24"
    else:
        ratio_str = f"{speed_ratio.numerator}/{speed_ratio.denominator}"

    return CadenceMismatch(
        cadence_type=cadence_type,
        source_fps=round(d_fps, 3),
        target_fps=round(m_fps, 3),
        speed_factor=speed_factor,
        confidence=1.0,
        detection_method="metadata",
        description=description,
        speed_ratio=ratio_str,
    )


def manual_cadence_choices() -> tuple[CadenceMismatch, ...]:
    """Conversions proposées au choix quand les vidéos ne disent rien de la cadence des pistes
    (piste d'un master PAL réunie à une piste cinéma dans le même fichier) : PAL → cinéma d'abord."""
    pairs = (("24000/1001", "25/1"), ("24/1", "25/1"), ("25/1", "24000/1001"), ("25/1", "24/1"))
    choices = (detect_cadence_from_metadata(master, donor) for master, donor in pairs)
    return tuple(choice for choice in choices if choice is not None)


def detect_cadence_from_acoustic_samples(
    samples: list[dict] | tuple[dict, ...],
    min_span_ms: float = 120_000.0,
    r2_threshold: float = 0.93,
    applied: CadenceMismatch | None = None,
) -> CadenceMismatch | None:
    """Détection B (fallback) : pente linéaire des décalages acoustiques → conversion PAL ou 1000/1001.

    Premier de `acoustic_cadence_candidates` : hypothèse à confirmer par une nouvelle mesure.
    """
    candidates = acoustic_cadence_candidates(samples, min_span_ms, r2_threshold, applied)
    return candidates[0] if candidates else None


def acoustic_cadence_candidates(
    samples: list[dict] | tuple[dict, ...],
    min_span_ms: float = 120_000.0,
    r2_threshold: float = 0.93,
    applied: CadenceMismatch | None = None,
) -> tuple[CadenceMismatch, ...]:
    """Conversions compatibles avec la dérive linéaire des décalages, de la plus proche à la plus lointaine.

    Mesures sur l'axe de la référence, cible lue à `t × vitesse` : la pente vaut `1 − vitesse`.
    `applied` : conversion déjà appliquée aux mesures ; la pente résiduelle `r` donne la vitesse
    totale `vitesse appliquée × (1 − r)`, rapportée aux conversions connues (jamais `applied` elle-même).
    """
    import numpy as np

    valid = [s for s in samples if s.get("confidence", 0) >= 0.25]
    if len(valid) < 3:
        return ()

    t = np.array([float(s["start_ms"]) for s in valid])
    y = np.array([float(s["shift_ms"]) for s in valid])

    span = float(np.max(t) - np.min(t))
    if span < min_span_ms:
        return ()

    slopes = []
    # Régression linéaire y = slope * t + intercept, retenue si les mesures s'alignent (R²).
    denom = np.sum((t - np.mean(t)) ** 2)
    if denom > 0:
        slope = float(np.sum((t - np.mean(t)) * (y - np.mean(y))) / denom)
        intercept = float(np.mean(y) - slope * np.mean(t))
        ss_res = float(np.sum((y - (slope * t + intercept)) ** 2))
        ss_tot = float(np.sum((y - np.mean(y)) ** 2))
        r2 = 1.0 - (ss_res / ss_tot) if ss_tot > 0 else 0.0
        if r2 >= r2_threshold:
            slopes.append((slope, r2))
    # Pente robuste à une coupe : médiane des pentes entre mesures voisines, toutes concordantes
    # sauf une (la coupe inclinerait la régression hors de la plage du rapport).
    order = np.argsort(t)
    ts, ys = t[order], y[order]
    gaps = np.diff(ts)
    if len(gaps) >= 3 and np.all(gaps > 0):
        neighbours = np.diff(ys) / gaps
        median = float(np.median(neighbours))
        agreeing = int(np.sum(np.abs(neighbours - median) <= 0.1 * abs(median)))
        if median != 0 and agreeing >= len(neighbours) - 1:
            slopes.append((median, agreeing / len(neighbours)))

    current = active_cadence(applied)
    applied_speed = current.speed_factor if current is not None else 1.0
    applied_ratio = _ratio_of(current) if current is not None else None
    found: dict[Fraction, tuple[float, float, CadenceMismatch]] = {}
    for slope, fit in slopes:
        total_slope = 1.0 - applied_speed * (1.0 - slope)
        for mismatch, low, high, min_drift_ms, min_samples in _acoustic_slope_candidates():
            expected = 1.0 - mismatch.speed_factor
            if not (low <= abs(total_slope) <= high and expected * total_slope > 0):
                continue
            # Dérive totale trop faible ou trop peu de mesures : une coupe ou une dérive d'horloge
            # s'y confondrait avec la conversion.
            if abs(slope) * span < min_drift_ms or len(valid) < min_samples:
                continue
            ratio = _ratio_of(mismatch)
            if applied_ratio is not None and ratio == applied_ratio:
                continue
            distance = abs(expected - total_slope)
            if ratio not in found or distance < found[ratio][0]:
                found[ratio] = (distance, fit, mismatch)
    ranked = sorted(found.values(), key=lambda item: item[0])
    return tuple(replace(mismatch, confidence=round(min(1.0, float(fit)), 3), detection_method="acoustic_slope")
                 for _distance, fit, mismatch in ranked)


def _ratio_of(mismatch: CadenceMismatch) -> Fraction:
    """Rapport exact d'une conversion (fraction publiée, sinon vitesse arrondie)."""
    try:
        return Fraction(mismatch.speed_ratio)
    except (ValueError, ZeroDivisionError):
        return Fraction(mismatch.speed_factor).limit_denominator(100_000)


# Familles reconnues par la pente acoustique : |pente totale| (ms/ms), dérive minimale observée (ms)
# et nombre minimal de mesures. 1000/1001 : rapport exact, plage étroite (±10 %).
_ACOUSTIC_SLOPE_FAMILIES = (
    ((("24000/1001", "25/1"), ("24/1", "25/1"), ("25/1", "24000/1001"), ("25/1", "24/1")),
     0.035, 0.050, 0.0, 3),
    ((("24000/1001", "24/1"), ("24/1", "24000/1001")), 0.0009, 0.0011, 500.0, 4),
)


def _acoustic_slope_candidates() -> tuple[tuple[CadenceMismatch, float, float, float, int], ...]:
    """Conversions candidates de la détection acoustique, avec les bornes de leur famille."""
    found = []
    for pairs, low, high, min_drift_ms, min_samples in _ACOUSTIC_SLOPE_FAMILIES:
        for master, donor in pairs:
            mismatch = detect_cadence_from_metadata(master, donor)
            if mismatch is not None:
                found.append((mismatch, low, high, min_drift_ms, min_samples))
    return tuple(found)


def build_cadence_audio_filter(
    mismatch: CadenceMismatch,
    method: CadenceAudioMethod | str = CadenceAudioMethod.AUTO,
    sample_rate: int | None = None,
) -> str:
    """Génère la chaîne de filtres FFmpeg adaptée selon la méthode choisie (atempo vs asetrate vs auto).

    ``asetrate`` réinterprète le débit des échantillons : il exige le débit réel de la piste
    (``sample_rate``, conservé en sortie). Inconnu : la piste est d'abord ramenée à 48 kHz,
    la vitesse reste exacte quel que soit son débit (44,1 kHz, 96 kHz…).
    """
    method_str = method.value if isinstance(method, CadenceAudioMethod) else str(method).lower()
    speed = mismatch.speed_factor

    if method_str == "asetrate":
        # Modification de cadence avec pitch shift proportionnel
        if sample_rate is None or sample_rate <= 0:
            return f"aresample=48000,asetrate={round(48000 * speed)},aresample=48000"
        target_rate = round(sample_rate * speed)
        return f"asetrate={target_rate},aresample={sample_rate}"

    # Par défaut : atempo (préservation de la hauteur tonale)
    # 1. Utiliser en priorité la fraction exacte calculée à la volée depuis les flux vidéo
    if mismatch.speed_ratio:
        return f"atempo={mismatch.speed_ratio}"

    # 2. Fractions standards de référence
    if mismatch.cadence_type == CadenceType.PAL_TO_FILM_23976:
        return "atempo=24000/25025"
    elif mismatch.cadence_type == CadenceType.PAL_TO_FILM_24:
        return "atempo=24/25"
    elif mismatch.cadence_type == CadenceType.FILM_23976_TO_PAL:
        return "atempo=25025/24000"
    elif mismatch.cadence_type == CadenceType.FILM_24_TO_PAL:
        return "atempo=25/24"

    return f"atempo={speed:.6f}"


def filter_time_stretch_exact(chain: str, input_rate: int | None = None) -> Fraction:
    """Allongement de durée effectivement produit par une chaîne de cadence (``aresample``, ``asetrate``,
    ``atempo``) : débit entier d'``asetrate`` compris (``round(48000 × vitesse)`` s'écarte du rapport théorique :
    6,5 ms à 2 h en 25 → 23,976 i/s). ``input_rate`` : débit à l'entrée de la chaîne s'il n'est pas fixé par un
    ``aresample`` initial."""
    rate = input_rate
    stretch = Fraction(1)
    for item in chain.split(","):
        name, _sep, value = item.strip().partition("=")
        if name == "aresample":
            rate = int(value)
        elif name == "asetrate":
            new_rate = int(value)
            if rate:
                stretch *= Fraction(rate, new_rate)
            rate = new_rate
        elif name == "atempo":
            stretch /= Fraction(value)
    return stretch


def filter_time_stretch(chain: str, input_rate: int | None = None) -> float:
    """:func:`filter_time_stretch_exact` en flottant."""
    return float(filter_time_stretch_exact(chain, input_rate))


def build_speed_pitch_audio_filter(
    speed: Fraction | float,
    pitch: float,
    sample_rate: int | None = None,
) -> str:
    """Vitesse et hauteur indépendantes (conversions de méthodes différentes composées).

    ``asetrate`` donne la hauteur (et autant de vitesse), ``atempo`` le reste de la vitesse,
    calculé d'après le débit arrondi : la durée reste exacte. Débit inconnu : piste ramenée à 48 kHz.
    """
    rate = sample_rate if sample_rate is not None and sample_rate > 0 else 48000
    chain = [] if rate == sample_rate else ["aresample=48000"]
    shifted = round(rate * pitch)
    if shifted != rate:
        chain += [f"asetrate={shifted}", f"aresample={rate}"]
    exact = speed if isinstance(speed, Fraction) else Fraction(speed).limit_denominator(10_000_000)
    tempo = exact * Fraction(rate, shifted)
    if tempo != 1:
        chain.append(f"atempo={tempo.numerator}/{tempo.denominator}")
    return ",".join(chain) or "anull"
