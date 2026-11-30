"""成片下载：只复制本任务的 clean.mp4，并写到用户选中的文件夹。"""

from pathlib import Path

from app.core.output_save import download_name, rendered_output_file, save_rendered_video

JOB_ID = "b" * 32


def _source(tmp_path: Path) -> Path:
    folder = tmp_path / "videos" / JOB_ID
    folder.mkdir(parents=True)
    path = folder / "clean.mp4"
    path.write_bytes(b"clean-video")
    return path


def test_download_name_keeps_the_stem_and_forces_mp4():
    assert download_name(r"..\目录\价格 演示.mov") == "价格 演示_成片.mp4"
    assert download_name("") == "成片.mp4"


def test_rendered_file_rejects_anything_except_this_jobs_clean_video(tmp_path: Path):
    source = _source(tmp_path)
    root = source.parent
    assert rendered_output_file(JOB_ID, str(source), root) == source.resolve()
    other = root / "preview.mp4"
    other.write_bytes(b"preview")
    assert rendered_output_file(JOB_ID, str(other), root) is None
    assert rendered_output_file(JOB_ID, str(tmp_path / "clean.mp4"), root) is None
    assert rendered_output_file("not-an-id", str(source), root) is None


def test_save_copies_into_the_chosen_folder(tmp_path: Path):
    source = _source(tmp_path)
    chosen = tmp_path / "导出"
    chosen.mkdir()

    result = save_rendered_video(
        source,
        "价格 演示.mp4",
        choose_folder=lambda: str(chosen),
        blocked_roots=(tmp_path / "videos",),
    )

    assert result["ok"] is True
    assert result["cancelled"] is False
    assert result["filename"] == "价格 演示_成片.mp4"
    assert (chosen / result["filename"]).read_bytes() == b"clean-video"
    assert source.read_bytes() == b"clean-video"


def test_cancel_writes_nothing(tmp_path: Path):
    source = _source(tmp_path)
    chosen = tmp_path / "导出"
    chosen.mkdir()

    for choice in (None, "", (), []):
        result = save_rendered_video(source, "价格.mp4", choose_folder=lambda: choice)
        assert result["cancelled"] is True
        assert result["ok"] is False
        assert list(chosen.iterdir()) == []


def test_existing_name_gets_a_second_file(tmp_path: Path):
    source = _source(tmp_path)
    chosen = tmp_path / "导出"
    chosen.mkdir()
    (chosen / "价格_成片.mp4").write_bytes(b"old")

    result = save_rendered_video(source, "价格.mp4", choose_folder=lambda: (str(chosen),))

    assert result["filename"] == "价格_成片 2.mp4"
    assert (chosen / "价格_成片 2.mp4").read_bytes() == b"clean-video"
    assert (chosen / "价格_成片.mp4").read_bytes() == b"old"


def test_data_directory_is_refused_before_copy(tmp_path: Path):
    source = _source(tmp_path)
    target = tmp_path / "videos" / "elsewhere"
    target.mkdir()

    result = save_rendered_video(
        source,
        "价格.mp4",
        choose_folder=lambda: str(target),
        blocked_roots=(tmp_path / "videos",),
    )

    assert result["ok"] is False
    assert result["message"] == "不能保存到程序数据目录"
    assert list(target.iterdir()) == []


def test_relative_or_missing_folder_is_rejected(tmp_path: Path):
    source = _source(tmp_path)
    missing = tmp_path / "没有这个文件夹"

    relative = save_rendered_video(source, "价格.mp4", choose_folder=lambda: "相对路径")
    absent = save_rendered_video(source, "价格.mp4", choose_folder=lambda: str(missing))

    assert relative["message"] == "保存位置无效"
    assert absent["message"] == "保存位置无效"


def test_dialog_failure_does_not_write(tmp_path: Path):
    source = _source(tmp_path)

    def choose() -> str:
        raise RuntimeError("窗口还没准备好")

    result = save_rendered_video(source, "价格.mp4", choose_folder=choose)
    assert result["ok"] is False
    assert result["message"] == "保存对话框没有打开"


def test_empty_source_does_not_open_a_dialog(tmp_path: Path):
    empty = tmp_path / "clean.mp4"
    empty.write_bytes(b"")

    def choose() -> str:
        raise AssertionError("dialog opened")

    result = save_rendered_video(empty, "价格.mp4", choose_folder=choose)
    assert result["message"] == "还没有成片"
