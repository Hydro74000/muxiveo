"""Lecteur de répliques (lot A1) : analyseurs, blocs Matroska construits à la main, replis, annulation, cache."""
from __future__ import annotations

import subprocess
import threading
from pathlib import Path

import pytest

from core.subtitles import cues as cues_mod
from core.subtitles.cues import (
    IMAGE_SUBTITLES_UNSUPPORTED,
    SubtitleSyncError,
    parse_subtitle_text,
    read_subtitle_cues,
    resolve_subtitle_stream,
)


# ── EBML minimal ────────────────────────────────────────────────────────────────────────────────────────────────
def _size(n: int) -> bytes:
    return (n | (1 << 56)).to_bytes(8, "big")  # VINT sur 8 octets : tailles fixes, positions calculables


def _el(element_id: int, payload: bytes) -> bytes:
    raw_id = element_id.to_bytes((element_id.bit_length() + 7) // 8, "big")
    return raw_id + _size(len(payload)) + payload


def _uint(element_id: int, value: int, width: int | None = None) -> bytes:
    width = width or max(1, (value.bit_length() + 7) // 8)
    return _el(element_id, value.to_bytes(width, "big"))


def _block(track: int, relative: int, flags: int, data: bytes) -> bytes:
    return bytes([0x80 | track]) + relative.to_bytes(2, "big", signed=True) + bytes([flags]) + data


def _track(number: int, codec_id: str, *, private: bytes = b"", default_duration: int = 0,
           encoding: bytes = b"", track_scale: bytes = b"") -> bytes:
    body = _uint(0xD7, number) + _uint(0x73C5, number) + _uint(0x83, 0x11) + _el(0x86, codec_id.encode())
    if private:
        body += _el(0x63A2, private)
    if default_duration:
        body += _uint(0x23E383, default_duration)
    if track_scale:
        body += _el(0x23314F, track_scale)
    if encoding:  # ContentEncoding(s) de la piste
        body += _el(0x6D80, encoding)
    return _el(0xAE, body)


def _mkv(path: Path, tracks: list[bytes], clusters: list[tuple[int, list[tuple]]], *,
         cues: bool = True, cue_shift: int = 0, unknown_size: bool = False, tags: bytes = b"",
         tracks_last: bool = False) -> None:
    """Clusters ``(timestamp ms, [(bloc, durée ms ou None[, BlockAdditions])])`` ; Cues (et balises) avant les
    Clusters, lus sans SeekHead. ``unknown_size`` : Clusters de taille inconnue."""
    info = _el(0x1549A966, _uint(0x2AD7B1, 1_000_000))
    tracks_el = _el(0x1654AE6B, b"".join(tracks)) + tags
    cluster_bytes: list[bytes] = []
    block_entries: list[tuple[int, int, int, int]] = []  # (cluster idx, relative, time, track)
    for index, (timestamp, blocks) in enumerate(clusters):
        payload = _uint(0xE7, timestamp, 4)
        for raw, duration, *extra in blocks:
            relative = len(payload)
            if duration is None and raw[3] & 0x80 and not extra:
                payload += _el(0xA3, raw)
            else:
                group = _el(0xA1, raw) + (_uint(0x9B, duration) if duration is not None else b"")
                if extra:
                    group += _el(0x75A1, extra[0])
                payload += _el(0xA0, group)
            track_number = raw[0] & 0x7F
            block_time = timestamp + int.from_bytes(raw[1:3], "big", signed=True)
            block_entries.append((index, relative, block_time, track_number))
        cluster_bytes.append(b"\x1f\x43\xb6\x75\x01\xff\xff\xff\xff\xff\xff\xff" + payload
                             if unknown_size else _el(0x1F43B675, payload))

    def cues_element(cluster_offsets: list[int]) -> bytes:
        points = b"".join(
            _el(0xBB, _uint(0xB3, time + cue_shift, 8) + _el(0xB7, _uint(0xF7, track, 1)
                                                                + _uint(0xF1, cluster_offsets[cluster], 8)
                                                                + _uint(0xF0, relative, 8)))
            for cluster, relative, time, track in block_entries)
        return _el(0x1C53BB6B, points)

    head = info + tracks_el
    cues_size = len(cues_element([0] * len(clusters))) if cues else 0
    offsets, cursor = [], len(head) + cues_size
    for raw in cluster_bytes:
        offsets.append(cursor)
        cursor += len(raw)
    segment = head + (cues_element(offsets) if cues else b"") + b"".join(cluster_bytes)
    if tracks_last:  # Tracks après les Clusters, sans SeekHead : métadonnées cherchées par parcours linéaire
        segment = info + b"".join(cluster_bytes) + tracks_el
    ebml = _el(0x1A45DFA3, _el(0x4282, b"matroska") + _uint(0x4287, 4) + _uint(0x4285, 2))
    path.write_bytes(ebml + _el(0x18538067, segment))


def _payload(origin: str = "0.500000", codec: str = "subrip", index: int = 0) -> dict:
    return {"format": {"start_time": origin, "format_name": "matroska,webm"},
            "streams": [{"index": index, "codec_type": "subtitle", "codec_name": codec, "start_time": origin,
                         "tags": {"language": "fre"}}]}


@pytest.fixture
def probe(monkeypatch):
    calls: list[Path] = []
    state = {"payload": _payload()}

    def fake(path, _ffprobe, _cancel):
        calls.append(Path(path))
        return state["payload"]

    monkeypatch.setattr(cues_mod, "probe_subtitle_payload", fake)
    return state, calls


def _no_ffmpeg(*_args, **_kwargs):
    raise AssertionError("repli FFmpeg inattendu")


# ── Analyseurs de fichiers ──────────────────────────────────────────────────────────────────────────────────────
def test_srt_parser_reads_lines_italic_and_top_position() -> None:
    text = ("1\n00:00:01,000 --> 00:00:02,000\n<i>Tout en italique</i>\n<i>deux</i>\n\n"
            "2\n00:00:03,000 --> 00:00:04,500\n{\\an8}<i>Haut</i> normal\n\n"
            "3\n00:00:05,000 --> 00:00:05,000\nDurée nulle\n\n"
            "4\n00:00:06,000 --> 00:00:07,000\n<font color=\"#ff0\">Couleur</font>\n")
    cues, canvas = parse_subtitle_text(text, ".srt", "k")
    assert canvas is None
    assert [(c.start_ms, c.end_ms, c.text, c.italic, c.position, c.cue_id) for c in cues] == [
        (1000.0, 2000.0, "Tout en italique\ndeux", True, "bottom", ("k", 0)),
        (3000.0, 4500.0, "Haut normal", False, "top", ("k", 1)),
        (6000.0, 7000.0, "Couleur", False, "bottom", ("k", 3)),  # rang de la réplique nulle consommé
    ]
    assert cues[0].plain == "Tout en italique deux" and cues[0].lines == ("Tout en italique", "deux")


def test_webvtt_parser_reads_settings_entities_and_identifiers() -> None:
    text = ("WEBVTT\n\nNOTE commentaire\n\nid-1\n00:01.000 --> 00:02.000 line:10% align:start\n"
            "<v Bob>Tom &amp; Jerry</v>\n\n00:00:03.000 --> 00:00:04.000 line:-1\n<c.yellow>Bas</c>\n")
    cues, _ = parse_subtitle_text(text, ".vtt", "k")
    assert [(c.start_ms, c.text, c.position) for c in cues] == [(1000.0, "Tom & Jerry", "top"),
                                                                 (3000.0, "Bas", "bottom")]


def test_ass_parser_reads_styles_overrides_and_canvas() -> None:
    text = """[Script Info]
PlayResX: 1280
PlayResY: 720

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,40,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,1,2,10,10,10,1
Style: Sign,Arial,40,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,-1,0,0,100,100,0,0,1,2,1,8,10,10,10,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,Un\\Ndeux, avec virgule
Comment: 0,0:00:02.00,0:00:03.00,Default,,0,0,0,,ignoré
Dialogue: 0,0:00:03.00,0:00:04.00,Sign,,0,0,0,,Panneau
Dialogue: 0,0:00:05.00,0:00:06.00,Default,,0,0,0,,{\\pos(640,100)}Haut {\\i1}it{\\i0}
Dialogue: 0,0:00:07.00,0:00:08.00,Default,,0,0,0,,{\\an5\\i1}Milieu{\\iclip(1,1,2,2)}
"""
    cues, canvas = parse_subtitle_text(text, ".ass", "k")
    assert canvas == (1280, 720)
    assert [(c.text, c.italic, c.position, c.cue_id[1]) for c in cues] == [
        ("Un\ndeux, avec virgule", False, "bottom", 0),
        ("Panneau", True, "top", 1),
        ("Haut it", False, "top", 2),
        ("Milieu", True, "free", 3),
    ]


# ── Matroska natif ──────────────────────────────────────────────────────────────────────────────────────────────
def _srt_film(path: Path, **kwargs) -> None:
    _mkv(path, [_track(1, "S_TEXT/UTF8")], [
        (1000, [(_block(1, 500, 0, b"<i>Bonjour</i>"), 1000)]),
        (3000, [(_block(1, 0, 0, b"{\\an8}Haut"), 1500), (_block(1, 1000, 0, b"Fin"), 2000)]),
    ], **kwargs)


def test_matroska_cues_give_source_axis_cues_without_ffmpeg(tmp_path, probe) -> None:
    _state, calls = probe
    film = tmp_path / "film.mkv"
    _srt_film(film)
    track = read_subtitle_cues(film, 0, element_count=3, run=_no_ffmpeg)
    assert track.reader == "matroska-cues" and track.language == "fre" and calls == [film]
    # Origine de FFmpeg (0,5 s) retirée : axe de la lecture sans -copyts.
    assert [(c.start_ms, c.end_ms, c.text, c.italic, c.position) for c in track.cues] == [
        (1000.0, 2000.0, "Bonjour", True, "bottom"),
        (2500.0, 4000.0, "Haut", False, "top"),
        (3500.0, 5500.0, "Fin", False, "bottom"),
    ]


def test_wrong_cues_or_missing_statistics_fall_back_to_the_sequential_reading(tmp_path, probe) -> None:
    film = tmp_path / "film.mkv"
    _srt_film(film, cue_shift=7)  # CueTime faux : bloc indexé ≠ instant annoncé
    shifted = read_subtitle_cues(film, 0, element_count=3, run=_no_ffmpeg)
    assert shifted.reader == "matroska" and len(shifted.cues) == 3
    assert read_subtitle_cues(film, 0, element_count=4, run=_no_ffmpeg).reader == "matroska"  # compte ≠
    assert read_subtitle_cues(film, 0, run=_no_ffmpeg).reader == "matroska"  # sans statistiques


def test_missing_durations_use_default_then_next_strictly_later_start_then_five_seconds(tmp_path, probe) -> None:
    state, _calls = probe
    state["payload"] = _payload("0.000000")
    film = tmp_path / "film.mkv"
    _mkv(film, [_track(1, "S_TEXT/UTF8")], [
        (1000, [(_block(1, 0, 0x80, b"A"), None), (_block(1, 0, 0x80, b"B"), None),
                (_block(1, 2000, 0x80, b"C"), None)]),
    ], cues=False)
    track = read_subtitle_cues(film, 0, run=_no_ffmpeg)
    # Débuts égaux : répliques distinctes, fin au prochain début strictement supérieur ; dernière : 5 s + alerte.
    assert [(c.start_ms, c.end_ms, c.text) for c in track.cues] == [
        (1000.0, 3000.0, "A"), (1000.0, 3000.0, "B"), (3000.0, 8000.0, "C")]
    assert track.warnings
    defaulted = tmp_path / "default.mkv"
    _mkv(defaulted, [_track(1, "S_TEXT/UTF8", default_duration=400_000_000)],
         [(0, [(_block(1, 100, 0x80, b"D"), None)])], cues=False)
    assert [(c.start_ms, c.end_ms) for c in read_subtitle_cues(defaulted, 0, run=_no_ffmpeg).cues] == [(100.0, 500.0)]


def test_ass_blocks_use_the_codec_private_styles_and_read_order(tmp_path, probe) -> None:
    state, _calls = probe
    state["payload"] = _payload("0.000000", "ass")
    header = (b"[Script Info]\nPlayResX: 1920\nPlayResY: 1080\n\n[V4+ Styles]\nFormat: Name, Italic, Alignment\n"
              b"Style: Default,0,2\nStyle: Top,-1,8\n\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, "
              b"MarginR, MarginV, Effect, Text\n")
    film = tmp_path / "film.mkv"
    _mkv(film, [_track(1, "S_TEXT/ASS", private=header)], [
        (0, [(_block(1, 1000, 0, b"5,0,Top,,0,0,0,,Panneau\\Nsecond"), 500),
             (_block(1, 2000, 0, b"6,0,Default,,0,0,0,,Texte, virgule"), 500)]),
    ], cues=False)
    track = read_subtitle_cues(film, 0, run=_no_ffmpeg)
    assert track.codec == "ass" and track.canvas == (1920, 1080)
    assert [(c.text, c.italic, c.position, c.cue_id[1]) for c in track.cues] == [
        ("Panneau\nsecond", True, "top", 5), ("Texte, virgule", False, "bottom", 6)]
    # Événement de durée nulle rangé dans l'en-tête par FFmpeg ≥ 05/2026 : relevé comme dans un fichier, origine retirée.
    state["payload"] = _payload("0.500000", "ass")
    film = tmp_path / "hidden.mkv"
    hidden = b"Dialogue: 0,0:00:02.00,0:00:02.00,Default,,0,0,0,,Texte\nComment: 0,0:00:03.00,0:00:03.00,Default,,0,0,0,,Non\n"
    _mkv(film, [_track(1, "S_TEXT/ASS", private=header + hidden)],
         [(0, [(_block(1, 2000, 0, b"0,0,Default,,0,0,0,,Texte"), 500)])], cues=False)
    track = read_subtitle_cues(film, 0, run=_no_ffmpeg)
    assert [cue.start_ms for cue in track.cues] == [1500.0] and track.instants == ((1500.0, "Texte"),)


def test_webm_vtt_blocks_carry_identifier_settings_and_text(tmp_path, probe) -> None:
    state, _calls = probe
    state["payload"] = _payload("0.000000", "webvtt")
    film = tmp_path / "film.mkv"
    _mkv(film, [_track(1, "D_WEBVTT/SUBTITLES")], [
        (0, [(_block(1, 1000, 0, b"cue1\nline:10%\n<i>Salut</i> &lt;3"), 500)]),
    ], cues=False)
    (cue,) = read_subtitle_cues(film, 0, run=_no_ffmpeg).cues
    assert (cue.text, cue.position) == ("Salut <3", "top")


def _compression(algo: int, settings: bytes = b"", *, scope: int = 1, order: int = 0) -> bytes:
    inner = _uint(0x4254, algo) + (_el(0x4255, settings) if settings else b"")
    return _el(0x6240, _uint(0x5031, order) + _uint(0x5032, scope) + _el(0x5034, inner))


def _lzo1x_literals(data: bytes) -> bytes:
    """Flux LZO1X fait de littéraux seuls (4 à 238 octets) : longueur + 17, octets, marqueur de fin."""
    assert 4 <= len(data) <= 238
    return bytes([17 + len(data)]) + data + b"\x11\x00\x00"


@pytest.mark.parametrize("variant", ["laced", "lzo", "broken_encoding", "track_scale"])
def test_unsupported_tracks_fall_back_to_ffmpeg_on_the_same_axis(tmp_path, probe, variant, monkeypatch) -> None:
    film = tmp_path / "film.mkv"
    if variant == "laced":
        _mkv(film, [_track(1, "S_TEXT/UTF8")], [(0, [(_block(1, 0, 0x84, b"\x01ABAB"), None)])], cues=False)
    elif variant == "lzo":  # LZO1X : encodage valide que seul FFmpeg décode
        _mkv(film, [_track(1, "S_TEXT/UTF8", encoding=_compression(2))],
             [(0, [(_block(1, 0, 0, _lzo1x_literals(b"<i>Repli</i>")), 100)])], cues=False)
    elif variant == "broken_encoding":  # ContentCompAlgo débordant de son parent : EBML invalide, jamais d'exception
        broken = _el(0x6240, _el(0x5034, b"\x42\x54" + bytes([0x80 | 10]) + b"\x00"))
        _mkv(film, [_track(1, "S_TEXT/UTF8", encoding=broken)], [(0, [(_block(1, 0, 0, b"x"), 100)])], cues=False)
    else:
        _mkv(film, [_track(1, "S_TEXT/UTF8", track_scale=b"\x40\x00\x00\x00")],
             [(0, [(_block(1, 0, 0, b"x"), 100)])], cues=False)
    commands: list[list[str]] = []
    reasons: list[str] = []
    monkeypatch.setattr(cues_mod, "packet_times_s", lambda *_a: ([0.0], True))

    def run(command, **_kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, b"1\n00:00:01,000 --> 00:00:02,000\n<i>Repli</i>\n", b"")

    track = read_subtitle_cues(film, 0, run=run, on_fallback=reasons.append)
    # -copyts sur la base de la première réplique (0 s) : extrait = brut ; axe source = brut − origine (0,5 s).
    assert track.reader == "ffmpeg" and [(c.start_ms, c.text, c.italic) for c in track.cues] == [(500.0, "Repli", True)]
    command = commands[0]
    assert command[command.index("-map") + 1] == "0:0" and "-copyts" in command and reasons


def test_compressed_text_tracks_are_read_natively(tmp_path, probe) -> None:
    """Compression zlib (frames et CodecPrivate) et suppression d'en-tête empilée : lecture native, sans FFmpeg."""
    import zlib

    state, _calls = probe
    film = tmp_path / "film.mkv"
    _mkv(film, [_track(1, "S_TEXT/UTF8", encoding=_compression(0))], [
        (1000, [(_block(1, 500, 0, zlib.compress(b"<i>Bonjour</i>")), 1000)]),
        (3000, [(_block(1, 0, 0, zlib.compress(b"{\\an8}Haut")), 1500)]),
    ])
    track = read_subtitle_cues(film, 0, element_count=2, run=_no_ffmpeg)
    assert track.reader == "matroska-cues"
    assert [(c.start_ms, c.text, c.italic, c.position) for c in track.cues] == [
        (1000.0, "Bonjour", True, "bottom"), (2500.0, "Haut", False, "top")]
    state["payload"] = _payload("0.000000", "ass")
    header = b"[Script Info]\nPlayResY: 720\n\n[V4+ Styles]\nFormat: Name, Italic\nStyle: Default,-1\n"
    prefix = b"7,0,Default,,0,0,0,,"
    ass = tmp_path / "ass.mkv"
    # Ordre 0 : suppression d'en-tête (frames) ; ordre 1 : zlib (frames et CodecPrivate).
    _mkv(ass, [_track(1, "S_TEXT/ASS", private=zlib.compress(header),
                      encoding=_compression(3, prefix, order=0) + _compression(0, scope=3, order=1))],
         [(0, [(_block(1, 1000, 0, zlib.compress(b"Texte")), 500)])], cues=False)
    (cue,) = read_subtitle_cues(ass, 0, run=_no_ffmpeg).cues
    assert (cue.text, cue.italic, cue.cue_id[1]) == ("Texte", True, 7)


def test_unreadable_compressed_block_falls_back_to_ffmpeg(tmp_path, probe, monkeypatch) -> None:
    film = tmp_path / "film.mkv"
    _mkv(film, [_track(1, "S_TEXT/UTF8", encoding=_compression(0))],
         [(0, [(_block(1, 0, 0, b"pas du zlib"), 100)])], cues=False)
    monkeypatch.setattr(cues_mod, "packet_times_s", lambda *_a: ([0.0], True))
    reasons: list[str] = []

    def run(command, **_kwargs):
        return subprocess.CompletedProcess(command, 0, b"1\n00:00:01,000 --> 00:00:02,000\nRepli\n", b"")

    assert read_subtitle_cues(film, 0, run=run, on_fallback=reasons.append).reader == "ffmpeg"
    assert reasons and "illisible" in reasons[0]


def test_decoded_bytes_beyond_the_shared_ceiling_fall_back_to_ffmpeg(tmp_path, probe, monkeypatch) -> None:
    """Frames zlib de 16 Mio répétées : octets décodés comptés sous le plafond partagé ; dépassement : repli FFmpeg,
    octets rendus."""
    import zlib

    from core.subtitles import store as store_mod

    store = store_mod.SubtitleTrackStore(40 * 1024 * 1024)
    monkeypatch.setattr(store_mod, "shared_store", lambda: store)
    frame = zlib.compress(b"a" * (16 * 1024 * 1024))
    film = tmp_path / "film.mkv"
    _mkv(film, [_track(1, "S_TEXT/UTF8", encoding=_compression(0))],
         [(1000 * rank, [(_block(1, 0, 0, frame), 500)]) for rank in range(3)])
    monkeypatch.setattr(cues_mod, "packet_times_s", lambda *_a: ([0.0], True))
    reasons: list[str] = []

    def run(command, **_kwargs):
        return subprocess.CompletedProcess(command, 0, b"1\n00:00:01,000 --> 00:00:02,000\nRepli\n", b"")

    for count in (3, None):  # par les Cues, puis séquentiellement
        assert read_subtitle_cues(film, 0, element_count=count, run=run, on_fallback=reasons.append).reader == "ffmpeg"
    assert len(reasons) == 2 and all("mémoire" in reason for reason in reasons) and store.used == 0
    small = tmp_path / "small.mkv"
    _mkv(small, [_track(1, "S_TEXT/UTF8", encoding=_compression(0))],
         [(1000, [(_block(1, 0, 0, zlib.compress(b"Bonjour")), 500)])])
    assert read_subtitle_cues(small, 0, element_count=1, run=_no_ffmpeg).reader == "matroska-cues"
    assert store.used == 0


def test_cancellation_is_checked_at_each_cluster_before_a_late_rare_track(tmp_path, probe) -> None:
    state, _calls = probe
    state["payload"] = {"format": {"start_time": "0", "format_name": "matroska,webm"},
                        "streams": [{"index": 0, "codec_type": "subtitle", "codec_name": "subrip"},
                                    {"index": 1, "codec_type": "subtitle", "codec_name": "subrip"}]}
    film = tmp_path / "film.mkv"
    clusters = [(index * 1000, [(_block(1, 0, 0x80, b"bruit"), None)]) for index in range(50)]
    clusters.append((60_000, [(_block(2, 0, 0x80, b"rare"), None)]))
    _mkv(film, [_track(1, "S_TEXT/UTF8"), _track(2, "S_TEXT/UTF8")], clusters, cues=False)

    class CountingEvent(threading.Event):
        checks = 0

        def is_set(self) -> bool:
            CountingEvent.checks += 1
            return CountingEvent.checks > 5

    with pytest.raises(SubtitleSyncError, match="annulée"):
        read_subtitle_cues(film, 1, cancel_event=CountingEvent(), run=_no_ffmpeg)
    assert CountingEvent.checks < 20  # arrêt dans les premiers Clusters, sans atteindre la piste rare


def test_cache_serves_the_same_track_without_reading_again(tmp_path, probe) -> None:
    from core.workflows.preparation_cache import PreparationCache

    _state, calls = probe
    film = tmp_path / "film.mkv"
    _srt_film(film)
    cache = PreparationCache()
    first = read_subtitle_cues(film, 0, element_count=3, cache=cache, run=_no_ffmpeg)
    second = read_subtitle_cues(film, 0, element_count=3, cache=cache, run=_no_ffmpeg)
    assert first == second and len(calls) == 1


def test_image_tracks_and_empty_tracks_are_refused_explicitly(tmp_path, probe) -> None:
    state, _calls = probe
    sup = tmp_path / "film.sup"
    sup.write_bytes(b"PG")
    with pytest.raises(SubtitleSyncError, match="Sous-titres image"):
        read_subtitle_cues(sup, run=_no_ffmpeg)
    pgs = tmp_path / "pgs.mkv"
    _mkv(pgs, [_track(1, "S_HDMV/PGS")], [(0, [(_block(1, 0, 0x80, b"\x16"), None)])], cues=False)
    state["payload"] = _payload(codec="hdmv_pgs_subtitle")
    with pytest.raises(SubtitleSyncError, match="Sous-titres image") as info:
        read_subtitle_cues(pgs, 0, run=_no_ffmpeg)
    assert str(info.value) == IMAGE_SUBTITLES_UNSUPPORTED
    state["payload"] = _payload()
    empty = tmp_path / "empty.mkv"
    _mkv(empty, [_track(1, "S_TEXT/UTF8")], [(0, [(_block(1, 0, 0, b"  "), 100)])], cues=False)
    with pytest.raises(SubtitleSyncError, match="Aucune réplique"):
        read_subtitle_cues(empty, 0, run=_no_ffmpeg)


def test_selectors_resolve_simple_specifiers_and_leave_others_to_ffmpeg() -> None:
    payload = {"streams": [{"index": 0, "codec_type": "video"}, {"index": 3, "codec_type": "subtitle"},
                           {"index": 5, "codec_type": "subtitle"}]}
    assert resolve_subtitle_stream(payload, 4) == 4
    assert resolve_subtitle_stream(payload, "0:7") == 7
    assert resolve_subtitle_stream(payload, "0:s:1") == 5
    assert resolve_subtitle_stream(payload, None) == 3
    assert resolve_subtitle_stream(payload, "s:2") is None
    assert resolve_subtitle_stream(payload, "0:s:m:language:eng") is None


def test_ffmpeg_specifiers_are_resolved_by_ffprobe_else_passed_unchanged(tmp_path, probe, monkeypatch) -> None:
    film = tmp_path / "film.mkv"
    _srt_film(film)
    commands: list[list[str]] = []
    # (réponse de FFprobe, flux) : refus de FFprobe = sélecteur non résoluble, confié tel quel à FFmpeg.
    selected: dict[str, tuple[bool, list[dict]]] = {"ids": (True, [{"index": 0, "codec_type": "subtitle",
                                                                    "codec_name": "subrip"}])}
    monkeypatch.setattr(cues_mod, "select_stream_probe", lambda *_args: selected["ids"])

    def run(command, **_kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, b"1\n00:00:01,000 --> 00:00:02,000\nX\n", b"")

    assert read_subtitle_cues(film, "0:s:m:language:fre", run=run).reader == "matroska"  # une piste : native
    selected["ids"] = (False, [])
    assert read_subtitle_cues(film, "0:s:m:language:eng", run=run).reader == "ffmpeg"
    command = commands[0]
    assert command[command.index("-map") + 1] == "0:s:m:language:eng" and "-copyts" not in command
    # FFprobe a lu le fichier sans flux correspondant : refus, jamais une autre piste lue par FFmpeg.
    selected["ids"] = (True, [])
    with pytest.raises(SubtitleSyncError, match="Aucun flux"):
        read_subtitle_cues(film, "0:s:m:language:ita?", run=run)


def test_scanner_extract_cues_delegates_and_historic_cues_keeps_the_old_result(tmp_path, probe) -> None:
    from core.workflows.subtitle_sync_scan import SubtitleSyncScanner

    srt = tmp_path / "film.srt"
    srt.write_text("1\n00:00:01,000 --> 00:00:02,000\n{\\an8}<i>Haut</i>\n", encoding="utf-8")
    scanner = SubtitleSyncScanner()
    (native,) = scanner.extract_cues(srt)
    (historic,) = scanner.historic_cues(srt)
    assert (native.text, native.position, native.italic) == ("Haut", "top", True)
    assert (historic.start_ms, historic.end_ms, historic.text) == (1000.0, 2000.0, "{\\an8}Haut")


# ── Relecture du lot A1 ─────────────────────────────────────────────────────────────────────────────────────────
def test_cues_into_unknown_size_clusters_fall_back_to_the_sequential_reading(tmp_path, probe) -> None:
    film = tmp_path / "film.mkv"
    _srt_film(film, unknown_size=True)  # une position pourrait désigner un bloc du Cluster suivant
    track = read_subtitle_cues(film, 0, element_count=3, run=_no_ffmpeg)
    assert track.reader == "matroska" and [c.text for c in track.cues] == ["Bonjour", "Haut", "Fin"]


def test_statistics_tags_stand_for_missing_inspection_counts(tmp_path, probe) -> None:
    film = tmp_path / "film.mkv"
    simple = _el(0x67C8, _el(0x45A3, b"NUMBER_OF_FRAMES") + _el(0x4487, b"3"))
    tags = _el(0x1254C367, _el(0x7373, _el(0x63C0, _uint(0x63C5, 1)) + simple))
    _mkv(film, [_track(1, "S_TEXT/UTF8")], [
        (1000, [(_block(1, 500, 0, b"A"), 1000)]),
        (3000, [(_block(1, 0, 0, b"B"), 1500), (_block(1, 1000, 0, b"C"), 2000)]),
    ], tags=tags)
    assert read_subtitle_cues(film, 0, run=_no_ffmpeg).reader == "matroska-cues"


def test_tracks_not_matching_ffmpeg_streams_go_to_ffmpeg(tmp_path, probe, monkeypatch) -> None:
    state, _calls = probe
    film = tmp_path / "film.mkv"
    _srt_film(film)
    # FFmpeg annonce un flux de plus (piste écartée ailleurs) : le rang du TrackEntry ne désigne plus le flux.
    state["payload"] = {**_payload(), "streams": [*_payload()["streams"],
                                                  {"index": 1, "codec_type": "subtitle", "codec_name": "subrip"}]}
    monkeypatch.setattr(cues_mod, "packet_times_s", lambda *_a: ([], True))
    reasons: list[str] = []

    def run(command, **_kwargs):
        return subprocess.CompletedProcess(command, 0, b"1\n00:00:01,000 --> 00:00:02,000\nX\n", b"")

    assert read_subtitle_cues(film, 0, run=run, on_fallback=reasons.append).reader == "ffmpeg"
    assert "correspondance" in reasons[0]


def test_explicit_zero_block_duration_is_not_a_missing_duration(tmp_path, probe) -> None:
    state, _calls = probe
    state["payload"] = _payload("0.000000")
    film = tmp_path / "film.mkv"
    _mkv(film, [_track(1, "S_TEXT/UTF8", default_duration=400_000_000)],
         [(0, [(_block(1, 100, 0, b"Nulle"), 0), (_block(1, 900, 0, b"Suivante"), 500)])], cues=False)
    assert [c.text for c in read_subtitle_cues(film, 0, run=_no_ffmpeg).cues] == ["Suivante"]


def test_position_overrides_named_reset_and_literal_braces() -> None:
    ass = ("[Script Info]\nPlayResY: 1080\n\n[V4+ Styles]\nFormat: Name, Italic, Alignment\nStyle: Default,0,2\n"
           "Style: Alt,-1,2\n\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, "
           "Text\nDialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,{\\an2\\pos(200,20)}Ancré bas, placé haut\n"
           "Dialogue: 0,0:00:03.00,0:00:04.00,Default,,0,0,0,,{\\rAlt}Style Alt\n")
    cues, _ = parse_subtitle_text(ass, ".ass", "k")
    assert [(c.position, c.italic) for c in cues] == [("top", False), ("bottom", True)]
    (srt,) = parse_subtitle_text("1\n00:00:01,000 --> 00:00:02,000\n{littéral} {\\an8}texte\n", ".srt", "k")[0]
    assert (srt.text, srt.position) == ("{littéral} texte", "top")


def test_matroska_webvtt_settings_come_from_block_addition_one_only(tmp_path, probe) -> None:
    state, _calls = probe
    state["payload"] = _payload("0.000000", "webvtt")

    def more(add_id: int, text: bytes) -> bytes:
        return _el(0xA6, _uint(0xEE, add_id) + _el(0xA5, text))

    film = tmp_path / "film.mkv"
    _mkv(film, [_track(1, "S_TEXT/WEBVTT")], [
        (0, [(_block(1, 1000, 0, b"Haut"), 500, more(2, b"line:90%") + more(1, b"line:5%\nid")),
             (_block(1, 2000, 0, b"Bas"), 500, more(2, b"line:5%"))]),
    ], cues=False)
    assert [(c.text, c.position) for c in read_subtitle_cues(film, 0, run=_no_ffmpeg).cues] == [
        ("Haut", "top"), ("Bas", "bottom")]


def test_microdvd_sub_files_are_left_to_ffmpeg(tmp_path, probe, monkeypatch) -> None:
    monkeypatch.setattr(cues_mod, "packet_times_s", lambda *_a: ([], True))
    state, _calls = probe
    state["payload"] = {"format": {"start_time": "0", "format_name": "microdvd"},
                        "streams": [{"index": 0, "codec_type": "subtitle", "codec_name": "microdvd"}]}
    sub = tmp_path / "film.sub"
    sub.write_text("{25}{50}Bonjour\n", encoding="utf-8")

    def run(command, **_kwargs):
        return subprocess.CompletedProcess(command, 0, b"1\n00:00:01,000 --> 00:00:02,000\nBonjour\n", b"")

    assert [c.text for c in read_subtitle_cues(sub, run=run).cues] == ["Bonjour"]


def test_cache_key_is_the_resolved_index_and_probe_failures_are_not_kept(tmp_path, probe, monkeypatch) -> None:
    from core.workflows.preparation_cache import PreparationCache

    monkeypatch.setattr(cues_mod, "packet_times_s", lambda *_a: ([], True))
    state, calls = probe
    film = tmp_path / "film.mkv"
    _srt_film(film)
    cache = PreparationCache()
    first = read_subtitle_cues(film, 0, element_count=3, cache=cache, run=_no_ffmpeg)
    second = read_subtitle_cues(film, "0:s:0", element_count=3, cache=cache, run=_no_ffmpeg)
    assert first == second and len(calls) == 1  # même index : même entrée, mêmes identifiants

    other = tmp_path / "other.mkv"
    _srt_film(other)
    failures = {"left": 1}
    real = cues_mod.probe_subtitle_payload

    def flaky(path, ffprobe, cancel):
        if failures["left"]:
            failures["left"] -= 1
            raise cues_mod._NativeUnavailable("sonde passagère")
        return real(path, ffprobe, cancel)

    monkeypatch.setattr(cues_mod, "probe_subtitle_payload", flaky)

    def run(command, **_kwargs):
        return subprocess.CompletedProcess(command, 0, b"1\n00:00:01,000 --> 00:00:02,000\nX\n", b"")

    assert read_subtitle_cues(other, 0, element_count=3, cache=cache, run=run).reader == "ffmpeg"
    assert read_subtitle_cues(other, 0, element_count=3, cache=cache, run=_no_ffmpeg).reader == "matroska-cues"


def test_ranks_follow_the_physical_order_on_both_reading_paths(tmp_path, probe) -> None:
    film = tmp_path / "film.mkv"
    _mkv(film, [_track(1, "S_TEXT/UTF8")], [
        (3000, [(_block(1, 0, 0, b"Tardif"), 500)]),
        (1000, [(_block(1, 0, 0, "Précoce".encode()), 500)]),
    ])
    indexed = read_subtitle_cues(film, 0, element_count=2, run=_no_ffmpeg)
    sequential = read_subtitle_cues(film, 0, run=_no_ffmpeg)
    assert indexed.reader == "matroska-cues" and sequential.reader == "matroska"
    for track in (indexed, sequential):
        assert [(c.text, c.cue_id[1]) for c in track.cues] == [("Précoce", 1), ("Tardif", 0)]


def test_linear_metadata_walk_checks_cancellation_at_each_cluster(tmp_path) -> None:
    from core.matroska.reader import MatroskaReader

    film = tmp_path / "film.mkv"
    _mkv(film, [_track(1, "S_TEXT/UTF8")], [(index * 1000, [(_block(1, 0, 0x80, b"x"), None)])
                                             for index in range(10)], cues=False)
    reader = MatroskaReader(film)
    seen: list[int] = []
    reader.on_cluster = lambda: seen.append(1)
    list(reader.top_level())
    assert len(seen) == 10


def test_historic_scan_feeds_both_branches_with_the_historic_reader(monkeypatch) -> None:
    from core.workflows import audio_sync_scan, subtitle_sync_scan
    from core.workflows.subtitle_sync_scan import SubtitleCue, SubtitleSyncScanner

    scanner = SubtitleSyncScanner()
    used: list[str] = []
    cues = [SubtitleCue(1000.0 + i * 4000.0, 2500.0 + i * 4000.0, f"r{i}") for i in range(40)]
    monkeypatch.setattr(scanner, "historic_cues", lambda path, index=None: used.append("historic") or cues)
    monkeypatch.setattr(scanner, "extract_cues", lambda *_a, **_k: pytest.fail("lecteur natif dans scan"))
    assert scanner.historic_scan(Path("r.mkv"), 0, Path("t.mkv"), 0, detect_cuts=False).segments[0].shift_ms == 0
    assert used == ["historic", "historic"]
    # Branche acoustique (référence audio) : même lecteur historique pour la cible, résultat de la corrélation.
    monkeypatch.setattr(audio_sync_scan.AudioSyncScanner, "duration", lambda _self, _track: 60.0)
    monkeypatch.setattr(audio_sync_scan.AudioSyncScanner, "samples", lambda _self, _track, _start, _dur: [0.0])
    seen: list[list] = []
    monkeypatch.setattr(scanner, "correlate_audio_and_cues",
                        lambda samples, target, **_kw: seen.append(target) or (120.0, 0.9))
    used.clear()
    assert scanner.historic_scan(Path("a.mkv"), 1, Path("t.mkv"), 0, is_ref_sub=False).segments[0].shift_ms == 120
    assert used == ["historic"] and seen == [cues]
    # Mesure (acoustique) : même lecteur historique pour la cible, résultat inchangé.
    used.clear()
    seen.clear()
    monkeypatch.setattr(subtitle_sync_scan, "read_subtitle_cues",
                        lambda *_a, **_k: pytest.fail("lecteur natif (acoustique)"))
    measurement = scanner.measure(Path("a.mkv"), 1, Path("t.mkv"), 0, is_ref_sub=False)
    assert measurement.method == "acoustic" and measurement.calibration.segments[0].shift_ms == 120
    assert used == ["historic"] and seen == [cues] and measurement.confidence == pytest.approx(0.9)


def test_optional_selector_suffix_is_resolved_and_dropped_for_ffmpeg(tmp_path, probe, monkeypatch) -> None:
    film = tmp_path / "film.mkv"
    _srt_film(film)
    assert read_subtitle_cues(film, "0:s:0?", element_count=3, run=_no_ffmpeg).reader == "matroska-cues"
    state, _calls = probe
    state["payload"] = {"format": {"start_time": "0", "format_name": "matroska,webm"}, "streams": []}
    monkeypatch.setattr(cues_mod, "select_stream_probe", lambda *_a: (False, []))  # sélecteur refusé par FFprobe
    commands: list[list[str]] = []

    def run(command, **_kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, b"1\n00:00:01,000 --> 00:00:02,000\nX\n", b"")

    other = tmp_path / "other.mkv"
    _srt_film(other)
    read_subtitle_cues(other, "0:s:5?", run=run)
    # Sans « ? » : un flux absent fait échouer FFmpeg, qui ne lit jamais une autre piste à sa place.
    assert commands[0][commands[0].index("-map") + 1] == "0:s:5"


def test_fallback_base_comes_from_the_ffmpeg_stream_first_packet(tmp_path, probe, monkeypatch) -> None:
    state, _calls = probe
    film = tmp_path / "film.mkv"
    _srt_film(film)
    # Piste écartée par FFmpeg : correspondance rompue, mais la base vient du flux FFmpeg lui-même.
    state["payload"] = {"format": {"start_time": "2.000000", "format_name": "matroska,webm"},
                        "streams": [{"index": 0, "codec_type": "subtitle", "codec_name": "subrip",
                                     "start_time": "2.000000"},
                                    {"index": 1, "codec_type": "subtitle", "codec_name": "subrip"}]}
    monkeypatch.setattr(cues_mod, "packet_times_s", lambda *_a: ([0.1, 4.0], True))
    commands: list[list[str]] = []

    def run(command, **_kwargs):
        commands.append(command)  # -copyts sur la base 0,1 s : brut 0,1 s → 0, brut 4 s → 3,9 s
        return subprocess.CompletedProcess(command, 0, b"1\n00:00:00,000 --> 00:00:00,800\nA\n\n"
                                           b"2\n00:00:03,900 --> 00:00:04,900\nB\n", b"")

    track = read_subtitle_cues(film, 0, run=run)
    assert [(round(c.start_ms), round(c.end_ms)) for c in track.cues] == [(-1900, -1100), (2000, 3000)]
    assert commands[0][commands[0].index("-itsoffset") + 1].startswith("-0.1")


def test_cover_pictures_do_not_break_the_track_correspondence(tmp_path, probe) -> None:
    state, _calls = probe
    film = tmp_path / "film.mkv"
    _srt_film(film)
    state["payload"] = {**_payload(), "streams": [*_payload()["streams"],
                                                  {"index": 1, "codec_type": "video", "codec_name": "png",
                                                   "disposition": {"attached_pic": 1}}]}
    assert read_subtitle_cues(film, 0, element_count=3, run=_no_ffmpeg).reader == "matroska-cues"


def test_empty_ffmpeg_reading_after_a_failed_probe_is_refused(tmp_path, monkeypatch) -> None:
    def failing(*_args):
        raise cues_mod._NativeUnavailable("sonde")

    monkeypatch.setattr(cues_mod, "probe_subtitle_payload", failing)
    film = tmp_path / "film.mkv"
    film.write_bytes(b"x")
    with pytest.raises(SubtitleSyncError, match="Aucune réplique"):
        read_subtitle_cues(film, 0, run=lambda command, **_k: subprocess.CompletedProcess(command, 0, b"", b""))


def test_uncertain_fallback_base_is_not_cached(tmp_path, probe, monkeypatch) -> None:
    from core.workflows.preparation_cache import PreparationCache

    film = tmp_path / "film.mp4"
    film.write_bytes(b"x")

    def unavailable(*_args):
        raise cues_mod._NativeUnavailable("relevé impossible")

    monkeypatch.setattr(cues_mod, "packet_times_s", unavailable)
    runs: list[int] = []

    def run(command, **_kwargs):
        runs.append(1)
        return subprocess.CompletedProcess(command, 0, b"1\n00:00:01,000 --> 00:00:02,000\nX\n", b"")

    cache = PreparationCache()
    read_subtitle_cues(film, 0, cache=cache, run=run)
    read_subtitle_cues(film, 0, cache=cache, run=run)
    assert len(runs) == 2


def test_play_res_y_alone_places_pos_overrides() -> None:
    text = ("[Script Info]\nPlayResY: 1080\n\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, "
            "MarginV, Effect, Text\nDialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,{\\an8\\pos(200,200)}Haut\n")
    (cue,), canvas = parse_subtitle_text(text, ".ass", "k")
    assert cue.position == "top" and canvas is None


def test_track_correspondence_check_is_cancellable(tmp_path) -> None:
    film = tmp_path / "film.mkv"
    _mkv(film, [_track(1, "S_TEXT/UTF8")], [(index * 1000, [(_block(1, 0, 0x80, b"x"), None)])
                                             for index in range(10)], cues=False, tracks_last=True)
    cancel = threading.Event()
    cancel.set()
    # Sans SeekHead ni métadonnées avant les Clusters, l'en-tête est cherché par parcours linéaire.
    with pytest.raises(SubtitleSyncError, match="annulée"):
        cues_mod._tracks_match_streams(film, {"streams": []}, cancel)


def test_out_of_order_packets_give_a_warning_and_are_not_cached(tmp_path, probe, monkeypatch) -> None:
    from core.workflows.preparation_cache import PreparationCache

    film = tmp_path / "film.mp4"
    film.write_bytes(b"x")
    monkeypatch.setattr(cues_mod, "packet_times_s", lambda *_a: ([4.0, 0.1], True))
    runs: list[list[str]] = []

    def run(command, **_kwargs):
        runs.append(command)
        return subprocess.CompletedProcess(command, 0, b"1\n00:00:01,000 --> 00:00:02,000\nX\n", b"")

    cache = PreparationCache()
    track = read_subtitle_cues(film, 0, cache=cache, run=run)
    assert any("hors ordre" in warning for warning in track.warnings)
    assert runs[0][runs[0].index("-itsoffset") + 1].startswith("-0.1")  # base : plus petit instant
    read_subtitle_cues(film, 0, cache=cache, run=run)
    assert len(runs) == 2


def test_optional_index_absent_from_the_probe_is_refused(tmp_path, probe) -> None:
    """Index absent des flux sondés : refus (FFmpeg ignorerait « ? » et lirait une autre piste)."""
    film = tmp_path / "film.mkv"
    _srt_film(film)
    with pytest.raises(SubtitleSyncError, match="Aucun flux"):
        read_subtitle_cues(film, "0:5?", run=_no_ffmpeg)


def test_undated_packets_keep_the_dated_minimum_and_flag_the_times(tmp_path, probe, monkeypatch) -> None:
    monkeypatch.setattr(cues_mod, "_probe_json", lambda *_a, **_k: {
        "packets": [{"pts_time": "4.0"}, {"pts_time": "3.8"}, {}, {"pts_time": "6.0"}]})
    assert cues_mod.packet_times_s(tmp_path / "film.mp4", 0, "ffprobe", None) == ([4.0, 3.8, 6.0], False)
    state, _calls = probe
    state["payload"] = _payload("2.000000")
    film = tmp_path / "film.mp4"
    film.write_bytes(b"x")
    monkeypatch.setattr(cues_mod, "packet_times_s", lambda *_a: ([0.1, 6.0], False))
    commands: list[list[str]] = []

    def run(command, **_kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, b"1\n00:00:00,000 --> 00:00:00,800\nA\n", b"")

    track = read_subtitle_cues(film, 0, run=run)
    assert round(track.cues[0].start_ms) == -1900  # minimum daté gardé : aucune avance de toute la piste
    assert cues_mod.UNDATED_PACKETS_WARNING in track.warnings
