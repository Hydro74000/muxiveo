"""
core/dovi_profile_detector.py

Détection fine du sous-profil Dolby Vision pour le routage du pipeline
d'encode (Fix #3 du plan_p7.md).

Pourquoi
========
``VideoTrack.dovi_profile`` (int) ne distingue pas P7 FEL (Full Enhancement
Layer, le BL contient déjà la version HDR pleine) de P7 MEL (Minimum
Enhancement Layer, le BL est SDR-tonemapped et la HDR est dans la EL).
Pour réencoder proprement une source P7 sans dépendre du hasard, le
pipeline a besoin de cette distinction afin de :

- Pour P7 FEL : encoder uniquement le BL (suffisant), comme aujourd'hui.
- Pour P7 MEL : convertir P7→P8.1 via ``dovi_tool -m 2 convert --discard``
  AVANT l'encode, sinon le BL seul produit un visuel SDR.
- Pour P5 : signaler qu'une conversion du base layer IPT vers HDR10 est
  nécessaire. ``dovi_tool -m 3`` ne convertit que le RPU et ne suffit pas.
- Pour P8.x : pipeline tel quel.

Sources d'info
==============
1. Mediainfo ``HDR_Format`` / ``HDR_Format_Profile`` / ``HDR_Format_Settings`` :
   c'est le plus fiable et déjà disponible quand mediainfo est installé.
   Format typique :
     HDR_Format          : "Dolby Vision"
     HDR_Format_Profile  : "dvhe.07 / 06"  ← profile 7, level 6
     HDR_Format_Settings : "BL+EL+RPU" (FEL)  ou  "BL+RPU" (MEL ou P8)
2. ``dovi_tool info -i <stream>`` : fallback quand mediainfo n'expose pas
   les détails. Sortie typique pour un P7 FEL :
     "Profile: 7"
     "DV Level: 6"
     "Subprofile: FEL"  (parfois "MEL" ou "Cross-compatibility ID: 6")

Le détecteur tente d'abord mediainfo (rapide, déjà parsé en amont), puis
dovi_tool si le détail manque.
"""

from __future__ import annotations

import re
import subprocess
import tempfile
import threading
from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path

from core.bluray import ffmpeg_input_args, is_bluray_playlist
from core.matroska.reader import strict_demuxer_reads_tracks
from core.subprocess_utils import ProbeCancelledError, run_probe, subprocess_text_kwargs
from core.video_sampling import probe_video_duration, video_sample_times

#: Délai d'une commande dovi_tool lancée avec un jeton d'annulation (lecture de 100 RPU au plus).
_TOOL_PROBE_TIMEOUT_S = 120.0


class DoviSubProfile(Enum):
    """Sous-profil Dolby Vision pour le routage encode."""

    UNKNOWN = "unknown"
    """Pas de DV ou détection impossible."""

    P5 = "p5"
    """Profile 5 : base layer IPT, non compatible HDR10 sans réencodage couleur."""
    """Profile 5 — mono-layer non-HDR10-compat (IPTPQc2). Convert → P8 requis."""

    P7_FEL = "p7_fel"
    """Profile 7 Full Enhancement Layer — BL contient déjà la HDR."""

    P7_MEL = "p7_mel"
    """Profile 7 Minimum Enhancement Layer — BL = SDR, EL = HDR delta. Convert → P8 requis."""

    P8_0 = "p8_0"
    """Profile 8.0 — DoVi sans fallback HDR10 explicite."""

    P8_1 = "p8_1"
    """Profile 8.1 — DoVi avec compat_id=1 (HDR10 fallback). Standard remux UHD."""

    P8_2 = "p8_2"
    """Profile 8.2 — DoVi avec compat_id=2 (SDR fallback)."""

    P8_4 = "p8_4"
    """Profile 8.4 — DoVi avec compat_id=4 (HLG fallback)."""

    @property
    def needs_p8_conversion(self) -> bool:
        """True si une préparation vers P8.1 est nécessaire.

        Pour P5, cela inclut obligatoirement une conversion colorimétrique du
        base layer ; le seul traitement RPU de ``dovi_tool`` n'est pas suffisant.
        """
        return self in {DoviSubProfile.P5, DoviSubProfile.P7_FEL, DoviSubProfile.P7_MEL}

    @property
    def convert_mode(self) -> str | None:
        """Retourne le ``-m`` à passer à ``dovi_tool convert``, ou None si inutile."""
        if self in {DoviSubProfile.P7_FEL, DoviSubProfile.P7_MEL}:
            return "2"  # P7 → P8.1
        if self == DoviSubProfile.P5:
            return "3"  # RPU P5 → P8.1 seulement ; BL à convertir séparément.
        return None

    @property
    def label(self) -> str:
        return {
            DoviSubProfile.UNKNOWN: "Inconnu",
            DoviSubProfile.P5: "P5",
            DoviSubProfile.P7_FEL: "P7 FEL",
            DoviSubProfile.P7_MEL: "P7 MEL",
            DoviSubProfile.P8_0: "P8.0",
            DoviSubProfile.P8_1: "P8.1",
            DoviSubProfile.P8_2: "P8.2",
            DoviSubProfile.P8_4: "P8.4",
        }[self]


@dataclass(frozen=True)
class DoviDetectionResult:
    sub_profile: DoviSubProfile
    profile: int | None
    level: int | None
    bl_signal_compat_id: int | None
    raw_source: str        # "mediainfo" | "dovi_tool" | "none"
    l5_offsets: tuple[int, int, int, int] | None = None  # (top, bottom, left, right)
    #: Type de couche annoncé par ``dovi_tool info`` (« Profile: 7 (FEL) ») ; None s'il est seulement déduit.
    el_type: str | None = None


def _probe_run(command: list[str], *, timeout: float,
               cancel_event: threading.Event | None) -> subprocess.CompletedProcess:
    """Sonde bornée, code de retour vérifié ; avec ``cancel_event`` : processus tués dès l'annulation."""
    if cancel_event is None:
        # Outils locaux configurés, argv séparés, sans shell.
        # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit
        return subprocess.run(command, capture_output=True, check=True, timeout=timeout,  # nosec B603
                              **subprocess_text_kwargs())
    result = run_probe(command, timeout=timeout, cancel_event=cancel_event)
    result.check_returncode()
    return result


def _compat_id_from_text(text: str) -> int | None:
    """``bl_signal_compat_id`` d'après un libellé de compatibilité MediaInfo (HDR10+ ignoré)."""
    text = text.lower().replace("hdr10+", "")
    if "hlg" in text:
        return 4
    if "hdr10" in text:
        return 1
    if "sdr" in text:
        return 2
    return None


class DoviProfileDetector:
    """
    Détecte le sous-profil Dolby Vision d'un fichier source ou d'un dict
    mediainfo déjà chargé.

    Utilisation typique depuis ``core.inspector`` ou
    ``metadata_inject.py`` :

        detector = DoviProfileDetector()
        result = detector.detect_from_mediainfo(mi_video_dict)
        if result.sub_profile == DoviSubProfile.UNKNOWN:
            result = detector.detect_from_dovi_tool(source_path)
    """

    def __init__(self, *, dovi_tool_bin: str = "dovi_tool", ffmpeg_bin: str = "ffmpeg",
                 ffprobe_bin: str = "ffprobe") -> None:
        self._dovi_tool = dovi_tool_bin
        self._ffmpeg = ffmpeg_bin
        self._ffprobe = ffprobe_bin
        self._l5_cache: dict[tuple, tuple[int, int, int, int]] = {}

    # ------------------------------------------------------------------
    # Mediainfo (préféré : déjà parsé en amont)
    # ------------------------------------------------------------------

    def detect_from_mediainfo(self, mi_video: dict | None) -> DoviDetectionResult:
        """Construit un DoviDetectionResult depuis le track Video du JSON mediainfo."""
        if mi_video is None:
            return DoviDetectionResult(
                sub_profile=DoviSubProfile.UNKNOWN,
                profile=None, level=None, bl_signal_compat_id=None,
                raw_source="none",
            )

        hdr_format = str(mi_video.get("HDR_Format") or "")
        if "dolby vision" not in hdr_format.lower():
            return DoviDetectionResult(
                sub_profile=DoviSubProfile.UNKNOWN,
                profile=None, level=None, bl_signal_compat_id=None,
                raw_source="mediainfo",
            )

        # Profile + level depuis HDR_Format_Profile (ex "dvhe.07 / 06").
        hfp = str(mi_video.get("HDR_Format_Profile") or "").lower()
        m = re.search(r"dv(?:he|av)\.?(\d+)\s*/\s*(\d+)", hfp)
        profile = int(m.group(1)) if m else None
        level = int(m.group(2)) if m else None
        if profile is None:
            # Fallback : juste "dvhe.07" sans le " / 06"
            m2 = re.search(r"dv(?:he|av)\.?(\d+)", hfp)
            profile = int(m2.group(1)) if m2 else None

        # Compat_id depuis HDR_Format_Compatibility : segment du Dolby Vision (« HLG / HDR10+ Profile A » :
        # HLG pour le Dolby Vision, HDR10+ pour le second format), sinon champ entier.
        compat = str(mi_video.get("HDR_Format_Compatibility") or "")
        formats = [part.strip().lower() for part in hdr_format.split("/")]
        segments = [part.strip() for part in compat.split("/")]
        compat_id: int | None = None
        if len(formats) == len(segments) and len(formats) > 1:
            compat_id = _compat_id_from_text(segments[next(i for i, f in enumerate(formats) if "dolby vision" in f)])
        if compat_id is None:
            compat_id = _compat_id_from_text(compat)

        # Settings : "BL+EL+RPU" pour FEL ; "BL+RPU" pour MEL ou P8 mono-layer.
        settings = str(mi_video.get("HDR_Format_Settings") or "").upper()
        has_el = "BL+EL+RPU" in settings or "EL+RPU" in settings

        sub_profile = self._classify(
            profile=profile,
            compat_id=compat_id,
            has_enhancement_layer=has_el,
        )

        return DoviDetectionResult(
            sub_profile=sub_profile,
            profile=profile,
            level=level,
            bl_signal_compat_id=compat_id,
            raw_source="mediainfo",
        )

    # ------------------------------------------------------------------
    # dovi_tool (fallback)
    # ------------------------------------------------------------------

    def detect_from_ffprobe_stream(self, stream: dict | None) -> DoviDetectionResult:
        """Record DOVI d'un flux ffprobe (``side_data_list``), propre à chaque piste."""
        for side_data in (stream or {}).get("side_data_list") or []:
            if not isinstance(side_data, dict) or side_data.get("side_data_type") != "DOVI configuration record":
                continue
            try:
                profile = int(side_data.get("dv_profile"))  # type: ignore[arg-type]  # None → TypeError traité
            except (TypeError, ValueError):
                break
            compat = side_data.get("dv_bl_signal_compatibility_id")
            compat_id = compat if isinstance(compat, int) else None
            level = side_data.get("dv_level")
            return DoviDetectionResult(
                sub_profile=self._classify(
                    profile=profile,
                    compat_id=compat_id,
                    has_enhancement_layer=bool(side_data.get("el_present_flag")),
                ),
                profile=profile,
                level=level if isinstance(level, int) else None,
                bl_signal_compat_id=compat_id,
                raw_source="ffprobe",
            )
        return DoviDetectionResult(
            sub_profile=DoviSubProfile.UNKNOWN,
            profile=None, level=None, bl_signal_compat_id=None,
            raw_source="ffprobe",
        )

    def detect_from_dovi_tool(
        self, source: Path, *, stream_index: int | None = None,
        cancel_event: threading.Event | None = None,
    ) -> DoviDetectionResult:
        """
        Lance ``dovi_tool info -i <RPU>`` après extraction du RPU et parse
        la sortie. ``dovi_tool info`` n'accepte qu'un fichier RPU binaire :
        pour un MKV/MP4/HEVC, on extrait d'abord le RPU via
        ``dovi_tool extract-rpu`` (qui sait lire MKV directement et HEVC
        annexB ; pour MP4 on passe par un pipe ffmpeg + bsf hevc_mp4toannexb).
        ``stream_index`` : flux ciblé (index ffprobe), extrait par FFmpeg.
        """
        ext = source.suffix.lower()
        rpu_dir = Path(tempfile.mkdtemp(prefix="dovi_detect_"))
        rpu_bin = rpu_dir / "rpu.bin"
        try:
            # MKV dont Tracks échappe au premier SeekHead : lu par le pipe FFmpeg ci-dessous.
            direct = ext != ".mkv" or strict_demuxer_reads_tracks(source)
            if is_bluray_playlist(source):
                sample = rpu_dir / "sample.hevc"
                mapping = "0:v:0" if stream_index is None else f"0:{int(stream_index)}"
                try:
                    for command in (
                        [self._ffmpeg, "-nostdin", "-v", "error", *ffmpeg_input_args(source),
                         "-map", mapping, "-c:v", "copy", "-frames:v", "100", "-fs", "33554432",
                         "-f", "hevc", str(sample)],
                        [self._dovi_tool, "extract-rpu", "-i", str(sample), "-o", str(rpu_bin)],
                        [self._dovi_tool, "info", "-i", str(rpu_bin), "--summary"],
                    ):
                        result = run_probe(command, timeout=15, cancel_event=cancel_event)
                        if result.returncode:
                            return self.parse_dovi_tool_output("")
                    return self.parse_dovi_tool_output((result.stdout or "") + (result.stderr or ""))
                except subprocess.TimeoutExpired:
                    return self.parse_dovi_tool_output("")
                finally:
                    sample.unlink(missing_ok=True)
            if stream_index is None and direct and ext in {".mkv", ".hevc", ".h265", ".265", ".x265"}:
                # dovi_tool / FFmpeg configurés, arguments séparés, sans shell.
                # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit
                extract = self._run_tool(
                    [self._dovi_tool, "extract-rpu", "-i", str(source), "-l", "100", "-o", str(rpu_bin)],
                    cancel_event,
                )
                if extract is None or extract.returncode != 0 or not rpu_bin.exists():
                    return DoviDetectionResult(
                        sub_profile=DoviSubProfile.UNKNOWN,
                        profile=None, level=None, bl_signal_compat_id=None,
                        raw_source="none",
                    )
            else:
                # MP4/MOV/TS : pipe ffmpeg → dovi_tool extract-rpu via stdin.
                # dovi_tool / FFmpeg configurés, arguments séparés, sans shell.
                # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit
                ff = subprocess.Popen(
                    [self._ffmpeg, "-nostdin", "-loglevel", "error", "-i", str(source),
                     "-map", "0:v:0" if stream_index is None else f"0:{int(stream_index)}",
                     "-c", "copy", "-bsf:v", "hevc_mp4toannexb",
                     "-f", "hevc", "-"],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                )
                pipe_kwargs = subprocess_text_kwargs()
                pipe_kwargs.pop("stdin", None)
                # dovi_tool / FFmpeg configurés, arguments séparés, sans shell.
                # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit
                dt = subprocess.run(
                    [self._dovi_tool, "extract-rpu", "-", "-l", "100", "-o", str(rpu_bin)],
                    stdin=ff.stdout, capture_output=True, check=False,
                    **pipe_kwargs,
                )
                if ff.stdout is not None:
                    ff.stdout.close()
                ff.wait()
                if dt.returncode != 0 or not rpu_bin.exists():
                    return DoviDetectionResult(
                        sub_profile=DoviSubProfile.UNKNOWN,
                        profile=None, level=None, bl_signal_compat_id=None,
                        raw_source="none",
                    )

            try:
                # dovi_tool / FFmpeg configurés, arguments séparés, sans shell.
                # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit
                summary = self._run_tool([self._dovi_tool, "info", "-i", str(rpu_bin), "--summary"], cancel_event)
                if summary is None:
                    return self.parse_dovi_tool_output("")
            except (FileNotFoundError, OSError):
                return DoviDetectionResult(
                    sub_profile=DoviSubProfile.UNKNOWN,
                    profile=None, level=None, bl_signal_compat_id=None,
                    raw_source="none",
                )
            text = (summary.stdout or "") + (summary.stderr or "")
            return self.parse_dovi_tool_output(text)
        except (FileNotFoundError, OSError):
            return DoviDetectionResult(
                sub_profile=DoviSubProfile.UNKNOWN,
                profile=None, level=None, bl_signal_compat_id=None,
                raw_source="none",
            )
        finally:
            try:
                rpu_bin.unlink(missing_ok=True)
                rpu_dir.rmdir()
            except OSError:
                pass

    @staticmethod
    def _run_tool(command: list[str], cancel_event: threading.Event | None) -> subprocess.CompletedProcess | None:
        """Commande dovi_tool ; avec jeton : bornée et annulable (:class:`ProbeCancelledError`), ``None`` au délai."""
        if cancel_event is None:
            # dovi_tool configuré, arguments séparés, sans shell.
            # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit
            return subprocess.run(command, capture_output=True, check=False, **subprocess_text_kwargs())
        try:
            return run_probe(command, timeout=_TOOL_PROBE_TIMEOUT_S, cancel_event=cancel_event)
        except subprocess.TimeoutExpired:
            return None

    def detect_from_rpu(
        self, source: Path, transfer: str, *, stream_index: int | None = None,
        cancel_event: threading.Event | None = None,
    ) -> DoviDetectionResult:
        """Dolby Vision lu dans les premiers RPU, pour un flux que ni record ni MediaInfo ne signalent."""
        return self.with_base_transfer(
            self.detect_from_dovi_tool(source, stream_index=stream_index, cancel_event=cancel_event), transfer)

    @staticmethod
    def with_base_transfer(result: DoviDetectionResult, transfer: str) -> DoviDetectionResult:
        """Profil 8 : le RPU ne dit pas la compatibilité, le transfert de l'image de base la donne (PQ, HLG, SDR).

        Autre transfert : sous-profil indéterminé, jamais P8.1 supposé.
        """
        if result.profile != 8 or result.bl_signal_compat_id is not None:
            return result
        sub_profile, compat_id = {
            "smpte2084": (DoviSubProfile.P8_1, 1), "arib-std-b67": (DoviSubProfile.P8_4, 4),
            "bt709": (DoviSubProfile.P8_2, 2),
        }.get(str(transfer or "").strip().lower(), (DoviSubProfile.UNKNOWN, None))
        return replace(result, sub_profile=sub_profile, bl_signal_compat_id=compat_id)

    def parse_dovi_tool_output(self, text: str) -> DoviDetectionResult:
        """Parse une sortie texte ``dovi_tool info`` (testable sans subprocess)."""
        if not text.strip():
            return DoviDetectionResult(
                sub_profile=DoviSubProfile.UNKNOWN,
                profile=None, level=None, bl_signal_compat_id=None,
                raw_source="dovi_tool",
            )

        # Profile (parfois "Profile: 8.1", parfois "Profile: 7")
        m = re.search(r"Profile\s*:\s*(\d+)(?:\.(\d+))?", text)
        profile = int(m.group(1)) if m else None
        sub_profile_minor = int(m.group(2)) if (m and m.group(2)) else None

        # Level
        m2 = re.search(r"DV\s+Level\s*:\s*(\d+)", text, re.IGNORECASE)
        level = int(m2.group(1)) if m2 else None

        # Compatibility id (préféré quand dispo)
        m3 = re.search(r"compatibility\s*id\s*:\s*(\d+)", text, re.IGNORECASE)
        compat_id = int(m3.group(1)) if m3 else None

        # Subprofile (FEL/MEL) : dovi_tool affiche parfois "Subprofile: FEL"
        # ou "EL Type: FEL" selon la version.
        has_el_marker = bool(re.search(r"\b(FEL|MEL)\b", text))
        is_fel = bool(re.search(r"\bFEL\b", text))
        is_mel = bool(re.search(r"\bMEL\b", text))
        explicit_el = "MEL" if is_mel else "FEL" if is_fel else None

        # Si profile=7 et pas de marqueur explicite, on déduit de "el flag".
        if profile == 7 and not has_el_marker:
            # "el flag: 1" → EL présent. FEL si compatibility id == 6 (cas
            # standard P7.6), MEL sinon.
            el_flag_match = re.search(r"el\s*flag\s*:\s*1", text, re.IGNORECASE)
            if el_flag_match:
                has_el_marker = True
                # P7.6 standard = FEL ; autres minor = ambigu, on tranche FEL
                # par défaut (cas le plus fréquent en remux UHD).
                is_fel = True

        # Si compat_id n'est pas dans la sortie texte, on déduit depuis le minor.
        if compat_id is None and profile == 8 and sub_profile_minor is not None:
            compat_id = sub_profile_minor

        # Offsets L5 (Level 5 : Active Area)
        m_l5 = re.search(
            r"L5\s+offsets:\s*top=(\d+)(?:\.\.\d+)?,\s*bottom=(\d+)(?:\.\.\d+)?,"
            r"\s*left=(\d+)(?:\.\.\d+)?,\s*right=(\d+)(?:\.\.\d+)?",
            text,
            re.IGNORECASE,
        )
        l5_offsets = None
        if m_l5:
            l5_offsets = (int(m_l5.group(1)), int(m_l5.group(2)), int(m_l5.group(3)), int(m_l5.group(4)))

        sub_profile = self._classify(
            profile=profile,
            compat_id=compat_id,
            has_enhancement_layer=has_el_marker,
            is_fel=is_fel,
            is_mel=is_mel,
        )
        return DoviDetectionResult(
            sub_profile=sub_profile,
            profile=profile,
            level=level,
            bl_signal_compat_id=compat_id,
            raw_source="dovi_tool",
            l5_offsets=l5_offsets,
            el_type=explicit_el if profile == 7 else None,
        )

    def detect_el_type(self, source: Path, *, stream_index: int | None = None) -> str | None:
        """« FEL » ou « MEL » d'une piste profil 7 (100 premiers RPU), None si non annoncé ou illisible."""
        return self.detect_from_dovi_tool(Path(source), stream_index=stream_index).el_type

    def probe_l5_offsets(
        self, source: Path | str, *, duration_s: float | None = None, stream_index: int = 0,
        cancel_event: threading.Event | None = None,
    ) -> tuple[int, int, int, int] | None:
        """Sample L5 across the timeline; retain only borders common to all samples.

        This is a bounded heuristic, not proof of constant framing. The runtime
        editor still preserves the full per-frame L5 timeline when applying it.
        Unknown duration or a failed sample cannot justify automatic cropping.
        """
        source_path = Path(source).resolve()
        try:
            stat = source_path.stat()
        except OSError:
            return None
        key = (source_path, stat.st_mtime_ns, stat.st_size, stream_index, duration_s)
        if key in self._l5_cache:
            return self._l5_cache[key]
        duration = duration_s or probe_video_duration(source_path, ffprobe_bin=self._ffprobe, cancel_event=cancel_event)
        if not duration or duration <= 0:
            return None
        samples: list[tuple[int, int, int, int]] = []
        try:
            with tempfile.TemporaryDirectory(prefix="dovi_l5_") as tmp:
                hevc = Path(tmp) / "sample.hevc"
                rpu = Path(tmp) / "sample.bin"
                for position in video_sample_times(duration):
                    if cancel_event is not None and cancel_event.is_set():
                        raise ProbeCancelledError("Sonde L5 annulée.")
                    # Input seeking uses the container index. Stream copy reads a
                    # small GOP fragment, without decoding/scanning the whole film.
                    # Configured local tools, separate argv, no shell expansion.
                    _probe_run(
                        [self._ffmpeg, "-nostdin", "-v", "error", "-y", "-ss", f"{position:.3f}",
                         "-i", str(source_path), "-map", f"0:{stream_index}", "-c:v", "copy",
                         "-frames:v", "12", "-bsf:v", "hevc_mp4toannexb", "-f", "hevc", str(hevc)],
                        timeout=20, cancel_event=cancel_event,
                    )
                    _probe_run([self._dovi_tool, "extract-rpu", "-i", str(hevc), "-o", str(rpu)],
                               timeout=10, cancel_event=cancel_event)
                    result = _probe_run([self._dovi_tool, "info", "-i", str(rpu), "--summary"],
                                        timeout=10, cancel_event=cancel_event)
                    offsets = self.parse_dovi_tool_output(result.stdout).l5_offsets
                    if offsets is None:
                        return None
                    samples.append(offsets)
        except (OSError, subprocess.SubprocessError):
            return None
        offsets = tuple(min(values) for values in zip(*samples))
        self._l5_cache[key] = offsets
        return offsets

    # ------------------------------------------------------------------
    # Classification commune
    # ------------------------------------------------------------------

    @staticmethod
    def _classify(
        *,
        profile: int | None,
        compat_id: int | None,
        has_enhancement_layer: bool,
        is_fel: bool = False,
        is_mel: bool = False,
    ) -> DoviSubProfile:
        if profile == 5:
            return DoviSubProfile.P5
        if profile == 7:
            if is_mel:
                return DoviSubProfile.P7_MEL
            if is_fel:
                return DoviSubProfile.P7_FEL
            # Fallback heuristique : pas de marqueur explicite. Sur les
            # remux UHD Blu-ray standards, P7.6 + EL est en pratique
            # quasi-toujours FEL. On classe FEL par défaut faute de mieux —
            # le frame count guard ratrappera un éventuel désalignement.
            _ = has_enhancement_layer
            return DoviSubProfile.P7_FEL
        if profile == 8:
            if compat_id == 1:
                return DoviSubProfile.P8_1
            if compat_id == 2:
                return DoviSubProfile.P8_2
            if compat_id == 4:
                return DoviSubProfile.P8_4
            return DoviSubProfile.P8_0
        return DoviSubProfile.UNKNOWN


__all__ = [
    "DoviDetectionResult",
    "DoviProfileDetector",
    "DoviSubProfile",
]
