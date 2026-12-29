"""Pistes de sous-titres image de tout conteneur, sur l'axe source.

``.sup`` et Matroska lus en natif (origine FFmpeg retirée ensuite) ; M2TS, MP4, ``.idx``/``.sub``… par un producteur
FFmpeg en flux, qui retire lui-même l'origine. Chargement par le magasin du processus (:mod:`.store`).
"""
from __future__ import annotations

import tempfile
import threading
from collections.abc import Callable, Hashable
from contextlib import ExitStack
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from . import pgs, vobsub
from .budget import READER_COPIES, BudgetExceeded, DecodeBudget
from .cues import (
    CANCELLED_MESSAGE,
    MATROSKA_SUFFIXES,
    SubtitleCue,
    SubtitleSyncError,
    _check,
    _NativeUnavailable,
    _payload_streams,
    _tracks_match_streams,
    cached_subtitle_payload,
    ffprobe_stream_spec,
    missing_stream,
    resolve_subtitle_stream,
    select_stream_probe,
    track_statistic,
    track_timestamp_scale,
)
from .pgs import PgsTrack, screen_state_cues
from .signature import THUMB_COLUMNS, THUMB_ROWS, ImageSignature
from .store import StoreRefused, SubtitleTrackStore, TrackLoad, TrackRequest, shared_store
from .vobsub import VobSubTrack

if TYPE_CHECKING:
    import subprocess

    from core.matroska.reader import MatroskaReader, MatroskaTrack
    from core.workflows.preparation_cache import PreparationCache

BITMAP_READER_VERSION = 1
PGS_CODEC = "hdmv_pgs_subtitle"
VOBSUB_CODEC = "dvd_subtitle"
BITMAP_CODECS = frozenset({PGS_CODEC, VOBSUB_CODEC})
_WATCH_S = 0.1


@dataclass(frozen=True)
class BitmapTrack:
    """Piste image lue : états d'écran, origine à retirer (ns, 0 si FFmpeg l'a retirée), lecteur, piste ; ``key`` :
    clé du magasin (``store.unpin(key)`` après un chargement épinglé) ; ``standalone_origin_ns`` : à ajouter à l'axe
    source pour un fichier autonome, relatif au départ du média (sous-titres seuls : instants du fichier) ; ``flags`` :
    dispositions FFprobe actives (``default``, ``forced``…) ; ``title`` : titre de la piste."""

    track: PgsTrack | VobSubTrack
    origin_ns: int
    reader: str  # "sup" | "matroska" | "ffmpeg"
    codec: str
    stream_index: int
    language: str = "und"
    key: Hashable | None = None
    standalone_origin_ns: int = 0
    flags: frozenset[str] = frozenset()
    title: str = ""

    def cues(self, *, track_key: str = "", observation_end_ms: float | None = None) -> list[SubtitleCue]:
        """États d'écran → répliques sur l'axe source (ms)."""
        return screen_state_cues(self.track.states, origin_ns=self.origin_ns, track_key=track_key,
                                 observation_end_ms=observation_end_ms)


def source_files(path: Path) -> tuple[Path, ...]:
    """Fichiers lus pour ``path`` : un ``.idx`` et son ``.sub`` (nom choisi comme le démultiplexeur VobSub)."""
    path = Path(path)
    if path.suffix.lower() != ".idx":
        return (path,)
    return path, path.with_suffix(".SUB" if path.suffix[1:4] == "IDX" else ".sub")


def source_key(path: Path, stream_index: int, ffmpeg: str | None = None) -> Hashable | None:
    """Clé du magasin : identité de chaque fichier lu, piste, version du lecteur et, pour une piste lue par FFmpeg,
    identité de son binaire (son origine en dépend) ; ``None`` si un fichier est illisible."""
    from core.workflows.preparation_cache import file_identity

    identities = tuple(file_identity(item) for item in source_files(path))
    if any(identity is None for identity in identities):
        return None
    return identities, int(stream_index), BITMAP_READER_VERSION, _tool_identity(ffmpeg) if ffmpeg else None


def _tool_identity(binary: str) -> tuple[str, int, int] | tuple[str]:
    """Binaire résolu (chemin, taille, date) ; introuvable : son nom seul."""
    from core.tool_versions import resolve_tool

    found = resolve_tool(binary)
    try:
        resolved = found.resolve() if found is not None else None
        stat = resolved.stat() if resolved is not None else None
    except OSError:
        stat = None
    return (str(resolved), stat.st_size, stat.st_mtime_ns) if resolved is not None and stat is not None else (binary,)


def _route(path: Path, entry: dict, payload: dict, cancel_event: threading.Event | None) -> str:
    """``sup`` et ``matroska`` : lecture native ; ``ffmpeg`` : producteur en flux."""
    if path.suffix.lower() == ".sup" and str(entry.get("codec_name") or "").lower() == PGS_CODEC:
        return "sup"
    return "matroska" if _native(path, payload, int(entry["index"]), cancel_event) else "ffmpeg"


class ImageStreamError(SubtitleSyncError):
    """Fichier sans sous-titre image, ou flux désigné qui n'est ni PGS ni VobSub : requête à corriger."""


def stream_entry(path: Path, payload: dict, stream: int | str, ffprobe: str,
                 cancel_event: threading.Event | None, cache: PreparationCache | None) -> dict | None:
    """Entrée de sonde du flux désigné (mêmes sélecteurs que la lecture des répliques : simples par la sonde, les
    autres par FFprobe) ; ``None`` : aucun flux unique."""
    spec = stream.rstrip("?") if isinstance(stream, str) else stream
    index = resolve_subtitle_stream(payload, spec)
    if index is None and isinstance(spec, str):
        try:
            _answered, entries = select_stream_probe(path, ffprobe_stream_spec(spec), ffprobe, cancel_event, cache)
        except _NativeUnavailable:
            entries = []
        index = int(entries[0]["index"]) if len(entries) == 1 else None
    return next((item for item in _payload_streams(payload) if str(item.get("index")) == str(index)), None) \
        if index is not None else None


def _resolve(path: Path, payload: dict, stream: int | str | None, ffprobe: str,
             cancel_event: threading.Event | None, cache: PreparationCache | None) -> dict:
    """Entrée de sonde du flux désigné ; omis : premier sous-titre image du fichier."""
    if stream is None:
        found = next((item for item in _payload_streams(payload)
                      if str(item.get("codec_name") or "").lower() in BITMAP_CODECS), None)
        if found is None:
            raise ImageStreamError(f"{path.name} : aucun sous-titre image (PGS, VobSub).")
        return found
    entry = stream_entry(path, payload, stream, ffprobe, cancel_event, cache)
    if entry is None:
        raise missing_stream(stream, path)
    codec = str(entry.get("codec_name") or "").lower()
    if codec not in BITMAP_CODECS:
        raise ImageStreamError(f"Flux {entry.get('index')} de {path.name} : ni PGS ni VobSub "
                               f"({codec or 'codec inconnu'}).")
    return entry


def _estimate(path: Path, entry: dict, payload: dict, cancel_event: threading.Event | None) -> tuple[int, bool]:
    """(octets attendus, borne basse) : taille d'un ``.sup``, ``NUMBER_OF_BYTES`` des statistiques Matroska de la piste
    (octets stockés, jamais plus que décodés), sinon inconnus."""
    suffix = path.suffix.lower()
    if suffix == ".sup":
        try:
            return path.stat().st_size, True
        except OSError:
            return 0, False
    found = _matroska_track(path, payload, int(entry["index"]), cancel_event)
    if found is not None:
        stored = track_statistic(*found, "NUMBER_OF_BYTES")
        if stored is not None:
            return stored, True
    return 0, False


def _metadata_bytes(path: Path, cancel_event: threading.Event | None) -> int:
    """TrackEntry qu'un lecteur Matroska matérialise pour ``path`` (borne : taille de Tracks × copies) ; parcours
    éventuel des Clusters annulable."""
    if path.suffix.lower() not in MATROSKA_SUFFIXES:
        return 0
    from core.matroska.reader import MatroskaReader

    try:
        reader = MatroskaReader(path)
        reader.on_cluster = lambda: _check(cancel_event)
        return READER_COPIES * reader.tracks_bytes()
    except (OSError, ValueError):
        return 0


def _matroska_track(path: Path, payload: dict, index: int,
                    cancel_event: threading.Event | None) -> tuple[MatroskaReader, MatroskaTrack] | None:
    """Lecteur et piste d'un Matroska dont les TrackEntry sont les flux de FFmpeg, sinon ``None``."""
    if path.suffix.lower() not in MATROSKA_SUFFIXES or not _tracks_match_streams(path, payload, cancel_event):
        return None
    from core.matroska.reader import MatroskaReader

    try:
        reader = MatroskaReader(path)
        reader.on_cluster = lambda: _check(cancel_event)  # parcours éventuel jusqu'aux balises de fin
        return reader, reader.tracks()[index]
    except (OSError, ValueError, IndexError):
        return None


def _native(path: Path, payload: dict, index: int, cancel_event: threading.Event | None) -> bool:
    """Matroska lu en natif : TrackEntry = flux FFmpeg et ``TrackTimestampScale`` de 1 (sinon producteur FFmpeg, qui
    en tient compte)."""
    found = _matroska_track(path, payload, index, cancel_event)
    return found is not None and abs(track_timestamp_scale(found[1].raw_entry) - 1.0) <= 1e-9


class _CancelWatch:
    """Producteurs FFmpeg tués dès l'annulation : une lecture bloquée sur le pipe s'arrête aussitôt."""

    def __init__(self, cancel_event: threading.Event | None) -> None:
        self._cancel = cancel_event
        self._processes: set[subprocess.Popen] = set()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        if cancel_event is not None:
            self._thread = threading.Thread(target=self._watch, name="subtitle-source-cancel", daemon=True)
            self._thread.start()

    def cancelled(self) -> bool:
        return self._cancel is not None and self._cancel.is_set()

    def check(self) -> None:
        if self.cancelled():
            raise SubtitleSyncError(CANCELLED_MESSAGE)

    def register(self, process: subprocess.Popen) -> None:
        with self._lock:
            self._processes.add(process)
        if self.cancelled():
            self._kill()

    def unregister(self, process: subprocess.Popen) -> None:
        with self._lock:
            self._processes.discard(process)

    def _kill(self) -> None:
        from core.subprocess_utils import kill_process_tree

        with self._lock:
            processes = list(self._processes)
        for process in processes:
            kill_process_tree(process, timeout=0.5)

    def _watch(self) -> None:
        assert self._cancel is not None
        while not self._stop.is_set():
            if self._cancel.wait(_WATCH_S):
                self._kill()
                return

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)


def _streamed(path: Path, index: int, codec: str, *, ffmpeg: str, watch: _CancelWatch, budget: DecodeBudget | None,
              on_kept: Callable[[int], None] | None, on_temporary: Callable[[int], None] | None,
              on_settle: Callable[[int], None] | None, work_dir: Path | None) -> PgsTrack | VobSubTrack:
    """Piste lue par un producteur FFmpeg (copie en Matroska sur un pipe, origine retirée par FFmpeg) ; tampons du
    producteur débités jusqu'à l'épuisement de ses blocs, qui le ferme (erreur : débit laissé au propriétaire)."""
    from core.runner import TaskCancelledError
    from core.workflows.common.native_stream_inputs import STREAM_READ_BUFFER_BYTES, StreamInputs, StreamTrackSpec

    if on_temporary is not None:
        on_temporary(STREAM_READ_BUFFER_BYTES)
    track: PgsTrack | VobSubTrack
    with ExitStack() as stack:
        folder = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="muxiveo-subtitles-", dir=work_dir)))
        inputs = stack.enter_context(StreamInputs(ffmpeg, folder, ffprobe_bin=None, cancelled=watch.cancelled,
                                                  register=watch.register, unregister=watch.unregister))
        try:
            reader = inputs.open(StreamTrackSpec(path, index, "subtitle", codec))
            tracks = reader.tracks()
            if len(tracks) != 1:
                raise SubtitleSyncError(f"Flux {index} de {path.name} : {len(tracks)} pistes reçues de FFmpeg.")
            buffers = STREAM_READ_BUFFER_BYTES if on_temporary is not None else 0  # rendus avec le producteur
            if codec == PGS_CODEC:
                track = pgs.track_from_reader(reader, tracks[0], on_cluster=watch.check, budget=budget,
                                              on_kept=on_kept, on_temporary=on_temporary, on_settle=on_settle,
                                              buffers=buffers)
            else:
                track = vobsub.track_from_reader(reader, tracks[0], on_cluster=watch.check, budget=budget,
                                                 on_kept=on_kept, on_temporary=on_temporary, on_settle=on_settle,
                                                 buffers=buffers)
        except TaskCancelledError as exc:
            raise SubtitleSyncError(CANCELLED_MESSAGE) from exc
        except (RuntimeError, OSError, ValueError) as exc:
            watch.check()
            raise SubtitleSyncError(f"Lecture du flux {index} de {path.name} par FFmpeg impossible ({exc}).") from exc
    return track


def _read(path: Path, entry: dict, payload: dict, route: str, *, ffmpeg: str, cancel_event: threading.Event | None,
          budget: DecodeBudget | None, on_kept: Callable[[int], None] | None,
          work_dir: Path | None, on_temporary: Callable[[int], None] | None = None,
          on_settle: Callable[[int], None] | None = None) -> BitmapTrack:
    from core.subtitles.cues import stream_language
    from core.workflows.common.audio_timestamps import ffmpeg_input_origin, standalone_subtitle_shift

    index = int(entry["index"])
    codec = str(entry.get("codec_name") or "").lower()
    language = stream_language(path, entry)

    watch = _CancelWatch(cancel_event)
    try:
        track: PgsTrack | VobSubTrack
        if route == "sup":
            track = pgs.read_pgs(path, cancel_event=cancel_event, budget=budget, on_kept=on_kept,
                                 on_temporary=on_temporary, on_settle=on_settle)
        elif route == "matroska" and codec == PGS_CODEC:
            track = pgs.read_pgs(path, index, cancel_event=cancel_event, budget=budget, on_kept=on_kept,
                                 on_temporary=on_temporary, on_settle=on_settle)
        elif route == "matroska":
            track = vobsub.read_vobsub(path, index, cancel_event=cancel_event, budget=budget, on_kept=on_kept,
                                       on_temporary=on_temporary, on_settle=on_settle)
        else:
            track = _streamed(path, index, codec, ffmpeg=ffmpeg, watch=watch, budget=budget, on_kept=on_kept,
                              on_temporary=on_temporary, on_settle=on_settle, work_dir=work_dir)
    except BudgetExceeded as exc:
        raise StoreRefused(f"Sous-titres : flux {index} de {path.name} refusé, mémoire de lecture insuffisante "
                           f"({exc}).") from exc
    finally:
        watch.close()
    watch.check()
    reading = round(ffmpeg_input_origin(payload, [index], ffmpeg=ffmpeg) * 1_000_000_000)
    return BitmapTrack(track, 0 if route == "ffmpeg" else reading, route, codec, index, language,
                       standalone_origin_ns=round(standalone_subtitle_shift(payload, index, ffmpeg=ffmpeg)
                                                  * 1_000_000_000),
                       flags=active_dispositions(entry), title=str((entry.get("tags") or {}).get("title") or ""))


def active_dispositions(entry: dict | None) -> frozenset[str]:
    """Dispositions actives d'un flux FFprobe."""
    return frozenset(name for name, active in ((entry or {}).get("disposition") or {}).items() if active)


def read_bitmap_track(path: Path, stream: int | str | None = None, *, ffmpeg: str = "ffmpeg",
                      ffprobe: str = "ffprobe", cancel_event: threading.Event | None = None,
                      budget: DecodeBudget | None = None, on_kept: Callable[[int], None] | None = None,
                      cache: PreparationCache | None = None, work_dir: Path | None = None) -> BitmapTrack:
    """Piste PGS ou VobSub de ``path`` (sélecteur de flux comme pour les répliques texte), sans le magasin."""
    path = Path(path)
    payload = cached_subtitle_payload(path, ffprobe, cancel_event, cache)
    entry = _resolve(path, payload, stream, ffprobe, cancel_event, cache)
    return _read(path, entry, payload, _route(path, entry, payload, cancel_event), ffmpeg=ffmpeg,
                 cancel_event=cancel_event, budget=budget, on_kept=on_kept, work_dir=work_dir)


def bitmap_request(path: Path, stream: int | str | None = None, *, ffmpeg: str = "ffmpeg",
                   ffprobe: str = "ffprobe", cancel_event: threading.Event | None = None,
                   cache: PreparationCache | None = None, work_dir: Path | None = None,
                   store: SubtitleTrackStore | None = None) -> TrackRequest:
    """Requête du magasin pour une piste image : sonde faite ici (flux, codec) ; route et taille attendue lues sous un
    compte du magasin, sauf pour une piste déjà gardée ou en cours de lecture (rejointe sans rien relire)."""
    path = Path(path)
    target = store or shared_store()
    payload = cached_subtitle_payload(path, ffprobe, cancel_event, cache)
    entry = _resolve(path, payload, stream, ffprobe, cancel_event, cache)
    key = source_key(path, int(entry["index"]), ffmpeg)
    if key is None:
        raise SubtitleSyncError(f"{path.name} : fichier illisible.")
    route: str | None = None
    estimate, at_least = 0, False
    if not target.knows(key):
        with target.account() as account:
            try:
                account.reserve(2 * _metadata_bytes(path, cancel_event), cancel_event)  # deux lecteurs au plus
            except StoreRefused as exc:
                raise StoreRefused(f"Sous-titres : métadonnées des pistes de {path.name} refusées ({exc}).") from exc
            route = _route(path, entry, payload, cancel_event)
            estimate, at_least = _estimate(path, entry, payload, cancel_event)

    def read(load: TrackLoad) -> BitmapTrack:
        chosen = route
        if chosen is None:  # piste rejointe puis disparue : route décidée ici, métadonnées débitées le temps de le faire
            metadata = 2 * _metadata_bytes(path, load.cancel_event)
            load.grow_temporary(metadata)
            chosen = _route(path, entry, payload, load.cancel_event)
            load.grow_temporary(-metadata)
        return replace(_read(path, entry, payload, chosen, ffmpeg=ffmpeg, cancel_event=load.cancel_event,
                             budget=load.budget, on_kept=load.grow, on_temporary=load.grow_temporary,
                             on_settle=load.settle, work_dir=work_dir), key=key)

    return TrackRequest(key, read, estimate, at_least)


def load_bitmap_track(path: Path, stream: int | str | None = None, *, store: SubtitleTrackStore | None = None,
                      pin: bool = False, cancel_event: threading.Event | None = None, ffmpeg: str = "ffmpeg",
                      ffprobe: str = "ffprobe", cache: PreparationCache | None = None) -> BitmapTrack:
    """Piste image chargée par le magasin (``pin`` : épinglée, à rendre par ``store.unpin(clé)``)."""
    request = bitmap_request(path, stream, ffmpeg=ffmpeg, ffprobe=ffprobe, cancel_event=cancel_event, cache=cache,
                             store=store)
    return (store or shared_store()).get(request, cancel_event=cancel_event, pin=pin)


def load_bitmap_pair(reference: tuple[Path, int | str | None], target: tuple[Path, int | str | None], *,
                     store: SubtitleTrackStore | None = None, pin: bool = False,
                     cancel_event: threading.Event | None = None, ffmpeg: str = "ffmpeg", ffprobe: str = "ffprobe",
                     cache: PreparationCache | None = None) -> tuple[BitmapTrack, BitmapTrack]:
    """Référence et cible admises ensemble par le magasin ; si elles ne peuvent cohabiter : refus immédiat."""
    requests = [bitmap_request(path, stream, ffmpeg=ffmpeg, ffprobe=ffprobe, cancel_event=cancel_event, cache=cache,
                               store=store) for path, stream in (reference, target)]
    return (store or shared_store()).get_pair(*requests, cancel_event=cancel_event, pin=pin)


#: Version du calcul des empreintes (clé du magasin) ; octets gardés par empreinte (vignette 16 × 128 en flottants
#: 32 bits, boîte, lignes, objet).
SIGNATURES_VERSION = 1
SIGNATURE_BYTES = THUMB_ROWS * THUMB_COLUMNS * 4 + 1024


def _signature_states(track: BitmapTrack) -> list:
    """Un état par clé d'image (même clé ⇒ même image, même empreinte)."""
    seen: dict[str, object] = {}
    for state in track.track.states:
        if state.key and state.key not in seen:
            seen[state.key] = state
    return list(seen.values())


def _signatures(track: BitmapTrack, states: list, budget: DecodeBudget, cancel_event: threading.Event | None,
                on_kept: Callable[[int], None] | None) -> dict[str, ImageSignature | None]:
    module = pgs if isinstance(track.track, PgsTrack) else vobsub
    found: dict[str, ImageSignature | None] = {}
    for state in states:
        if cancel_event is not None and cancel_event.is_set():
            raise SubtitleSyncError(CANCELLED_MESSAGE)
        if on_kept is not None:
            on_kept(SIGNATURE_BYTES)
        found[state.key] = module.state_signature(state, budget=budget)
    return found


def bitmap_signatures(track: BitmapTrack, *, store: SubtitleTrackStore | None = None,
                      cancel_event: threading.Event | None = None) -> dict[str, ImageSignature | None]:
    """Empreintes des images d'une piste (clé d'image → empreinte, ``None`` : état incomplet ou rendu refusé),
    gardées par le magasin à côté de la piste (calculées une fois) ; piste lue hors du magasin : calculées ici."""
    states = _signature_states(track)
    if track.key is None:
        return _signatures(track, states, DecodeBudget(), cancel_event, None)

    def read(load: TrackLoad) -> dict[str, ImageSignature | None]:
        return _signatures(track, states, load.budget, load.cancel_event, load.grow)

    request = TrackRequest((track.key, "signatures", SIGNATURES_VERSION), read, len(states) * SIGNATURE_BYTES)
    return (store or shared_store()).get(request, cancel_event=cancel_event)


__all__ = ["BITMAP_CODECS", "BITMAP_READER_VERSION", "BitmapTrack", "ImageStreamError", "SIGNATURES_VERSION",
           "SIGNATURE_BYTES", "bitmap_request", "bitmap_signatures", "load_bitmap_pair", "load_bitmap_track",
           "read_bitmap_track", "source_files", "source_key", "stream_entry"]
