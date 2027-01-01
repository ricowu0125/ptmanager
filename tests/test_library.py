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


def test_already_hardlinked_inode_in_library_is_skipped_without_calling_tmdb(tmp_path):
    import os

    save = tmp_path / "down"
    root = tmp_path / "library"
    existing_dir = root / "哈利·波特 (2026)" / "Season 1"
    existing_dir.mkdir(parents=True)
    src = write_file(save, "Harry Potter S01/Harry.Potter.S01E01.mkv", 16)
    # 模拟此前已由其他工具（如 MoviePilot）或跨站种子建立过硬链接，且 qB 任务之前被标过 hardlink-error
    os.link(src, existing_dir / "哈利·波特 - S01E01 - 第 1 集.mkv")

    fake = FakeQB()
    add_completed(
        fake,
        "hp1",
        "Harry.Potter.S01E01",
        "",
        Path("/downloads"),
        [("Harry Potter S01/Harry.Potter.S01E01.mkv", 16)],
    )
    fake.add_tags("hp1", ["hardlink-error"])

    class ExplodeIdentifier:
        def identify(self, name, files):
            raise AssertionError("已有同 inode 硬链接时不应再调用 TMDB")

    results, ready = _service(tmp_path, root, ExplodeIdentifier(), save).run(fake, retry_errors=True)
    assert ready == []
    assert "hardlinked" in fake.torrent("hp1")["tags"]
    assert "hardlink-error" not in fake.torrent("hp1")["tags"]
    assert not (root / "哈利·波特 (2026)" / "第 1 季").exists()
    assert any("跳过重复硬链接" in item.message for item in results)


def test_cross_seeded_same_file_in_same_run_is_not_hardlinked_twice(tmp_path):
    import os

    save = tmp_path / "down"
    root = tmp_path / "library"
    existing_dir = root / "老片 (2020)"
    existing_dir.mkdir(parents=True)
    # 先预热一个已硬链接任务，确保 inode_cache 已被初始化
    old_src = write_file(save, "Old.2020/Old.2020.mkv", 8)
    os.link(old_src, existing_dir / "老片 (2020).mkv")

    # 两个跨站辅种指向同一新文件
    shared = write_file(save, "New.2025/New.2025.mkv", 12)
    fake = FakeQB()
    add_completed(fake, "old1", "Old.2020", "", Path("/downloads"), [("Old.2020/Old.2020.mkv", 8)])
    add_completed(fake, "new1", "New.2025.SiteA", "", Path("/downloads"), [("New.2025/New.2025.mkv", 12)])
    add_completed(fake, "new2", "New.2025.SiteB", "", Path("/downloads"), [("New.2025/New.2025.mkv", 12)])

    identifier = Fixed(Identity(kind="movie", title="新片", year=2025, fallback=False))
    results, _ready = _service(tmp_path, root, identifier, save).run(fake)

    assert identifier.calls == 1
    assert (root / "新片 (2025)" / "新片 (2025).mkv").stat().st_ino == shared.stat().st_ino
    assert "hardlinked" in fake.torrent("old1")["tags"]
    assert "hardlinked" in fake.torrent("new1")["tags"]
    assert "hardlinked" in fake.torrent("new2")["tags"]
    assert any("New.2025.SiteB" in item.message and "跳过重复硬链接" in item.message for item in results)


def test_partial_season_only_links_new_episode_and_reuses_existing_season_dir(tmp_path):
    import os

    save = tmp_path / "down"
    root = tmp_path / "library"
    existing_season = root / "哈利·波特 (2026)" / "Season 1"
    existing_season.mkdir(parents=True)

    e01 = write_file(save, "Harry Potter S01/Harry.Potter.S01E01.mkv", 16)
    e02 = write_file(save, "Harry Potter S01/Harry.Potter.S01E02.mkv", 18)
    # 第 1 集此前已硬链接在 Season 1 下，第 2 集是新更新的
    os.link(e01, existing_season / "哈利·波特 - S01E01.mkv")

    fake = FakeQB()
    add_completed(
        fake,
        "hp_pack",
        "Harry.Potter.S01",
        "",
        Path("/downloads"),
        [
            ("Harry Potter S01/Harry.Potter.S01E01.mkv", 16),
            ("Harry Potter S01/Harry.Potter.S01E02.mkv", 18),
        ],
    )
    identifier = Fixed(Identity(kind="tv", title="哈利·波特", year=2026, fallback=False))
    _service(tmp_path, root, identifier, save).run(fake)

    # 第 1 集不被重复硬链接，第 2 集复用现有 Season 1 目录，不新建 competing 的“第 1 季”
    assert not (root / "哈利·波特 (2026)" / "第 1 季").exists()
    assert not (existing_season / "哈利·波特 S01E01.mkv").exists()
    assert (existing_season / "哈利·波特 S01E02.mkv").stat().st_ino == e02.stat().st_ino
    assert "hardlinked" in fake.torrent("hp_pack")["tags"]


def test_many_already_hardlinked_torrents_collapse_into_summary_line(tmp_path):
    import os

    save = tmp_path / "down"
    root = tmp_path / "library"
    root.mkdir()
    fake = FakeQB()
    for idx in range(7):
        src = write_file(save, f"Show{idx}/Show{idx}.mkv", 8)
        dest_dir = root / f"剧{idx} (2020)"
        dest_dir.mkdir()
        os.link(src, dest_dir / f"剧{idx} (2020).mkv")
        add_completed(fake, f"h{idx}", f"Show{idx}", "", Path("/downloads"), [(f"Show{idx}/Show{idx}.mkv", 8)])

    class ExplodeIdentifier:
        def identify(self, name, files):
            raise AssertionError("不应调用 TMDB")

    results, _ready = _service(tmp_path, root, ExplodeIdentifier(), save).run(fake)
    assert len(results) == 1
    assert "已跳过 7 个" in results[0].message


def test_torrents_outside_configured_download_dir_are_completely_ignored(tmp_path):
    media_dir = tmp_path / "Audio"
    other_dir = tmp_path / "Other"
    sibling_dir = tmp_path / "AudioExtra"
    root = tmp_path / "AudioHardlink"
    for d in (media_dir, other_dir, sibling_dir, root):
        d.mkdir()
    write_file(other_dir, "大师版全家桶/setup.dmg", 16)
    write_file(sibling_dir, "Clip.2025.mkv", 16)

    fake = FakeQB()
    add_completed(fake, "app1", "大师版全家桶", "", other_dir, [("大师版全家桶/setup.dmg", 16)])
    add_completed(fake, "sib1", "Clip.2025", "", sibling_dir, [("Clip.2025.mkv", 16)])

    class ExplodeIdentifier:
        def identify(self, name, files):
            raise AssertionError("非配置下载目录任务不应调用 TMDB")

    config = AppConfig(
        data_dir=str(tmp_path / "data"),
        hardlink=HardlinkConfig(root=str(root)),
        paths=PathConfig(qb_prefix="", local_prefix=str(media_dir)),
    )
    results, ready = LibraryService(config, ExplodeIdentifier()).run(fake)
    assert ready == []
    assert fake.torrent("app1")["tags"] == ""
    assert fake.torrent("sib1")["tags"] == ""
    assert any("没有新的已完成任务" in item.message for item in results)


def test_trilogy_movie_pack_hardlinks_each_movie_into_its_own_folder(tmp_path):
    save = tmp_path / "down"
    root = tmp_path / "library"
    root.mkdir()
    p1 = "Infernal.Affairs.Trilogy.2002-2003.2160p/Infernal.Affairs.2002.2160p/Infernal.Affairs.2002.2160p.mkv"
    p2 = "Infernal.Affairs.Trilogy.2002-2003.2160p/Infernal.Affairs.II.2003.2160p/Infernal.Affairs.II.2003.2160p.mkv"
    p3 = "Infernal.Affairs.Trilogy.2002-2003.2160p/Infernal.Affairs.III.2003.2160p/Infernal.Affairs.III.2003.2160p.mkv"
    s1 = write_file(save, p1, 21)
    s2 = write_file(save, p2, 25)
    s3 = write_file(save, p3, 24)

    fake = FakeQB()
    add_completed(
        fake,
        "ia_pack",
        "Infernal.Affairs.Trilogy.2002-2003.2160p.BluRay.x265.10bit.DTS-WiKi",
        "",
        Path("/downloads"),
        [(p1, 21), (p2, 25), (p3, 24)],
    )

    class _TrilogyId:
        def __init__(self):
            self.seen: list[str] = []

        def identify(self, name: str, _files):
            self.seen.append(name)
            if "III" in name:
                return Identity("movie", "无间道Ⅲ：终极无间", 2003, False)
            if "II" in name:
                return Identity("movie", "无间道Ⅱ", 2003, False)
            if "2002" in name:
                return Identity("movie", "无间道", 2002, False)
            raise TmdbError(f"TMDB 没有可靠结果：{name}")

    ident = _TrilogyId()
    results, ready = _service(tmp_path, root, ident, save).run(fake)

    assert "ia_pack" in ready
    assert "hardlinked" in fake.torrent("ia_pack")["tags"]
    assert "hardlink-error" not in fake.torrent("ia_pack")["tags"]
    assert len(ident.seen) == 3
    assert all("Trilogy" not in item for item in ident.seen)
    assert (root / "无间道 (2002)" / "无间道 (2002).mkv").stat().st_ino == s1.stat().st_ino
    assert (root / "无间道Ⅱ (2003)" / "无间道Ⅱ (2003).mkv").stat().st_ino == s2.stat().st_ino
    assert (root / "无间道Ⅲ：终极无间 (2003)" / "无间道Ⅲ：终极无间 (2003).mkv").stat().st_ino == s3.stat().st_ino
    assert sum(1 for item in results if item.level == "ok") == 3
