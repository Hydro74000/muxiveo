"""Commande de la passe unique : BL + pistes retenues → ``playlist.mkv``, EL → ``enhancement.mkv``, relevé.

Entrée = octets relayés sur l'entrée standard (``-f mpegts -i pipe:0``), flux désignés par leur index démultiplexé
(jamais le PID), chaque flux lu une fois, copie sauf LPCM converti en FLAC (D8), mêmes options pour toutes les
sorties. Journal au niveau ``debug`` : défauts de continuité et corrections du démultiplexeur y figurent.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class PassPlan:
    """Flux de la passe (index démultiplexés) et options de sondage (E2)."""

    base_index: int
    enhancement_index: int
    retained: tuple[int, ...] = ()
    raw_base: bool = False
    flac: frozenset[int] = field(default_factory=frozenset)
    probesize: int = 5_000_000
    analyzeduration_us: int = 5_000_000

    @property
    def playlist_streams(self) -> tuple[int, ...]:
        """Flux de ``playlist.mkv`` dans l'ordre de ses pistes : BL, retenus, BL brute (D6)."""
        return (self.base_index, *self.retained, *((self.base_index,) if self.raw_base else ()))

    @property
    def survey_streams(self) -> tuple[int, ...]:
        """Flux du relevé ``framecrc`` (rang = index du flux dans le relevé) : BL, EL, retenus."""
        return (self.base_index, self.enhancement_index, *self.retained)


def pass_command(ffmpeg: str, plan: PassPlan, work_dir: Path, *, timestamp_args: list[str] | None = None) -> list[str]:
    command = [
        ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "level+debug", "-y",
        "-probesize", str(plan.probesize), "-analyzeduration", str(plan.analyzeduration_us),
        "-f", "mpegts", "-i", "pipe:0",
    ]
    common = ["-map_chapters", "-1", "-avoid_negative_ts", "disabled", "-max_muxing_queue_size", "65536",
              "-muxing_queue_data_threshold", str(1 << 30)]
    for index in plan.playlist_streams:
        command += ["-map", f"0:{index}"]
    command += ["-c", "copy"]
    for output_index, index in enumerate(plan.playlist_streams):
        if index in plan.flac:
            command += [f"-c:{output_index}", "flac", f"-compression_level:{output_index}", "5"]
    command += [*common, *(timestamp_args or []), str(work_dir / "playlist.mkv")]
    command += ["-map", f"0:{plan.enhancement_index}", "-c", "copy", *common, *(timestamp_args or []),
                str(work_dir / "enhancement.mkv")]
    for index in plan.survey_streams:
        command += ["-map", f"0:{index}"]
    command += ["-c", "copy", "-max_muxing_queue_size", "65536", "-muxing_queue_data_threshold", str(1 << 30),
                "-f", "framecrc", str(work_dir / "releve.crc")]
    return command
