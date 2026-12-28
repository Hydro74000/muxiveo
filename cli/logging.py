"""Small stdout/stderr logger used by the headless CLI."""

from __future__ import annotations

import json
import os
import sys
import threading
from typing import Any

from core.jobs.json_io import json_default
from core.service.events import Emitter, Event


class EventStreamSink:
    """Écrit chaque événement de service en JSON Lines (``--log-format events``)."""

    def __init__(self, stream=None) -> None:
        self.stream = stream or sys.stderr
        self._lock = threading.Lock()

    def emit(self, event: Event) -> None:
        line = json.dumps(event.to_dict(), ensure_ascii=False, default=json_default)
        with self._lock:
            print(line, file=self.stream, flush=True)


_COLORS = {"warning": "\033[1;33m", "error": "\033[1;31m"}


def _colored(stream: Any) -> bool:
    """Terminal qui affiche les couleurs ; jamais une sortie redirigée, ni avec ``NO_COLOR``."""
    if os.environ.get("NO_COLOR") or os.environ.get("TERM") == "dumb":
        return False
    if sys.platform == "win32" and not (os.environ.get("WT_SESSION") or os.environ.get("ANSICON")):
        return False
    try:
        return bool(stream.isatty())
    except (AttributeError, ValueError):
        return False


class Logger:
    def __init__(self, *, fmt: str = "text", stream=None) -> None:
        self.fmt = fmt
        self.stream = stream or sys.stderr
        # Format « events » : journal de la session CLI publié comme événements versionnés.
        self.event_sink = EventStreamSink(self.stream) if fmt == "events" else None
        self.events = Emitter(self.event_sink) if self.event_sink is not None else None
        # Les workflows publient depuis leurs fils d'exécution (relais directs) : une ligne à la fois.
        self._lock = threading.Lock()

    def emit(self, level: str, message: str, **fields: Any) -> None:
        if self.events is not None:
            self.events.log(level, message, **fields)
            return
        if self.fmt == "jsonl":
            payload = {"level": level.lower(), "message": message, **fields}
            line = json.dumps(payload, ensure_ascii=False, default=json_default)
        else:
            line = f"[{level.upper()}] {message}"
            color = _COLORS.get({"warn": "warning"}.get(level.lower(), level.lower()))
            if color and _colored(self.stream):
                line = f"{color}{line}\033[0m"
        with self._lock:
            print(line, file=self.stream)

    def workflow_log(self, level: str, message: str) -> None:
        self.emit(level, message)
