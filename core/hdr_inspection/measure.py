"""Mesure de l'image (niveau 3) : statistiques de chaque image calculées par le plugin mvo-fel.

Couche « base » : la BL lue comme un signal HDR10 (ce que voit une TV HDR10, ce que décrivent
MaxCLL/MaxFALL) ; « reconstructed » : image Dolby Vision reconstruite (RPU + EL). Format des
statistiques : ``docs/statistiques-image.md`` du dépôt des extensions.
"""
from __future__ import annotations

import dataclasses
import json
import threading
from array import array
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

import numpy as np

from core.i18n import translate_text

#: Percentiles de maxRGB émis par le plugin pour chaque image.
PERCENTILES = (1.0, 25.0, 50.0, 75.0, 90.0, 95.0, 99.98)
_BINS = 1024


class MeasurementError(ValueError):
    """Statistiques absentes, incomplètes ou incohérentes."""


@dataclass(frozen=True, eq=False)
class ImageMeasurement:
    layer: str
    #: Nits par image : maxima de R, G, B (N × 3), moyenne de maxRGB, Y à 99,99 %, part ≤ 100 nits.
    max_rgb: np.ndarray
    average: np.ndarray
    y9999: np.ndarray
    y100: np.ndarray
    #: Percentiles de maxRGB (N × 7, ``PERCENTILES``).
    percentiles: np.ndarray
    scene_starts: np.ndarray
    #: Histogramme de maxRGB cumulé du film (1024 cases : code PQ 16 bits >> 6).
    histogram: np.ndarray
    #: Fenêtre mesurée de la première image (x, y, largeur, hauteur).
    window: tuple[int, int, int, int]
    #: Mesure rapide (images clés) : nombre d'images réellement mesurées, valeurs tenues jusqu'à l'image
    #: clé suivante ; 0 : mesure complète.
    sampled: int = 0
    #: Compte exact des paquets de la piste, égal au nombre d'images mesurées, relevé quand il a été obtenu
    #: (mémorisé par le cache : la clé lie taille et date du fichier) ; ``None`` : jamais vérifié.
    verified_frames: int | None = None
    #: Garantie du décodage des images mesurées (``core/fel/decoding.py``).
    decode_level: str = "unknown"

    @property
    def is_estimate(self) -> bool:
        return self.sampled > 0

    @property
    def frames(self) -> int:
        return int(self.average.size)

    def peaks(self) -> np.ndarray:
        """maxRGB maximal de chaque image (nits)."""
        return self.max_rgb.max(axis=1) if self.frames else np.zeros(0, dtype=np.float32)

    def max_cll(self) -> int:
        return min(10000, int(round(float(self.peaks().max())))) if self.frames else 0

    def max_fall(self) -> int:
        return min(10000, int(round(float(self.average.max())))) if self.frames else 0


def read_measurement(path: Path, layer: str = "base", *, total_frames: int | None = None, fps: float | None = None,
                     cancelled: Callable[[], bool] | None = None) -> ImageMeasurement:
    """Lit le fichier JSON Lines du plugin (images contiguës, plans couvrant toutes les images).

    Mesure par images clés (en-tête ``"sampling":"keyframes"``) : chaque image mesurée est placée à son
    horodatage (``time_s`` × ``fps``) et ses valeurs tenues jusqu'à la suivante, sur ``total_frames`` images.
    """
    max_rgb, average, y9999, y100 = array("f"), array("f"), array("f"), array("f")
    times = array("d")
    sampled = False
    percentiles = array("f")
    starts = array("i")
    histogram = np.zeros(_BINS, dtype=np.uint64)
    window: tuple[int, int, int, int] = (0, 0, 0, 0)
    covered = 0
    frame = 0
    try:
        with Path(path).open(encoding="utf-8") as handle:
            header = json.loads(handle.readline() or "{}")
            if header.get("format") != "mvo-fel-frame-statistics" or header.get("bins") != _BINS:
                raise MeasurementError("Statistiques de l'image : format inconnu.")
            sampled = header.get("sampling") == "keyframes"
            for number, line in enumerate(handle):
                if cancelled is not None and number % 8192 == 0 and cancelled():
                    raise InterruptedError
                if not line.strip():
                    continue
                item = json.loads(line)
                if "frame" in item:
                    if item["frame"] != frame:
                        raise MeasurementError(f"Statistiques de l'image : image {item['frame']} hors séquence.")
                    values = item.get("maxrgb_percentiles") or ()
                    if len(values) != len(PERCENTILES) or len(item["max_nits"]) != 3:
                        raise MeasurementError("Statistiques de l'image : valeurs manquantes.")
                    max_rgb.extend(float(v) for v in item["max_nits"])
                    average.append(float(item["avg_nits"]))
                    y9999.append(float(item["y9999_nits"]))
                    y100.append(float(item["y100"]))
                    percentiles.extend(float(v) for v in values)
                    if sampled:
                        times.append(float(item["time_s"]))
                    if frame == 0:
                        window = tuple(int(v) for v in item.get("window") or (0, 0, 0, 0))[:4]  # type: ignore[assignment]
                    frame += 1
                elif "scene_first" in item:
                    if item["scene_first"] != covered or item["frames"] <= 0:
                        raise MeasurementError("Statistiques de l'image : plans discontinus.")
                    starts.append(int(item["scene_first"]))
                    covered += int(item["frames"])
                    for index, count in item.get("maxrgb_hist") or ():
                        histogram[int(index)] += int(count)
    except InterruptedError:
        raise  # annulation (sous-classe d'OSError) : jamais confondue avec une lecture impossible
    except (OSError, ValueError, KeyError, TypeError) as exc:
        if isinstance(exc, MeasurementError):
            raise
        raise MeasurementError(f"Statistiques de l'image illisibles ({Path(path).name}) : {exc}") from exc
    if not frame:
        raise MeasurementError("Statistiques de l'image : aucune image.")
    if covered != frame:
        raise MeasurementError(f"Statistiques de l'image : {covered} images en plans pour {frame} mesurées.")
    measurement = ImageMeasurement(
        layer=layer,
        max_rgb=np.frombuffer(max_rgb, dtype=np.float32).reshape(-1, 3).copy(),
        average=np.frombuffer(average, dtype=np.float32).copy(),
        y9999=np.frombuffer(y9999, dtype=np.float32).copy(),
        y100=np.frombuffer(y100, dtype=np.float32).copy(),
        percentiles=np.frombuffer(percentiles, dtype=np.float32).reshape(-1, len(PERCENTILES)).copy(),
        scene_starts=np.frombuffer(starts, dtype=np.int32).copy(),
        histogram=histogram,
        window=window,
    )
    if not sampled:
        return measurement
    if not fps or fps <= 0:
        raise MeasurementError("Statistiques de l'image : cadence requise pour une mesure par images clés.")
    return _expand(measurement, np.frombuffer(times, dtype=np.float64), fps, total_frames)


def measured_frames_mismatch(measurement: ImageMeasurement, expected_frames: int | None) -> str | None:
    """Mesure complète dont le nombre d'images diffère de ``expected_frames`` (compte exact) : motif, sinon ``None``.

    Une image perdue décale toutes les suivantes (statistiques et HDR10+ désalignés) : mvo-fel ≤ 0.6.1
    perdait le premier GOP d'un flux commençant par une NAL invalide. Estimation (images clés) : non concernée.
    """
    if not expected_frames or measurement.is_estimate or measurement.frames == expected_frames:
        return None
    return translate_text("Mesure de l'image incomplète : {measured} images pour {expected} dans la piste "
                          "(extension mvo-fel à mettre à jour).", measured=measurement.frames,
                          expected=expected_frames)


FrameCheck = Callable[[ImageMeasurement], str | None]


class FrameStatus(str, Enum):
    """Vérification du nombre d'images d'une mesure complète face à la piste."""

    #: Compte exact (paquets de la piste) égal au nombre d'images mesurées.
    VERIFIED = "verified"
    #: Compte de l'inspection égal, non démenti (aucun comptage exact).
    QUICK_MATCH = "quick_match"
    #: Aucun compte, compte exact illisible, ou mesure par images clés (estimation).
    UNVERIFIED = "unverified"


def frames_status(measurement: ImageMeasurement, quick: int | None = None,
                  exact: int | None = None) -> FrameStatus:
    """Statut affiché d'une mesure, sans aucun comptage (``quick`` : compte de l'inspection, ``exact`` : compte
    exact déjà connu)."""
    if measurement.is_estimate:
        return FrameStatus.UNVERIFIED
    known = exact if exact is not None else measurement.verified_frames
    if known is not None:
        return FrameStatus.VERIFIED if known == measurement.frames else FrameStatus.UNVERIFIED
    if quick is not None and quick == measurement.frames:
        return FrameStatus.QUICK_MATCH
    return FrameStatus.UNVERIFIED


class FrameCountCheck:
    """Règle unique du nombre d'images d'une mesure complète (HDR Studio, ``hdr.inspect``, ``hdr.patch``,
    génération HDR10+).

    ``quick`` : compte de l'inspection (MediaInfo validé, plausible mais pas exact) ; ``exact()`` : comptage des
    paquets de la piste, fait une fois au plus (``None`` : illisible). Appelé sur une mesure : motif d'un écart
    confirmé, sinon ``None`` — compte rapide absent ou différent → compte exact demandé ; compte exact illisible →
    accepté (statut ``unverified``). Écriture par image : :meth:`require_verified`.
    """

    def __init__(self, quick: int | None, exact: Callable[[], int | None] | None) -> None:
        self.quick = quick
        self._exact = exact
        self._counted: list[int | None] = []

    @property
    def exact_known(self) -> int | None:
        """Compte exact déjà obtenu (``None`` : jamais compté ou illisible)."""
        return self._counted[0] if self._counted else None

    def exact_frames(self) -> int | None:
        """Compte exact de la piste (compté une fois au plus ; annulation propagée par le compteur)."""
        if not self._counted:
            self._counted.append(self._exact() if self._exact is not None else None)
        return self._counted[0]

    def __call__(self, measurement: ImageMeasurement) -> str | None:
        if measurement.is_estimate:
            return None
        if measurement.verified_frames is not None and not self._counted:
            # Vérifiée lors d'un enregistrement précédent (même fichier : taille et date liées à la clé).
            return measured_frames_mismatch(measurement, measurement.verified_frames)
        # Compte exact déjà obtenu : seule référence (une mesure égale au compte de l'inspection n'en est pas
        # plus juste quand ce compte a été démenti).
        if not self._counted and self.quick is not None and measurement.frames == self.quick:
            return None
        return measured_frames_mismatch(measurement, self.exact_frames())

    def status(self, measurement: ImageMeasurement) -> FrameStatus:
        """Statut sans comptage supplémentaire."""
        return frames_status(measurement, self.quick, self.exact_known)

    def require_verified(self, measurement: ImageMeasurement) -> int:
        """Compte exact égal au nombre d'images de la mesure, exigé avant toute écriture image par image (HDR10+
        recalculé) : compte obtenu au besoin ; écart, compte illisible ou estimation → :class:`MeasurementError`."""
        if measurement.is_estimate:
            raise MeasurementError(translate_text(
                "Mesure par images clés : nombre d'images non vérifiable, mesure complète requise."))
        if measurement.verified_frames is not None and measurement.verified_frames == measurement.frames \
                and not self._counted:
            return measurement.verified_frames
        exact = self.exact_frames()
        if exact is None:
            raise MeasurementError(translate_text(
                "Nombre d'images de la piste illisible (comptage des paquets) : écriture image par image refusée."))
        problem = measured_frames_mismatch(measurement, exact)
        if problem is not None:
            raise MeasurementError(problem)
        return exact

    def verified(self, measurement: ImageMeasurement) -> ImageMeasurement:
        """Mesure annotée du compte exact s'il a été obtenu et lui est égal (mémorisé par le cache)."""
        exact = self.exact_known
        if measurement.is_estimate or exact is None or exact != measurement.frames \
                or measurement.verified_frames == exact:
            return measurement
        return dataclasses.replace(measurement, verified_frames=exact)


def frame_count_check(quick: int | None, exact: Callable[[], int | None] | None) -> FrameCountCheck:
    """:class:`FrameCountCheck` de la piste (``quick`` : compte de l'inspection, ``exact`` : compteur de paquets)."""
    return FrameCountCheck(quick, exact)


def packet_counter(ffprobe: str, path: Path, stream_index: int,
                   cancel: threading.Event | None = None) -> Callable[[], int | None]:
    """Comptage exact des paquets de la piste (``ffprobe -count_packets``), arrêté par ``cancel``
    (``FelCancelled``, comme une mesure annulée)."""
    def count() -> int | None:
        from core.fel.engine import FelCancelled
        from core.frame_count import ffprobe_packet_count
        from core.subprocess_utils import run_cancellable_capture

        def check_cancelled() -> None:
            if cancel is not None and cancel.is_set():
                raise FelCancelled("Comptage des images annulé")

        def run(cmd: list[str], **kwargs: object) -> object:
            return run_cancellable_capture(cmd, cancel_cb=cancel.is_set if cancel is not None else None,
                                           check_cancelled=check_cancelled, **kwargs)  # type: ignore[arg-type]

        return ffprobe_packet_count(ffprobe, Path(path), run_command=run, stream_index=stream_index)

    return count


def measure_track(engine: object, path: Path, stream_index: int, work_dir: Path, *, layer: str = "base",
                  threads: int = 8, total_frames: int | None = None, fps: float | None = None, fast: bool = False,
                  progress: Callable[[int], None] | None = None, cancel: threading.Event | None = None,
                  device: str = "auto", precision: str = "fast",
                  frame_check: FrameCheck | None = None,
                  log: Callable[[str, str], None] | None = None) -> tuple[ImageMeasurement, str]:
    """Mesure de l'image d'une piste par le plugin mvo-fel (``FelEngine``) : (mesure, moteur exécuté).

    Statistiques écrites dans ``work_dir`` puis supprimées. ``fast`` : images clés seules (estimation).
    ``frame_check`` (``frame_count_check``) : mesure complète d'un autre nombre d'images que la piste refusée
    (``MeasurementError``). ``log`` : reprise sans décodage GPU, faite par le moteur.
    Annulation : ``FelCancelled`` pendant la mesure, ``InterruptedError`` pendant la lecture.
    """
    statistics = Path(work_dir) / f"mesure-{layer}.jsonl"
    event = cancel if cancel is not None else threading.Event()
    try:
        run = engine.measure(  # type: ignore[attr-defined]
            Path(path), stream_index, statistics, layer=layer, device=device, precision=precision, threads=threads,
            progress=progress, cancelled=event, sampling="keyframes" if fast else "all", log=log)
        measurement = read_measurement(statistics, layer, total_frames=total_frames, fps=fps,
                                       cancelled=event.is_set)
        mismatch = frame_check(measurement) if frame_check is not None else None
        if mismatch is not None:
            raise MeasurementError(mismatch)
        return dataclasses.replace(measurement, decode_level=getattr(run, "decode_level", "unknown")), str(run)
    finally:
        statistics.unlink(missing_ok=True)


def _expand(measurement: ImageMeasurement, times: np.ndarray, fps: float, total_frames: int | None) -> ImageMeasurement:
    """Mesure par images clés étendue à toutes les images : valeurs tenues jusqu'à l'image clé suivante."""
    positions = np.rint((times - times[0]) * fps).astype(np.int64)
    if np.any(np.diff(positions) <= 0):
        raise MeasurementError("Statistiques de l'image : horodatages des images clés non croissants.")
    total = max(int(total_frames or 0), int(positions[-1]) + 1)
    # Image i : dernière image clé mesurée à sa position ou avant.
    owner = np.searchsorted(positions, np.arange(total), side="right") - 1
    starts = np.unique(positions[measurement.scene_starts.astype(np.int64)]).astype(np.int32)
    return dataclasses.replace(
        measurement,
        max_rgb=measurement.max_rgb[owner], average=measurement.average[owner], y9999=measurement.y9999[owner],
        y100=measurement.y100[owner], percentiles=measurement.percentiles[owner], scene_starts=starts,
        sampled=int(positions.size))


def histogram_share_above(histogram: np.ndarray, nits: float) -> float:
    """Part des pixels dont maxRGB dépasse ``nits`` (cases de l'histogramme du film)."""
    from core.hdr_inspection.pq import nits_to_pq

    total = float(histogram.sum())
    if total <= 0:
        return 0.0
    # Case k : codes PQ 16 bits [64k, 64k + 63] ; une case à cheval est comptée au prorata.
    position = float(nits_to_pq(nits)) * 65535.0 / 64.0
    first = int(position)
    above = float(histogram[first + 1:].sum()) if first + 1 < histogram.size else 0.0
    if first < histogram.size:
        above += float(histogram[first]) * (1.0 - (position - first))
    return above / total
