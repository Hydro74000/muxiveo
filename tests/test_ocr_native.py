"""Moteur OCR de l'extension mvo-ocr (ctypes) face à une bibliothèque simulée : capacités, routes, lots transmis,
statuts, fermeture unique, bail de la version installée."""
from __future__ import annotations

import ctypes
import json
from pathlib import Path

import numpy as np
import pytest

from core import plugins
from core.ocr import native
from core.ocr.engine import (
    NOT_INSTALLED,
    OcrError,
    OcrInputError,
    OcrSession,
    OcrUnavailable,
    installed_engine_factory,
)
from core.ocr.native import NativeOcrEngine


class _Fn:
    """Fonction C simulée : ``restype`` / ``argtypes`` acceptés et ignorés."""

    def __init__(self, body) -> None:  # noqa: ANN001
        self.body = body
        self.restype = self.argtypes = None

    def __call__(self, *args):  # noqa: ANN002, ANN204
        return self.body(*args)


class FakeLibrary:
    """ABI 1 de mvo-ocr en Python : lit les octets de chaque ligne transmise."""

    def __init__(self, *, abi: int = 1, open_error: str = "", status: int = 0, error: str = "") -> None:
        self.calls: list[tuple[str, list[bytes], list[int], int]] = []
        self.closed: list[int] = []
        self.cancelled = 0
        self.status, self.error = status, error
        self.mvo_ocr_abi_version = _Fn(lambda: abi)
        self.mvo_ocr_capabilities = _Fn(lambda: json.dumps({
            "name": "mvo-ocr", "version": "0.1.0", "abi": 1, "line_height": 48, "min_width": 1, "right_margin": 0,
            "max_batch": 64, "max_width": 4096}).encode())
        self.mvo_ocr_open = _Fn(lambda path, threads: 7)
        self.mvo_ocr_error = _Fn(lambda handle: (open_error if not self.calls else self.error).encode())
        self.mvo_ocr_routes = _Fn(lambda handle: b'{"fra": "ppocr-v6-small", "heb": "tesseract-heb"}')
        self.mvo_ocr_recognize = _Fn(self._recognize)
        self.mvo_ocr_result = _Fn(lambda handle: self._result)
        self.mvo_ocr_cancel = _Fn(self._cancel)
        self.mvo_ocr_close = _Fn(lambda handle: self.closed.append(handle))
        self._result = b"[]"

    def _cancel(self, handle: int) -> None:
        self.cancelled += 1

    def _recognize(self, handle, language, count, pointers, widths, height):  # noqa: ANN001
        lines = [ctypes.string_at(pointers[i], widths[i] * height) for i in range(count)]
        self.calls.append((language.decode(), lines, [widths[i] for i in range(count)], height))
        self._result = json.dumps([{"text": f"ligne {i} « {line[0]} »", "confidence": 0.75, "chars": [0.5, 1.0]}
                                   for i, line in enumerate(lines)]).encode()
        return self.status


@pytest.fixture
def fake(monkeypatch):
    def install(**options):
        library = FakeLibrary(**options)
        monkeypatch.setattr(native.ctypes, "CDLL", lambda _path: library)
        return library
    return install


def test_capabilities_and_routes_come_from_the_library(fake, tmp_path: Path) -> None:
    fake()
    engine = NativeOcrEngine(tmp_path / "libmvo_ocr.so")
    assert (engine.name, engine.line_height, engine.min_width, engine.right_margin) == ("mvo-ocr 0.1.0", 48, 1, 0)
    assert engine.model("fra") == "ppocr-v6-small" and engine.model("heb") == "tesseract-heb"
    assert engine.model("und") is None and engine.model("srp") is None


def test_lines_are_passed_with_their_widths_and_results_parsed(fake, tmp_path: Path) -> None:
    library = fake()
    engine = NativeOcrEngine(tmp_path / "libmvo_ocr.so")
    first = np.full((48, 30), 200, dtype=np.uint8)
    second = np.asfortranarray(np.full((48, 70), 90, dtype=np.uint8))  # recopiée en contigu avant l'appel
    lines = engine.recognize([first, second], "fra")
    language, sent, widths, height = library.calls[0]
    assert (language, widths, height) == ("fra", [30, 70], 48)
    assert sent == [first.tobytes(), np.ascontiguousarray(second).tobytes()]
    assert [line.text for line in lines] == ["ligne 0 « 200 »", "ligne 1 « 90 »"]
    assert lines[0].confidence == 0.75 and lines[0].char_confidences == (0.5, 1.0)


@pytest.mark.parametrize("status, kind", [(3, OcrUnavailable), (2, OcrInputError), (1, OcrError), (4, OcrError)])
def test_library_statuses_become_typed_errors(fake, tmp_path: Path, status: int, kind: type) -> None:
    fake(status=status, error="refus de la bibliothèque")
    engine = NativeOcrEngine(tmp_path / "libmvo_ocr.so")
    with pytest.raises(kind, match="refus de la bibliothèque"):
        engine.recognize([np.zeros((48, 10), dtype=np.uint8)], "fra")


def test_batch_out_of_contract_is_refused_before_the_library(fake, tmp_path: Path) -> None:
    library = fake()
    engine = NativeOcrEngine(tmp_path / "libmvo_ocr.so")
    with pytest.raises(OcrInputError):
        engine.recognize([np.zeros((47, 10), dtype=np.uint8)], "fra")
    with pytest.raises(OcrInputError):
        engine.recognize([np.zeros((48, 10), dtype=np.uint8)] * 65, "fra")
    assert not library.calls


def test_incompatible_or_unusable_library_is_unavailable_and_closed(fake, tmp_path: Path) -> None:
    fake(abi=2)
    with pytest.raises(OcrUnavailable, match="incompatible"):
        NativeOcrEngine(tmp_path / "libmvo_ocr.so")
    library = fake(open_error="routes.json : version inconnue")
    with pytest.raises(OcrUnavailable, match="version inconnue"):
        NativeOcrEngine(tmp_path / "libmvo_ocr.so")
    assert library.closed == [7]  # moteur ouvert puis refusé : refermé


def test_close_is_done_once_and_the_engine_refuses_afterwards(fake, tmp_path: Path) -> None:
    library = fake()
    engine = NativeOcrEngine(tmp_path / "libmvo_ocr.so")
    engine.cancel()
    engine.close()
    engine.close()
    engine.cancel()  # sans effet sur un moteur fermé
    assert library.closed == [7] and library.cancelled == 1
    with pytest.raises(OcrUnavailable, match="OCR fermé"):
        engine.recognize([np.zeros((48, 10), dtype=np.uint8)], "fra")


def test_installed_version_is_leased_while_the_engine_is_open(fake, tmp_path: Path) -> None:
    fake()
    version = tmp_path / "mvo-ocr" / "0.1.0"
    version.mkdir(parents=True)
    (version / "manifest.json").write_text("{}", encoding="utf-8")
    engine = NativeOcrEngine(version / "libmvo_ocr.so", version)
    assert list(version.glob(".lease-*"))
    engine.close()
    assert not list(version.glob(".lease-*"))


def test_without_the_extension_ocr_is_not_installed() -> None:
    assert plugins.installed_plugin(plugins.OCR) is None
    with pytest.raises(OcrUnavailable, match=NOT_INSTALLED):
        NativeOcrEngine.installed()
    session = OcrSession(installed_engine_factory())
    with pytest.raises(OcrUnavailable, match=NOT_INSTALLED):
        session.engine()


def test_ocr_extension_is_declared_with_its_interface() -> None:
    assert plugins.EXTENSIONS[plugins.OCR_PLUGIN_ID] is plugins.OCR
    assert plugins.OCR.check({"abi": 1}) is None and plugins.OCR.check({"abi": 2})
    assert plugins.OCR.supports("linux-x86_64") and plugins.OCR.supports("windows-x86_64")
    assert plugins.OCR.supports("macos-arm64") and not plugins.OCR.pinned_release


def test_refused_installed_version_keeps_its_reason(monkeypatch) -> None:
    from core.ocr.native import conversion_unavailable
    from core.service.ops.plugins import plugin_status

    monkeypatch.setattr(plugins, "platform_tag", lambda *_a, **_k: "linux-x86_64")
    base = plugins.plugins_root() / plugins.OCR_PLUGIN_ID
    version = base / "0.2.0"
    version.mkdir(parents=True)
    (version / "manifest.json").write_text(json.dumps({"name": "mvo-ocr", "abi": 2}), encoding="utf-8")
    (base / "current.json").write_text(json.dumps({"version": "0.2.0", "dir": "0.2.0"}), encoding="utf-8")
    assert plugins.installed_plugin(plugins.OCR) is None
    assert plugins.installed_problem(plugins.OCR) == "Interface OCR incompatible"
    with pytest.raises(OcrUnavailable, match="inutilisable : Interface OCR incompatible"):
        NativeOcrEngine.installed()
    assert conversion_unavailable("fre") == "extension OCR inutilisable : Interface OCR incompatible"
    status = plugin_status(plugins.OCR, object(), None)
    assert status["installed_version"] is None and "Interface OCR incompatible" in status["status"]


def test_incomplete_pointer_and_cli_listing_give_the_reason(monkeypatch, capsys) -> None:
    from cli.plugins import _print_status
    from core.service.ops.plugins import plugin_status

    monkeypatch.setattr(plugins, "platform_tag", lambda *_a, **_k: "linux-x86_64")
    base = plugins.plugins_root() / plugins.OCR_PLUGIN_ID
    (base / "0.1.0").mkdir(parents=True)
    (base / "current.json").write_text(json.dumps({"dir": "0.1.0"}), encoding="utf-8")
    assert plugins.installed_problem(plugins.OCR).startswith("pointeur de version illisible")
    (base / "0.1.0" / "manifest.json").write_text(json.dumps({"name": "mvo-ocr", "abi": 2}), encoding="utf-8")
    (base / "current.json").write_text(json.dumps({"version": "0.1.0", "dir": "0.1.0"}), encoding="utf-8")
    _print_status(plugin_status(plugins.OCR, object(), None))
    assert "Interface OCR incompatible" in capsys.readouterr().out
