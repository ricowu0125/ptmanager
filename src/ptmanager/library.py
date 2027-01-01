from __future__ import annotations

import logging
import os
import stat
import time
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path

from ptmanager.config import AppConfig
from ptmanager.fsutil import LinkError, place_link
from ptmanager.models import (
    HARDLINK_ERROR_TAG,
    HARDLINK_TAG,
    RESEED_CATEGORY,
    RESEED_TAG,
    StepResult,
)
from ptmanager.naming import (
    DISC_FOLDER_DIRS,
    SUBTITLE_SUFFIXES,
    VIDEO_SUFFIXES,
    is_disc_folder,
    plan_layout,
    split_movie_pack,
)
from ptmanager.paths import in_download_dir, map_save_path, split_rel, split_tags
from ptmanager.tmdb import Identity, TmdbError

log = logging.getLogger("ptmanager.library")


RECENT_SECONDS = 36 * 3600


@dataclass
class _Prepared:
    infohash: str
    name: str
    files: list[tuple[Path, str, int]]


class LibraryService:
    """下载完成后，把已存在的文件硬链接到统一的中文目录。"""

    def __init__(self, config: AppConfig, identifier, subtitles=None):
        self.config = config
        self.identifier = identifier
        self.subtitles = subtitles

    def run(
        self,
        qb,
        *,
        dry_run: bool = False,
        retry_errors: bool = False,
        skip_hashes: set[str] | None = None,
    ) -> tuple[list[StepResult], list[str]]:
        root_text = self.config.hardlink.root
        if not root_text:
            return [StepResult("warn", "还没有硬链接目录。用 /set hardlink_path 或配置 hardlink.root。")], []
        root = Path(root_text)
        if not root.is_dir():
            return [
                StepResult(
                    "error",
                    f"硬链接目录不存在：{root}。请先手动建好，工具不会创建这个根目录。",
                )
            ], []

        results: list[StepResult] = []
        skipped_existing: list[str] = []
        ready: list[str] = []
        now = time.time()
        skipped_hashes = {item.lower() for item in (skip_hashes or set())}
        inode_cache: list[set[tuple[int, int]] | None] = [None]

        def existing_inodes() -> set[tuple[int, int]]:
            if inode_cache[0] is None:
                inode_cache[0] = _scan_inodes(root)
                log.debug("已建立硬链接目录 inode 索引：%d 个文件", len(inode_cache[0]))
            return inode_cache[0]

        def record_inode(key: tuple[int, int] | None) -> None:
            if key is not None and inode_cache[0] is not None:
                inode_cache[0].add(key)

        for torrent in qb.torrents(torrent_filter="completed"):
            infohash = str(torrent.get("hash") or "")
            if infohash.lower() in skipped_hashes:
                continue
            name = str(torrent.get("name") or infohash or "未命名")
            raw_save = str(torrent.get("save_path") or "")
            if not in_download_dir(raw_save, self.config.paths.qb_prefix, self.config.paths.local_prefix):
                log.debug("跳过非配置下载目录任务《%s》：save_path=%s", name, raw_save)
                continue
            tags = set(split_tags(str(torrent.get("tags") or "")))
            category = str(torrent.get("category") or "")
            if self._skipped(tags, category):
                continue
            linked = HARDLINK_TAG in tags and HARDLINK_ERROR_TAG not in tags
            if linked:
                if _recent(torrent, now):
                    ready.append(infohash)
                continue
            if HARDLINK_ERROR_TAG in tags and not retry_errors and not dry_run:
                continue
            outcome, messages = self._one(
                qb,
                torrent,
                root,
                dry_run=dry_run,
                get_inodes=existing_inodes,
                record_inode=record_inode,
            )
            results.extend(messages)
            if outcome == "already_linked":
                skipped_existing.append(name)
                if _recent(torrent, now):
                    ready.append(infohash)
            elif outcome in {"ready", "files"}:
                ready.append(infohash)
        if skipped_existing:
            if len(skipped_existing) <= 5:
                for item_name in skipped_existing:
                    if dry_run:
                        results.append(StepResult("info", f"《{item_name}》已存在硬链接，跳过"))
                    else:
                        results.append(StepResult("info", f"《{item_name}》已在硬链接目录存在，跳过重复硬链接"))
            else:
                if dry_run:
                    results.append(
                        StepResult(
                            "info",
                            f"有 {len(skipped_existing)} 个任务已在硬链接目录存在，将跳过并补打 hardlinked 标签",
                        )
                    )
                else:
                    results.append(
                        StepResult(
                            "info",
                            f"已跳过 {len(skipped_existing)} 个已在硬链接目录存在的任务（已自动补打 hardlinked 标签）",
                        )
                    )
        if not results:
            results.append(StepResult("info", "没有新的已完成任务需要硬链接"))
        return results, ready

    def _skipped(self, tags: set[str], category: str) -> bool:
        options = self.config.hardlink
        return (
            RESEED_TAG in tags
            or category == RESEED_CATEGORY
            or bool(tags.intersection(options.skip_tags))
            or category in set(options.skip_categories)
        )

    def _one(
        self,
        qb,
        torrent: dict,
        root: Path,
        *,
        dry_run: bool,
        get_inodes,
        record_inode,
    ) -> tuple[str, list[StepResult]]:
        name = str(torrent.get("name") or "未命名")
        infohash = str(torrent.get("hash") or "")
        prepared = self._prepare(qb, torrent)
        if isinstance(prepared, str):
            self._mark(qb, infohash, ok=False, dry_run=dry_run)
            return "error", [StepResult("error", f"《{name}》{prepared}")]
        # 如果该任务的所有视频文件已在 hardlink.root 下存在同 inode 硬链接（如之前整理过、MoviePilot 整理过或跨站辅种共享），
        # 直接跳过不再重复调 TMDB 或重复硬链接，并打上 hardlinked 标签。
        inodes: set[tuple[int, int]] | None = None
        videos = [(src, rel) for src, rel, _ in prepared.files if Path(rel).suffix.lower() in VIDEO_SUFFIXES]
        if videos and _any_multi_link(videos):
            inodes = get_inodes()
            if _all_in_inodes(videos, inodes):
                self._mark(qb, infohash, ok=True, dry_run=dry_run)
                log.info("跳过已硬链接任务《%s》：全部视频已在目标目录存在同 inode", name)
                return "already_linked", []
        pack_entries = split_movie_pack(name, prepared.files)
        if pack_entries is not None:
            return self._link_pack(
                qb,
                infohash,
                name,
                pack_entries,
                root,
                dry_run=dry_run,
                inodes=inodes,
                record_inode=record_inode,
            )

        ok, messages = self._link_group(
            name,
            prepared.files,
            root,
            dry_run=dry_run,
            inodes=inodes,
            record_inode=record_inode,
        )
        self._mark(qb, infohash, ok=ok, dry_run=dry_run)
        return ("ready" if ok else "files"), messages

    def _link_pack(
        self,
        qb,
        infohash: str,
        pack_name: str,
        entries: list[tuple[str, list[tuple[Path, str, int]]]],
        root: Path,
        *,
        dry_run: bool,
        inodes: set[tuple[int, int]] | None,
        record_inode,
    ) -> tuple[str, list[StepResult]]:
        log.info("识别为多部电影合集《%s》，共 %d 部影片，逐部刮削硬链接", pack_name, len(entries))
        all_messages: list[StepResult] = []
        any_failed = False
        for entry_name, entry_files in entries:
            entry_videos = [(src, rel) for src, rel, _ in entry_files if Path(rel).suffix.lower() in VIDEO_SUFFIXES]
            if inodes is not None and entry_videos and _all_in_inodes(entry_videos, inodes):
                continue
            ok, msgs = self._link_group(
                entry_name,
                entry_files,
                root,
                dry_run=dry_run,
                inodes=inodes,
                record_inode=record_inode,
            )
            all_messages.extend(msgs)
            if not ok:
                any_failed = True
        self._mark(qb, infohash, ok=not any_failed, dry_run=dry_run)
        if not all_messages:
            all_messages.append(StepResult("info", f"《{pack_name}》合集硬链接已存在"))
        return ("files" if any_failed else "ready"), all_messages

    def _link_group(
        self,
        name: str,
        files: list[tuple[Path, str, int]],
        root: Path,
        *,
        dry_run: bool,
        inodes: set[tuple[int, int]] | None,
        record_inode,
    ) -> tuple[bool, list[StepResult]]:
        try:
            identity = self.identifier.identify(name, [rel for _, rel, _ in files])
        except TmdbError as exc:
            return False, [StepResult("error", f"《{name}》未硬链接：{exc}")]
        if not isinstance(identity, Identity):
            return False, [StepResult("error", f"《{name}》未硬链接：识别结果无效")]
        layout = plan_layout(
            root,
            kind=identity.kind,
            title=identity.title,
            year=identity.year,
            files=[(src, rel) for src, rel, _ in files],
        )
        if isinstance(layout, str):
            return False, [StepResult("error", f"《{name}》未硬链接：{layout}")]
        messages: list[StepResult] = []
        if identity.fallback:
            messages.append(StepResult("warn", f"《{name}》没有中文名，目录使用「{identity.title}」"))
        failed = False
        created_items: list[Path] = []
        created_videos: list[tuple[Path, Path]] = []
        disc_folder = is_disc_folder([rel for _, rel, _ in files])
        for item in layout:
            src_key = _file_inode(item.src)
            if inodes is not None and src_key is not None and src_key in inodes:
                continue
            try:
                status = place_link(item.src, item.dest, root, dry_run=dry_run)
            except LinkError as exc:
                failed = True
                messages.append(StepResult("error", f"《{name}》{exc}"))
                break
            if status in {"created", "would_create"}:
                created_items.append(item.dest)
                if not disc_folder and item.dest.suffix.lower() in VIDEO_SUFFIXES:
                    created_videos.append((item.src, item.dest))
            if status in {"created", "same"}:
                record_inode(src_key)
        if created_items:
            verb = "将硬链接" if dry_run else "硬链接"
            if len(created_items) <= 12:
                for dest in created_items:
                    messages.append(StepResult("ok", f"{verb}《{identity.title}》：{dest.name}"))
            else:
                messages.append(
                    StepResult("ok", f"{verb}《{identity.title}》：共 {len(created_items)} 个文件（含原盘/多集）")
                )
        if failed:
            return False, messages
        if not dry_run and self.subtitles is not None and self.config.subtitles.enabled and created_videos:
            messages.extend(self._ensure_subtitles(identity, created_videos))
        if not messages:
            messages.append(StepResult("info", f"《{identity.title}》硬链接已存在"))
        return True, messages

    def _ensure_subtitles(self, identity: Identity, videos: list[tuple[Path, Path]]) -> list[StepResult]:
        downloaded: list[tuple[str, str]] = []
        not_found = 0
        for src, dest in videos:
            try:
                outcome = self.subtitles.ensure_for_video(
                    dest,
                    src_name=src.name,
                    title=identity.title,
                    year=identity.year,
                    kind=identity.kind,
                    dry_run=False,
                )
            except Exception as exc:
                log.warning("《%s》自动下载字幕异常：%s", identity.title, exc)
                continue
            if outcome.status == "downloaded" and outcome.path is not None:
                downloaded.append((outcome.path.name, outcome.provider))
            elif outcome.status == "not_found":
                not_found += 1
        out: list[StepResult] = []
        if len(downloaded) <= 6:
            for fname, provider in downloaded:
                out.append(StepResult("ok", f"中文字幕《{identity.title}》：{fname}（{provider}）"))
        else:
            out.append(StepResult("ok", f"中文字幕《{identity.title}》：已下载 {len(downloaded)} 集外挂中字"))
        if not_found and not downloaded:
            out.append(StepResult("info", f"中文字幕《{identity.title}》：暂未匹配到外挂中字（可稍后 /sub 补齐）"))
        elif not_found:
            out.append(StepResult("info", f"中文字幕《{identity.title}》：另有 {not_found} 集暂未匹配到外挂中字"))
        return out

    def _prepare(self, qb, torrent: dict) -> _Prepared | str:
        infohash = str(torrent.get("hash") or "")
        save_path = map_save_path(
            str(torrent.get("save_path") or ""),
            self.config.paths.qb_prefix,
            self.config.paths.local_prefix,
        )
        if not save_path:
            return "没有保存路径"
        try:
            remote_files = qb.files(infohash)
        except Exception as exc:
            return f"读取文件列表失败：{exc}"
        raw_rels = [str(item.get("name") or "") for item in remote_files]
        disc_folder = is_disc_folder(raw_rels)
        prepared: list[tuple[Path, str, int]] = []
        for item in remote_files:
            rel_text = str(item.get("name") or "")
            parts = split_rel(rel_text)
            if parts is None:
                return f"包含不安全的路径：{rel_text}"
            rel = "/".join(parts)
            if _excluded(rel, self.config.hardlink.exclude):
                continue
            suffix = Path(rel).suffix.lower()
            in_disc = disc_folder and any(p.lower() in DISC_FOLDER_DIRS for p in parts)
            if not in_disc and suffix not in VIDEO_SUFFIXES and suffix not in SUBTITLE_SUFFIXES:
                continue
            if float(item.get("progress") or 0) < 0.999:
                if suffix in VIDEO_SUFFIXES or in_disc:
                    return f"文件还没下完：{rel}"
                continue
            src = Path(save_path, *parts)
            size = int(item.get("size") or 0)
            if not src.is_file():
                if suffix in VIDEO_SUFFIXES or in_disc:
                    return f"本地文件不存在：{src}"
                continue
            if size and src.stat().st_size != size:
                if suffix in VIDEO_SUFFIXES or in_disc:
                    return f"本地文件大小不一致：{src}"
                continue
            prepared.append((src, rel, size))
        if not any(Path(rel).suffix.lower() in VIDEO_SUFFIXES for _, rel, _ in prepared):
            return "没有可硬链接的视频文件"
        return _Prepared(infohash, str(torrent.get("name") or ""), prepared)

    def _mark(self, qb, infohash: str, *, ok: bool, dry_run: bool) -> None:
        if dry_run or not infohash or not hasattr(qb, "add_tags"):
            return
        try:
            if ok:
                qb.add_tags(infohash, [HARDLINK_TAG])
                qb.remove_tags(infohash, [HARDLINK_ERROR_TAG])
            else:
                qb.add_tags(infohash, [HARDLINK_ERROR_TAG])
        except Exception:
            return


def _scan_inodes(root: Path) -> set[tuple[int, int]]:
    inodes: set[tuple[int, int]] = set()
    for dirpath, _dirnames, filenames in os.walk(root):
        for filename in filenames:
            try:
                st = os.lstat(os.path.join(dirpath, filename))
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                inodes.add((st.st_dev, st.st_ino))
    return inodes


def _file_inode(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def _any_multi_link(files: list[tuple[Path, str]]) -> bool:
    for src, _rel in files:
        try:
            if src.stat().st_nlink >= 2:
                return True
        except OSError:
            continue
    return False


def _all_in_inodes(files: list[tuple[Path, str]], inodes: set[tuple[int, int]]) -> bool:
    for src, _rel in files:
        key = _file_inode(src)
        if key is None or key not in inodes:
            return False
    return True


def _excluded(rel: str, patterns: list[str]) -> bool:
    name = Path(rel).name
    return any(fnmatch(rel, pattern) or fnmatch(name, pattern) for pattern in patterns)


def _recent(torrent: dict, now: float) -> bool:
    try:
        stamp = int(torrent.get("completion_on") or 0)
    except (TypeError, ValueError):
        return False
    return stamp > 0 and 0 <= now - stamp <= RECENT_SECONDS
