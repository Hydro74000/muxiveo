"""Tone mapping HDR → SDR des aperçus (encodage, écoute du Synchro Studio) : libplacebo si le filtre fonctionne
réellement (sonde d'une image, Vulkan compris), sinon zscale + tonemap sur le processeur."""
from __future__ import annotations

import subprocess
import threading
from collections.abc import Callable

from core.runner import TaskCancelledError
from core.subprocess_utils import run_cancellable_capture, subprocess_text_kwargs

_READY: dict[str, bool] = {}
_LOCK = threading.Lock()


def hdr_kind(color_transfer: str | None) -> str:
    """``pq``, ``hlg`` ou ``""`` d'après le transfert annoncé par FFprobe (premier champ CSV)."""
    transfer = str(color_transfer or "").split(",", 1)[0].strip().lower()
    return {"smpte2084": "pq", "arib-std-b67": "hlg"}.get(transfer, "")


def libplacebo_tonemap_filter(kind: str) -> str:
    """Filtre HDR → SDR par libplacebo (GPU) ; vide hors PQ / HLG."""
    if (kind or "").strip().lower() not in {"pq", "hlg"}:
        return ""
    return ("libplacebo=tonemapping=auto:colorspace=bt709:color_primaries=bt709:color_trc=bt709:range=tv:"
            "format=yuv420p")


def zscale_tonemap_filter(kind: str) -> str:
    """Repli HDR → SDR par zscale + tonemap (processeur), indications d'entrée explicites ; vide hors PQ / HLG."""
    kind = (kind or "").strip().lower()
    if kind not in {"pq", "hlg"}:
        return ""
    tin, tonemap = (("smpte2084", "tonemap=tonemap=hable:desat=2:peak=1000") if kind == "pq"
                    else ("arib-std-b67", "tonemap=tonemap=mobius:desat=2"))
    return (f"zscale=tin={tin}:min=bt2020nc:pin=bt2020:t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,"
            f"{tonemap},zscale=t=bt709:m=bt709:r=tv,format=yuv420p")


def _run(command: list[str], timeout: float, cancel_cb: Callable[[], bool] | None) -> subprocess.CompletedProcess:
    """Sonde annulable (``TaskCancelledError`` : jamais prise pour une indisponibilité)."""
    def check_cancelled() -> None:
        if cancel_cb is not None and cancel_cb():
            raise TaskCancelledError()

    return run_cancellable_capture(command, cancel_cb=cancel_cb, check_cancelled=check_cancelled, check=False,
                                   timeout=timeout, **subprocess_text_kwargs())


def has_libplacebo(ffmpeg: str, *, cancel_cb: Callable[[], bool] | None = None) -> bool:
    """Filtre libplacebo compilé dans ``ffmpeg``."""
    try:
        result = _run([ffmpeg, "-hide_banner", "-filters"], 10, cancel_cb)
    except (FileNotFoundError, OSError, subprocess.SubprocessError):
        return False
    return "libplacebo" in (result.stdout or "")


def libplacebo_ready(ffmpeg: str, *, cancel_cb: Callable[[], bool] | None = None) -> bool:
    """Filtre libplacebo présent et fonctionnel (une image, Vulkan créé par le filtre) ; mémorisé par binaire, jamais
    après une annulation."""
    with _LOCK:
        if ffmpeg in _READY:
            return _READY[ffmpeg]
    ready = has_libplacebo(ffmpeg, cancel_cb=cancel_cb)
    if ready:
        try:
            result = _run([ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                           "color=c=black:s=64x64,format=yuv420p10le", "-frames:v", "1", "-vf",
                           "libplacebo=format=yuv420p10le", "-f", "null", "-"], 60, cancel_cb)
            ready = result.returncode == 0
        except (FileNotFoundError, OSError, subprocess.SubprocessError):
            ready = False
    with _LOCK:
        _READY[ffmpeg] = ready
    return ready


def tonemap_filter(ffmpeg: str, kind: str, *, cancel_cb: Callable[[], bool] | None = None) -> str:
    """Tone mapping d'un aperçu : libplacebo s'il fonctionne, sinon zscale ; vide pour une vidéo SDR."""
    if not kind:
        return ""
    return (libplacebo_tonemap_filter(kind) if libplacebo_ready(ffmpeg, cancel_cb=cancel_cb)
            else zscale_tonemap_filter(kind))


__all__ = ["has_libplacebo", "hdr_kind", "libplacebo_ready", "libplacebo_tonemap_filter", "tonemap_filter",
           "zscale_tonemap_filter"]
