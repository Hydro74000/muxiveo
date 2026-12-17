"""Images des sous-titres PGS / VobSub d'un studio : rendu à la demande sous un budget (256 Mio), vignettes et images
cadrées gardées en cache borné. Fond sombre neutre (:data:`SUBTITLE_IMAGE_BG` du système de design)."""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
from typing import Any

import numpy as np
from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QColor, QImage, QPainter

from core.subtitles import pgs, vobsub
from core.subtitles.budget import BudgetExceeded, DecodeBudget
from ui.design_system import colors as _C

#: Mémoire des rendus d'un studio (tampons RGBA du décodage) et des images gardées en cache.
RENDER_BUDGET_BYTES = 256 * 1024 * 1024
CACHE_BYTES = 64 * 1024 * 1024
#: Plus grande dimension d'une vignette ou d'une image cadrée (px).
MAX_IMAGE_PX = 2048


class SubtitleImages:
    """Images des états d'écran par clé d'image (``SubtitleCue.image``) : vignette recadrée sur l'encre, ou plan
    entier réduit avec l'image à sa place."""

    def __init__(self, budget_bytes: int = RENDER_BUDGET_BYTES, cache_bytes: int = CACHE_BYTES) -> None:
        self._states: dict[str, tuple[Any, Any]] = {}
        self._budget = DecodeBudget(budget_bytes)
        self._cache: OrderedDict[tuple[str, str, int], QImage | None] = OrderedDict()
        self._cache_limit = cache_bytes
        self._cached = 0
        self._positions: dict[str, tuple[int, int]] = {}

    def add_track(self, track: Any) -> None:
        """États d'une piste lue (``BitmapTrack``) : un par clé d'image."""
        module = pgs if isinstance(track.track, pgs.PgsTrack) else vobsub
        for state in track.track.states:
            if state.key and state.key not in self._states:
                self._states[state.key] = (module, state)

    def knows(self, key: str | None) -> bool:
        return bool(key) and key in self._states

    def _render(self, key: str, build: Callable[[Any], QImage | None]) -> QImage | None:
        """Rendu de l'état sous le budget, ``build(image rendue)`` appelé tant que les tampons vivent ; rendu refusé
        ou vide : ``None``."""
        module, state = self._states[key]
        try:
            with module.rendered(state, budget=self._budget) as image:
                return build(image) if image.rgba is not None else None
        except BudgetExceeded:
            return None

    def _qimage(self, rgba: np.ndarray) -> QImage:
        """Copie Qt d'une image RGBA ; tampon contigu de la conversion réservé pendant la copie (la copie rendue est
        réservée par l'appelant tant qu'elle vit)."""
        height, width = rgba.shape[:2]
        with self._budget.reserve(4 * width * height):
            data = np.ascontiguousarray(rgba)
            return QImage(data.data, width, height, 4 * width, QImage.Format.Format_RGBA8888).copy()

    def _remember(self, key: tuple[str, str, int], image: QImage | None) -> QImage | None:
        """Image gardée en cache (LRU en octets) ; plus grande que le cache : rendue sans être gardée."""
        size = image.sizeInBytes() if image is not None else 0
        if size > self._cache_limit:
            return image
        self._cache[key] = image
        self._cached += size
        while self._cached > self._cache_limit and self._cache:
            _old, dropped = self._cache.popitem(last=False)
            self._cached -= dropped.sizeInBytes() if dropped is not None else 0
        return image

    def _lookup(self, key: tuple[str, str, int]) -> tuple[bool, QImage | None]:
        if key in self._cache:
            self._cache.move_to_end(key)
            return True, self._cache[key]
        return False, None

    def thumbnail(self, key: str | None, height: int) -> QImage | None:
        """Image recadrée sur ses pixels visibles, à ``height`` pixels de haut et au plus :data:`MAX_IMAGE_PX` de
        large (``None`` : inconnue ou vide)."""
        if not self.knows(key) or height <= 0:
            return None
        assert key is not None
        height = min(int(height), MAX_IMAGE_PX)
        cache_key = (key, "thumb", height)
        hit, cached = self._lookup(cache_key)
        if hit:
            return cached

        def build(image: Any) -> QImage | None:
            rgba = image.rgba
            rows, columns = np.flatnonzero(rgba[..., 3].any(axis=1)), np.flatnonzero(rgba[..., 3].any(axis=0))
            if not rows.size:
                return None
            cropped = rgba[rows[0]:rows[-1] + 1, columns[0]:columns[-1] + 1]
            scale = min(MAX_IMAGE_PX / cropped.shape[1], height / cropped.shape[0])
            size = (max(1, round(cropped.shape[1] * scale)), max(1, round(cropped.shape[0] * scale)))
            # Copie Qt et image réduite réservées tant qu'elles coexistent.
            with self._budget.reserve(4 * size[0] * size[1] + cropped.nbytes):
                source = self._qimage(cropped)
                return source.scaled(size[0], size[1], Qt.AspectRatioMode.IgnoreAspectRatio,
                                     Qt.TransformationMode.SmoothTransformation)

        return self._remember(cache_key, self._render(key, build))

    def overlay(self, key: str | None) -> tuple[QImage, int, int, tuple[int, int]] | None:
        """Image de l'état à sa résolution, sa position (x, y) et son plan, pour l'incruster sur la vidéo ; ``None`` :
        inconnue, vide ou refusée par le budget."""
        if not self.knows(key):
            return None
        assert key is not None
        cache_key = (key, "overlay", 0)
        hit, cached = self._lookup(cache_key)
        if not hit:
            def build(image: Any) -> QImage | None:
                self._positions[key] = (int(image.x), int(image.y))
                with self._budget.reserve(image.rgba.nbytes):  # copie Qt rendue, coexistant avec le rendu
                    return self._qimage(image.rgba)

            cached = self._remember(cache_key, self._render(key, build))
        if cached is None:
            return None
        x, y = self._positions.get(key, (0, 0))
        return cached, x, y, tuple(self._states[key][1].plane)

    def framed(self, key: str | None, width: int) -> QImage | None:
        """Plan réduit à ``width`` pixels de large (et au plus autant de haut, :data:`MAX_IMAGE_PX` au plus), fond
        sombre neutre, image à sa place et à son échelle."""
        if not self.knows(key) or width <= 0:
            return None
        assert key is not None
        width = min(int(width), MAX_IMAGE_PX)
        cache_key = (key, "frame", width)
        hit, cached = self._lookup(cache_key)
        if hit:
            return cached

        def build(image: Any) -> QImage | None:
            plane = self._states[key][1].plane
            scale = min(width / max(1, plane[0]), width / max(1, plane[1]))
            size = (max(1, round(plane[0] * scale)), max(1, round(plane[1] * scale)))
            # Cadre et copie Qt de l'image réservés jusqu'au retour : ils coexistent.
            with self._budget.reserve(4 * size[0] * size[1] + image.rgba.nbytes):
                framed = QImage(size[0], size[1], QImage.Format.Format_RGB32)
                framed.fill(QColor(_C.SUBTITLE_IMAGE_BG))
                rgba = image.rgba
                source = self._qimage(rgba)
                painter = QPainter(framed)
                painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
                painter.drawImage(QRect(round(image.x * scale), round(image.y * scale),
                                        max(1, round(rgba.shape[1] * scale)), max(1, round(rgba.shape[0] * scale))),
                                  source)
                painter.end()
                return framed

        return self._remember(cache_key, self._render(key, build))


__all__ = ["CACHE_BYTES", "MAX_IMAGE_PX", "RENDER_BUDGET_BYTES", "SubtitleImages"]
