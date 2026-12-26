from pathlib import Path

import pytest

from ptmanager.config import AppConfig, HardlinkConfig, HardlinkRule
from ptmanager.fsutil import LinkError, place_link, preview_link
from ptmanager.hardlink import HardlinkService

from helpers import FakeQB, add_completed, write_file


def _config(tmp_path: Path, dest: Path) -> AppConfig:
    return AppConfig(
        data_dir=str(tmp_path / "data"),
        hardlink=HardlinkConfig(
            rules=[HardlinkRule(categories=["movies"], dest=str(dest))],
            exclude=["*sample*"],
        ),
    )


def test_hardlink_creates_same_inode_and_second_run_is_idempotent(tmp_path):
    save = tmp_path / "down"
    dest = tmp_path / "library"
    dest.mkdir()
    src = write_file(save, "Movie/a.mkv", 8)
    write_file(save, "Movie/sample.mkv", 4)
    fake = FakeQB()
    add_completed(fake, "abc", "Movie", "movies", save, [("Movie/a.mkv", 8), ("Movie/sample.mkv", 4)])
    service = HardlinkService(_config(tmp_path, dest))

    first = service.run(fake)
    linked = dest / "Movie" / "a.mkv"
    assert linked.stat().st_ino == src.stat().st_ino
    assert not (dest / "Movie" / "sample.mkv").exists()
    assert any("新建 1" in item.message for item in first)

    second = service.run(fake)
    assert any("新建 0" in item.message and "已存在 1" in item.message for item in second)
    assert linked.stat().st_ino == src.stat().st_ino


def test_dry_run_and_missing_root_do_not_create_directories(tmp_path):
    save = tmp_path / "down"
    write_file(save, "Movie/a.mkv", 4)
    fake = FakeQB()
    add_completed(fake, "abc", "Movie", "movies", save, [("Movie/a.mkv", 4)])
    dest = tmp_path / "library"
    dest.mkdir()
    preview = HardlinkService(_config(tmp_path, dest)).run(fake, dry_run=True)
    assert any("将新建 1" in item.message for item in preview)
    assert not (dest / "Movie").exists()

    missing = tmp_path / "not-mounted"
    result = HardlinkService(_config(tmp_path, missing)).run(fake)
    assert not missing.exists()
    assert any("目标目录不存在" in item.message for item in result)


def test_conflict_and_reseed_tag_are_left_alone(tmp_path):
    save = tmp_path / "down"
    dest = tmp_path / "library"
    dest.mkdir()
    src = write_file(save, "Movie/a.mkv", 6)
    other = write_file(save, "Other/Movie/a.mkv", 6)
    other.write_bytes(b"yyyyyy")
    fake = FakeQB()
    add_completed(fake, "one", "Movie", "movies", save, [("Movie/a.mkv", 6)])
    add_completed(fake, "two", "Other", "movies", save / "Other", [("Movie/a.mkv", 6)])
    fake.torrents_data.append(
        {
            "hash": "reseed",
            "name": "Reseed",
            "progress": 1,
            "state": "uploading",
            "save_path": str(save),
            "category": "movies",
            "tags": "ptmanager-reseed",
            "size": 6,
        }
    )
    fake.files_data["reseed"] = [{"name": "Movie/extra.mkv", "size": 6, "progress": 1}]
    write_file(save, "Movie/extra.mkv", 6)

    result = HardlinkService(_config(tmp_path, dest)).run(fake)
    linked = dest / "Movie" / "a.mkv"
    assert linked.stat().st_ino == src.stat().st_ino
    assert linked.stat().st_ino != other.stat().st_ino
    assert any("目标已存在" in item.message for item in result)
    assert not (dest / "Movie" / "extra.mkv").exists()


def test_place_link_refuses_to_escape_or_overwrite(tmp_path):
    src = write_file(tmp_path, "src.bin", 3)
    anchor = tmp_path / "anchor"
    anchor.mkdir()
    dest = anchor / "nested" / "src.bin"
    assert preview_link(src, dest, anchor) == "would_create"
    assert not (anchor / "nested").exists()
    assert place_link(src, dest, anchor, dry_run=False) == "created"
    assert dest.stat().st_ino == src.stat().st_ino
    assert place_link(src, dest, anchor, dry_run=False) == "exists"

    other = write_file(tmp_path, "other.bin", 3)
    with pytest.raises(LinkError, match="不是同一文件"):
        place_link(other, dest, anchor, dry_run=False)
    outside = tmp_path / "outside.bin"
    with pytest.raises(LinkError):
        preview_link(src, outside, anchor)
    missing = tmp_path / "missing-root"
    with pytest.raises(LinkError, match="不存在"):
        preview_link(src, missing / "a.bin", missing)
    assert not missing.exists()
