"""Matérialisation audio/sous-titres avant assemblage, sans délai utilisateur."""
from __future__ import annotations

import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Mapping

from core.bluray import append_ffmpeg_input_args
from core.workflows.common.audio_timestamps import (
    audio_source_origin, common_timestamp_origin, input_timestamp_offset_args, preroll_input_offset,
    matroska_input_origin, probe_origin_payload, probe_timestamp_payload, subtitle_extraction_base,
    timestamp_seconds,
)

from core.workflows.remux_models import RemuxError, SourceInput
from core.workflows.remux_mapping import resolve_mapped_tracks, track_sync_payload
from core.workflows.sync_calibration import SyncCalibration, effective_calibration, resolve_track_sync
from core.workflows.common.sync_rewrite import (
    BITMAP_REWRITE_SUBTITLE_CODECS,
    SYNC_AUDIO_ORIGIN_FILTER,
    SYNC_REWRITE_MODE_OFFSET,
    EmptySubtitleRewrite,
    audio_bitrate_kbps_from_display_info,
    converted,
    normalized_rewrite_codec,
    requested_audio_reencode,
    rewrite_required,
    sync_rewrite_forced_offset,
    track_has_object_audio_metadata,
)
from core.workflows.common.ffmpeg_runtime import matroska_output_args

if TYPE_CHECKING:
    from core.subtitles.cue_edits import CueEdits


def cadence_chain(calibration: SyncCalibration, sample_rate: int | None = None) -> str | None:
    """Chaîne de conversion de cadence d'une calibration (``None`` : aucune), telle qu'``audio_filter`` l'applique."""
    from fractions import Fraction

    from core.workflows.cadence import build_cadence_audio_filter, build_speed_pitch_audio_filter

    mismatch = calibration.active_cadence
    if mismatch is None and calibration.cadence_pitch_factor == 1.0:
        return None
    if calibration.cadence_pitch_factor == 1.0 and mismatch is not None:
        return build_cadence_audio_filter(mismatch, getattr(calibration, "cadence_audio_method", "atempo"),
                                          sample_rate=sample_rate)
    # Méthodes différentes composées : la hauteur ne suit plus la vitesse.
    speed: Fraction | float = 1.0
    if mismatch is not None:
        speed = Fraction(mismatch.speed_ratio) if mismatch.speed_ratio else mismatch.speed_factor
    return build_speed_pitch_audio_filter(speed, calibration.audio_pitch_factor, sample_rate)


#: Segment plus court (ms) : jamais joué. Inaudible, et FFmpeg échoue sur un morceau ou un fondu arrondi à zéro échantillon.
_MIN_PIECE_MS = 1.0 - 1e-6  # une milliseconde juste est jouée, à l'arrondi flottant près


def gap_samples(milliseconds: float, rate: int) -> int:
    """Silence ajouté en échantillons (microsecondes, puis arrondi au plus proche) : écrit tel quel à ``adelay``,
    le résultat ne dépend pas de l'arrondi propre à chaque version de FFmpeg."""
    micros = round(float(f"{milliseconds / 1000:.6f}") * 1_000_000)
    return (micros * rate * 2 + 1_000_000) // 2_000_000


@dataclass(frozen=True)
class PlayedPiece:
    """Segment joué par :func:`audio_filter` : bornes dans la piste convertie (ms, ``stop_ms`` ``None`` : jusqu'à la
    fin), silence ajouté avant (ms), fondus (durée ; début de celui de sortie depuis le début du segment, s)."""

    index: int
    start_ms: float
    stop_ms: float | None
    gap_ms: float
    fade_s: float
    fade_in: bool
    fade_out_s: float | None


def played_pieces(calibration: SyncCalibration, crossfade_ms: float = 80) -> list[PlayedPiece]:
    """Segments d'une calibration réellement joués, dans l'ordre de la sortie (segment entièrement rogné ou
    de moins d'une milliseconde : absent, sa place en silence)."""
    segments = calibration.segments
    pieces: list[PlayedPiece] = []
    covered = rendered = 0.0  # fin en sortie : de tout segment (recouvrement rogné), du dernier joué (silence à ajouter)
    ratio = calibration.cadence_mismatch.time_stretch_ratio if calibration.cadence_mismatch else 1.0
    for index, segment in enumerate(segments):
        if not segment.played:
            continue
        stop = segments[index + 1].start_ms * ratio if index + 1 < len(segments) else None
        start = max(segment.start_ms * ratio, covered - segment.shift_ms, -segment.shift_ms)
        if stop is not None:
            covered = max(covered, stop + segment.shift_ms)
            if stop - start < _MIN_PIECE_MS:
                continue
        fade = max(0, crossfade_ms / 1000 / 2)
        if stop is not None:
            fade = min(fade, (stop - start) / 2000)
        pieces.append(PlayedPiece(
            index, start, stop, max(0, start + segment.shift_ms - rendered), fade,
            bool(fade and index),
            max(0, (stop - start) / 1000 - fade) if fade and stop is not None else None))
        rendered = covered
    return pieces


def audio_filter(calibration: SyncCalibration, crossfade_ms=80, sample_rate: int | None = None) -> str:
    """Fondus de bord sans chevauchement : la durée et les ancrages restent exacts.

    ``sample_rate`` : débit réel de la piste, requis par la conversion de cadence ``asetrate`` ; connu, les silences
    ajoutés sont écrits en échantillons (sinon en millisecondes : aperçu, validation).
    """
    pieces = played_pieces(calibration, crossfade_ms)
    parts, labels = [], []
    in_labels = ["[0:a:0]"] * len(pieces)

    cadence_str = cadence_chain(calibration, sample_rate)
    if cadence_str is not None:
        if len(pieces) > 1:
            # Une sortie par segment joué : FFmpeg refuse une sortie d'asplit non reliée (segment entièrement rogné).
            in_labels = [f"[cin{piece.index}]" for piece in pieces]
            parts.append(f"[0:a:0]{cadence_str},asplit={len(pieces)}{''.join(in_labels)}")
        else:
            parts.append(f"[0:a:0]{cadence_str}[cadence_in]")
            in_labels = ["[cadence_in]"]

    for piece, in_label in zip(pieces, in_labels):
        chain = f"{in_label}atrim=start={piece.start_ms / 1000:.6f}"
        if piece.stop_ms is not None:
            chain += f":end={piece.stop_ms / 1000:.6f}"
        chain += ",asetpts=PTS-STARTPTS"
        if piece.fade_in:
            chain += f",afade=t=in:d={piece.fade_s:.6f}"
        if piece.fade_out_s is not None:
            chain += f",afade=t=out:st={piece.fade_out_s:.6f}:d={piece.fade_s:.6f}"
        if piece.gap_ms:
            delay = f"{gap_samples(piece.gap_ms, sample_rate)}S" if sample_rate else f"{piece.gap_ms:.6f}"
            chain += f",adelay={delay}:all=1"
        label = f"seg{piece.index}"
        parts.append(chain + f"[{label}]")
        labels.append(f"[{label}]")
    # Horodatage recalculé d'après le nombre d'échantillons : avec atempo, les images ne reportent
    # pas le silence inséré par adelay (piste encodée en avance de ce silence : 5 s sur un épisode).
    parts.append("".join(labels) + f"concat=n={len(labels)}:v=0:a=1,asetpts=N/SR/TB[out]")
    return ";".join(parts)


def _follows_source_sync(config, track, source_index) -> bool:
    """Piste qui suit la synchro de sa source : aucune synchro propre marquée, aucune calibration propre
    (celle de la source au plus : règle historique sans marqueur)."""
    if track.sync_own:
        return False
    return track.sync_calibration is None or track.sync_calibration == config.sync_calibrations.get(str(source_index))


def _mirror_offset(config, mapped_tracks, source_index: int) -> int:
    """Décalage de la source porté par ses pistes audio de sortie qui la suivent (synchro propre
    exclue : piste recalée seule) ; aucune : pas de miroir."""
    offsets = {int(mapped.track.time_shift_ms or 0) for mapped in mapped_tracks
               if mapped.source_file_index == source_index and mapped.track.track_type == "audio"
               and _follows_source_sync(config, mapped.track, source_index)}
    if len(offsets) > 1:
        raise RemuxError("Recalage miroir ambigu : plusieurs décalages audio dans la même source.")
    return next(iter(offsets), 0)


def _planned_calibration(config, mapped_tracks, mapped) -> SyncCalibration | None:
    """Recalage que la préparation physique applique à une piste de sortie (avant le décalage global d'assemblage),
    None si elle n'est pas préparée (horodatages d'origine, décalage conteneur seul)."""
    track = mapped.track
    payload = track_sync_payload(config, track, mapped.source_file_index)
    # Mode « offset » : décalage constant seulement ; une calibration à coupures ou cadence prime.
    if sync_rewrite_forced_offset(track) and effective_calibration(payload, track.track_type) is None:
        return None
    # Calibration sans effet (décalage nul, ni coupure ni conversion : piste recalée ramenée à
    # 0 ms) : piste non préparée, ses horodatages d'origine restent (la copie les remettrait à
    # zéro). Hors audio, une hauteur seule se réduit au décalage.
    calibration_now = track_calibration(config, mapped) if payload else None
    calibrated = calibration_now is not None and (
        effective_calibration(calibration_now, track.track_type) is not None
        or bool(calibration_now.segments[0].shift_ms)
    )
    mirror_offset = 0
    # Sous-titre à synchro propre (recalé, même à 0 ms) : jamais de miroir.
    if (track.track_type == "subtitle" and not track.time_shift_ms and not calibrated
            and config.sync_subtitles == "mirror"
            and _follows_source_sync(config, track, mapped.source_file_index)):
        mirror_offset = _mirror_offset(config, mapped_tracks, mapped.source_file_index)
    if track.track_type not in {"audio", "subtitle"} or not (track.time_shift_ms or calibrated or mirror_offset):
        return None
    if track.track_type == "subtitle" and config.sync_subtitles == "none" and not (track.time_shift_ms or calibrated):
        return None
    return SyncCalibration.linear(mirror_offset) if mirror_offset else track_calibration(config, mapped)


def physical_output_position(config, track) -> SyncCalibration | None:
    """Position d'une piste dans la sortie d'un plan physique, décidée par la préparation elle-même (miroir des
    pistes audio de sortie, mode « offset », calibrations) : piste non préparée → son décalage conteneur ;
    piste absente de la sortie → None (aucune position de sortie). Hors audio, projetée sur la piste."""
    mapped_tracks = resolve_mapped_tracks(config)
    mapped = next((item for item in mapped_tracks if item.track is track), None)
    if mapped is None:
        return None
    try:
        planned = _planned_calibration(config, mapped_tracks, mapped)
    except RemuxError:
        planned = None  # miroir ambigu : refusé au lancement, position actuelle = décalage de la piste
    if planned is None:
        return SyncCalibration.linear(int(track.time_shift_ms or 0))
    return planned.for_track(track.track_type)


def track_calibration(config, mapped):
    payload = track_sync_payload(config, mapped.track, mapped.source_file_index)
    if not payload:
        return SyncCalibration.linear(mapped.track.time_shift_ms)
    return SyncCalibration.from_dict(payload).for_track(mapped.track.track_type)


def _origin_fold(calibration: SyncCalibration, origin_ms: float) -> float:
    """Part de l'origine (ms) intégrée au recalage audio : juste ce qu'il faut pour que rien ne soit
    coupé avant le départ réel de la sortie native (-origine) ; le reste devient un décalage
    d'assemblage (jamais des secondes de silence ajoutées)."""
    ratio = calibration.cadence_mismatch.time_stretch_ratio if calibration.cadence_mismatch else 1.0
    earliest = min(segment.start_ms * ratio + segment.shift_ms for segment in calibration.segments if segment.played)
    return min(float(origin_ms), max(0.0, -earliest))


_TEXT_SUBTITLE_CODECS = frozenset({"ass", "ssa", "subrip", "srt", "webvtt", "mov_text", "text"})
#: Sources dont la piste image est lue en natif (sinon par le producteur FFmpeg : M2TS, MP4, ``.idx``).
_NATIVE_BITMAP_SUFFIXES = frozenset({".mkv", ".mks", ".mka", ".mk3d", ".webm", ".sup"})


def natively_read_bitmap(path: Path) -> bool:
    """Piste image lue en natif (sinon par le producteur FFmpeg) d'après l'extension de sa source."""
    return Path(path).suffix.lower() in _NATIVE_BITMAP_SUFFIXES


@dataclass(frozen=True)
class PhysicalNativeStep:
    """Préparation sans commande d'un sous-titre image : piste de ``source`` recalée par ``calibration`` (origine
    rendue comprise) et écrite dans ``output`` ; ``needs_ffmpeg`` : piste lue par le producteur FFmpeg."""

    source: Path
    stream_index: int
    calibration: SyncCalibration
    output: Path
    needs_ffmpeg: bool
    convert: str = ""   # converti en texte par OCR (``srt``)
    language: str = ""
    corrections: tuple[tuple[str, str], ...] = ()  # textes relus (clé d'image → texte)
    edits: CueEdits | None = None  # retouches des répliques


#: Sous-titres image dont l'état à zéro est repris par l'assembleur natif (VobSub : durée interne au paquet, non).
_NATIVE_OFFSET_SUBTITLE_CODECS = frozenset({"hdmv_pgs_subtitle", "pgs", "s_hdmv/pgs"})


def preparation_commands(config, root, ffmpeg, *, audio_origins: Mapping[tuple[Path, int], float] | None = None,
                         sample_rates: Mapping[tuple[Path, int], int] | None = None,
                         subtitle_bases: Mapping[tuple[Path, int], float] | None = None,
                         restore_origins: Mapping[Path, Mapping[str, float]] | None = None,
                         restored: dict[Path, int] | None = None,
                         kept_offsets: dict[tuple[int, str], int] | None = None, native: bool = False,
                         only: int | None = None):
    """Décrit chaque piste transformée ; le même contrat sert à la preview.

    ``audio_origins`` : origine (s) retirée de chaque piste audio (source, index), celle de l'axe de sa mesure
    (:func:`~core.workflows.common.audio_timestamps.audio_source_origin`), connue après la sonde du lancement.
    ``sample_rates`` : débits des pistes audio (source, index), connus après la sonde du lancement.
    ``subtitle_bases`` : base (s) d'extraction des sous-titres texte (source, index), :func:`subtitle_extraction_base`.
    ``restore_origins`` : origine (ms, par type de piste) retirée à l'extraction et à rendre à la
    piste préparée (assemblage natif) : sous-titre, intégrée au recalage avant l'écrêtage à zéro ;
    audio, intégrée pour la part qui serait coupée, le reste noté dans ``restored`` (sortie → ms,
    décalage d'assemblage).
    ``kept_offsets`` : sous-titres image à décalage constant (explicite ou hérité en miroir), laissés en décalage
    d'assemblage ((source, ligne) → ms) : aucune transformation n'est nécessaire, l'assemblage natif (``native``) les
    place, image qui chevauche zéro comprise ; le muxage FFmpeg la perdrait (D2) : refus inchangé.
    ``only`` : rang de la seule piste de sortie décrite (miroirs calculés sur toutes).
    """
    result: list[tuple[Any, Path, list[str] | PhysicalNativeStep, SyncCalibration]] = []
    root = Path(root)
    if config.sync_mode != "physical":
        return result
    mapped_tracks = resolve_mapped_tracks(config)
    for index, mapped in enumerate(mapped_tracks):
        if only is not None and index != only:
            continue
        track = mapped.track
        planned = _planned_calibration(config, mapped_tracks, mapped)
        conversion = converted(track)
        if planned is None and rewrite_required(track):
            # Converti ou retouché sans recalage préparé : son décalage conteneur (mode « offset » forcé compris), que la
            # piste substituée ne porte plus, est intégré à la réécriture.
            offset_ms, _calibration = resolve_track_sync(track_sync_payload(config, track, mapped.source_file_index),
                                                         int(track.time_shift_ms or 0), track.track_type)
            planned = SyncCalibration.linear(float(offset_ms))
        if planned is None:
            continue
        calibration = planned
        if (native and not rewrite_required(track) and track.track_type == "subtitle"
                and (track.orig_codec or track.codec).casefold() in _NATIVE_OFFSET_SUBTITLE_CODECS
                and len(calibration.segments) == 1 and calibration.active_cadence is None):
            if kept_offsets is not None:
                kept_offsets[(mapped.source_file_index, track.entry_id)] = round(calibration.segments[0].shift_ms)
            continue
        # Décalage global d'assemblage de la source (artefact P7 en avance) : intégré au recalage, qui décide seul de
        # ce qui passe sous zéro ; la piste préparée n'en porte plus.
        timeline_shift = next((source.timeline_shift_ms for source in config.sources
                               if source.file_index == mapped.source_file_index), 0)
        if timeline_shift:
            calibration = calibration.with_start_offset(calibration.segments[0].shift_ms + timeline_shift)
        # Copie décidée sur le recalage demandé : la part d'origine intégrée ne la rend jamais possible
        # (la copie remettrait le premier paquet à zéro, retard propre de la piste perdu) ; jamais
        # pour une variante réencodée.
        copy = (track.track_type == "audio" and not requested_audio_reencode(track)
                and not calibration.converts_audio and len(calibration.segments) == 1
                and calibration.segments[0].shift_ms == 0)
        origin_ms = float((restore_origins or {}).get(Path(mapped.source_path), {}).get(track.track_type, 0.0))
        restored_ms = 0
        if origin_ms:
            fold = origin_ms if track.track_type == "subtitle" else _origin_fold(calibration, origin_ms)
            if fold:
                calibration = calibration.with_start_offset(calibration.segments[0].shift_ms + fold)
            restored_ms = round(origin_ms - fold)
        # Sous-titre extrait en -copyts sur sa base (reste de l'origine retiré par le recalage, :func:`prepare_physical`) :
        # FFmpeg décalerait sinon toute la piste pour ramener à zéro une réplique antérieure au départ de la source.
        timestamp_args = ["-copyts", *input_timestamp_offset_args(
            -(audio_origins or {}).get((Path(mapped.source_path), int(mapped.stream_index)), 0.0),
        )] if track.track_type == "audio" else ["-copyts", *input_timestamp_offset_args(
            -(subtitle_bases or {}).get((Path(mapped.source_path), int(mapped.stream_index)), 0.0))]
        base = [str(ffmpeg), "-y", "-nostdin", "-v", "error", *timestamp_args]
        append_ffmpeg_input_args(base, mapped.source_path)
        base.extend(["-map", f"0:{mapped.stream_index}"])
        output = root / f"sync_{index}.mka"
        if track.track_type == "audio":
            codec = normalized_rewrite_codec(track.codec)
            if copy:
                # Les codecs à pré-roll doivent conserver leur CodecDelay.
                if codec in {"aac", "opus", "mp3"}:
                    continue
                command = base + ["-c:a", "copy"]
                # AC-3/E-AC-3 peuvent aussi porter un CodecDelay : leur
                # pré-roll doit être conservé en copie comme en réencodage.
                if codec not in {"ac3", "eac3"}:
                    command += ["-bsf:a", "setts=pts=PTS-STARTPTS:dts=DTS-STARTDTS"]
            else:
                if codec not in {"aac", "ac3", "eac3", "flac"} or (
                        not requested_audio_reencode(track) and track_has_object_audio_metadata(
                            codec=track.codec, title=track.title, display_info=track.display_info)):
                    raise RemuxError("Synchronisation physique : codec immersif/non encodable ; choisir explicitement une variante AAC, AC3, EAC3 ou FLAC.")
                rate = (sample_rates or {}).get((Path(mapped.source_path), int(mapped.stream_index)))
                graph = audio_filter(calibration, config.crossfade_ms, sample_rate=rate).replace(
                    "[0:a:0]", f"[0:{mapped.stream_index}]{SYNC_AUDIO_ORIGIN_FILTER},",
                )
                command = base[:-2] + ["-filter_complex", graph, "-map", "[out]", "-c:a", codec]
                bitrate = audio_bitrate_kbps_from_display_info(track.display_info)
                if codec != "flac" and bitrate:
                    command += ["-b:a", f"{bitrate}k"]
                # Le filtre remet déjà le PCM à zéro. Conserver les timestamps
                # de l'encodeur : setts annulerait son pré-roll tout en gardant
                # le CodecDelay Matroska (+5 ms avec AC-3/E-AC-3 à 48 kHz).
            # bitexact : en-têtes (UID, SegmentUID) déterministes, l'UID de sortie en dérive.
            command += ["-fflags", "+bitexact", *matroska_output_args(ffmpeg, output), str(output)]
        elif normalized_rewrite_codec(track.orig_codec or track.codec) in BITMAP_REWRITE_SUBTITLE_CODECS:
            output = root / f"sync_{index}.mks"
            source = Path(mapped.source_path)
            if restored is not None:
                restored[output] = restored_ms
            result.append((mapped, output, PhysicalNativeStep(
                source, int(mapped.stream_index), calibration, output,
                not natively_read_bitmap(source), track.subtitle_convert if conversion else "", track.language,
                tuple(sorted(track.subtitle_corrections.items())) if conversion else (), track.subtitle_edits),
                calibration))
            continue
        else:
            codec = track.codec.casefold()
            if codec in {"ass", "ssa"}:
                suffix, encoder = ".ass", "ass"
            elif codec == "webvtt" and track.subtitle_edits:  # réglages et mise en forme des répliques gardés
                suffix, encoder = ".vtt", "copy"
            elif codec in {"subrip", "srt", "webvtt", "mov_text", "text"}:
                suffix, encoder = ".srt", "srt"
            else:
                raise RemuxError(f"Recalage miroir du sous-titre « {track.codec} » non pris en charge (texte, PGS et "
                                 "VobSub seuls) ; choisir --sync-subtitles none.")
            output = root / f"sync_{index}{suffix}"
            command = base + ["-c:s", encoder, str(output)]
        if restored is not None:
            restored[output] = restored_ms
        result.append((mapped, output, command, calibration))
    return result


_MATROSKA_SUFFIXES = frozenset({".mkv", ".webm", ".mka", ".mks", ".mk3d"})


def _subtitle_has_events(path: Path) -> bool:
    """Sous-titre texte recalé : au moins un événement restant (règle de la réécriture conteneur)."""
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    if path.suffix.lower() == ".ass":
        return bool(re.search(r"^Dialogue:", text, re.MULTILINE | re.IGNORECASE))
    return "-->" in text


def _prepare_bitmap(step: PhysicalNativeStep, mapped, ffmpeg, ffprobe, root: Path,
                    cancel_cb: Callable[[], bool] | None,
                    empty_subtitle_artifact: Callable[[Any], Path] | None, log=None) -> Path:
    """Sous-titre image recalé et retouché (:mod:`core.subtitles.bitmap_artifact`), ou converti par OCR ; plus aucune image : piste vide (assemblage
    natif) ou refus ; refus du recalage : ``RemuxError``."""
    from core.subtitles.bitmap_artifact import write_retimed_bitmap
    from core.subtitles.cue_edits import CueEdits
    from core.subtitles.cues import SubtitleSyncError
    from core.runner import TaskCancelledError
    from core.workflows.common.sync_rewrite import CallbackEvent

    def check() -> None:
        if cancel_cb is not None and cancel_cb():
            raise TaskCancelledError()

    if step.convert:
        from core.workflows.common.sync_rewrite import write_ocr_artifact

        try:
            return write_ocr_artifact(step.source, step.stream_index, step.calibration, step.output,
                                      language=step.language, ffmpeg=str(ffmpeg), ffprobe=str(ffprobe),
                                      cancel_cb=cancel_cb,
                                      log=None if log is None else (lambda text: log("WARN", text)),
                                      corrections=step.corrections, edits=step.edits)
        except EmptySubtitleRewrite:
            if empty_subtitle_artifact is None:
                raise
            return empty_subtitle_artifact(mapped)
    try:
        artifact = write_retimed_bitmap(step.source, step.stream_index, step.calibration, step.output,
                                        ffmpeg=str(ffmpeg), ffprobe=str(ffprobe),
                                        cancel_event=CallbackEvent(cancel_cb), check=check,
                                        edits=step.edits or CueEdits())
    except SubtitleSyncError as exc:
        check()
        raise RemuxError(f"Synchronisation physique du sous-titre image #{step.stream_index} impossible : {exc}") from exc
    for warning in artifact.warnings:
        if log is not None:
            log("WARN", warning)
    if artifact.path is not None:
        return step.output
    if empty_subtitle_artifact is None:
        raise EmptySubtitleRewrite(f"Synchronisation physique : le recalage retire toutes les images du sous-titre "
                                   f"#{step.stream_index}.")
    return empty_subtitle_artifact(mapped)


def prepare_physical(config, root: Path, ffmpeg, run, log=None, *, ffprobe="ffprobe",
                     cancel_cb: Callable[[], bool] | None = None, restore_matroska_origin: bool = False,
                     empty_subtitle_artifact: Callable[[Any], Path] | None = None,
                     native_origins: Mapping[Path, int] | None = None):
    """Pistes à réécrire préparées une à une (piste préparée = nouvelle source).

    `restore_matroska_origin` : assemblage natif, qui lit un Matroska avec ses horodatages bruts ;
    l'origine retirée à la préparation (audio : origine de sa mesure, commune pour un Matroska ; sous-titre : départ
    du conteneur)
    est rendue à la piste préparée d'une source Matroska, moins le départ que l'assemblage retire lui-même de
    cette source (`native_origins`, ns : `SourceInput.native_origin_ns`). Le muxage FFmpeg ramène toutes les entrées
    à leur départ et les sources TS sont rebasées par la canonicalisation : rien à rendre.
    `empty_subtitle_artifact` : sous-titre dont le recalage retire tous les événements → piste vide
    (assemblage natif, en-tête de l'origine) ; sans lui, refus explicite (`EmptySubtitleRewrite`).
    """
    from core.workflows.subtitle_sync import shift_file
    sources = [replace(s, tracks=[replace(t) for t in s.tracks]) for s in config.sources]
    order = list(config.track_order)
    # La description/preview reste sans processus ; les origines sont résolues une fois au lancement.
    # Valider les transformations avant les sondes.
    preparation_commands(config, root, ffmpeg, native=restore_matroska_origin)
    payloads = {path: probe_timestamp_payload(path, ffprobe, cancel_cb=cancel_cb)
                for path in dict.fromkeys(Path(source.path) for source in config.sources)}
    origins = {path: common_timestamp_origin(payload) for path, payload in payloads.items()}
    timestamp_offsets = dict(config.input_timestamp_offsets)
    for path, payload in payloads.items():
        offset = preroll_input_offset(payload)
        if offset:
            timestamp_offsets.setdefault(path, offset)
    sample_rates: dict[tuple[Path, int], int] = {}
    # Audio : recalé sur l'axe de sa mesure (TS : départ de la piste, comme la piste lue seule ; un décalage simple la
    # place de même), jamais sur le départ du fichier.
    audio_origins: dict[tuple[Path, int], float] = {}
    for path, payload in payloads.items():
        streams = payload.get("streams")
        for stream in streams if isinstance(streams, list) else []:
            if (isinstance(stream, dict) and str(stream.get("index", "")).isdigit()
                    and str(stream.get("sample_rate", "")).isdigit()):
                sample_rates[(path, int(stream["index"]))] = int(stream["sample_rate"])
                audio_origins[(path, int(stream["index"]))] = audio_source_origin(
                    path, payload, int(stream["index"]), ffmpeg=ffmpeg)
    restore_origins: dict[Path, dict[str, float]] = {}
    if restore_matroska_origin:
        for path, payload in payloads.items():
            if path.suffix.lower() not in _MATROSKA_SUFFIXES:
                continue
            fmt = payload.get("format")
            native_ms = int((native_origins or {}).get(path, 0)) / 1_000_000
            # Audio : origine commune retirée (-copyts + -itsoffset) ; sous-titre : départ du format
            # retiré par FFmpeg sans -copyts (un Matroska n'a pas de discontinuités).
            restore_origins[path] = {
                "audio": origins.get(path, 0.0) * 1000 - native_ms,
                "subtitle": (timestamp_seconds(fmt.get("start_time")) if isinstance(fmt, dict) else 0.0) * 1000
                - native_ms,
            }
    restored: dict[Path, int] = {}
    kept: dict[tuple[int, str], int] = {}
    # Sous-titres texte : (base, origine) d'extraction, une sonde par source qui en porte.
    subtitle_origins: dict[tuple[Path, int], tuple[float, float]] = {}
    for source in config.sources:
        # ASS : instants négatifs écrits signés par FFmpeg, base = origine (:func:`subtitle_extraction_base`).
        signed = {int(track.mkv_tid): track.codec.casefold() in {"ass", "ssa"}
                  for track in source.tracks if track.track_type == "subtitle"}
        if signed:
            path = Path(source.path)
            payload = probe_origin_payload(path, ffprobe, cancel_cb=cancel_cb)
            head = matroska_input_origin(path, ffprobe, cancel_cb=cancel_cb, payload=payloads.get(path)) if (
                path.suffix.lower() in _MATROSKA_SUFFIXES and not all(signed.values())) else None
            for index, is_signed in signed.items():
                early = head.early_subtitles_ns.get(index) if head is not None else None
                subtitle_origins[(path, index)] = subtitle_extraction_base(
                    payload, index, None if early is None else early / 1_000_000_000, signed_text=is_signed,
                    ffmpeg=ffmpeg)
    for mapped, output, command, calibration in preparation_commands(
            config, root, ffmpeg, audio_origins=audio_origins, sample_rates=sample_rates,
            subtitle_bases={key: base for key, (base, _origin) in subtitle_origins.items()},
            restore_origins=restore_origins, restored=restored, kept_offsets=kept,
            native=restore_matroska_origin):
        if log is not None:
            track = mapped.track
            # Recalage affiché tel que demandé (sans la part d'origine intégrée).
            fold = (restore_origins.get(Path(mapped.source_path), {}).get(track.track_type, 0.0)
                    - restored.get(output, 0))
            shown = calibration.with_start_offset(calibration.segments[0].shift_ms - fold) if fold else calibration
            segments = shown.segments
            cadence_info = ""
            if calibration.active_cadence is not None:
                cadence_info = f" — cadence {calibration.cadence_mismatch.description} ({calibration.cadence_audio_method})"
            if calibration.cadence_pitch_factor != 1.0:
                cadence_info += f" — hauteur ×{calibration.audio_pitch_factor:.5f}"
            if len(segments) > 1:
                log(
                    "INFO",
                    f"Synchronisation physique (réécriture exacte) : piste #{mapped.stream_index} "
                    f"({track.track_type} {track.codec}){cadence_info} — {len(segments)} segments ({len(segments) - 1} coupures, fondu {config.crossfade_ms} ms) :"
                )
                for line in shown.summary_lines():
                    log("INFO", f"  • {line}")
            else:
                shift = segments[0].shift_ms if segments else 0.0
                log(
                    "INFO",
                    f"Synchronisation physique (réécriture exacte) : piste #{mapped.stream_index} "
                    f"({track.track_type} {track.codec}){cadence_info} — décalage {shift:+.1f} ms"
                )
        if isinstance(command, PhysicalNativeStep):
            output = _prepare_bitmap(command, mapped, ffmpeg, ffprobe, root, cancel_cb, empty_subtitle_artifact,
                                     log=log)
            if output == command.output:  # départ de l'artefact rendu au muxage FFmpeg (comme l'audio)
                payload = probe_timestamp_payload(output, ffprobe, cancel_cb=cancel_cb)
                fmt = payload.get("format")
                timestamp_offsets[output] = timestamp_seconds(fmt.get("start_time")) if isinstance(fmt, dict) else 0.0
        else:
            run(command, "physical-sync")
        if mapped.track.track_type == "audio":
            payload = probe_timestamp_payload(output, ffprobe, cancel_cb=cancel_cb)
            fmt = payload.get("format")
            timestamp_offsets[output] = timestamp_seconds(fmt.get("start_time")) if isinstance(fmt, dict) else 0.0
        if mapped.track.track_type == "subtitle" and not isinstance(command, PhysicalNativeStep):
            # Reste de l'origine que FFmpeg retire d'une extraction sans -copyts : chronologie de la piste préparée
            # inchangée.
            base, origin = subtitle_origins.get((Path(mapped.source_path), int(mapped.stream_index)), (0.0, 0.0))
            origin_ms = (origin - base) * 1000
            shift_file(output, output, calibration.translated(origin_ms), edits=mapped.track.subtitle_edits,
                       origin_ms=origin_ms, warn=None if log is None else (lambda text: log("WARN", text)))
            if not _subtitle_has_events(output):
                if empty_subtitle_artifact is None:
                    raise EmptySubtitleRewrite(
                        f"Synchronisation physique : le recalage retire tous les événements du sous-titre "
                        f"#{mapped.stream_index}.")
                output = empty_subtitle_artifact(mapped)
        restored_ms = restored.get(output, 0)
        # Origine rendue : décalage d'assemblage, jamais une synchro à réécrire une seconde fois.
        track = replace(mapped.track, mkv_tid=0, time_shift_ms=restored_ms, sync_rewrite_label="",
                        sync_rewrite_mode=SYNC_REWRITE_MODE_OFFSET if restored_ms else "",
                        sync_calibration=None, subtitle_edits=None, is_new=False, orig_codec=mapped.track.codec)
        if isinstance(command, PhysicalNativeStep) and command.convert:  # piste texte désormais (OCR)
            track = replace(track, codec="subrip", orig_codec="subrip", subtitle_convert="")
        source_index = max(s.file_index for s in sources) + 1
        origin = next(s for s in config.sources if s.file_index == mapped.source_file_index)
        # UID de sortie stable d'une exécution à l'autre : identité de la source d'origine (artefact P7, flux), sinon
        # contenu de l'intermédiaire (écrit en bitexact).
        key = origin.stream_keys.get(int(mapped.stream_index), mapped.stream_index)
        sources.append(SourceInput(output, source_index, [track], origin_identity=(
            f"{origin.origin_identity}:physical:{key}" if origin.origin_identity else "")))
        for index, item in enumerate(order):
            if item[0] == mapped.source_file_index and item[1] == mapped.stream_index and (len(item) < 3 or item[2] == track.entry_id):
                order[index] = (source_index, 0, track.entry_id)
    if kept:
        if log is not None:
            for (_index, _entry), shift in kept.items():
                log("INFO", f"Synchronisation physique : sous-titre image décalé de {shift:+d} ms par l'assemblage.")
        sources = [replace(source, tracks=[
            replace(track, time_shift_ms=kept[(source.file_index, track.entry_id)], sync_calibration=None,
                    sync_rewrite_mode=SYNC_REWRITE_MODE_OFFSET)
            if (source.file_index, track.entry_id) in kept else track
            for track in source.tracks]) for source in sources]
    return replace(config, sources=sources, track_order=order, sync_mode="container", sync_calibrations={},
                   input_timestamp_offsets=timestamp_offsets)
