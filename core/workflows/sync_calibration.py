"""Contrat temporel commun : temps donneur (ms) -> temps référence (ms)."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from fractions import Fraction
import math
from typing import Any

from core.workflows.cadence import CadenceMismatch, CadenceType, active_cadence

# Décalage constant mesuré jusqu'auquel (inclus) l'interface n'applique pas la synchro :
# un réencodage audio pour quelques millisecondes n'apporte rien.
NEGLIGIBLE_SYNC_MS = 5
# Tolérance des bornes d'une section éditée (arrondis des instants saisis).
_EDIT_TOLERANCE_MS = 1e-6
# Jonction éditée : morceau joué plus court que cela, plus rien n'est joué entre deux jonctions.
_JUNCTION_TOLERANCE_MS = 0.01
# Composition : jonctions arrondies à la microseconde, recalculées à travers une cadence.
_COMPOSE_TOLERANCE_MS = 0.01


@dataclass(frozen=True)
class SyncSegment:
    start_ms: float
    shift_ms: float
    # Faux : partie de la cible retirée quel que soit le décalage (début de piste, `on_axis`) ; `shift_ms` = celui de la
    # reprise, pour que le départ affiché et réglé soit celui qu'on entend.
    played: bool = True

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"start_ms": self.start_ms, "shift_ms": self.shift_ms}
        if not self.played:
            data["played"] = False
        return data


@dataclass(frozen=True)
class PlayedRange:
    """Plage jouée d'un segment : bornes en sortie et sur la cible (ms)."""
    index: int
    output_start_ms: float
    output_stop_ms: float
    donor_start_ms: float
    donor_stop_ms: float


@dataclass(frozen=True)
class SyncJunction:
    """Discontinuité entre deux plages jouées : ``removed_ms`` de cible retirés à ``donor_ms``, puis ``silence_ms`` de
    blanc en sortie à partir de ``output_ms``. ``before`` absent : début de la piste. ``before`` = ``after`` :
    jonction à créer dans ce segment (:meth:`SyncCalibration.junction_at`)."""
    before: int | None
    after: int
    donor_ms: float
    removed_ms: float
    silence_ms: float
    output_ms: float


@dataclass(frozen=True)
class SyncCalibration:
    segments: tuple[SyncSegment, ...]
    confidence: float = 1.0
    samples: tuple[dict, ...] = ()
    cadence_mismatch: CadenceMismatch | None = None
    cadence_audio_method: str = "atempo"
    cadence_pitch_analysis: Any | None = None
    # Validée par les seules mesures ponctuelles (analyse continue ignorée) ; non sérialisé.
    quick_check: bool = False
    # Méthode demandée « auto » (tranchée par l'analyse de hauteur ou non) : les analyses
    # suivantes la redemandent, avec repli vers l'autre méthode.
    cadence_method_auto: bool = False
    # Hauteur ajoutée à celle de la méthode : conversions de méthodes différentes composées
    # (atempo puis asetrate), que la vitesse résultante ne décrit plus. 1 = méthode seule.
    cadence_pitch_factor: float = 1.0
    # Piste d'un TS : avance (ms) du départ de la piste mesurée sur celui de son fichier, origine de l'axe des
    # segments ; `on_axis` les transpose pour une autre piste de la source. None : axe propre de chaque piste.
    # Gardée par une mesure constante : composée avec une référence à coupes, elle en devient une à coupes.
    axis_lead_ms: float | None = None

    def __post_init__(self):
        if not self.segments or self.segments[0].start_ms != 0:
            raise ValueError("La calibration doit commencer à 0 ms.")
        previous = -1.0
        for segment in self.segments:
            if (not math.isfinite(segment.start_ms) or not math.isfinite(segment.shift_ms)
                    or segment.start_ms <= previous):
                raise ValueError("Segments invalides : temps finis et strictement croissants requis.")
            previous = segment.start_ms
        if not self.segments[-1].played:
            raise ValueError("Segments invalides : le dernier est toujours joué.")
        if not math.isfinite(self.confidence) or not 0 <= self.confidence <= 1:
            raise ValueError("Confiance invalide.")
        if not math.isfinite(self.cadence_pitch_factor) or self.cadence_pitch_factor <= 0:
            raise ValueError("Hauteur invalide.")
        if self.axis_lead_ms is not None and not math.isfinite(self.axis_lead_ms):
            raise ValueError("Axe de mesure invalide.")

    @classmethod
    def linear(cls, offset_ms: float):
        return cls((SyncSegment(0, float(offset_ms)),))

    @property
    def cadence_method_requested(self) -> str:
        """Méthode demandée : « auto » (choisie par analyse, avec repli) ou la méthode explicite."""
        method = self.cadence_audio_method or "auto"
        return "auto" if self.cadence_method_auto or method == "auto" else method

    @property
    def active_cadence(self) -> CadenceMismatch | None:
        """Conversion de cadence effective (None si absente ou de type « none »)."""
        return active_cadence(self.cadence_mismatch)

    @property
    def cadence_method_undecided(self) -> bool:
        """Conversion de cadence dont la méthode « auto » n'est pas encore tranchée par l'analyse de hauteur."""
        return self.active_cadence is not None and (self.cadence_audio_method or "auto") == "auto"

    @property
    def audio_pitch_factor(self) -> float:
        """Hauteur de la piste réécrite face à l'originale (asetrate : celle de la vitesse, atempo : inchangée)."""
        return _method_pitch(self.active_cadence, self.cadence_audio_method) * self.cadence_pitch_factor

    @property
    def converts_audio(self) -> bool:
        """Conversion de cadence ou de hauteur : la piste audio doit être réécrite."""
        return self.active_cadence is not None or self.cadence_pitch_factor != 1.0

    @property
    def changes_timeline(self) -> bool:
        """Coupures ou conversion de cadence : la chronologie change (sous-titres compris) ;
        une hauteur seule ne concerne que l'audio."""
        return len(self.segments) > 1 or self.active_cadence is not None

    def for_track(self, track_type: str) -> SyncCalibration:
        """Projette la synchro sur une piste ; hors audio, conserve les instants sans changer la hauteur."""
        if track_type.strip().lower() == "audio":
            return self
        if not self.changes_timeline:
            return replace(SyncCalibration.linear(self.segments[0].shift_ms), axis_lead_ms=self.axis_lead_ms)
        return replace(self, cadence_audio_method="atempo", cadence_pitch_factor=1.0,
                       cadence_pitch_analysis=None, cadence_method_auto=False)

    def to_dict(self):
        data = {
            "version": 1,
            "kind": "sync-calibration",
            "timebase": "donor-ms",
            "segments": [segment.to_dict() for segment in self.segments],
            "confidence": self.confidence,
            "samples": list(self.samples),
        }
        if self.cadence_mismatch is not None:
            data["cadence_mismatch"] = self.cadence_mismatch.to_dict()
        if self.cadence_audio_method:
            data["cadence_audio_method"] = self.cadence_audio_method
        if self.cadence_method_auto and self.cadence_mismatch is not None:
            # Sans conversion, le mode demandé n'a pas d'objet.
            data["cadence_method_auto"] = True
        if self.cadence_pitch_factor != 1.0:
            data["cadence_pitch_factor"] = self.cadence_pitch_factor
        if self.axis_lead_ms is not None:
            data["axis_lead_ms"] = self.axis_lead_ms
        if self.cadence_pitch_analysis is not None:
            if hasattr(self.cadence_pitch_analysis, "to_dict"):
                data["cadence_pitch_analysis"] = self.cadence_pitch_analysis.to_dict()
            elif isinstance(self.cadence_pitch_analysis, dict):
                data["cadence_pitch_analysis"] = self.cadence_pitch_analysis
        return data

    @classmethod
    def from_dict(cls, payload):
        if not isinstance(payload, dict) or "segments" not in payload:
            raise ValueError("Format de calibration non pris en charge.")
        if payload.get("version") not in (None, 1) or payload.get("kind") not in (None, "sync-calibration") or payload.get("timebase") not in (None, "donor-ms"):
            raise ValueError("Format de calibration non pris en charge.")
        try:
            cadence_payload = payload.get("cadence_mismatch")
            samples = payload.get("samples", ())
            if not isinstance(cadence_payload, (dict, type(None))) or not isinstance(samples, (list, tuple)):
                raise TypeError("cadence_mismatch : objet ; samples : liste")
            cadence_mismatch = CadenceMismatch.from_dict(cadence_payload) if cadence_payload else None
            cadence_method = str(payload.get("cadence_audio_method", "atempo"))
            pitch_payload = payload.get("cadence_pitch_analysis")
            pitch_analysis = None
            if pitch_payload:
                try:
                    from core.workflows.cadence_pitch import CadencePitchAnalysis
                    pitch_analysis = CadencePitchAnalysis.from_dict(pitch_payload)
                except ImportError:
                    pitch_analysis = pitch_payload
            return cls(
                tuple(SyncSegment(float(s["start_ms"]), float(s["shift_ms"]), s.get("played") is not False)
                      for s in payload["segments"]),
                float(payload.get("confidence", 1)),
                tuple(samples),
                cadence_mismatch=cadence_mismatch,
                cadence_audio_method=cadence_method,
                cadence_pitch_analysis=pitch_analysis,
                cadence_method_auto=payload.get("cadence_method_auto") is True,
                cadence_pitch_factor=float(payload.get("cadence_pitch_factor", 1.0)),
                axis_lead_ms=None if payload.get("axis_lead_ms") is None else float(payload["axis_lead_ms"]),
            )
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ValueError("Calibration invalide.") from exc

    def with_start_offset(self, offset_ms: float) -> SyncCalibration:
        """Départ fixé à `offset_ms`, toute la suite décalée d'autant (coupures et cadence conservées)."""
        return self._shifted_from(0, float(offset_ms) - self.segments[0].shift_ms)

    def translated(self, donor_ms: float, output_ms: float = 0.0) -> SyncCalibration:
        """Même calibration quand la chronologie de la cible avance de ``donor_ms`` et celle de la sortie de
        ``output_ms`` : ``o = d × r + s`` donne ``s' = s + output − donor × r``, débuts de segment + ``donor``
        (``donor_ms`` ≥ 0 : un début de segment ne passe jamais avant celui du premier)."""
        ratio = self._stretch_ratio()
        segments = tuple(replace(segment, start_ms=segment.start_ms + donor_ms if index else 0.0,
                                 shift_ms=segment.shift_ms + output_ms - donor_ms * ratio)
                         for index, segment in enumerate(self.segments))
        return replace(self, segments=segments)

    def on_axis(self, lead_ms: float | None) -> SyncCalibration:
        """Même synchro lue par une piste de la même source qui démarre ``lead_ms`` après son fichier : instants
        communs du fichier placés au même endroit que ceux de la piste mesurée. Décalage constant : gardé tel quel
        (chaque piste placée depuis son propre départ, comme FFmpeg) ; axe inconnu : celui de la piste est retenu."""
        if lead_ms is None or self.axis_lead_ms == lead_ms:
            return self
        if self.axis_lead_ms is None or not self.changes_timeline:
            return replace(self, axis_lead_ms=float(lead_ms))
        ratio, delta = self._stretch_ratio(), lead_ms - self.axis_lead_ms
        moved = [replace(segment, start_ms=segment.start_ms - delta, shift_ms=segment.shift_ms + delta * ratio)
                 for segment in self.segments]
        # Jonctions antérieures au départ de la piste : seul le segment en cours y compte encore.
        current = max(index for index, segment in enumerate(self.segments) if index == 0 or segment.start_ms <= delta)
        head = [replace(moved[current], start_ms=0.0)]
        if current:
            start, played = next((start, index) for start, _stop, index in self.output_ranges() if index >= current)
            resume = (start - moved[played].shift_ms) / ratio
            if resume > _EDIT_TOLERANCE_MS:
                # Départ dans une partie coupée : elle le reste jusqu'à la reprise, même si la piste est ensuite décalée.
                current = played
                head = [SyncSegment(0.0, moved[played].shift_ms, played=False),
                        SyncSegment(resume, moved[played].shift_ms)]
        return replace(self, segments=_merged([*head, *moved[current + 1:]]), axis_lead_ms=float(lead_ms))

    def keeps_axis(self, lead_ms: float | None) -> bool:
        """Faux si une jonction précède le départ d'une piste démarrée à ``lead_ms`` : :meth:`on_axis` n'en garde rien,
        une édition faite sur l'axe de cette piste ne peut plus être rendue à la source."""
        if lead_ms is None or self.axis_lead_ms is None:
            return True
        return all(segment.start_ms > lead_ms - self.axis_lead_ms for segment in self.segments[1:])

    @property
    def cuts_count(self) -> int:
        return max(0, len(self.segments) - 1)

    def _stretch_ratio(self) -> float:
        return self.cadence_mismatch.time_stretch_ratio if self.cadence_mismatch else 1.0

    @property
    def stretch_ratio(self) -> float:
        """Durée en sortie d'une milliseconde de cible (conversion de cadence)."""
        return self._stretch_ratio()

    def output_ranges(self) -> list[tuple[float, float, int]]:
        """Plages de sortie (ms) effectivement occupées par chaque segment : (début, fin, index).

        Même règle que `physical_sync.audio_filter` : rien avant 0 ; après un saut négatif, le
        début du segment suivant est retiré ; après un saut positif, l'intervalle reste en silence ;
        segment non joué : absent, sans rien recouvrir.
        """
        ratio = self._stretch_ratio()
        ranges: list[tuple[float, float, int]] = []
        previous_end = 0.0
        for index, segment in enumerate(self.segments):
            if not segment.played:
                continue
            start = segment.start_ms * ratio + segment.shift_ms
            stop = (self.segments[index + 1].start_ms * ratio + segment.shift_ms
                    if index + 1 < len(self.segments) else math.inf)
            effective = max(start, previous_end)
            if stop - effective > _EDIT_TOLERANCE_MS:  # reste d'arrondi d'un segment recouvert : pas une plage
                ranges.append((effective, stop, index))
            previous_end = max(previous_end, stop)
        return ranges

    def segment_index_at(self, output_ms: float) -> int:
        """Segment joué à `output_ms` ; dans un silence, celui qui le suit."""
        ranges = self.output_ranges()
        for start, stop, index in ranges:
            if start <= output_ms < stop:
                return index
        following = [(start, index) for start, _stop, index in ranges if start > output_ms]
        return min(following)[1] if following else (ranges[-1][2] if ranges else 0)

    def output_start_ms(self, index: int) -> float:
        """Instant de sortie où commence le segment `index` (jonction affichée)."""
        for start, _stop, segment_index in self.output_ranges():
            if segment_index == index:
                return start
        segment = self.segments[index]
        return segment.start_ms * self._stretch_ratio() + segment.shift_ms

    def output_time_ms(self, donor_ms: float) -> float:
        """Instant de sortie d'un instant de la cible (chapitres) ; dans une partie coupée, la reprise qui suit."""
        index = max(i for i, segment in enumerate(self.segments) if i == 0 or segment.start_ms <= donor_ms)
        segment = self.segments[index]
        placed = donor_ms * self._stretch_ratio() + segment.shift_ms
        ranges = self.output_ranges()
        own = next((start for start, _stop, i in ranges if i == index), None)
        if own is not None:
            # Début du segment retiré (saut négatif, avant 0) : son premier instant joué.
            return max(0.0, placed, own)
        # Segment entièrement coupé : la reprise après la coupe, au-delà d'un éventuel silence conservé.
        following = [start for start, _stop, i in ranges if i > index]
        return max(0.0, min(following)) if following else max(0.0, placed)

    def donor_time_ms(self, output_ms: float) -> float:
        """Instant de la piste cible placé à `output_ms` dans la sortie (borné à son segment)."""
        index = self.segment_index_at(output_ms)
        segment = self.segments[index]
        donor = (output_ms - segment.shift_ms) / self._stretch_ratio()
        upper = self.segments[index + 1].start_ms if index + 1 < len(self.segments) else math.inf
        return max(segment.start_ms, min(upper, donor))

    def with_segment_shift(self, index: int, shift_ms: float) -> SyncCalibration:
        """Décalage du segment ``index`` fixé à ``shift_ms`` ; l'écart est reporté sur les segments suivants
        (sauts relatifs conservés, comme le champ « Décalage » du Synchro Studio)."""
        if not 0 <= index < len(self.segments):
            raise ValueError(f"Segment {index} inexistant ({len(self.segments)} segment(s)).")
        if not math.isfinite(shift_ms):
            raise ValueError("Décalage invalide.")
        delta = float(shift_ms) - self.segments[index].shift_ms
        segments = tuple(segment if position < index else replace(segment, shift_ms=segment.shift_ms + delta)
                         for position, segment in enumerate(self.segments))
        return replace(self, segments=_removed_head(segments))

    def with_edit(self, output_start_ms: float, output_end_ms: float, *, silence: bool) -> SyncCalibration:
        """Ajoute une coupe (sortie de la section supprimée) ou un silence de la longueur de la section.

        La section est exprimée sur l'axe de sortie (référence). Les segments suivants sont
        décalés d'autant, comme lors d'un réglage du décalage : les sauts relatifs sont conservés.
        Une coupe commençant dans un silence en retire la partie couverte puis l'audio qui suit.
        """
        start_out, end_out = float(output_start_ms), float(output_end_ms)
        length = end_out - start_out
        if not math.isfinite(length) or length <= 0:
            raise ValueError("La fin de la section doit suivre son début.")
        delta = length if silence else -length
        ranges = self.output_ranges()
        current = next(((a, b, i) for a, b, i in ranges if a <= start_out < b), None)
        if current is None:
            # Silence (début de piste ou saut positif) : la plage suivante commence à `gap_end`.
            gap_end, range_end, index = min((r for r in ranges if r[0] > start_out), default=ranges[-1])
            if silence or end_out <= gap_end + _EDIT_TOLERANCE_MS:
                return self._shifted_from(index, delta)
            if end_out > range_end + _EDIT_TOLERANCE_MS:
                raise ValueError("La coupe chevauche une jonction existante.")
            return self._cut_content(index, self.segments[index].start_ms, start_out, end_out,
                                     resume_after=self._previous_end(ranges, index))
        _range_start, range_end, index = current
        segment = self.segments[index]
        donor = max(segment.start_ms, round((start_out - segment.shift_ms) / self._stretch_ratio(), 3))
        if silence:
            if donor <= segment.start_ms:
                return self._shifted_from(index, delta)
            return self._split_at(index, donor, delta)
        if end_out > range_end + _EDIT_TOLERANCE_MS:
            raise ValueError("La coupe chevauche une jonction existante.")
        resume_after = start_out if donor > segment.start_ms else self._previous_end(ranges, index)
        return self._cut_content(index, donor, start_out, end_out, resume_after=resume_after)

    @staticmethod
    def _previous_end(ranges: list[tuple[float, float, int]], index: int) -> float:
        """Fin de la sortie jouée avant le segment `index`."""
        return max((stop for _start, stop, i in ranges if i < index), default=0.0)

    def _shifted_from(self, index: int, delta: float) -> SyncCalibration:
        """Saut de la jonction `index` modifié (silence élargi ou réduit), suite décalée d'autant."""
        segments = [
            segment if i < index else replace(segment, shift_ms=segment.shift_ms + delta)
            for i, segment in enumerate(self.segments)
        ]
        return replace(self, segments=_merged(segments), quick_check=False)

    def _split_at(self, index: int, donor: float, delta: float) -> SyncCalibration:
        """Nouvelle jonction dans le segment `index` à l'instant cible `donor`, suite décalée de `delta`."""
        segments = [
            *self.segments[:index + 1],
            SyncSegment(donor, self.segments[index].shift_ms + delta),
            *(replace(s, shift_ms=s.shift_ms + delta) for s in self.segments[index + 1:]),
        ]
        return replace(self, segments=_merged(segments), quick_check=False)

    def _cut_content(self, index: int, donor: float, start_out: float, end_out: float, *,
                     resume_after: float) -> SyncCalibration:
        """Retire l'audio cible à partir de `donor` jusqu'à `end_out` et le reprend à `start_out`.

        Le morceau retiré devient un segment entièrement recouvert (sa sortie finit à `resume_after`,
        fin de ce qui le précède), comme `audio_filter` le traite déjà ; le silence éventuel
        entre `resume_after` et `start_out` est conservé.
        """
        ratio = self._stretch_ratio()
        segment = self.segments[index]
        removed = end_out - (donor * ratio + segment.shift_ms)
        resume = round(donor + removed / ratio, 3)
        length = end_out - start_out
        next_start = self.segments[index + 1].start_ms if index + 1 < len(self.segments) else math.inf
        # Coupe jusqu'à la jonction suivante : ce segment reprend lui-même la suite.
        resumed = [SyncSegment(resume, segment.shift_ms - length)] if resume < next_start - _EDIT_TOLERANCE_MS else []
        # Coupe qui prolonge un début déjà retiré : retirée comme lui.
        extends_head = index > 0 and donor <= segment.start_ms and not any(s.played for s in self.segments[:index])
        segments = [
            *self.segments[:index],
            *([segment] if donor > segment.start_ms else []),
            SyncSegment(donor, resume_after - donor * ratio - removed, played=not extends_head),
            *resumed,
            *(replace(s, shift_ms=s.shift_ms - length) for s in self.segments[index + 1:]),
        ]
        return replace(self, segments=_merged(segments), quick_check=False)

    def without_junction(self, index: int) -> SyncCalibration:
        """Retire la jonction `index` (≥ 1) ; les segments suivants perdent son saut ; un début retiré est rendu."""
        if not 1 <= index < len(self.segments):
            raise ValueError("Jonction inexistante.")
        jump = self.segments[index].shift_ms - self.segments[index - 1].shift_ms
        segments = [
            *self.segments[:index - 1],
            replace(self.segments[index - 1], played=self.segments[index].played),
            *(replace(segment, shift_ms=segment.shift_ms - jump) for segment in self.segments[index + 1:]),
        ]
        return replace(self, segments=_removed_head(segments), quick_check=False)

    def played_ranges(self) -> list[PlayedRange]:
        """Plages de :meth:`output_ranges` avec la partie de la cible que chacune joue."""
        ratio, result = self._stretch_ratio(), []
        for start, stop, index in self.output_ranges():
            segment = self.segments[index]
            # Début retiré (saut négatif, avant 0) : premier instant réellement joué.
            trimmed = start > segment.start_ms * ratio + segment.shift_ms
            donor_start = (start - segment.shift_ms) / ratio if trimmed else segment.start_ms
            donor_stop = self.segments[index + 1].start_ms if index + 1 < len(self.segments) else math.inf
            result.append(PlayedRange(index, start, stop, donor_start, donor_stop))
        return result

    def junctions(self) -> list[SyncJunction]:
        """Discontinuités effectives, début de la piste compris, quelle que soit leur origine (vue, rien n'est
        réécrit) : une jonction sans saut y figure avec deux durées nulles."""
        ranges = self.played_ranges()
        if not ranges:
            return []
        first = ranges[0]
        result = [SyncJunction(None, first.index, 0.0, first.donor_start_ms, first.output_start_ms, 0.0)]
        for before, after in zip(ranges, ranges[1:]):
            removed = after.donor_start_ms - before.donor_stop_ms
            result.append(SyncJunction(before.index, after.index, before.donor_stop_ms,
                                       removed if removed > _EDIT_TOLERANCE_MS else 0.0,
                                       after.output_start_ms - before.output_stop_ms, before.output_stop_ms))
        return result

    def junction_at(self, output_ms: float) -> SyncJunction:
        """Jonction vide à créer à un instant joué de la sortie (:meth:`with_junction` lui donne ses durées)."""
        # Du dernier au premier : à une jonction sans blanc, l'instant appartient à la reprise.
        for played in reversed(self.played_ranges()):
            if played.output_start_ms - _EDIT_TOLERANCE_MS <= output_ms < played.output_stop_ms:
                donor = (output_ms - self.segments[played.index].shift_ms) / self._stretch_ratio()
                return SyncJunction(played.index, played.index, max(played.donor_start_ms, donor), 0.0, 0.0, output_ms)
        raise ValueError("Aucun passage joué à cet instant.")

    def with_junction(self, junction: SyncJunction, *, donor_ms: float | None = None, removed_ms: float | None = None,
                      silence_ms: float | None = None) -> SyncCalibration:
        """Jonction éditée sur place (``donor_ms`` et ``removed_ms`` sur la cible, ``silence_ms`` en sortie).

        Segments précédents inchangés, suivants décalés de la même valeur. Durées nulles : elle disparaît ; quand plus
        rien n'est joué jusqu'à sa voisine, les deux se réunissent (même sortie). Début de la piste : seul son blanc se
        règle, en déplaçant toute la piste (un début rogné par zéro revient, un début retiré jamais). Une coupe menée
        jusqu'au départ de la piste emporte aussi ce qui le précède (réplique à l'instant négatif).
        """
        donor = junction.donor_ms if donor_ms is None else float(donor_ms)
        removed = junction.removed_ms if removed_ms is None else float(removed_ms)
        silence = junction.silence_ms if silence_ms is None else float(silence_ms)
        if not all(math.isfinite(value) for value in (donor, removed, silence)) or removed < 0 or silence < 0:
            raise ValueError("Jonction invalide : instants finis et durées positives requis.")
        if (donor, removed, silence) == (junction.donor_ms, junction.removed_ms, junction.silence_ms):
            return self
        if junction.before is None:
            if (donor, removed) != (junction.donor_ms, junction.removed_ms):
                raise ValueError("Seul le blanc du début de la piste se règle.")
            delta = silence - junction.silence_ms
            return replace(self, segments=tuple(replace(s, shift_ms=s.shift_ms + delta) for s in self.segments),
                           quick_check=False)
        ranges = {played.index: played for played in self.played_ranges()}
        before, after = ranges[junction.before], ranges[junction.after]
        if (donor < before.donor_start_ms - _JUNCTION_TOLERANCE_MS
                or donor + removed > after.donor_stop_ms + _JUNCTION_TOLERANCE_MS):
            raise ValueError("Une jonction ne franchit pas sa voisine.")
        existing = self.junctions()
        first: int | None = junction.before
        last = junction.after
        if donor + removed >= after.donor_stop_ms - _JUNCTION_TOLERANCE_MS:
            following = next(other for other in existing if other.before == last)
            removed = following.donor_ms + following.removed_ms - donor
            silence += following.silence_ms
            last = following.after
        if donor <= before.donor_start_ms + _JUNCTION_TOLERANCE_MS:
            previous = next(other for other in existing if other.after == junction.before)
            resume = donor + removed
            if previous.before is not None:
                first, donor = previous.before, previous.donor_ms
                removed, silence = resume - donor, silence + previous.silence_ms
            elif before.donor_start_ms > self.segments[before.index].start_ms + _EDIT_TOLERANCE_MS:
                # Début rogné par zéro : gardé jusqu'à cet instant exact, il revient si la piste est retardée.
                donor = before.donor_start_ms
                removed = resume - donor
            elif before.index and self.segments[before.index - 1].played:
                # Segments précédents masqués par zéro : gardés, ils reviennent si la piste est retardée.
                first, donor = before.index - 1, self.segments[before.index].start_ms
                removed = resume - donor
                silence += before.output_start_ms - donor * self._stretch_ratio() - self.segments[first].shift_ms
            else:
                first, donor, removed, silence = None, 0.0, resume, silence + previous.silence_ms
        return self._spliced(first, last, donor, removed, silence)

    def _spliced(self, first: int | None, last: int, donor: float, removed: float, silence: float) -> SyncCalibration:
        """Segments réécrits entre `first` et `last` : `removed` ms de cible retirés à `donor`, puis `silence`."""
        ratio, tail = self._stretch_ratio(), self.segments[last]
        donor = self._instant(donor)
        resume = self._instant(donor + removed) if removed > _JUNCTION_TOLERANCE_MS else donor
        shift = (self.segments[first].shift_ms if first is not None else 0.0) + silence - (resume - donor) * ratio
        kept = self.segments[:first + 1] if first is not None else ()
        start, middle = donor, []
        if first is None:
            start = resume
            if resume > donor:
                middle = [SyncSegment(0.0, shift, played=False)]
        elif resume > donor and silence > 0:
            # Coupe suivie d'un blanc : la partie retirée devient un segment recouvert par ce qui la précède.
            start = resume
            middle = [SyncSegment(donor, shift - silence)]
        delta = shift - tail.shift_ms
        resumed = [replace(tail, start_ms=start, shift_ms=shift)]
        if first is not None and resume == donor and silence == 0:
            resumed = []
        segments = [*kept, *middle, *resumed,
                    *(replace(s, shift_ms=s.shift_ms + delta) for s in self.segments[last + 1:])]
        return replace(self, segments=tuple(segments), quick_check=False)

    def _instant(self, donor: float) -> float:
        """Début de segment existant ou microseconde ronde à l'arrondi de calcul près, sinon instant exact (début d'une
        réplique : aucun éclat d'un côté ni de l'autre) ; marge sous celle d'une plage jouée."""
        candidates = (*(segment.start_ms for segment in self.segments), round(donor, 3))
        return next((value for value in candidates if abs(value - donor) <= _EDIT_TOLERANCE_MS / 10), donor)

    @staticmethod
    def format_timestamp(ms: float) -> str:
        total_sec = max(0.0, float(ms) / 1000.0)
        h = int(total_sec // 3600)
        m = int((total_sec % 3600) // 60)
        s = total_sec % 60
        return f"{h:02d}:{m:02d}:{s:06.3f}"

    def summary_lines(self) -> list[str]:
        lines: list[str] = []
        if (cadence := self.active_cadence) is not None:
            pitch_desc = ""
            if self.cadence_pitch_analysis is not None:
                details = getattr(self.cadence_pitch_analysis, "details", None)
                if isinstance(self.cadence_pitch_analysis, dict):
                    details = self.cadence_pitch_analysis.get("details")
                if details:
                    pitch_desc = f" — {details}"
            lines.append(f"Cadence : {cadence.description} ({self.cadence_audio_method}){pitch_desc}")
        if self.cadence_pitch_factor != 1.0:
            cents = 1200 * math.log2(self.audio_pitch_factor)
            lines.append(f"Hauteur : {cents:+.0f} cents (conversions de cadence composées)")
        prev_shift = 0.0
        for i, segment in enumerate(self.segments):
            ts = self.format_timestamp(segment.start_ms)
            if not segment.played:
                lines.append(f"Segment {i + 1} : retiré, reprise à "
                             f"{self.format_timestamp(self.segments[i + 1].start_ms)}")
            elif i == 0:
                lines.append(f"Segment 1 : départ à {ts} -> décalage {segment.shift_ms:+.1f} ms")
            else:
                delta = segment.shift_ms - prev_shift
                lines.append(
                    f"Segment {i + 1} : coupure à {ts} -> décalage {segment.shift_ms:+.1f} ms (saut de {delta:+.1f} ms)"
                )
            prev_shift = segment.shift_ms
        return lines

    def intervals(self, start_ms: float, end_ms: float):
        """Découpe aux jonctions et retire les parties écrasées par un saut négatif."""
        for a, b, _source in self.source_intervals(start_ms, end_ms):
            yield a, b

    def source_intervals(self, start_ms: float, end_ms: float):
        """Comme `intervals`, avec le temps source (ms) où commence chaque morceau de sortie (morceau
        suivant une coupe, ou début rogné à zéro : une partie de l'événement est déjà écoulée)."""
        ratio = self.cadence_mismatch.time_stretch_ratio if self.cadence_mismatch else 1.0
        scaled_start = start_ms * ratio
        scaled_end = end_ms * ratio
        previous_end = 0.0
        for index, segment in enumerate(self.segments):
            if not segment.played:
                continue
            # Premier segment ouvert vers le passé : une réplique antérieure au départ de sa source (instant négatif
            # d'une extraction ASS) est placée par son décalage, rognée à zéro seulement en sortie.
            seg_start = segment.start_ms * ratio if index else -math.inf
            seg_stop = (self.segments[index + 1].start_ms * ratio) if index + 1 < len(self.segments) else math.inf
            effective_start = max(seg_start, previous_end - segment.shift_ms)
            left, right = max(scaled_start, effective_start), min(scaled_end, seg_stop)
            if right > left:
                a, b = max(0, left + segment.shift_ms), max(0, right + segment.shift_ms)
                if b - a > _EDIT_TOLERANCE_MS:
                    yield a, b, (a - segment.shift_ms) / ratio
            previous_end = max(previous_end, seg_stop + segment.shift_ms)


def _removed_head(segments: Sequence[SyncSegment]) -> tuple[SyncSegment, ...]:
    """Début retiré en un seul segment, au décalage de la reprise : le départ affiché et réglé est celui qu'on entend."""
    first = next(index for index, segment in enumerate(segments) if segment.played)
    if not first:
        return tuple(segments)
    return (replace(segments[0], shift_ms=segments[first].shift_ms), *segments[first:])


def _merged(segments: Sequence[SyncSegment]) -> tuple[SyncSegment, ...]:
    """Jonctions sans saut retirées : deux segments consécutifs de même décalage n'en font qu'un."""
    result: list[SyncSegment] = []
    for segment in _removed_head(segments):
        if (result and segment.played == result[-1].played
                and abs(segment.shift_ms - result[-1].shift_ms) < 1e-9):
            continue
        result.append(segment)
    return tuple(result)


def _method_pitch(cadence: CadenceMismatch | None, method: str) -> float:
    """Hauteur produite par la conversion seule : asetrate la change avec la vitesse, atempo
    (et « auto » non tranchée, appliquée en atempo) la conserve."""
    return cadence.speed_factor if cadence is not None and method == "asetrate" else 1.0


def cadence_method_pitch(cadence: CadenceMismatch | None, method: str) -> float:
    """Hauteur produite par la seule conversion `cadence` selon la méthode (asetrate : celle de la
    vitesse ; atempo et « auto » non tranchée : inchangée)."""
    return _method_pitch(cadence, method)


def _combined_cadence(inner: SyncCalibration, outer: SyncCalibration):
    """(conversion, méthode audio, analyse, mode « auto », hauteur ajoutée) de `inner` puis `outer`.

    Vitesse et hauteur composées séparément : des conversions réciproques s'annulent, mais la
    hauteur modifiée par une seule d'entre elles (atempo puis asetrate) est conservée.
    """
    first, second = inner.active_cadence, outer.active_cadence
    pitch = inner.audio_pitch_factor * outer.audio_pitch_factor
    cadence: CadenceMismatch | None
    if second is None:
        cadence, method, analysis, method_auto = (
            first, inner.cadence_audio_method, inner.cadence_pitch_analysis if first else None,
            inner.cadence_method_auto,
        )
    elif first is None:
        cadence, method, analysis, method_auto = (
            second, outer.cadence_audio_method, outer.cadence_pitch_analysis, outer.cadence_method_auto,
        )
    else:
        method, analysis, method_auto = inner.cadence_audio_method, None, inner.cadence_method_auto
        speed = first.speed_factor * second.speed_factor
        cadence = None
        if abs(speed - 1.0) >= 1e-9:
            ratio = ""
            if first.speed_ratio and second.speed_ratio:
                try:
                    ratio = str(Fraction(first.speed_ratio) * Fraction(second.speed_ratio))
                except (ValueError, ZeroDivisionError):
                    ratio = ""
            cadence = CadenceMismatch(
                cadence_type=CadenceType.CUSTOM,
                source_fps=first.source_fps,
                target_fps=second.target_fps,
                speed_factor=speed,
                confidence=min(first.confidence, second.confidence),
                detection_method="composition",
                speed_ratio=ratio,
            )
    residual = pitch / _method_pitch(cadence, method)
    return cadence, method, analysis, method_auto, 1.0 if abs(residual - 1.0) < 1e-9 else residual


def relative_cadence(position: SyncCalibration, reference: SyncCalibration) -> CadenceMismatch | None:
    """Conversion entre la cible et l'audio d'origine de la référence d'après leurs positions de sortie : celle que
    `compose_calibrations` a multipliée par la conversion de la référence (``None`` : aucune, même rapport)."""
    converted = reference.active_cadence
    if converted is None:
        return position.active_cadence
    return _combined_cadence(position, SyncCalibration((SyncSegment(0, 0),), cadence_mismatch=converted.inverse()))[0]


def _increasing(segments: list[SyncSegment]) -> tuple[SyncSegment, ...]:
    """Débuts arrondis à la microseconde, strictement croissants ; décalages égaux fusionnés."""
    result: list[SyncSegment] = []
    for segment in segments:
        start = round(segment.start_ms, 3)
        if result and start <= result[-1].start_ms:
            result[-1] = replace(segment, start_ms=result[-1].start_ms)
            continue
        result.append(replace(segment, start_ms=start))
    return _merged(result)


def compose_calibrations(inner: SyncCalibration, outer: SyncCalibration) -> SyncCalibration:
    """Synchro de la cible sur la sortie : `inner` (cible → audio d'origine de la référence),
    puis `outer` (référence → sortie).

    Chaque jonction de la référence tombant dans un segment de la cible y crée une jonction ;
    les conversions de cadence se multiplient (réciproques : annulées), la hauteur à part.

    Après un saut négatif de la cible (contenu absent de la référence), le morceau suit le
    segment de la référence où la lecture reprend : un silence ajouté à cet endroit de la
    référence reçoit ce contenu au lieu de le perdre. Composer avec `invert_calibration(outer)`
    puis `outer` redonne ainsi la synchro de départ.
    """
    inner_ratio, outer_ratio = inner._stretch_ratio(), outer._stretch_ratio()
    cadence, method, analysis, method_auto, pitch = _combined_cadence(inner, outer)
    outer_starts = [segment.start_ms for segment in outer.segments]
    played = {index for _start, _stop, index in outer.output_ranges()}
    pieces: list[SyncSegment] = []
    # Position la plus avancée déjà lue dans la référence (même règle que `output_ranges`).
    reached = -math.inf
    for index, segment in enumerate(inner.segments):
        stop = inner.segments[index + 1].start_ms if index + 1 < len(inner.segments) else math.inf
        reference_start = segment.start_ms * inner_ratio + segment.shift_ms
        reference_stop = stop * inner_ratio + segment.shift_ms
        resume = max(reference_start, reached)
        if segment.played:
            reached = max(reached, reference_stop)
        current = max(i for i, start in enumerate(outer_starts)
                      if i == 0 or start <= resume + _COMPOSE_TOLERANCE_MS)
        if resume > reference_start:
            # Contenu en surplus repris : jamais sur un segment de la référence entièrement coupé, mais retiré avec un
            # début retiré.
            while current not in played and outer.segments[current].played and current + 1 < len(outer.segments):
                current += 1
        start_ms, played_here = segment.start_ms, segment.played and outer.segments[current].played
        if played_here and resume > reference_start and pieces and not any(piece.played for piece in pieces):
            # Surplus d'une coupe à la reprise même de la référence : rien de joué avant lui ne le recouvre.
            pieces.append(SyncSegment(start_ms, 0.0, played=False))
            if reference_stop <= resume:
                continue
            start_ms += (resume - reference_start) / inner_ratio
        pieces.append(SyncSegment(start_ms, segment.shift_ms * outer_ratio + outer.segments[current].shift_ms,
                                  played_here))
        for following in range(current + 1, len(outer.segments)):
            if outer_starts[following] >= reference_stop - _COMPOSE_TOLERANCE_MS:
                break
            pieces.append(SyncSegment((outer_starts[following] - segment.shift_ms) / inner_ratio,
                                      segment.shift_ms * outer_ratio + outer.segments[following].shift_ms,
                                      segment.played and outer.segments[following].played))
    # Mesures ponctuelles relatives à la référence : valables telles quelles seulement si elle n'est pas déplacée.
    unchanged = outer.active_cadence is None and outer.segments == (SyncSegment(0, 0.0),)
    return SyncCalibration(
        _increasing(pieces),
        min(inner.confidence, outer.confidence),
        inner.samples if unchanged else (),
        cadence_mismatch=cadence,
        cadence_audio_method=method,
        cadence_pitch_analysis=analysis,
        cadence_method_auto=method_auto,
        cadence_pitch_factor=pitch,
        axis_lead_ms=inner.axis_lead_ms,
    )


def invert_calibration(calibration: SyncCalibration) -> SyncCalibration:
    """Réciproque (sortie → piste) : chaque plage jouée revient à son segment ; une partie coupée
    n'a pas d'antécédent et un silence ajouté revient à la plage qui le suit (saut négatif,
    rendu à son silence par `compose_calibrations`)."""
    ranges = calibration.output_ranges()
    if not ranges:
        raise ValueError("Calibration sans plage jouée.")
    ratio = calibration._stretch_ratio()
    pieces = [
        SyncSegment(0.0 if position == 0 else ranges[position - 1][1], -calibration.segments[index].shift_ms / ratio)
        for position, (_start, _stop, index) in enumerate(ranges)
    ]
    mismatch = calibration.active_cadence
    return SyncCalibration(
        _increasing(pieces),
        calibration.confidence,
        cadence_mismatch=mismatch.inverse() if mismatch is not None else None,
        cadence_audio_method=calibration.cadence_audio_method,
        cadence_method_auto=calibration.cadence_method_auto,
        cadence_pitch_factor=1.0 / calibration.cadence_pitch_factor,
    )


def format_calibration_summary(calibration_or_dict: SyncCalibration | dict | None) -> list[str]:
    if calibration_or_dict is None:
        return []
    if isinstance(calibration_or_dict, SyncCalibration):
        return calibration_or_dict.summary_lines()
    if isinstance(calibration_or_dict, dict):
        try:
            return SyncCalibration.from_dict(calibration_or_dict).summary_lines()
        except Exception:
            return []
    return []



def projected_calibration(calibration_or_dict: SyncCalibration | dict | None,
                          track_type: str = "audio") -> SyncCalibration | None:
    """Lit puis projette une calibration, y compris lorsqu'elle se réduit à un décalage."""
    calibration = calibration_or_dict
    if isinstance(calibration, dict):
        try:
            calibration = SyncCalibration.from_dict(calibration)
        except ValueError:
            return None
    if not isinstance(calibration, SyncCalibration):
        return None
    return calibration.for_track(track_type)


def effective_calibration(calibration_or_dict: SyncCalibration | dict | None,
                          track_type: str = "audio") -> SyncCalibration | None:
    """Calibration projetée nécessitant des coupures ou une conversion de vitesse/hauteur."""
    calibration = projected_calibration(calibration_or_dict, track_type)
    if calibration is None:
        return None
    return calibration if calibration.changes_timeline or calibration.converts_audio else None


def resolve_track_sync(calibration_or_dict: SyncCalibration | dict | None, offset_ms: int,
                       track_type: str) -> tuple[int, SyncCalibration | None]:
    """Sépare le décalage constant de la transformation complexe, sans perdre la translation du payload.

    Une calibration propre à la piste (sinon celle de sa source) décrit déjà sa position complète :
    son décalage remplace le champ historique, sans lui être ajouté.
    """
    calibration = projected_calibration(calibration_or_dict, track_type)
    if calibration is None:
        return offset_ms, None
    if calibration.changes_timeline or calibration.converts_audio:
        return offset_ms, calibration
    return round(calibration.segments[0].shift_ms), None
