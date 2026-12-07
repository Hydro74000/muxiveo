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
    #: Pistes PGS retenues : regroupement par jeu appliqué explicitement (voir :func:`pass_command`).
    pgs: frozenset[int] = field(default_factory=frozenset)
    #: Pistes LPCM : filtre qui ne garde que le son de la playlist (avant l'encodeur FLAC).
    flac_filters: dict[int, str] = field(default_factory=dict)
    #: Instant source (90 kHz) écrit à 0 par la passe ; ``None`` : départ choisi par FFmpeg.
    origin_90k: int | None = None

    @property
    def playlist_streams(self) -> tuple[int, ...]:
        """Flux de ``playlist.mkv`` dans l'ordre de ses pistes : BL, BL brute en seconde piste (D6), retenus."""
        return (self.base_index, *((self.base_index,) if self.raw_base else ()), *self.retained)

    @property
    def survey_streams(self) -> tuple[int, ...]:
        """Flux du relevé ``framecrc`` (rang = index du flux dans le relevé) : BL, EL, retenus."""
        return (self.base_index, self.enhancement_index, *self.retained)


def pass_command(ffmpeg: str, plan: PassPlan, work_dir: Path, *, timestamp_args: list[str] | None = None) -> list[str]:
    """Commande de la passe.

    Origine imposée (``-copyts -itsoffset``, exacte au tick de 90 kHz : la microseconde de l'option est plus fine) : le
    repère ne dépend pas de ce qui précède ``IN`` sur une piste, et FFmpeg ne corrige aucune discontinuité à notre
    insu (un saut reste visible dans les PTS confrontés à la source).

    ``pgs_frame_merge`` est posé explicitement sur chaque piste PGS : inséré par le seul muxeur Matroska, il prend le
    numéro de flux du PCS, et un groupe privé de son PCS (jeu coupé à ``OUT`` par libbluray) partirait sur le flux 0,
    c'est-à-dire au milieu de la couche de base. Posé ici, fftools repose le flux de la piste avant le muxeur, dont
    l'instance laisse ensuite passer les jeux déjà regroupés.
    """
    origin = [] if plan.origin_90k is None else ["-copyts", "-itsoffset", f"{-plan.origin_90k / 90000:.6f}"]
    command = [
        ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "level+debug", "-y", *origin,
        "-probesize", str(plan.probesize), "-analyzeduration", str(plan.analyzeduration_us),
        "-f", "mpegts", "-i", "pipe:0",
    ]
    # bitexact : identifiants de piste déterministes (UID de sortie identiques d'une exécution à l'autre).
    common = ["-map_chapters", "-1", "-fflags", "+bitexact", "-avoid_negative_ts", "disabled", "-max_muxing_queue_size", "65536",
              "-muxing_queue_data_threshold", str(1 << 30)]
    for index in plan.playlist_streams:
        command += ["-map", f"0:{index}"]
    command += ["-c", "copy"]
    for output_index, index in enumerate(plan.playlist_streams):
        if index in plan.flac:
            command += [f"-c:{output_index}", "flac", f"-compression_level:{output_index}", "5"]
            if index in plan.flac_filters:
                command += [f"-filter:{output_index}", plan.flac_filters[index]]
        elif index in plan.pgs:
            command += [f"-bsf:{output_index}", "pgs_frame_merge"]
    command += [*common, *(timestamp_args or []), str(work_dir / "playlist.mkv")]
    command += ["-map", f"0:{plan.enhancement_index}", "-c", "copy", *common, *(timestamp_args or []),
                str(work_dir / "enhancement.mkv")]
    for index in plan.survey_streams:
        command += ["-map", f"0:{index}"]
    command += ["-c", "copy", *common, "-f", "framecrc", str(work_dir / "releve.crc")]
    return command
