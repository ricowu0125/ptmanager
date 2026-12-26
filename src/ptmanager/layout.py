from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path

from ptmanager.config import AppConfig
from ptmanager.fsutil import same_inode
from ptmanager.models import RESEED_CATEGORY, RESEED_TAG, StepResult
from ptmanager.naming import SUBTITLE_SUFFIXES, VIDEO_SUFFIXES, parse_episode, parse_release, sanitize_name
from ptmanager.paths import in_download_dir, map_save_path, split_rel, split_tags
from ptmanager.qbittorrent import QbError

log = logging.getLogger("ptmanager.layout")

_BUSY_STATES = {"moving", "allocating", "metaDL", "missingFiles", "error"}
_TEMP_SUFFIXES = {".!qb", ".part", ".tmp", ".downloading", ".crdownload"}


@dataclass
class _TorrentEntry:
    infohash: str
    name: str
    raw_save: str
    mapped_save: str
    state: str
    tags: set[str]
    category: str
    files: list[tuple[str, tuple[str, ...], int]]

    @property
    def bare_files(self) -> list[tuple[str, tuple[str, ...], int]]:
        return [item for item in self.files if len(item[1]) == 1]

    @property
    def bare_videos(self) -> list[tuple[str, tuple[str, ...], int]]:
        return [item for item in self.bare_files if Path(item[1][0]).suffix.lower() in VIDEO_SUFFIXES]


class DownloadLayoutService:
    """防止下载根目录出现裸视频文件（覆盖 30 种常见视频后缀），并安全整理已有 qB 任务（含多任务辅种共享）与历史遗留裸视频。"""

    def __init__(self, config: AppConfig, *, min_orphan_age_seconds: float = 60.0):
        self.config = config
        self.min_orphan_age_seconds = max(0.0, min_orphan_age_seconds)

    def run(self, qb, *, dry_run: bool = False) -> tuple[list[StepResult], set[str]]:
        results: list[StepResult] = []
        wrapped_hashes: set[str] = set()
        enforce = self.config.qbittorrent.enforce_subfolder
        tidy_orphans = self.config.qbittorrent.tidy_orphans
        if not enforce and not tidy_orphans:
            log.debug("下载布局保护与历史整理均已关闭")
            return results, wrapped_hashes

        default_qb_save = ""
        if hasattr(qb, "preferences"):
            try:
                prefs = qb.preferences()
            except QbError as exc:
                results.append(StepResult("warn", f"读取 qBittorrent 布局设置失败：{exc}"))
                prefs = None
            if isinstance(prefs, dict):
                default_qb_save = str(prefs.get("save_path") or "").strip()
                current_layout = prefs.get("torrent_content_layout")
                log.debug("qB 默认保存路径=%s，内容布局=%s", default_qb_save, current_layout)
                if enforce and current_layout != "Subfolder":
                    if dry_run:
                        results.append(
                            StepResult("ok", "将把 qBittorrent 默认内容布局设为 Subfolder（自动创建子文件夹）")
                        )
                    elif hasattr(qb, "set_preferences"):
                        try:
                            qb.set_preferences({"torrent_content_layout": "Subfolder"})
                            log.info("已将 qBittorrent 默认内容布局由 %s 改为 Subfolder", current_layout)
                            results.append(
                                StepResult("ok", "已将 qBittorrent 默认内容布局设为 Subfolder，新下载将自动包裹文件夹")
                            )
                        except QbError as exc:
                            results.append(StepResult("warn", f"设置 qBittorrent 自动创建子文件夹失败：{exc}"))

        tracked_paths: set[Path] = set()
        owners_by_path: dict[Path, list[_TorrentEntry]] = {}
        entries_all: list[_TorrentEntry] = []
        complete_inventory = True
        torrents = qb.torrents()
        log.debug("开始检查 %d 个 qB 任务的文件布局", len(torrents))

        for torrent in torrents:
            infohash = str(torrent.get("hash") or "")
            name = str(torrent.get("name") or infohash or "未命名")
            raw_save = str(torrent.get("save_path") or "")
            mapped_save = map_save_path(
                raw_save,
                self.config.paths.qb_prefix,
                self.config.paths.local_prefix,
            )
            try:
                raw_files = qb.files(infohash)
            except Exception as exc:
                complete_inventory = False
                log.warning("读取任务 %s (%s) 文件列表失败：%s", infohash[:8], name, exc)
                results.append(StepResult("warn", f"跳过裸文件整理（无法读取《{name}》文件列表：{exc}）"))
                continue

            parsed_entries: list[tuple[str, tuple[str, ...], int]] = []
            for item in raw_files:
                raw_name = str(item.get("name") or "")
                parts = split_rel(raw_name)
                if parts is None:
                    continue
                size = int(item.get("size") or 0)
                parsed_entries.append((raw_name, parts, size))

            entry = _TorrentEntry(
                infohash=infohash,
                name=name,
                raw_save=raw_save,
                mapped_save=mapped_save,
                state=str(torrent.get("state") or ""),
                tags=set(split_tags(str(torrent.get("tags") or ""))),
                category=str(torrent.get("category") or ""),
                files=parsed_entries,
            )
            entries_all.append(entry)
            if mapped_save:
                for _raw, parts, _size in parsed_entries:
                    abs_path = Path(mapped_save, *parts).resolve(strict=False)
                    _remember_tracked(tracked_paths, abs_path)
                    owners_by_path.setdefault(abs_path, []).append(entry)

        if enforce:
            handled_hashes: set[str] = set()
            for entry in entries_all:
                if not entry.infohash or entry.infohash in handled_hashes or not entry.files:
                    continue
                if not in_download_dir(entry.raw_save, self.config.paths.qb_prefix, self.config.paths.local_prefix):
                    log.debug("跳过非配置下载目录任务布局整理《%s》：save_path=%s", entry.name, entry.raw_save)
                    continue
                bare_videos = entry.bare_videos
                if bare_videos:
                    # 收集和本任务共享同一裸文件的全部 qB 任务（如 IYUU/辅种多任务共享同一裸 mkv）
                    group = _collect_shared_group(entry, owners_by_path)
                    group_hashes = {item.infohash for item in group}
                    handled_hashes.update(group_hashes)

                    if len(group) == 1:
                        self._wrap_single(qb, entry, tracked_paths, wrapped_hashes, results, dry_run=dry_run)
                    else:
                        self._wrap_shared_group(qb, group, tracked_paths, wrapped_hashes, results, dry_run=dry_run)
                    continue

                # 已套文件夹的单集剧集任务（例如 qB Subfolder 按单集名建的 S01E01/ 和 S01E02/），合并进同一个剧集季文件夹
                self._consolidate_single_episode(
                    qb,
                    entry,
                    owners_by_path,
                    tracked_paths,
                    wrapped_hashes,
                    results,
                    dry_run=dry_run,
                )

        if tidy_orphans:
            if not complete_inventory:
                results.append(StepResult("warn", "部分 qB 任务文件列表读取失败，本轮暂不整理磁盘历史裸视频，以免误动做种文件"))
            else:
                roots = _candidate_download_roots(self.config, default_qb_save)
                log.debug("扫描历史裸视频候选目录：%s", [str(r) for r in roots])
                for root in roots:
                    results.extend(self._tidy_orphan_dir(root, tracked_paths, dry_run=dry_run))

        return results, wrapped_hashes

    def _wrap_single(
        self,
        qb,
        entry: _TorrentEntry,
        tracked_paths: set[Path],
        wrapped_hashes: set[str],
        results: list[StepResult],
        *,
        dry_run: bool,
    ) -> None:
        if RESEED_TAG in entry.tags or entry.category == RESEED_CATEGORY:
            log.debug("跳过辅种任务 %s (%s)", entry.infohash[:8], entry.name)
            return
        if _is_busy(entry.state):
            log.debug("跳过忙碌状态任务 %s (%s, state=%s)", entry.infohash[:8], entry.name, entry.state)
            return

        bare_videos = entry.bare_videos
        primary_video = max(bare_videos, key=lambda item: (item[2], item[1][0]))
        season_folder = _season_folder_for_single_episode(primary_video[1][0]) if len(bare_videos) == 1 else None
        if season_folder:
            preferred_base = season_folder
        elif len(bare_videos) > 1 and entry.name:
            preferred_base = entry.name
        else:
            preferred_base = Path(primary_video[1][0]).stem
        folder = _choose_folder_name(
            preferred_base,
            entry.name,
            mapped_save=entry.mapped_save,
            bare_names={item[1][0] for item in entry.bare_files},
        )
        if _already_in_dedicated_dir(entry.raw_save, entry.mapped_save, folder):
            return
        if _has_destination_conflict(entry.mapped_save, folder, entry.files):
            results.append(StepResult("warn", f"《{entry.name}》无法自动套文件夹：目标 {folder}/ 内已有同名文件"))
            return

        if dry_run:
            wrapped_hashes.add(entry.infohash)
            results.append(StepResult("ok", f"将把 qB 任务《{entry.name}》套入文件夹：{folder}/"))
            return

        if not hasattr(qb, "rename_file"):
            return

        renamed_any = False
        failed_msg = ""
        for raw_name, parts, _size in entry.files:
            rel_joined = "/".join(parts)
            new_path = f"{folder}/{rel_joined}"
            try:
                log.debug("rename_file hash=%s %s -> %s", entry.infohash[:8], raw_name, new_path)
                qb.rename_file(entry.infohash, raw_name, new_path)
                renamed_any = True
                if entry.mapped_save:
                    _remember_tracked(tracked_paths, Path(entry.mapped_save, folder, *parts))
            except QbError as exc:
                failed_msg = str(exc)
                break
        if failed_msg:
            results.append(StepResult("warn", f"《{entry.name}》套文件夹未完成：{failed_msg}"))
        elif renamed_any:
            wrapped_hashes.add(entry.infohash)
            results.append(StepResult("ok", f"已将 qB 任务《{entry.name}》套入文件夹：{folder}/（不影响做种）"))

    def _consolidate_single_episode(
        self,
        qb,
        entry: _TorrentEntry,
        owners_by_path: dict[Path, list[_TorrentEntry]],
        tracked_paths: set[Path],
        wrapped_hashes: set[str],
        results: list[StepResult],
        *,
        dry_run: bool,
    ) -> None:
        if RESEED_TAG in entry.tags or entry.category == RESEED_CATEGORY:
            return
        if _is_busy(entry.state):
            return
        if any(len(parts) < 2 for _raw, parts, _size in entry.files):
            return
        top_dirs = {parts[0] for _raw, parts, _size in entry.files}
        if len(top_dirs) != 1:
            return
        top_dir = next(iter(top_dirs))
        # 只合并以单集命名的文件夹（如 Harry.Potter.S01E01...），绝不改动整季合集文件夹
        if parse_episode(top_dir) is None:
            return
        videos = [item for item in entry.files if Path(item[1][-1]).suffix.lower() in VIDEO_SUFFIXES]
        if len(videos) != 1:
            return
        target_folder = _season_folder_for_single_episode(videos[0][1][-1])
        if not target_folder or target_folder.lower() == top_dir.lower():
            return
        if entry.mapped_save:
            for _raw, parts, _size in entry.files:
                abs_path = Path(entry.mapped_save, *parts).resolve(strict=False)
                if len(owners_by_path.get(abs_path, ())) > 1:
                    log.debug("单集任务 %s 与其他任务共享文件，跳过目录归并", entry.infohash[:8])
                    return
            target_dir = Path(entry.mapped_save) / target_folder
            if target_dir.is_file():
                return
            for _raw, parts, _size in entry.files:
                dest = target_dir.joinpath(*parts[1:])
                if dest.exists() or dest.is_symlink():
                    results.append(
                        StepResult("warn", f"《{entry.name}》无法归并至 {target_folder}/：目标已有同名文件")
                    )
                    return

        if dry_run:
            wrapped_hashes.add(entry.infohash)
            results.append(StepResult("ok", f"将把单集任务《{entry.name}》归并至季文件夹：{target_folder}/"))
            return

        if not hasattr(qb, "rename_file"):
            return

        renamed_any = False
        failed_msg = ""
        for raw_name, parts, _size in entry.files:
            sub_rel = "/".join(parts[1:])
            new_path = f"{target_folder}/{sub_rel}"
            try:
                log.debug("consolidate episode hash=%s %s -> %s", entry.infohash[:8], raw_name, new_path)
                qb.rename_file(entry.infohash, raw_name, new_path)
                renamed_any = True
                if entry.mapped_save:
                    _remember_tracked(tracked_paths, Path(entry.mapped_save, target_folder, *parts[1:]))
            except QbError as exc:
                failed_msg = str(exc)
                break
        if failed_msg:
            results.append(StepResult("warn", f"《{entry.name}》归并季文件夹未完成：{failed_msg}"))
        elif renamed_any:
            wrapped_hashes.add(entry.infohash)
            if entry.mapped_save:
                _remove_empty_dir(Path(entry.mapped_save) / top_dir)
            results.append(StepResult("ok", f"已将单集任务《{entry.name}》归并至季文件夹：{target_folder}/（不影响做种）"))

    def _wrap_shared_group(
        self,
        qb,
        group: list[_TorrentEntry],
        tracked_paths: set[Path],
        wrapped_hashes: set[str],
        results: list[StepResult],
        *,
        dry_run: bool,
    ) -> None:
        """多个 qB 任务（如辅种）共享同一裸视频文件时，先同盘硬链接到目标子目录，再统一 setLocation，最后下轮安全清理旧裸链接。"""
        if any(_is_busy(item.state) for item in group):
            log.debug("共享裸视频组包含忙碌任务，暂跳过：%s", [item.infohash[:8] for item in group])
            return
        if all(RESEED_TAG in item.tags or item.category == RESEED_CATEGORY for item in group):
            return

        raw_saves = {item.raw_save.rstrip("/\\") for item in group}
        mapped_saves = {item.mapped_save.rstrip("/\\") for item in group}
        if len(raw_saves) != 1 or len(mapped_saves) != 1:
            log.debug("共享裸视频组保存路径不一致，跳过：%s", raw_saves)
            return

        raw_save = group[0].raw_save.rstrip("/\\")
        mapped_save = group[0].mapped_save.rstrip("/\\")
        if not raw_save or not mapped_save or not Path(mapped_save).is_dir():
            return

        all_files: dict[tuple[str, ...], int] = {}
        all_bare_videos: list[tuple[str, tuple[str, ...], int]] = []
        for item in group:
            for _raw, parts, size in item.files:
                all_files[parts] = max(size, all_files.get(parts, 0))
            all_bare_videos.extend(item.bare_videos)
        if not all_bare_videos:
            return

        primary = max(all_bare_videos, key=lambda item: (item[2], item[1][0]))
        folder = _choose_folder_name(
            Path(primary[1][0]).stem,
            group[0].name,
            mapped_save=mapped_save,
            bare_names={parts[0] for parts in all_files if len(parts) == 1},
        )
        if _already_in_dedicated_dir(raw_save, mapped_save, folder):
            return

        target_local_dir = Path(mapped_save) / folder
        target_qb_dir = f"{raw_save}/{folder}"
        link_pairs: list[tuple[Path, Path]] = []
        for parts in sorted(all_files):
            src = Path(mapped_save, *parts)
            if not src.is_file() or src.is_symlink():
                results.append(
                    StepResult("warn", f"跳过多任务共享裸视频《{group[0].name}》：本地文件不存在 {src}")
                )
                return
            dest = target_local_dir.joinpath(*parts)
            if dest.is_symlink():
                results.append(StepResult("warn", f"跳过多任务共享裸视频《{group[0].name}》：目标是符号链接 {dest}"))
                return
            if dest.exists() and not (dest.is_file() and same_inode(src, dest)):
                results.append(
                    StepResult("warn", f"跳过多任务共享裸视频《{group[0].name}》：目标 {folder}/ 内已有不同文件")
                )
                return
            link_pairs.append((src, dest))

        if dry_run:
            for item in group:
                wrapped_hashes.add(item.infohash)
            results.append(
                StepResult(
                    "ok",
                    f"将把 {len(group)} 个共享任务《{primary[1][0]}》统一迁移至子文件夹：{folder}/（硬链接安全过渡）",
                )
            )
            return

        if not hasattr(qb, "set_location"):
            return

        try:
            for src, dest in link_pairs:
                if dest.exists() and same_inode(src, dest):
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                os.link(src, dest)
                _remember_tracked(tracked_paths, dest)
            hashes = [item.infohash for item in group]
            log.info(
                "多任务共享裸视频 %s（%d 个任务）已预建硬链接并调用 set_location -> %s",
                primary[1][0],
                len(hashes),
                target_qb_dir,
            )
            qb.set_location(hashes, target_qb_dir)
            wrapped_hashes.update(hashes)
            results.append(
                StepResult(
                    "ok",
                    f"已将 {len(hashes)} 个共享任务《{primary[1][0]}》迁移至子文件夹：{folder}/（不断种，下轮清理原裸链接）",
                )
            )
        except (OSError, QbError) as exc:
            results.append(StepResult("warn", f"迁移共享裸视频《{primary[1][0]}》失败：{exc}"))

    def _tidy_orphan_dir(
        self,
        root: Path,
        tracked_paths: set[Path],
        *,
        dry_run: bool,
    ) -> list[StepResult]:
        if not root.is_dir() or len(root.resolve().parts) <= 1:
            return []
        hardlink_root = self.config.hardlink.root
        if hardlink_root:
            try:
                if root.resolve() == Path(hardlink_root).resolve():
                    return []
            except OSError:
                pass

        now = time.time()
        try:
            entries = sorted(root.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            return [StepResult("warn", f"无法扫描下载目录 {root}：{exc}")]

        files = [entry for entry in entries if not entry.is_symlink() and entry.is_file()]
        videos: list[Path] = []
        for entry in files:
            if entry.name.startswith("."):
                continue
            suffix = entry.suffix.lower()
            if suffix in _TEMP_SUFFIXES or suffix not in VIDEO_SUFFIXES:
                continue
            if _is_tracked(entry, tracked_paths):
                continue
            try:
                age = now - entry.stat().st_mtime
            except OSError:
                continue
            if age < self.min_orphan_age_seconds:
                log.debug("跳过刚修改的裸视频 %s (age=%.1fs)", entry.name, age)
                continue
            videos.append(entry)

        results: list[StepResult] = []
        moved_subs: set[Path] = set()
        for video in videos:
            preferred = _season_folder_for_single_episode(video.name) or video.stem
            folder = _choose_folder_name(
                preferred,
                video.name,
                mapped_save=str(root),
                bare_names={video.name},
            )
            target_dir = root / folder
            target_video = target_dir / video.name
            if target_video.exists() or target_video.is_symlink():
                # 若子文件夹里已有完全相同 inode（例如多任务 setLocation 过渡留下的旧裸链接），直接安全清理旧裸链接
                if target_video.is_file() and not target_video.is_symlink() and same_inode(video, target_video):
                    if dry_run:
                        results.append(
                            StepResult("ok", f"将清理已迁入子文件夹的重复裸链接：{video.name}（已在 {folder}/ 中）")
                        )
                    else:
                        try:
                            video.unlink()
                            log.info("已清理重复裸硬链接 %s（目标 %s 已存在同 inode）", video, target_video)
                            results.append(
                                StepResult("ok", f"已清理重复裸链接：{video.name}（文件已在 {folder}/{video.name}）")
                            )
                        except OSError as exc:
                            results.append(StepResult("error", f"清理重复裸链接 {video.name} 失败：{exc}"))
                    continue
                results.append(StepResult("warn", f"跳过历史裸视频 {video.name}：目标 {folder}/{video.name} 已存在"))
                continue

            companions: list[Path] = []
            for candidate in files:
                if candidate == video or candidate in moved_subs:
                    continue
                if candidate.suffix.lower() not in SUBTITLE_SUFFIXES:
                    continue
                if _is_tracked(candidate, tracked_paths):
                    continue
                if candidate.stem == video.stem or candidate.stem.startswith(video.stem + "."):
                    dest_sub = target_dir / candidate.name
                    if not dest_sub.exists() and not dest_sub.is_symlink():
                        companions.append(candidate)

            if dry_run:
                extra = f"（含 {len(companions)} 个字幕）" if companions else ""
                results.append(StepResult("ok", f"将整理历史裸视频：{video.name} → {folder}/{video.name}{extra}"))
                moved_subs.update(companions)
                continue

            try:
                target_dir.mkdir(exist_ok=True)
                video.rename(target_video)
                log.info("已整理历史裸视频 %s -> %s", video, target_video)
            except OSError as exc:
                results.append(StepResult("error", f"整理历史裸视频 {video.name} 失败：{exc}"))
                continue

            moved_count = 0
            for sub in companions:
                try:
                    sub.rename(target_dir / sub.name)
                    moved_subs.add(sub)
                    moved_count += 1
                except OSError:
                    continue
            extra = f"（含 {moved_count} 个字幕）" if moved_count else ""
            results.append(StepResult("ok", f"已整理历史裸视频：{video.name} → {folder}/{video.name}{extra}"))
        return results


def _season_folder_for_single_episode(filename: str) -> str | None:
    episode = parse_episode(filename)
    if episode is None:
        return None
    season, _number = episode
    title, _year = parse_release(filename)
    cleaned = sanitize_name(title)
    if not cleaned or cleaned == "未命名":
        return None
    return f"{cleaned} S{season:02d}"


def _remove_empty_dir(path: Path) -> None:
    try:
        if path.is_dir() and not any(path.iterdir()):
            path.rmdir()
    except OSError:
        return


def _collect_shared_group(
    seed: _TorrentEntry,
    owners_by_path: dict[Path, list[_TorrentEntry]],
) -> list[_TorrentEntry]:
    if not seed.mapped_save:
        return [seed]
    found: dict[str, _TorrentEntry] = {seed.infohash: seed}
    queue: list[_TorrentEntry] = [seed]
    while queue:
        current = queue.pop(0)
        if not current.mapped_save:
            continue
        for _raw, parts, _size in current.bare_files:
            abs_path = Path(current.mapped_save, *parts).resolve(strict=False)
            for owner in owners_by_path.get(abs_path, ()):
                if owner.infohash not in found:
                    found[owner.infohash] = owner
                    queue.append(owner)
    return list(found.values())


def _candidate_download_roots(config: AppConfig, default_qb_save: str) -> list[Path]:
    raw_dirs: list[str] = []
    if config.paths.local_prefix:
        raw_dirs.append(config.paths.local_prefix)
    if default_qb_save and in_download_dir(default_qb_save, config.paths.qb_prefix, config.paths.local_prefix):
        mapped = map_save_path(
            default_qb_save,
            config.paths.qb_prefix,
            config.paths.local_prefix,
        )
        if mapped:
            raw_dirs.append(mapped)
    unique: list[Path] = []
    seen: set[Path] = set()
    for text in raw_dirs:
        path = Path(text)
        if not path.is_dir():
            continue
        resolved = path.resolve()
        if resolved not in seen:
            seen.add(resolved)
            unique.append(path)
    return unique


def _choose_folder_name(
    preferred_name: str,
    fallback_name: str,
    *,
    mapped_save: str,
    bare_names: set[str],
) -> str:
    base = sanitize_name(preferred_name or fallback_name)
    candidate = base
    lowered_bare = {item.lower() for item in bare_names}
    save_dir = Path(mapped_save) if mapped_save else None
    index = 1
    while candidate.lower() in lowered_bare or (save_dir is not None and (save_dir / candidate).is_file()):
        suffix = "-dir" if index == 1 else f"-dir-{index}"
        candidate = f"{base}{suffix}"
        index += 1
    return candidate


def _already_in_dedicated_dir(raw_save: str, mapped_save: str, folder: str) -> bool:
    for text in (raw_save, mapped_save):
        if text and Path(text).name.lower() == folder.lower():
            return True
    return False


def _has_destination_conflict(
    mapped_save: str,
    folder: str,
    entries: list[tuple[str, tuple[str, ...], int]],
) -> bool:
    if not mapped_save:
        return False
    target_dir = Path(mapped_save) / folder
    if not target_dir.is_dir():
        return False
    for _raw, parts, _size in entries:
        dest = target_dir.joinpath(*parts)
        if dest.exists() or dest.is_symlink():
            return True
    return False


def _remember_tracked(tracked: set[Path], path: Path) -> None:
    resolved = path.resolve(strict=False)
    tracked.add(resolved)
    tracked.add(Path(str(resolved) + ".!qB"))


def _is_tracked(entry: Path, tracked: set[Path]) -> bool:
    return entry.resolve(strict=False) in tracked


def _is_busy(state: str) -> bool:
    return state.startswith("checking") or state in _BUSY_STATES
