"""Assemblage final Matroska natif des workflows encode (lot 2).

Les services de préparation matérialisent les pistes vidéo (artefacts MKV
NVEncC/multi-vidéo/encode découpé) et audio (encodage isolé) ; ce module
compile ensuite le contrat partagé :class:`MatroskaAssemblyPlan` et écrit la
sortie via le writer natif — commit atomique, validation sémantique interne
puis ffprobe en second validateur, sans aucun post-patch conteneur.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field, is_dataclass, replace
from pathlib import Path
from collections.abc import Iterable
from typing import Any, Callable, Literal, Mapping

from core.bluray import append_ffmpeg_input_args, ffprobe_input_args
from core.file_types import RAW_VIDEO_SUFFIXES
from core.runner import TaskCancelledError, TaskSignals
from core.workflows.common.validation_override import ValidationOverride, accept_validation_override, validate_final_output
from core.subprocess_utils import subprocess_text_kwargs
from core.subtitle_codec import plan_subtitle_codec
from core.workdir import remove_path
from core.workflows.common.ffmpeg_runtime import ffmpeg_progress_args
from core.workflows.common.audio_timestamps import (
    DiscontinuousCopy,
    MatroskaInputOrigin,
    audio_source_origin,
    discontinuous_copy,
    ffmpeg_input_origin,
    file_identity,
    is_discontinuous_format,
    matroska_input_origin,
    probe_origin_payload,
    produced_stream,
)
from core.workflows.common.metadata import matroska_video_tag_args
from core.workflows.common.sync_rewrite import (
    EmptySubtitleRewrite,
    REWRITE_AUDIO_CODECS,
    SYNC_REWRITE_MODE_OFFSET,
    SyncRewriteService,
    sync_rewrite_output_token,
)
from core.workflows.encode.domain.codecs import audio_codec_args, needs_ac3_51_downmix
from core.workflows.encode.models import (
    AudioTrackSettings,
    EncodeConfig,
    EncodeError,
    normalize_audio_bitrate_kbps,
)
from core.workflows.encode.output_contract import dovi_record_video_indexes
from core.matroska.assembly import (
    MatroskaAssemblyPlan,
    MatroskaAssemblyTrack,
    MatroskaTrackFlags,
    assembly_output_contract,
    compile_assembly_plan,
)
from core.matroska.hevc.access_units import HevcStreamCancelled
from core.matroska.hevc.static_hdr import track_static_hdr
from core.matroska.mux_plan import deterministic_source_identity
from core.matroska.validation import MatroskaPacketValidation, validate_matroska_output
from core.matroska.reader import MatroskaReader
from core.matroska.progress import native_mux_progress_callback
from core.matroska.writer import (
    MatroskaWriteCancelled,
    MatroskaWriter,
)
from core.workflows.encode.planning.offsets import (
    track_time_offset_calibration_lookup,
    subtitle_conversion_lookup,
    track_time_offset_lookup,
    track_time_offset_mode_lookup,
)
from core.workflows.encode.planning.sources import resolve_source_layout
from core.workflows.encode.planning.plan_models import PlannedTrackMetadata
from core.workflows.encode.planning.track_metadata import looks_like_matroska, resolve_track_metadata
from core.workflows.encode.runtime.video_preparation import raw_source_rate_args
from core.workflows.remux_plan import MATROSKA_EXTENSIONS
from core.workflows.common.ffmpeg_runtime import matroska_output_args
from core.matroska.validation import interleave_warning_lines, mux_track_labels
from core.workflows.common.native_stream_inputs import (
    StreamArtifacts,
    StreamInputs,
    StreamTrackSpec,
    is_streamable_source,
)


#: Type Matroska « subtitle » dans les TrackEntry natifs.
_SUBTITLE_TRACK_TYPE = 17


@dataclass(frozen=True)
class NativeVideoArtifactRef:
    """Artefact vidéo Matroska prêt pour l'assemblage final."""

    path: Path
    track_index: int = 0
    offset_ms: int = 0
    #: Piste produite par l'encodeur (jamais une copie) : le HDR10 statique de son flux (SEI MDCV / CLL)
    #: est posé dans l'élément Colour de sortie, que l'encodeur n'écrit pas quand ses images arrivent
    #: sans métadonnées (pipe y4m du moteur MVO, side data retirée).
    reencoded: bool = False
    #: Source dont la piste est tirée : vidéo copiée lue sur la chronologie brute de cette source (départ retiré, sauf
    #: artefact P7), vidéo réencodée déjà recalée sur son départ par FFmpeg (départ rendu pour un artefact P7, qui
    #: garde la chronologie de sa playlist). ``None`` : ``path`` pour une copie, aucune pour une vidéo réencodée.
    timeline_source: Path | None = None
    #: Flux de la vidéo (réencodée ou copie patchée) dans ``timeline_source`` : placement comme la commande FFmpeg directe.
    source_stream_index: int | None = None
    #: Lecteur de ``path`` à la place du fichier seul (:class:`InjectedReader` : métadonnées insérées à la lecture).
    reader: MatroskaReader | None = None


@dataclass(frozen=True)
class NativeEncodePreparation:
    """Artefacts nécessaires à un assemblage final Matroska natif.

    Une piste copiée depuis MP4/MOV/TS ne peut pas être lue directement par
    :class:`MatroskaReader`.  Chaque source non Matroska est donc remballée
    *une seule fois* en MKV, limitée aux flux réellement utilisés (vidéo
    copiée, audio copié, sous-titres, porteur de métadonnées).  Ce n'est pas
    un mux final FFmpeg : le writer interne reste l'unique producteur de la
    sortie demandée.
    """

    #: (source, index ffprobe) → (artefact MKV, position de piste dans l'artefact).
    track_artifacts: dict[tuple[Path, int], tuple[Path, int]] = field(default_factory=dict)
    container_artifacts: dict[Path, Path] = field(default_factory=dict)
    resolved_subtitles: tuple[tuple[Path, int], ...] = ()
    subtitles_prepared: bool = False
    cleanup_paths: tuple[Path, ...] = ()
    #: Pistes lues en flux (sources ISO BMFF) : producteur démarré au premier besoin.
    stream_specs: dict[tuple[Path, int], StreamTrackSpec] = field(default_factory=dict)
    context_specs: dict[Path, StreamTrackSpec] = field(default_factory=dict)
    streams: StreamArtifacts | None = None

    def _stream_spec(self, source: Path, stream_index: int) -> StreamTrackSpec | None:
        if self.streams is None:
            return None
        return self.stream_specs.get((Path(source), int(stream_index)))

    def artifact_for_track(self, source: Path, stream_index: int) -> tuple[Path, int]:
        """Artefact lisible et position de piste ; une source Matroska se lit telle quelle."""
        key = (Path(source), int(stream_index))
        spec = self._stream_spec(*key)
        if spec is not None and self.streams is not None:
            return self.streams.route(spec)
        return self.track_artifacts.get(key, key)

    def declare_routes(self, keys: Iterable[tuple[Path, int]]) -> None:
        """Pistes lues par l'assemblage : celles d'une même source partagent un producteur."""
        if self.streams is None:
            return
        self.streams.declare(
            spec for key in keys if (spec := self._stream_spec(*key)) is not None
        )

    def metadata_for_track(self, source: Path, stream_index: int) -> tuple[Path, int]:
        """TrackEntry lisible d'une piste sans la faire lire (en flux : en-tête seul)."""
        spec = self._stream_spec(source, stream_index)
        if spec is not None and self.streams is not None:
            return self.streams.metadata(spec)
        return self.artifact_for_track(source, stream_index)

    def rewrite_input_for_track(self, source: Path, stream_index: int) -> tuple[Path, int]:
        """Entrée d'une réécriture FFmpeg : source d'origine pour une piste en flux, sinon artefact."""
        key = (Path(source), int(stream_index))
        if self._stream_spec(*key) is not None:
            return key
        return self.artifact_for_track(*key)

    def artifact_for_container(self, source: Path) -> Path:
        spec = self.context_specs.get(Path(source)) if self.streams is not None else None
        if spec is not None and self.streams is not None:
            return self.streams.context(spec)
        return self.container_artifacts.get(Path(source), Path(source))

    def track_tag_artifacts_for_container(self, source: Path) -> list[Path]:
        """En-têtes en flux d'une source : seuls leurs tags de pistes sont copiés."""
        if self.streams is not None and Path(source) in self.context_specs:
            return self.streams.route_headers(source)
        return []


@dataclass(frozen=True)
class NativeSyncRewrites:
    """Pistes audio/sous-titres réécrites (sync réelle) : décalage intégré aux paquets."""

    #: index de piste audio de la config → artefact MKV mono-piste réécrit.
    audio: dict[int, Path] = field(default_factory=dict)
    #: (source, index) du sous-titre → artefact MKV mono-piste réécrit.
    subtitles: dict[tuple[Path, int], Path] = field(default_factory=dict)


@dataclass(frozen=True)
class ProbedStream:
    """Flux d'une source vu par ffprobe."""

    codec_type: str
    codec_name: str
    attached_pic: bool = False


def _is_matroska(path: Path) -> bool:
    return path.suffix.lower() in MATROSKA_EXTENSIONS


def _is_raw_video(path: Path) -> bool:
    """Flux élémentaire : ni chapitres ni balises à reprendre, jamais source de contexte."""
    return path.suffix.lower() in RAW_VIDEO_SUFFIXES


def _offset_ms(config: EncodeConfig, track_type: str, source: Path, stream_index: int) -> int:
    """Return the final-mux offset for one logical output track.

    The video runners already materialise their own offset in
    ``NativeVideoArtifactRef``.  Audio and subtitle tracks reach this module
    unchanged, so applying their offset here keeps a native mux from silently
    losing the setting.
    """
    source = Path(source)
    for offset in config.track_time_offsets:
        if (
            str(offset.track_type) == track_type
            and Path(offset.source_path) == source
            and int(offset.stream_index) == int(stream_index)
        ):
            return int(offset.offset_ms or 0)
    return 0


#: Dépôt d'une piste produite à part par sa route, rapporté à l'axe de son flux lu seul : son réencodé sur cet axe
#: (``own``), vidéo réencodée au départ du flux moins celui du format (``format``), copie patchée à son PTS brut (``raw``).
ProducedDeposit = Literal["own", "format", "raw"]


def discontinuous_copy_shifts(
    preparation: NativeEncodePreparation, tracks: Iterable[tuple[Path, int, int]], *, ffmpeg_bin: str,
    ffprobe_bin: str, subtitles: Iterable[tuple[Path, int, int]] = (),
    produced: Iterable[tuple[Path, int, int, ProducedDeposit]] = (), video_sources: Iterable[Path] = (),
    cancel_cb: Callable[[], bool] | None = None,
) -> tuple[dict[tuple[Path, int, str], int], int]:
    """Pistes d'une source à discontinuités (TS) lues dans sa copie Matroska (``tracks`` : vidéo et son, source, flux,
    décalage ; ``subtitles``) ou produites à part (``produced`` : son ou vidéo, avec leur dépôt :data:`ProducedDeposit`)
    placées comme la commande FFmpeg directe les lit (:class:`~core.workflows.common.audio_timestamps.DiscontinuousCopy`) :
    décalage (ns) par (source, flux, ``copy`` ou dépôt), et avance (ns) de toute la sortie quand une piste non avancée
    passerait sous zéro (sous-titre antérieur au départ du format, que FFmpeg garde par ``avoid_negative_ts``). Piste
    décalée : entrée à elle (axe de sa mesure). Sinon entrée de sa source, dont FFmpeg isole les sous-titres hors de la
    source de la vidéo (``video_sources``, ``plan_isolated_subtitle_inputs``) : origine des seuls flux non décalés de
    cette entrée, vidéo réencodée comprise ; source sans écart possible : inchangée."""
    copies: dict[Path, tuple[Path, dict[int, int]]] = {}
    for (source, index), (artifact, position) in preparation.track_artifacts.items():
        if Path(artifact) != Path(source):
            copies.setdefault(Path(artifact), (Path(source), {}))[1][int(index)] = int(position)
    with_video = {Path(source) for source in video_sources}
    # Par source : (flux, copie lue ou dépôt de la piste produite, entrée isolée des sous-titres) → décalage demandé.
    read: dict[Path, dict[tuple[int, Path | str, bool], int]] = {}
    for entries, subtitle in ((tracks, False), (subtitles, True)):
        for source, index, offset_ms in entries:
            copied = Path(preparation.track_artifacts.get((Path(source), int(index)), (Path(source), 0))[0])
            if copied in copies:
                isolated = subtitle and Path(source) not in with_video
                read.setdefault(Path(source), {})[(int(index), copied, isolated)] = int(offset_ms)
    for source, index, offset_ms, deposit in produced:
        read.setdefault(Path(source), {})[(int(index), deposit, False)] = int(offset_ms)
    shifts: dict[tuple[Path, int, str], int] = {}
    lead_ns = 0
    for source, offsets in read.items():
        groups: dict[bool, list[int]] = {}
        for (index, _origin, isolated), value in offsets.items():
            if not value:
                groups.setdefault(isolated, []).append(index)
        if not (len(groups) > 1 or any(value or isinstance(origin, str)
                                       for (_index, origin, _isolated), value in offsets.items())):
            continue
        if looks_like_matroska(source):
            continue  # piste produite d'une source Matroska : aucune sonde
        payload = probe_origin_payload(source, ffprobe_bin, cancel_cb=cancel_cb)
        if not is_discontinuous_format(payload):
            continue
        read_copies: dict[Path, DiscontinuousCopy | None] = {}
        for (index, origin, isolated), value in offsets.items():
            unshifted = sorted(groups.get(isolated, ()))
            deposit_ns = 0
            if isinstance(origin, str):
                produced_copy = produced_stream(payload, index, unshifted, ffmpeg=ffmpeg_bin)
                deposit_ns = {"format": produced_copy.format_shift_ns(),
                              "raw": round(produced_copy.copy_origin_s * 1e9)}.get(origin, 0)
                placed: DiscontinuousCopy | None = produced_copy
            else:
                if origin not in read_copies:
                    read_copies[origin] = discontinuous_copy(
                        source, origin, copies[origin][1], (), ffmpeg=ffmpeg_bin, ffprobe=ffprobe_bin,
                        cancel_cb=cancel_cb, payload=payload)
                copy = read_copies[origin]
                placed = replace(copy, unshifted=tuple(unshifted)) if copy is not None else None
            if placed is None:
                continue
            shifts[(source, index, "copy" if isinstance(origin, Path) else origin)] = (
                placed.shift_ns(index, value) - deposit_ns)
            start_ns = placed.start_ns(index, value) if value >= 0 else None
            if start_ns is not None:
                lead_ns = max(lead_ns, -start_ns)
    return shifts, lead_ns


def probe_source_streams(source: Path, ffprobe_bin: str) -> dict[int, ProbedStream] | None:
    """Flux ffprobe de ``source`` (index → type, codec, attached_pic).

    Retourne ``None`` si la sonde échoue (erreur, timeout, sortie illisible),
    à distinguer d'une source sans flux : l'appelant décide d'interrompre ou
    d'un repli explicite.
    """
    try:
        # ffprobe configuré, arguments séparés et chemin média protégé, sans shell.
        # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit
        result = subprocess.run(  # nosec B603
            [
                ffprobe_bin, "-v", "quiet", "-print_format", "json",
                "-show_entries",
                "stream=index,codec_type,codec_name:stream_disposition=attached_pic",
                *ffprobe_input_args(source),
            ],
            capture_output=True,
            check=False,
            timeout=20,
            **subprocess_text_kwargs(),
        )
        if result.returncode != 0:
            return None
        payload = json.loads(result.stdout or "{}")
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return None
    raw_streams = payload.get("streams") if isinstance(payload, dict) else None
    if not isinstance(raw_streams, list):
        return None
    streams: dict[int, ProbedStream] = {}
    for stream in raw_streams:
        try:
            streams[int(stream.get("index"))] = ProbedStream(
                codec_type=str(stream.get("codec_type") or "").lower(),
                codec_name=str(stream.get("codec_name") or "").lower(),
                attached_pic=bool((stream.get("disposition") or {}).get("attached_pic")),
            )
        except (TypeError, ValueError):
            continue
    return streams


def _metadata_carrier(streams: dict[int, ProbedStream]) -> int | None:
    """Flux le plus léger pour porter chapitres/tags quand aucune piste n'est copiée."""
    for codec_type in ("subtitle", "audio", "video"):
        for index, stream in sorted(streams.items()):
            if stream.codec_type != codec_type or stream.attached_pic:
                continue
            if codec_type == "subtitle":
                try:
                    plan_subtitle_codec(stream.codec_name)
                except ValueError:
                    continue
            return index
    return None


def _subtitle_conversion_args(codecs: list[str]) -> list[str]:
    """Args ``-c:s:N <codec>`` pour les sous-titres refusés tels quels par Matroska.

    ``codecs`` suit l'ordre de sortie des sous-titres. Un codec non supporté
    reste en copie : FFmpeg signalera l'erreur s'il est réellement refusé.
    """
    args: list[str] = []
    for out_index, codec in enumerate(codecs):
        try:
            codec_arg, _warning = plan_subtitle_codec(codec)
        except ValueError:
            continue
        if codec_arg != "copy":
            args.extend([f"-c:s:{out_index}", codec_arg])
    return args


def prepare_native_encode_inputs(
    config: EncodeConfig,
    *,
    work_dir: Path,
    ffmpeg_bin: str,
    run_cmd: Callable[[list[str], str], str],
    resolved_subtitles: list[tuple[Path, int]] | None = None,
    ffprobe_bin: str = "ffprobe",
    video_refs: list[tuple[Path, int]] | None = None,
    stream_artifacts: StreamArtifacts | None = None,
) -> NativeEncodePreparation:
    """Matérialise en MKV les entrées non Matroska de l'assemblage natif.

    ``stream_artifacts`` : sources ISO BMFF (MP4, MOV…) lues en flux, piste par piste,
    sans fichier intermédiaire (producteurs démarrés au premier besoin).

    Une seule canonicalisation par source : seuls les flux utilisés
    (``video_refs`` copiées, audio copié, sous-titres) sont transposés, les
    paquets et horodatages étant conservés.  Chapitres et tags globaux ne
    sont repris que si la source en est le fournisseur ; à défaut de flux
    utilisé, le flux le plus léger sert de porteur.  Les sous-titres que
    Matroska refuse en copie (``mov_text``…) sont convertis en SRT au
    passage (:func:`plan_subtitle_codec`), les tags vidéo MP4 Dolby Vision
    neutralisés (:func:`matroska_video_tag_args`).
    """
    work_dir.mkdir(parents=True, exist_ok=True)
    tracks: dict[tuple[Path, int], tuple[Path, int]] = {}
    containers: dict[Path, Path] = {}
    stream_specs: dict[tuple[Path, int], StreamTrackSpec] = {}
    context_specs: dict[Path, StreamTrackSpec] = {}
    cleanup: list[Path] = []
    probed: dict[Path, dict[int, ProbedStream] | None] = {}

    def _streams(source: Path) -> dict[int, ProbedStream] | None:
        if source not in probed:
            probed[source] = probe_source_streams(source, ffprobe_bin)
        return probed[source]

    def _run(command: list[str], label: str, target: Path) -> None:
        try:
            run_cmd(command, label)
        except Exception:
            # Un outil peut laisser un MKV partiel avant de signaler son
            # erreur : il n'a pas encore rejoint ``cleanup`` à ce stade.
            remove_path(target)
            raise
        if not target.is_file():
            raise EncodeError(f"Préparation native incomplète : {target.name} absent")
        cleanup.append(target)

    try:
        context_sources: set[Path] = set()
        if config.keep_chapters and config.chapter_overrides is None:
            context_sources.add(Path(config.source))
        if config.tag_overrides is None:
            context_sources.update(Path(path) for path in config.tag_sources)
        context_sources = {source for source in context_sources if not _is_raw_video(source)}

        if resolved_subtitles is not None:
            subtitles = [(Path(path), int(index)) for path, index in resolved_subtitles]
        elif not config.copy_subtitles:
            subtitles = []
        else:
            subtitles = []
            for source in resolve_source_layout(config).sources:
                source = Path(source)
                if _is_matroska(source):
                    for index, track in enumerate(MatroskaReader(source).tracks()):
                        if track.track_type == _SUBTITLE_TRACK_TYPE:
                            subtitles.append((source, index))
                    continue
                source_streams = _streams(source)
                if source_streams is None:
                    # « Aucun sous-titre » et « sonde en échec » ne doivent pas
                    # se confondre : la copie demandée serait perdue en silence.
                    raise EncodeError(
                        f"{source.name} : sonde ffprobe en échec, sous-titres à "
                        "copier indéterminables."
                    )
                subtitles.extend(
                    (source, index)
                    for index, stream in sorted(source_streams.items())
                    if stream.codec_type == "subtitle"
                )

        # Rôle connu de chaque flux sélectionné : la sonde peut échouer.
        roles: dict[tuple[Path, int], str] = {}
        for path, index in video_refs or ():
            roles.setdefault((Path(path), int(index)), "video")
        for audio in config.audio_tracks:
            if str(audio.codec or "copy").strip().lower() == "copy" and not audio.extract_truehd_core:
                roles.setdefault(
                    (Path(audio.source_path or config.source), int(audio.stream_index)), "audio",
                )
        for key in subtitles:
            roles.setdefault(key, "subtitle")

        wanted: dict[Path, set[int]] = {
            source: set() for source in context_sources if not _is_matroska(source)
        }
        for source, index in roles:
            if not _is_matroska(source):
                wanted.setdefault(source, set()).add(index)

        for ordinal, source in enumerate(sorted(wanted)):
            probed_streams = _streams(source)
            streams = probed_streams or {}
            indexes = sorted(wanted[source])
            if not indexes:
                # Sonde en échec : repli explicite sur le flux 0, présent dans
                # tout média (porteur plus lourd, contexte conservé).
                carrier = _metadata_carrier(streams) if probed_streams is not None else 0
                if carrier is None:
                    raise EncodeError(
                        f"{source.name} : aucun flux pour porter chapitres et tags."
                    )
                indexes = [carrier]

            def _kind(index: int) -> str:
                role = roles.get((source, index))
                return role or (streams[index].codec_type if index in streams else "")

            def _codec(index: int) -> str:
                return streams[index].codec_name if index in streams else ""

            keep_context = source in context_sources
            if stream_artifacts is not None and is_streamable_source(source):
                # Lecture en flux : un producteur par piste, au premier besoin.
                for index in indexes:
                    stream_specs[(source, index)] = StreamTrackSpec(source, index, _kind(index), _codec(index))
                if keep_context:
                    context_specs[source] = StreamTrackSpec(
                        source, indexes[0], _kind(indexes[0]), _codec(indexes[0]), carry_context=True,
                    )
                continue
            target = work_dir / f"native_source_{ordinal}.mkv"
            # Passe complète sur la source : progression machine pour l'UI.
            command = [
                ffmpeg_bin, "-y", "-nostdin", "-hide_banner", "-loglevel", "error",
                *ffmpeg_progress_args(),
            ]
            # Playlist Blu-ray : forme libbluray (« -playlist N -i bluray:racine »).
            command.extend(raw_source_rate_args(config, source))
            append_ffmpeg_input_args(command, source)
            for index in indexes:
                command.extend(["-map", f"0:{index}"])
            command.extend(["-c", "copy"])
            command.extend(matroska_video_tag_args(
                [_codec(index).upper() for index in indexes if _kind(index) == "video"]
            ))
            command.extend(_subtitle_conversion_args(
                [_codec(index) for index in indexes if _kind(index) == "subtitle"]
            ))
            context_arg = "0" if keep_context else "-1"
            command.extend(["-map_metadata", context_arg, "-map_chapters", context_arg])
            command.extend(matroska_output_args(ffmpeg_bin, target))
            command.append(str(target))
            _run(command, f"ffmpeg-native-canonical-source-{ordinal}", target)
            for position, index in enumerate(indexes):
                tracks[(source, index)] = (target, position)
            if keep_context:
                containers[source] = target
    except Exception:
        for path in cleanup:
            remove_path(path)
        raise

    return NativeEncodePreparation(
        track_artifacts=tracks,
        container_artifacts=containers,
        resolved_subtitles=tuple(subtitles),
        subtitles_prepared=(resolved_subtitles is not None or config.copy_subtitles),
        cleanup_paths=tuple(cleanup),
        stream_specs=stream_specs,
        context_specs=context_specs,
        streams=stream_artifacts if (stream_specs or context_specs) else None,
    )


def resolve_native_subtitle_tracks(config: EncodeConfig) -> list[tuple[Path, int]]:
    """Sous-titres à copier, résolus sur TOUTES les sources du layout.

    Miroir natif de la résolution du plan (``copy_subtitles`` sans sélection
    explicite) : chaque source Matroska du layout est inspectée. Une source
    non Matroska lève — le sélecteur de backend doit avoir bloqué en amont ;
    échouer bruyamment vaut mieux qu'une perte silencieuse de pistes.
    """
    if config.subtitle_tracks:
        return [(Path(path), int(index)) for path, index in config.subtitle_tracks]
    if not config.copy_subtitles:
        return []
    resolved: list[tuple[Path, int]] = []
    for source in resolve_source_layout(config).sources:
        source = Path(source)
        if not source.is_file():
            continue
        if source.suffix.lower() not in MATROSKA_EXTENSIONS:
            raise EncodeError(
                f"Assemblage natif : sous-titres à copier depuis une source non "
                f"Matroska ({source.name}) — chemin FFmpeg requis."
            )
        for position, track in enumerate(MatroskaReader(source).tracks()):
            if track.track_type == _SUBTITLE_TRACK_TYPE:
                resolved.append((source, position))
    return resolved


def audio_rewrite_is_final(audio: AudioTrackSettings) -> bool:
    """Réécriture produite directement au format de sortie (aucun encodage après), pour les deux assemblages.

    Copie sans BSF, ou codec cible réécrivable sans downmix : mêmes codec et
    débit normalisé qu'``audio_codec_args``. Sinon l'encodage habituel
    s'applique à l'artefact de la réécriture (:func:`audio_rewrite_request`).
    """
    codec = str(audio.codec or "copy").strip().lower()
    if codec == "copy":
        return not audio.extract_truehd_core
    return codec in REWRITE_AUDIO_CODECS and not needs_ac3_51_downmix(audio)


def audio_rewrite_request(audio: AudioTrackSettings) -> dict[str, Any]:
    """Réglages audio demandés à la réécriture d'une piste (``SyncRewriteService.maybe_materialize``), pour un seul
    encodage avec perte : copie → paramètres de la source ; réécriture au format de sortie
    (:func:`audio_rewrite_is_final`) → son codec et son débit ; piste encore encodée ensuite → intermédiaire sans perte."""
    codec = str(audio.codec or "copy").strip().lower()
    if codec == "copy":
        return {"preserve_source_audio_params": True}
    if not audio_rewrite_is_final(audio):
        return {"preserve_source_audio_params": False, "lossless_intermediate": True}
    return {"preserve_source_audio_params": False, "audio_target_codec": codec,
            "audio_target_bitrate_kbps": normalize_audio_bitrate_kbps(
                codec, audio.bitrate_kbps, audio.input_channels, None, audio.input_channel_layout)}


def _matroska_origin(preparation: NativeEncodePreparation, source: Path, stream_index: int) -> tuple[Path, int] | None:
    """Piste d'origine lisible (source Matroska ou artefact canonique), sinon ``None``."""
    artifact, index = preparation.metadata_for_track(source, stream_index)
    return (artifact, index) if _is_matroska(artifact) and artifact.is_file() else None


def _line_origin(config: EncodeConfig, source: Path, stream_index: int) -> tuple[Path, int] | None:
    """Ligne aliasée (``EncodeConfig.line_origins``) d'un Matroska : sa piste dans le fichier d'origine, dont les tags
    la ciblent aussi."""
    original = config.line_origins.get(str(source))
    if original is None or not _is_matroska(Path(original)):
        return None
    return Path(original), int(stream_index)


def _assembly_subtitles(
    config: EncodeConfig,
    resolved_subtitles: list[tuple[Path, int]] | None,
    preparation: NativeEncodePreparation,
) -> list[tuple[Path, int]]:
    """Sous-titres de sortie : plan d'encodage, sinon préparation, sinon résolution native."""
    if resolved_subtitles is not None:
        return [(Path(path), int(index)) for path, index in resolved_subtitles]
    if preparation.subtitles_prepared:
        return list(preparation.resolved_subtitles)
    return resolve_native_subtitle_tracks(config)


def rewrite_native_sync_tracks(
    config: EncodeConfig,
    *,
    service: SyncRewriteService | None,
    preparation: NativeEncodePreparation,
    resolved_subtitles: list[tuple[Path, int]] | None,
    work_dir: Path,
    ffprobe_bin: str,
    cleanup_paths: list[Path],
    cancel_cb: Callable[[], bool] | None = None,
    source_shift_ms: Mapping[Path, int] | None = None,
    converter: SyncRewriteService | None = None,
) -> NativeSyncRewrites:
    """Réécriture sync réelle des pistes audio/sous-titres décalées (miroir du chemin FFmpeg).

    ``source_shift_ms`` : décalage d'assemblage d'une source (artefact P7 : départ rendu, :func:`playlist_shifts_ms`)
    intégré à la réécriture, qui décide seule de ce qui passe sous zéro ; la piste réécrite n'en reçoit plus.

    Pistes en mode « offset » sans calibration : décalage laissé au TimeShift
    de l'assemblage. Une calibration multi-segments exige la réécriture ;
    sans service (réécriture désactivée) ou si la piste n'est pas éligible,
    l'assemblage est refusé plutôt que de décaler tout le fichier. Sous-titres image convertis en texte
    (``config.subtitle_conversions``) : toujours réécrits par ``converter`` (ou ``service``), recalés ou non.
    """
    offsets = track_time_offset_lookup(config)
    modes = track_time_offset_mode_lookup(config)
    calibrations = track_time_offset_calibration_lookup(config)
    conversions = subtitle_conversion_lookup(config)
    if service is None and any(key not in conversions for key in calibrations):
        raise EncodeError(
            "Synchronisation multi-segments : la réécriture sync réelle est requise "
            "(activer sync.rewrite_enabled) ; le décalage du 1er segment seul décalerait tout le fichier."
        )
    result = NativeSyncRewrites()
    if service is None and not conversions:
        return result
    probed: dict[Path, dict[int, ProbedStream] | None] = {}
    copies: dict[tuple[Path, Path], tuple[DiscontinuousCopy, dict[str, object]] | None] = {}

    def _codec(path: Path, index: int) -> str:
        if path not in probed:
            probed[path] = probe_source_streams(path, ffprobe_bin)
        stream = (probed[path] or {}).get(int(index))
        return stream.codec_name if stream is not None else ""

    def _axis_origin_s(source: Path, stream_index: int, artifact: Path, rewriter: SyncRewriteService,
                       track_type: str) -> float | None:
        """Piste lue dans la copie Matroska d'une source à discontinuités : origine de l'axe de sa mesure (départ de la
        piste dans le TS : son :func:`audio_source_origin`, sous-titre :func:`ffmpeg_input_origin` de ce seul flux) sur
        l'axe de la copie ; ``None`` : celle de l'entrée lue."""
        if Path(artifact) == Path(source):
            return None
        ffmpeg_bin = rewriter.ffmpeg_bin
        key = (Path(source), Path(artifact))
        if key not in copies:
            payload = probe_origin_payload(source, ffprobe_bin, cancel_cb=cancel_cb)
            index_map = {int(index): int(position) for (path, index), (copied, position)
                         in preparation.track_artifacts.items() if Path(path) == key[0] and Path(copied) == key[1]}
            copy = discontinuous_copy(source, artifact, index_map, (), ffmpeg=ffmpeg_bin, ffprobe=ffprobe_bin,
                                      cancel_cb=cancel_cb, payload=payload) if index_map else None
            copies[key] = (copy, payload) if copy is not None else None
        placed = copies[key]
        if placed is None:
            return None
        copy, payload = placed
        origin = (audio_source_origin(source, payload, int(stream_index), ffmpeg=ffmpeg_bin) if track_type == "audio"
                  else ffmpeg_input_origin(payload, [int(stream_index)], ffmpeg=ffmpeg_bin))
        return origin - copy.copy_origin_s

    def _rewrite(
        track_type: str,
        source: Path,
        stream_index: int,
        **audio_kwargs,
    ) -> Path | None:
        key = (track_type, source, int(stream_index))
        offset_ms = offsets.get(key, 0)
        calibration = calibrations.get(key)
        convert, language, corrections = conversions.get(key, ("", "", ()))
        rewriter = (service or converter) if convert else service
        if rewriter is None:
            if convert:
                raise EncodeError("Conversion OCR demandée sans convertisseur : jamais une copie de l'image.")
            return None
        if not convert and offset_ms == 0 and calibration is None:
            return None
        if not convert and modes.get(key) == SYNC_REWRITE_MODE_OFFSET and calibration is None:
            return None
        shift = int((source_shift_ms or {}).get(Path(source), 0))
        if shift:
            offset_ms += shift
            if calibration is not None:
                from core.workflows.sync_calibration import SyncCalibration

                parsed = SyncCalibration.from_dict(calibration)
                calibration = parsed.with_start_offset(parsed.segments[0].shift_ms + shift).to_dict()
        # Entrée lisible par FFmpeg : source Matroska, artefact canonique d'une source
        # non MKV, ou source d'origine d'une piste lue en flux (jamais un en-tête seul).
        artifact, artifact_index = preparation.rewrite_input_for_track(source, stream_index)
        try:
            prepared = rewriter.maybe_materialize(
                source_path=artifact,
                stream_index=artifact_index,
                track_type=track_type,
                codec=_codec(artifact, artifact_index),
                offset_ms=offset_ms,
                tmp_dir=work_dir,
                input_idx=0,
                token=sync_rewrite_output_token(source, int(stream_index), track_type),
                cancel_cb=cancel_cb,
                calibration=calibration,
                # Assemblage natif : un Matroska garde ses horodatages, décalage simple exact (pas de copie coupée).
                native=True,
                convert=convert,
                language=language,
                corrections=corrections,
                axis_origin_s=_axis_origin_s(Path(source), int(stream_index), artifact, rewriter, track_type),
                **audio_kwargs,
            )
        except EmptySubtitleRewrite:
            if track_type != "subtitle":
                raise
            # Une piste vide reste une piste sélectionnée : conserver son
            # TrackEntry (notamment CodecPrivate ASS), sans aucun paquet.
            from core.matroska.mux_plan import MatroskaMuxPlan, MatroskaMuxTrack

            target = work_dir / f"native_empty_subtitle_{len(cleanup_paths)}.mks"
            cleanup_paths.append(target)
            metadata, metadata_index = preparation.metadata_for_track(source, stream_index)
            from core.subtitles.bitmap_artifact import bitmap_track_entry

            # Image : TrackEntry décodée comme celle d'un artefact recalé (texte : inchangée).
            track = bitmap_track_entry(MatroskaReader(metadata).tracks()[metadata_index])
            MatroskaWriter().write(
                MatroskaMuxPlan(
                    output=target,
                    tracks=(MatroskaMuxTrack(
                        metadata, track, 1, track.uid,
                        patch_language=False, patch_name=False, patch_flags=False,
                    ),),
                    packets=(),
                ),
            )
            return target
        if prepared is None:
            if calibration is not None:
                raise EncodeError(
                    "Calibration multi-segments non applicable à cette piste "
                    f"({track_type} #{int(stream_index)}) : synchronisation interrompue.",
                )
            return None
        cleanup_paths.append(prepared.path)
        return prepared.path

    for audio_index, audio in enumerate(config.audio_tracks):
        path = _rewrite("audio", Path(audio.source_path or config.source), int(audio.stream_index),
                        **audio_rewrite_request(audio))
        if path is not None:
            result.audio[audio_index] = path
    for subtitle_path, subtitle_index in _assembly_subtitles(config, resolved_subtitles, preparation):
        path = _rewrite("subtitle", subtitle_path, subtitle_index)
        if path is not None:
            result.subtitles[(subtitle_path, subtitle_index)] = path
    missing = [key for key in conversions if (key[1], key[2]) not in result.subtitles]
    if missing:
        raise EncodeError(f"Conversion OCR non réalisée pour un sous-titre image (#{missing[0][2]} de "
                          f"{Path(missing[0][1]).name}) : jamais copié en image.")
    return result


def playlist_shifts_ms(config: EncodeConfig, origins: Mapping[Path, MatroskaInputOrigin]) -> dict[Path, int]:
    """Départ (ms) rendu aux pistes produites par FFmpeg depuis un artefact P7 (alias compris), qui garde la
    chronologie de sa playlist : FFmpeg les a recalées sur le départ de l'artefact."""
    playlist = {Path(path) for path in config.playlist_timeline_sources}
    return {Path(path): round(origin.origin_ns / 1_000_000) for path, origin in origins.items()
            if origin.origin_ns and Path(config.line_origins.get(str(path), str(path))) in playlist}


def matroska_source_origins(
    paths: Iterable[Path], ffprobe_bin: str, *, cancel_cb: Callable[[], bool] | None = None,
) -> dict[Path, MatroskaInputOrigin]:
    """Départ de chaque source Matroska que FFmpeg retire d'une entrée lue sans ``-copyts``
    (:func:`matroska_input_origin` : sans processus pour un départ nul ; un même fichier sous plusieurs chemins, alias
    de ligne compris, sondé une fois)."""
    probed: dict[tuple[int, int], MatroskaInputOrigin] = {}
    origins: dict[Path, MatroskaInputOrigin] = {}
    for path in dict.fromkeys(Path(item) for item in paths):
        if not _is_matroska(path) or not path.is_file():
            continue
        identity = file_identity(path)
        if identity not in probed:
            probed[identity] = matroska_input_origin(path, ffprobe_bin, cancel_cb=cancel_cb)
        origins[path] = probed[identity]
    return origins


def build_encode_assembly_plan(
    config: EncodeConfig,
    *,
    video_artifacts: list[NativeVideoArtifactRef],
    materialized_audio: dict[int, Path],
    resolved_subtitles: list[tuple[Path, int]] | None = None,
    track_metadata: tuple[PlannedTrackMetadata, ...] | None = None,
    preparation: NativeEncodePreparation | None = None,
    sync_rewrites: NativeSyncRewrites | None = None,
    ffprobe_bin: str = "ffprobe",
    source_origins: Mapping[Path, MatroskaInputOrigin] | None = None,
    ffmpeg_bin: str = "ffmpeg",
    cancel_cb: Callable[[], bool] | None = None,
) -> MatroskaAssemblyPlan:
    """Compile la configuration encode vers le contrat d'assemblage partagé.

    ``materialized_audio`` mappe l'index de la piste audio de la config vers
    son artefact MKV mono-piste (pistes réencodées) ; les pistes ``copy``
    restent référencées directement dans leur source Matroska.
    ``resolved_subtitles`` transporte la résolution du plan d'encodage
    (toutes sources) ; à ``None``, la résolution native équivalente
    (:func:`resolve_native_subtitle_tracks`) est appliquée.
    ``sync_rewrites`` : pistes réécrites (sync réelle), décalage déjà intégré.
    ``source_origins`` : départ de chaque source Matroska déclarée (:func:`matroska_source_origins`), retiré de ses
    pistes lues directement et de ses chapitres, comme FFmpeg recale chaque entrée (et l'image réencodée) ; un
    artefact P7 (``EncodeConfig.playlist_timeline_sources``, alias compris) garde la chronologie de sa playlist, comme
    au remux. Sous-titre lu directement antérieur au départ de sa source : toute la sortie avance d'autant (chapitres
    compris), comme FFmpeg la décale pour le garder. Piste lue dans la copie Matroska d'une source à discontinuités :
    placée comme la commande FFmpeg directe (:func:`discontinuous_copy_shifts` : entrée à elle si décalée, sinon
    origine des flux non décalés de son entrée), son et vidéo réencodés de cette source (produits à part) compris.
    """
    preparation = preparation or NativeEncodePreparation()
    sync_rewrites = sync_rewrites or NativeSyncRewrites()
    origins = {Path(path): value for path, value in (source_origins or {}).items()}
    playlist_timelines = {Path(path) for path in config.playlist_timeline_sources}
    early_candidates: dict[Path, list[tuple[int, int]]] = {}

    def _keeps_playlist(source: Path) -> bool:
        return Path(config.line_origins.get(str(source), str(source))) in playlist_timelines

    def _origin_ns(source: Path) -> int:
        origin = origins.get(Path(source))
        return origin.origin_ns if origin is not None else 0

    def _direct_shift_ns(artifact: Path, source: Path, stream: int) -> int:
        """Piste lue directement dans sa source Matroska : départ de la source retiré (ns), sauf artefact P7 ; copie
        d'une source à discontinuités : placée comme par le muxage FFmpeg (:func:`discontinuous_copy_shifts`)."""
        if Path(artifact) != Path(source):
            return copy_shifts_ns.get((Path(source), int(stream), "copy"), 0)
        return 0 if _keeps_playlist(source) else -_origin_ns(source)

    def _produced_shift_ns(source: Path | None) -> int:
        """Piste produite par FFmpeg (recalée sur le départ de sa source) : départ rendu pour un artefact P7."""
        return _origin_ns(source) if source is not None and _keeps_playlist(source) else 0
    identities: dict[Path, str] = {}

    def _identity(path: Path) -> str:
        if path not in identities:
            identities[path] = deterministic_source_identity(path)
        return identities[path]

    subtitles = _assembly_subtitles(config, resolved_subtitles, preparation)
    copy_shifts_ns, discontinuous_lead_ns = discontinuous_copy_shifts(preparation, [
        *((Path(ref.path), int(ref.track_index), int(ref.offset_ms or 0))
          for ref in video_artifacts if not ref.reencoded and ref.timeline_source is None),
        *((Path(audio.source_path or config.source), int(audio.stream_index),
           _offset_ms(config, "audio", Path(audio.source_path or config.source), audio.stream_index))
          for audio_index, audio in enumerate(config.audio_tracks) if audio_index not in materialized_audio),
    ], subtitles=[
        (Path(path), int(index), _offset_ms(config, "subtitle", path, index))
        for path, index in subtitles if (path, index) not in sync_rewrites.subtitles
    ], produced=[
        *((Path(audio.source_path or config.source), int(audio.stream_index),
           _offset_ms(config, "audio", Path(audio.source_path or config.source), audio.stream_index), "own")
          for audio_index, audio in enumerate(config.audio_tracks)
          if audio_index in materialized_audio and audio_index not in sync_rewrites.audio
          and not _keeps_playlist(Path(audio.source_path or config.source))),
        # Vidéo réencodée, ou copie patchée placée sur la chronologie brute de sa source.
        *((Path(ref.timeline_source), int(ref.source_stream_index),
           _offset_ms(config, "video", Path(ref.timeline_source), int(ref.source_stream_index)),
           "format" if ref.reencoded else "raw")
          for ref in video_artifacts
          if ref.timeline_source is not None and ref.source_stream_index is not None
          and not _keeps_playlist(Path(ref.timeline_source))),
    ], ffmpeg_bin=ffmpeg_bin, ffprobe_bin=ffprobe_bin, cancel_cb=cancel_cb, video_sources=[
        Path(ref.timeline_source if ref.timeline_source is not None else ref.path) for ref in video_artifacts
    ])
    # Pistes lues en flux : vidéo et audio d'une même source sur un seul producteur.
    preparation.declare_routes([
        *((Path(ref.path), int(ref.track_index)) for ref in video_artifacts),
        *(
            (Path(audio.source_path or config.source), int(audio.stream_index))
            for audio_index, audio in enumerate(config.audio_tracks) if audio_index not in materialized_audio
        ),
        *(key for key in subtitles if key not in sync_rewrites.subtitles),
    ])
    ordered: list[MatroskaAssemblyTrack] = []
    for video_index, ref in enumerate(video_artifacts):
        artifact, track_index = preparation.artifact_for_track(ref.path, ref.track_index)
        settings = config.video_tracks[video_index] if video_index < len(config.video_tracks) else None
        if ref.reencoded:
            video_shift_ns = _produced_shift_ns(ref.timeline_source) + (
                copy_shifts_ns.get((Path(ref.timeline_source), int(ref.source_stream_index), "format"), 0)
                if ref.timeline_source is not None and ref.source_stream_index is not None else 0)
        elif ref.timeline_source is not None and Path(ref.timeline_source) != Path(artifact):
            # Intermédiaire placé sur la chronologie brute de sa source (copie patchée).
            source = Path(ref.timeline_source)
            video_shift_ns = (0 if _keeps_playlist(source) else -_origin_ns(source)) + (
                copy_shifts_ns.get((source, int(ref.source_stream_index), "raw"), 0)
                if ref.source_stream_index is not None else 0)
        else:
            video_shift_ns = _direct_shift_ns(artifact, Path(ref.path), ref.track_index)
        ordered.append(MatroskaAssemblyTrack(
            artifact=artifact,
            artifact_track_index=track_index,
            source_identity=_identity(ref.path),
            time_shift_ms=int(ref.offset_ms or 0),
            time_shift_ns=video_shift_ns,
            static_hdr=track_static_hdr(artifact, track_index, reader=ref.reader) if ref.reencoded else None,
            dovi_record=getattr(settings, "copied_dovi_record", None),
            # Vidéo copiée d'une ligne aliasée : tags de piste du fichier d'origine.
            origin=None if ref.reencoded else _line_origin(config, ref.path, ref.track_index),
        ))

    for audio_index, audio in enumerate(config.audio_tracks):
        source = Path(audio.source_path or config.source)
        audio_artifact = materialized_audio.get(audio_index)
        if audio_artifact is not None:
            # Le décalage demandé est déjà intégré aux échantillons réécrits.
            # Recaler leur origine comme FFmpeg, en conservant CodecDelay.
            ordered.append(MatroskaAssemblyTrack(
                artifact=audio_artifact,
                artifact_track_index=0,
                source_identity=_identity(source),
                time_shift_ms=(
                    _rewritten_audio_time_shift(audio_artifact) if audio_index in sync_rewrites.audio
                    else _offset_ms(config, "audio", source, audio.stream_index)
                ),
                # Réécrite : départ P7 déjà intégré à la réécriture.
                time_shift_ns=0 if audio_index in sync_rewrites.audio else _produced_shift_ns(source)
                + copy_shifts_ns.get((source, int(audio.stream_index), "own"), 0),
                provenance=f"audio:{audio.stream_index}:{audio.codec}",
                origin=_line_origin(config, source, audio.stream_index)
                or _matroska_origin(preparation, source, audio.stream_index),
            ))
        else:
            track_artifact, track_index = preparation.artifact_for_track(source, audio.stream_index)
            ordered.append(MatroskaAssemblyTrack(
                artifact=track_artifact,
                artifact_track_index=track_index,
                source_identity=_identity(source),
                time_shift_ms=_offset_ms(config, "audio", source, audio.stream_index),
                time_shift_ns=_direct_shift_ns(track_artifact, source, audio.stream_index),
                origin=_line_origin(config, source, audio.stream_index),
            ))

    for subtitle_path, subtitle_index in subtitles:
        rewritten = sync_rewrites.subtitles.get((subtitle_path, subtitle_index))
        if rewritten is not None:
            ordered.append(MatroskaAssemblyTrack(
                artifact=rewritten,
                artifact_track_index=0,
                source_identity=_identity(subtitle_path),
                origin=_line_origin(config, subtitle_path, subtitle_index)
                or _matroska_origin(preparation, subtitle_path, subtitle_index),
            ))
            continue
        track_artifact, track_index = preparation.artifact_for_track(subtitle_path, subtitle_index)
        if Path(track_artifact) == Path(subtitle_path):
            early_candidates.setdefault(Path(subtitle_path), []).append(
                (int(track_index), _offset_ms(config, "subtitle", subtitle_path, subtitle_index) * 1_000_000))
        ordered.append(MatroskaAssemblyTrack(
            artifact=track_artifact,
            artifact_track_index=track_index,
            source_identity=_identity(subtitle_path),
            time_shift_ms=_offset_ms(config, "subtitle", subtitle_path, subtitle_index),
            time_shift_ns=_direct_shift_ns(track_artifact, subtitle_path, subtitle_index),
            origin=_line_origin(config, subtitle_path, subtitle_index),
        ))

    if track_metadata is None:
        videos = list(config.video_tracks or ([config.video] if config.video is not None else []))
        track_metadata = resolve_track_metadata(
            config,
            video_refs=(
                (
                    Path(getattr(video, "source_path", None) or config.source),
                    int(getattr(video, "stream_index", 0) or 0),
                )
                for video in videos
            ),
            subtitle_refs=subtitles,
        )

    # Force les valeurs de la source logique sur les artefacts préparés : un
    # HEVC brut remballé ou un audio réencodé ne doit pas devenir la nouvelle
    # source de vérité de la langue, du titre ou des dispositions.
    for position, metadata in enumerate(track_metadata):
        if not 0 <= position < len(ordered):
            continue
        planned_flags = metadata.flags
        flags = None
        if planned_flags is not None and all(
            value is not None
            for value in (
                planned_flags.enabled,
                planned_flags.default,
                planned_flags.forced,
                planned_flags.hearing_impaired,
                planned_flags.visual_impaired,
                planned_flags.original,
                planned_flags.commentary,
            )
        ):
            flags = MatroskaTrackFlags(
                enabled=bool(planned_flags.enabled),
                default=bool(planned_flags.default),
                forced=bool(planned_flags.forced),
                hearing_impaired=bool(planned_flags.hearing_impaired),
                visual_impaired=bool(planned_flags.visual_impaired),
                original=bool(planned_flags.original),
                commentary=bool(planned_flags.commentary),
            )
        ordered[position] = replace(
            ordered[position],
            language_value=metadata.language,
            name=metadata.name,
            flags=flags,
        )

    # Sous-titre antérieur au départ de sa source (hors ``start_time`` de FFmpeg), délai compris, ou piste d'une
    # source à discontinuités placée sous zéro : toute la sortie avance d'autant.
    lead_ns = max([discontinuous_lead_ns, *(origins[source].lead_ns(tracks) for source, tracks in early_candidates.items()
                                            if source in origins and not _keeps_playlist(source))])
    if lead_ns:
        ordered = [replace(track, time_shift_ns=track.time_shift_ns + lead_ns) for track in ordered]
    chapter_entries = tuple(config.chapter_overrides) if config.chapter_overrides is not None else None
    if chapter_entries is not None and lead_ns:
        chapter_entries = tuple(replace(chapter, timecode_s=chapter.timecode_s + lead_ns / 1e9)
                                if is_dataclass(chapter) else chapter for chapter in chapter_entries)
    chapter_source: Path | None = None
    chapter_shift_ns = 0
    if (
        chapter_entries is None
        and config.keep_chapters
        and _is_matroska(preparation.artifact_for_container(Path(config.source)))
    ):
        chapter_source = preparation.artifact_for_container(Path(config.source))
        chapter_shift_ns = lead_ns + (
            0 if chapter_source != Path(config.source) or _keeps_playlist(Path(config.source))
            else -_origin_ns(Path(config.source)))

    # Repli sur l'artefact (déjà redirigé) de la première vidéo : une vidéo
    # copiée depuis un MP4 n'est lisible que via son MKV canonique.
    segment_info_source = (
        preparation.artifact_for_container(Path(config.source))
        if _is_matroska(preparation.artifact_for_container(Path(config.source)))
        and preparation.artifact_for_container(Path(config.source)).is_file()
        else (ordered[0].artifact if video_artifacts else None)
    )

    return MatroskaAssemblyPlan(
        output=config.output,
        ordered_tracks=tuple(ordered),
        extra_attachment_files=tuple(Path(path) for path in config.extra_attachments),
        chapter_entries=chapter_entries,
        chapter_source=chapter_source,
        chapter_shift_ns=chapter_shift_ns,
        tag_overrides=dict(config.tag_overrides) if config.tag_overrides is not None else None,
        tag_copy_sources=tuple(
            preparation.artifact_for_container(Path(path)) for path in config.tag_sources
            if not _is_raw_video(Path(path))
        ) if config.tag_overrides is None else (),
        track_tag_sources=tuple(
            artifact for path in config.tag_sources
            for artifact in preparation.track_tag_artifacts_for_container(Path(path))
        ) if config.tag_overrides is None else (),
        segment_title=(
            config.file_title
            if config.file_title.strip() or config.tag_overrides is not None
            else None
        ),
        title_tag_value=config.file_title,
        segment_info_source=segment_info_source,
    )


def _rewritten_audio_time_shift(artifact: Path) -> int:
    """Le PCM réécrit part de zéro ; CodecDelay appartient au TrackEntry.

    Le start_time de ffprobe 6 inclut le pré-roll et ne décrit pas l'origine
    des blocs. Le soustraire une seconde fois ajouterait un retard encodeur.
    """
    blocks = iter(MatroskaReader(artifact).blocks())
    try:
        first = next(blocks, None)
        return -first.timestamp_ms if first is not None else 0
    finally:
        close = getattr(blocks, "close", None)
        if close is not None:
            close()


def materialize_audio_artifacts(
    config: EncodeConfig,
    *,
    work_dir: Path,
    ffmpeg_bin: str,
    run_cmd: Callable[[list[str], str], str],
    cleanup_paths: list[Path] | None = None,
    sync_rewrites: NativeSyncRewrites | None = None,
) -> dict[int, Path]:
    """Matérialise en MKV mono-piste les pistes audio réencodées.

    Les pistes ``copy`` sans BSF restent copiées directement depuis leur
    source Matroska par l'assembleur (aucun artefact nécessaire). Une piste
    réécrite (sync réelle) déjà au format de sortie est reprise telle quelle ;
    sinon l'encodage habituel s'applique à l'artefact réécrit.
    """
    artifacts: dict[int, Path] = {}
    rewritten = sync_rewrites.audio if sync_rewrites is not None else {}
    for audio_index, audio in enumerate(config.audio_tracks):
        codec = str(audio.codec or "copy").strip().lower()
        rewritten_path = rewritten.get(audio_index)
        if rewritten_path is not None and audio_rewrite_is_final(audio):
            artifacts[audio_index] = rewritten_path
            continue
        if codec == "copy" and not audio.extract_truehd_core:
            continue
        source = rewritten_path or Path(audio.source_path or config.source)
        stream_index = 0 if rewritten_path is not None else int(audio.stream_index)
        target = work_dir / f"native_audio_{audio_index}.mkv"
        if cleanup_paths is not None:
            cleanup_paths.append(target)
        command = [
            ffmpeg_bin, "-y", "-nostdin", "-hide_banner", "-loglevel", "error",
            *ffmpeg_progress_args(),
        ]
        append_ffmpeg_input_args(command, source)
        command.extend(["-map", f"0:{stream_index}"])
        command.extend(audio_codec_args(0, audio))
        command.extend(matroska_output_args(ffmpeg_bin, target))
        command.append(str(target))
        run_cmd(command, f"ffmpeg-native-audio-{audio_index}")
        artifacts[audio_index] = target
    return artifacts


def assemble_encode_output_native(
    config: EncodeConfig,
    *,
    video_artifacts: list[NativeVideoArtifactRef],
    work_dir: Path,
    signals: TaskSignals | None,
    run_cmd: Callable[[list[str], str], str],
    log: Callable[[str, str], None],
    ffmpeg_bin: str = "ffmpeg",
    ffprobe_bin: str = "ffprobe",
    resolved_subtitles: list[tuple[Path, int]] | None = None,
    track_metadata: tuple[PlannedTrackMetadata, ...] | None = None,
    validation_override: ValidationOverride | None = None,
    sync_rewrite: SyncRewriteService | None = None,
    ocr_converter: SyncRewriteService | None = None,
) -> Path:
    """Assemblage final natif : matérialisation audio, contrat, écriture atomique.

    Aucun post-patch MuxingApp/langue/Dolby Vision : la signalisation est
    écrite dans les ``TrackEntry`` lors de l'assemblage.
    ``resolved_subtitles`` : résolution des sous-titres issue du plan
    d'encodage (toutes sources) ; à ``None``, résolution native équivalente.
    ``sync_rewrite`` : service de réécriture sync réelle (``None`` = désactivée).
    """
    if not video_artifacts:
        raise EncodeError("Assemblage natif sans artefact vidéo.")
    log("INFO", "Assemblage final Matroska natif (plan partagé remux/encode).")
    audio_cleanup_paths: list[Path] = []
    preparation_cleanup_paths: tuple[Path, ...] = ()
    # Pistes des sources ISO BMFF lues en flux (producteurs FFmpeg sur pipes) :
    # arrêtés en fin d'assemblage, d'erreur ou d'annulation.
    stream_inputs = StreamInputs(
        ffmpeg_bin, work_dir, ffprobe_bin=ffprobe_bin,
        cancelled=signals._cancel_event.is_set if signals is not None else (lambda: False),
        register=signals._register_proc if signals is not None else None,
        unregister=signals._unregister_proc if signals is not None else None,
        log=log,
    )
    duration_s = getattr(config, "duration_s", None)
    streams = StreamArtifacts(
        stream_inputs, duration_ns=int(float(duration_s) * 1_000_000_000) if duration_s else None,
    )
    try:
        # Seules les pistes vidéo copiées depuis une source déclarée sont
        # canonicalisables : un artefact encodé non Matroska doit échouer,
        # pas être remuxé silencieusement (cadence d'un flux brut perdue).
        declared_sources = {Path(path) for path in resolve_source_layout(config).sources}
        preparation = prepare_native_encode_inputs(
            config,
            work_dir=work_dir,
            ffmpeg_bin=ffmpeg_bin,
            run_cmd=run_cmd,
            resolved_subtitles=resolved_subtitles,
            ffprobe_bin=ffprobe_bin,
            video_refs=[
                (ref.path, ref.track_index)
                for ref in video_artifacts
                if Path(ref.path) in declared_sources
            ],
            stream_artifacts=streams,
        )
        preparation_cleanup_paths = preparation.cleanup_paths
        # Sources déclarées seules : un intermédiaire produit n'est jamais une entrée de FFmpeg à recaler.
        source_origins = matroska_source_origins(
            declared_sources, ffprobe_bin, cancel_cb=(signals._cancel_event.is_set if signals is not None else None),
        )
        sync_rewrites = rewrite_native_sync_tracks(
            config,
            service=sync_rewrite,
            preparation=preparation,
            resolved_subtitles=resolved_subtitles,
            work_dir=work_dir,
            ffprobe_bin=ffprobe_bin,
            cleanup_paths=audio_cleanup_paths,
            cancel_cb=(signals._cancel_event.is_set if signals is not None else None),
            source_shift_ms=playlist_shifts_ms(config, source_origins),
            converter=ocr_converter,
        )
        materialized_audio = materialize_audio_artifacts(
            config,
            work_dir=work_dir,
            ffmpeg_bin=ffmpeg_bin,
            run_cmd=run_cmd,
            cleanup_paths=audio_cleanup_paths,
            sync_rewrites=sync_rewrites,
        ) if config.audio_tracks else {}
        assembly = build_encode_assembly_plan(
            config,
            video_artifacts=video_artifacts,
            materialized_audio=materialized_audio,
            resolved_subtitles=resolved_subtitles,
            track_metadata=track_metadata,
            preparation=preparation,
            sync_rewrites=sync_rewrites,
            ffprobe_bin=ffprobe_bin,
            source_origins=source_origins,
            ffmpeg_bin=ffmpeg_bin,
            cancel_cb=(signals._cancel_event.is_set if signals is not None else None),
        )
        dovi_video_indexes = dovi_record_video_indexes(config)
        contract = assembly_output_contract(
            assembly,
            require_block_addition_mapping=dovi_video_indexes,
        )
        assembly = replace(assembly, expected_output_contract=contract)
        injected = {Path(ref.path): ref.reader for ref in video_artifacts if ref.reader is not None}
        mux_plan = compile_assembly_plan(assembly, readers={**streams.readers, **injected}, reopen=streams.reopen,
                                         stream_keys=streams.stream_keys)
        if mux_plan.chapters_removed and signals is not None:
            signals.progress.emit(f"[WARN] {mux_plan.chapters_removed} chapitre(s) retiré(s) : toutes leurs pistes "
                                  "ciblées (ChapterTrack) sont absentes de la sortie.")

        def _validate(path: Path, packet_validation: MatroskaPacketValidation) -> None:
            errors = validate_matroska_output(
                path, contract, packet_validation=packet_validation,
            )
            validate_final_output(
                path, errors, lambda: run_cmd(
                [
                    ffprobe_bin, "-v", "error", "-show_entries",
                    "format=format_name", "-of", "json", str(path),
                ],
                "ffprobe-native-validation",
                ),
                message_prefix="Validation sémantique de la sortie native échouée : ",
                override=validation_override,
                cancelled=signals._cancel_event.is_set if signals is not None else lambda: False,
                warn=lambda message: log("WARN", message),
            )
            for message in interleave_warning_lines(
                packet_validation.interleave, lambda: mux_track_labels(mux_plan.tracks),
            ):
                log("WARN", message)

        MatroskaWriter().write(
            mux_plan,
            external_validator=_validate,
            validation_error_handler=lambda path, message: accept_validation_override(
                validation_override, path, message,
                signals._cancel_event.is_set if signals is not None else lambda: False,
                lambda msg: log("WARN", msg),
            ),
            cancel_cb=(signals._cancel_event.is_set if signals is not None else None),
            progress_cb=native_mux_progress_callback(signals.progress.emit) if signals is not None else None,
        )
        log("INFO", "Assemblage Matroska natif terminé (aucun post-patch conteneur).")
        return config.output
    except (HevcStreamCancelled, MatroskaWriteCancelled) as exc:
        # Annulation coopérative, dès la lecture des artefacts : convertie vers le contrat des runners
        # (qui n'interceptent que TaskCancelledError).
        raise TaskCancelledError() from exc
    finally:
        stream_inputs.close()
        for path in (*audio_cleanup_paths, *preparation_cleanup_paths):
            remove_path(path)


__all__ = [
    "NativeVideoArtifactRef",
    "NativeEncodePreparation",
    "NativeSyncRewrites",
    "assemble_encode_output_native",
    "build_encode_assembly_plan",
    "materialize_audio_artifacts",
    "prepare_native_encode_inputs",
    "probe_source_streams",
    "resolve_native_subtitle_tracks",
    "rewrite_native_sync_tracks",
]
