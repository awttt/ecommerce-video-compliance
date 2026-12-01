from pathlib import Path

from app.core.origin import consume_drop_records, expand_import_paths, remember_origin


def test_remember_origin_keeps_the_matching_file_outside_data(tmp_path, monkeypatch):
    monkeypatch.setenv("EVC_DATA_DIR", str(tmp_path / "data"))
    from app.paths import reset_paths_cache

    reset_paths_cache()
    original = tmp_path / "导入" / "片子.mp4"
    original.parent.mkdir()
    original.write_bytes(b"x")
    assert remember_origin("片子.mp4", str(original)) == str(original.resolve())
    assert remember_origin("另一段.mp4", str(original)) == ""
    inside = tmp_path / "data" / "videos" / "job" / "片子.mp4"
    inside.parent.mkdir(parents=True)
    inside.write_bytes(b"x")
    assert remember_origin("片子.mp4", str(inside)) == ""
    assert remember_origin("片子.mp4", "") == ""


def test_expand_import_paths_walks_a_folder_and_skips_hidden(tmp_path, monkeypatch):
    monkeypatch.setenv("EVC_DATA_DIR", str(tmp_path / "data"))
    from app.paths import reset_paths_cache

    reset_paths_cache()
    root = tmp_path / "素材"
    nested = root / "子目录"
    nested.mkdir(parents=True)
    (root / "封面.mp4").write_bytes(b"a")
    (nested / "口播.mov").write_bytes(b"b")
    (root / ".hidden.mp4").write_bytes(b"c")
    (root / "说明.txt").write_bytes(b"d")
    (root / "__MACOSX").mkdir()
    (root / "__MACOSX" / "封面.mp4").write_bytes(b"e")
    found, error = expand_import_paths([str(root), str(root / "封面.mp4")])
    assert error == ""
    assert {label for _path, label in found} == {"素材/封面.mp4", "素材/子目录/口播.mov"}
    assert len(found) == 2


def test_consume_drop_records_normalizes_file_urls(tmp_path):
    video = tmp_path / "片子.mp4"
    video.write_bytes(b"x")
    folder = tmp_path / "素材"
    folder.mkdir()
    records = [
        ("片子.mp4", video.as_uri()),
        ("素材", str(folder)),
        ("gone.mp4", str(tmp_path / "gone.mp4")),
    ]
    found = consume_drop_records(records)
    assert found == [
        {"path": str(video), "kind": "file"},
        {"path": str(folder), "kind": "dir"},
    ]
