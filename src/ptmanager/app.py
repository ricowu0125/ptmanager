from __future__ import annotations

import logging
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from ptmanager import __version__
from ptmanager.checkin import CheckinService
from ptmanager.config import AppConfig
from ptmanager.db import Database
from ptmanager.hardlink import HardlinkService
from ptmanager.models import StepResult
from ptmanager.qbittorrent import QbError, open_qb
from ptmanager.reseed import ReseedService
from ptmanager.runner import BusyError, Runner
from ptmanager.sites.nexusphp import is_placeholder

log = logging.getLogger("ptmanager")
TEMPLATES = Jinja2Templates(directory=str(Path(__file__).resolve().parent / "templates"))
STATUS_LABEL = {
    "checking": "校验中",
    "added": "已添加",
    "seeding": "做种中",
    "mismatch": "不匹配",
    "error": "失败",
    "ok": "成功",
    "already": "已签",
    "failed": "失败",
    "skipped": "跳过",
}
KIND_LABEL = {
    "checkin": "签到",
    "hardlink": "硬链接",
    "reseed": "辅种",
    "promote": "校验",
}


def create_app(
    config: AppConfig,
    db: Database,
    source_path: Path,
    *,
    with_scheduler: bool = False,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        scheduler = None
        if with_scheduler:
            scheduler = build_scheduler(app)
            if scheduler.get_jobs():
                scheduler.start()
                for job in scheduler.get_jobs():
                    log.info("已安排 %s，下次运行 %s", job.id, job.next_run_time)
        yield
        if scheduler is not None and scheduler.running:
            scheduler.shutdown(wait=False)

    app = FastAPI(title="PT 管理", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.config = config
    app.state.db = db
    app.state.source_path = source_path
    app.state.runner = Runner(db, config.scheduler.timezone)
    app.state.flash = []
    app.state.qb_cache = None

    @app.get("/")
    def home(request: Request):
        flash = app.state.flash
        app.state.flash = []
        return TEMPLATES.TemplateResponse(
            request,
            "index.html",
            _context(app, flash),
        )

    @app.get("/health")
    def health():
        return {"ok": True}

    @app.post("/actions/checkin")
    def checkin_all(request: Request):
        return _checkin(request, None)

    @app.post("/actions/checkin/{site_id}")
    def checkin_one(request: Request, site_id: str):
        if not re.fullmatch(r"[A-Za-z0-9_-]+", site_id):
            raise HTTPException(status_code=404, detail="没有这个站点")
        return _checkin(request, site_id)

    @app.post("/actions/hardlink")
    def hardlink_run(request: Request):
        return _hardlink(request, dry_run=False)

    @app.post("/actions/hardlink/preview")
    def hardlink_preview(request: Request):
        return _hardlink(request, dry_run=True)

    @app.post("/actions/reseed")
    def reseed_run(request: Request):
        return _reseed(request, dry_run=False)

    @app.post("/actions/reseed/preview")
    def reseed_preview(request: Request):
        return _reseed(request, dry_run=True)

    return app


def build_scheduler(app: FastAPI) -> BackgroundScheduler:
    config: AppConfig = app.state.config
    tz = ZoneInfo(config.scheduler.timezone)
    scheduler = BackgroundScheduler(timezone=tz)
    if not config.scheduler.enabled:
        return scheduler
    if any(site.checkin.enabled for site in config.sites):
        scheduler.add_job(
            lambda: _quiet(app, "checkin", lambda: CheckinService(config, app.state.db).run()),
            CronTrigger.from_crontab(config.scheduler.checkin_cron, timezone=tz),
            id="checkin",
            max_instances=1,
            coalesce=True,
            misfire_grace_time=6 * 3600,
            replace_existing=True,
        )
    if config.hardlink.rules:
        scheduler.add_job(
            lambda: _quiet(app, "hardlink", lambda: _with_qb(app, lambda qb: HardlinkService(config).run(qb))),
            "interval",
            minutes=config.scheduler.hardlink_minutes,
            id="hardlink",
            max_instances=1,
            coalesce=True,
            misfire_grace_time=120,
            replace_existing=True,
        )
    if _search_enabled(config):
        scheduler.add_job(
            lambda: _quiet(
                app,
                "reseed",
                lambda: _with_qb(
                    app,
                    lambda qb: ReseedService(config, app.state.db).run(qb, respect_cooldown=True),
                ),
            ),
            "interval",
            hours=config.scheduler.reseed_hours,
            id="reseed",
            max_instances=1,
            coalesce=True,
            misfire_grace_time=120,
            replace_existing=True,
        )
    if config.reseed.enabled:
        scheduler.add_job(
            _promote_job(app),
            "interval",
            minutes=1,
            id="promote",
            max_instances=1,
            coalesce=True,
            misfire_grace_time=60,
            replace_existing=True,
        )
    return scheduler


def validate_scheduler(config: AppConfig) -> None:
    if not config.scheduler.enabled:
        return
    try:
        tz = ZoneInfo(config.scheduler.timezone)
        CronTrigger.from_crontab(config.scheduler.checkin_cron, timezone=tz)
    except Exception as exc:
        raise SystemExit(f"定时任务配置无效：{exc}") from exc


def _promote_job(app: FastAPI):
    def job() -> None:
        if not app.state.db.reseed_by_status(("added", "checking")):
            return

        def fn():
            return _with_qb(app, lambda qb: ReseedService(app.state.config, app.state.db).promote(qb))

        _quiet(app, "promote", fn)

    return job


def _search_enabled(config: AppConfig) -> bool:
    if not config.reseed.enabled:
        return False
    if config.reseed.watch_dir:
        return True
    return any(site.type == "nexusphp" and not is_placeholder(site.url) for site in config.sites)


def _quiet(app: FastAPI, kind: str, fn) -> None:
    try:
        app.state.runner.run(kind, fn)
    except BusyError:
        log.info("%s 跳过，上一轮还在运行", kind)


def _with_qb(app: FastAPI, fn):
    try:
        with open_qb(app.state.config) as qb:
            return fn(qb)
    except QbError as exc:
        return [StepResult("error", str(exc))]


def _guard(request: Request) -> None:
    origin = request.headers.get("origin")
    if not origin:
        return
    host = origin.split("://", 1)[-1].split("/", 1)[0].split(":", 1)[0]
    allowed = {request.url.hostname, "127.0.0.1", "localhost", "::1"}
    if host not in allowed:
        raise HTTPException(status_code=403, detail="拒绝跨站请求")


def _flash(request: Request, kind: str, fn) -> RedirectResponse:
    _guard(request)
    try:
        request.app.state.flash = request.app.state.runner.run(kind, fn)
    except BusyError as exc:
        request.app.state.flash = [StepResult("warn", str(exc))]
    return RedirectResponse("/", status_code=303)


def _checkin(request: Request, site_id: str | None) -> RedirectResponse:
    config = request.app.state.config
    db = request.app.state.db
    return _flash(request, "checkin", lambda: CheckinService(config, db).run(site_id))


def _hardlink(request: Request, *, dry_run: bool) -> RedirectResponse:
    config = request.app.state.config

    def fn():
        if not config.hardlink.rules:
            return [
                StepResult(
                    "warn",
                    "还没有硬链接规则。在 config.yaml 的 hardlink.rules 里写上分类和目标目录。",
                )
            ]
        return _with_qb(request.app, lambda qb: HardlinkService(config).run(qb, dry_run=dry_run))

    return _flash(request, "hardlink", fn)


def _reseed(request: Request, *, dry_run: bool) -> RedirectResponse:
    config = request.app.state.config
    db = request.app.state.db

    def fn():
        return _with_qb(request.app, lambda qb: ReseedService(config, db).run(qb, dry_run=dry_run))

    return _flash(request, "reseed", fn)


def _context(app: FastAPI, flash: list[StepResult]) -> dict:
    config: AppConfig = app.state.config
    latest = app.state.db.latest_checkins()
    sites = []
    for site in config.sites:
        last = latest.get(site.id)
        sites.append(
            {
                "id": site.id,
                "name": site.name,
                "url": site.url,
                "cookie": bool(site.cookie),
                "checkin_enabled": site.checkin.enabled,
                "search_enabled": site.search.enabled,
                "last_status": last["status"] if last else "",
                "last_message": last["message"] if last else "",
                "last_at": last["created_at"] if last else "",
            }
        )
    return {
        "version": __version__,
        "sites": sites,
        "rules": config.hardlink.rules,
        "events": app.state.db.recent_events(80),
        "reseeds": app.state.db.recent_reseed(30),
        "qb_status": _qb_status(app),
        "source_path": str(app.state.source_path),
        "data_dir": config.data_dir,
        "schedule_lines": _schedule_lines(config),
        "mirror_root": config.reseed.mirror_root or "未配置",
        "watch_dir": config.reseed.watch_dir or "未配置",
        "flash": flash,
        "status_label": STATUS_LABEL,
        "kind_label": KIND_LABEL,
    }


def _schedule_lines(config: AppConfig) -> list[str]:
    if not config.scheduler.enabled:
        return ["定时任务已关闭"]
    lines = [f"签到：{config.scheduler.checkin_cron}（{config.scheduler.timezone}）"]
    if config.hardlink.rules:
        lines.append(f"硬链接：每 {config.scheduler.hardlink_minutes} 分钟")
    else:
        lines.append("硬链接：还没有规则，不会定时执行")
    if _search_enabled(config):
        lines.append(f"辅种搜索：每 {config.scheduler.reseed_hours} 小时")
    else:
        lines.append("辅种搜索：还没有开启站点搜索或监听目录")
    lines.append("辅种校验：每分钟看一次，进度到 100% 才开始做种")
    return lines


def _qb_status(app: FastAPI) -> str:
    now = time.monotonic()
    cached = app.state.qb_cache
    if cached and now - cached[0] < 15:
        return cached[1]
    try:
        with open_qb(app.state.config, timeout=5) as client:
            text = "已连接 " + client.version()
    except Exception as exc:
        text = "未连接：" + str(exc)
    app.state.qb_cache = (now, text)
    return text
