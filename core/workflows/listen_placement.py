"""Place d'une piste dans la sortie, pour l'écoute du Synchro Studio (aucune écriture).

:class:`ListenResolver` prend les décisions du lancement (backend, préparation physique, réécriture, refus) par les
fonctions mêmes du muxage et rend une :class:`ListenPlacement` : calibration de la piste vers la sortie.
"""
from __future__ import annotations

import json
import math
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, TypeVar

from core.bluray import ffprobe_input_args
from core.runner import TaskCancelledError
from core.subprocess_utils import run_cancellable_capture, subprocess_text_kwargs
from core.subtitles.cue_edits import CuePlan
from core.workflows.common.audio_timestamps import (
    audio_source_origin,
    common_timestamp_origin,
    ffmpeg_input_origin,
    file_identity,
    is_discontinuous_format,
    probe_origin_payload,
)
from core.workflows.common.sync_rewrite import (
    BITMAP_REWRITE_SUBTITLE_CODECS,
    REWRITE_COPY_TRIM,
    SyncRewriteService,
    normalized_rewrite_codec,
    requested_audio_reencode,
)
from core.workflows.physical_sync import preparation_commands, track_calibration
from core.workflows.remux_mapping import MappedTrack, resolve_mapped_tracks, track_order_parts
from core.workflows.remux_models import RemuxConfig, RemuxError, TrackEntry
from core.workflows.remux_plan import MATROSKA_EXTENSIONS, select_mux_backend
from core.workflows.remux_sync_rewrite import (
    SyncRewriteIntent,
    SyncRewriteSettings,
    decide_sync_rewrite,
    plan_sync_rewrites,
)
from core.workflows.remux_validation import track_order_errors
from core.workflows.sync_audio_window import WindowTrack
from core.workflows.sync_calibration import SyncCalibration, SyncSegment
from core.workflows.sync_ownership import output_position, position_config

_T = TypeVar("_T")

#: Piste d'un plan : (rang de la source, identifiant de la ligne).
TrackKey = tuple[int, str]

#: Paquets lus (s) à partir de la coupe : au moins un point d'accès TrueHD (espacés de moins de 0,2 s).
_PACKET_SPAN_S = 2.0


@dataclass(frozen=True)
class ListenPlan:
    """Sortie du remux si la synchro affichée était validée : configuration détachée (pistes de toutes les sources,
    ordre de sortie) et réglages de la réécriture.

    ``absolute`` : axe du studio = axe de sortie. ``target`` / ``reference`` : pistes du studio. ``follows`` : pistes
    audio que tout réglage de la cible déplace avec elle."""

    config: RemuxConfig
    settings: SyncRewriteSettings = field(default_factory=SyncRewriteSettings)
    absolute: bool = False
    target: TrackKey | None = None
    reference: TrackKey | None = None
    follows: frozenset[TrackKey] = frozenset()

    def track(self, key: TrackKey) -> tuple[Path, TrackEntry]:
        """Fichier et piste désignés ; ``KeyError`` si elle n'est plus dans le plan."""
        for source in self.config.sources:
            if source.file_index == key[0]:
                for track in source.tracks:
                    if track.entry_id == key[1]:
                        return Path(source.path), track
        raise KeyError(key)

    def retained(self, key: TrackKey) -> bool:
        """Piste présente dans la sortie."""
        stream = int(self.track(key)[1].mkv_tid)
        return any((source, entry_id or index) == (key[0], key[1] if entry_id else stream) for source, index, entry_id
                   in map(track_order_parts, position_config(self.config).track_order))

    def with_cues(self, plan: CuePlan) -> ListenPlan:
        """Même sortie, répliques de la cible écrites d'après ``plan``."""
        def edited(track: TrackEntry) -> TrackEntry:
            return replace(track, subtitle_edits=plan.edits or None, subtitle_convert="srt" if plan.converted else "",
                           subtitle_corrections=dict(plan.corrections) if plan.converted else {})

        sources = [replace(source, tracks=[edited(track) if (source.file_index, track.entry_id) == self.target else track
                                           for track in source.tracks]) for source in self.config.sources]
        return replace(self, config=replace(self.config, sources=sources))

    def has(self, key: TrackKey | None) -> bool:
        return key is not None and any(source.file_index == key[0] and track.entry_id == key[1]
                                       for source in self.config.sources for track in source.tracks)

    def position(self, key: TrackKey) -> SyncCalibration | None:
        """Synchro prévue de la piste dans la sortie ; ``None`` : piste absente, ou route qui la refuse."""
        if not self.has(key):
            return None
        try:
            return output_position(position_config(self.config), self.track(key)[1], key[0])
        except RemuxError:
            return None

    def first_video(self) -> TrackKey | None:
        """Première vidéo de la sortie (ordre de sortie), ``None`` sans vidéo."""
        for source, index, entry_id in map(track_order_parts, position_config(self.config).track_order):
            for item in self.config.sources:
                if item.file_index != source:
                    continue
                for track in item.tracks:
                    if track.track_type == "video" and (track.entry_id == entry_id if entry_id
                                                        else int(track.mkv_tid) == index):
                        return source, track.entry_id
        return None

    def with_track(self, key: TrackKey) -> RemuxConfig:
        """Configuration dont la sortie contient la piste (ajoutée à la fin si elle n'est pas conservée)."""
        config = position_config(self.config)
        if self.retained(key):
            return config
        _path, track = self.track(key)
        return replace(config, track_order=[*config.track_order, (key[0], int(track.mkv_tid), key[1])])


@dataclass(frozen=True)
class ListenPlacement:
    """Place d'une piste dans la sortie : ``calibration`` de son axe de lecture (celui du studio et de sa mesure) vers
    la sortie (ms). ``audio`` : piste à décoder. ``draft`` : motif du refus au lancement. ``drops_before_zero`` : un sous-titre commencé avant zéro est écarté en
    entier par la route (image recopiée : VobSub, ou PGS hors assemblage natif)."""

    calibration: SyncCalibration
    audio: WindowTrack | None = None
    crossfade_ms: float = 80
    draft: str = ""
    drops_before_zero: bool = False

    def output_ms(self, view_ms: float) -> tuple[float, bool]:
        """(instant de sortie d'un instant de la piste, vrai s'il est joué) ; retiré : reprise qui suit, faux."""
        piece = next(iter(self.calibration.source_intervals(view_ms, math.inf)), None)
        if piece is None:
            return 0.0, False
        return piece[0], abs(piece[2] - view_ms) < 0.5

    def view_ms(self, output_ms: float) -> float:
        """Instant de la piste entendu à ``output_ms`` ; dans un silence, dernier instant joué (0 avant le premier)."""
        ratio = self.calibration.cadence_mismatch.time_stretch_ratio if self.calibration.cadence_mismatch else 1.0
        heard = 0.0
        for start, stop, index in self.calibration.output_ranges():
            if output_ms < start:
                break
            shift = self.calibration.segments[index].shift_ms
            heard = (min(output_ms, stop) - shift) / ratio
        return max(0.0, heard)

    def shown(self, start_ms: float, end_ms: float) -> list[tuple[float, float]]:
        """Plages de sortie où une réplique (axe du studio) est affichée ; commencée avant zéro sur une route qui
        l'écarte : aucune."""
        pieces = list(self.calibration.source_intervals(start_ms, end_ms))
        if self.drops_before_zero and pieces and pieces[0][2] > start_ms + 1e-6:
            return []
        return [(low, high) for low, high, _source in pieces]


class ListenResolver:
    """Place des pistes d'un plan d'écoute, sondes mémorisées (fichier inchangé). À appeler hors du fil de
    l'interface ; ``cancel_cb`` interrompt la sonde en cours."""

    def __init__(self, ffmpeg: str, ffprobe: str) -> None:
        self._ffmpeg = str(ffmpeg)
        self.ffprobe = str(ffprobe)
        self._cache: dict[tuple[object, ...], Any] = {}

    # ----- sondes -----

    def _stamp(self, path: Path) -> tuple[object, ...]:
        try:
            stat = path.stat()
            return (*file_identity(path), stat.st_size, stat.st_mtime_ns)
        except OSError:
            return (str(path),)

    def _cached(self, key: tuple[object, ...], compute: Callable[[], _T]) -> _T:
        if key not in self._cache:
            self._cache[key] = compute()
        return self._cache[key]

    def _native(self, config: RemuxConfig) -> bool:
        """Assemblage natif retenu (contrôle des capacités : métadonnées des sources relues, d'où la mémoire)."""
        key = ("backend", repr(asdict(replace(config, hybrid_sync=None))),  # tous les champs, même hors repr
               *(self._stamp(Path(source.path)) for source in config.sources))
        return self._cached(key, lambda: select_mux_backend(config).selected == "native")

    def _payload(self, path: Path, cancel_cb: Callable[[], bool] | None) -> Mapping[str, object]:
        return self._cached(("origin", *self._stamp(path)),
                            lambda: probe_origin_payload(path, self.ffprobe, cancel_cb=cancel_cb))

    def _first_packet_s(self, path: Path, stream: int, at_s: float, *, keyed: bool,
                        cancel_cb: Callable[[], bool] | None) -> float | None:
        """Horodatage brut (s) du premier paquet gardé par une coupe à ``at_s``. ``keyed`` : copie FFmpeg, qui
        commence à un point d'accès ; sinon assemblage natif (horodatages arrondis à la milliseconde)."""
        def check_cancelled() -> None:
            if cancel_cb is not None and cancel_cb():
                raise TaskCancelledError()

        def probe() -> float | None:
            command = [self.ffprobe, "-v", "error", "-select_streams", str(stream), "-show_entries",
                       "packet=pts_time,flags", "-read_intervals",
                       f"{max(0.0, at_s - 0.5):.6f}%{at_s + _PACKET_SPAN_S:.6f}", "-of", "json", *ffprobe_input_args(path)]
            try:
                result = run_cancellable_capture(command, cancel_cb=cancel_cb, check_cancelled=check_cancelled,
                                                 check=True, timeout=60, **subprocess_text_kwargs())
                packets = json.loads(result.stdout).get("packets") or []
                times = [float(packet["pts_time"]) for packet in packets
                         if packet.get("pts_time") not in (None, "", "N/A")
                         and (not keyed or "K" in str(packet.get("flags") or ""))]
            except (OSError, subprocess.SubprocessError, ValueError, AttributeError) as exc:
                raise RemuxError(f"Paquets audio illisibles : {path.name}") from exc
            return min((time for time in times if time >= at_s - (2e-6 if keyed else 5e-4)), default=None)

        return self._cached(("packet", *self._stamp(path), stream, round(at_s, 6), keyed), probe)

    # ----- axes -----

    def _origin_s(self, payload: Mapping[str, object], streams: Sequence[int]) -> float:
        """Origine retirée par une lecture FFmpeg des flux donnés, pré-roll exclu."""
        if is_discontinuous_format(payload):
            return ffmpeg_input_origin(payload, streams, ffmpeg=self._ffmpeg)
        return common_timestamp_origin(payload)

    def _audio(self, path: Path, stream: int, payload: Mapping[str, object]) -> WindowTrack:
        """Piste à décoder sur l'axe de sa mesure, celui de la réécriture et de la préparation physique
        (:func:`audio_source_origin`)."""
        streams = payload.get("streams")
        rate = next((int(item["sample_rate"]) for item in (streams if isinstance(streams, list) else [])
                     if isinstance(item, dict) and str(item.get("index")) == str(stream)
                     and str(item.get("sample_rate") or "").isdigit()), 0)
        if rate <= 0:
            raise RemuxError(f"Débit d'échantillonnage inconnu : piste #{stream} de {path.name}.")
        return WindowTrack(path, stream, rate, audio_source_origin(path, payload, stream, ffmpeg=self._ffmpeg))

    # ----- placement -----

    def refusal(self, plan: ListenPlan, *, cancel_cb: Callable[[], bool] | None = None) -> str:
        """Motif pour lequel le lancement de la sortie prévue serait refusé (synchro de n'importe laquelle de ses
        pistes, codecs jugés comme l'exécution les lira) ; vide sinon. Réécritures décidées comme au lancement."""
        from core.workflows.remux_bluray_dovi import readable_projection

        try:
            config = readable_projection(position_config(plan.config))
            if errors := track_order_errors(config, track_order_parts=track_order_parts):
                return errors[0]
            native = self._native(config)
            if config.sync_mode == "physical":
                preparation_commands(config, Path("."), self._ffmpeg, kept_offsets={}, native=native)
            else:
                for intent in plan_sync_rewrites(config, resolve_mapped_tracks(config), plan.settings)[1]:
                    self._decision(intent, plan.settings, native, cancel_cb)
        except RemuxError as exc:
            return str(exc)
        return ""

    def place(self, plan: ListenPlan, key: TrackKey, *,
              cancel_cb: Callable[[], bool] | None = None) -> ListenPlacement:
        """Place de la piste dans la sortie du plan (ajoutée à la sortie si elle n'est pas conservée)."""
        from core.workflows.remux_bluray_dovi import readable_projection

        config = readable_projection(plan.with_track(key))
        mapped_tracks = resolve_mapped_tracks(config)
        index, mapped = next((index, item) for index, item in enumerate(mapped_tracks)
                             if (item.source_file_index, item.track.entry_id) == key)
        path, stream = Path(mapped.source_path), int(mapped.stream_index)
        payload = self._payload(path, cancel_cb)
        audio = self._audio(path, stream, payload) if mapped.track.track_type == "audio" else None
        native = self._native(config)
        try:
            rewritten, offset_ms, trimmed = (
                self._physical(config, mapped_tracks, index, native) if config.sync_mode == "physical"
                else self._container(config, mapped, plan.settings, native, cancel_cb))
        except RemuxError as exc:
            # Brouillon : rendu directement depuis la calibration, aucune route de sortie ne l'accepte.
            return ListenPlacement(track_calibration(config, mapped), audio, config.crossfade_ms, str(exc))
        if rewritten is not None:
            return ListenPlacement(rewritten, audio, config.crossfade_ms)
        calibration = self._copied(config, mapped_tracks, mapped, payload, offset_ms, native=native, trimmed=trimmed,
                                   apart=lambda item: self._apart(config, mapped_tracks, item, plan.settings, native,
                                                                  cancel_cb),
                                   cancel_cb=cancel_cb)
        codec = normalized_rewrite_codec(mapped.track.orig_codec or mapped.track.codec)
        # Image recopiée : l'assemblage natif reprend à zéro un PGS commencé avant ; tout autre cas l'écarte.
        drops = (mapped.track.track_type == "subtitle" and codec in BITMAP_REWRITE_SUBTITLE_CODECS
                 and not (native and codec == "hdmv_pgs_subtitle"))
        return ListenPlacement(calibration, audio, 0, drops_before_zero=drops)

    def video(self, plan: ListenPlan, *, cancel_cb: Callable[[], bool] | None = None) -> Any:
        """Première vidéo de la sortie prévue (:class:`core.workflows.listen_video.ListenVideo`), placée comme le muxage
        la placera ; ``None`` sans vidéo."""
        from core.workflows.listen_video import ListenVideo, probe_video_geometry
        from core.workflows.remux_bluray_dovi import readable_projection

        key = plan.first_video()
        if key is None:
            return None
        placement = self.place(plan, key, cancel_cb=cancel_cb)
        mapped = next(item for item in resolve_mapped_tracks(readable_projection(plan.with_track(key)))
                      if (item.source_file_index, item.track.entry_id) == key)
        path, stream = Path(mapped.source_path), int(mapped.stream_index)
        payload = self._payload(path, cancel_cb)
        width, height, sar, hdr = self._cached(("video", *self._stamp(path), stream), lambda: probe_video_geometry(
            path, stream, self.ffprobe, cancel_cb=cancel_cb))
        fmt = payload.get("format")
        try:
            seek_origin_s = float(fmt.get("start_time") or 0.0) if isinstance(fmt, dict) else 0.0
        except (TypeError, ValueError):
            seek_origin_s = 0.0
        return ListenVideo(path, stream, placement, self._origin_s(payload, [stream]), seek_origin_s, width, height,
                           sar, hdr, late_seek=is_discontinuous_format(payload))

    def video_frame(self, video: Any, raw_s: float, *, cancel_cb: Callable[[], bool] | None = None) -> Any:
        """Image de ``video`` affichée à l'horodatage brut ``raw_s`` (:func:`core.workflows.listen_video.displayed_frame`),
        mémorisée."""
        from core.workflows.listen_video import displayed_frame

        return self._cached(("frame", *self._stamp(video.path), video.stream, round(raw_s, 6)), lambda: displayed_frame(
            video.path, video.stream, raw_s, self.ffprobe, late_seek=video.late_seek, cancel_cb=cancel_cb))

    def _physical(self, config: RemuxConfig, mapped_tracks: Sequence[MappedTrack], index: int,
                  native: bool) -> tuple[SyncCalibration | None, int, bool]:
        """Préparation physique : (recalage appliqué, décalage conteneur sinon, coupe de paquets) ; ses refus."""
        kept: dict[tuple[int, str], int] = {}
        prepared = preparation_commands(config, Path("."), self._ffmpeg, kept_offsets=kept, native=native, only=index)
        if prepared:
            return prepared[0][3], 0, False
        mapped = mapped_tracks[index]
        return None, kept.get((mapped.source_file_index, mapped.track.entry_id), int(mapped.track.time_shift_ms or 0)), False

    def _container(self, config: RemuxConfig, mapped: MappedTrack, settings: SyncRewriteSettings, native: bool,
                   cancel_cb: Callable[[], bool] | None) -> tuple[SyncCalibration | None, int, bool]:
        """Réécriture en conteneur : même retour, décision après sonde."""
        (resolved,), intents = plan_sync_rewrites(config, [mapped], settings)
        offset_ms = int(resolved.track.time_shift_ms or 0)
        if not intents:
            return None, offset_ms, False
        intent = intents[0]
        decision = self._decision(intent, settings, native, cancel_cb)
        if decision is None:
            return None, offset_ms, False
        if getattr(decision, "strategy", "") == REWRITE_COPY_TRIM:
            # Playlist reconstituée en Matroska : l'assemblage natif y garde le décalage simple.
            return None, offset_ms, not (native and self._reconstituted(config, mapped))
        return intent.calibration or SyncCalibration.linear(offset_ms), 0, False

    def _decision(self, intent: SyncRewriteIntent, settings: SyncRewriteSettings, native: bool,
                  cancel_cb: Callable[[], bool] | None) -> Any:
        """Décision de réécriture du lancement (sonde de la source), mémorisée ; ses refus."""
        service = SyncRewriteService(ffmpeg_bin=self._ffmpeg, ffprobe_bin=self.ffprobe,
                                     advanced_audio_enabled=settings.advanced_audio,
                                     audio_bitrate_per_channel=dict(settings.audio_bitrates))
        # Rang dans la liste des pistes sans effet sur la décision : même clé pour la piste seule et pour la sortie.
        key = ("decision", *self._stamp(Path(intent.mapped_track.source_path)), repr(replace(intent, index=0)),
               repr(settings), native)

        def decide() -> Any:
            try:
                return decide_sync_rewrite(intent, service=service, native=native, cancel_cb=cancel_cb)
            except RemuxError as exc:  # refus mémorisé comme une décision : sonde faite une fois
                return exc

        decision = self._cached(key, decide)
        if isinstance(decision, RemuxError):
            raise decision.with_traceback(None)
        return decision

    def _apart(self, config: RemuxConfig, mapped_tracks: Sequence[MappedTrack], index: int,
               settings: SyncRewriteSettings, native: bool, cancel_cb: Callable[[], bool] | None) -> bool:
        """Piste lue hors de l'entrée commune de sa source : préparée, réécrite ou coupée à part (refusée : comme si le
        lancement l'acceptait), ou décalée (entrée à elle en muxage FFmpeg, placée de même par l'assemblage natif)."""
        mapped = mapped_tracks[index]
        try:
            if config.sync_mode == "physical":
                rewritten, offset_ms, trimmed = self._physical(config, mapped_tracks, index, native)
            else:
                rewritten, offset_ms, trimmed = self._container(config, mapped, settings, native, cancel_cb)
        except RemuxError:
            return mapped.track.track_type in {"audio", "subtitle"}
        return rewritten is not None or trimmed or bool(offset_ms)

    @staticmethod
    def _reconstituted(config: RemuxConfig, mapped: MappedTrack) -> bool:
        """Piste lue dans l'artefact Matroska d'une playlist Blu-ray Dolby Vision (chronologie de la playlist)."""
        from core.workflows.remux_bluray_dovi import bluray_dovi_video_positions, plan_playlists, playlist_key

        if not bluray_dovi_video_positions(config):
            return False
        return playlist_key(mapped.source_path) in {playlist_key(item.source) for item in plan_playlists(config)}

    def _copied(self, config: RemuxConfig, mapped_tracks: Sequence[MappedTrack], mapped: MappedTrack,
                payload: Mapping[str, object], offset_ms: int, *, native: bool, trimmed: bool,
                apart: Callable[[int], bool], cancel_cb: Callable[[], bool] | None) -> SyncCalibration:
        """Piste copiée : décalage vers la sortie depuis son axe de lecture."""
        path, stream = Path(mapped.source_path), int(mapped.stream_index)
        audio = mapped.track.track_type == "audio"
        axis_s = (audio_source_origin(path, payload, stream, ffmpeg=self._ffmpeg) if audio
                  else self._origin_s(payload, [stream]))
        if trimmed:
            # Coupe demandée sur la piste lue seule (son propre départ retiré), premier paquet gardé remis à zéro.
            wanted_s = self._origin_s(payload, [stream]) - offset_ms / 1000
            kept_s = self._first_packet_s(path, stream, wanted_s, keyed=True, cancel_cb=cancel_cb)
            return self._from_packet(axis_s, wanted_s if kept_s is None else kept_s, 0.0)
        if path.suffix.lower() in MATROSKA_EXTENSIONS or self._reconstituted(config, mapped):
            mux_s = common_timestamp_origin(payload)
        else:
            # Flux lus par la même entrée que la piste ; une piste décalée a son entrée à elle (assemblage natif : même
            # placement, ``remux_backend.placed_like_ffmpeg``).
            read = [int(item.stream_index) for index, item in enumerate(mapped_tracks)
                    if item.source_file_index == mapped.source_file_index
                    and (item is mapped or not is_discontinuous_format(payload) or not apart(index))]
            mux_s = self._origin_s(payload, [stream] if offset_ms else read)
        shift_ms = offset_ms + (axis_s - mux_s) * 1000
        if not (audio and shift_ms < 0) or requested_audio_reencode(mapped.track):
            return SyncCalibration.linear(shift_ms)
        kept_s = self._first_packet_s(path, stream, axis_s - shift_ms / 1000, keyed=not native, cancel_cb=cancel_cb)
        if kept_s is None:
            return SyncCalibration.linear(shift_ms)
        return self._from_packet(axis_s, kept_s, (kept_s - axis_s) * 1000 + shift_ms)

    @staticmethod
    def _from_packet(axis_s: float, kept_s: float, output_ms: float) -> SyncCalibration:
        """Piste qui commence au paquet ``kept_s`` (brut, s), placé à ``output_ms`` : rien de ce qui précède n'est
        joué."""
        start_ms = max(0.0, (kept_s - axis_s) * 1000)
        shift_ms = output_ms - start_ms
        if start_ms <= 0:
            return SyncCalibration.linear(shift_ms)
        return SyncCalibration(segments=(SyncSegment(0.0, -start_ms), SyncSegment(start_ms, shift_ms)))


__all__ = ["ListenPlacement", "ListenPlan", "ListenResolver", "TrackKey"]
