from __future__ import annotations

import time
from pathlib import Path

from ptmanager.config import AppConfig
from ptmanager.models import RESEED_CATEGORY, RESEED_TAG, StepResult
from ptmanager.naming import SUBTITLE_SUFFIXES, VIDEO_SUFFIXES, sanitize_name
from ptmanager.paths import map_save_path, split_rel, split_tags
from ptmanager.qbittorrent import QbError

_BUSY_STATES = {"moving", "allocating", "metaDL", "missingFiles", "error"}
_TEMP_SUFFIXES = {".!qb", ".part", ".tmp", ".downloading", ".crdownload"}


class DownloadLayoutService:
    """防止下载根目录出现裸 mkv/mp4 等视频文件，并安全整理已有 qB 任务与历史遗留裸视频。"""

    def __init__(self, config: AppConfig, *, min_orphan_age_seconds: float = 60.0):
        self.config = config
        self.min_orphan_age_seconds = max(0.0, min_orphan_age_seconds)

    def run(self, qb, *, dry_run: bool = False) -> tuple[list[StepResult], set[str]]:
        results: list[StepResult] = []
        wrapped_hashes: set[str] = set()
        enforce = self.config.qbittorrent.enforce_subfolder
        tidy_orphans = self.config.qbittorrent.tidy_orphans
        if not enforce and not tidy_orphans:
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
                if enforce and prefs.get("torrent_content_layout") != "Subfolder":
                    if dry_run:
                        results.append(
                            StepResult("ok", "将把 qBittorrent 默认内容布局设为 Subfolder（自动创建子文件夹）")
                        )
                    elif hasattr(qb, "set_preferences"):
                        try:
                            qb.set_preferences({"torrent_content_layout": "Subfolder"})
                            results.append(
                                StepResult("ok", "已将 qBittorrent 默认内容布局设为 Subfolder，新下载将自动包裹文件夹")
                            )
                        except QbError as exc:
                            results.append(StepResult("warn", f"设置 qBittorrent 自动创建子文件夹失败：{exc}"))

        tracked_paths: set[Path] = set()
        complete_inventory = True
        torrents = qb.torrents()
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
                if mapped_save:
                    _remember_tracked(tracked_paths, Path(mapped_save, *parts))

            if not enforce or not infohash or not parsed_entries:
                continue
            tags = set(split_tags(str(torrent.get("tags") or "")))
            category = str(torrent.get("category") or "")
            if RESEED_TAG in tags or category == RESEED_CATEGORY:
                continue
            state = str(torrent.get("state") or "")
            if _is_busy(state):
                continue

            bare = [(raw_name, parts, size) for raw_name, parts, size in parsed_entries if len(parts) == 1]
            bare_videos = [entry for entry in bare if Path(entry[1][0]).suffix.lower() in VIDEO_SUFFIXES]
            if not bare_videos:
                continue

            primary_video = max(bare_videos, key=lambda entry: (entry[2], entry[1][0]))
            preferred_base = name if len(bare_videos) > 1 and name else Path(primary_video[1][0]).stem
            folder = _choose_folder_name(
                preferred_base,
                name,
                mapped_save=mapped_save,
                bare_names={entry[1][0] for entry in bare},
            )
            if _already_in_dedicated_dir(raw_save, mapped_save, folder):
                continue
            if _has_destination_conflict(mapped_save, folder, parsed_entries):
                results.append(StepResult("warn", f"《{name}》无法自动套文件夹：目标 {folder}/ 内已有同名文件"))
                continue

            if dry_run:
                wrapped_hashes.add(infohash)
                results.append(StepResult("ok", f"将把 qB 任务《{name}》套入文件夹：{folder}/"))
                continue

            if not hasattr(qb, "rename_file"):
                continue

            renamed_any = False
            failed_msg = ""
            for raw_name, parts, _size in parsed_entries:
                rel_joined = "/".join(parts)
                new_path = f"{folder}/{rel_joined}"
                try:
                    qb.rename_file(infohash, raw_name, new_path)
                    renamed_any = True
                    if mapped_save:
                        _remember_tracked(tracked_paths, Path(mapped_save, folder, *parts))
                except QbError as exc:
                    failed_msg = str(exc)
                    break
            if failed_msg:
                results.append(StepResult("warn", f"《{name}》套文件夹未完成：{failed_msg}"))
            elif renamed_any:
                wrapped_hashes.add(infohash)
                results.append(StepResult("ok", f"已将 qB 任务《{name}》套入文件夹：{folder}/（不影响做种）"))

        if tidy_orphans:
            if not complete_inventory:
                results.append(StepResult("warn", "部分 qB 任务文件列表读取失败，本轮暂不整理磁盘历史裸视频，以免误动做种文件"))
            else:
                roots = _candidate_download_roots(self.config, default_qb_save)
                for root in roots:
                    results.extend(
                        self._tidy_orphan_dir(root, tracked_paths, dry_run=dry_run)
                    )

        return results, wrapped_hashes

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
                continue
            videos.append(entry)

        results: list[StepResult] = []
        moved_subs: set[Path] = set()
        for video in videos:
            folder = _choose_folder_name(
                video.stem,
                video.name,
                mapped_save=str(root),
                bare_names={video.name},
            )
            target_dir = root / folder
            target_video = target_dir / video.name
            if target_video.exists() or target_video.is_symlink():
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


def _candidate_download_roots(config: AppConfig, default_qb_save: str) -> list[Path]:
    raw_dirs: list[str] = []
    if config.paths.local_prefix:
        raw_dirs.append(config.paths.local_prefix)
    if default_qb_save:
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
