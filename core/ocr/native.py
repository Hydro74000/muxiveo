"""Moteur OCR de l'extension mvo-ocr (bibliothèque C, ABI 1 : ``mvo-ocr/docs/ocr-abi.md`` du dépôt des extensions),
chargé par ctypes ; la version installée reste louée tant que le moteur est ouvert."""
from __future__ import annotations

import ctypes
import json
import threading
import weakref
from collections.abc import Callable, Sequence
from pathlib import Path

import numpy as np

from core import plugins

from .engine import NOT_INSTALLED, OcrError, OcrInputError, OcrLine, OcrUnavailable, check_batch

_OK, _ERROR, _INPUT_ERROR, _UNAVAILABLE, _CANCELLED = range(5)


def _bind(library: ctypes.CDLL) -> None:
    library.mvo_ocr_abi_version.restype = ctypes.c_uint32
    library.mvo_ocr_capabilities.restype = ctypes.c_char_p
    library.mvo_ocr_open.restype = ctypes.c_void_p
    library.mvo_ocr_open.argtypes = [ctypes.c_char_p, ctypes.c_int]
    for name in ("mvo_ocr_routes", "mvo_ocr_result", "mvo_ocr_error"):
        getattr(library, name).restype = ctypes.c_char_p
        getattr(library, name).argtypes = [ctypes.c_void_p]
    library.mvo_ocr_recognize.restype = ctypes.c_int
    library.mvo_ocr_recognize.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int,
                                          ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_int32),
                                          ctypes.c_int32]
    for name in ("mvo_ocr_cancel", "mvo_ocr_close"):
        getattr(library, name).restype = None
        getattr(library, name).argtypes = [ctypes.c_void_p]


class _Native:
    """Handle et bail d'un moteur, libérés une seule fois (``close`` ou ramasse-miettes)."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.library: ctypes.CDLL | None = None
        self.handle: int | None = None
        self.release = lambda: None

    def close(self) -> None:
        with self.lock:
            handle, self.handle = self.handle, None
            release, self.release = self.release, lambda: None
        if handle and self.library is not None:
            self.library.mvo_ocr_close(handle)
        release()


class NativeOcrEngine:
    """:class:`core.ocr.engine.OcrEngine` de l'extension : prétraitement et langues annoncés par la bibliothèque
    (capacités, routes), lots reconnus par ses fils. Un appel à la fois (``OcrSession.use``)."""

    def __init__(self, library: Path, data_dir: Path | None = None, *, threads: int = 0) -> None:
        data_dir = data_dir or library.parent
        self._native = native = _Native()
        weakref.finalize(self, native.close)
        if (data_dir / "manifest.json").is_file():
            try:
                lease = plugins.PluginLease(data_dir)
            except (OSError, plugins.PluginError) as exc:
                raise OcrUnavailable(str(exc)) from exc
            native.release = lease.release
        try:
            self._lib = native.library = ctypes.CDLL(str(library))
            _bind(self._lib)
            if self._lib.mvo_ocr_abi_version() != plugins.OCR_PLUGIN_ABI:
                raise OcrUnavailable("interface de mvo-ocr incompatible")
            capabilities = json.loads(self._lib.mvo_ocr_capabilities())
            self.name = f"mvo-ocr {capabilities['version']}"
            self.line_height = int(capabilities["line_height"])
            self.min_width = int(capabilities["min_width"])
            self.right_margin = int(capabilities["right_margin"])
            handle = self._lib.mvo_ocr_open(str(data_dir).encode("utf-8"), int(threads))
            if not handle:
                raise OcrUnavailable("mémoire insuffisante pour mvo-ocr")
            native.handle = handle
            error = self._lib.mvo_ocr_error(handle).decode("utf-8", "replace")
            if error:
                raise OcrUnavailable(f"mvo-ocr inutilisable : {error}")
            self._routes: dict[str, str] = json.loads(self._lib.mvo_ocr_routes(handle))
        except OcrUnavailable:
            self.close()
            raise
        except (OSError, AttributeError, ValueError, KeyError, TypeError) as exc:
            self.close()
            raise OcrUnavailable(f"chargement de mvo-ocr impossible : {exc}") from exc

    @classmethod
    def installed(cls) -> NativeOcrEngine:
        """Moteur de l'extension installée ; :class:`OcrUnavailable` (« OCR non installé ») sans elle."""
        found = plugins.installed_plugin(plugins.OCR)
        if found is None:
            problem = plugins.installed_problem(plugins.OCR)
            raise OcrUnavailable(f"extension OCR inutilisable : {problem}" if problem else NOT_INSTALLED)
        return cls(plugins.main_file(plugins.OCR, found), found.path)

    @property
    def routes(self) -> dict[str, str]:
        return dict(self._routes)

    def model(self, language: str) -> str | None:
        return self._routes.get(language)

    def recognize(self, lines: Sequence[np.ndarray], language: str) -> list[OcrLine]:
        check_batch(self, lines)
        handle = self._native.handle
        if not handle:
            raise OcrUnavailable("OCR fermé")
        kept = [np.ascontiguousarray(line) for line in lines]
        pointers = (ctypes.c_void_p * len(kept))(*(line.ctypes.data for line in kept))
        widths = (ctypes.c_int32 * len(kept))(*(line.shape[1] for line in kept))
        status = self._lib.mvo_ocr_recognize(handle, language.encode("utf-8"), len(kept), pointers, widths,
                                             self.line_height)
        if status != _OK:
            message = self._lib.mvo_ocr_error(handle).decode("utf-8", "replace") or "échec de mvo-ocr"
            if status == _UNAVAILABLE:
                raise OcrUnavailable(message)
            raise (OcrInputError if status == _INPUT_ERROR else OcrError)(message)
        result = json.loads(self._lib.mvo_ocr_result(handle))
        if len(result) != len(kept):
            raise OcrError("réponse de mvo-ocr incomplète")
        return [OcrLine(str(item["text"]), float(item["confidence"]), tuple(float(c) for c in item["chars"]))
                for item in result]

    def cancel(self) -> None:
        """Interrompt la reconnaissance en cours (depuis n'importe quel fil)."""
        with self._native.lock:  # jamais sur un moteur en cours de fermeture
            if self._native.handle:
                self._lib.mvo_ocr_cancel(self._native.handle)

    def close(self) -> None:
        self._native.close()


def _plain(text: str, **values: object) -> str:
    return text.format(**values)


def _installed_routes(found: plugins.InstalledPlugin) -> dict[str, object]:
    routes = json.loads((found.path / "routes.json").read_text(encoding="utf-8"))["languages"]
    if not isinstance(routes, dict):
        raise TypeError("languages")
    return routes


def recognized_languages() -> tuple[str, ...]:
    """Langues (ISO 639-2) que l'extension installée sait lire ; vide sans extension utilisable."""
    found = plugins.installed_plugin(plugins.OCR)
    try:
        return () if found is None else tuple(sorted(_installed_routes(found)))
    except (OSError, ValueError, KeyError, TypeError):
        return ()


def conversion_unavailable(language: str, translate: Callable[..., str] = _plain) -> str:
    """Raison pour laquelle une piste image de cette langue ne peut pas être convertie en texte (« » si elle le peut),
    d'après les routes de l'extension installée, sans charger sa bibliothèque ; ``translate`` : gabarit et valeurs
    (interface : ``translate_text``)."""
    from core.lang_tags import language_key

    found = plugins.installed_plugin(plugins.OCR)
    if found is None:
        problem = plugins.installed_problem(plugins.OCR)
        return (translate("extension OCR inutilisable : {reason}", reason=problem) if problem
                else translate("extension OCR non installée (page Extensions)"))
    try:
        routes = _installed_routes(found)
    except (OSError, ValueError, KeyError, TypeError):
        return translate("routes de l'extension OCR illisibles")
    key = language_key(language)
    if not key or key not in routes:
        return translate("langue « {name} » sans modèle OCR", name=key or "und")
    return ""


__all__ = ["NativeOcrEngine", "conversion_unavailable", "recognized_languages"]
