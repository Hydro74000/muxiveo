"""Images des sous-titres PGS / VobSub d'un studio : rendu à la demande sous un budget (256 Mio), vignettes et images
cadrées gardées en cache borné. Fond sombre neutre (:data:`SUBTITLE_IMAGE_BG` du système de design)."""
from __future__ import annotations

from collections import OrderedDict
from typing import Any

import numpy as np
from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QColor, QImage, QPainter

from core.subtitles import pgs, vobsub
from core.subtitles.budget import DecodeBudget
from ui.design_system import colors as _C

#: Mémoire des rendus d'un studio (tampons RGBA du décodage) et des images gardées en cache.
RENDER_BUDGET_BYTES = 256 * 1024 * 1024
CACHE_BYTES = 64 * 1024 * 1024


class SubtitleImages:
    """Images des états d'écran par clé d'image (``SubtitleCue.image``) : vignette recadrée sur l'encre, ou plan
    entier réduit avec l'image à sa place."""

    def __init__(self, budget_bytes: int = RENDER_BUDGET_BYTES, cache_bytes: int = CACHE_BYTES) -> None:
        self._states: dict[str, tuple[Any, Any]] = {}
        self._budget = DecodeBudget(budget_bytes)
        self._cache: OrderedDict[tuple[str, str, int], QImage | None] = OrderedDict()
        self._cache_limit = cache_bytes
        self._cached = 0

    def add_track(self, track: Any) -> None:
        """États d'une piste lue (``BitmapTrack``) : un par clé d'image."""
        module = pgs if isinstance(track.track, pgs.PgsTrack) else vobsub
        for state in track.track.states:
            if state.key and state.key not in self._states:
                self._states[state.key] = (module, state)

    def knows(self, key: str | None) -> bool:
        return bool(key) and key in self._states

    def _rgba(self, key: str) -> tuple[np.ndarray, int, int, tuple[int, int]] | None:
        """Image RGBA de la zone visible, position et plan ; ``None`` : rien à montrer ou rendu refusé."""
        found = self._states.get(key)
        if found is None:
            return None
        module, state = found
        with module.rendered(state, budget=self._budget) as image:
            if image.rgba is None:
                return None
            return image.rgba.copy(), image.x, image.y, tuple(state.plane)

    @staticmethod
    def _qimage(rgba: np.ndarray) -> QImage:
        height, width = rgba.shape[:2]
        data = np.ascontiguousarray(rgba)
        return QImage(data.data, width, height, 4 * width, QImage.Format.Format_RGBA8888).copy()

    def _remember(self, key: tuple[str, str, int], image: QImage | None) -> QImage | None:
        self._cache[key] = image
        self._cached += image.sizeInBytes() if image is not None else 0
        while self._cached > self._cache_limit and len(self._cache) > 1:
            _old, dropped = self._cache.popitem(last=False)
            self._cached -= dropped.sizeInBytes() if dropped is not None else 0
        return image

    def _lookup(self, key: tuple[str, str, int]) -> tuple[bool, QImage | None]:
        if key in self._cache:
            self._cache.move_to_end(key)
            return True, self._cache[key]
        return False, None

    def thumbnail(self, key: str | None, height: int) -> QImage | None:
        """Image recadrée sur ses pixels visibles, à ``height`` pixels de haut (``None`` : inconnue ou vide)."""
        if not self.knows(key) or height <= 0:
            return None
        assert key is not None
        cache_key = (key, "thumb", int(height))
        hit, cached = self._lookup(cache_key)
        if hit:
            return cached
        rendered = self._rgba(key)
        image = None
        if rendered is not None:
            rgba = rendered[0]
            rows, columns = np.flatnonzero(rgba[..., 3].any(axis=1)), np.flatnonzero(rgba[..., 3].any(axis=0))
            if rows.size:
                cropped = rgba[rows[0]:rows[-1] + 1, columns[0]:columns[-1] + 1]
                image = self._qimage(cropped).scaledToHeight(int(height), Qt.TransformationMode.SmoothTransformation)
        return self._remember(cache_key, image)

    def framed(self, key: str | None, width: int) -> QImage | None:
        """Plan entier réduit à ``width`` pixels de large, fond sombre neutre, image à sa place et à son échelle."""
        if not self.knows(key) or width <= 0:
            return None
        assert key is not None
        cache_key = (key, "frame", int(width))
        hit, cached = self._lookup(cache_key)
        if hit:
            return cached
        rendered = self._rgba(key)
        image = None
        if rendered is not None:
            rgba, x, y, plane = rendered
            scale = width / max(1, plane[0])
            height = max(1, round(plane[1] * scale))
            image = QImage(int(width), height, QImage.Format.Format_RGB32)
            image.fill(QColor(_C.SUBTITLE_IMAGE_BG))
            painter = QPainter(image)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            target = QRect(round(x * scale), round(y * scale), max(1, round(rgba.shape[1] * scale)),
                           max(1, round(rgba.shape[0] * scale)))
            painter.drawImage(target, self._qimage(rgba))
            painter.end()
        return self._remember(cache_key, image)


__all__ = ["CACHE_BYTES", "RENDER_BUDGET_BYTES", "SubtitleImages"]
