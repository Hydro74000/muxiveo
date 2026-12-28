"""Mémoire de la carte graphique : accélération TensorRT écartée quand le moteur vidéo et l'encodeur n'y tiennent pas.

Une carte qui déborde ne fait pas échouer TensorRT, elle le rend plusieurs fois plus lent que le calcul Vulkan. Besoins
estimés d'après des relevés sur RTX 4070 Ti SUPER et RTX 3070 (1080p et 4K, 2026-12-28).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from core.workflows.encode.interpolation import engine_frame_size

if TYPE_CHECKING:
    from core.workflows.encode.interpolation import InterpolationSource
    from core.workflows.encode.models import VideoEncodeSettings

#: Texte affiché (interface, journal, ligne de commande).
TRT_SHORTAGE_TEXT = (
    "Accélération TensorRT désactivée pour cet encodage : il faudrait environ {need} Go de mémoire sur la carte graphique "
    "avec ces réglages, {device} en a {have}. Le calcul normal (Vulkan) prend le relais, avec la même qualité d'image."
)

# Mio : part fixe, part par million de pixels
_INTERPOLATION = (900, 530)
_RESTORATION = (600, 270)      # débruitage ou amélioration de l'image (la netteté seule n'occupe presque rien)
_FACES = (300, 0)
_ENCODER = (600, 170)          # NVENC et décodage sur la carte, réglages courants
_ENCODER_UHQ = (1200, 290)
_FEL = (600, 145)
_DESKTOP = 512                 # bureau et autres logiciels
_FAST_FLOW = 0.56              # interpolation en mode Fast : flux optique à demi-résolution


@dataclass(frozen=True)
class TrtShortage:
    """Mémoire (Go) de la carte et mémoire qu'il faudrait pour TensorRT."""

    device: str
    have: int
    need: int

    @property
    def message(self) -> str:
        return TRT_SHORTAGE_TEXT.format(**self.fields())

    def fields(self) -> dict[str, Any]:
        return {"device": self.device or "la carte", "have": self.have, "need": self.need}


def trt_memory_needed(video: VideoEncodeSettings, source: InterpolationSource) -> int:
    """Mémoire (Mio) occupée par la chaîne avec TensorRT, encodeur NVIDIA compris ; 0 si la taille d'image est inconnue."""
    # recadrage des paramètres avancés non compté : NVEncC ne l'applique pas aux images reçues du moteur
    width, height = engine_frame_size(replace(video, extra_params=""), source)
    if width <= 0 or height <= 0:
        return 0
    pixels = width * height / 1e6

    def part(cost: tuple[int, int]) -> float:
        return cost[0] + cost[1] * pixels

    total = float(_DESKTOP)
    if video.interpolates():
        total += part(_INTERPOLATION) * (_FAST_FLOW if video.interpolation.fast_mode() else 1.0)
    if video.restores():
        total += part(_RESTORATION)
    if video.enhance and video.enhance_faces:
        total += part(_FACES)
    if "nvenc" in video.codec:
        total += part(_ENCODER_UHQ if "uhq" in (video.extra_params or "").lower() else _ENCODER)
    if video.fel_context is not None or video.bake_dovi_fel:
        total += part(_FEL)
    return math.ceil(total)


def trt_shortage(video: VideoEncodeSettings, source: InterpolationSource, device: str, memory_mb: int) -> TrtShortage | None:
    """Carte trop petite pour TensorRT avec ces réglages ; None si elle suffit ou si sa mémoire est inconnue."""
    have = round(memory_mb / 1024)
    need = trt_memory_needed(video, source)
    if have <= 0 or need <= have * 1024:
        return None
    return TrtShortage(device, have, math.ceil(need / 1024))
