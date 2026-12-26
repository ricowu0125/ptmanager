from pathlib import Path

from ptmanager.config import AppConfig, HardlinkConfig, PathConfig
from ptmanager.library import LibraryService
from ptmanager.tmdb import Identity, TmdbError

from helpers import FakeQB, add_completed, write_file


class Fixed:
    def __init__(self, identity: Identity):
        self.identity = identity
        self.calls = 0

    def identify(self, name, files):
        self.calls += 1
        if isinstance(self.identity, Exception):
            raise self.identity
        return self.identity


def _service(tmp_path: Path, root: Path, identifier, save: Path | None = None):
    config = AppConfig(
        data_dir=str(tmp_path / "data"),
        hardlink=HardlinkConfig(root=str(root), exclude=["*sample*"]),
        paths=PathConfig(qb_prefix="/downloads", local_prefix=str(save or tmp_path / "down")),
    )
    return LibraryService(config, identifier)


def test_movie_is_hardlinked_by_chinese_title(tmp_path):
    save = tmp_path / "down"
    root = tmp_path / "library"
    root.mkdir()
    src = write_file(save, "Inception.2010.mkv", 8)
    write_file(save, "sample.mkv", 4)
    fake = FakeQB()
    add_completed(
        fake,
        "abc",
        "Inception.2010.1080p",
        "",
        Path("/downloads"),
        [("Inception.2010.mkv", 8), ("sample.mkv", 4)],
    )
    identity = Identity(kind="movie", title="盗梦空间", year=2010, fallback=False)
    service = _service(tmp_path, root, Fixed(identity), save)

    results, ready = service.run(fake)
    dest = root / "盗梦空间 (2010)" / "盗梦空间 (2010).mkv"
    assert dest.stat().st_ino == src.stat().st_ino
    assert not (root / "电影").exists()
    assert not (root / "盗梦空间 (2010)" / "sample.mkv").exists()
    assert "abc" in ready
    assert any("硬链接" in item.message for item in results)
    assert "hardlinked" in fake.torrent("abc")["tags"]

    again, _ready = service.run(fake)
    assert any("没有新的已完成任务" in item.message for item in again)
    assert dest.stat().st_ino == src.stat().st_ino


def test_tv_uses_season_folder_under_the_same_root(tmp_path):
    save = tmp_path / "down"
    root = tmp_path / "library"
    root.mkdir()
    src = write_file(save, "Mandalorian.S01E01.mkv", 8)
    fake = FakeQB()
    add_completed(fake, "abc", "Mandalorian.S01E01", "", Path("/downloads"), [("Mandalorian.S01E01.mkv", 8)])
    identity = Identity(kind="tv", title="曼达洛人", year=2019, fallback=False)
    _service(tmp_path, root, Fixed(identity), save).run(fake)
    dest = root / "曼达洛人 (2019)" / "第 1 季" / "曼达洛人 S01E01.mkv"
    assert dest.stat().st_ino == src.stat().st_ino
    assert not (root / "电视剧").exists()


def test_missing_file_or_unknown_title_does_not_create_a_folder(tmp_path):
    save = tmp_path / "down"
    save.mkdir()
    root = tmp_path / "library"
    root.mkdir()
    fake = FakeQB()
    add_completed(fake, "abc", "Inception.2010", "", Path("/downloads"), [("Inception.2010.mkv", 8)])
    identifier = Fixed(Identity(kind="movie", title="盗梦空间", year=2010, fallback=False))
    results, ready = _service(tmp_path, root, identifier, save).run(fake)
    assert ready == []
    assert any("不存在" in item.message for item in results)
    assert list(root.iterdir()) == []
    assert "hardlink-error" in fake.torrent("abc")["tags"]

    write_file(save, "known.mkv", 4)
    add_completed(fake, "def", "Known", "", Path("/downloads"), [("known.mkv", 4)])
    failed = Fixed(TmdbError("TMDB 没有可靠结果"))
    outcome, ready = _service(tmp_path, root, failed, save).run(fake)
    assert "def" in ready
    assert any("没有可靠结果" in item.message for item in outcome)
    assert list(root.iterdir()) == []
    outcome, _ready = _service(tmp_path, root, failed, save).run(fake)
    assert failed.calls == 1
    assert any("没有新的已完成任务" in item.message for item in outcome)


def test_missing_root_is_not_created(tmp_path):
    root = tmp_path / "not-mounted"
    save = tmp_path / "down"
    write_file(save, "a.mkv", 4)
    fake = FakeQB()
    add_completed(fake, "abc", "Movie", "", Path("/downloads"), [("a.mkv", 4)])
    results, ready = _service(tmp_path, root, Fixed(Identity("movie", "片名", 2020, False)), save).run(fake)
    assert not root.exists()
    assert ready == []
    assert any("硬链接目录不存在" in item.message for item in results)
