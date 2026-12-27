"""Lecture du RPU et du HDR10+ d'une vidéo HEVC par dovi_tool / hdr10plus_tool, sans fichier vidéo intermédiaire.

L'outil lit la source lui-même s'il le peut, sinon il reçoit le flux Annex B de FFmpeg par un tube.
"""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from core.bluray import append_ffmpeg_input_args
from core.matroska.reader import strict_demuxer_reads_tracks
from core.pipeline_command import PipelineCommand
from core.runner import TaskCancelledError

_DIRECT_SUFFIXES = {".mkv", ".hevc", ".h265", ".265", ".x265"}


def direct_tool_input(path: Path, stream_index: int) -> bool:
    """Vrai si dovi_tool / hdr10plus_tool peuvent lire ``path`` eux-mêmes (premier flux HEVC brut ou MKV lisible).

    Un MKV lu directement peut encore échouer (limites du lecteur Matroska des outils) : repli en pipe Annex B.
    """
    suffix = path.suffix.lower()
    return stream_index == 0 and suffix in _DIRECT_SUFFIXES and (suffix != ".mkv" or strict_demuxer_reads_tracks(path))


def annexb_command(
    ffmpeg_bin: str, source: Path, stream_index: int | str, output: str = "-", *, progress: bool = False,
) -> list[str]:
    """Flux HEVC choisi (index FFprobe, ou « v:0 » : première vidéo), copié en Annex B vers ``output`` (défaut : sortie standard).

    ``progress`` : avancement écrit sur stderr ; derrière un tube, l'outil ne connaît pas la taille et n'en donne aucun.
    """
    command = [ffmpeg_bin, "-nostdin", "-y", "-loglevel", "error", *(["-stats"] if progress else [])]
    append_ffmpeg_input_args(command, source)
    return [*command, "-map", f"0:{stream_index}", "-c:v", "copy", "-bsf:v", "hevc_mp4toannexb", "-f", "hevc", output]


def run_metadata_tool(
    direct: list[str], piped: list[str], *, source: Path, stream_index: int, ffmpeg_bin: str,
    run_cmd: Callable[[list[str]], object], progress: bool = False,
) -> None:
    """Commande ``direct`` si l'outil lit la source, sinon ``piped`` (entrée standard) derrière FFmpeg."""
    if direct_tool_input(source, stream_index):
        try:
            run_cmd(direct)
            return
        except TaskCancelledError:
            raise
        except Exception:
            if source.suffix.lower() != ".mkv":
                raise  # autre limite du lecteur Matroska des outils : repli en tube
    run_cmd(PipelineCommand(piped, [annexb_command(ffmpeg_bin, source, stream_index, progress=progress)]))


__all__ = ["annexb_command", "direct_tool_input", "run_metadata_tool"]
