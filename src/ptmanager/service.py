from __future__ import annotations

import logging
import os
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from ptmanager.botcmd import CommandActions, execute
from ptmanager.checkin import CheckinService
from ptmanager.config import AppConfig
from ptmanager.db import Database
from ptmanager.health import HealthMonitor
from ptmanager.layout import DownloadLayoutService
from ptmanager.library import LibraryService
from ptmanager.llmconfig import configure
from ptmanager.logutil import setup_logging, tail_log
from ptmanager.models import HARDLINK_TAG, RESEED_TAG, StepResult
from ptmanager.paths import in_download_dir, split_tags
from ptmanager.qbittorrent import QbError, open_qb
from ptmanager.reseed import ReseedService, clear_site_cooldown
from ptmanager.runner import BusyError, Runner
from ptmanager.search import (
    SearchService,
    extract_download_urls,
    parse_download_args,
    parse_download_indices,
    parse_search_args,
    pick_best_cached_index,
)
from ptmanager.sites.nexusphp import is_placeholder
from ptmanager.store import ConfigStore
from ptmanager.subtitles import SubtitleService
from ptmanager.telegram import BotReply, ReplyPayload, TelegramBot, TorrentUpload
from ptmanager.timeutil import now_text, today_text
from ptmanager.tmdb import TmdbClient
from ptmanager.ui import (
    collect_download_progress,
    render_config_card,
    render_download_results,
    render_help_card,
    render_logs_card,
    render_notice_card,
    render_progress_card,
    render_search_page,
    render_sites_card,
    render_status_card,
    render_step_results,
)
from ptmanager.updater import (
    UpdateError,
    UpdateResult,
    Updater,
    _UPDATE_LOCK,
    active_code_root,
    current_revision,
    current_subject,
    find_missing_dependencies,
    install_missing_dependencies,
    pythonpath_for,
    restart_process,
    update_busy,
)

log = logging.getLogger("ptmanager")


class Notifier:
    def __init__(self, bot: TelegramBot):
        self.bot = bot
        self._seen: deque[str] = deque(maxlen=400)

    def emit(self, results: list[StepResult], *, always: bool = False, title: str = "", icon: str = "📣") -> None:
        has_action = any(
            item.level != "info" and (always or item.message not in self._seen)
            for item in results
        )
        picked: list[StepResult] = []
        for item in results:
            if item.level == "info":
                if not always and not has_action:
                    continue
                picked.append(item)
                continue
            if not always and item.message in self._seen:
                continue
            self._seen.append(item.message)
            picked.append(item)
        if picked:
            if title:
                self.bot.send(render_step_results(title, icon, picked))
            else:
                self.bot.send(render_step_results("后台任务通知", icon, picked))

    def send(self, text: ReplyPayload) -> None:
        self.bot.send(text)


def run_service(config_path: Path) -> None:
    store = ConfigStore(config_path)
    config = store.get()
    log_path = setup_logging(Path(config.data_dir))
    log.info("日志文件：%s，级别=%s", log_path, logging.getLevelName(logging.getLogger().level))
    if not config.telegram.token:
        log.warning("未配置 Telegram token。定时任务仍会运行，但发不出通知")
    if not config.telegram.allowed_user_ids:
        log.warning("telegram.allowed_user_ids 为空。给机器人发一条消息后，它会回复你的 ID")
    db = Database(Path(config.data_dir) / "ptmanager.db")
    db.clear_locks_for_pid(os.getpid())
    bot = TelegramBot(store.get, offset_path=Path(config.data_dir) / "telegram-offset")
    notifier = Notifier(bot)
    health = HealthMonitor()
    scheduler = BackgroundScheduler()
    restart_requested = threading.Event()

    def locked(kind: str, fn) -> list[StepResult]:
        current = store.get()
        try:
            return Runner(db, current.scheduler.timezone).run(kind, fn)
        except BusyError as exc:
            return [StepResult("warn", str(exc))]

    def tmdb_for(current: AppConfig) -> TmdbClient:
        language = "zh-CN" if current.library.language == "zh" else "en-US"
        return TmdbClient(
            current.tmdb.api_key,
            language=language,
            proxy=current.telegram.proxy or current.http.proxy,
            timeout=current.http.timeout_seconds,
        )

    def tidy(dry_run: bool) -> list[StepResult]:
        current = store.get()

        def work() -> list[StepResult]:
            try:
                with open_qb(current) as qb:
                    results, _wrapped = DownloadLayoutService(current).run(qb, dry_run=dry_run)
                    if not results:
                        return [StepResult("info", "下载目录很整洁，没有发现裸视频文件")]
                    return results
            except QbError as exc:
                return [StepResult("error", str(exc))]

        return locked("hardlink", work)

    def library(retry_errors: bool, dry_run: bool) -> list[StepResult]:
        current = store.get()
        client = tmdb_for(current)

        def work() -> list[StepResult]:
            try:
                with open_qb(current) as qb:
                    layout_results: list[StepResult] = []
                    wrapped_hashes: set[str] = set()
                    if not dry_run:
                        layout_results, wrapped_hashes = DownloadLayoutService(current).run(qb, dry_run=False)
                    results, ready = LibraryService(
                        current,
                        client,
                        subtitles=SubtitleService(current),
                    ).run(
                        qb,
                        dry_run=dry_run,
                        retry_errors=retry_errors,
                        skip_hashes=wrapped_hashes,
                    )
                    pending = _pending_reseed(current, db, ready) if not dry_run else []
                    if pending:
                        results.extend(ReseedService(current, db).search_for(qb, set(pending)))
                    return [*layout_results, *results]
            except QbError as exc:
                return [StepResult("error", str(exc))]

        try:
            return locked("hardlink", work)
        finally:
            client.close()

    def checkin(site_id: str | None) -> list[StepResult]:
        current = store.get()
        return locked("checkin", lambda: CheckinService(current, db).run(site_id))

    def reseed(dry_run: bool, *, respect_cooldown: bool = False) -> list[StepResult]:
        current = store.get()

        def work() -> list[StepResult]:
            try:
                with open_qb(current) as qb:
                    return ReseedService(current, db).run(
                        qb,
                        dry_run=dry_run,
                        respect_cooldown=respect_cooldown,
                    )
            except QbError as exc:
                return [StepResult("error", str(exc))]

        return locked("reseed", work)

    def promote() -> list[StepResult]:
        current = store.get()

        def work() -> list[StepResult]:
            try:
                with open_qb(current) as qb:
                    return ReseedService(current, db).promote(qb)
            except QbError as exc:
                return [StepResult("error", str(exc))]

        return locked("promote", work)

    def status_card(*, edit_in_place: bool = False) -> BotReply:
        current = store.get()
        qb_version: str | None = None
        qb_error: str | None = None
        pending = 0
        downloading_count = 0
        total_dl_speed = 0
        try:
            with open_qb(current, timeout=5) as qb:
                qb_version = qb.version()
                all_torrents = qb.torrents()
                downloading, _recent, total_dl_speed, _up = collect_download_progress(all_torrents)
                downloading_count = len(downloading)
                for torrent in all_torrents:
                    if float(torrent.get("progress") or 0) < 0.999:
                        continue
                    if not in_download_dir(
                        str(torrent.get("save_path") or ""),
                        current.paths.qb_prefix,
                        current.paths.local_prefix,
                    ):
                        continue
                    tags = set(split_tags(str(torrent.get("tags") or "")))
                    if RESEED_TAG in tags or HARDLINK_TAG in tags:
                        continue
                    pending += 1
        except QbError as exc:
            qb_error = str(exc)
        latest = db.latest_checkins()
        waiting = len(db.reseed_by_status(("added", "checking")))
        return render_status_card(
            current,
            qb_version=qb_version,
            qb_error=qb_error,
            pending_link=pending,
            waiting_reseed=waiting,
            latest_checkins=latest,
            downloading_count=downloading_count,
            total_dl_speed=total_dl_speed,
            edit_in_place=edit_in_place,
        )

    def progress_card(*, edit_in_place: bool = False) -> BotReply:
        current = store.get()
        try:
            with open_qb(current, timeout=8) as qb:
                all_torrents = qb.torrents()
        except QbError as exc:
            return render_notice_card("查询下载进度失败", "❌", str(exc))
        downloading, recent_completed, total_dl, total_up = collect_download_progress(all_torrents)
        stamp = now_text(current.scheduler.timezone)
        clock = stamp[11:19] if len(stamp) >= 19 else stamp
        return render_progress_card(
            downloading,
            recent_completed=recent_completed,
            total_dl_speed=total_dl,
            total_up_speed=total_up,
            checked_at=clock,
            edit_in_place=edit_in_place,
        )

    def manual_reload() -> BotReply:
        applied, error = store.force_reload()
        if error:
            return render_notice_card("配置重载失败", "❌", error)
        clear_site_cooldown(None)
        if applied:
            apply_jobs()
            return render_notice_card("配置已重新加载", "✅", "已应用最新配置并刷新定时任务。")
        return render_notice_card("配置无变化", "ℹ️", "配置文件自上次加载以来没有改动（已刷新站点冷却状态）。")

    def search_card(query: str, *, site_id: str | None = None, auto_download: bool = False) -> BotReply:
        current = store.get()
        resolved_site = _resolve_site_id(current, site_id) if site_id else None
        meta: dict[str, object] = {"total": 0, "picked": []}

        def work() -> list[StepResult]:
            service = SearchService(current, db)
            if not auto_download:
                _hits, results = service.search(query, site_id=resolved_site)
                meta["total"] = service.last_total_found
                return results
            try:
                with open_qb(current) as qb:
                    results = service.search_and_download(qb, query, site_id=resolved_site)
                    meta["total"] = service.last_total_found
                    meta["picked"] = list(service.last_picked_indices)
                    return results
            except QbError as exc:
                return [StepResult("error", str(exc))]

        results = locked("search", work)
        warnings = [item.message for item in results if item.level == "warn"]
        errors = [item.message for item in results if item.level == "error"]
        if not auto_download:
            if errors:
                return render_step_results(f"搜索「{query}」失败", "❌", results)
            rows = db.list_search_results()
            total_found = int(meta["total"]) if isinstance(meta["total"], int) else 0
            if not rows or total_found == 0:
                return render_search_page(query, [], warnings=warnings)
            return render_search_page(query, rows, total_found=total_found, page=1, warnings=warnings)

        # 一键搜索并自动下载：保留推送结果卡片，并把其他候选做成可点击按钮
        core_results = [
            item
            for item in results
            if not (item.level == "info" and item.message.startswith("其他候选"))
        ]
        picked_set = set(meta["picked"]) if isinstance(meta["picked"], list) else set()
        rows = db.list_search_results()
        alternatives = [row for row in rows[:5] if int(row["idx"]) not in picked_set] if picked_set else []
        return render_download_results(core_results or results, alternatives=alternatives)

    def download_card(
        *,
        indices: list[int] | None = None,
        site_id: str | None = None,
        torrent_id: str | None = None,
        urls: list[str] | None = None,
    ) -> BotReply:
        current = store.get()
        if urls:
            def work_urls() -> list[StepResult]:
                service = SearchService(current, db)
                try:
                    with open_qb(current) as qb:
                        return service.download_from_urls(qb, urls)
                except QbError as exc:
                    return [StepResult("error", str(exc))]

            return render_download_results(locked("download", work_urls))

        if not indices and not torrent_id:
            rows = db.list_search_results()
            if not rows:
                return render_notice_card(
                    "暂无搜索缓存",
                    "🔍",
                    "还没有搜索记录。先发 /search 关键词，或直接发送种子下载链接 / 上传 .torrent 文件开始下载。",
                )
            query = str(rows[0].get("query") or "")
            return render_search_page(query, rows, page=1)
        resolved_site = _resolve_site_id(current, site_id) if site_id else None
        if torrent_id and not resolved_site:
            candidates = [s for s in current.sites if s.cookie and not is_placeholder(s.url)]
            if len(candidates) == 1:
                resolved_site = candidates[0].id
            else:
                return render_notice_card("请指定站点", "⚠️", "当前配置了多个站点，请同时指定站点 id，例如：/dl 站点id 种子id")

        def work() -> list[StepResult]:
            service = SearchService(current, db)
            try:
                with open_qb(current) as qb:
                    if resolved_site and torrent_id:
                        return service.download_direct(qb, resolved_site, torrent_id)
                    return service.download_by_indices(qb, indices or [])
            except QbError as exc:
                return [StepResult("error", str(exc))]

        return render_download_results(locked("download", work))

    def torrent_upload_card(upload: TorrentUpload) -> BotReply:
        notifier.send(f"📦 收到种子文件「{upload.filename}」，正在解析并推送给 qBittorrent，请稍候...")
        current = store.get()

        def work() -> list[StepResult]:
            service = SearchService(current, db)
            try:
                with open_qb(current) as qb:
                    return service.download_from_file(qb, upload.data, filename=upload.filename)
            except QbError as exc:
                return [StepResult("error", str(exc))]

        return render_download_results(locked("download", work))

    def search_command(arg: str) -> BotReply:
        query, site_id, auto_download = parse_search_args(arg)
        if not query:
            return render_notice_card(
                "搜索用法",
                "🔍",
                "/search 关键词（如 /search 哈利波特）\n指定站点：/search @站点id 关键词\n一键自动下：/search go 关键词",
            )
        action_word = "搜索并下载" if auto_download else "搜索"
        notifier.send(f"🔍 正在 PT 站点{action_word}「{query}」，请稍候...")
        return search_card(query, site_id=site_id, auto_download=auto_download)

    def download_command(arg: str) -> BotReply:
        urls = extract_download_urls(arg, strict_torrent_only=False)
        if urls:
            count_note = f"（共 {len(urls)} 条）" if len(urls) > 1 else ""
            notifier.send(f"⬇️ 正在从链接获取种子并推送给 qBittorrent{count_note}，请稍候...")
            return download_card(urls=urls)
        indices, site_id, torrent_id = parse_download_args(arg)
        if not indices and not torrent_id:
            return download_card()
        notifier.send("⬇️ 正在下载种子并推送给 qBittorrent，请稍候...")
        return download_card(indices=indices, site_id=site_id, torrent_id=torrent_id)

    def link_card(go: bool, *, announce: bool = False) -> BotReply:
        if announce:
            notifier.send("🔗 正在执行硬链接并检查辅种，请稍候..." if go else "🔗 正在预览硬链接，请稍候...")
        results = library(retry_errors=True, dry_run=not go)
        if go:
            return render_step_results("硬链接执行结果", "🔗", results)
        has_action = any(item.level in {"ok", "warn", "error"} for item in results)
        confirm = ("▶️ 立即执行硬链接并辅种", "act:link_go") if has_action else None
        return render_step_results("硬链接预览", "🔗", results, confirm_button=confirm)

    def tidy_card(go: bool, *, announce: bool = False) -> BotReply:
        if announce:
            notifier.send("🧹 正在整理下载目录，请稍候..." if go else "🧹 正在检查下载目录裸视频，请稍候...")
        results = tidy(dry_run=not go)
        if go:
            return render_step_results("下载目录整理结果", "🧹", results)
        has_action = any(item.level in {"ok", "warn"} for item in results)
        confirm = ("▶️ 立即执行整理", "act:tidy_go") if has_action else None
        return render_step_results("下载目录整理预览", "🧹", results, confirm_button=confirm)

    def reseed_card(go: bool) -> BotReply:
        if "reseed" in db.active_locks():
            return render_notice_card(
                "辅种正在运行",
                "⏳",
                "上一轮跨站辅种扫描还在后台进行中，完成后会自动推送结果卡片给你。",
            )
        mode_text = "执行跨站辅种" if go else "扫描可辅种预览"

        def worker() -> None:
            results = reseed(dry_run=not go)
            if go:
                card = render_step_results("跨站辅种执行结果", "🌱", results)
            else:
                has_action = any(item.level == "ok" for item in results)
                confirm = ("▶️ 立即执行辅种", "act:reseed_go") if has_action else None
                card = render_step_results("跨站辅种预览", "🌱", results, confirm_button=confirm)
            notifier.send(card)

        threading.Thread(target=worker, name="ptmanager-reseed-cmd", daemon=True).start()
        return render_notice_card(
            f"已开始{mode_text}",
            "🌱",
            "正在后台跨站检索可辅种种子（已自动按体积初筛提速），扫描完成后会自动发结果卡片给你；期间可正常使用其他命令。",
        )

    def subtitles_job(query_filter: str, *, dry_run: bool) -> list[StepResult]:
        current = store.get()
        root_text = current.hardlink.root
        if not root_text:
            return [StepResult("warn", "还没有配置硬链接目录，无法扫描媒体库字幕")]
        return locked(
            "subtitles",
            lambda: SubtitleService(current).backfill_library(
                Path(root_text),
                query_filter=query_filter,
                dry_run=dry_run,
            ),
        )

    last_sub_filter: dict[str, str] = {"query": ""}

    def subtitles_card(go: bool, query_filter: str = "") -> BotReply:
        if "subtitles" in db.active_locks():
            return render_notice_card("字幕任务运行中", "⏳", "上一轮中文字幕任务还在后台进行中，完成后会自动推送结果。")
        mode_text = "补齐中文字幕" if go else "扫描媒体库中文字幕"
        scope = f"「{query_filter}」" if query_filter else "整个硬链接媒体库（可发 /sub 片名 模糊筛选）"

        def worker() -> None:
            results = subtitles_job(query_filter, dry_run=not go)
            if not go:
                has_missing = any(item.level == "ok" and "待补中文字幕" in item.message for item in results)
                if query_filter:
                    candidate_cb = f"act:sub_go:{query_filter}"
                    if len(candidate_cb.encode("utf-8")) <= 64:
                        cb = candidate_cb
                    else:
                        last_sub_filter["query"] = query_filter
                        cb = "act:sub_go_last"
                else:
                    cb = "act:sub_go"
                confirm = ("▶️ 一键补齐中文字幕", cb) if has_missing else None
                title = f"中文字幕检查（{query_filter}）" if query_filter else "媒体库中文字幕检查"
                notifier.send(render_step_results(title, "💬", results, confirm_button=confirm))
            else:
                title = f"中文字幕补齐结果（{query_filter}）" if query_filter else "中文字幕补齐结果"
                notifier.send(render_step_results(title, "💬", results))

        threading.Thread(target=worker, name="ptmanager-subtitles-cmd", daemon=True).start()
        return render_notice_card(
            f"已开始{mode_text}",
            "💬",
            f"正在后台处理{scope}，完成后会自动发送结果卡片；期间可正常使用其他命令。",
        )

    def subtitles_command(arg: str) -> BotReply:
        tokens = arg.strip().split()
        go = False
        if tokens and tokens[0].lower() == "go":
            go = True
            tokens = tokens[1:]
        query_filter = " ".join(tokens).strip()
        return subtitles_card(go, query_filter)

    def checkin_card(site_id: str | None, *, announce: bool = False) -> BotReply:
        if announce:
            target = f"（{site_id}）" if site_id else "（全部站点并发）"
            notifier.send(f"✅ 正在执行站点签到{target}，请稍候...")
        return render_step_results("站点签到结果", "✅", checkin(site_id))

    def logs_card(count: int) -> BotReply:
        text = tail_log(log_path, count) if log_path else "日志文件未初始化"
        return render_logs_card(text, count)

    def manual_update() -> BotReply:
        if update_busy():
            return render_notice_card("正在检查更新", "⏳", "后台正在检查或拉取更新，请稍候几秒后再看。")
        current = store.get()
        branch = current.update.branch or "当前分支"

        def worker() -> None:
            result = Updater(current).run(manual=True)
            if result.restart:
                _arm_restart(store, db, notifier, restart_requested, result)
            icon = {"ok": "✅", "info": "ℹ️", "warn": "⚠️", "error": "❌"}.get(result.level, "ℹ️")
            notifier.send(render_notice_card("代码热更新", icon, result.message))

        threading.Thread(target=worker, name="ptmanager-update-cmd", daemon=True).start()
        return render_notice_card(
            "正在检查更新",
            "⬆️",
            f"正在后台检查并拉取更新（分支 {branch}），完成后会自动通知你；期间可正常使用其他命令。",
        )

    def dispatch_intent(intent: str, data: dict, rich_holder: list[BotReply]) -> str | None:
        reply: BotReply | None = None
        if intent == "status":
            reply = status_card()
        elif intent == "progress":
            reply = progress_card()
        elif intent == "search":
            query = str(data.get("action_query") or "").strip()
            raw_site = str(data.get("action_site") or "").strip()
            if not query:
                return "请告诉我你想搜什么关键词，例如：搜一下 哈利波特 2160p"
            reply = search_card(query, site_id=raw_site or None, auto_download=False)
        elif intent == "search_download":
            query = str(data.get("action_query") or "").strip()
            raw_site = str(data.get("action_site") or "").strip()
            if not query:
                return "请告诉我你想搜索并下载什么资源，例如：搜一下 沙丘2 2160p 直接下到 qb"
            reply = search_card(query, site_id=raw_site or None, auto_download=True)
        elif intent == "download":
            raw_indices = data.get("action_indices")
            indices: list[int] = []
            if isinstance(raw_indices, list):
                for item in raw_indices:
                    if isinstance(item, int) and item > 0:
                        indices.append(item)
                    elif isinstance(item, str) and item.strip().isdigit():
                        indices.append(int(item.strip()))
            elif isinstance(raw_indices, int) and raw_indices > 0:
                indices.append(raw_indices)
            elif isinstance(raw_indices, str):
                indices.extend(parse_download_indices(raw_indices))
            raw_site = str(data.get("action_site") or "").strip()
            raw_tid = str(data.get("action_torrent_id") or "").strip()
            raw_url = data.get("action_url")
            urls: list[str] = []
            if isinstance(raw_url, list):
                for item in raw_url:
                    urls.extend(extract_download_urls(str(item or ""), strict_torrent_only=False))
            elif isinstance(raw_url, str) and raw_url.strip():
                urls.extend(extract_download_urls(raw_url, strict_torrent_only=False))
            reply = download_card(
                indices=indices or None,
                site_id=raw_site or None,
                torrent_id=raw_tid or None,
                urls=urls or None,
            )
        elif intent == "checkin":
            raw_site = str(data.get("action_site") or "").strip()
            site_id = _resolve_site_id(store.get(), raw_site) if raw_site else None
            reply = checkin_card(site_id)
        elif intent == "link_preview":
            reply = link_card(False)
        elif intent == "link_go":
            reply = link_card(True)
        elif intent == "sub_preview":
            query = str(data.get("action_query") or "").strip()
            reply = subtitles_card(False, query)
        elif intent == "sub_go":
            query = str(data.get("action_query") or "").strip()
            reply = subtitles_card(True, query)
        elif intent == "tidy_preview":
            reply = tidy_card(False)
        elif intent == "tidy_go":
            reply = tidy_card(True)
        elif intent == "reseed_preview":
            reply = reseed_card(False)
        elif intent == "reseed_go":
            reply = reseed_card(True)
        elif intent == "config_show":
            reply = render_config_card(store.get())
        elif intent == "sites_show":
            reply = render_sites_card(store.get(), persisted_cookies=db.list_site_cookies())
        elif intent == "update":
            reply = manual_update()
        elif intent == "logs":
            raw_lines = data.get("action_lines")
            count = int(raw_lines) if isinstance(raw_lines, int) and raw_lines > 0 else 40
            reply = logs_card(count)
        elif intent == "help":
            reply = render_help_card()
        if reply is not None:
            rich_holder.append(reply)
            return ""
        return None

    def configure_text(text: str) -> ReplyPayload:
        notifier.send("🤖 收到，正在交由 DeepSeek 理解意图并处理...")
        rich_holder: list[BotReply] = []
        text_out = configure(store, text, dispatch=lambda intent, data: dispatch_intent(intent, data, rich_holder))
        if rich_holder:
            if "已保存：" in text_out or "没有写入：" in text_out:
                notifier.send(render_notice_card("配置更新", "⚙️", text_out))
            return rich_holder[0]
        if "已保存：" in text_out:
            return render_notice_card("配置已更新", "✅", text_out)
        if text_out.startswith("没有写入："):
            return render_notice_card("配置未写入", "⚠️", text_out)
        return render_notice_card("助手回复", "🤖", text_out)

    def handle_callback(user_id: int, cb_data: str) -> ReplyPayload:
        del user_id
        if cb_data.startswith("sp:"):
            page_str = cb_data[3:]
            page = int(page_str) if page_str.isdigit() else 1
            rows = db.list_search_results()
            if not rows:
                return render_notice_card("搜索缓存已清空", "ℹ️", "请重新发 /search 关键词 搜索。")
            query = str(rows[0].get("query") or "")
            return render_search_page(query, rows, page=page, edit_in_place=True)
        if cb_data == "dl:best":
            rows = db.list_search_results()
            best = pick_best_cached_index(rows)
            if best is None:
                return render_notice_card("暂无搜索缓存", "ℹ️", "请先发 /search 关键词 搜索。")
            notifier.send(f"⚡ 已选定最优候选 #{best}，正在下载种子并推送给 qBittorrent...")
            return download_card(indices=[best])
        if cb_data.startswith("dl:"):
            idx_str = cb_data[3:]
            if idx_str.isdigit():
                idx = int(idx_str)
                notifier.send(f"⬇️ 正在下载 #{idx} 并推送给 qBittorrent，请稍候...")
                return download_card(indices=[idx])
        if cb_data == "act:status":
            return status_card(edit_in_place=False)
        if cb_data == "act:status_refresh":
            return status_card(edit_in_place=True)
        if cb_data == "act:progress":
            return progress_card(edit_in_place=False)
        if cb_data == "act:progress_refresh":
            return progress_card(edit_in_place=True)
        if cb_data == "act:checkin":
            return checkin_card(None, announce=True)
        if cb_data == "act:link_preview":
            return link_card(False, announce=True)
        if cb_data == "act:link_go":
            return link_card(True, announce=True)
        if cb_data == "act:sub_preview":
            return subtitles_card(False)
        if cb_data == "act:sub_go":
            return subtitles_card(True)
        if cb_data == "act:sub_go_last":
            return subtitles_card(True, last_sub_filter["query"])
        if cb_data.startswith("act:sub_go:"):
            return subtitles_card(True, cb_data[len("act:sub_go:") :].strip())
        if cb_data == "act:tidy_preview":
            return tidy_card(False, announce=True)
        if cb_data == "act:tidy_go":
            return tidy_card(True, announce=True)
        if cb_data == "act:reseed_preview":
            return reseed_card(False)
        if cb_data == "act:reseed_go":
            return reseed_card(True)
        if cb_data == "act:config":
            return render_config_card(store.get())
        if cb_data == "act:sites":
            return render_sites_card(store.get(), persisted_cookies=db.list_site_cookies())
        if cb_data == "act:reload":
            return manual_reload()
        if cb_data == "act:update":
            return manual_update()
        if cb_data.startswith("act:logs:"):
            tail = cb_data.rsplit(":", 1)[-1]
            count = int(tail) if tail.isdigit() else 40
            return logs_card(max(1, min(count, 120)))
        return ""

    actions = CommandActions(
        status=status_card,
        checkin=lambda site: checkin_card(site, announce=True),
        link=lambda go: link_card(go, announce=True),
        tidy=lambda go: tidy_card(go, announce=True),
        reseed=reseed_card,
        reload=manual_reload,
        update=manual_update,
        configure=configure_text,
        logs=logs_card,
        search=search_command,
        download=download_command,
        progress=progress_card,
        subtitles=subtitles_command,
        help_reply=render_help_card,
        config_reply=lambda: render_config_card(store.get()),
        sites_reply=lambda: render_sites_card(store.get(), persisted_cookies=db.list_site_cookies()),
    )

    def apply_jobs() -> None:
        current = store.get()
        scheduler.remove_all_jobs()
        if not current.scheduler.enabled:
            return
        try:
            tz = ZoneInfo(current.scheduler.timezone)
            trigger = CronTrigger.from_crontab(current.scheduler.checkin_cron, timezone=tz)
        except Exception as exc:
            notifier.send(f"定时任务没有更新：{exc}")
            return
        scheduler.add_job(
            lambda: notifier.emit(checkin(None), always=True, title="每日定时签到", icon="✅"),
            trigger,
            id="checkin",
            max_instances=1,
            coalesce=True,
            misfire_grace_time=6 * 3600,
            replace_existing=True,
        )
        soon = datetime.now()
        scheduler.add_job(
            lambda: notifier.emit(library(False, False), title="自动整理与硬链接", icon="🔗"),
            "interval",
            seconds=current.scheduler.poll_seconds,
            id="library",
            max_instances=1,
            coalesce=True,
            misfire_grace_time=120,
            next_run_time=soon,
            replace_existing=True,
        )
        scheduler.add_job(
            lambda: notifier.emit(promote(), title="辅种校验推进", icon="🌱"),
            "interval",
            minutes=1,
            id="promote",
            max_instances=1,
            coalesce=True,
            misfire_grace_time=60,
            next_run_time=soon,
            replace_existing=True,
        )
        if current.update.enabled:
            scheduler.add_job(
                lambda: _update_job(store, db, notifier, restart_requested),
                "interval",
                minutes=current.update.interval_minutes,
                id="update",
                max_instances=1,
                coalesce=True,
                misfire_grace_time=600,
                replace_existing=True,
            )
        scheduler.add_job(
            lambda: _health_job(store, db, health, notifier, restart_requested),
            "interval",
            seconds=max(60, current.scheduler.poll_seconds),
            id="health",
            max_instances=1,
            coalesce=True,
            next_run_time=soon,
            replace_existing=True,
        )
        if _search_on(current):
            scheduler.add_job(
                lambda: notifier.emit(reseed(False, respect_cooldown=True), title="定时跨站辅种", icon="🌱"),
                "interval",
                hours=current.scheduler.reseed_hours,
                id="reseed",
                max_instances=1,
                coalesce=True,
                misfire_grace_time=600,
                replace_existing=True,
            )
            scheduler.add_job(
                lambda: notifier.emit(library(True, False), title="硬链接与辅种重试", icon="🔗"),
                "interval",
                hours=current.scheduler.reseed_hours,
                id="library-retry",
                max_instances=1,
                coalesce=True,
                misfire_grace_time=600,
                replace_existing=True,
            )

    def maybe_hot_restart() -> None:
        if not restart_requested.is_set() and not _pending_path(store).is_file():
            return
        if db.active_locks():
            return
        root = _read_pending_root(store)
        if not root:
            restart_requested.clear()
            return
        log.info("主线程原地热切换至 %s（无需重启 Docker）", root)
        scheduler.shutdown(wait=False)
        restart_process(config_path, pythonpath_for(Path(root)))

    restarted_root = _clear_restart_flag(store)
    apply_jobs()
    scheduler.start()
    commands_registered = False
    if store.get().telegram.token:
        commands_registered = bot.register_commands()
    if restarted_root:
        rev = current_revision(restarted_root)
        subj = current_subject(restarted_root)
        detail = f"{rev}：{subj}" if rev and subj else rev
        notifier.send(render_notice_card("热更新完成（未重启 Docker）", "🚀", f"当前版本：{detail or '最新'}"))
    _start_dep_heal(store, db, notifier, restart_requested)
    last_revision = store.revision
    log.info("已启动。在 Telegram 里给机器人发 /help")
    try:
        while True:
            maybe_hot_restart()
            previous = store.get()
            applied, error = store.reload_if_changed()
            if error:
                notifier.send(error)
            elif applied:
                clear_site_cooldown(None)
                notifier.send("配置已热更新")
                if store.get().data_dir != previous.data_dir:
                    notifier.send("数据目录改了，需要重启进程后才会换数据库")
                apply_jobs()
                last_revision = store.revision
            elif store.revision != last_revision:
                apply_jobs()
                last_revision = store.revision
            if not store.get().telegram.token:
                commands_registered = False
                restart_requested.wait(timeout=2)
                continue
            if not commands_registered:
                commands_registered = bot.register_commands()
            bot.poll_once(
                lambda user, text: execute(text, user, store, actions),
                on_callback=handle_callback,
                on_torrent=lambda _user, upload: torrent_upload_card(upload),
                timeout=15,
            )
            if store.revision != last_revision:
                apply_jobs()
                last_revision = store.revision
            maybe_hot_restart()
    except KeyboardInterrupt:
        log.info("停止")
    finally:
        scheduler.shutdown(wait=False)


def _start_dep_heal(
    store: ConfigStore,
    db: Database,
    notifier: Notifier,
    restart_requested: threading.Event,
) -> None:
    """启动后若检测到 pyproject.toml 有缺失依赖（例如从旧版热切换过来），后台用镜像/代理快速补装并热生效。"""
    current = store.get()
    root = active_code_root(current)
    if root is None:
        return
    missing = find_missing_dependencies(root)
    if not missing:
        return

    def worker() -> None:
        if not _UPDATE_LOCK.acquire(blocking=False):
            return
        try:
            installed = install_missing_dependencies(root, store.get())
        except UpdateError as exc:
            log.warning("启动自动补装依赖失败：%s", exc)
            notifier.send(render_notice_card("依赖补装失败", "⚠️", f"{exc}\n可稍后发 /update 重试。"))
            return
        finally:
            _UPDATE_LOCK.release()
        if not installed:
            return
        detail = ", ".join(installed)
        if pythonpath_for(root):
            notifier.send(
                render_notice_card(
                    "依赖已补齐",
                    "📦",
                    f"已自动安装缺失依赖（{detail}），正在原地热切换启用...",
                )
            )
            _arm_restart(
                store,
                db,
                notifier,
                restart_requested,
                UpdateResult("ok", f"已安装 {detail}", restart=True, root=str(root)),
            )
        else:
            notifier.send(render_notice_card("依赖已补齐", "📦", f"已自动安装缺失依赖（{detail}）。"))

    threading.Thread(target=worker, name="ptmanager-dep-heal", daemon=True).start()


def _health_job(
    store: ConfigStore,
    db: Database,
    health: HealthMonitor,
    notifier: Notifier,
    restart_requested: threading.Event,
) -> None:
    current = store.get()
    qb_error = None
    try:
        with open_qb(current, timeout=5):
            pass
    except QbError as exc:
        qb_error = str(exc)
    messages = health.observe(current, qb_error)
    if messages:
        notifier.send("\n".join(messages))
    if _pending_path(store).is_file() and not db.active_locks():
        restart_requested.set()


def _update_job(
    store: ConfigStore,
    db: Database,
    notifier: Notifier,
    restart_requested: threading.Event,
) -> None:
    if _pending_path(store).is_file() and not db.active_locks():
        restart_requested.set()
        return
    result = Updater(store.get()).run()
    if result.restart:
        # 后台自动更新只记录日志，等原地切换完成后由新进程统一发一条「热更新完成」卡片，避免连续刷两条消息
        log.info("后台定时更新已拉取新版本，准备原地热切换：%s", result.message)
        _arm_restart(store, db, notifier, restart_requested, result)
    elif result.level in {"warn", "error"}:
        if result.transient:
            log.warning("定时检查更新遇到临时网络错误（已跳过告警）：%s", result.message)
        else:
            notifier.emit([StepResult(result.level, result.message)])


def _arm_restart(
    store: ConfigStore,
    db: Database,
    notifier: Notifier,
    restart_requested: threading.Event,
    result: UpdateResult,
) -> None:
    flag = _pending_path(store)
    flag.parent.mkdir(parents=True, exist_ok=True)
    flag.write_text(result.root, encoding="utf-8")
    if db.active_locks():
        notifier.send("有任务在运行，空闲后自动加载新版本")
        return
    restart_requested.set()


def _read_pending_root(store: ConfigStore) -> str:
    flag = _pending_path(store)
    if not flag.is_file():
        return ""
    return flag.read_text(encoding="utf-8").strip()


def _clear_restart_flag(store: ConfigStore) -> Path | None:
    flag = _pending_path(store)
    if not flag.is_file():
        return None
    root_text = flag.read_text(encoding="utf-8").strip()
    if not root_text:
        return None
    root = Path(root_text).resolve()
    here = Path(__file__).resolve()
    try:
        here.relative_to(root)
    except ValueError:
        return None
    flag.unlink(missing_ok=True)
    return root


def _pending_path(store: ConfigStore) -> Path:
    return Path(store.get().data_dir) / "pending-restart"


def _pending_reseed(config: AppConfig, db: Database, infohashes: list[str]) -> list[str]:
    if not _search_on(config):
        return []
    day = today_text(config.scheduler.timezone)
    sites = [site for site in config.sites if site.type == "nexusphp" and site.cookie and not is_placeholder(site.url)]
    if not sites:
        return []
    pending = []
    for infohash in infohashes:
        lowered = infohash.lower()
        if any(not db.searched(site.id, lowered, day) for site in sites):
            pending.append(infohash)
    return pending


def _search_on(config: AppConfig) -> bool:
    if not config.reseed.enabled:
        return False
    if config.reseed.watch_dir:
        return True
    return any(site.type == "nexusphp" and not is_placeholder(site.url) for site in config.sites)


def _resolve_site_id(config: AppConfig, target: str) -> str:
    lowered = target.strip().lower()
    for site in config.sites:
        if site.id.lower() == lowered or site.name.strip().lower() == lowered:
            return site.id
    return target.strip()


def _text(results: list[StepResult]) -> str:
    if not results:
        return "没有新的结果"
    return "\n".join(item.message for item in results[:40])
