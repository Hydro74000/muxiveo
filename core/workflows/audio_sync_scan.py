"""Analyse acoustique multi-fenêtres et localisation conservatrice des ruptures."""
from __future__ import annotations

from dataclasses import replace
import json
import math
import subprocess
import re
import threading
from typing import TYPE_CHECKING, Any

from core.bluray import analysis_input_args, analysis_probe_args, analysis_title, require_bluray_opens
from core.subprocess_utils import run_interruptible, subprocess_text_kwargs, subprocess_windows_no_window_kwargs
from core.workflows.audio_sync import (
    SYNC_AUDIO_ORIGIN_FILTER, AudioSyncError, AudioSyncReviewRequired, AudioSyncTrack, format_sync_ranges,
)
from core.workflows.cadence import active_cadence
from core.workflows.common.audio_timestamps import measured_axis_lead_ms
from core.workflows.sync_calibration import SyncCalibration, SyncSegment

if TYPE_CHECKING:
    from numpy import ndarray

# Marge de pré-roll avant la fenêtre ; le découpage exact précède les filtres
# de cadence pour conserver les coordonnées temporelles de la source.
_SEEK_PREROLL_S = 5.0

# Écart propre à la méthode de sortie (atempo) face à la mesure exacte : mesuré aux positions
# ponctuelles les plus sûres ; au-delà de cet étalement, les mesures ne concordent pas.
_OUTPUT_BIAS_POSITIONS = 4
_OUTPUT_BIAS_SPREAD_MS = 20.0

# Mesures ponctuelles exigées pour proposer leur seul décalage (fenêtres non mesurées,
# analyse continue sans conclusion).
_MIN_SAMPLES = 3
# Synchro incertaine (mesures ponctuelles seules) sous ce décalage : aucune correction, un
# avertissement seulement ; ne pas confirmer un décalage inaudible, peut-être un biais de mesure.
_UNCERTAIN_NEGLIGIBLE_MS = 10

# Vérification rapide : confiance minimale de chacune des mesures ponctuelles
# pour se passer de l'analyse continue quand le décalage est constant.
_QUICK_CHECK_MIN_CONFIDENCE = 0.9

# Noms des canaux d'ambiance des dispositions que FFmpeg expose via ffprobe.
# Les 7.1 « wide » placent aussi des canaux avant après c3 : le nombre de
# canaux seul ne permet donc pas de choisir les surrounds.
_SURROUND_BY_LAYOUT = {
    "5.1": ("BL", "BR"),
    "5.1(side)": ("SL", "SR"),
    "6.1": ("SL", "SR", "BC"),
    "6.1(back)": ("BL", "BR", "BC"),
    "7.1": ("BL", "BR", "SL", "SR"),
    "7.1(wide)": ("BL", "BR"),
    "7.1(wide-side)": ("SL", "SR"),
    "5.1.2": ("SL", "SR"),
    "5.1.2(back)": ("BL", "BR"),
    "5.1.4": ("SL", "SR"),
    "7.1.2": ("BL", "BR", "SL", "SR"),
    "7.1.4": ("BL", "BR", "SL", "SR"),
}


def _surround_channels(channels: int, layout: str) -> tuple[str, ...] | None:
    """Canaux d'ambiance d'après la disposition ; inconnue (E-AC-3 Atmos de certaines sources WEB) :
    par position en 5.1 / 7.1, l'ordre standard plaçant les surrounds après FL FR FC LFE."""
    named = _SURROUND_BY_LAYOUT.get(layout)
    if named is None and layout in ("", "unknown") and channels in (6, 8):
        return tuple(f"c{index}" for index in range(4, channels))
    return named


def origin_shift_s(stream_start: float | None, format_start: float | None, seek_s: float = 0.0) -> float:
    """Décalage d'entrée qui rend à une analyse restreinte à un flux l'origine du format (entrée à discontinuités) :
    FFmpeg prend ``max(départ + seek, départ du flux)`` ; 0 si un départ est inconnu."""
    if stream_start is None or format_start is None:
        return 0.0
    return max(0.0, stream_start - format_start - max(0.0, seek_s))


def _seek_value(seek_in: list[str]) -> float:
    """Valeur du ``-ss`` d'entrée de ``_seek_args`` (0 sans recherche)."""
    return float(seek_in[1]) if seek_in else 0.0


def _seek_args(start: float) -> tuple[list[str], list[str]]:
    """Retourne les options de seek et les filtres de découpage avant conversion de cadence.

    Les filtres commencent par `SYNC_AUDIO_ORIGIN_FILTER` : le découpage porte sur la
    chronologie de lecture, même si la piste démarre après le point de seek ou y a un trou."""
    start = max(0.0, float(start))
    pre = max(0.0, start - _SEEK_PREROLL_S)
    trim = start - pre
    return (["-ss", f"{pre:.6f}"] if pre > 0 else []), [
        SYNC_AUDIO_ORIGIN_FILTER, *([f"atrim=start={trim:.6f}", "asetpts=PTS-STARTPTS"] if trim > 0 else []),
    ]


def quick_check_enabled(options: Any, config: Any) -> bool:
    """Vérification rapide : option explicite (CLI), sinon réglage `[sync] quick_audio_check`."""
    value = getattr(options, "quick_sync_check", None)
    if value is None:
        value = getattr(config, "sync_quick_audio_check", False)
    return bool(value)


def coherent_sync_accepted(options: Any) -> bool:
    """Synchro cohérente en partie non vérifiée acceptée, sauf `--reject-coherent-sync` (CLI)."""
    return not bool(getattr(options, "reject_coherent_sync", False))


def _unverified_total_ms(ranges) -> float:
    return float(sum(stop - start for start, stop in ranges))

class SilentWindowError(AudioSyncError):
    """Corrélation impossible parce qu'un côté de la fenêtre est muet : rien à y mesurer."""


def _mostly_silent_samples(values) -> bool:
    """Échantillons à 16 kHz majoritairement muets (enveloppe 1 kHz, comme l'analyse continue)."""
    import numpy as np
    from core.workflows.audio_sync_segments import mostly_silent

    values = np.abs(np.asarray(values, dtype=float))
    return mostly_silent(values[:len(values) // 16 * 16].reshape(-1, 16).mean(axis=1))


def _timestamp(value) -> float | None:
    try:
        result = float(str(value))
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _ponctual_shift(samples, drift_threshold_ms: float) -> float | None:
    """Décalage des mesures ponctuelles : médiane si elles concordent, sinon décalage unique
    sous les seuils de perception (paliers), sinon None."""
    import numpy as np
    from core.workflows.audio_sync_segments import Anchor, imperceptible_constant

    shifts = [sample["shift_ms"] for sample in samples]
    if not shifts:
        return None
    if max(shifts) - min(shifts) <= drift_threshold_ms:
        return float(np.median(shifts))
    constant = imperceptible_constant([Anchor(round(sample["start_ms"]), round(sample["shift_ms"]),
                                              float(sample["confidence"])) for sample in samples])
    return None if constant is None else float(constant)


def _stream_spec(track) -> str:
    """Flux FFmpeg de la piste : index absolu (entier ou chaîne numérique) ou spécificateur tel que `0:a:1`."""
    index = track.stream_index
    if isinstance(index, int):
        return f"0:{index}"
    # Sans « ? » final : un flux absent fait échouer FFmpeg au lieu d'être ignoré (une autre piste serait lue).
    raw = str(index).strip().rstrip("?")
    if raw.isdigit():
        return f"0:{raw}"
    return raw


def _warn(warn, log, message: str, **fields) -> None:
    """Avertissement de l'analyse : ``warn(message, **champs)`` (code et données structurées), sinon ``log(message)``."""
    if warn is not None:
        warn(message, **fields)
    else:
        log(message)


def _zones(ranges_ms) -> list[dict[str, float]]:
    """Zones à relire sur l'axe de sortie, publiables (``start_ms`` / ``end_ms``)."""
    return [{"start_ms": round(float(start), 1), "end_ms": round(float(stop), 1)} for start, stop in ranges_ms]


class AudioSyncScanner:
    def __init__(self, ffmpeg="ffmpeg", ffprobe="ffprobe", *, window_s=60, max_offset_s=30, cancel_event=None,
                 quick_check=False, accept_coherent=False):
        """`quick_check` : décalage constant et mesures sûres → pas d'analyse continue
        (les écarts qui se compensent entre deux mesures ne sont alors pas vus).

        `accept_coherent` : une synchro cohérente en partie non vérifiée est
        acceptée avec un avertissement ; sinon `AudioSyncReviewRequired`.
        """
        self.ffmpeg, self.ffprobe = str(ffmpeg), str(ffprobe)
        self.window_s, self.max_offset_s = window_s, max_offset_s
        self.cancel_event = cancel_event
        self.quick_check = bool(quick_check)
        self.accept_coherent = bool(accept_coherent)
        # Sondes FFprobe mémorisées par fichier ou piste (les deux pistes sont décodées en parallèle).
        self._probes: dict[tuple[str, ...], Any] = {}
        self._probes_lock = threading.Lock()

    def _run(self, command: list[str], *, timeout: float, abort: threading.Event | None = None,
             **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        """Interrompt aussi les extractions FFmpeg lorsque l'utilisateur annule ou que `abort` est levé."""
        return run_interruptible(command, timeout=timeout, error=AudioSyncError,
                                 stops=[(self.cancel_event, "Analyse annulée."), (abort, "Analyse interrompue.")],
                                 timeout_message="Délai d'analyse dépassé.",
                                 **kwargs)

    def _input(self, track, seek_s: float = 0.0) -> list[str]:
        """Entrée FFmpeg : le fichier, ou la playlist Blu-ray par ``bluray:`` (un seul PlayItem, sinon refus).

        ``bluray:`` (MPEG-TS) : FFmpeg recale l'origine d'une entrée à discontinuités sur le premier des flux décodés
        (``max(départ + seek, départ du flux)``) ; analysée seule, une piste qui démarre après la playlist serait
        mesurée sur son propre départ. ``-itsoffset`` rétablit le départ de la playlist, repère du remux
        (``origin_shift_s``) ; ``seek_s`` = ``-ss`` d'entrée de la commande."""
        try:
            args = analysis_input_args(track.source_path)
            title = analysis_title(track.source_path)
        except ValueError as exc:
            raise AudioSyncError(str(exc)) from exc
        if title is None:
            return args
        shift = max(0.0, self.playlist_lead_s(track) - max(0.0, seek_s))
        return [*(["-itsoffset", f"{shift:.6f}"] if shift > 0 else []), *args]

    def playlist_lead_s(self, track) -> float:
        """Playlist Blu-ray : retard du départ de la piste sur celui de la playlist (``origin_shift_s`` sans
        recherche) ; 0 pour un fichier ordinaire."""
        try:
            if analysis_title(track.source_path) is None:
                return 0.0
        except ValueError as exc:
            raise AudioSyncError(str(exc)) from exc
        stream = self._stream(track)
        return origin_shift_s(stream.get("stream_start_s"), stream.get("format_start_s"))

    @staticmethod
    def _probe_input(track) -> list[str]:
        """Entrée FFprobe (mêmes règles que `_input`)."""
        try:
            return analysis_probe_args(track.source_path)
        except ValueError as exc:
            raise AudioSyncError(str(exc)) from exc

    def _probed(self, key: tuple[str, ...], probe):
        """Résultat de `probe()` mémorisé sous `key` ; un échec n'est pas mémorisé."""
        with self._probes_lock:
            if key in self._probes:
                return self._probes[key]
        value = probe()
        with self._probes_lock:
            self._probes[key] = value
        return value

    def duration(self, track):
        return self._probed(("duration", str(track.source_path)), lambda: self._probe_duration(track))

    def _probe_duration(self, track) -> float:
        try:
            title = analysis_title(track.source_path)
            # libbluray (par le FFprobe configuré) tranche l'ouverture : disque sans titre de 180 s, etc.
            require_bluray_opens(self.ffprobe, track.source_path, cancel_event=self.cancel_event)
        except ValueError as exc:
            raise AudioSyncError(str(exc)) from exc
        if title is not None:
            # ``bluray:`` ne donne pas de durée au format : celle de la playlist (MPLS).
            if title.duration_s <= 0:
                raise AudioSyncError("Durée audio invalide.")
            return title.duration_s
        result = self._run([self.ffprobe, "-v", "error", "-show_entries",
                                 "format=duration", "-of", "json", *self._probe_input(track)],
                                capture_output=True, timeout=30, **subprocess_text_kwargs())
        if result.returncode:
            raise AudioSyncError(result.stderr)
        duration = float(json.loads(result.stdout)["format"]["duration"])
        if duration <= 0:
            raise AudioSyncError("Durée audio invalide.")
        return duration

    def _stream(self, track) -> dict[str, Any]:
        """Codec, canaux, disposition et fréquence de la piste analysée."""
        return self._probed(("stream", str(track.source_path), str(track.stream_index)),
                            lambda: self._probe_stream(track))

    def _probe_stream(self, track) -> dict[str, Any]:
        result = self._run([self.ffprobe, "-v", "error", "-select_streams", str(track.stream_index).removeprefix("0:"),
                            "-read_intervals", "%+#1", "-show_entries",
                            "stream=codec_name,profile,channels,channel_layout,sample_rate,start_time:packet=pts_time:format=start_time",
                            "-of", "json", *self._probe_input(track)],
                           timeout=30, **subprocess_text_kwargs())
        if result.returncode:
            raise AudioSyncError("Impossible de lire la disposition audio ; revue manuelle de la synchro nécessaire.")
        try:
            payload = json.loads(result.stdout or "{}")
            stream = (payload.get("streams") or [])[0]
        except (IndexError, TypeError, ValueError, AttributeError) as exc:
            raise AudioSyncError("Disposition audio indisponible ; revue manuelle de la synchro nécessaire.") from exc
        if not isinstance(stream, dict):
            raise AudioSyncError("Disposition audio indisponible ; revue manuelle de la synchro nécessaire.")
        packets = payload.get("packets") or [{}]
        fmt = payload.get("format") or {}
        return {**stream,
                "first_packet_s": _timestamp(packets[0].get("pts_time")) if isinstance(packets[0], dict) else None,
                "stream_start_s": _timestamp(stream.get("start_time")),
                "format_start_s": _timestamp(fmt.get("start_time")) if isinstance(fmt, dict) else None}

    def start_delay_s(self, track) -> float | None:
        """Retard du premier paquet de la piste sur l'origine du fichier (None : inconnu)."""
        try:
            stream = self._stream(track)
        except AudioSyncError:
            self._check_cancelled()
            return None
        first = stream.get("first_packet_s")
        return None if first is None else first - (stream.get("format_start_s") or 0.0)

    def _decoder_args(self, track) -> list[str]:
        """DTS 5.1 au plus à 48 kHz au plus : cœur seul (`-core_only`). L'extension sans perte
        (DTS-HD MA) ne change pas l'enveloppe analysée et triple le temps de décodage. Au-delà
        (7.1, 6.1 ES, 96 kHz), le cœur n'a ni les mêmes canaux ni la même fréquence que la
        disposition sondée : décodage complet. DTS Express (LBR seul) n'a pas de cœur."""
        try:
            stream = self._stream(track)
            core_only = (stream.get("codec_name") == "dts" and stream.get("profile") != "DTS Express"
                         and 0 < int(stream.get("channels") or 0) <= 6
                         and 0 < int(stream.get("sample_rate") or 0) <= 48000)
        except AudioSyncError:
            self._check_cancelled()
            return []
        except (TypeError, ValueError):
            return []
        return ["-core_only", "1"] if core_only else []

    def samples(self, track, start, duration, cadence_filter: str | None = None,
                downmix: str | None = None) -> ndarray:
        import numpy as np
        af = ",".join(filter_part for filter_part in (downmix, cadence_filter, "highpass=f=300", "lowpass=f=3000")
                      if filter_part)
        seek_in, trim_filters = _seek_args(start)
        af = ",".join([*trim_filters, af])
        result = self._run([
            self.ffmpeg, "-v", "error", *seek_in, *self._decoder_args(track), *self._input(track, _seek_value(seek_in)),
            "-map", _stream_spec(track),
            "-t", str(duration), "-af", af,
            "-ac", "1", "-ar", "16000", "-f", "f32le", "pipe:1"],
            capture_output=True, timeout=max(120, duration * 4), **subprocess_windows_no_window_kwargs())
        if result.returncode:
            raise AudioSyncError(result.stderr.decode("utf-8", errors="replace"))
        return np.frombuffer(result.stdout, dtype="<f4").astype(float)

    def _check_cancelled(self):
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise AudioSyncError("Analyse annulée.")

    def channel_layout(self, track) -> tuple[int, str]:
        """Nombre de canaux et disposition de la piste analysée."""
        stream = self._stream(track)
        try:
            return int(stream.get("channels") or 0), str(stream.get("channel_layout") or "")
        except (TypeError, ValueError) as exc:
            raise AudioSyncError("Disposition audio indisponible ; revue manuelle de la synchro nécessaire.") from exc

    @staticmethod
    def dialogue_free_downmixes(ref_layout: tuple[int, str], donor_layout: tuple[int, str]) -> tuple[str, str] | None:
        """Mixages sans canal central : un doublage n'y modifie que peu le signal.

        5.1/7.1 : surrounds seuls (musique et effets communs aux versions).
        Stéréo : différence L−R, qui annule les dialogues centrés.
        """
        if min(ref_layout[0], donor_layout[0]) >= 6:
            reference_channels = _surround_channels(*ref_layout)
            donor_channels = _surround_channels(*donor_layout)
            if reference_channels is None or donor_channels is None:
                raise AudioSyncError("Disposition multicanal non reconnue ; revue manuelle de la synchro nécessaire.")
            return ("pan=mono|c0=" + "+".join(reference_channels),
                    "pan=mono|c0=" + "+".join(donor_channels))
        if min(ref_layout[0], donor_layout[0]) >= 2:
            return ("pan=mono|c0=c0-c1", "pan=mono|c0=c0-c1")
        return None

    def _dialogue_free_downmixes(self, reference, donor) -> tuple[str, str] | None:
        return self.dialogue_free_downmixes(self.channel_layout(reference), self.channel_layout(donor))

    @staticmethod
    def _envelope_chain(cadence_filter, downmix: str | None) -> list[str]:
        filters = [downmix or "aformat=channel_layouts=mono"]
        if cadence_filter:
            filters.append(cadence_filter)
        return [*filters, "highpass=f=300", "lowpass=f=3000", "aeval=abs(val(0))", "aresample=1000"]

    def envelope(self, track, cadence_filter=None, downmix: str | None = None, *,
                 abort: threading.Event | None = None) -> ndarray:
        """Décode une fois la piste en enveloppe 1 kHz (4 Mo par 1000 s).

        Le sous-échantillonnage suit le redressement, après le mixage mono
        (`downmix` : filtre pan remplaçant le mixage de tous les canaux).
        Aucun seek ; chronologie de lecture (`SYNC_AUDIO_ORIGIN_FILTER`, comme la réécriture) :
        l'échantillon n vaut n ms de lecture, départ tardif et trous comblés de silence.
        """
        import numpy as np
        result = self._run([
            self.ffmpeg, "-nostdin", "-v", "error", *self._decoder_args(track), *self._input(track),
            "-map", _stream_spec(track),
            "-af", ",".join([SYNC_AUDIO_ORIGIN_FILTER, *self._envelope_chain(cadence_filter, downmix)]),
            "-ac", "1", "-ar", "1000", "-f", "f32le", "pipe:1",
        ], timeout=max(120, self.duration(track) * 2), abort=abort, **subprocess_windows_no_window_kwargs())
        if result.returncode:
            raise AudioSyncError(result.stderr.decode("utf-8", errors="replace"))
        return np.frombuffer(result.stdout, dtype="<f4")

    def envelope_mixes(self, track, cadence_filter, downmixes: tuple[str | None, ...], *,
                       abort: threading.Event | None = None) -> list[ndarray]:
        """Enveloppes de plusieurs mixages (`envelope`) en une seule lecture du fichier.

        La lecture du conteneur entier (vidéo comprise) domine le temps d'analyse :
        une passe par mixage le relirait. Valeurs identiques à `envelope`, voie par voie.
        """
        import numpy as np
        count = len(downmixes)
        # Origine dans chaque branche : avant asplit, aresample adopterait le format commun aux
        # branches (le mono de la première) et la branche hors dialogues perdrait ses canaux.
        graph = [f"[{_stream_spec(track)}]asplit={count}" + "".join(f"[s{i}]" for i in range(count))]
        graph += [f"[s{i}]" + ",".join([SYNC_AUDIO_ORIGIN_FILTER, *self._envelope_chain(cadence_filter, downmix),
                                        "aformat=sample_fmts=flt:channel_layouts=mono"]) + f"[e{i}]"
                  for i, downmix in enumerate(downmixes)]
        graph.append("".join(f"[e{i}]" for i in range(count)) + f"amerge=inputs={count}[out]")
        result = self._run([
            self.ffmpeg, "-nostdin", "-v", "error", *self._decoder_args(track), *self._input(track),
            "-filter_complex", ";".join(graph), "-map", "[out]", "-f", "f32le", "pipe:1",
        ], timeout=max(120, self.duration(track) * 2), abort=abort, **subprocess_windows_no_window_kwargs())
        if result.returncode:
            raise AudioSyncError(result.stderr.decode("utf-8", errors="replace"))
        values = np.frombuffer(result.stdout, dtype="<f4")
        frames = values[:len(values) // count * count].reshape(-1, count)
        return [np.ascontiguousarray(frames[:, i]) for i in range(count)]

    def _envelopes(self, reference, donor, cadence_filter=None,
                   downmixes: tuple[str, str] | None = None) -> tuple[ndarray, ndarray]:
        return self._envelope_pairs(reference, donor, cadence_filter, (downmixes,))[0]

    def _envelope_pairs(self, reference, donor, cadence_filter,
                        mixes: tuple[tuple[str, str] | None, ...]) -> list[tuple[ndarray, ndarray]]:
        """Décode les deux pistes en parallèle (deux FFmpeg simultanés), chacune une seule fois
        pour tous les `mixes` (paires référence/donneur, None = mixage mono complet).

        Le premier échec interrompt l'autre décodage ; c'est lui qui est remonté.
        """
        from concurrent.futures import ThreadPoolExecutor
        abort = threading.Event()
        failures: list[BaseException] = []

        def decode(track, cadence, downmixes: tuple[str | None, ...]):
            try:
                if len(downmixes) == 1:
                    return [self.envelope(track, cadence, downmix=downmixes[0], abort=abort)]
                return self.envelope_mixes(track, cadence, downmixes, abort=abort)
            except BaseException as exc:
                failures.append(exc)
                abort.set()
                raise

        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="audio-envelope") as pool:
            reference_future = pool.submit(decode, reference, None, tuple(None if mix is None else mix[0] for mix in mixes))
            donor_future = pool.submit(decode, donor, cadence_filter,
                                       tuple(None if mix is None else mix[1] for mix in mixes))
        if failures:
            raise failures[0]
        return list(zip(reference_future.result(), donor_future.result()))

    def pitch_samples(self, track, start, duration, cadence_filter: str | None = None) -> ndarray:
        """Extrait les échantillons audio sans filtre passe-bande agressif pour l'analyse F0 et spectrale."""
        import numpy as np
        af = "lowpass=f=4000"
        if cadence_filter:
            af = f"{cadence_filter},{af}"
        seek_in, trim_filters = _seek_args(start)
        af = ",".join([*trim_filters, af])
        result = self._run([
            self.ffmpeg, "-v", "error", *seek_in, *self._decoder_args(track), *self._input(track, _seek_value(seek_in)),
            "-map", _stream_spec(track),
            "-t", str(duration), "-af", af,
            "-ac", "1", "-ar", "16000", "-f", "f32le", "pipe:1"],
            capture_output=True, timeout=max(120, duration * 4), **subprocess_windows_no_window_kwargs())
        if result.returncode:
            return np.array([], dtype=float)
        return np.frombuffer(result.stdout, dtype="<f4").astype(float)

    def _analyze_cadence_pitch(
        self,
        reference: AudioSyncTrack,
        donor: AudioSyncTrack,
        p_ref: float,
        offset_ms: float,
        cadence_mismatch,
        duration: float = 4.0,
        donor_start: float | None = None,
    ):
        """Exécute l'analyse acoustique de hauteur tonale (F0 et spectre de Welch).

        `donor_start` : instant de la cible à analyser, si `offset_ms` n'a pas été mesuré sur la
        chronologie convertie (sinon déduit de `p_ref`, `offset_ms` et de la cadence).
        None : analyse impossible à cet endroit (extrait trop court, passage muet, échec d'outil).
        """
        from core.workflows.cadence_pitch import inaudible_pitch_choice

        if (inaudible := inaudible_pitch_choice(cadence_mismatch)) is not None:
            # Écart de hauteur inaudible : choix de méthode sans extraction (même si elle échouerait).
            return inaudible
        try:
            from core.workflows.cadence import CadenceAudioMethod, build_cadence_audio_filter
            from core.workflows.cadence_pitch import analyze_cadence_pitch

            speed_factor = getattr(cadence_mismatch, "speed_factor", 1.0)
            p_donor = (donor_start if donor_start is not None
                       else max(0.0, (p_ref - offset_ms / 1000.0) * speed_factor))

            filter_ase = build_cadence_audio_filter(cadence_mismatch, CadenceAudioMethod.ASETRATE)
            filter_ate = build_cadence_audio_filter(cadence_mismatch, CadenceAudioMethod.ATEMPO)

            ref_samples = self.pitch_samples(reference, p_ref, duration)
            donor_ase_samples = self.pitch_samples(donor, p_donor, duration, cadence_filter=filter_ase)
            donor_ate_samples = self.pitch_samples(donor, p_donor, duration, cadence_filter=filter_ate)

            if len(ref_samples) < 16000 or len(donor_ase_samples) < 16000 or len(donor_ate_samples) < 16000:
                return None
            if _mostly_silent_samples(ref_samples) or _mostly_silent_samples(donor_ase_samples):
                # Passage muet (ouverture, logos) : hauteur inexploitable, une autre fenêtre est essayée.
                return None

            return analyze_cadence_pitch(
                ref_samples,
                donor_ase_samples,
                donor_ate_samples,
                sr=16000,
                mismatch=cadence_mismatch,
            )
        except Exception:
            # Annulation : jamais confondue avec une analyse sans conclusion (atempo décidé à tort).
            self._check_cancelled()
            return None

    def _with_output_method_bias(self, calibration: SyncCalibration, reference: AudioSyncTrack,
                                 donor: AudioSyncTrack, samples, window: float, measure_method: str,
                                 measure_kwargs: dict[str, Any], log,
                                 samples_filter: str | None = None,
                                 sample_mixes=None) -> SyncCalibration:
        """Synchro mesurée en `measure_method`, sortie dans une autre méthode : l'écart propre à
        celle-ci (atempo : avance de 6 à 22 ms selon cadence et débit, fenêtres WSOLA), mesuré aux
        positions les plus sûres, est ajouté à toute la synchro. Moins de 3 mesures
        concordantes : synchro de la mesure conservée (écart inférieur au seuil de perception).

        `samples_filter` : filtre des mesures ponctuelles ; égal au filtre exact, elles sont reprises
        telles quelles (même position, fenêtre et options) au lieu d'être refaites.
        `sample_mixes` : mixage hors dialogues de chaque mesure (aligné sur `samples`), repris par
        les deux mesures de sa position."""
        import numpy as np
        from core.workflows.cadence import build_cadence_audio_filter

        mismatch = calibration.active_cadence
        # Méthode « auto » non tranchée : filtre atempo à l'application.
        output_method = calibration.cadence_audio_method if calibration.cadence_audio_method != "auto" else "atempo"
        if mismatch is None or output_method == measure_method:
            return calibration
        exact_filter = build_cadence_audio_filter(mismatch, measure_method)
        output_filter = build_cadence_audio_filter(mismatch, output_method)
        differences: list[float] = []
        exact_measured = 0
        reuse = samples_filter == exact_filter
        mixes = list(sample_mixes) if sample_mixes is not None and len(sample_mixes) == len(samples) \
            else [None] * len(samples)
        ranked = sorted(zip(samples, mixes), key=lambda item: -item[0]["confidence"])
        for sample, mix in ranked[:_OUTPUT_BIAS_POSITIONS]:
            self._check_cancelled()
            position = sample["start_ms"] / 1000.0
            kwargs = {"downmixes": mix} if mix else measure_kwargs
            try:
                if reuse:
                    exact = sample["shift_ms"]
                else:
                    exact, _ = self.measure(reference, donor, position, window, cadence_filter=exact_filter,
                                            speed_factor=mismatch.speed_factor, **kwargs)
                exact_measured += 1
                applied, _ = self.measure(reference, donor, position, window, cadence_filter=output_filter,
                                          speed_factor=mismatch.speed_factor, **kwargs)
            except AudioSyncError:
                self._check_cancelled()
                continue
            self._check_cancelled()
            differences.append(applied - exact)
        if not differences and exact_measured and calibration.cadence_method_auto:
            # Mode auto : la méthode de sortie ne corrèle nulle part, la mesure oui ; la corrélation
            # prime sur l'heuristique de hauteur.
            log(f"Cadence : seule la méthode '{measure_method}' corrèle (repli automatique), retenue.")
            return replace(calibration, cadence_audio_method=measure_method)
        if len(differences) < 3 or max(differences) - min(differences) > _OUTPUT_BIAS_SPREAD_MS:
            log(f"Écart propre à la méthode '{output_method}' non mesurable : synchro de la mesure "
                f"'{measure_method}' conservée (écart attendu inférieur à 25 ms).")
            return calibration
        bias = float(np.median(differences))
        log(f"Méthode '{output_method}' : écart de {bias:+.1f} ms face à la mesure '{measure_method}', compensé.")
        return replace(
            calibration,
            segments=tuple(SyncSegment(segment.start_ms, segment.shift_ms + bias) for segment in calibration.segments),
            samples=tuple({**item, "shift_ms": item["shift_ms"] + bias} for item in calibration.samples),
        )

    def resolve_cadence_method(self, reference: AudioSyncTrack, donor: AudioSyncTrack,
                               calibration: SyncCalibration, log=lambda message: None) -> SyncCalibration:
        """Méthode « auto » d'une conversion de cadence réglée sans mesure, tranchée par la hauteur.

        Point analysé : milieu du plus long morceau joué de la calibration. Le décalage y est
        d'abord mesuré (réglage manuel encore approximatif, studio ouvert à 0 ms) ; sans
        corrélation, celui de la calibration. Sans conclusion, « atempo » (hauteur de la cible
        conservée), comme le filtre d'une méthode « auto ».
        """
        from core.workflows.cadence import build_cadence_audio_filter

        mismatch = calibration.active_cadence
        if mismatch is None or not calibration.cadence_method_undecided:
            return calibration
        duration_s = self.duration(reference)
        end_ms = duration_s * 1000.0
        played = [(start, min(stop, end_ms), index) for start, stop, index in calibration.output_ranges()
                  if min(stop, end_ms) > start]
        analysis = None
        if played:
            start, stop, index = max(played, key=lambda item: item[1] - item[0])
            middle_s = (start + stop) / 2000.0
            window = min(self.window_s, duration_s / 3)
            window_start = max(0.0, min(middle_s - window / 2, duration_s - window))
            try:
                offset_ms, _confidence = self.measure(
                    reference, donor, window_start, window,
                    cadence_filter=build_cadence_audio_filter(mismatch, "asetrate"),
                    speed_factor=mismatch.speed_factor,
                )
            except AudioSyncError:
                self._check_cancelled()
                offset_ms = calibration.segments[index].shift_ms
            analysis = self._analyze_cadence_pitch(
                reference, donor, window_start + window / 2 - 2.0, offset_ms, mismatch,
            )
        if analysis is None:
            log("Analyse de hauteur impossible : méthode 'atempo' (hauteur de la cible conservée).")
            return replace(calibration, cadence_audio_method="atempo", cadence_method_auto=True)
        log(f"Analyse acoustique de cadence : méthode '{analysis.selected_method}' sélectionnée — {analysis.details}")
        return replace(calibration, cadence_audio_method=analysis.selected_method, cadence_pitch_analysis=analysis,
                       cadence_method_auto=True)

    def black_transitions(self, track, start, duration):
        # Vidéo décodée : origine recalée sur son départ (celui de la playlist sur un disque, la vidéo ouvrant le
        # PlayItem) ; le décalage d'une piste audio ne s'y applique pas.
        try:
            source = analysis_input_args(track.source_path)
        except ValueError as exc:
            raise AudioSyncError(str(exc)) from exc
        result = self._run([self.ffmpeg, "-nostdin", "-hide_banner", "-ss", str(start),
            *source, "-t", str(duration), "-an", "-sn",
            "-vf", "blackdetect=d=0.08:pix_th=0.1", "-f", "null", "-"],
            timeout=max(120, duration * 4), **subprocess_text_kwargs())
        if result.returncode:
            return []  # Source audio seule : pas de candidat vidéo.
        return [start + (float(a) + float(b)) / 2 for a, b in
                re.findall(r"black_start:([\d.]+) black_end:([\d.]+)", result.stderr)]

    @staticmethod
    def correlate(reference, donor, max_offset_ms=10000):
        """Corrélation FFT des enveloppes à 1 ms, normalisée par recouvrement."""
        import numpy as np
        def envelope(values):
            size = len(values) // 16
            if size < 100:
                raise AudioSyncError("Fenêtre audio insuffisante.")
            values = np.sqrt(np.mean(np.square(values[:size * 16].reshape(size, 16)), axis=1))
            return values - values.mean()
        a, b = envelope(reference), envelope(donor)
        n = min(len(a), len(b))
        a, b = a[:n], b[:n]
        size = 1 << (2 * n - 1).bit_length()
        corr = np.fft.irfft(np.fft.rfft(a, size) * np.conj(np.fft.rfft(b, size)), size)
        limit = min(int(max_offset_ms), n // 3)
        lags = np.arange(-limit, limit + 1)
        pa, pb = np.r_[0, np.cumsum(a * a)], np.r_[0, np.cumsum(b * b)]
        left_a, left_b = np.maximum(lags, 0), np.maximum(-lags, 0)
        count = n - np.abs(lags)
        denominator = np.sqrt((pa[left_a + count] - pa[left_a]) * (pb[left_b + count] - pb[left_b]))
        scores = corr[lags % size] / np.maximum(denominator, 1e-20)
        best = int(np.argmax(scores))
        confidence = float(scores[best])
        outside = scores[np.abs(lags - lags[best]) > 40]
        margin = confidence - float(outside.max()) if outside.size else confidence
        if confidence < 0.35 or margin < 0.04 or best in {0, len(scores) - 1}:
            raise AudioSyncError("Corrélation insuffisante ou ambiguë ; calibration manuelle requise.")
        return float(lags[best]), min(1.0, confidence)

    def measure(
        self,
        reference,
        donor,
        start,
        duration,
        cadence_filter: str | None = None,
        speed_factor: float = 1.0,
        downmixes: tuple[str, str] | None = None,
    ):
        p_donor = start * speed_factor
        if downmixes is None:
            reference_samples = self.samples(reference, start, duration)
            donor_samples = self.samples(donor, p_donor, duration, cadence_filter=cadence_filter)
        else:
            reference_samples = self.samples(reference, start, duration, downmix=downmixes[0])
            donor_samples = self.samples(donor, p_donor, duration, cadence_filter=cadence_filter,
                                         downmix=downmixes[1])
        try:
            return self.correlate(
                reference_samples, donor_samples,
                self.max_offset_s * 1000,
            )
        except AudioSyncError as exc:
            # Logos d'un seul côté, piste qui démarre plus tard : la fenêtre ne porte aucune synchro.
            if _mostly_silent_samples(reference_samples) or _mostly_silent_samples(donor_samples):
                raise SilentWindowError("Fenêtre muette d'un côté.") from exc
            raise

    def _verify_acoustic_cadence(self, reference, donor, candidates, samples, sample_mixes, window: float,
                                 drift_threshold_ms: float, detect_cuts: bool, measure_kwargs, log):
        """(conversion, méthode de mesure, mesures) d'une conversion déduite de la pente, confirmée
        par de nouvelles mesures sur les mêmes fenêtres ; None si aucune ne tient.

        Chaque fenêtre est remesurée (même mixage) dans la durée commune du rapport essayé, en
        asetrate puis, si une fenêtre échoue, en atempo sur toutes : une fenêtre perdue écarte la
        conversion. Décalages constants : retenue. Sinon, avec l'analyse continue (coupes
        possibles), celle dont le plus de mesures voisines restent égales (au moins la moitié et
        davantage que sans elle ; à égalité, la plus faible dérive entre ces voisines) : une
        dispersion réduite ne suffit pas (une coupe inclinée par un faux rapport s'y réduit aussi).
        """
        from core.workflows.cadence import build_cadence_audio_filter

        def steady(items) -> tuple[int, float]:
            """(paires voisines égales, −dérive cumulée entre elles) : plus grand = meilleur."""
            deltas = [abs(first["shift_ms"] - second["shift_ms"]) for first, second in zip(items, items[1:])]
            kept = [delta for delta in deltas if delta <= drift_threshold_ms]
            return len(kept), -sum(kept)

        def remeasure(candidate, method: str, limit: float):
            cadence_filter = build_cadence_audio_filter(candidate, method)
            measured = []
            for sample, mix in zip(samples, sample_mixes):
                self._check_cancelled()
                position = sample["start_ms"] / 1000.0
                if position + window > limit:
                    return None
                try:
                    offset, confidence = self.measure(
                        reference, donor, position, window, cadence_filter=cadence_filter,
                        speed_factor=candidate.speed_factor, **({"downmixes": mix} if mix else measure_kwargs))
                except AudioSyncError:
                    self._check_cancelled()
                    return None
                self._check_cancelled()
                measured.append({"start_ms": sample["start_ms"], "shift_ms": offset, "confidence": confidence})
            return measured

        baseline = steady(samples)
        pairs = len(samples) - 1
        reference_duration, donor_duration = self.duration(reference), self.duration(donor)
        best = None
        for candidate in candidates[:2]:
            limit = min(reference_duration, donor_duration / candidate.speed_factor)
            remeasured = None
            for method in ("asetrate", "atempo"):
                remeasured = remeasure(candidate, method, limit)
                if remeasured is not None:
                    break
            if remeasured is None:
                log(f"Cadence {candidate.description} : fenêtre(s) non remesurée(s) après conversion, écartée.")
                continue
            shifts = [item["shift_ms"] for item in remeasured]
            new_spread = max(shifts) - min(shifts)
            score = steady(remeasured)
            log(f"Cadence {candidate.description} : écart {new_spread:.1f} ms après conversion, "
                f"{score[0]}/{pairs} mesures voisines égales (contre {baseline[0]}).")
            if new_spread <= drift_threshold_ms:
                return candidate, method, remeasured
            if (detect_cuts and score[0] > baseline[0] and 2 * score[0] >= pairs
                    and (best is None or score > best[0])):
                best = (score, candidate, method, remeasured)
        return best[1:] if best is not None else None

    def _uncertain_sync(self, calibration: SyncCalibration, samples, total: int, spread: float,
                        donor: AudioSyncTrack, reason: str, log, warn) -> SyncCalibration:
        """Synchro tirée des seules mesures ponctuelles : proposée à la validation (tout le film à
        relire), ou acceptée avec un avertissement (`accept_coherent` : Hybrid, CLI). Sous
        `_UNCERTAIN_NEGLIGIBLE_MS` sans conversion de cadence : aucune correction, avertissement seul."""
        if len(samples) < _MIN_SAMPLES:
            raise AudioSyncError(f"{len(samples)} mesure(s) ponctuelle(s) sur {total} : synchro trop incertaine "
                                 f"({reason}) ; calibration manuelle requise.")
        shift = round(calibration.segments[0].shift_ms)
        message = (f"Synchro incertaine ({reason}) : décalage des mesures ponctuelles {shift:+d} ms "
                   f"({len(samples)}/{total} fenêtres concordantes, écart {spread:.0f} ms).")
        if abs(shift) < _UNCERTAIN_NEGLIGIBLE_MS and not calibration.converts_audio:
            _warn(warn, log, f"{message} Moins de {_UNCERTAIN_NEGLIGIBLE_MS} ms : aucune correction appliquée ; "
                             "vérifier à l'écoute dans le Synchro Studio si besoin.",
                  code="sync_uncertain", shift_ms=shift, windows=[len(samples), total], spread_ms=round(spread, 1))
            return replace(calibration, segments=(SyncSegment(0, 0.0),))
        if not self.accept_coherent:
            raise AudioSyncReviewRequired(message, calibration, ((0.0, self.duration(donor) * 1000.0),),
                                          kind="samples", windows=(len(samples), total), spread_ms=spread)
        whole = AudioSyncReviewRequired(message, calibration, ((0.0, self.duration(donor) * 1000.0),))
        _warn(warn, log, f"{message} Acceptée, à vérifier à l'écoute.", code="sync_unverified", kind="samples",
              zones=_zones(whole.output_ranges_ms()), windows=[len(samples), total], spread_ms=round(spread, 1))
        return calibration

    def scan(self, reference: AudioSyncTrack, donor: AudioSyncTrack, **options):
        """Synchro de ``donor`` sur ``reference`` (options : :meth:`_scan`) ; à coupes ou cadence, axe de la piste
        mesurée consigné (``SyncCalibration.axis_lead_ms``) pour les autres pistes d'un TS."""
        try:
            return self._on_measured_axis(self._scan(reference, donor, **options), donor)
        except AudioSyncReviewRequired as exc:
            exc.calibration = self._on_measured_axis(exc.calibration, donor)
            raise

    def _on_measured_axis(self, calibration: SyncCalibration, donor: AudioSyncTrack) -> SyncCalibration:
        if not isinstance(calibration, SyncCalibration) or not calibration.changes_timeline:
            return calibration
        lead = self._probed(("axis", str(donor.source_path), str(donor.stream_index)), lambda: measured_axis_lead_ms(
            donor.source_path, donor.stream_index, self.ffprobe))
        return calibration if lead is None else replace(calibration, axis_lead_ms=lead)

    def _scan(self, reference: AudioSyncTrack, donor: AudioSyncTrack, *, detect_cuts=False,
             drift_threshold_ms=25, cadence_mismatch=None, cadence_audio_method="auto",
             log=lambda message: None, warn=None, _downmixes: tuple[str, str] | None = None,
             acoustic_cadence: bool = True):
        """`warn` : avertissements (synchro cohérente acceptée) ; défaut : `log`.

        `acoustic_cadence` : conversion de cadence déduite de la dérive des mesures (réglage
        « conversion de cadence automatique » ; faux : seule `cadence_mismatch` est appliquée)."""
        import numpy as np
        from core.workflows.cadence import CadenceAudioMethod, build_cadence_audio_filter
        if drift_threshold_ms <= 0:
            raise ValueError("Le seuil de dérive doit être positif.")
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise AudioSyncError("Analyse annulée.")
        if _downmixes is None:
            for label, track in (("la référence", reference), ("la cible", donor)):
                delay = self.start_delay_s(track)
                if delay is not None and delay >= 0.001:
                    log(f"Premier paquet audio de {label} à {delay:.3f} s (rien avant) : "
                        "analyse sur la chronologie de lecture, silence compris.")

        is_auto_method = cadence_audio_method in ("auto", CadenceAudioMethod.AUTO)
        active_cadence_method = "atempo" if is_auto_method else (
            cadence_audio_method.value if isinstance(cadence_audio_method, CadenceAudioMethod) else str(cadence_audio_method)
        )
        pitch_analysis = None

        # Mesure : rééchantillonnage exact (asetrate) ; l'étirement d'atempo (WSOLA) dégrade les
        # corrélations. La méthode de sortie reste celle demandée ; son écart propre est compensé
        # à la fin (`_with_output_method_bias`).
        measure_method = "asetrate"
        filter_str = None
        speed_factor = 1.0
        if active_cadence(cadence_mismatch) is not None:
            filter_str = build_cadence_audio_filter(cadence_mismatch, measure_method)
            speed_factor = getattr(cadence_mismatch, "speed_factor", 1.0)

        donor_duration_ref = self.duration(donor) / speed_factor if speed_factor > 0 else self.duration(donor)
        duration = min(self.duration(reference), donor_duration_ref)
        window = min(self.window_s, duration / 3)
        max_pos = max(0, duration - window - min(self.max_offset_s, duration * 0.05))
        positions = np.linspace(0, max_pos, 6)
        samples: list[dict[str, Any]] = []
        # Mixage hors dialogues de chaque mesure (None : mixage de l'analyse), repris par les remesures.
        sample_mixes: list[tuple[str, str] | None] = []

        method_proven_by_fallback = False
        measure_kwargs = {"downmixes": _downmixes} if _downmixes else {}

        dialogue_free_mixes: list[tuple[str, str] | None] = []

        def _dialogue_free_mix() -> tuple[str, str] | None:
            """Mixages hors dialogues, sondés une fois (None : mono, disposition non reconnue)."""
            if not dialogue_free_mixes:
                try:
                    dialogue_free_mixes.append(self._dialogue_free_downmixes(reference, donor))
                except AudioSyncError as exc:
                    self._check_cancelled()
                    log(f"{exc} Pas de mesure hors dialogues.")
                    dialogue_free_mixes.append(None)
            return dialogue_free_mixes[0]

        def _measure_around(position: float, cadence_filter: str | None, mix: tuple[str, str] | None = None):
            """(position, décalage, confiance) ; `SilentWindowError` (renvoyée) si chaque essai est
            muet d'un côté ; None si la corrélation échoue. `mix` : mixages hors dialogues."""
            kwargs = {"downmixes": mix} if mix else measure_kwargs
            silent: SilentWindowError | None = None
            failed = False
            for nudge in (0, -4.0, 4.0, -8.0, 8.0):
                p = position + nudge
                if p < 0 or p + window > duration:
                    continue
                try:
                    off, conf = self.measure(
                        reference,
                        donor,
                        float(p),
                        window,
                        cadence_filter=cadence_filter,
                        speed_factor=speed_factor,
                        **kwargs,
                    )
                    return p, off, conf
                except SilentWindowError as exc:
                    silent = exc
                except AudioSyncError:
                    failed = True
            return silent if silent is not None and not failed else None

        skipped = failed = 0
        for position in positions:
            if self.cancel_event is not None and self.cancel_event.is_set():
                raise AudioSyncError("Analyse annulée.")
            measured = _measure_around(position, filter_str)
            if (measured is None and (is_auto_method or active_cadence_method == "atempo")
                    and measure_method == "asetrate" and not samples
                    and filter_str is not None and cadence_mismatch is not None):
                # Aucune corrélation en asetrate : retenter avec atempo avant d'abandonner. En mode
                # auto, seule cette méthode corrèle : elle devient celle de sortie.
                alternative = "atempo" if measure_method == "asetrate" else "asetrate"
                alt_filter = build_cadence_audio_filter(cadence_mismatch, alternative)
                measured = _measure_around(position, alt_filter)
                if isinstance(measured, tuple):
                    measure_method, filter_str = alternative, alt_filter
                    if is_auto_method:
                        active_cadence_method = alternative
                        method_proven_by_fallback = True
                    log(f"Cadence : corrélation obtenue avec la méthode '{alternative}' (repli automatique).")
            via = ""
            if measured is None and _downmixes is None and (mix := _dialogue_free_mix()) is not None:
                # Dialogues différents (autre langue) : cette fenêtre seule est retentée sans le
                # canal central ; les autres restent mesurées sur le mixage complet.
                self._check_cancelled()
                measured, via = _measure_around(position, filter_str, mix), " hors dialogues"
            if isinstance(measured, SilentWindowError):
                log(f"{position:.1f} s : fenêtre muette d'un côté (logos, piste démarrant plus tard), mesure ignorée.")
                skipped += 1
                continue
            if measured is None:
                self._check_cancelled()
                log(f"{position:.1f} s : aucune correspondance, mesure ignorée (l'analyse continue tranchera).")
                failed += 1
                continue
            p, offset, confidence = measured
            samples.append({"start_ms": float(p * 1000), "shift_ms": offset, "confidence": confidence})
            sample_mixes.append(mix if via else None)
            log(f"{p:.1f} s : {offset:+.1f} ms ({confidence:.2f}){via}")

            # Analyse acoustique de hauteur tonale (sélection auto asetrate vs atempo) au 1er point mesuré
            if is_auto_method and pitch_analysis is None and active_cadence(cadence_mismatch) is not None:
                # Milieu de la fenêtre mesurée : le décalage y vaut, la cible n'y est pas bornée à 0.
                pitch_analysis = self._analyze_cadence_pitch(
                    reference, donor, p + window / 2 - 2.0, offset, cadence_mismatch)
                if pitch_analysis is not None and method_proven_by_fallback and pitch_analysis.selected_method != active_cadence_method:
                    # La corrélation mesurée prime sur l'heuristique spectrale/F0.
                    log(f"Analyse acoustique de cadence : '{pitch_analysis.selected_method}' suggérée mais seule "
                        f"'{active_cadence_method}' corrèle — conservée.")
                elif pitch_analysis is not None:
                    active_cadence_method = pitch_analysis.selected_method
                    log(f"Analyse acoustique de cadence : méthode '{pitch_analysis.selected_method}' sélectionnée — {pitch_analysis.details}")

        if not samples and not detect_cuts:
            raise AudioSyncError("Corrélation acoustique insuffisante sur la fenêtre d'analyse.")
        unmeasured = skipped + failed
        # Filtre des mesures ponctuelles (celui de l'analyse continue peut changer ensuite).
        samples_filter = filter_str
        shifts = [s["shift_ms"] for s in samples]
        spread = max(shifts) - min(shifts) if shifts else 0.0
        weakest = min((s["confidence"] for s in samples), default=0.0)
        quick = detect_cuts and self.quick_check and bool(samples) and spread <= drift_threshold_ms
        if quick and unmeasured:
            # Moins de points d'appui : une coupure entre deux mesures passerait inaperçue.
            log(f"Vérification rapide écartée : {unmeasured} fenêtre(s) non mesurée(s).")
            quick = False
        if quick and weakest < _QUICK_CHECK_MIN_CONFIDENCE:
            log(f"Vérification rapide écartée : confiance minimale {weakest:.2f} < {_QUICK_CHECK_MIN_CONFIDENCE:.2f}.")
            quick = False
        if spread <= drift_threshold_ms and (not detect_cuts or quick):
            if quick:
                log(f"Vérification rapide : {len(samples)} mesures concordantes (écart {spread:.1f} ms), "
                    "analyse continue ignorée.")
            calibration = self._with_output_method_bias(SyncCalibration(
                (SyncSegment(0, float(np.median([s["shift_ms"] for s in samples]))),),
                weakest,
                tuple(samples),
                cadence_mismatch=cadence_mismatch,
                cadence_audio_method=active_cadence_method,
                cadence_pitch_analysis=pitch_analysis,
                quick_check=quick,
                cadence_method_auto=is_auto_method,
            ), reference, donor, samples, window, measure_method, measure_kwargs, log, samples_filter,
            sample_mixes)
            if not unmeasured:
                return calibration
            # Sans analyse continue (--detect-cuts absent), des fenêtres non mesurées rendent le résultat incertain.
            return self._uncertain_sync(calibration, samples, len(positions), spread, donor,
                                        f"{unmeasured} fenêtre(s) non mesurée(s)", log, warn)

        from core.workflows.cadence import acoustic_cadence_candidates
        candidates = acoustic_cadence_candidates(
            samples, applied=cadence_mismatch) if acoustic_cadence and spread > drift_threshold_ms else ()
        verified = self._verify_acoustic_cadence(
            reference, donor, candidates, samples, sample_mixes, window, drift_threshold_ms, detect_cuts,
            measure_kwargs, log)
        if verified is not None:
            acoustic_mismatch, measure_method, samples = verified
            cadence_mismatch, speed_factor = acoustic_mismatch, acoustic_mismatch.speed_factor
            filter_str = samples_filter = build_cadence_audio_filter(acoustic_mismatch, measure_method)
            shifts = [s["shift_ms"] for s in samples]
            spread = max(shifts) - min(shifts)
            weakest = min(s["confidence"] for s in samples)
            log(f"Différence de cadence détectée acoustiquement : {acoustic_mismatch.description}")
            if is_auto_method and measure_method != "asetrate":
                # Seule cette méthode corrèle avec la conversion retenue : elle prime sur la hauteur.
                active_cadence_method, pitch_analysis = measure_method, None
            elif is_auto_method:
                # Analyse de hauteur refaite pour la conversion retenue (celle des métadonnées périmée),
                # sur la première fenêtre exploitable (pas un passage muet).
                pitch_analysis = None
                for sample in samples:
                    pitch_analysis = self._analyze_cadence_pitch(
                        reference, donor, sample["start_ms"] / 1000.0 + window / 2 - 2.0,
                        sample["shift_ms"], acoustic_mismatch)
                    if pitch_analysis is not None:
                        break
                active_cadence_method = (pitch_analysis.selected_method if pitch_analysis is not None
                                         else "atempo")
                if pitch_analysis is not None:
                    log(f"Analyse acoustique de cadence : méthode '{pitch_analysis.selected_method}' sélectionnée — {pitch_analysis.details}")
            if not detect_cuts:
                calibration = self._with_output_method_bias(SyncCalibration(
                    (SyncSegment(0, float(np.median(shifts))),),
                    weakest,
                    tuple(samples),
                    cadence_mismatch=acoustic_mismatch,
                    cadence_audio_method=active_cadence_method,
                    cadence_pitch_analysis=pitch_analysis,
                    cadence_method_auto=is_auto_method,
                ), reference, donor, samples, window, measure_method, measure_kwargs, log, samples_filter,
                    sample_mixes)
                if not unmeasured:
                    return calibration
                return self._uncertain_sync(calibration, samples, len(positions), spread, donor,
                                            f"{unmeasured} fenêtre(s) non mesurée(s)", log, warn)

        if not detect_cuts:
            raise AudioSyncError("Dérive détectée ; utiliser --detect-cuts ou une calibration manuelle.")
        from core.workflows.audio_sync_segments import scan_envelopes
        log("Analyse continue des pistes et validation des jonctions…")
        max_offset_ms = round(self.max_offset_s * 1000)
        check_cancelled = self._check_cancelled

        def scan(envelopes: tuple[ndarray, ndarray], *, full_mix: bool):
            """`full_mix` : mixage complet ; des surrounds muets ne prouvent pas une piste muette."""
            review: list[tuple[float, float]] = []
            result = scan_envelopes(
                *envelopes,
                max_offset_ms=max_offset_ms, tolerance_ms=drift_threshold_ms,
                speed_factor=speed_factor, check_cancelled=check_cancelled, log=log, review=review,
                one_sided_intro=full_mix,
            )
            return result, tuple(review)
        try:
            if _downmixes is not None:
                (segments, confidence, anchors), unverified = scan(
                    self._envelopes(reference, donor, filter_str, _downmixes), full_mix=False)
            else:
                # Pistes de langues différentes : les dialogues masquent la musique
                # et les effets communs. Seconde passe sans le canal central, décodée
                # avec la première : une seule lecture de chaque fichier.
                layout_error: Exception | None = None
                try:
                    downmixes = self._dialogue_free_downmixes(reference, donor)
                except (AudioSyncError, OSError) as exc:
                    self._check_cancelled()
                    downmixes, layout_error = None, exc
                if downmixes is None:
                    mono, dialogue_free = self._envelopes(reference, donor, filter_str), None
                else:
                    mono, dialogue_free = self._envelope_pairs(reference, donor, filter_str, (None, downmixes))
                try:
                    (segments, confidence, anchors), unverified = scan(mono, full_mix=True)
                except AudioSyncError as exc:
                    self._check_cancelled()
                    if layout_error is not None:
                        # Disposition non reconnue (6.0…) : l'échec mono reste la cause.
                        log(f"{layout_error} Pas de nouvelle analyse hors dialogues.")
                    if dialogue_free is None:
                        raise
                    log(f"{exc} Nouvelle analyse hors dialogues (surrounds ou L−R)…")
                    (segments, confidence, anchors), unverified = scan(dialogue_free, full_mix=False)
                else:
                    if unverified and layout_error is not None:
                        # Disposition non reconnue (6.0…) : la proposition mono reste à valider.
                        log(f"{layout_error} Analyse mono conservée.")
                    if unverified and dialogue_free is not None:
                        # Zones mono sans correspondance : la passe hors dialogues peut les vérifier.
                        log("Zones sans correspondance en mono ; nouvelle analyse hors dialogues (surrounds ou L−R)…")
                        try:
                            alternative = scan(dialogue_free, full_mix=False)
                        except AudioSyncError as exc:
                            self._check_cancelled()
                            log(f"{exc} Analyse mono conservée.")
                        else:
                            if _unverified_total_ms(alternative[1]) < _unverified_total_ms(unverified):
                                (segments, confidence, anchors), unverified = alternative
        except AudioSyncError as exc:
            # Analyse continue sans conclusion (autre langue, mixages différents) : jamais d'abandon
            # direct si les mesures ponctuelles s'accordent ; leur décalage est proposé, à valider.
            self._check_cancelled()
            shift = _ponctual_shift(samples, drift_threshold_ms)
            if shift is None or len(samples) < _MIN_SAMPLES:
                raise
            return self._uncertain_sync(self._with_output_method_bias(SyncCalibration(
                (SyncSegment(0, shift),),
                weakest,
                tuple(samples),
                cadence_mismatch=cadence_mismatch,
                cadence_audio_method=active_cadence_method,
                cadence_pitch_analysis=pitch_analysis,
                cadence_method_auto=is_auto_method,
            ), reference, donor, samples, window, measure_method, measure_kwargs, log, samples_filter,
                sample_mixes),
                samples, len(positions), spread, donor, str(exc).removesuffix(" ; calibration manuelle requise."),
                log, warn)
        calibration = self._with_output_method_bias(SyncCalibration(
            segments, confidence, anchors,
            cadence_mismatch=cadence_mismatch,
            cadence_audio_method=active_cadence_method,
            cadence_pitch_analysis=pitch_analysis,
            cadence_method_auto=is_auto_method,
        ), reference, donor, samples, window, measure_method, measure_kwargs, log, samples_filter,
            sample_mixes)
        if unverified:
            proposal = AudioSyncReviewRequired(
                f"Synchro cohérente à valider : {len(unverified)} zone(s) sans correspondance, "
                "même décalage de part et d'autre.",
                calibration, unverified,
            )
            zones = format_sync_ranges(proposal.output_ranges_ms())
            if not self.accept_coherent:
                raise AudioSyncReviewRequired(f"{proposal} Zones à relire : {zones}.", calibration, unverified)
            _warn(warn, log, f"Synchro cohérente acceptée malgré {len(unverified)} zone(s) sans correspondance "
                             f"(même décalage de part et d'autre) : {zones}.",
                  code="sync_unverified", kind="gaps", zones=_zones(proposal.output_ranges_ms()))
        return calibration
