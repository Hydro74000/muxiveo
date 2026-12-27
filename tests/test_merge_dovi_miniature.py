"""Merge DoVi sans copie des images : outils lancés sur des miniatures, vraies tranches de Film 1 dans la sortie."""
from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest

import core.workflows.merge_dovi as merge_module
from core.dovi_profile_detector import DoviSubProfile
from core.matroska.hevc.miniature import RestoredReader, SliceSource, write_annexb_miniature
from core.matroska.assembly import MatroskaAssemblyPlan
from core.matroska.reader import MatroskaReader
from core.workflows.encode.runtime.dovi_p7_router import P7RoutingDecision
from core.workflows.merge_dovi import HDRFlags, MergeDoviWorkflow, WorkflowError, _WorkflowPaths
from tests.test_matroska_miniature import Picture, _nal, _nals, _pictures, _track, _write

pytestmark = pytest.mark.usefixtures("french_messages")

DOVI = HDRFlags(has_dovi=True, has_hdr10plus=False)
BOTH = HDRFlags(has_dovi=True, has_hdr10plus=True)
P7 = P7RoutingDecision(conversion_needed=True, sub_profile=DoviSubProfile.P7_FEL, convert_mode="2", reason="")


def _annexb(pictures: list[Picture]) -> bytes:
    return b"".join(b"\0\0\0\1" + nal for picture in pictures for nal in picture)


def _paths(tmp_path: Path, film1: Path) -> _WorkflowPaths:
    for name in ("work", "output"):
        (tmp_path / name).mkdir(exist_ok=True)
    return _WorkflowPaths.from_config(tmp_path / "work", tmp_path / "output", film1, "out")


def _source(cmd: list[str]) -> Path:
    """Fichier lu par la commande (hdr10plus_tool : argument de ``extract``)."""
    return Path(cmd[cmd.index("-i") + 1] if "-i" in cmd else cmd[2])


def _tools(wf: MergeDoviWorkflow, *, canonical: Path | None = None, unreadable: Path | None = None) -> list[list[str]]:
    """FFmpeg (copie Annex B, copie MKV) et outils de métadonnées simulés ; ``unreadable`` : refusé par les outils."""
    calls: list[list[str]] = []

    def run(cmd, *_a, **_k):
        cmd = [str(part) for part in cmd]
        calls.append(cmd)
        source, output = _source(cmd), Path(cmd[-1])
        if "hevc" == output.suffix[1:]:
            output.write_bytes(_annexb([_nals(block.payload) for block in MatroskaReader(source).blocks()]))
        elif output.suffix == ".mkv":
            assert canonical is not None
            output.write_bytes(canonical.read_bytes())
        else:
            if source == unreadable:
                raise RuntimeError("Tracks introuvable")
            output.write_bytes(source.read_bytes())
        return ""

    cast(Any, wf)._run_cmd = run
    cast(Any, wf)._run_raw = run
    return calls


def _split(stream: Path) -> list[Picture]:
    pictures: list[Picture] = []
    for nal in stream.read_bytes().split(b"\0\0\0\1")[1:]:
        if nal[0] >> 1 == 35:
            pictures.append([])
        pictures[-1].append(nal)
    return pictures


def _wrapped(tmp_path: Path, paths: _WorkflowPaths) -> list[Picture]:
    """Flux des outils remis en MKV, relu avec les tranches retenues par le workflow."""
    assert paths.slices is not None
    reader = RestoredReader(_write(tmp_path / "wrapped.mkv", _split(paths.film1_hevc_input)), paths.slices)
    return [_nals(block.payload) for block in reader.blocks()]


def test_matroska_film1_is_never_copied(tmp_path):
    film1 = _write(tmp_path / "film1.mkv", _pictures())
    wf, paths = MergeDoviWorkflow(), _paths(tmp_path, film1)
    _tools(wf)
    wf._step_extract_hevc(film1, film1, paths, HDRFlags(False, False), None)
    assert paths.slices == SliceSource(film1, 0)
    assert paths.film1_hevc_input == paths.film1_miniature
    assert [p.name for p in paths.work_dir.iterdir()] == [paths.film1_miniature.name]
    assert paths.film1_miniature.stat().st_size < 2000
    assert _wrapped(tmp_path, paths) == _pictures()


def test_raw_film1_is_read_in_place(tmp_path):
    film1 = tmp_path / "film1.hevc"
    film1.write_bytes(_annexb(_pictures()))
    wf, paths = MergeDoviWorkflow(), _paths(tmp_path, film1)
    calls = _tools(wf)
    wf._step_extract_hevc(film1, film1, paths, HDRFlags(False, False), None)
    assert not calls and paths.slices == SliceSource(film1)
    assert _wrapped(tmp_path, paths) == _pictures()


def test_other_container_is_copied_to_matroska_once(tmp_path):
    """La copie MKV d'un MP4 sert à l'injection puis à l'assemblage : une écriture au lieu de deux."""
    film1 = tmp_path / "film1.mp4"
    film1.write_bytes(b"mp4")
    wf, paths = MergeDoviWorkflow(), _paths(tmp_path, film1)
    calls = _tools(wf, canonical=_write(tmp_path / "canonical.mkv", _pictures()))
    wf._step_extract_hevc(film1, film1, paths, HDRFlags(False, False), None)
    assert wf._canonical_mkv(film1, paths, merge_module.WorkflowStep.REMUX) == paths.film1_canonical
    copies = [cmd for cmd in calls if str(film1) in cmd]
    assert len(copies) == 1
    # MP4 Dolby Vision étiqueté dvh1 : refusé par FFmpeg en MKV sans étiquette de remplacement.
    assert "hvc1" in copies[0]
    assert paths.slices == SliceSource(paths.film1_canonical, 0)
    assert not list(paths.work_dir.glob("*.partial.mkv"))
    assert _wrapped(tmp_path, paths) == _pictures()


def test_track_without_length_prefixes_is_extracted_in_full(tmp_path):
    film1 = _write(tmp_path / "film1.mkv", _pictures(), tracks=(_track(private=b""),))
    wf, paths = MergeDoviWorkflow(), _paths(tmp_path, film1)
    _tools(wf)

    def extract(_source, dest, _emit):
        dest.write_bytes(_annexb(_pictures()))

    cast(Any, wf)._extract_hevc = extract
    wf._step_extract_hevc(film1, film1, paths, HDRFlags(False, False), None)
    assert paths.slices == SliceSource(paths.film1_hevc)
    assert _wrapped(tmp_path, paths) == _pictures()


def _reduced(monkeypatch, tmp_path: Path, pictures: list[Picture], *, code: int = 0) -> None:
    """FFmpeg simulé par ``cat`` : la vidéo de Film 2 passe par un tube."""
    raw = tmp_path / "stream.bin"
    raw.write_bytes(_annexb(pictures))
    def command(_ffmpeg, _source, stream, *_a):
        assert stream == "v:0"  # première vidéo, même rangée après l'audio
        return ["sh", "-c", 'cat "$1"; exit "$2"', "sh", str(raw), str(code)]

    monkeypatch.setattr(merge_module, "annexb_command", command)


@pytest.mark.parametrize("flags", [DOVI, BOTH])
def test_film2_container_unknown_to_the_tools_is_reduced(tmp_path, monkeypatch, flags):
    """Film 2 en MP4 : miniature reçue par un tube, avec tous ses RPU."""
    pictures = [[*p, _nal(62, bytes([0x19, i + 1]) * 40)] for i, p in enumerate(_pictures())]
    film1, film2 = _write(tmp_path / "film1.mkv", _pictures()), tmp_path / "film2.mp4"
    film2.write_bytes(b"mp4")
    wf, paths = MergeDoviWorkflow(), _paths(tmp_path, film1)
    calls = _tools(wf)
    cast(Any, wf)._prepare_film1 = lambda *_a: None
    _reduced(monkeypatch, tmp_path, pictures)
    wf._step_extract_hevc(film1, film2, paths, flags, None)
    data = paths.film2_hevc.read_bytes()
    assert len(data) < 4000 and all(b"\0\0\0\1" + p[-1] in data for p in pictures)
    wf._step_extract_metadata(film2, paths, flags, None)
    assert {_source(cmd) for cmd in calls} == {paths.film2_hevc}
    assert len(calls) == 1 + flags.has_hdr10plus


@pytest.mark.parametrize(("pictures", "code"), [([], 0), (_pictures(), 1)], ids=["vide", "échec"])
def test_unreadable_film2_is_refused(tmp_path, monkeypatch, pictures, code):
    film2 = tmp_path / "film2.mp4"
    film2.write_bytes(b"mp4")
    wf, paths = MergeDoviWorkflow(), _paths(tmp_path, tmp_path / "film1.mkv")
    cast(Any, wf)._prepare_film1 = lambda *_a: None
    _reduced(monkeypatch, tmp_path, pictures, code=code)
    with pytest.raises(WorkflowError, match="Lecture de film2.mp4 échouée"):
        wf._step_extract_hevc(film2, film2, paths, DOVI, None)
    assert not paths.film2_hevc.exists()  # le second extracteur ne lit jamais une miniature incomplète


@pytest.mark.parametrize("converted", [True, False])
def test_matroska_film2_falls_back_to_ffmpeg_when_the_tools_cannot_read_it(tmp_path, monkeypatch, converted):
    film2 = _write(tmp_path / "film2.mkv", _pictures())
    wf, paths = MergeDoviWorkflow(), _paths(tmp_path, tmp_path / "film1.mkv")
    calls = _tools(wf, unreadable=film2)
    _reduced(monkeypatch, tmp_path, _pictures())
    if converted:
        wf._step_convert_dovi(film2, paths, P7)
        # Conversion à l'extraction du RPU : la vidéo de Film 2 n'est pas réécrite.
        assert [cmd[1:4] for cmd in calls] == [["-m", "2", "extract-rpu"]] * 2
    else:
        wf._step_extract_metadata(film2, paths, DOVI, None)
    assert [_source(cmd) for cmd in calls] == [film2, paths.film2_hevc]
    assert paths.film2_rpu.exists()


def test_converted_rpu_is_not_extracted_again(tmp_path):
    film2 = _write(tmp_path / "film2.mkv", _pictures())
    wf, paths = MergeDoviWorkflow(), _paths(tmp_path, tmp_path / "film1.mkv")
    calls = _tools(wf)
    wf._step_convert_dovi(film2, paths, P7)
    wf._step_extract_metadata(film2, paths, BOTH, P7)
    assert [Path(cmd[-1]).name for cmd in calls] == [paths.film2_rpu.name, paths.film2_hdr10plus.name]


def test_final_assembly_reads_the_slices_of_film1(tmp_path):
    """Assemblage final : la vidéo vient de la miniature, les images de Film 1 ; outil infidèle → échec."""
    film1 = _write(tmp_path / "film1.mkv", _pictures())
    (tmp_path / "film1.hevc").write_bytes(_annexb(_pictures()))
    write_annexb_miniature(tmp_path / "film1.hevc", tmp_path / "mini.hevc")
    wrapped = _write(tmp_path / "wrapped.mkv", _split(tmp_path / "mini.hevc")[:-1])
    reader = RestoredReader(wrapped, SliceSource(film1, 0))
    with pytest.raises(Exception, match="plus d'images"):
        list(reader.blocks())
    seen: dict = {}
    wf = MergeDoviWorkflow()

    def compile_plan(plan, *, readers):
        seen.update(readers)
        raise RuntimeError("arrêt")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(merge_module, "compile_assembly_plan", compile_plan)
        with pytest.raises(RuntimeError, match="arrêt"):
            wf._assemble_final_mkv(MatroskaAssemblyPlan(output=tmp_path / "out.mkv", ordered_tracks=()), None,
                                   readers={wrapped: reader})
    assert seen == {wrapped: reader}


def test_cancellation_stops_the_preparation(tmp_path):
    film1 = tmp_path / "film1.hevc"
    film1.write_bytes(_annexb(_pictures(200)))
    wf, paths = MergeDoviWorkflow(), _paths(tmp_path, film1)
    wf._cancelled = True
    with pytest.raises(merge_module._CancelledError):
        wf._step_extract_hevc(film1, film1, paths, HDRFlags(False, False), None)
