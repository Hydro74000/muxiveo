"""HDR10+ Advanced : identification dans les paquets, libellés, panneaux, profils et inspection HDR."""
from __future__ import annotations

import dataclasses
import json
import shutil
import subprocess
import threading
import time
import zlib
from pathlib import Path

import pytest

from core.config import AppConfig
from core.h26x_sei import build_sei_rbsp
from core.hdr_inspection.audit import audit
from core.hdr_inspection.snapshot import build_snapshot
from core.inspector import FileInfo, FileInspector, HDRType, InspectionCancelled, VideoTrack
from core.jobs.inspection import encode_template_from_info
from core.jobs.output_template import _render_generic_track_value
from core.jobs.serializers import serialize_file_info
from core.matroska.content_encoding import UnsupportedContentEncoding
from core.matroska.ebml import element
from core.matroska.ids import CONTENT_COMPRESSION_ID, CONTENT_ENCODING_ID, CONTENT_ENCODINGS_ID
from core.matroska.mux_plan import MatroskaMuxPacket, MatroskaMuxPlan, MatroskaMuxTrack
from core.matroska.reader import MatroskaReader
from core.matroska.writer import MatroskaWriter
from core.profiles import keywords
from core.profiles.decision import _condition_result
from core.profiles.selectors import _video_characteristic_flags
from core.stream_sei_probe import StreamSei, _SeiProbe, has_hdr10plus_advanced, probe_matroska_sei
from core.subprocess_utils import ProbeCancelledError
from core.workflows import merge_dovi as merge
from core.workflows.remux_models import TrackEntry, video_display_info
from ui.panels.encode_panel.panel import EncodePanel

HDR10PLUS = b"\xb5\x00\x3c\x00\x01\x04\x01\x00\x00\x01"
ADVANCED = b"\xb5\x00\x3c\x00\x10\x04" + bytes(range(20))
CAPTION = b"\xb5\x00\x31GA94\x03\x41\x00\xfc\x94\x20\xff"


def _video(hdr: HDRType, **kwargs) -> VideoTrack:
    return VideoTrack(0, "hevc", "", 3840, 2160, "24000/1001", 10, "yuv420p10le", "bt2020", "smpte2084", "bt2020nc",
                      hdr_type=hdr, **kwargs)


def _advanced(hdr: HDRType, **kwargs) -> VideoTrack:
    return _video(hdr, hdr10plus_advanced=True, **kwargs)


def _info(track: VideoTrack) -> FileInfo:
    return FileInfo(path=Path("film.mkv"), format="matroska", duration_s=10.0, size_bytes=1, bit_rate=None,
                    video_tracks=[track], hdr_type=track.hdr_type)


def _sei(*payloads: bytes) -> bytes:
    return b"\x4e\x01" + build_sei_rbsp([(4, payload) for payload in payloads])


# ── Paquets ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize(("payloads", "expected"), [
    ((HDR10PLUS,), False), ((ADVANCED,), True), ((HDR10PLUS, ADVANCED), True)])
def test_advanced_is_told_apart_from_hdr10plus(payloads, expected):
    probe = _SeiProbe("hevc")
    packet = b"\x00\x00\x01" + _sei(*payloads) + b"\x00\x00\x01\x26\x01\x80"
    assert probe.packet(packet) == packet
    assert probe.advanced is expected


def test_marker_outside_a_t35_message_is_ignored():
    probe = _SeiProbe("hevc")
    probe.nal(b"\x26\x01" + ADVANCED)  # image
    probe.nal(b"\x4e\x01" + build_sei_rbsp([(5, bytes(16) + ADVANCED)]))  # message utilisateur, pas T.35
    probe.nal(_sei(HDR10PLUS + ADVANCED))  # à l'intérieur d'un autre message
    assert not probe.advanced


def _obu(kind: int, payload: bytes, *, declared: int | None = None) -> bytes:
    return bytes([kind << 3 | 2, len(payload) if declared is None else declared]) + payload


@pytest.mark.parametrize(("packet", "expected"), [
    (_obu(2, b"") + _obu(5, b"\x04" + ADVANCED), True),
    (_obu(2, b"") + bytes([5 << 3]) + b"\x04" + ADVANCED, True),  # dernier OBU sans taille
    (bytes([5 << 3 | 6, 0x20, len(ADVANCED) + 1]) + b"\x04" + ADVANCED, True),  # en-tête étendu
    (_obu(5, b"\x84\x00" + ADVANCED), True),  # type codé sur deux octets
    (_obu(5, b"\x04" + HDR10PLUS), False),
    (_obu(15, b"\x04" + ADVANCED), False),  # bourrage
    (_obu(5, b"\x04" + ADVANCED, declared=100), False),  # tronqué
])
def test_av1_metadata_obu(packet, expected):
    probe = _SeiProbe("V_AV1")
    assert probe.packet(packet) == packet
    assert probe.advanced is expected


def test_unreadable_packet_keeps_earlier_findings_and_goes_on():
    probe = _SeiProbe("hevc")
    probe.packet(b"\x00\x00\x01" + _sei(CAPTION))
    probe.packet(b"\x00\x00\x01\x4e\x01\x04\xff\xff\x00" + CAPTION)  # sous-titre tronqué
    assert probe.captions and not probe.advanced
    probe.packet(b"\x00\x00\x01" + _sei(ADVANCED))
    assert probe.captions and probe.advanced


def test_captions_after_an_unreadable_packet_are_not_announced():
    probe = _SeiProbe("hevc")
    probe.packet(b"\x00\x00\x01\x4e\x01\x04\xff\xff\x00" + CAPTION)
    probe.packet(b"\x00\x00\x01" + _sei(CAPTION) + b"\x00\x00\x01" + _sei(ADVANCED))
    assert not probe.captions, "leur retrait, proposé d'office, échouerait sur le premier paquet"
    assert probe.advanced and probe.settled


@pytest.fixture
def advanced_source(tmp_path) -> Path:
    """MKV HEVC PQ : HDR10+ et HDR10+ Advanced à chaque image."""
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg requis")
    plain = tmp_path / "plain.mkv"
    subprocess.run([
        "ffmpeg", "-v", "quiet", "-f", "lavfi", "-i", "color=s=64x64:r=24:d=0.5", "-c:v", "libx265",
        "-pix_fmt", "yuv420p10le", "-color_primaries", "bt2020", "-color_trc", "smpte2084", "-colorspace", "bt2020nc",
        "-x265-params", "log-level=none:pools=1", str(plain)], check=True, capture_output=True, timeout=30)
    reader = MatroskaReader(plain)
    video = reader.tracks()[0]
    prefix = b"".join(len(part).to_bytes(4, "big") + part for part in (_sei(HDR10PLUS), _sei(ADVANCED)))
    output = tmp_path / "advanced.mkv"
    MatroskaWriter().write(MatroskaMuxPlan(
        output, (MatroskaMuxTrack(plain, video, 1, video.uid, patch_language=False, patch_name=False,
                                  patch_flags=False),),
        tuple(MatroskaMuxPacket(1, dataclasses.replace(block, payload=prefix + block.payload), index)
              for index, block in enumerate(reader.blocks())), timestamp_scale_ns=reader.timestamp_scale_ns()))
    return output


def test_inspector_reports_advanced_for_matroska_mp4_and_truncated_file(advanced_source, tmp_path):
    assert probe_matroska_sei(advanced_source).hdr10plus_advanced == {0}
    mp4 = tmp_path / "advanced.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-i", str(advanced_source), "-c", "copy", str(mp4)], check=True, timeout=20)
    truncated = tmp_path / "truncated.mkv"
    truncated.write_bytes(advanced_source.read_bytes()[:-200])
    with pytest.raises(ValueError):  # en-tête du Segment hors limites
        probe_matroska_sei(truncated)
    for path in (advanced_source, mp4, truncated):
        info = FileInspector().inspect(path)
        assert info.primary_video.hdr10plus_advanced and info.hdr_label == "HDR10+ Adv"
        assert has_hdr10plus_advanced(path)
    assert not has_hdr10plus_advanced(tmp_path / "plain.mkv")
    assert not has_hdr10plus_advanced(tmp_path / "absent.mkv")


@pytest.fixture
def two_videos(advanced_source, tmp_path) -> Path:
    """Première piste sans Advanced, seconde avec, démarrée 6 s plus tard."""
    plain, output = MatroskaReader(tmp_path / "plain.mkv"), tmp_path / "two.mkv"
    advanced = MatroskaReader(advanced_source)
    long = [dataclasses.replace(block, timestamp_ms=index * 40, timestamp_ns=index * 40_000_000)
            for index, block in enumerate(list(plain.blocks()) * 20)]
    late = [dataclasses.replace(block, timestamp_ms=block.timestamp_ms + 6000,
                                timestamp_ns=block.timestamp_ns + 6_000_000_000, track_number=2)
            for block in advanced.blocks()]
    packets = sorted([(block, 1) for block in long] + [(block, 2) for block in late], key=lambda item: item[0].timestamp_ms)
    MatroskaWriter().write(MatroskaMuxPlan(
        output, (MatroskaMuxTrack(plain.path, plain.tracks()[0], 1, 1, patch_language=False, patch_name=False,
                                  patch_flags=False),
                 MatroskaMuxTrack(advanced.path, advanced.tracks()[0], 2, 2, patch_language=False, patch_name=False,
                                  patch_flags=False)),
        tuple(MatroskaMuxPacket(number, block, index) for index, (block, number) in enumerate(packets)),
        timestamp_scale_ns=plain.timestamp_scale_ns()))
    return output


def test_each_video_track_has_its_own_quota_with_ffprobe(two_videos, tmp_path, monkeypatch):
    ts = tmp_path / "two.ts"
    subprocess.run(["ffmpeg", "-v", "error", "-i", str(two_videos), "-map", "0", "-c", "copy", str(ts)],
                   check=True, timeout=20)
    first, second = FileInspector().inspect(ts).video_tracks
    assert not first.hdr10plus_advanced and second.hdr10plus_advanced
    probe = FileInspector._probe

    def first_times_out(self, cmd, **kwargs):
        if "-show_packets" in cmd and cmd[cmd.index("-select_streams") + 1] == "0":
            raise subprocess.TimeoutExpired(cmd, 1)
        return probe(self, cmd, **kwargs)
    monkeypatch.setattr(FileInspector, "_probe", first_times_out)
    assert FileInspector().inspect(ts).video_tracks[1].hdr10plus_advanced, "piste suivante toujours lue"


def test_each_video_track_has_its_own_quota_and_result(two_videos):
    assert probe_matroska_sei(two_videos).hdr10plus_advanced == {1}
    assert not has_hdr10plus_advanced(two_videos), "Merge DoVi lit la première piste seulement"
    first, second = FileInspector().inspect(two_videos).video_tracks
    assert not first.hdr10plus_advanced and second.hdr10plus_advanced


def test_compressed_blocks_are_decoded(advanced_source, tmp_path):
    reader, output = MatroskaReader(advanced_source), tmp_path / "zlib.mkv"
    track = reader.tracks()[0]
    zlib_step = element(CONTENT_ENCODING_ID, element(CONTENT_COMPRESSION_ID, b""))
    track = dataclasses.replace(track, raw_entry=track.raw_entry + element(CONTENT_ENCODINGS_ID, zlib_step))
    MatroskaWriter().write(MatroskaMuxPlan(
        output, (MatroskaMuxTrack(advanced_source, track, 1, track.uid, patch_language=False, patch_name=False,
                                  patch_flags=False),),
        tuple(MatroskaMuxPacket(1, dataclasses.replace(block, payload=zlib.compress(block.payload)), index)
              for index, block in enumerate(reader.blocks())), timestamp_scale_ns=reader.timestamp_scale_ns()))
    found = probe_matroska_sei(output)
    assert found.hdr10plus_advanced == {0} and not found.interrupted
    assert has_hdr10plus_advanced(output) and FileInspector().inspect(output).primary_video.hdr10plus_advanced


def test_captions_of_an_unsupported_compression_are_not_announced(advanced_source, monkeypatch):
    def refused(_path, **_kwargs):
        raise UnsupportedContentEncoding("compression bzlib non prise en charge")
    monkeypatch.setattr("core.stream_sei_probe.probe_matroska_sei", refused)
    monkeypatch.setattr("core.stream_sei_probe.probe_packets_sei",
                        lambda _payload: StreamSei(frozenset({0}), frozenset({0})))
    video = FileInspector().inspect(advanced_source).primary_video
    assert video.hdr10plus_advanced and not video.has_closed_captions


def test_unreadable_block_keeps_native_findings(advanced_source, monkeypatch):
    blocks = MatroskaReader.blocks

    def broken(self, **kwargs):
        block = next(iter(blocks(self, **kwargs)))
        yield dataclasses.replace(block, payload=len(_sei(CAPTION)).to_bytes(4, "big") + _sei(CAPTION))
        raise ValueError("bloc illisible")
    monkeypatch.setattr(MatroskaReader, "blocks", broken)
    found = probe_matroska_sei(advanced_source)
    assert found.captions == {0} and not found.hdr10plus_advanced and found.interrupted == "bloc illisible"
    video = FileInspector().inspect(advanced_source).primary_video
    assert video.has_closed_captions, "relevé natif gardé"
    assert video.hdr10plus_advanced, "complété par FFprobe"


def test_cancellation_between_clusters_without_video(advanced_source, monkeypatch):
    cancelled = threading.Event()

    def clusters(_self, *, on_cluster, **_kwargs):
        cancelled.set()
        on_cluster()
        pytest.fail("parcours poursuivi après l'annulation")
        yield
    monkeypatch.setattr(MatroskaReader, "blocks", clusters)
    with pytest.raises(ProbeCancelledError):
        probe_matroska_sei(advanced_source, cancel_cb=cancelled.is_set)
    cancelled.clear()
    with pytest.raises(InspectionCancelled):
        FileInspector(cancel_event=cancelled).inspect(advanced_source)


def test_cancellation_is_not_swallowed(advanced_source, tmp_path):
    with pytest.raises(ProbeCancelledError):
        has_hdr10plus_advanced(advanced_source, cancel_cb=lambda: True)

    def cancelled(_command, **_kwargs):
        raise ProbeCancelledError("annulé")
    with pytest.raises(ProbeCancelledError):
        has_hdr10plus_advanced(tmp_path / "film.mp4", run=cancelled)


# ── Libellés ────────────────────────────────────────────────────────────

@pytest.mark.parametrize(("hdr", "dovi", "expected"), [
    (HDRType.HDR10PLUS, {}, "HDR10+ Adv"),
    (HDRType.HDR10, {}, "HDR10+ Adv"),
    (HDRType.DOLBY_VISION_HDR10PLUS, {"dovi_profile": 8, "dovi_compat_id": 1}, "Dolby Vision P8.1 + HDR10+ Adv"),
    (HDRType.DOLBY_VISION, {"dovi_profile": 7}, "Dolby Vision P7 + HDR10+ Adv")])
def test_advanced_replaces_hdr10plus_in_labels(hdr, dovi, expected):
    track = _advanced(hdr, **dovi)
    assert track.hdr_label == expected and expected in video_display_info(track)


def test_json_keeps_published_type_and_adds_label():
    info = _info(_advanced(HDRType.DOLBY_VISION_HDR10PLUS))
    payload = serialize_file_info(info)
    for item in (payload, payload["tracks"][0]):
        assert item["hdr_type"] == "Dolby Vision + HDR10+" and item["hdr_label"] == "Dolby Vision + HDR10+ Adv"
    assert payload["tracks"][0]["hdr10plus_advanced"] is True


def test_advanced_alone_is_not_offered_as_hdr10plus():
    """Les outils ne lisent que le HDR10+ classique : ni extraction, ni copie, ni analyse."""
    info = _info(_advanced(HDRType.HDR10))
    assert "hdr10plus" not in encode_template_from_info(info)["video"]["default"]
    snapshot = build_snapshot(info)
    assert snapshot.formats[0] == "HDR10+ Adv" and not snapshot.hdr10plus


def _badges(state: dict, track: VideoTrack) -> list[str]:
    panel = EncodePanel.__new__(EncodePanel)
    state = {"codec": "copy", "copy_dv": True, "copy_hdr10plus": True, **state}
    return panel._sorted_video_hdr_badges(panel._video_hdr_badges_from_state(state, source_video=track))


def test_encode_panel_badges(qt_app):
    both = HDRType.DOLBY_VISION_HDR10PLUS
    dovi = {"dovi_profile": 8, "dovi_compat_id": 1}
    assert set(_badges({}, _advanced(both, **dovi))) == {"DV", "10+Adv"}
    assert set(_badges({}, _video(both, **dovi))) == {"DV", "10+"}
    assert set(_badges({}, _advanced(HDRType.HDR10))) == {"10+Adv"}
    # Normalisation P8.1 et génération : l'image recopiée garde le bloc Advanced.
    assert set(_badges({"dovi_profile": "2"}, _advanced(both, **dovi))) == {"DV", "10+Adv"}
    assert set(_badges({"dovi_profile": "2", "generate_hdr10plus": True}, _advanced(both, **dovi))) == {"DV", "10+Adv"}
    assert set(_badges({"dovi_profile": "2"}, _video(HDRType.DOLBY_VISION, dovi_profile=7))) == {"DV", "HDR"}
    # Réencodage : seul le HDR10+ classique est repris.
    assert set(_badges({"codec": "libx265"}, _advanced(both, **dovi))) == {"HDR", "DV", "10+"}


# ── Profils et noms ─────────────────────────────────────────────────────

def _entry(track: VideoTrack) -> TrackEntry:
    return TrackEntry(0, "video", "HEVC", video_display_info(track), "", "", file_id="src0")


def test_profile_flags_add_advanced_to_hdr10plus():
    entry = _entry(_advanced(HDRType.DOLBY_VISION_HDR10PLUS))
    plain = _entry(_video(HDRType.DOLBY_VISION_HDR10PLUS))
    flags = keywords.video_characteristic_flags(entry)
    assert flags == _video_characteristic_flags(entry)
    hdr10plus = keywords.video_characteristic_flags(plain)
    assert flags == hdr10plus | keywords.VIDEO_FLAG_HDR10PLUS_ADVANCED
    assert not hdr10plus & keywords.VIDEO_FLAG_HDR10PLUS_ADVANCED
    assert keywords.parse_video_flags(keywords.build_video_flags_hex(hdr10plus_advanced=True)) & flags \
        == keywords.VIDEO_FLAG_HDR | keywords.VIDEO_FLAG_HDR10PLUS | keywords.VIDEO_FLAG_HDR10PLUS_ADVANCED


@pytest.mark.parametrize("field", ["hdr", "video_hdr", "video-hdr"])
@pytest.mark.parametrize(("op", "value", "matched"), [
    ("is", "HDR10+", True), ("is", "HDR10+ Adv", True), ("matches", r"^HDR10\+$", True), ("is", "HDR10", False),
    ("not_is", "HDR10+", False), ("not_is", "HDR10", True)])
def test_existing_hdr_rules_still_apply(field, op, value, matched):
    condition = {"field": field, "op": op, "value": value, "required": True}
    result = _condition_result(condition, _entry(_advanced(HDRType.HDR10PLUS)), temporary_tags=set(),
                               source_index_by_file_id=None, variables=None)
    assert result.matched is matched


def test_existing_hdr_alias_still_applies_unless_advanced_has_its_own():
    aliases = {"HDR10+": "HDR10P"}
    assert keywords.render_alias("hdr", "HDR10+ Adv", {"aliases": {"hdr": aliases}}) == "HDR10P"
    assert keywords.render_alias("hdr", "HDR10+ Adv", {"aliases": {"hdr": {**aliases, "HDR10+ Adv": "ADV"}}}) == "ADV"
    assert keywords.render_alias("hdr", "HDR10+ Adv", {}) == "HDR10+ Adv"
    scopes = {"hdr": aliases, "*": {"HDR10+ Adv": "ADV"}}
    assert keywords.render_alias("hdr", "HDR10+ Adv", {"aliases": scopes}) == "HDR10P", "portée ciblée d'abord"
    for keyword in ("video_hdr", "video-hdr"):
        assert keywords.render_alias(keyword, "HDR10+ Adv", {"aliases": {keyword: aliases}}) == "HDR10P"


def test_output_template_keywords():
    tracks = [_entry(_advanced(HDRType.HDR10PLUS))]
    assert _render_generic_track_value(tracks, "hdr10plus-advanced", "best", {}) == "HDR10P.Adv"
    assert _render_generic_track_value(tracks, "hdr10plus", "best", {}) == "HDR10P"
    for scope in ("video_hdr10plus_advanced", "video-hdr10plus-advanced", "hdr10plus_advanced"):
        aliases = {"aliases": {scope: {"HDR10P.Adv": "ADV"}, "*": {"HDR10P.Adv": "GLOBAL"}}}
        assert _render_generic_track_value(tracks, "hdr10plus-advanced", "best", aliases) == "ADV"


def test_existing_mask_still_excludes_the_track():
    track = _entry(_advanced(HDRType.HDR10PLUS))
    flags = keywords.video_characteristic_flags(track)
    assert flags & keywords.VIDEO_FLAG_HDR10PLUS_ADVANCED

    def excluded(mask):
        return not _condition_result({"field": "video_flags_hex", "op": "not_is", "value": f"0x{mask:08X}"}, track,
                                     temporary_tags=set(), source_index_by_file_id=None, variables=None).matched
    assert excluded(flags) and excluded(flags & ~keywords.VIDEO_FLAG_HDR10PLUS_ADVANCED)
    assert not excluded(keywords.VIDEO_FLAG_SDR)


# ── HDR Studio et Merge DoVi ────────────────────────────────────────────

def test_hdr_studio_lists_advanced_and_explains_its_limit():
    snapshot = build_snapshot(_info(_advanced(HDRType.HDR10PLUS)))
    assert snapshot.hdr10plus and snapshot.formats[0] == "HDR10+ Adv" and "HDR10+" not in snapshot.formats
    assert any("HDR10+ Advanced" in finding.title for finding in audit(snapshot))
    plain = build_snapshot(_info(_video(HDRType.HDR10PLUS)))
    assert plain.formats[0] == "HDR10+"
    assert not any("Advanced" in finding.title for finding in audit(plain))


@pytest.mark.parametrize("hdr_format", ["Dolby Vision / SMPTE ST 2094 App 4", "Dolby Vision / SMPTE ST 2086"])
def test_merge_dovi_label(monkeypatch, tmp_path, hdr_format):
    payload = {"media": {"track": [{"@type": "Video", "HDR_Format": hdr_format, "transfer_characteristics": "PQ"}]}}
    monkeypatch.setattr(merge.subprocess, "run",
                        lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, json.dumps(payload), ""))
    monkeypatch.setattr(merge, "has_hdr10plus_advanced", lambda _path, _ffprobe: True)
    state = merge.probe_hdr_state(tmp_path / "film.mkv")
    assert state.label == "Dolby Vision + HDR10+ Adv"
    assert state.has_hdr10plus is ("2094" in hdr_format), "Advanced seul : aucun transfert proposé"


def test_merge_dovi_probe_follows_workflow_cancellation(monkeypatch, tmp_path):
    workflow = merge.MergeDoviWorkflow()
    workflow._cancelled = True
    for name in ("film.mkv", "film.mp4"):
        (tmp_path / name).write_bytes(b"")
        with pytest.raises(merge._CancelledError):
            workflow._has_hdr10plus_advanced(tmp_path / name)


def test_merge_dovi_panel_receives_background_probe(qt_app, monkeypatch, tmp_path):
    from ui.panels import merge_dovi_panel as module

    films = [tmp_path / name for name in ("film1.mkv", "film2.mkv")]
    for film in films:
        film.write_bytes(b"")
    state = merge.HdrState(has_hdr10plus=True, has_hdr10plus_advanced=True)
    monkeypatch.setattr(module, "reliable_frame_count", lambda *_args, **_kwargs: 24)
    monkeypatch.setattr(module, "probe_hdr_state", lambda *_args: state)
    panel = module.MergeDoviPanel(AppConfig())
    section = panel._file_section
    section._film1, section._film2 = films
    panel._refresh_framecounts()
    deadline = time.monotonic() + 5
    while panel._config_section._hdr_states is None and time.monotonic() < deadline:
        qt_app.processEvents()
        time.sleep(0.01)
    assert panel._config_section._hdr_states == (state, state)
    panel._config_section.set_hdr_states(None, None)
    panel._on_probe_ready(films[1], films[0], (merge.FrameCountResult(24, 24, 0), state, state))
    assert panel._config_section._hdr_states is None, "résultat d'anciens fichiers"
    panel.close()


def test_alias_editor_keeps_output_name_scopes():
    from ui.panels.remux_panel.profile_editor import DecisionProfileEditorDialog as Editor

    for scope in ("video_hdr10plus_advanced", "video-hdr10plus-advanced", "hdr10plus_advanced"):
        aliases = {scope: {"HDR10P.Adv": "ADV"}}
        assert Editor._parse_aliases(Editor._format_aliases(aliases)) == aliases


def test_profile_editor_same_mask_when_created_or_edited(qt_app, tmp_path):
    from core.profiles.decision import DecisionProfileManager
    from ui.panels.remux_panel.profile_editor import DecisionProfileEditorDialog

    def mask(dialog):
        conditions = dialog.profile()["rules"][0]["match"]["all"]
        return next(int(item["value"], 16) for item in conditions if item["field"] == "video_flags_hex")

    created = DecisionProfileEditorDialog(manager=DecisionProfileManager(tmp_path / "profiles"))
    created._add_template_rule("video")
    created._video_dolby_vision.setChecked(True)
    source = created.profile()
    edited = DecisionProfileEditorDialog(manager=DecisionProfileManager(tmp_path / "profiles"), profile=source)
    edited._video_hdr.setChecked(False)
    edited._video_dolby_vision.setChecked(False)
    edited._video_hdr10plus_advanced.setChecked(True)
    created._video_dolby_vision.setChecked(False)
    created._video_hdr10plus_advanced.setChecked(True)
    assert mask(edited) == mask(created) == 0x450
    created.close()
    edited.close()
