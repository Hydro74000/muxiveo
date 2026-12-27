from __future__ import annotations

from pathlib import Path
from typing import Any


from core.workflows.encode.models import EncodeConfig, EncodeError, QualityMode, VideoEncodeSettings
from core.workflows.encode.runtime.attachment_preparation import (
    AttachmentPreparationService,
    AttachmentPreparationServiceCallbacks,
)


def _make_config(source: Path, output: Path, **kwargs) -> EncodeConfig:
    config = EncodeConfig(
        source=source,
        output=output,
        video=kwargs.pop(
            "video",
            VideoEncodeSettings(codec="libx265", quality_mode=QualityMode.BITRATE, bitrate_kbps=8_000),
        ),
    )
    for key, value in kwargs.items():
        setattr(config, key, value)
    return config


def test_attachment_preparation_service_materializes_all_selected_attachments(tmp_path):
    src = tmp_path / "src.mkv"
    src.touch()
    font = tmp_path / "font.ttf"
    extracted: list[tuple[Path, int, Path]] = []
    cfg = _make_config(
        src,
        tmp_path / "out.mkv",
        attachment_streams=[(src, 5), (src, 6)],
        extra_attachments=[font],
    )

    def _extract_attached_pic(source: Path, stream_idx: int, dest: Path, _signals: Any) -> None:
        extracted.append((source, stream_idx, dest))
        dest.write_bytes(b"img")

    def _extract_attachment_data(source: Path, stream_idx: int, dest: Path, _signals: Any) -> None:
        extracted.append((source, stream_idx, dest))
        dest.write_bytes(b"font")

    service = AttachmentPreparationService(
        AttachmentPreparationServiceCallbacks(
            check_cancelled=lambda _signals: None,
            describe_attachment_stream=lambda _source, stream_idx: (
                {"is_attached_pic": True, "filename": "cover.png", "mimetype": "image/png"}
                if stream_idx == 5
                else {"is_attached_pic": False, "filename": "font.ttf", "mimetype": "font/ttf"}
            ),
            attachment_filename=lambda meta, _stream_idx: str(meta["filename"]),
                unique_attachment_path=lambda tmp_dir, filename: tmp_dir / filename,
                extract_attached_pic=_extract_attached_pic,
                extract_attachment_data=_extract_attachment_data,
        )
    )

    prepared, cleanup_dir = service.prepare(cfg, work_dir=tmp_path)

    assert cleanup_dir is not None
    assert prepared.attachment_streams == []
    assert prepared.extra_attachments[0].name == "cover.png"
    assert prepared.extra_attachments[1].name == "font.ttf"
    assert prepared.extra_attachments[2] == font
    assert extracted == [
        (src, 5, Path(cleanup_dir) / "cover.png"),
        (src, 6, Path(cleanup_dir) / "font.ttf"),
    ]
    assert (Path(cleanup_dir) / "cover.png").exists()


def test_extract_attachment_data_uses_dump_attachment_and_rejects_empty(tmp_path):
    """``-f data`` produit un fichier vide (payload en extradata) : dump_attachment requis."""
    import pytest as _pytest

    from core.workflows.encode.runtime.attachment_preparation import extract_attachment_data

    dest = tmp_path / "font.ttf"
    commands: list[list[str]] = []

    def run_cmd(cmd, _label, _signals):
        commands.append(cmd)
        dest.write_bytes(b"TTF")

    extract_attachment_data(
        tmp_path / "src.mkv", 5, dest, ffmpeg_bin="ffmpeg", ffmpeg_thread_args=lambda: [],
        check_cancelled=lambda _s: None, log_info=lambda _m: None, run_cmd=run_cmd,
    )
    assert commands[0][3:5] == ["-dump_attachment:5", str(dest)]
    assert "data" not in commands[0]

    with _pytest.raises(EncodeError, match="vide"):
        extract_attachment_data(
            tmp_path / "src.mkv", 5, dest, ffmpeg_bin="ffmpeg", ffmpeg_thread_args=lambda: [],
            check_cancelled=lambda _s: None, log_info=lambda _m: None,
            run_cmd=lambda cmd, _l, _s: dest.write_bytes(b""),
        )
