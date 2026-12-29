from pathlib import Path
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core import bluray_dovi
from core.bluray_dovi import BluRayDolbyVision
from core.dovi_profile_detector import DoviProfileDetector
from core.subtitles.cue_edits import CueEdits, CueGroup, CueKey, CueOrigin, CueResult
from core.workflows import remux_bluray_dovi
from core.workflows.remux_models import RemuxConfig, SourceInput, TrackEntry


PAIR = BluRayDolbyVision(0, 4, 0x1011, 0x1015, "FEL", 3840, 2160, "24000/1001")


_ONE_CLIP = (SimpleNamespace(clip_id="00070", in_time_s=4199.0, out_time_s=12062.856),)


def _video(index, pid, *, width=3840, height=2160):
    return {
        "index": index, "id": hex(pid), "codec_type": "video", "codec_name": "hevc",
        "width": width, "height": height, "color_transfer": "smpte2084",
        "time_base": "1/90000", "start_pts": 378000, "r_frame_rate": "24000/1001",
    }


@pytest.mark.parametrize("secondary_declared,group,expected", [
    (False, [], True),
    (True, [], False),
    (True, [(PAIR.base_pid, PAIR.enhancement_pid)], True),
])
def test_identifies_blu_ray_pair_with_rpu_and_stream_evidence(monkeypatch, secondary_declared, group, expected):
    declared = [SimpleNamespace(kind="video", pid=PAIR.base_pid)]
    if secondary_declared:
        declared.append(SimpleNamespace(kind="secondary_video", pid=PAIR.enhancement_pid))
    monkeypatch.setattr(bluray_dovi, "title_for_playlist",
                        lambda _path: SimpleNamespace(streams=declared, segments=_ONE_CLIP))
    monkeypatch.setattr(bluray_dovi, "_dolby_vision_groups", lambda *_args: group)
    detector = Mock(spec=DoviProfileDetector)
    detector.detect_from_dovi_tool.return_value = SimpleNamespace(profile=7, el_type="FEL")
    streams = [_video(0, PAIR.base_pid), _video(4, PAIR.enhancement_pid, width=1920, height=1080)]
    result = bluray_dovi.detect_bluray_dolby_vision(Path("00800.mpls"), streams, detector)
    assert result == (PAIR if expected else None)
    assert detector.detect_from_dovi_tool.call_count == int(expected)
    if expected:
        assert detector.detect_from_dovi_tool.call_args.kwargs["stream_index"] == 4


def _inventory(**codecs):
    """Inventaire du lancement simulé : couches du couple ``PAIR`` et flux ``f<index>=codec``."""
    inventory = {PAIR.base_index: SimpleNamespace(signature=(PAIR.base_pid, None, "hevc")),
                 PAIR.enhancement_index: SimpleNamespace(signature=(PAIR.enhancement_pid, None, "hevc"))}
    for name, codec in codecs.items():
        index = int(name.removeprefix("f"))
        inventory[index] = SimpleNamespace(signature=(0x1100 + index, None, codec))
    for index in range(16):
        inventory.setdefault(index, SimpleNamespace(signature=(0x1100 + index, None, "")))
    return inventory


def _prepared(monkeypatch, artifact, *, tracks, raw_base_track=None, codecs=None):
    """Lecture unique simulée : inventaire puis artefact ``p7.mkv`` (rangs des flux retenus)."""
    from core.bluray_p7 import prepare as prepare_module

    calls = []

    def prepare(source, pair, work_dir, **kwargs):
        calls.append(kwargs)
        return SimpleNamespace(path=artifact, tracks=tracks, raw_base_track=raw_base_track, readable={}, advance_ms=0, signatures={})

    monkeypatch.setattr(prepare_module, "inspect_playlist", lambda *_a, **_k: _inventory(**(codecs or {})))
    monkeypatch.setattr(prepare_module, "prepare_bluray_playlist", prepare)
    return calls


_KWARGS = {"ffmpeg": "ffmpeg", "ffprobe": "ffprobe", "cancelled": lambda: False}


def test_remux_reads_every_playlist_line_from_the_single_pass_artifact(tmp_path, monkeypatch):
    source = tmp_path / "00800.mpls"
    source.touch()
    base = TrackEntry(0, "video", "HEVC", "", "", "", bluray_dolby_vision=PAIR)
    alternate = TrackEntry(0, "video", "HEVC", "", "", "", bluray_dolby_vision=PAIR)
    raw = TrackEntry(0, "video", "HEVC", "", "", "", bluray_dolby_vision=PAIR, bluray_base_only=True)
    audio = TrackEntry(2, "audio", "DTS", "", "", "", time_shift_ms=40)
    subtitle = TrackEntry(6, "subtitle", "PGS", "", "", "")
    unused = TrackEntry(3, "audio", "AC3", "", "", "")
    external = tmp_path / "extra.mkv"
    config = RemuxConfig(
        [SourceInput(source, 0, [base, alternate, raw, audio, subtitle, unused], copy_tags=True, has_chapters=True),
         SourceInput(external, 1, [TrackEntry(0, "audio", "AAC", "", "", "")])], tmp_path / "output.mkv",
        [(0, 0, base.entry_id), (0, 2, audio.entry_id), (0, 0, alternate.entry_id), (1, 0), (0, 6, subtitle.entry_id),
         (0, 0, raw.entry_id)],
    )
    artifact = tmp_path / "p7.mkv"
    calls = _prepared(monkeypatch, artifact, tracks={2: 2, 6: 3}, raw_base_track=1, codecs={"f2": "dts", "f6": "pgs"})
    assert remux_bluray_dovi.bluray_dovi_video_positions(config) == (0, 1)
    result = remux_bluray_dovi.prepare_remux_bluray_dovi(config, tmp_path, **_KWARGS)
    assert [(call["retained"], call["raw_base"]) for call in calls] == [((2, 6), True)]
    playlist = result.sources[0]
    assert (playlist.path, playlist.file_index, playlist.has_chapters, playlist.copy_tags) == (artifact, 0, False, False)
    assert result.sources[1] == config.sources[1]
    assert result.track_order == [(0, 0, base.entry_id), (0, 2, audio.entry_id), (0, 0, alternate.entry_id), (1, 0),
                                  (0, 3, subtitle.entry_id), (0, 1, raw.entry_id)]
    by_id = {track.entry_id: track for track in playlist.tracks}
    assert unused.entry_id not in by_id and by_id[audio.entry_id].time_shift_ms == 40  # réglages conservés
    # UID de sortie dérivés du flux de la playlist, pas du rang dans l'artefact.
    assert playlist.stream_keys == {0: "bluray:p7", 1: "bluray:bl", 2: "bluray:2", 3: "bluray:6"}
    # Signature validée : entre dans la clé (même index, autres paramètres → autre UID).
    from core.workflows.remux_bluray_dovi import PlaylistArtifact, PlaylistPlan, substitute

    plan = PlaylistPlan(source, PAIR, (2, 6), True)
    keyed = [substitute(config, {remux_bluray_dovi.playlist_key(source): (plan, PlaylistArtifact(
        artifact, {2: 2, 6: 3}, 1, signatures={2: (0x1100, None, "dts", rate)}))}).sources[0].stream_keys[2]
        for rate in ("48000", "96000")]
    assert keyed[0].startswith("bluray:2:") and keyed[0] != keyed[1]
    assert all(track.bluray_dolby_vision is None for track in playlist.tracks)
    assert remux_bluray_dovi.bluray_dovi_video_positions(result) == ()
    base.bluray_base_only = alternate.bluray_base_only = True
    assert remux_bluray_dovi.bluray_dovi_video_positions(config) == ()


def test_two_occurrences_of_a_playlist_share_one_pass_and_keep_their_settings(tmp_path, monkeypatch):
    source = tmp_path / "00800.mpls"
    source.touch()
    first = [TrackEntry(0, "video", "HEVC", "", "", "", bluray_dolby_vision=PAIR),
             TrackEntry(2, "audio", "PCM_BLURAY", "", "", "", orig_codec="PCM_BLURAY")]
    second = [TrackEntry(2, "audio", "AC3", "", "", "", orig_codec="PCM_BLURAY", time_shift_ms=-80)]
    config = RemuxConfig([SourceInput(source, 0, first), SourceInput(source, 1, second)], tmp_path / "out.mkv",
                         [(0, 0, first[0].entry_id), (0, 2, first[1].entry_id), (1, 2, second[0].entry_id)])
    from core.bluray_p7 import prepare as prepare_module

    calls = []
    monkeypatch.setattr(prepare_module, "inspect_playlist", lambda *_a, **_k: _inventory(f2="pcm_bluray"))
    monkeypatch.setattr(prepare_module, "prepare_bluray_playlist", lambda *_a, **kwargs: calls.append(kwargs) or
                        SimpleNamespace(path=tmp_path / "p7.mkv", tracks={2: 1}, raw_base_track=None,
                                        readable={2: SimpleNamespace(codec="flac")}, advance_ms=0, signatures={}))
    result = remux_bluray_dovi.prepare_remux_bluray_dovi(config, tmp_path, **_KWARGS)
    assert len(calls) == 1 and calls[0]["retained"] == (2,)
    copied, variant = result.sources[0].tracks[1], result.sources[1].tracks[0]
    assert (copied.mkv_tid, copied.codec, copied.orig_codec) == (1, "FLAC", "FLAC")  # LPCM lu en FLAC, copié
    assert (variant.codec, variant.orig_codec, variant.time_shift_ms) == ("AC3", "FLAC", -80)
    assert result.track_order == [(0, 0, first[0].entry_id), (0, 1, first[1].entry_id), (1, 1, second[0].entry_id)]


def test_playlist_and_its_backup_copy_are_one_title_prepared_once(tmp_path, monkeypatch):
    """P7 lue par ``BDMV/PLAYLIST``, audio par la copie ``BACKUP`` du même numéro : libbluray lit un seul titre, une
    seule passe ; l'occurrence audio lit aussi l'artefact (aucun chemin du disque ne reste)."""
    playlist = tmp_path / "BDMV" / "PLAYLIST" / "00800.mpls"
    backup = tmp_path / "BDMV" / "BACKUP" / "PLAYLIST" / "00800.mpls"
    for path in (playlist, backup, tmp_path / "BDMV" / "index.bdmv"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    video = TrackEntry(0, "video", "HEVC", "", "", "", bluray_dolby_vision=PAIR)
    audio = TrackEntry(2, "audio", "AC3", "", "", "", orig_codec="AC3")
    config = RemuxConfig([SourceInput(playlist, 0, [video]), SourceInput(backup, 1, [audio])], tmp_path / "out.mkv",
                         [(0, 0, video.entry_id), (1, 2, audio.entry_id)])
    from core.bluray_p7 import prepare as prepare_module

    calls = []
    monkeypatch.setattr(prepare_module, "inspect_playlist", lambda *_a, **_k: _inventory(f2="ac3"))
    monkeypatch.setattr(prepare_module, "prepare_bluray_playlist", lambda *_a, **kwargs: calls.append(kwargs) or
                        SimpleNamespace(path=tmp_path / "p7.mkv", tracks={2: 1}, raw_base_track=None, readable={}, advance_ms=0, signatures={}))
    assert remux_bluray_dovi.playlist_key(playlist) == remux_bluray_dovi.playlist_key(backup)
    result = remux_bluray_dovi.prepare_remux_bluray_dovi(config, tmp_path, **_KWARGS)
    assert len(calls) == 1 and calls[0]["retained"] == (2,)
    assert [source.path for source in result.sources] == [tmp_path / "p7.mkv"] * 2
    assert result.track_order == [(0, 0, video.entry_id), (1, 1, audio.entry_id)]


def test_physical_sync_of_a_playlist_lpcm_is_judged_on_its_flac_reading(tmp_path, monkeypatch):
    """LPCM décalé en synchro physique : la validation et l'aperçu jugent la piste lue en FLAC (D8), comme
    l'exécution après la passe, au lieu de refuser un codec non encodable."""
    from core.workflows.remux import RemuxWorkflow

    source = tmp_path / "00800.mpls"
    source.touch()
    video = TrackEntry(0, "video", "HEVC", "", "", "", bluray_dolby_vision=PAIR)
    lpcm = TrackEntry(2, "audio", "PCM_BLURAY", "", "", "", orig_codec="PCM_BLURAY", time_shift_ms=50)
    config = RemuxConfig([SourceInput(source, 0, [video, lpcm])], tmp_path / "out.mkv",
                         [(0, 0, video.entry_id), (0, 2, lpcm.entry_id)], sync_mode="physical")
    projected = remux_bluray_dovi.readable_projection(config).sources[0].tracks[1]
    assert (projected.codec, projected.orig_codec, projected.mkv_tid) == ("FLAC", "FLAC", 2)
    planned = remux_bluray_dovi.planned_remux_bluray_dovi(config).sources[0].tracks[1]
    assert (planned.codec, planned.mkv_tid) == ("FLAC", 1)
    plan = RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe").compile_plan(config)
    assert plan is not None
    # Calibration à deux segments, muxage natif : validation jugée sur le FLAC lu, comme l'exécution.
    lpcm.sync_calibration = {"segments": [{"start_ms": 0, "shift_ms": 50.0}, {"start_ms": 60000, "shift_ms": 90.0}],
                             "confidence": 1.0}
    config.mux_backend = "native"
    errors = RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe").validate(config)
    assert not [error for error in errors if "codec" in error.lower()], errors


@pytest.mark.parametrize("inventory,message", [
    (lambda: {**_inventory(f2="ac3"), 4: SimpleNamespace(signature=(0x1016, None, "hevc"))}, "vidéo Dolby Vision"),
    (lambda: _inventory(f2="truehd"), "flux 2 : AC3 inspecté"),
    (lambda: {index: entry for index, entry in _inventory(f2="ac3").items() if index != 2}, "flux 2 absent"),
    (lambda: {**_inventory(f2="ac3"), 2: SimpleNamespace(signature=())}, "flux 2 absent"),
    (lambda: {**_inventory(f2="ac3"), 2: SimpleNamespace(signature=(0x1105, None, "ac3"))}, "PID 0x1102 inspecté"),
])
def test_playlist_changed_since_its_inspection_is_refused_before_the_pass(tmp_path, monkeypatch, inventory, message):
    """Index inspectés qui désignent d'autres flux au lancement (couche Dolby Vision, codec, flux disparu) : refus
    avant toute lecture du disque."""
    from core.bluray_p7 import prepare as prepare_module
    from core.workflows.remux_models import RemuxError

    source = tmp_path / "00800.mpls"
    source.touch()
    video = TrackEntry(0, "video", "HEVC", "", "", "", bluray_dolby_vision=PAIR)
    audio = TrackEntry(2, "audio", "AC3", "", "", "", orig_codec="AC3", stream_pid=0x1102)
    config = RemuxConfig([SourceInput(source, 0, [video, audio])], tmp_path / "out.mkv",
                         [(0, 0, video.entry_id), (0, 2, audio.entry_id)])
    prepare = Mock()
    monkeypatch.setattr(prepare_module, "inspect_playlist", lambda *_a, **_k: inventory())
    monkeypatch.setattr(prepare_module, "prepare_bluray_playlist", prepare)
    with pytest.raises(RemuxError, match="modifiée depuis son inspection") as raised:
        remux_bluray_dovi.prepare_remux_bluray_dovi(config, tmp_path, **_KWARGS)
    assert message in str(raised.value) and not prepare.called


def test_artifact_ahead_of_the_playlist_reading_keeps_every_track_in_place(tmp_path, monkeypatch):
    """Artefact en avance de 12 ms sur la lecture de la playlist (premier PTS vidéo antérieur au départ du format) :
    toute la sortie suit, comme ``avoid_negative_ts`` de FFmpeg — décalage global d'assemblage du donneur (ses
    réglages de synchro inchangés), chapitres personnalisés + 12 ms ; calibration à coupures d'une piste de l'artefact
    ramenée à sa chronologie (segments + 12 ms, même écart)."""
    from core.bluray_p7 import prepare as prepare_module
    from core.inspector import ChapterEntry
    from core.workflows.remux_backend import remux_assembly_plan

    source = tmp_path / "00800.mpls"
    source.touch()
    donor_file = tmp_path / "donneur.mkv"
    donor_file.write_bytes(b"x")
    cuts = {"segments": [{"start_ms": 0, "shift_ms": 40.0}, {"start_ms": 60000, "shift_ms": 90.0}], "confidence": 1.0}
    video = TrackEntry(0, "video", "HEVC", "", "", "", bluray_dolby_vision=PAIR)
    audio = TrackEntry(2, "audio", "AC3", "", "", "", time_shift_ms=40, sync_calibration=cuts)
    donor = TrackEntry(0, "audio", "AAC", "", "", "", time_shift_ms=5)
    edits = CueEdits((CueGroup((CueOrigin(CueKey("image:a", (1000.0,)), end_ms=3500.0),), (CueResult(0, 0),)),))
    pgs, foreign = (TrackEntry(index, "subtitle", "HDMV_PGS_SUBTITLE", "", "", "", subtitle_edits=edits) for index in (3, 1))
    config = RemuxConfig([SourceInput(source, 0, [video, audio, pgs]), SourceInput(donor_file, 1, [donor, foreign])],
                         tmp_path / "out.mkv", [(0, 0, video.entry_id), (0, 2, audio.entry_id), (0, 3, pgs.entry_id),
                                                (1, 0, donor.entry_id), (1, 1, foreign.entry_id)],
                         sync_calibrations={"1": {"segments": [{"start_ms": 0, "shift_ms": 100.0}], "confidence": 1.0}},
                         chapter_overrides=[ChapterEntry(1.0, "Un")])
    monkeypatch.setattr(prepare_module, "inspect_playlist", lambda *_a, **_k: _inventory(f2="ac3", f3="hdmv_pgs_subtitle"))
    monkeypatch.setattr(prepare_module, "prepare_bluray_playlist", lambda *_a, **_k: SimpleNamespace(
        path=tmp_path / "p7.mkv", tracks={2: 1, 3: 2}, raw_base_track=None, readable={}, advance_ms=12, signatures={}))
    result = remux_bluray_dovi.prepare_remux_bluray_dovi(config, tmp_path, **_KWARGS)
    playlist, other = result.sources
    assert (playlist.timeline_shift_ms, other.timeline_shift_ms) == (0, 12)
    assert [track.time_shift_ms for track in (*playlist.tracks, *other.tracks)] == [0, 40, 0, 5, 0]  # réglages intacts
    assert [(segment["start_ms"], segment["shift_ms"]) for segment in playlist.tracks[1].sync_calibration["segments"]] == [
        (0.0, 40.0), (60012.0, 90.0)]
    ((origin,),) = [group.origins for group in playlist.tracks[2].subtitle_edits.groups]
    assert (origin.key.starts, origin.start_ms, origin.end_ms) == ((1012.0,), None, 3512.0)
    assert other.tracks[1].subtitle_edits == edits  # autre fichier : placé par l'assemblage seul
    assert result.sync_calibrations["1"]["segments"][0]["shift_ms"] == 100.0
    assert result.chapter_overrides[0].timecode_s == pytest.approx(1.012)
    assembled = {track.artifact: track.time_shift_ms for track in remux_assembly_plan(result).ordered_tracks}
    assert assembled[donor_file] == 112  # calibration constante de la source (100 ms) + 12 ms


def test_remux_refuses_an_extra_playlist_video_and_reports_preparation_refusals(tmp_path, monkeypatch):
    from core.bluray_p7.confirm import PassCheckError
    from core.bluray_p7 import prepare as prepare_module
    from core.workflows.remux_models import RemuxError

    source = tmp_path / "00800.mpls"
    source.touch()
    base = TrackEntry(0, "video", "HEVC", "", "", "", bluray_dolby_vision=PAIR)
    other = TrackEntry(7, "video", "HEVC", "", "", "")
    config = RemuxConfig([SourceInput(source, 0, [base, other])], tmp_path / "out.mkv",
                         [(0, 0, base.entry_id), (0, 7, other.entry_id)])
    with pytest.raises(RemuxError, match="Vidéo supplémentaire"):
        remux_bluray_dovi.prepare_remux_bluray_dovi(config, tmp_path, **_KWARGS)
    config.track_order = [(0, 0, base.entry_id)]
    monkeypatch.setattr(prepare_module, "inspect_playlist", lambda *_a, **_k: _inventory())
    monkeypatch.setattr(prepare_module, "prepare_bluray_playlist",
                        Mock(side_effect=PassCheckError("piste 2 refusée ; base seule")))
    with pytest.raises(RemuxError, match="base seule"):
        remux_bluray_dovi.prepare_remux_bluray_dovi(config, tmp_path, **_KWARGS)


@pytest.mark.parametrize("has_stream_group", [False, True])
def test_unsignalled_pair_needs_an_rpu_read_in_the_el(monkeypatch, has_stream_group):
    declared = [SimpleNamespace(kind="video", pid=PAIR.base_pid)]
    monkeypatch.setattr(bluray_dovi, "title_for_playlist",
                        lambda _path: SimpleNamespace(streams=declared, segments=_ONE_CLIP))
    monkeypatch.setattr(bluray_dovi, "_dolby_vision_groups",
                        lambda *_args: [(PAIR.base_pid, PAIR.enhancement_pid)] if has_stream_group else [])
    detector = Mock(spec=DoviProfileDetector)
    detector.detect_from_dovi_tool.return_value = SimpleNamespace(profile=None, el_type=None, raw_source="none")
    pair = bluray_dovi.detect_bluray_dolby_vision(
        Path("00800.mpls"), [_video(0, PAIR.base_pid), _video(4, PAIR.enhancement_pid)], detector,
    )
    assert pair == (replace(PAIR, el_type=None) if has_stream_group else None)


@pytest.mark.parametrize("segments,accepted", [
    (_ONE_CLIP, True),
    # Segments contigus d'un même clip : bornes rouvertes au point d'accès voisin (paquets rejoués).
    ((SimpleNamespace(clip_id="00070", in_time_s=4199.0, out_time_s=5000.0),
      SimpleNamespace(clip_id="00070", in_time_s=5000.0, out_time_s=12062.856)), False),
    # Seamless branching : clips qui se chevauchent (jonctions corrigées par FFmpeg).
    ((SimpleNamespace(clip_id="00055", in_time_s=4198.333, out_time_s=4606.283),
      SimpleNamespace(clip_id="00041", in_time_s=4605.875, out_time_s=4689.25)), False),
    # Boucle de menu : même clip rejoué, horodatages qui repartent.
    ((SimpleNamespace(clip_id="00038", in_time_s=4199.0, out_time_s=4214.015),) * 2, False),
])
def test_only_single_play_item_playlists_get_a_p7_pair(monkeypatch, segments, accepted):
    declared = [SimpleNamespace(kind="video", pid=PAIR.base_pid)]
    monkeypatch.setattr(bluray_dovi, "title_for_playlist",
                        lambda _path: SimpleNamespace(streams=declared, segments=segments))
    monkeypatch.setattr(bluray_dovi, "_dolby_vision_groups", lambda *_args: [])
    detector = Mock(spec=DoviProfileDetector)
    detector.detect_from_dovi_tool.return_value = SimpleNamespace(profile=7, el_type="FEL")
    reasons = []
    pair = bluray_dovi.detect_bluray_dolby_vision(
        Path("00800.mpls"), [_video(0, PAIR.base_pid), _video(4, PAIR.enhancement_pid)], detector,
        rejected=reasons.append,
    )
    assert (pair is not None) == accepted
    assert reasons == ([] if accepted else [bluray_dovi.SINGLE_PLAY_ITEM_REASON])


def _origin(monkeypatch, *, container, layers, audio, enhancement=None, second_audio=None, subtitle=None):
    from core.workflows import remux_sync_rewrite

    streams = [{"index": 0, "start_time": str(layers)},
               {"index": 4, "start_time": str(layers if enhancement is None else enhancement)},
               {"index": 2, "start_time": str(audio)}]
    if second_audio is not None:
        streams.append({"index": 3, "start_time": str(second_audio)})
    if subtitle is not None:
        streams.append({"index": 6, "start_time": str(subtitle)})
    monkeypatch.setattr(remux_sync_rewrite, "probe_origin_payload", lambda *_a, **_k: {
        "format": {"start_time": str(container), "format_name": "mpegts"}, "streams": streams})


def _m2ts(path, pids):
    packets = bytearray()
    for pid in pids:
        packet = bytearray(192)
        packet[4], packet[5], packet[6] = 0x47, (pid >> 8) & 0x1F, pid & 0xFF
        packets += packet
    path.write_bytes(bytes(packets))
    return path


def _clpi(path, pid, points, *, stc_sequences=1):
    """CLPI réduit : SequenceInfo (une ATC, ``stc_sequences`` STC) puis EP_map (rang k → k × 2²⁰ / 90 kHz)."""
    sequence = bytes(4) + bytes([0, 1]) + bytes(4) + bytes([stc_sequences, 0]) + bytes(14) * stc_sequences
    coarse = bytearray()
    fine = bytearray()
    for rank, (k, spn) in enumerate(points):
        pts = k * 2**20
        coarse += ((rank << 14) | ((pts >> 19) & 0x3FFF)).to_bytes(4, "big") + (spn & ~0x1FFFF).to_bytes(4, "big")
        fine += ((((pts >> 9) & 0x7FF) << 17) | (spn & 0x1FFFF)).to_bytes(4, "big")
    table = (4 + len(coarse)).to_bytes(4, "big") + coarse + fine
    ep_map = bytes([0, 1]) + pid.to_bytes(2, "big") + ((len(points) << 18) | len(points)).to_bytes(6, "big") + \
        (14).to_bytes(4, "big") + table
    cpi = (len(ep_map) + 2).to_bytes(4, "big") + bytes([0, 1]) + ep_map
    cpi_address = 40 + len(sequence)
    path.write_bytes(b"HDMV0300" + (40).to_bytes(4, "big") + bytes(4) + cpi_address.to_bytes(4, "big")
                     + bytes(20) + sequence + cpi)
    return path


def _segment(clip, start, end):
    return SimpleNamespace(path=clip, clip_id=clip.stem, in_time_s=start, out_time_s=end)


def _nals(*types):
    return b"".join((2).to_bytes(4, "big") + bytes([nal_type << 1, 1]) for nal_type in types)


_SPS = b"\x42\x01\xaa"
_HVCC = bytes([1]) + bytes(20) + bytes([0x03, 1, 33]) + (1).to_bytes(2, "big") + (3).to_bytes(2, "big") + _SPS


@pytest.mark.parametrize("base_ms,enhancement_types,message,parameter_sets", [
    # Images clés de l'EL ailleurs que celles de la BL (POC différents) : seuls instant et RPU comptent.
    ((0, 42), [(19, 32, 33, 34, 62), (1, 62)], None, False),
    ((0, 42), [(1, 62), (1, 62)], None, True),   # extrait en milieu de GOP de l'EL
    ((0, 42), [(19, 62), (1,)], "sans RPU Dolby Vision à l'image 2", False),
    ((0, 41), [(19, 62), (1, 62)], "désalignées à l'image 2", False),
])
def test_layers_are_paired_by_instant_and_rpu(tmp_path, monkeypatch, base_ms, enhancement_types, message,
                                              parameter_sets):
    from core.matroska import reader
    from core.matroska.hevc import payload_rewriter

    timed, timed_enhancement = tmp_path / "base.mkv", tmp_path / "enhancement.mkv"
    timed.write_bytes(b"bl")
    timed_enhancement.write_bytes(b"el")

    def block(ms, payload=b""):
        return SimpleNamespace(timestamp_ns=None, timestamp_ms=ms, payload=payload)

    blocks = {
        timed: [block(ms) for ms in base_ms],
        timed_enhancement: [block(ms, _nals(*types)) for ms, types in zip((0, 42), enhancement_types)],
    }
    monkeypatch.setattr(reader, "MatroskaReader", lambda path: SimpleNamespace(
        tracks=lambda: [SimpleNamespace(codec_private=_HVCC)],
        blocks=lambda **_k: iter(blocks[path]),
    ))
    rewrite = Mock(side_effect=lambda **kw: kw["output"].write_bytes(b"p7"))
    monkeypatch.setattr(payload_rewriter.MatroskaHevcPayloadRewriter, "rewrite", lambda _self, **kw: rewrite(**kw))
    commands, muxed_enhancement = [], []

    def run(command, _label):
        commands.append(command)
        if command[:2] == ["dovi_tool", "mux"]:
            muxed_enhancement.append(Path(command[command.index("--el") + 1]).read_bytes())
        for output in (Path(arg) for arg in command if arg.endswith(".hevc")):
            if output.parent == tmp_path and not output.exists():
                output.write_bytes(b"x")

    kwargs = {"ffmpeg": "ffmpeg", "dovi_tool": "dovi_tool", "run": run, "cancelled": None, "name": "00800.mpls"}
    if message:
        with pytest.raises(RuntimeError, match=message):
            bluray_dovi.combine_dolby_vision_layers(timed, timed_enhancement, PAIR, tmp_path, **kwargs)
        assert not commands
        return
    output = bluray_dovi.combine_dolby_vision_layers(timed, timed_enhancement, PAIR, tmp_path, **kwargs)
    assert output.read_bytes() == b"p7"
    assert commands[-1][:2] == ["dovi_tool", "mux"]
    assert commands[0].count("-copyinkf") == 2  # aucune image d'une couche découpée perdue à la conversion
    assert muxed_enhancement == [b"\x00\x00\x00\x01" + _SPS + b"x" if parameter_sets else b"x"]
    record = rewrite.call_args.kwargs["dovi_record"]
    assert (record.profile, record.el_present, record.bl_signal_compat_id) == (7, True, 6)
    assert not timed.exists() and not timed_enhancement.exists()


def test_p7_remux_needs_neither_dovi_tool_nor_a_known_layer_type(tmp_path):
    """P7 composée par Muxiveo (lecture unique, composition en mémoire) : dovi_tool n'est plus exigé."""
    from core.workflows.remux import RemuxWorkflow

    source = tmp_path / "00800.mpls"
    source.touch()
    base = TrackEntry(0, "video", "HEVC", "", "", "", bluray_dolby_vision=replace(PAIR, el_type=None))
    audio = TrackEntry(2, "audio", "DTS", "", "", "")
    config = RemuxConfig([SourceInput(source, 0, [base, audio])], tmp_path / "out.mkv",
                         [(0, 0, base.entry_id), (0, 2, audio.entry_id)])
    workflow = RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe", dovi_tool_bin="missing-dovi-tool-test")
    plan = workflow.compile_plan(config)
    assert "dovi_tool" not in plan.required_tools
    errors = workflow.validate(config, plan=plan)
    assert not any("dovi_tool" in error or "FEL/MEL" in error for error in errors)
    base.bluray_base_only = True
    assert "dovi_tool" not in workflow.compile_plan(config).required_tools


def test_previews_read_the_planned_artifact_for_every_playlist_track(tmp_path):
    from core.workflows.remux import RemuxWorkflow

    source = tmp_path / "BDMV" / "PLAYLIST" / "00800.mpls"
    source.parent.mkdir(parents=True)
    source.touch()
    base = TrackEntry(0, "video", "HEVC", "", "", "", bluray_dolby_vision=PAIR)
    audio = TrackEntry(2, "audio", "DTS", "", "", "")
    config = RemuxConfig([SourceInput(source, 0, [base, audio])], tmp_path / "out.mkv",
                         [(0, 0, base.entry_id), (0, 2, audio.entry_id)], mux_backend="auto")
    workflow = RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe")
    command = workflow.planned_command(config)
    planned = str(remux_bluray_dovi.PLANNED_WORK_DIR / "bluray-dovi-0" / "p7.mkv")
    assert planned in command and str(source) not in " ".join(command)  # la playlist n'est plus une entrée
    maps = [command[index + 1] for index, arg in enumerate(command) if arg == "-map"]
    assert maps[:2] == ["0:0", "0:1"]
    preview = workflow.preview_command(config)
    assert "(BL+EL+RPU)" in preview and "dovi_tool" not in preview
    execution = workflow.execution_preview(config)
    assert execution["selected_backend"] == "native" and execution["bluray_dovi_video_positions"] == [0]
    assert not execution["preparation_commands"]  # artefact Matroska : aucune canonicalisation de la playlist
    base.bluray_base_only = True
    assert workflow.planned_command(config) == workflow.build_command(config)


@pytest.mark.parametrize("backend,refused", [("ffmpeg", True), ("auto", False)])
def test_p7_remux_requires_native_muxing(tmp_path, backend, refused):
    from core.workflows.remux import RemuxWorkflow

    source = tmp_path / "BDMV" / "PLAYLIST" / "00800.mpls"
    source.parent.mkdir(parents=True)
    source.touch()
    base = TrackEntry(0, "video", "HEVC", "", "", "", bluray_dolby_vision=PAIR)
    audio = TrackEntry(2, "audio", "TRUEHD", "", "", "")
    config = RemuxConfig([SourceInput(source, 0, [base, audio])], tmp_path / "out.mkv",
                         [(0, 0, base.entry_id), (0, 2, audio.entry_id)], mux_backend=backend)
    errors = RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe").validate(config)
    assert (remux_bluray_dovi.P7_NATIVE_MUX_REQUIRED in errors) == refused
    base.bluray_base_only = True  # base seule : aucun couple à réunir, tout backend admis
    assert remux_bluray_dovi.P7_NATIVE_MUX_REQUIRED not in RemuxWorkflow(
        ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe").validate(config)


def test_remux_validation_reports_an_invalid_mapping_without_raising(tmp_path):
    from core.workflows.remux import RemuxWorkflow

    source = tmp_path / "BDMV" / "PLAYLIST" / "00800.mpls"
    source.parent.mkdir(parents=True)
    source.touch()
    base = TrackEntry(0, "video", "HEVC", "", "", "", bluray_dolby_vision=PAIR)
    config = RemuxConfig([SourceInput(source, 0, [base])], tmp_path / "out.mkv",
                         [(0, 0, base.entry_id), (0, 9, "missing")], mux_backend="ffmpeg")
    errors = RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe").validate(config)
    assert errors and remux_bluray_dovi.P7_NATIVE_MUX_REQUIRED not in errors
    # Synchro physique : le plan lui-même ne se compile pas ; diagnostic rendu, aucune exception.
    physical = replace(config, sync_mode="physical")
    assert RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe").validate(physical)
