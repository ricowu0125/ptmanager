import os
import time
from pathlib import Path

from ptmanager.config import AppConfig, HardlinkConfig, PathConfig, QbConfig
from ptmanager.layout import DownloadLayoutService

from helpers import FakeQB, add_completed, write_file


class LayoutFakeQB(FakeQB):
    def __init__(self, *, layout: str = "Original", save_path: str = "/downloads", local_root: Path | None = None):
        super().__init__()
        self._prefs = {"torrent_content_layout": layout, "save_path": save_path}
        self._local_root = local_root
        self.pref_updates: list[dict] = []
        self.renamed: list[tuple[str, str, str]] = []
        self.relocated: list[tuple[list[str], str]] = []

    def preferences(self) -> dict:
        return dict(self._prefs)

    def set_preferences(self, values: dict) -> None:
        self.pref_updates.append(dict(values))
        self._prefs.update(values)

    def set_location(self, infohashes: str | list[str], location: str) -> None:
        hashes = infohashes.split("|") if isinstance(infohashes, str) else list(infohashes)
        self.relocated.append((hashes, location))
        for h in hashes:
            item = self.torrent(h)
            if item is not None:
                item["save_path"] = location

    def rename_file(self, infohash: str, old_path: str, new_path: str) -> None:
        self.renamed.append((infohash, old_path, new_path))
        for item in self.files_data.get(infohash, []):
            if item["name"] == old_path:
                item["name"] = new_path
        if self._local_root is not None:
            src = self._local_root.joinpath(*old_path.split("/"))
            dst = self._local_root.joinpath(*new_path.split("/"))
            if src.is_file():
                dst.parent.mkdir(parents=True, exist_ok=True)
                src.rename(dst)


def test_enforces_subfolder_and_wraps_bare_qb_video_torrents(tmp_path):
    down = tmp_path / "down"
    down.mkdir()
    write_file(down, "Inception.2010.1080p.mkv", 100)
    write_file(down, "Inception.2010.1080p.srt", 10)
    write_file(down, "AlreadyWrapped/Movie.mkv", 100)

    qb = LayoutFakeQB(layout="Original", save_path="/downloads", local_root=down)
    add_completed(
        qb,
        "h1",
        "Inception.2010.1080p",
        "",
        Path("/downloads"),
        [("Inception.2010.1080p.mkv", 100), ("Inception.2010.1080p.srt", 10)],
    )
    add_completed(
        qb,
        "h2",
        "AlreadyWrapped",
        "",
        Path("/downloads"),
        [("AlreadyWrapped/Movie.mkv", 100)],
    )
    # 辅种任务不应被强行 rename
    qb.torrents_data.append(
        {
            "hash": "reseed1",
            "name": "ReseedMovie",
            "progress": 1,
            "state": "uploading",
            "save_path": "/downloads/mirror/reseed1",
            "category": "pt-reseed",
            "tags": "ptmanager-reseed",
        }
    )
    qb.files_data["reseed1"] = [{"name": "ReseedMovie.mkv", "size": 50, "progress": 1}]

    config = AppConfig(
        paths=PathConfig(qb_prefix="/downloads", local_prefix=str(down)),
        qbittorrent=QbConfig(enforce_subfolder=True, tidy_orphans=True),
    )
    results, wrapped = DownloadLayoutService(config, min_orphan_age_seconds=0).run(qb)

    assert qb.pref_updates == [{"torrent_content_layout": "Subfolder"}]
    assert wrapped == {"h1"}
    assert qb.renamed == [
        ("h1", "Inception.2010.1080p.mkv", "Inception.2010.1080p/Inception.2010.1080p.mkv"),
        ("h1", "Inception.2010.1080p.srt", "Inception.2010.1080p/Inception.2010.1080p.srt"),
    ]
    assert any("Subfolder" in item.message for item in results)
    assert any("套入文件夹" in item.message for item in results)

    # 第二轮幂等：已经 Subfolder 且 h1 已套入文件夹，不再重复操作
    qb.pref_updates.clear()
    qb.renamed.clear()
    results2, wrapped2 = DownloadLayoutService(config, min_orphan_age_seconds=0).run(qb)
    assert qb.pref_updates == []
    assert qb.renamed == []
    assert wrapped2 == set()
    assert results2 == []


def test_tidies_historical_orphan_videos_and_protects_qb_tracked_and_fresh_files(tmp_path):
    down = tmp_path / "down"
    down.mkdir()
    orphan_mkv = write_file(down, "Old.Movie.2020.mkv", 200)
    orphan_srt = write_file(down, "Old.Movie.2020.chs.srt", 20)
    orphan_mp4 = write_file(down, "Clip.2021.mp4", 150)
    tracked_mkv = write_file(down, "Active.Seed.mkv", 300)
    fresh_mkv = write_file(down, "Copying.Now.mkv", 120)
    unrelated_txt = write_file(down, "readme.txt", 10)

    old_ts = time.time() - 3600
    for path in (orphan_mkv, orphan_srt, orphan_mp4, tracked_mkv):
        os.utime(path, (old_ts, old_ts))

    # 硬链接验证：整理历史裸视频后 inode 保持不变，已有硬链接不断
    media_link = tmp_path / "media_copy.mkv"
    os.link(orphan_mkv, media_link)

    qb = LayoutFakeQB(layout="Subfolder", save_path="/downloads")
    # Active.Seed.mkv 正在 checkingDL，不能被 renameFile 也不能被磁盘 orphan 整理误动
    qb.torrents_data.append(
        {
            "hash": "busy1",
            "name": "Active.Seed",
            "progress": 0.5,
            "state": "checkingDL",
            "save_path": "/downloads",
            "category": "",
            "tags": "",
        }
    )
    qb.files_data["busy1"] = [{"name": "Active.Seed.mkv", "size": 300, "progress": 0.5}]

    config = AppConfig(
        paths=PathConfig(qb_prefix="/downloads", local_prefix=str(down)),
        hardlink=HardlinkConfig(root=str(tmp_path / "library")),
        qbittorrent=QbConfig(enforce_subfolder=True, tidy_orphans=True),
    )

    # 先预览，不移动文件
    preview, _ = DownloadLayoutService(config, min_orphan_age_seconds=60).run(qb, dry_run=True)
    assert orphan_mkv.is_file()
    assert any("将整理历史裸视频" in item.message for item in preview)

    # 正式执行
    results, _ = DownloadLayoutService(config, min_orphan_age_seconds=60).run(qb, dry_run=False)
    moved_mkv = down / "Old.Movie.2020" / "Old.Movie.2020.mkv"
    moved_srt = down / "Old.Movie.2020" / "Old.Movie.2020.chs.srt"
    moved_mp4 = down / "Clip.2021" / "Clip.2021.mp4"

    assert not orphan_mkv.exists()
    assert moved_mkv.is_file()
    assert moved_srt.is_file()
    assert moved_mp4.is_file()
    assert moved_mkv.stat().st_ino == media_link.stat().st_ino
    assert tracked_mkv.is_file()
    assert fresh_mkv.is_file()
    assert unrelated_txt.is_file()
    assert any("Old.Movie.2020.mkv" in item.message for item in results)
    assert any("Clip.2021.mp4" in item.message for item in results)


def test_skips_orphan_tidy_if_qb_file_listing_failed_and_avoids_double_wrap(tmp_path):
    down = tmp_path / "down"
    dedicated = down / "Solo.2022"
    write_file(dedicated, "Solo.2022.mkv", 50)
    orphan = write_file(down, "Legacy.mp4", 50)

    class BrokenFilesQB(LayoutFakeQB):
        def files(self, infohash: str) -> list[dict]:
            if infohash == "broken":
                raise RuntimeError("boom")
            return super().files(infohash)

    qb = BrokenFilesQB(layout="Subfolder", save_path="/downloads")
    add_completed(qb, "solo", "Solo.2022", "", Path("/downloads/Solo.2022"), [("Solo.2022.mkv", 50)])
    qb.torrents_data.append(
        {
            "hash": "broken",
            "name": "Broken",
            "progress": 1,
            "state": "uploading",
            "save_path": "/downloads",
            "category": "",
            "tags": "",
        }
    )

    config = AppConfig(paths=PathConfig(qb_prefix="/downloads", local_prefix=str(down)))
    results, wrapped = DownloadLayoutService(config, min_orphan_age_seconds=0).run(qb)

    # 已经在 Solo.2022/ 目录里的任务不会被双重包裹
    assert wrapped == set()
    assert qb.renamed == []
    # 因有任务文件列表读取失败，磁盘上的 Legacy.mp4 不会被误动
    assert orphan.is_file()
    assert any("暂不整理磁盘历史裸视频" in item.message for item in results)


def test_cross_seeded_shared_bare_video_uses_hardlink_and_set_location_safely(tmp_path):
    down = tmp_path / "down"
    down.mkdir()
    src = write_file(down, "One.Battle.2025.mkv", 200)
    media_link = tmp_path / "hardlink_copy.mkv"
    os.link(src, media_link)

    qb = LayoutFakeQB(layout="Subfolder", save_path="/downloads", local_root=down)
    for h in ("t1", "t2", "t3"):
        add_completed(qb, h, "One.Battle.2025", "", Path("/downloads"), [("One.Battle.2025.mkv", 200)])

    config = AppConfig(
        paths=PathConfig(qb_prefix="/downloads", local_prefix=str(down)),
        qbittorrent=QbConfig(enforce_subfolder=True, tidy_orphans=True),
    )

    # 第一轮：预建同 inode 硬链接到子目录，统一 set_location，原裸文件暂留（不破坏异步迁移）
    res1, wrapped1 = DownloadLayoutService(config, min_orphan_age_seconds=0).run(qb)
    target = down / "One.Battle.2025" / "One.Battle.2025.mkv"
    assert target.is_file()
    assert target.stat().st_ino == src.stat().st_ino == media_link.stat().st_ino
    assert qb.renamed == []
    assert len(qb.relocated) == 1
    assert set(qb.relocated[0][0]) == {"t1", "t2", "t3"}
    assert qb.relocated[0][1] == "/downloads/One.Battle.2025"
    assert wrapped1 == {"t1", "t2", "t3"}
    assert src.is_file()
    assert any("迁移至子文件夹" in item.message for item in res1)

    # 第二轮：所有共享任务均已在子目录，原裸硬链接不再被任何 qB 任务追踪且与子目录同 inode -> 安全清理
    res2, wrapped2 = DownloadLayoutService(config, min_orphan_age_seconds=0).run(qb)
    assert wrapped2 == set()
    assert not src.exists()
    assert target.is_file()
    assert target.stat().st_ino == media_link.stat().st_ino
    assert any("已清理重复裸链接" in item.message for item in res2)

    # 第三轮：完全幂等
    res3, wrapped3 = DownloadLayoutService(config, min_orphan_age_seconds=0).run(qb)
    assert res3 == []
    assert wrapped3 == set()


def test_single_episode_tv_torrents_merge_into_one_season_folder(tmp_path):
    down = tmp_path / "down"
    down.mkdir()
    # 场景 1：已有两个被按单集建出独立目录的剧集任务（类似 Harry.Potter.S01E01/ 和 S01E02/）
    ep1_dir = "Harry.Potter.S01E01.2160p.AMZN.WEB-DL.DDP5.1.Atmos.DV.H.265-FLUX"
    ep2_dir = "Harry.Potter.S01E02.2160p.AMZN.WEB-DL.DDP5.1.Atmos.DV.HDR.H.265-FLUX"
    ep1_file = f"{ep1_dir}.mkv"
    ep2_file = f"{ep2_dir}.mkv"
    ep3_file = "Harry.Potter.S01E03.2160p.AMZN.WEB-DL.DDP5.1.Atmos.DV.H.265-FLUX.mkv"
    write_file(down, f"{ep1_dir}/{ep1_file}", 100)
    write_file(down, f"{ep2_dir}/{ep2_file}", 100)
    # 场景 2：新下载的裸单集 S01E03
    write_file(down, ep3_file, 100)
    # 场景 3：整季合集文件夹不应被改动
    write_file(down, "Formula.1.S02.2020/Ep01.mkv", 50)
    write_file(down, "Formula.1.S02.2020/Ep02.mkv", 50)

    qb = LayoutFakeQB(layout="Subfolder", save_path="/downloads", local_root=down)
    add_completed(qb, "h1", ep1_dir, "", Path("/downloads"), [(f"{ep1_dir}/{ep1_file}", 100)])
    add_completed(qb, "h2", ep2_dir, "", Path("/downloads"), [(f"{ep2_dir}/{ep2_file}", 100)])
    add_completed(qb, "h3", "Harry.Potter.S01E03", "", Path("/downloads"), [(ep3_file, 100)])
    add_completed(
        qb,
        "pack",
        "Formula.1.S02.2020",
        "",
        Path("/downloads"),
        [("Formula.1.S02.2020/Ep01.mkv", 50), ("Formula.1.S02.2020/Ep02.mkv", 50)],
    )

    config = AppConfig(paths=PathConfig(qb_prefix="/downloads", local_prefix=str(down)))
    results, wrapped = DownloadLayoutService(config, min_orphan_age_seconds=0).run(qb)

    assert wrapped == {"h1", "h2", "h3"}
    assert (down / "Harry Potter S01" / ep1_file).is_file()
    assert (down / "Harry Potter S01" / ep2_file).is_file()
    assert (down / "Harry Potter S01" / ep3_file).is_file()
    assert not (down / ep1_dir).exists()
    assert not (down / ep2_dir).exists()
    assert (down / "Formula.1.S02.2020" / "Ep01.mkv").is_file()
    assert any("归并至季文件夹：Harry Potter S01/" in item.message for item in results)

    # 第二轮幂等：不再重复移动
    qb.renamed.clear()
    results2, wrapped2 = DownloadLayoutService(config, min_orphan_age_seconds=0).run(qb)
    assert qb.renamed == []
    assert wrapped2 == set()
    assert results2 == []


def test_layout_ignores_torrents_and_orphan_files_outside_configured_download_dir(tmp_path):
    media_dir = tmp_path / "Audio"
    other_dir = tmp_path / "Other"
    media_dir.mkdir()
    other_dir.mkdir()
    write_file(other_dir, "Tutorial.2025.mkv", 50)
    write_file(other_dir, "Orphan.Clip.mp4", 30)

    qb = LayoutFakeQB(layout="Subfolder", save_path=str(other_dir), local_root=other_dir)
    add_completed(qb, "other1", "Tutorial.2025", "", other_dir, [("Tutorial.2025.mkv", 50)])

    config = AppConfig(paths=PathConfig(qb_prefix="", local_prefix=str(media_dir)))
    results, wrapped = DownloadLayoutService(config, min_orphan_age_seconds=0).run(qb)

    assert wrapped == set()
    assert qb.renamed == []
    assert results == []
    assert (other_dir / "Tutorial.2025.mkv").is_file()
    assert (other_dir / "Orphan.Clip.mp4").is_file()


def test_layout_wraps_non_mkv_mp4_bare_videos_and_companion_vtt(tmp_path):
    media_dir = tmp_path / "media"
    write_file(media_dir, "Classic.1999.rmvb", 60)
    write_file(media_dir, "Orphan.Show.S01E02.ts", 40)
    write_file(media_dir, "Orphan.Show.S01E02.vtt", 10)
    write_file(media_dir, "Disc.2020.iso", 80)

    qb = LayoutFakeQB(layout="Subfolder", save_path=str(media_dir), local_root=media_dir)
    add_completed(qb, "rm1", "Classic.1999", "", media_dir, [("Classic.1999.rmvb", 60)])

    config = AppConfig(paths=PathConfig(qb_prefix="", local_prefix=str(media_dir)))
    _results, wrapped = DownloadLayoutService(config, min_orphan_age_seconds=0).run(qb)

    assert "rm1" in wrapped
    assert (media_dir / "Classic.1999" / "Classic.1999.rmvb").is_file()
    assert (media_dir / "Orphan Show S01" / "Orphan.Show.S01E02.ts").is_file()
    assert (media_dir / "Orphan Show S01" / "Orphan.Show.S01E02.vtt").is_file()
    assert (media_dir / "Disc.2020" / "Disc.2020.iso").is_file()
