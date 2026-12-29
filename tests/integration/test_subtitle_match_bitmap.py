"""Appariement de pistes image réelles (lot B9) : ``.sup`` et MKV lus par le magasin, empreintes, mise en page."""
from __future__ import annotations

import random
import shutil
import subprocess
from pathlib import Path

import pytest

from core.workflows.subtitle_sync_scan import SubtitleSyncScanner
from tests.test_subtitles_pgs import clear, show, sup

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
                                reason="ffmpeg/ffprobe requis")

WORDS = ("je tu il nous vous maison voiture partir venir demain hier jamais toujours pourquoi capitaine docteur "
         "Paris Londres argent mission planète soleil lune nuit jour vite écoute regarde attends porte").split()


def _glyphs(text: str, rng: random.Random, alphabet: dict[str, list[list[int]]]) -> list[list[int]]:
    """Ligne « écrite » : un motif de 24 × 9 pixels par caractère (le même pour un même caractère), espace de 8."""
    rows: list[list[int]] = [[] for _ in range(24)]
    for char in text:
        if char == " ":
            pattern = [[0] * 8 for _ in range(24)]
        else:
            pattern = alphabet.setdefault(char, [[1 if rng.random() < 0.45 else 0 for _ in range(9)] + [0, 0]
                                                 for _ in range(24)])
        for row, part in zip(rows, pattern):
            row.extend(part)
    return rows


def _image(lines: tuple[str, ...], rng: random.Random, alphabet) -> list[list[int]]:
    blocks = [_glyphs(line, rng, alphabet) for line in lines]
    width = max(len(block[0]) for block in blocks)
    rows: list[list[int]] = []
    for block in blocks:
        rows += [row + [0] * (width - len(row)) for row in block] + [[0] * width for _ in range(10)]
    return rows[:-10]


def _film(count: int, seed: int = 2):
    """Répliques ``(début s, fin s, lignes)`` : textes aléatoires, durées et écarts variés."""
    rng = random.Random(seed)
    cues, t = [], 5.0
    for _ in range(count):
        duration = rng.uniform(1.0, 3.5)
        lines = tuple(" ".join(rng.sample(WORDS, rng.randint(2, 5))) for _ in range(1 if rng.random() < 0.6 else 2))
        cues.append((t, t + duration, lines))
        t += duration + rng.uniform(0.4, 5.0)
    return cues


def _sup(path: Path, film, *, shift_s: float = 0.0, x: int = 200, final_clear: bool = True) -> Path:
    rng, alphabet = random.Random(11), {}
    sets = []
    for index, (start, stop, lines) in enumerate(film):
        sets.append((start + shift_s, show(_image(lines, rng, alphabet), x=x, y=880)))
        if final_clear or index < len(film) - 1:
            sets.append((stop + shift_s, clear()))
    path.write_bytes(sup(*sets))
    return path


def _mkv(path: Path, film, **kwargs) -> Path:
    """MKV : vidéo depuis 0 et piste PGS à ses instants (``-copyts``) : axe source = temps du fichier (un ``.sup``
    seul est lu, comme par FFmpeg, depuis son premier PTS)."""
    sup_path = _sup(path.with_suffix(".sup"), film, **kwargs)
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=64x64:r=5:d=1", "-copyts", "-i",
                    str(sup_path), "-map", "0:v", "-map", "1:s", "-c:v", "ffv1", "-c:s", "copy",
                    "-metadata:s:s:0", "language=fra", str(path)], check=True, timeout=120)
    return path


def _srt(path: Path, film, *, shift_s: float = 0.0) -> Path:
    def stamp(value: float) -> str:
        ms = round(value * 1000)
        return f"{ms // 3_600_000:02d}:{ms // 60_000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"

    blocks = [f"{rank}\n{stamp(start + shift_s)} --> {stamp(stop + shift_s)}\n" + "\n".join(lines) + "\n"
              for rank, (start, stop, lines) in enumerate(film, 1)]
    path.write_text("\n".join(blocks), encoding="utf-8")
    return path


def test_two_masters_placed_differently_pair_by_image(tmp_path) -> None:
    film = _film(80)
    reference = _mkv(tmp_path / "ref.mkv", film)
    target = _mkv(tmp_path / "tgt.mkv", film, shift_s=1.5, x=237)  # autre placement : autres clés d'image
    measurement = SubtitleSyncScanner().measure(reference, None, target, None)
    assert measurement.method == "image"
    assert [segment.shift_ms for segment in measurement.calibration.segments] == [-1500.0]
    assert len(measurement.pairs) >= 0.95 * len(film)
    assert all(pair.reference_ids[0][1] == pair.target_ids[0][1] for pair in measurement.pairs)


def test_pgs_reference_and_srt_target_pair_by_layout(tmp_path) -> None:
    film = _film(80, seed=3)
    measurement = SubtitleSyncScanner().measure(_mkv(tmp_path / "ref.mkv", film), None,
                                                _srt(tmp_path / "tgt.srt", film, shift_s=-0.8), None)
    assert measurement.method == "layout"
    assert [segment.shift_ms for segment in measurement.calibration.segments] == [800.0]
    assert len(measurement.pairs) >= 0.9 * len(film)


def test_standalone_sup_is_measured_on_its_own_axis(tmp_path) -> None:
    """``.sup`` seul : axe depuis son premier PTS (7 s ici) ; piste d'un MKV désignée par son sélecteur."""
    film = _film(60, seed=4)
    mkv = _mkv(tmp_path / "film.mkv", film)
    target = _sup(tmp_path / "tgt.sup", film, shift_s=2.0, x=150)
    measurement = SubtitleSyncScanner().measure(mkv, "0:s:0", target, None)
    assert measurement.method == "image"
    segments = measurement.calibration.segments  # .sup à 90 kHz face au MKV à 1 ms : médiane à 1 ms près
    assert len(segments) == 1 and abs(segments[0].shift_ms - 5000.0) <= 1.0
    comparison = SubtitleSyncScanner().compare(mkv, "0:s:0", target, None, measurement.calibration)
    assert comparison.method == "image" and len(comparison.pairs) >= 0.95 * len(film)


def test_short_sup_without_final_clear_falls_back_on_its_state_activity(tmp_path) -> None:
    """Trop peu d'images pour l'appariement : corrélation de l'activité des états ; ``.sup`` autonome sans effacement
    final (dernier état ouvert : fin finie), sur son axe (depuis son premier PTS, règle B4)."""
    from core.subtitles.sources import read_bitmap_track

    film = _film(9, seed=5)
    reference = _mkv(tmp_path / "ref.mkv", film, final_clear=False)
    target = _sup(tmp_path / "tgt.sup", film, shift_s=0.6, x=260, final_clear=False)
    assert read_bitmap_track(target).track.states[-1].end_ns is None  # dernier état resté ouvert
    measurement = SubtitleSyncScanner().measure(reference, None, target, None)
    assert measurement.method == "correlation"
    # Cible sur son axe : réplique i à t_i − t_0 ; référence (MKV) à t_i → écart = t_0.
    assert abs(measurement.calibration.segments[0].shift_ms - film[0][0] * 1000) <= 20


# ── Contrats publics : subtitle.cues, sync.subtitle_compare, sync-scan ────────────────────────────────────────────
def _service(operation: str, request: dict, ports: dict | None = None):
    from types import SimpleNamespace

    from core.service import ExecutionContext, ListSink
    from core.service.catalog import CATALOG
    from core.service.operations import call

    config = SimpleNamespace(tool_ffprobe="ffprobe", tool_ffmpeg="ffmpeg", tool_mediainfo="mediainfo",
                             sync_cadence_auto_apply=True, sync_cadence_audio_method="auto")
    return call(CATALOG, operation, request, ExecutionContext.create(config, ListSink(), ports=ports or {}))


def _cli(argv: list[str], capsys) -> object:
    import json

    from cli.logging import Logger
    from cli.parser import build_parser
    from core.config import AppConfig

    args = build_parser().parse_args(argv)
    assert args.func(args, AppConfig(), Logger(fmt="text")) == 0
    return json.loads(capsys.readouterr().out)


def test_subtitle_cues_of_a_sup_lists_its_screen_states_in_the_service_and_the_cli(tmp_path, capsys) -> None:
    import json

    from tests._json_schema import result_errors

    film = _film(10, seed=6)
    path = _sup(tmp_path / "vf.sup", film)
    result = _service("subtitle.cues", {"input": str(path)})
    assert result_errors("subtitle.cues", result) == []
    data = json.loads(json.dumps(result.to_dict()))
    assert data["reader"] == "sup" and data["codec"] == "hdmv_pgs_subtitle" and data["plane"] == [1920, 1080]
    assert len(data["cues"]) == len(film)
    for cue, (_start, _stop, lines) in zip(data["cues"], film):
        assert cue["text"] is None and cue["lines"] == [] and cue["image_id"]
        assert cue["line_count"] == len(lines) and cue["box"][0] == 200 and cue["box"][1] == 880
    assert _cli(["subtitle-cues", "-i", str(path)], capsys) == data


def test_pgs_srt_comparison_gives_the_same_pairs_in_the_service_and_the_cli(tmp_path, capsys) -> None:
    import json

    film = _film(60, seed=8)
    reference, target = _mkv(tmp_path / "ref.mkv", film), _srt(tmp_path / "tgt.srt", film, shift_s=-0.8)
    free = json.loads(json.dumps(_service("sync.subtitle_compare", {"ref": str(reference),
                                                                    "target": str(target)}).to_dict()))
    assert free["method"] == "layout" and free["stream_ref"] == "0:1"
    assert [segment["shift_ms"] for segment in free["calibration"]["segments"]] == [800.0]
    assert len(free["pairs"]) >= 0.9 * len(film) and {pair["kind"] for pair in free["pairs"]} == {"layout"}
    assert _cli(["sync-subtitle-compare", "--ref", str(reference), "--target", str(target)], capsys) == free
    placed = _service("sync.subtitle_compare", {"ref": str(reference), "target": str(target),
                                                "calibration": {"value": free["calibration"]}}).to_dict()
    assert placed["mode"] == "calibrated" and placed["method"] == "layout"
    assert [pair["reference"] for pair in placed["pairs"]] == [pair["reference"] for pair in free["pairs"]]


def _vobsub_idx(path: Path, film, *, shift_s: float = 0.0) -> Path:
    from tests.integration.test_subtitle_sources import _idx_sub
    from tests.test_subtitles_vobsub import shown

    rng, alphabet = random.Random(13), {}
    events = [(round((start + shift_s) * 1000), shown(min(1000, round((stop - start) * 90_000 / 1024)),
                                                       rows=_image(lines[:1], rng, alphabet), x=60, y=480))
              for start, stop, lines in film]
    return _idx_sub(path, [("fr", events)])


def _pgs_without_audio(path: Path, film, **kwargs) -> Path:
    """MKV vidéo + PGS, sans audio."""
    return _mkv(path, film, **kwargs)


@pytest.mark.parametrize("kind", ["sup", "idx", "mkv"])
def test_sync_scan_auto_detects_image_subtitles_without_audio(tmp_path, kind) -> None:
    """Type auto, sélecteurs omis : ``.sup`` / ``.idx`` autonomes et MKV image sans audio lus comme sous-titres (jamais
    « audio » conclu sur le défaut 0:a:0)."""
    film = _film(40, seed=9)
    if kind == "sup":
        reference, target = _mkv(tmp_path / "ref.mkv", film), _sup(tmp_path / "tgt.sup", film, shift_s=1.0, x=230)
    elif kind == "idx":
        reference = _vobsub_idx(tmp_path / "ref", film)
        target = _vobsub_idx(tmp_path / "tgt", film, shift_s=1.0)
    else:
        reference = _pgs_without_audio(tmp_path / "ref.mkv", film)
        target = _pgs_without_audio(tmp_path / "tgt.mkv", film, shift_s=1.0, x=230)
    result = _service("sync.scan", {"ref": str(reference), "target": str(target)},
                      ports={"video_fps": lambda _path: None})
    from tests._json_schema import result_errors

    assert result_errors("sync.scan", result) == []  # méthode « image » publiée par le schéma
    assert result.subtitle_match is not None and result.subtitle_match.method in ("image", "correlation")
    shift = result.calibration["segments"][0]["shift_ms"]
    # .sup autonome : axe depuis son premier PTS (6 s) ; .idx et MKV : temps du fichier.
    assert abs(shift - (5000.0 if kind == "sup" else -1000.0)) <= 20, shift


def test_sync_scan_explicit_incompatible_selector_is_diagnosed(tmp_path, capsys, qt_app) -> None:
    from core.service.errors import ApiError, ErrorCode

    film = _film(12, seed=10)
    reference, target = _mkv(tmp_path / "ref.mkv", film), _sup(tmp_path / "tgt.sup", film)
    with pytest.raises(ApiError) as caught:
        _service("sync.scan", {"ref": str(reference), "target": str(target), "stream_target": "0:a:0"},
                 ports={"video_fps": lambda _path: None})
    assert caught.value.code is ErrorCode.VALIDATION
    from cli.main import main
    from core.jobs.constants import EXIT_VALIDATION

    assert main(["sync-scan", "--ref", str(reference), "--target", str(target), "--stream-target",
                 "0:a:0"]) == EXIT_VALIDATION
    assert "Aucun flux ne correspond à « 0:a:0 » dans tgt.sup" in capsys.readouterr().err


@pytest.mark.parametrize("by_language", [False, True])
def test_audio_master_against_a_pgs_only_target_uses_its_screen_states(tmp_path, monkeypatch, by_language) -> None:
    """Master audio seul, donneur PGS seul (type auto, sélecteur omis ou désignant la piste par sa langue) : branche
    acoustique sur les intervalles des états d'écran."""
    from core.workflows.subtitle_sync_scan import SubtitleSyncScanner
    from core.workflows.sync_calibration import SyncCalibration

    film = _film(15, seed=12)
    reference = tmp_path / "master.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=60", "-c:a", "flac",
                    str(reference)], check=True, timeout=120)
    target = _pgs_without_audio(tmp_path / "donor.mkv", film)
    seen = []

    def acoustic(self, _ref, stream, cues, **_kwargs):
        seen.append((stream, [(round(cue.start_ms), round(cue.end_ms)) for cue in cues]))
        return SyncCalibration.linear(-250), 0.7

    monkeypatch.setattr(SubtitleSyncScanner, "acoustic_calibration", acoustic)
    request = {"ref": str(reference), "target": str(target)}
    if by_language:
        # Code écrit par le muxeur (FFmpeg master : ISO 639-2/B « fre », versions antérieures : « fra »).
        written = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "s:0", "-show_entries",
                                  "stream_tags=language", "-of", "csv=p=0", str(target)],
                                 check=True, capture_output=True, text=True, timeout=60).stdout.strip()
        request["stream_target"] = f"0:s:m:language:{written}"
    monkeypatch.setattr(SubtitleSyncScanner, "historic_cues", lambda *_a, **_k: pytest.fail("lecture texte"))
    result = _service("sync.scan", request, ports={"video_fps": lambda _path: None})
    assert result.calibration["segments"][0]["shift_ms"] == -250.0
    assert seen[0][0] == "0:a:0" and len(seen[0][1]) == len(film)
    assert all(abs(start - round(film_start * 1000)) <= 1 for (start, _end), (film_start, _stop, _lines)
               in zip(seen[0][1], film))


def test_studio_pairs_pgs_with_srt_like_the_service_and_releases_its_pins(tmp_path, qt_app) -> None:
    """Synchro Studio, cible PGS (MKV) et référence SRT : mode sous-titres, mêmes couples que
    ``sync.subtitle_compare`` sous la synchro affichée, vignettes disponibles, piste rendue au magasin à la
    fermeture."""
    import json
    import time

    from core.subtitles.store import shared_store
    from core.workflows.remux_models import TrackEntry
    from core.workflows.sync_calibration import SyncCalibration
    from ui.panels.remux_panel.widgets.sync_studio_dialog import SyncStudioDialog

    def wait(predicate, timeout_s: float = 30.0) -> None:
        end = time.monotonic() + timeout_s
        while not predicate() and time.monotonic() < end:
            qt_app.processEvents()
            time.sleep(0.005)
        assert predicate()

    film = _film(50, seed=14)
    target = _mkv(tmp_path / "tgt.mkv", film)
    reference = _srt(tmp_path / "ref.srt", film, shift_s=0.5)
    pgs = TrackEntry(1, "subtitle", "PGS", "", "fra", "", file_id="tgt", orig_codec="hdmv_pgs_subtitle")
    srt = TrackEntry(0, "subtitle", "SRT", "", "fra", "", file_id="ref", orig_codec="subrip")
    calibration = SyncCalibration.linear(500)
    dialog = SyncStudioDialog(pgs, target, 1, srt, reference, 0, calibration=calibration)
    try:
        assert dialog.cues is not None
        wait(lambda: dialog._paired and dialog.cues.pairs_panel.rematch_btn.isEnabled() and bool(dialog.cues.pairs))
        images = dialog.cues.view.cues("target")
        assert len(images) == len(film) and all(cue.image for cue in images)
        assert dialog._images.thumbnail(images[0].image, 30) is not None
        service = _service("sync.subtitle_compare", {"ref": str(reference), "target": str(target),
                                                     "stream_target": "0:1",
                                                     "calibration": {"value": calibration.to_dict()}})
        studio_pairs = {(tuple(rank for _key, rank in pair.reference_ids), tuple(rank for _key, rank in pair.target_ids))
                        for pair in dialog.cues.pairs}
        service_pairs = {(tuple(pair.reference), tuple(pair.target)) for pair in service.pairs}
        assert studio_pairs == service_pairs and len(service_pairs) >= 0.9 * len(film)
        assert json.dumps(service.method) == '"layout"'
        pinned = [key for key, (_size, pins) in shared_store().cached().items() if pins]
        assert pinned
    finally:
        dialog.close()
        wait(lambda: dialog._shutdown.done.is_set())
    assert not any(pins for key, (_size, pins) in shared_store().cached().items() if key in pinned)


def test_studio_reads_two_image_roles_together(tmp_path, qt_app, monkeypatch) -> None:
    """Référence et cible PGS : lues ensemble (une passe de disque au lieu de deux), chacune une seule fois, puis
    épinglées par le studio et rendues à la fermeture."""
    import time

    from core.subtitles import sources
    from core.subtitles.store import shared_store
    from core.workflows.remux_models import TrackEntry
    from core.workflows.sync_calibration import SyncCalibration
    from ui.panels.remux_panel.widgets.sync_studio_dialog import SyncStudioDialog

    pairs, reads = [], []
    load_pair, read = sources.load_bitmap_pair, sources._read
    monkeypatch.setattr(sources, "load_bitmap_pair", lambda *args, **kwargs: pairs.append(args) or load_pair(*args,
                                                                                                           **kwargs))
    monkeypatch.setattr(sources, "_read", lambda path, *args, **kwargs: reads.append(path) or read(path, *args,
                                                                                                    **kwargs))

    def wait(predicate, timeout_s: float = 30.0) -> None:
        end = time.monotonic() + timeout_s
        while not predicate() and time.monotonic() < end:
            qt_app.processEvents()
            time.sleep(0.005)
        assert predicate()

    film = _film(40, seed=21)
    target = _mkv(tmp_path / "tgt.mkv", film)
    reference = _sup(tmp_path / "ref.sup", film, shift_s=0.5, x=260)
    pgs = TrackEntry(1, "subtitle", "PGS", "", "fra", "", file_id="tgt", orig_codec="hdmv_pgs_subtitle")
    ref = TrackEntry(0, "subtitle", "PGS", "", "fra", "", file_id="ref", orig_codec="hdmv_pgs_subtitle")
    dialog = SyncStudioDialog(pgs, target, 1, ref, reference, 0, calibration=SyncCalibration.linear(500))
    try:
        wait(lambda: bool(dialog.cues.view.cues("target")) and bool(dialog.cues.view.cues("reference")))
        wait(lambda: dialog._paired and dialog.cues.pairs_panel.rematch_btn.isEnabled())
        assert (Path(pairs[0][0][0]), Path(pairs[0][1][0])) == (reference, target)  # préchargement, avant les rôles
        assert sorted(Path(path).name for path in reads) == ["ref.sup", "tgt.mkv"]  # aucune relecture
        pinned = [key for key, (_size, pins) in shared_store().cached().items() if pins]
        assert len(pinned) == 2
    finally:
        dialog.close()
        wait(lambda: dialog._shutdown.done.is_set())
    assert not any(pins for key, (_size, pins) in shared_store().cached().items() if key in pinned)


@pytest.mark.parametrize("scenario", ["refused", "unreadable", "closed", "ocr_cancelled"])
def test_studio_image_roles_after_a_failed_or_cancelled_reading(tmp_path, qt_app, monkeypatch, scenario) -> None:
    """Préchargement refusé ou illisible : chaque rôle lu seul (et son erreur dite) ; studio fermé pendant le
    préchargement : aucune lecture ensuite ; OCR annulé : épingles rendues tout de suite. Aucune épingle restante."""
    import threading
    import time

    from core.subtitles import sources
    from core.subtitles.store import shared_store
    from core.workflows.remux_models import TrackEntry
    from core.workflows.subtitle_sync_scan import SubtitleSyncError, SubtitleSyncScanner
    from ui.panels.remux_panel.widgets.sync_studio_dialog import SyncStudioDialog

    def pinned() -> set:
        return {key for key, (_size, pins) in shared_store().cached().items() if pins}

    def wait(predicate, timeout_s: float = 30.0) -> None:
        end = time.monotonic() + timeout_s
        while not predicate() and time.monotonic() < end:
            qt_app.processEvents()
            time.sleep(0.005)
        assert predicate()

    before = pinned()
    film = _film(20, seed=23)
    reference = _sup(tmp_path / "ref.sup", film, x=260)
    target = tmp_path / "tgt.sup"
    if scenario == "unreadable":
        target.write_bytes(b"PG" + bytes(range(256)) * 4)
    else:
        _sup(target, film)
    started = threading.Event()
    role_reads: list[Path] = []
    extract = SubtitleSyncScanner.extract_cues
    monkeypatch.setattr(SubtitleSyncScanner, "extract_cues",
                        lambda self, path, *args, **kwargs: role_reads.append(Path(path)) or extract(self, path, *args,
                                                                                                    **kwargs))
    if scenario == "refused":
        def refuse(*_args, **_kwargs):
            raise SubtitleSyncError("Mémoire des sous-titres insuffisante pour les deux pistes.")
        monkeypatch.setattr(sources, "load_bitmap_pair", refuse)
    elif scenario == "closed":
        def blocked(*_args, cancel_event=None, **_kwargs):
            started.set()
            cancel_event.wait(30.0)
            raise SubtitleSyncError(sources.CANCELLED_MESSAGE)
        monkeypatch.setattr(sources, "load_bitmap_pair", blocked)
    elif scenario == "ocr_cancelled":
        def cancelled(*_args, **_kwargs):
            raise SubtitleSyncError(sources.CANCELLED_MESSAGE)
        monkeypatch.setattr(SubtitleSyncScanner, "with_ocr", cancelled)
    statuses: list[dict] = []
    tgt = TrackEntry(0, "subtitle", "PGS", "", "fra", "", file_id="tgt", orig_codec="hdmv_pgs_subtitle")
    ref = TrackEntry(0, "subtitle", "PGS", "", "fra", "", file_id="ref", orig_codec="hdmv_pgs_subtitle")
    dialog = SyncStudioDialog(tgt, target, 0, ref, reference, 0)
    dialog._cue_role_status.connect(statuses.append)
    try:
        if scenario == "closed":
            wait(started.is_set)
        else:
            wait(lambda: bool(statuses))
            ((_ref_text, ref_cues, *_), (tgt_text, tgt_cues, *_)) = (statuses[0]["ref"], statuses[0]["tgt"])
            assert sorted(path.name for path in role_reads) == ["ref.sup", "tgt.sup"]  # chaque rôle lu seul
            if scenario == "refused":
                assert ref_cues and tgt_cues and len(pinned() - before) == 2
            elif scenario == "unreadable":
                assert ref_cues and not tgt_cues and tgt_text and len(pinned() - before) == 1
            else:
                assert not ref_cues and not tgt_cues and not pinned() - before  # épingles rendues sans attendre
    finally:
        dialog.close()
        wait(lambda: dialog._shutdown.done.is_set())
    if scenario == "closed":
        assert role_reads == [] and statuses == []
    assert not pinned() - before


def test_images_of_a_real_sup_are_exported_by_the_cli(tmp_path, capsys) -> None:
    film = _film(6, seed=15)
    path = _sup(tmp_path / "vf.sup", film)
    printed = _cli(["subtitle-cues", "-i", str(path), "--images", str(tmp_path / "png")], capsys)
    assert [item["id"] for item in printed["images"]] == list(range(len(film)))
    for item in printed["images"]:
        data = Path(item["file"]).read_bytes()
        assert data[:8] == b"\x89PNG\r\n\x1a\n" and data[25] == 6  # RGBA
        assert (item["x"], item["y"]) == (200, 880)


def test_export_images_of_a_text_track_is_a_validation_error(tmp_path) -> None:
    from core.service.errors import ApiError, ErrorCode

    film = _film(5, seed=16)
    srt = _srt(tmp_path / "vf.srt", film)
    media = tmp_path / "film.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=64x64:r=5:d=1", "-i", str(srt), "-map",
                    "0:v", "-map", "1:s", "-c:v", "ffv1", "-c:s", "srt", str(media)], check=True, timeout=120)
    for request in ({"input": str(srt)}, {"input": str(media)}, {"input": str(media), "stream": "0:1"}):
        with pytest.raises(ApiError) as caught:
            _service("subtitle.export_images", {**request, "output_dir": str(tmp_path / "png")})
        assert caught.value.code is ErrorCode.VALIDATION, (request, caught.value)


def test_sync_scan_auto_without_audio_nor_eligible_subtitle_is_a_validation_error(tmp_path) -> None:
    from core.service.errors import ApiError, ErrorCode

    film = _film(5, seed=17)
    reference = _mkv(tmp_path / "ref.mkv", film)
    video_only = tmp_path / "video.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=64x64:r=5:d=1", "-c:v", "ffv1",
                    str(video_only)], check=True, timeout=120)
    with pytest.raises(ApiError) as caught:
        _service("sync.scan", {"ref": str(reference), "target": str(video_only)},
                 ports={"video_fps": lambda _path: None})
    assert caught.value.code is ErrorCode.VALIDATION and "video.mkv" in str(caught.value)


def _perfect_engine(path: Path, film):
    """Moteur simulé qui « lit » chaque ligne rendue d'une piste réelle (empreinte de la ligne → texte vrai)."""
    import hashlib

    from core.ocr.engine import OcrLine, SimulatedOcrEngine
    from core.subtitles import pgs
    from core.subtitles.ocr import state_lines
    from core.subtitles.sources import read_bitmap_track

    engine = SimulatedOcrEngine()
    truth: dict[str, str] = {}
    states = [state for state in read_bitmap_track(path).track.states if state.key]
    for state, (_start, _stop, lines) in zip(states, film):
        with pgs.rendered(state) as image:
            for line, text in zip(state_lines(image.rgba, engine), lines):
                truth[hashlib.sha1(line.tobytes()).hexdigest()] = text
    engine.read = lambda line: OcrLine(truth.get(hashlib.sha1(line.tobytes()).hexdigest(), ""), 0.95)
    return engine


def test_ocr_text_of_a_pgs_track_is_matched_against_an_srt(tmp_path) -> None:
    from core.ocr.engine import OcrSession
    from core.subtitles import ocr as ocr_mod

    ocr_mod.clear_cache()
    film = _film(60, seed=18)
    target = _mkv(tmp_path / "tgt.mkv", film)
    reference = _srt(tmp_path / "ref.srt", film, shift_s=0.7)
    engine = _perfect_engine(target, film)
    with OcrSession(lambda: engine) as session:
        measurement = SubtitleSyncScanner(ocr=session).measure(reference, None, target, None)
    assert measurement.method == "ocr" and engine.closed
    assert [segment.shift_ms for segment in measurement.calibration.segments] == [700.0]
    assert len(measurement.pairs) >= 0.95 * len(film) and {pair.kind for pair in measurement.pairs} <= {"text", "group"}
    with OcrSession() as missing:  # aucune extension : appariement par la mise en page, signalé
        fallback = SubtitleSyncScanner(ocr=missing).measure(reference, None, target, None)
    assert fallback.method == "layout"
    assert any("OCR inactif (OCR non installé)" in warning for warning in fallback.warnings)


def _call_with_events(operation: str, request: dict, *, ports: dict | None = None, ocr_enabled: bool = True):
    from types import SimpleNamespace

    from core.service import ExecutionContext, ListSink
    from core.service.catalog import CATALOG
    from core.service.operations import call

    sink = ListSink()
    config = SimpleNamespace(tool_ffprobe="ffprobe", tool_ffmpeg="ffmpeg", tool_mediainfo="mediainfo",
                             sync_cadence_auto_apply=True, sync_cadence_audio_method="auto", ocr_enabled=ocr_enabled)
    return call(CATALOG, operation, request, ExecutionContext.create(config, sink, ports=ports or {})), sink


def test_ocr_option_of_the_public_operations(tmp_path) -> None:
    """``ocr`` des opérations : moteur du port ``ocr_engine`` → méthode ``ocr`` et textes reconnus ; ``off``, aucune
    extension ou réglage désactivé → empreintes / mise en page, motif signalé."""
    from core.subtitles import ocr as ocr_mod

    ocr_mod.clear_cache()
    film = _film(50, seed=19)
    target = _mkv(tmp_path / "tgt.mkv", film)
    reference = _srt(tmp_path / "ref.srt", film, shift_s=-0.4)
    engine = _perfect_engine(target, film)
    request = {"ref": str(reference), "target": str(target)}
    read, _sink = _call_with_events("sync.subtitle_compare", request, ports={"ocr_engine": lambda: engine})
    assert read.method == "ocr" and [s["shift_ms"] for s in read.calibration["segments"]] == [-400.0]
    assert engine.closed  # moteur libéré en fin d'opération
    off, _sink = _call_with_events("sync.subtitle_compare", {**request, "ocr": "off"},
                                   ports={"ocr_engine": lambda: engine})
    assert off.method == "layout"
    absent, sink = _call_with_events("sync.subtitle_compare", request)
    assert absent.method == "layout"
    assert any("OCR inactif (OCR non installé)" in str(event) for event in sink.events), sink.events
    disabled, sink = _call_with_events("sync.subtitle_compare", request, ocr_enabled=False,
                                       ports={"ocr_engine": lambda: engine})
    assert disabled.method == "layout" and any("OCR désactivé" in str(event) for event in sink.events)
    cues, _sink = _call_with_events("subtitle.cues", {"input": str(target), "stream": "0:1", "ocr": "auto"},
                                    ports={"ocr_engine": lambda: _perfect_engine(target, film)})
    assert [cue.text for cue in cues.cues] == ["\n".join(lines) for _start, _stop, lines in film]
    plain, _sink = _call_with_events("subtitle.cues", {"input": str(target), "stream": "0:1"})
    assert all(cue.text is None for cue in plain.cues)  # défaut : off
    scanned, _sink = _call_with_events("sync.scan", {**request, "type": "subtitle"},
                                       ports={"ocr_engine": lambda: _perfect_engine(target, film),
                                              "video_fps": lambda _path: None})
    assert scanned.subtitle_match is not None and scanned.subtitle_match.method == "ocr"


def test_cli_ocr_flags_reach_the_requests() -> None:
    from cli.parser import build_parser
    from cli.subtitles import build_compare_request, build_cues_request, build_export_request

    parser = build_parser()
    assert build_cues_request(parser.parse_args(["subtitle-cues", "-i", "a.sup", "--ocr"]))["ocr"] == "auto"
    assert "ocr" not in build_cues_request(parser.parse_args(["subtitle-cues", "-i", "a.sup"]))
    assert "ocr" not in build_export_request(parser.parse_args(["subtitle-cues", "-i", "a.sup", "--ocr", "--images",
                                                                "out"]))
    compare = parser.parse_args(["sync-subtitle-compare", "--ref", "a.srt", "--target", "b.sup", "--no-ocr"])
    assert build_compare_request(compare)["ocr"] == "off"
    assert parser.parse_args(["sync-scan", "--ref", "a.mkv", "--target", "b.sup", "--no-ocr"]).no_ocr


def test_studio_shows_the_ocr_text_of_a_pgs_target_and_releases_the_engine(tmp_path, qt_app, monkeypatch) -> None:
    import time

    from core.i18n import translate_text
    from core.ocr import engine as engine_mod
    from core.subtitles import ocr as ocr_mod
    from core.workflows.remux_models import TrackEntry
    from core.workflows.sync_calibration import SyncCalibration
    from ui.panels.remux_panel.widgets.sync_studio_dialog import SyncStudioDialog

    ocr_mod.clear_cache()
    film = _film(40, seed=20)
    target = _mkv(tmp_path / "tgt.mkv", film)
    reference = _srt(tmp_path / "ref.srt", film)
    engine = _perfect_engine(target, film)
    monkeypatch.setattr(engine_mod, "installed_engine_factory", lambda: (lambda: engine))
    pgs = TrackEntry(1, "subtitle", "PGS", "", "fra", "", file_id="tgt", orig_codec="hdmv_pgs_subtitle")
    srt = TrackEntry(0, "subtitle", "SRT", "", "fra", "", file_id="ref", orig_codec="subrip")
    dialog = SyncStudioDialog(pgs, target, 1, srt, reference, 0, calibration=SyncCalibration.linear(0))

    def wait(predicate) -> None:
        end = time.monotonic() + 30
        while not predicate() and time.monotonic() < end:
            qt_app.processEvents()
            time.sleep(0.005)
        assert predicate()

    try:
        wait(lambda: dialog._paired and dialog.cues.pairs_panel.rematch_btn.isEnabled() and bool(dialog.cues.pairs))
        cues = dialog.cues.view.cues("target")
        assert [cue.text for cue in cues] == ["\n".join(lines) for _start, _stop, lines in film]
        assert all(cue.image for cue in cues) and len(dialog.cues.pairs) >= 0.95 * len(film)
        dialog.cues.pairs_panel.select_pair(dialog.cues.pairs[0])
        dialog.cues._show_row(dialog.cues.pairs_panel.current_row())
        shown = dialog.cues.text_panel.labels["target"][1].text()
        assert translate_text("(OCR)") in shown and film[0][2][0].split()[0] in shown
    finally:
        dialog.close()
        wait(lambda: dialog._shutdown.done.is_set())
    assert engine.closed
