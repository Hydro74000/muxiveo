"""Rendu d'une fenêtre de la sortie audio recalée, sans décoder ce qui la précède.

Le son rendu est celui de la préparation physique (:func:`core.workflows.physical_sync.preparation_commands` : origine
du conteneur retirée, chronologie de lecture, :func:`core.workflows.physical_sync.audio_filter`) entre deux instants de
la sortie. Le plan est calculé en échantillons, avec les arrondis de FFmpeg (durées à la microseconde, silences
d'``adelay`` en simple précision) : jonctions, silences et fondus tombent sur les mêmes échantillons que le rendu
complet, quel que soit le nombre de segments qui précèdent.

Chaque groupe de morceaux voisins est lu par une recherche en entrée à une seconde entière de l'axe source, suivie d'une
marge. La conversion de cadence ``asetrate`` démarre sur un échantillon où la phase du rééchantillonneur est celle du
rendu complet (rapport des débits entiers) : même son, à l'échantillon.

Limites : ``atempo`` choisit la place de chaque fragment d'après le précédent, donc d'après son point de départ. Démarré
sur la même grille de fragments que le rendu complet, il le rejoint parfois exactement, sinon à quelques millisecondes
près (son de film, fenêtres de 0,5 s : médiane 0,2 ms, p90 3 ms, p99 8 ms ; le rendu complet s'écarte lui-même de sa
position nominale de 4 ms en médiane, 14 ms au p99). Horodatages d'un Matroska arrondis à la milliseconde : trames dont
la durée n'est pas entière lues à 0,5 ms près, 1 ms avec un pré-roll (Opus, AAC). Trou d'horodatage de moins de 100 ms
dans la piste avant la fenêtre : ``aresample`` ne le comble pas dans le rendu complet, dont la suite avance d'autant ;
la fenêtre, placée d'après les horodatages, n'en sait rien sans lire tout ce qui précède (écart borné à 100 ms de la
source, avant conversion de cadence ; aucun trou relevé dans dix pistes de films réels). Un trou plus long est comblé des deux côtés.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from core.bluray import ffmpeg_input_args
from core.workflows.cadence import filter_time_stretch_exact
from core.workflows.common.audio_timestamps import input_timestamp_offset_args
from core.workflows.physical_sync import SYNC_AUDIO_ORIGIN_FILTER, cadence_chain, played_pieces
from core.workflows.sync_calibration import SyncCalibration

#: Marge (s) lue avant le premier échantillon utile : convergence du rééchantillonneur et de la conversion de cadence.
PREROLL_S = 3
#: Recherche (s) avant l'origine de l'extrait : décodeur amorcé (recouvrement des trames), et origine toujours à
#: l'intérieur du son décodé (``aresample`` ignore un départ tardif de moins d'une milliseconde).
_DECODER_PREROLL_S = 1
#: Morceaux séparés de moins que cette durée (s) dans la source : lus par la même entrée.
_SAME_INPUT_GAP_S = 20


@dataclass(frozen=True)
class WindowTrack:
    """Piste audio lue : ``origin_s`` = origine que la préparation physique retire (``common_timestamp_origin``)."""

    path: Path
    stream_index: int
    sample_rate: int
    origin_s: float = 0.0


@dataclass(frozen=True)
class SamplePiece:
    """Segment joué, en échantillons : début en sortie, début dans la piste convertie, longueur (``None`` : jusqu'à la
    fin de la piste), fondus (longueur commune, début du fondu de sortie depuis le début du segment)."""

    output: int
    source: int
    length: int | None
    fade: int = 0
    fade_in: bool = False
    fade_out: int | None = None


@dataclass(frozen=True)
class _Cut:
    """Part d'un segment visible dans la fenêtre : segment, premier et dernier échantillon (depuis son début)."""

    piece: SamplePiece
    start: int
    stop: int

    @property
    def read_from(self) -> int:
        """Premier échantillon à lire : début du fondu si la fenêtre commence dedans (``afade`` compte depuis là)."""
        if self.piece.fade_in and self.start < self.piece.fade:
            return 0
        return self.start if self.piece.fade_out is None else min(self.start, self.piece.fade_out)


def _samples(seconds: float, rate: int) -> int:
    """Durée d'une option FFmpeg (écrite à 6 décimales) en échantillons : microsecondes, puis arrondi au plus proche."""
    micros = round(float(f"{seconds:.6f}") * 1_000_000)
    return (micros * rate * 2 + 1_000_000) // 2_000_000


def _delay_samples(milliseconds: float, rate: int) -> int:
    """Silence d'``adelay`` en échantillons : calculé par FFmpeg en simple précision, tronqué."""
    return int(np.float32(np.float32(float(f"{milliseconds:.6f}")) * np.float32(rate)) / np.float32(1000))


def sample_plan(calibration: SyncCalibration, crossfade_ms: float, sample_rate: int) -> list[SamplePiece]:
    """Segments joués par le rendu complet (:func:`audio_filter`), à l'échantillon."""
    pieces: list[SamplePiece] = []
    position = 0
    for played in played_pieces(calibration, crossfade_ms):
        position += _delay_samples(played.gap_ms, sample_rate) if played.gap_ms else 0
        start = _samples(played.start_ms / 1000, sample_rate)
        length = None if played.stop_ms is None else max(0, _samples(played.stop_ms / 1000, sample_rate) - start)
        pieces.append(SamplePiece(
            position, start, length, _samples(played.fade_s, sample_rate), bool(played.fade_in and played.fade_s),
            _samples(played.fade_out_s, sample_rate) if played.fade_out_s is not None else None))
        if length is None:
            break
        position += length
    return pieces


def _cuts(pieces: list[SamplePiece], first: int, count: int) -> list[_Cut]:
    """Parts des segments visibles dans ``[first, first + count)`` (échantillons de sortie)."""
    found = []
    for piece in pieces:
        start = max(0, first - piece.output)
        stop = first + count - piece.output
        if piece.length is not None:
            stop = min(stop, piece.length)
        if stop > start:
            found.append(_Cut(piece, start, stop))
    return found


@dataclass(frozen=True)
class _Cadence:
    """Conversion de cadence en deux étages : rééchantillonnage (``asetrate``, retour au débit d'origine), puis
    ``atempo``."""

    resample: str = ""
    tempo: str = ""

    @classmethod
    def split(cls, chain: str | None) -> _Cadence:
        items = (chain or "").split(",")
        cut = next((index for index, item in enumerate(items) if item.startswith("atempo=")), len(items))
        return cls(",".join(items[:cut]), ",".join(items[cut:]))

    def phase_step(self, rate: int) -> int:
        """Pas (échantillons d'entrée) auquel le rééchantillonneur retrouve la même phase."""
        values = [int(item.partition("=")[2]) for item in self.resample.split(",") if item.startswith("asetrate=")]
        return math.lcm(1, *(value // math.gcd(value, rate) for value in values))


def _tempo_grid(rate: int) -> int:
    """Pas (échantillons de sortie) des fragments d'``atempo`` : demi-fenêtre, puissance de deux ≥ débit / 24."""
    window = rate // 24
    return max(1, (1 << (window - 1).bit_length()) // 2)


def window_audio_command(ffmpeg: str, track: WindowTrack, calibration: SyncCalibration, start_ms: float,
                         duration_ms: float, *, crossfade_ms: float, output_args: list[str]) -> list[str]:
    """Commande qui rend ``duration_ms`` de la sortie recalée à partir de ``start_ms`` (silence hors de la piste,
    avant le départ de la sortie compris)."""
    rate = int(track.sample_rate)
    if rate <= 0:
        raise ValueError("Débit d'échantillonnage inconnu.")
    first, count = round(start_ms * rate / 1000), max(1, round(duration_ms * rate / 1000))
    command = [str(ffmpeg), "-y", "-nostdin", "-v", "error"]
    cuts = _cuts(sample_plan(calibration, crossfade_ms, rate), first, count)
    if not cuts:
        graph = f"anullsrc=r={rate}:cl=stereo,atrim=end_sample={count}[out]"
        return [*command, "-filter_complex", graph, "-map", "[out]", *output_args]

    cadence = _Cadence.split(cadence_chain(calibration, rate))
    stretch = filter_time_stretch_exact(cadence.resample, rate)
    step, grid = cadence.phase_step(rate), _tempo_grid(rate)
    groups: list[list[_Cut]] = []
    for cut in cuts:
        begin = cut.piece.source + cut.read_from
        if groups and begin - (groups[-1][-1].piece.source + groups[-1][-1].stop) <= _SAME_INPUT_GAP_S * rate:
            groups[-1].append(cut)
        else:
            groups.append([cut])

    command.append("-copyts")
    parts: list[str] = []
    labels: list[str] = []
    cursor = first
    for number, group in enumerate(groups):
        wanted = group[0].piece.source + group[0].read_from  # premier échantillon utile de la piste convertie
        margin, converted = PREROLL_S * rate, 0
        if cadence.tempo:
            converted = max(0, (wanted - margin) // grid * grid)
            wanted = round(converted / filter_time_stretch_exact(cadence.tempo))  # à l'entrée d'atempo
            margin = margin if cadence.resample else 0
        chain_start = max(0, (math.floor(wanted / stretch) - margin) // step * step)  # premier échantillon source lu
        base_s = chain_start // rate  # origine de l'extrait (s entière de l'axe source)
        if base_s:
            # Horodatages absolus du fichier : instant cherché = axe source + origine retirée.
            command += ["-noaccurate_seek", "-seek_timestamp", "1", "-ss",
                        f"{base_s - _DECODER_PREROLL_S + track.origin_s:.6f}"]
        command += [*input_timestamp_offset_args(-(track.origin_s + base_s)), *ffmpeg_input_args(track.path)]
        head = [*(["atrim=start_pts=0"] if base_s else []), SYNC_AUDIO_ORIGIN_FILTER]
        if chain_start > base_s * rate:
            head += [f"atrim=start_sample={chain_start - base_s * rate}", "asetpts=PTS-STARTPTS"]
        if cadence.resample:
            head.append(cadence.resample)
        resampled = round(chain_start * stretch)  # même échantillon après rééchantillonnage
        if cadence.tempo:
            if wanted > resampled:
                head += [f"atrim=start_sample={wanted - resampled}", "asetpts=PTS-STARTPTS"]
            head.append(cadence.tempo)
        else:
            converted = resampled  # échantillon de la piste convertie rendu en premier
        inputs = [f"g{number}p{index}" for index in range(len(group))]
        split = f",asplit={len(group)}" if len(group) > 1 else ""
        parts.append(f"[{number}:{track.stream_index}]" + ",".join(head) + split + "".join(f"[{name}]" for name in inputs))
        for name, cut in zip(inputs, group):
            piece, length, skipped = cut.piece, cut.stop - cut.start, cut.start - cut.read_from
            base = piece.source + cut.read_from - converted
            filters = [f"atrim=start_sample={base}:end_sample={base + skipped + length}", "asetpts=PTS-STARTPTS"]
            if piece.fade_in and cut.start < piece.fade:
                filters.append(f"afade=t=in:ss=0:ns={piece.fade}")
            if piece.fade_out is not None and cut.stop > piece.fade_out:
                filters.append(f"afade=t=out:ss={piece.fade_out - cut.read_from}:ns={piece.fade}")
            if skipped:
                filters += [f"atrim=start_sample={skipped}", "asetpts=PTS-STARTPTS"]
            silence = piece.output + cut.start - cursor
            if silence:
                filters.append(f"adelay={silence}S:all=1")
            cursor = piece.output + cut.stop
            parts.append(f"[{name}]" + ",".join(filters) + f"[w{len(labels)}]")
            labels.append(f"[w{len(labels)}]")
    # Piste finie avant la fenêtre ou dedans : complétée de silence.
    parts.append("".join(labels) + f"concat=n={len(labels)}:v=0:a=1,asetpts=N/SR/TB,apad=whole_len={count},"
                 f"atrim=end_sample={count}[out]")
    return [*command, "-filter_complex", ";".join(parts), "-map", "[out]", *output_args]
