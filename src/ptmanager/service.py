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

from ptmanager.botcmd import HELP, CommandActions, execute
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
from ptmanager.reseed import ReseedService
from ptmanager.runner import BusyError, Runner
from ptmanager.search import SearchService, parse_download_args, parse_download_indices, parse_search_args
from ptmanager.sites.nexusphp import is_placeholder
from ptmanager.store import ConfigStore, describe_config, describe_sites
from ptmanager.telegram import TelegramBot
from ptmanager.timeutil import today_text
from ptmanager.tmdb import TmdbClient
from ptmanager.updater import UpdateResult, Updater, current_revision, current_subject, pythonpath_for, restart_process

log = logging.getLogger("ptmanager")


class Notifier:
    def __init__(self, bot: TelegramBot):
        self.bot = bot
        self._seen: deque[str] = deque(maxlen=400)

    def emit(self, results: list[StepResult], *, always: bool = False) -> None:
        lines: list[str] = []
        for item in results:
            if not always and item.level == "info":
                continue
            if not always and item.message in self._seen:
                continue
            if item.level != "info":
                self._seen.append(item.message)
            lines.append(item.message)
        if lines:
            self.bot.send("\n".join(lines[:40]))

    def send(self, text: str) -> None:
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
                    results, ready = LibraryService(current, client).run(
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

    def reseed(dry_run: bool) -> list[StepResult]:
        current = store.get()

        def work() -> list[StepResult]:
            try:
                with open_qb(current) as qb:
                    return ReseedService(current, db).run(qb, dry_run=dry_run)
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

    def status_text() -> str:
        current = store.get()
        try:
            with open_qb(current, timeout=5) as qb:
                version = qb.version()
                pending = 0
                for torrent in qb.torrents("completed"):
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
                qb_line = f"qB {version}，已完成但未硬链接 {pending} 个"
        except QbError as exc:
            qb_line = str(exc)
        lines = [qb_line, describe_config(current), ""]
        latest = db.latest_checkins()
        if not current.sites:
            lines.append("还没有站点")
        for site in current.sites:
            last = latest.get(site.id)
            if last:
                lines.append(f"签到 {site.name}：{last['created_at']} {last['message']}")
            else:
                lines.append(f"签到 {site.name}：还没有记录")
        waiting = db.reseed_by_status(("added", "checking"))
        lines.append(f"等待校验的辅种：{len(waiting)}")
        return "\n".join(lines)

    def manual_reload() -> str:
        applied, error = store.force_reload()
        if error:
            return error
        if applied:
            apply_jobs()
            return "配置已重新加载"
        return "配置文件没有变化"

    def search_pt(query: str, *, site_id: str | None = None, auto_download: bool = False) -> list[StepResult]:
        current = store.get()
        resolved_site = _resolve_site_id(current, site_id) if site_id else None

        def work() -> list[StepResult]:
            service = SearchService(current, db)
            if not auto_download:
                _hits, results = service.search(query, site_id=resolved_site)
                return results
            try:
                with open_qb(current) as qb:
                    return service.search_and_download(qb, query, site_id=resolved_site)
            except QbError as exc:
                return [StepResult("error", str(exc))]

        return locked("search", work)

    def download_pt(
        *,
        indices: list[int] | None = None,
        site_id: str | None = None,
        torrent_id: str | None = None,
    ) -> list[StepResult]:
        current = store.get()
        service = SearchService(current, db)
        if not indices and not torrent_id:
            return service.show_cached()
        resolved_site = _resolve_site_id(current, site_id) if site_id else None
        if torrent_id and not resolved_site:
            candidates = [s for s in current.sites if s.cookie and not is_placeholder(s.url)]
            if len(candidates) == 1:
                resolved_site = candidates[0].id
            else:
                return [StepResult("warn", "请同时指定站点 id，例如：/dl 站点id 种子id")]

        def work() -> list[StepResult]:
            try:
                with open_qb(current) as qb:
                    if resolved_site and torrent_id:
                        return service.download_direct(qb, resolved_site, torrent_id)
                    return service.download_by_indices(qb, indices or [])
            except QbError as exc:
                return [StepResult("error", str(exc))]

        return locked("download", work)

    def search_command(arg: str) -> str:
        query, site_id, auto_download = parse_search_args(arg)
        if not query:
            return "用法：/search 关键词（可加 @站点id 指定站点，或 /search go 关键词 搜索并直接下载到 qB）"
        action_word = "搜索并下载" if auto_download else "搜索"
        notifier.send(f"正在 PT 站点{action_word}「{query}」，请稍候...")
        return _text(search_pt(query, site_id=site_id, auto_download=auto_download))

    def download_command(arg: str) -> str:
        indices, site_id, torrent_id = parse_download_args(arg)
        if not indices and not torrent_id:
            return _text(download_pt())
        notifier.send("正在下载种子并推送给 qBittorrent，请稍候...")
        return _text(download_pt(indices=indices, site_id=site_id, torrent_id=torrent_id))

    def manual_update() -> str:
        current = store.get()
        branch = current.update.branch or "当前分支"
        notifier.send(f"正在检查 Git 更新（分支 {branch}），请稍候...")
        result = Updater(current).run(manual=True)
        if result.restart:
            _arm_restart(store, db, notifier, restart_requested, result)
        return result.message

    def dispatch_intent(intent: str, data: dict) -> str | None:
        if intent == "status":
            return status_text()
        if intent == "search":
            query = str(data.get("action_query") or "").strip()
            raw_site = str(data.get("action_site") or "").strip()
            if not query:
                return "请告诉我你想搜什么关键词，例如：搜一下 哈利波特 2160p"
            return _text(search_pt(query, site_id=raw_site or None, auto_download=False))
        if intent == "search_download":
            query = str(data.get("action_query") or "").strip()
            raw_site = str(data.get("action_site") or "").strip()
            if not query:
                return "请告诉我你想搜索并下载什么资源，例如：搜一下 沙丘2 2160p 直接下到 qb"
            return _text(search_pt(query, site_id=raw_site or None, auto_download=True))
        if intent == "download":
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
            return _text(
                download_pt(
                    indices=indices or None,
                    site_id=raw_site or None,
                    torrent_id=raw_tid or None,
                )
            )
        if intent == "checkin":
            raw_site = str(data.get("action_site") or "").strip()
            site_id = _resolve_site_id(store.get(), raw_site) if raw_site else None
            return _text(checkin(site_id))
        if intent == "link_preview":
            return _text(library(retry_errors=True, dry_run=True))
        if intent == "link_go":
            return _text(library(retry_errors=True, dry_run=False))
        if intent == "tidy_preview":
            return _text(tidy(dry_run=True))
        if intent == "tidy_go":
            return _text(tidy(dry_run=False))
        if intent == "reseed_preview":
            return _text(reseed(dry_run=True))
        if intent == "reseed_go":
            return _text(reseed(dry_run=False))
        if intent == "config_show":
            return describe_config(store.get())
        if intent == "sites_show":
            return describe_sites(store.get())
        if intent == "update":
            return manual_update()
        if intent == "logs":
            raw_lines = data.get("action_lines")
            count = int(raw_lines) if isinstance(raw_lines, int) and raw_lines > 0 else 40
            return tail_log(log_path, count) if log_path else "日志文件未初始化"
        if intent == "help":
            return HELP
        return None

    def configure_text(text: str) -> str:
        notifier.send("收到，正在交由 DeepSeek 识别意图并处理...")
        return configure(store, text, dispatch=dispatch_intent)

    actions = CommandActions(
        status=status_text,
        checkin=lambda site: _text(checkin(site)),
        link=lambda go: _text(library(retry_errors=True, dry_run=not go)),
        tidy=lambda go: _text(tidy(dry_run=not go)),
        reseed=lambda go: _text(reseed(dry_run=not go)),
        reload=manual_reload,
        update=manual_update,
        configure=configure_text,
        logs=lambda n: tail_log(log_path, n) if log_path else "日志文件未初始化",
        search=search_command,
        download=download_command,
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
            lambda: notifier.emit(checkin(None), always=True),
            trigger,
            id="checkin",
            max_instances=1,
            coalesce=True,
            misfire_grace_time=6 * 3600,
            replace_existing=True,
        )
        soon = datetime.now()
        scheduler.add_job(
            lambda: notifier.emit(library(False, False)),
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
            lambda: notifier.emit(promote()),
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
                next_run_time=soon,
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
                lambda: notifier.emit(reseed(False)),
                "interval",
                hours=current.scheduler.reseed_hours,
                id="reseed",
                max_instances=1,
                coalesce=True,
                misfire_grace_time=600,
                replace_existing=True,
            )
            scheduler.add_job(
                lambda: notifier.emit(library(True, False)),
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
        suffix = f"（{detail}）" if detail else ""
        notifier.send(f"热更新完成{suffix}，未重启 Docker")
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
            bot.poll_once(lambda user, text: execute(text, user, store, actions), timeout=15)
            if store.revision != last_revision:
                apply_jobs()
                last_revision = store.revision
            maybe_hot_restart()
    except KeyboardInterrupt:
        log.info("停止")
    finally:
        scheduler.shutdown(wait=False)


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
        notifier.send(result.message)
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
    sites = [site for site in config.sites if site.search.enabled and site.cookie and not is_placeholder(site.url)]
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
    return any(site.search.enabled and site.type == "nexusphp" and not is_placeholder(site.url) for site in config.sites)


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
