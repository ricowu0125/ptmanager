from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
import logging
import os
import random
import re
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

from ptmanager.config import AppConfig, SiteConfig
from ptmanager.db import Database
from ptmanager.fsutil import LinkError, place_link
from ptmanager.matcher import plan_match
from ptmanager.models import (
    RESEED_CATEGORY,
    RESEED_TAG,
    FileNode,
    LocalTorrent,
    ParsedTorrent,
    SearchHit,
    StepResult,
)
from ptmanager.naming import VIDEO_SUFFIXES, parse_release
from ptmanager.paths import in_download_dir, map_save_path, safe_parts, split_rel, split_tags, unmap_save_path
from ptmanager.qbittorrent import QbError
from ptmanager.sites.nexusphp import NexusPHPAdapter, SiteError, is_placeholder
from ptmanager.textutil import human_bytes
from ptmanager.timeutil import age_seconds, days_ago_text, now_text, today_text
from ptmanager.torrent import parse_torrent

log = logging.getLogger("ptmanager.reseed")
_ACTIVE = {"uploading", "stalledUP", "queuedUP", "forcedUP"}
_KEEP = {"mismatch", "seeding", "checking", "added"}
# 站点出现网络超时或触发人机验证/Cloudflare 盾时自动冷却，防止后台辅种反复戳风控
_SITE_COOLDOWN_UNTIL: dict[str, float] = {}
_SITE_COOLDOWN_SECONDS = 30 * 60
_SITE_CHALLENGE_COOLDOWN_SECONDS = 6 * 3600


def clear_site_cooldown(site_id: str | None = None) -> None:
    """用户更新 Cookie / 通用 UA 或手动重载后立即解除对应站点（或全部站点）的辅种冷却。"""
    if site_id is None:
        _SITE_COOLDOWN_UNTIL.clear()
    else:
        _SITE_COOLDOWN_UNTIL.pop(site_id, None)


def _cooldown_seconds_for(exc: SiteError) -> float:
    text = str(exc).lower()
    if any(token in text for token in ("人机验证", "cloudflare", "403", "未登录", "cookie", "captcha")):
        return float(_SITE_CHALLENGE_COOLDOWN_SECONDS)
    return float(_SITE_COOLDOWN_SECONDS)


class ReseedService:
    def __init__(
        self,
        config: AppConfig,
        db: Database,
        *,
        adapter_factory: Callable[[SiteConfig], NexusPHPAdapter] | None = None,
    ):
        self.config = config
        self.db = db
        self._mirror_note = False
        self._adapter_factory = adapter_factory

    def run(
        self,
        qb,
        *,
        dry_run: bool = False,
        limit: int | None = None,
        respect_cooldown: bool = False,
    ) -> list[StepResult]:
        results = self.promote(qb, dry_run=dry_run)
        if not self.config.reseed.enabled:
            results.append(StepResult("warn", "辅种已在配置里关闭"))
            return results
        locals_, notes = load_locals(
            qb,
            qb_prefix=self.config.paths.qb_prefix,
            local_prefix=self.config.paths.local_prefix,
        )
        results.extend(notes)
        if not locals_:
            results.append(StepResult("info", "没有可用于辅种的已完成任务"))
            return results
        budget = self.config.reseed.max_new_per_run if limit is None else max(0, limit)
        stats = {"added": 0, "checked": 0, "small": 0, "existing": 0}
        self._from_watch(qb, locals_, stats, budget, dry_run, results)
        if stats["added"] < budget:
            self._from_sites(
                qb,
                locals_,
                stats,
                budget,
                dry_run,
                results,
                respect_cooldown=respect_cooldown,
            )
        if not dry_run:
            results.extend(self.promote(qb, dry_run=False))
        verb = "将添加" if dry_run else "已添加"
        results.append(
            StepResult(
                "info",
                f"辅种{'预览' if dry_run else '完成'}：{verb} {stats['added']} 个，"
                f"检查 {stats['checked']} 个种子，跳过小种子 {stats['small']} 个。"
                "校验到 100% 才会开始做种。",
            )
        )
        return results

    def search_for(self, qb, infohashes: set[str], *, dry_run: bool = False) -> list[StepResult]:
        """只为刚完成硬链接的这些任务做一轮辅种，不重复跑校验推进。"""
        if not self.config.reseed.enabled:
            return [StepResult("warn", "辅种已在配置里关闭")]
        wanted = {item.lower() for item in infohashes if item}
        if not wanted:
            return []
        locals_, notes = load_locals(
            qb,
            qb_prefix=self.config.paths.qb_prefix,
            local_prefix=self.config.paths.local_prefix,
        )
        locals_ = [item for item in locals_ if item.infohash.lower() in wanted]
        results = list(notes)
        if not locals_:
            return results
        budget = self.config.reseed.max_new_per_run
        stats = {"added": 0, "checked": 0, "small": 0, "existing": 0}
        searched_sites = self._from_sites(qb, locals_, stats, budget, dry_run, results, respect_cooldown=True)
        verb = "将添加" if dry_run else "已添加"
        if stats["added"] > 0:
            sites_text = "、".join(searched_sites) or "站点"
            results.append(
                StepResult(
                    "ok",
                    f"自动辅种（{sites_text}）：{verb} {stats['added']} 个，检查 {stats['checked']} 个候选，校验通过后自动做种。",
                )
            )
        elif searched_sites:
            sites_text = "、".join(searched_sites)
            results.append(
                StepResult(
                    "info",
                    f"自动辅种已查（{sites_text}）：检查 {stats['checked']} 个候选，暂无可辅种资源",
                )
            )
        elif not any(item.level in {"warn", "error"} for item in results):
            results.append(
                StepResult(
                    "info",
                    "自动辅种：暂无其他已配置站点可辅种",
                )
            )
        return results

    def promote(self, qb, *, dry_run: bool = False) -> list[StepResult]:
        if not dry_run:
            self._adopt(qb)
        results: list[StepResult] = []
        for row in self.db.reseed_by_status(("added", "checking")):
            info = qb.torrent(row["remote_hash"])
            name = row["name"] or row["remote_hash"]
            age = age_seconds(row["updated_at"], self.config.scheduler.timezone)
            if info is None:
                if age < self.config.reseed.mismatch_grace_seconds:
                    continue
                self._update(row, "error", "客户端里找不到这个任务", dry_run)
                results.append(StepResult("warn", f"《{name}》在客户端里找不到"))
                continue
            state = str(info.get("state") or "")
            progress = float(info.get("progress") or 0)
            if _busy(state):
                continue
            if progress >= 0.999:
                if not dry_run and state not in _ACTIVE:
                    qb.start(row["remote_hash"])
                message = "校验完成，已开始做种" if not dry_run else "校验已完成，将开始做种"
                self._update(row, "seeding", message, dry_run)
                results.append(StepResult("ok", f"《{name}》：{message}"))
                continue
            if age < self.config.reseed.mismatch_grace_seconds:
                continue
            message = f"校验进度只有 {progress:.1%}，未开始做种"
            if not dry_run and self.config.reseed.remove_on_mismatch:
                try:
                    qb.delete(row["remote_hash"])
                    message += "。已从客户端移除任务，磁盘文件还在"
                except QbError as exc:
                    message += f"。移除任务失败：{exc}"
            self._update(row, "mismatch", message, dry_run)
            results.append(StepResult("warn", f"《{name}》：{message}"))
        return results

    def _from_watch(self, qb, locals_, stats, budget, dry_run, results) -> None:
        watch = self.config.reseed.watch_dir
        if not watch:
            return
        folder = Path(watch)
        if not folder.is_dir():
            results.append(StepResult("warn", f"辅种监听目录不存在：{folder}"))
            return
        paths = sorted({*folder.glob("*.torrent"), *folder.glob("*.TORRENT")})
        for path in paths:
            if stats["added"] >= budget:
                break
            if path.name.startswith("."):
                continue
            try:
                data = path.read_bytes()
                parsed = parse_torrent(data)
            except (OSError, ValueError) as exc:
                results.append(StepResult("error", f"无法解析 {path.name}：{exc}"))
                continue
            if self._consider(qb, locals_, parsed, data, "watch", stats, dry_run, results):
                stats["added"] += 1

    def _from_sites(
        self,
        qb,
        locals_,
        stats,
        budget,
        dry_run,
        results,
        *,
        respect_cooldown: bool = False,
    ) -> list[str]:
        sites = [
            site
            for site in self.config.sites
            if site.type == "nexusphp" and not is_placeholder(site.url)
        ]
        if not sites and not self.config.reseed.watch_dir:
            results.append(StepResult("info", "还没有配置可用于辅种的站点，也没有 reseed.watch_dir"))
            return []
        ordered = sorted(locals_, key=lambda item: item.total_bytes, reverse=True)
        groups = _group_locals_by_content(ordered)
        day = today_text(self.config.scheduler.timezone)
        cooldown_days = max(1, int(self.config.reseed.search_cooldown_days))
        since_day = days_ago_text(self.config.scheduler.timezone, cooldown_days - 1)
        searched_sites: list[str] = []
        now_mono = time.monotonic()
        state_lock = threading.Lock()

        def scan_site(site: SiteConfig) -> None:
            with state_lock:
                if stats["added"] >= budget:
                    return
            if not site.cookie:
                with state_lock:
                    results.append(StepResult("warn", f"{site.name} 未配置 Cookie，跳过辅种搜索"))
                return
            if respect_cooldown and _SITE_COOLDOWN_UNTIL.get(site.id, 0.0) > now_mono:
                log.debug("站点 %s 处于风控/网络故障冷却期，本轮后台辅种暂跳过", site.id)
                return
            site_domain = _root_domain(site.url)
            searched = 0
            adapter = self._make_adapter(site)
            try:
                with adapter.open_client() as client:
                    for group in groups:
                        with state_lock:
                            if stats["added"] >= budget:
                                break
                        if searched >= self.config.reseed.max_locals_per_run:
                            break
                        if all(self.db.searched_within(site.id, item.infohash, since_day) for item in group):
                            continue
                        if _group_already_on_site(group, site.id, site_domain):
                            if not dry_run:
                                for item in group:
                                    self.db.mark_searched(site.id, item.infohash, day)
                            continue
                        local = group[0]
                        searched += 1
                        hits = []
                        failed_site = False
                        for query_text in _queries(local.name):
                            try:
                                hits = adapter.search(client, query_text)
                            except SiteError as exc:
                                with state_lock:
                                    results.append(StepResult("error", f"{site.name} 搜索《{local.name}》失败：{exc}"))
                                _SITE_COOLDOWN_UNTIL[site.id] = time.monotonic() + _cooldown_seconds_for(exc)
                                failed_site = True
                                break
                            self._pause()
                            if hits:
                                break
                        if failed_site:
                            break
                        with state_lock:
                            if site.name not in searched_sites:
                                searched_sites.append(site.name)
                        _SITE_COOLDOWN_UNTIL.pop(site.id, None)
                        candidates = _filter_hits_by_size(hits, local, locals_)[: self.config.reseed.max_hits_per_site]
                        log.info(
                            "辅种检索 %s [%d/%d]《%s》：搜索命中 %d 条，体积初筛 %d 条",
                            site.id,
                            searched,
                            self.config.reseed.max_locals_per_run,
                            local.name[:60],
                            len(hits),
                            len(candidates),
                        )
                        done = True
                        for hit in candidates:
                            with state_lock:
                                if stats["added"] >= budget:
                                    done = False
                                    break
                            try:
                                data, from_cache = self._download(adapter, client, site.id, hit)
                            except SiteError as exc:
                                with state_lock:
                                    results.append(StepResult("warn", f"{site.name} #{hit.torrent_id}：{exc}"))
                                self._pause()
                                continue
                            if not from_cache:
                                self._pause()
                            try:
                                parsed = parse_torrent(data)
                            except ValueError as exc:
                                with state_lock:
                                    results.append(StepResult("warn", f"{site.name} #{hit.torrent_id} 不是有效种子：{exc}"))
                                continue
                            with state_lock:
                                if stats["added"] >= budget:
                                    done = False
                                    break
                                if self._consider(qb, locals_, parsed, data, site.id, stats, dry_run, results):
                                    stats["added"] += 1
                        if done and not dry_run:
                            for item in group:
                                self.db.mark_searched(site.id, item.infohash, day)
            except SiteError as exc:
                _SITE_COOLDOWN_UNTIL[site.id] = time.monotonic() + _cooldown_seconds_for(exc)
                with state_lock:
                    results.append(StepResult("error", f"{site.name}：{exc}"))

        if len(sites) > 1 and self._adapter_factory is None:
            with ThreadPoolExecutor(max_workers=min(3, len(sites))) as pool:
                list(pool.map(scan_site, sites))
        else:
            for site in sites:
                scan_site(site)
        return searched_sites

    def _make_adapter(self, site: SiteConfig) -> NexusPHPAdapter:
        if self._adapter_factory is not None:
            return self._adapter_factory(site)
        return NexusPHPAdapter(
            site,
            self.config.http,
            fallback_proxy=self.config.telegram.proxy,
            db=self.db,
            timezone=self.config.scheduler.timezone,
        )

    def _consider(self, qb, locals_, parsed: ParsedTorrent, data: bytes, site_id: str, stats, dry_run: bool, results) -> bool:
        remote_hash = parsed.infohash.lower()
        if any(item.infohash == remote_hash for item in locals_):
            return False
        if not _big_enough(self.config, parsed):
            stats["small"] += 1
            return False
        existing = qb.torrent(remote_hash)
        if existing:
            if not dry_run:
                self._adopt_torrent(existing, parsed.name, site_id)
            return False
        stats["checked"] += 1
        matches = _rank(locals_, parsed.files)
        chosen = None
        for local, plan in matches:
            row = self.db.get_reseed(local.infohash, remote_hash)
            if row and row["status"] in _KEEP:
                continue
            chosen = (local, plan)
            break
        if chosen is None:
            return False
        local, plan = chosen
        save_path, ready = self._save_path(local, parsed, plan, dry_run, results)
        if not ready or save_path is None:
            return False
        label = "相同目录" if plan.mode == "same_layout" else "硬链接对照"
        summary = f"《{parsed.name}》←《{local.name}》（{label}，{human_bytes(parsed.total_bytes)}）"
        if dry_run:
            results.append(StepResult("ok", f"将添加{summary}"))
            return True
        tags = [RESEED_TAG, f"from-{site_id}"]
        try:
            qb.add_torrent(
                data,
                save_path=save_path,
                category=RESEED_CATEGORY,
                tags=tags,
                stopped=True,
            )
        except QbError as exc:
            again = qb.torrent(remote_hash)
            if again:
                self._adopt_torrent(again, parsed.name, site_id)
                return False
            results.append(StepResult("error", f"添加{summary}失败：{exc}"))
            return False
        stamp = now_text(self.config.scheduler.timezone)
        self.db.save_reseed(
            source_hash=local.infohash,
            remote_hash=remote_hash,
            site_id=site_id,
            name=parsed.name,
            status="checking",
            message="已添加，等待校验",
            save_path=save_path,
            now=stamp,
        )
        try:
            qb.recheck(remote_hash)
        except QbError as exc:
            results.append(StepResult("warn", f"{summary}已添加，但校验请求失败：{exc}"))
        results.append(StepResult("ok", f"已添加{summary}"))
        return True

    def _save_path(self, local, parsed, plan, dry_run, results) -> tuple[str | None, bool]:
        if plan.mode == "same_layout":
            base = str(Path(local.save_path) / plan.subpath) if plan.subpath else local.save_path
            return (
                unmap_save_path(base, self.config.paths.qb_prefix, self.config.paths.local_prefix),
                True,
            )
        root_text = self.config.reseed.mirror_root
        if not root_text:
            if not self._mirror_note:
                self._mirror_note = True
                results.append(
                    StepResult(
                        "warn",
                        "有种子的目录结构和本地不一致。配置 reseed.mirror_root（必须和下载在同一块磁盘）后才能为它们做硬链接。",
                    )
                )
            return None, False
        root = Path(root_text)
        if not root.is_dir():
            if not self._mirror_note:
                self._mirror_note = True
                results.append(
                    StepResult(
                        "error",
                        f"辅种硬链接目录不存在：{root}。请先手动创建，并且它要和下载目录在同一块磁盘。",
                    )
                )
            return None, False
        try:
            base = _materialize(root, parsed.infohash, plan.links, dry_run=dry_run)
        except LinkError as exc:
            results.append(StepResult("error", f"《{parsed.name}》无法硬链接：{exc}"))
            return None, False
        return (
            unmap_save_path(str(base), self.config.paths.qb_prefix, self.config.paths.local_prefix),
            True,
        )

    def _download(self, adapter, client, site_id: str, hit) -> tuple[bytes, bool]:
        folder = Path(self.config.data_dir) / "torrent-cache"
        folder.mkdir(parents=True, exist_ok=True)
        safe_id = re.sub(r"[^A-Za-z0-9_-]", "_", hit.torrent_id)
        path = folder / f"{site_id}-{safe_id}.torrent"
        if path.is_file():
            cached = path.read_bytes()
            if cached.startswith(b"d"):
                return cached, True
        data = adapter.download(client, hit)
        path.write_bytes(data)
        return data, False

    def _adopt(self, qb) -> None:
        for torrent in qb.torrents():
            self._adopt_torrent(torrent, str(torrent.get("name") or ""), "client")

    def _adopt_torrent(self, torrent: dict, name: str, site_id: str) -> None:
        tags = set(split_tags(str(torrent.get("tags") or "")))
        infohash = str(torrent.get("hash") or "").lower()
        if RESEED_TAG not in tags or not infohash or self.db.has_remote(infohash):
            return
        progress = float(torrent.get("progress") or 0)
        state = str(torrent.get("state") or "")
        status = "seeding" if progress >= 0.999 and not _busy(state) else "checking"
        self.db.save_reseed(
            source_hash="",
            remote_hash=infohash,
            site_id=site_id,
            name=name,
            status=status,
            message="从客户端认领的辅种任务",
            save_path=str(torrent.get("save_path") or ""),
            now=now_text(self.config.scheduler.timezone),
        )

    def _update(self, row: dict, status: str, message: str, dry_run: bool) -> None:
        if dry_run:
            return
        self.db.update_reseed(
            row["source_hash"],
            row["remote_hash"],
            status=status,
            message=message,
            now=now_text(self.config.scheduler.timezone),
        )

    def _pause(self) -> None:
        base = self.config.reseed.pause_seconds
        if base > 0:
            jitter = random.uniform(0.0, min(2.0, base * 0.25))
            time.sleep(base + jitter)


def load_locals(
    qb,
    *,
    qb_prefix: str = "",
    local_prefix: str = "",
) -> tuple[list[LocalTorrent], list[StepResult]]:
    found: list[LocalTorrent] = []
    notes: list[StepResult] = []
    missing = 0
    for torrent in qb.torrents(torrent_filter="completed"):
        name = str(torrent.get("name") or torrent.get("hash") or "未命名")
        category = str(torrent.get("category") or "")
        tags = split_tags(str(torrent.get("tags") or ""))
        if RESEED_TAG in tags or category == RESEED_CATEGORY:
            continue
        if float(torrent.get("progress") or 0) < 0.999:
            continue
        infohash = str(torrent.get("hash") or "").lower()
        raw_save = str(torrent.get("save_path") or "")
        if not in_download_dir(raw_save, qb_prefix, local_prefix):
            continue
        save_path = map_save_path(raw_save, qb_prefix, local_prefix)
        if not infohash or not save_path:
            missing += 1
            if missing <= 8:
                notes.append(StepResult("warn", f"跳过《{name}》：没有保存路径"))
            continue
        try:
            raw_files = qb.files(infohash)
        except Exception as exc:
            notes.append(StepResult("warn", f"跳过《{name}》：无法读取文件（{exc}）"))
            continue
        nodes: list[FileNode] = []
        absent = False
        for item in raw_files:
            if float(item.get("progress") or 0) < 0.999:
                continue
            parts = split_rel(str(item.get("name") or ""))
            if parts is None:
                absent = True
                break
            abs_path = Path(save_path, *parts)
            if not abs_path.is_file():
                absent = True
                break
            nodes.append(FileNode(parts, int(item.get("size") or 0), str(abs_path)))
        if absent or not nodes:
            missing += 1
            if missing <= 8:
                notes.append(StepResult("warn", f"跳过《{name}》：有文件不在磁盘上"))
            continue
        found.append(
            LocalTorrent(
                infohash=infohash,
                name=name,
                category=category,
                tags=tags,
                save_path=save_path,
                files=tuple(nodes),
                tracker=str(torrent.get("tracker") or ""),
            )
        )
    if missing > 8:
        notes.append(StepResult("info", f"另有 {missing - 8} 个任务因为文件不在磁盘上被跳过"))
    return found, notes


def _rank(locals_: list[LocalTorrent], remote_files: tuple[FileNode, ...]):
    found = []
    index: dict[int, list[LocalTorrent]] = {}
    for local in locals_:
        seen: set[int] = set()
        for node in local.files:
            if node.size in seen:
                continue
            seen.add(node.size)
            index.setdefault(node.size, []).append(local)
    if not remote_files:
        return []
    largest = max(node.size for node in remote_files)
    seen_hash: set[str] = set()
    for local in index.get(largest, []):
        if local.infohash in seen_hash:
            continue
        seen_hash.add(local.infohash)
        plan = plan_match(list(local.files), list(remote_files))
        if plan is not None:
            found.append((0 if plan.mode == "same_layout" else 1, local.name, local, plan))
    found.sort(key=lambda item: (item[0], item[1]))
    return [(item[2], item[3]) for item in found]


def _materialize(root: Path, infohash: str, links, *, dry_run: bool) -> Path:
    base = root / infohash
    if safe_parts((infohash,)) is None:
        raise LinkError("种子哈希不能作为目录名")
    for src_text, parts in links:
        cleaned = safe_parts(parts)
        if cleaned is None:
            raise LinkError("种子路径不安全")
        place_link(Path(src_text), base.joinpath(*cleaned), root, dry_run=dry_run)
    return base


def _big_enough(config: AppConfig, parsed: ParsedTorrent) -> bool:
    return (
        parsed.total_bytes >= config.reseed.min_total_bytes
        and parsed.largest_file >= config.reseed.min_largest_file_bytes
    )


def _busy(state: str) -> bool:
    return state.startswith("checking") or state in {"moving", "allocating", "metaDL", "queuedDL"}


def _query(name: str) -> str:
    cleaned = name.replace(".", " ").replace("_", " ")
    return re.sub(r"\s+", " ", cleaned).strip()[:150]


def _queries(name: str) -> list[str]:
    """辅种优先用清洗后的「片名+年份」单次检索，避免先用长发布名查 0 命中再二次查把请求量翻倍。"""
    title, year = parse_release(name)
    cleaned_title = re.sub(r"\s+", " ", title).strip()
    if len(cleaned_title) >= 2:
        short_query = f"{cleaned_title} {year}".strip() if year else cleaned_title
        return [short_query[:120]]
    primary = _query(name)
    return [primary] if primary else []


def _root_domain(url: str) -> str:
    host = (urlparse(url).hostname or "").lower().strip(".")
    parts = host.split(".")
    if len(parts) >= 2:
        return ".".join(parts[-2:])
    return host


def _group_locals_by_content(locals_: list[LocalTorrent]) -> list[list[LocalTorrent]]:
    """按最大文件的 inode 将跨站同源任务归为一组，避免对同一部片重复搜多次。"""
    grouped: dict[object, list[LocalTorrent]] = {}
    order: list[object] = []
    for item in locals_:
        key: object = item.infohash
        if item.files:
            largest = max(item.files, key=lambda node: node.size)
            if largest.abs_path:
                try:
                    st = os.stat(largest.abs_path)
                    key = (st.st_dev, st.st_ino)
                except OSError:
                    key = (largest.abs_path, largest.size)
        if key not in grouped:
            grouped[key] = []
            order.append(key)
        grouped[key].append(item)
    return [grouped[key] for key in order]


def _group_already_on_site(group: list[LocalTorrent], site_id: str, site_domain: str) -> bool:
    tag_marker = f"from-{site_id}".lower()
    for item in group:
        if any(tag.lower() == tag_marker for tag in item.tags):
            return True
        if site_domain and item.tracker and _root_domain(item.tracker) == site_domain:
            return True
    return False


def _filter_hits_by_size(
    hits: list[SearchHit],
    primary: LocalTorrent,
    all_locals: list[LocalTorrent],
) -> list[SearchHit]:
    """利用搜索页解析出的体积提前剔除不可能匹配的候选，大幅减少无效 .torrent 下载。"""
    matched: list[SearchHit] = []
    for hit in hits:
        if hit.size_bytes <= 0:
            matched.append(hit)
            continue
        if _size_can_match(hit.size_bytes, primary) or any(
            _size_can_match(hit.size_bytes, other) for other in all_locals if other is not primary
        ):
            matched.append(hit)
    return matched


def _size_can_match(remote_bytes: int, local: LocalTorrent) -> bool:
    total = local.total_bytes
    if total <= 0:
        return True
    margin = max(int(total * 0.03), 50 * 1024 * 1024)
    if abs(remote_bytes - total) <= margin:
        return True
    # 本地是多集剧集/合集包时，远端有可能是其中的单集或子集
    video_count = sum(1 for node in local.files if Path(node.parts[-1]).suffix.lower() in VIDEO_SUFFIXES)
    if video_count >= 2 and remote_bytes <= total + margin:
        return True
    return False
