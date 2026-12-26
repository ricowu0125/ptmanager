from __future__ import annotations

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
from ptmanager.naming import SUBTITLE_SUFFIXES, VIDEO_SUFFIXES, is_bdmv, plan_layout
from ptmanager.paths import map_save_path, split_rel, split_tags
from ptmanager.tmdb import Identity, TmdbError


RECENT_SECONDS = 36 * 3600


@dataclass
class _Prepared:
    infohash: str
    name: str
    files: list[tuple[Path, str, int]]


class LibraryService:
    """下载完成后，把已存在的文件硬链接到统一的中文目录。"""

    def __init__(self, config: AppConfig, identifier):
        self.config = config
        self.identifier = identifier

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
        ready: list[str] = []
        now = time.time()
        skipped_hashes = {item.lower() for item in (skip_hashes or set())}
        for torrent in qb.torrents(torrent_filter="completed"):
            infohash = str(torrent.get("hash") or "")
            if infohash.lower() in skipped_hashes:
                continue
            name = str(torrent.get("name") or infohash or "未命名")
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
            outcome, messages = self._one(qb, torrent, root, dry_run=dry_run)
            results.extend(messages)
            if outcome in {"ready", "files"}:
                ready.append(infohash)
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

    def _one(self, qb, torrent: dict, root: Path, *, dry_run: bool) -> tuple[str, list[StepResult]]:
        name = str(torrent.get("name") or "未命名")
        infohash = str(torrent.get("hash") or "")
        prepared = self._prepare(qb, torrent)
        if isinstance(prepared, str):
            self._mark(qb, infohash, ok=False, dry_run=dry_run)
            return "error", [StepResult("error", f"《{name}》{prepared}")]
        try:
            identity = self.identifier.identify(name, [rel for _, rel, _ in prepared.files])
        except TmdbError as exc:
            self._mark(qb, infohash, ok=False, dry_run=dry_run)
            return "files", [StepResult("error", f"《{name}》未硬链接：{exc}")]
        if not isinstance(identity, Identity):
            self._mark(qb, infohash, ok=False, dry_run=dry_run)
            return "files", [StepResult("error", f"《{name}》未硬链接：识别结果无效")]
        layout = plan_layout(
            root,
            kind=identity.kind,
            title=identity.title,
            year=identity.year,
            files=[(src, rel) for src, rel, _ in prepared.files],
        )
        if isinstance(layout, str):
            self._mark(qb, infohash, ok=False, dry_run=dry_run)
            return "files", [StepResult("error", f"《{name}》未硬链接：{layout}")]
        messages: list[StepResult] = []
        if identity.fallback:
            messages.append(StepResult("warn", f"《{name}》没有中文名，目录使用「{identity.title}」"))
        failed = False
        created_items: list[Path] = []
        for item in layout:
            try:
                status = place_link(item.src, item.dest, root, dry_run=dry_run)
            except LinkError as exc:
                failed = True
                messages.append(StepResult("error", f"《{name}》{exc}"))
                break
            if status in {"created", "would_create"}:
                created_items.append(item.dest)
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
            self._mark(qb, infohash, ok=False, dry_run=dry_run)
            return "files", messages
        self._mark(qb, infohash, ok=True, dry_run=dry_run)
        if not messages:
            messages.append(StepResult("ok", f"《{identity.title}》硬链接已存在"))
        return "ready", messages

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
        bdmv_disc = is_bdmv(raw_rels)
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
            in_bdmv = bdmv_disc and any(p.lower() in {"bdmv", "certificate"} for p in parts)
            if not in_bdmv and suffix not in VIDEO_SUFFIXES and suffix not in SUBTITLE_SUFFIXES:
                continue
            if float(item.get("progress") or 0) < 0.999:
                if suffix in VIDEO_SUFFIXES or in_bdmv:
                    return f"文件还没下完：{rel}"
                continue
            src = Path(save_path, *parts)
            size = int(item.get("size") or 0)
            if not src.is_file():
                if suffix in VIDEO_SUFFIXES or in_bdmv:
                    return f"本地文件不存在：{src}"
                continue
            if size and src.stat().st_size != size:
                if suffix in VIDEO_SUFFIXES or in_bdmv:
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


def _excluded(rel: str, patterns: list[str]) -> bool:
    name = Path(rel).name
    return any(fnmatch(rel, pattern) or fnmatch(name, pattern) for pattern in patterns)


def _recent(torrent: dict, now: float) -> bool:
    try:
        stamp = int(torrent.get("completion_on") or 0)
    except (TypeError, ValueError):
        return False
    return stamp > 0 and 0 <= now - stamp <= RECENT_SECONDS
