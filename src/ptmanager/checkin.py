from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import time
from typing import Any, Callable

import httpx

try:
    from curl_cffi import CurlError
except ImportError:  # 旧镜像热更新尚未补装 curl_cffi 时的平滑兼容
    CurlError = OSError  # type: ignore[assignment,misc]

from ptmanager.config import AppConfig, SiteConfig
from ptmanager.db import Database
from ptmanager.models import StepResult
from ptmanager.sites.nexusphp import NexusPHPAdapter, SiteError, is_placeholder
from ptmanager.timeutil import now_text

_LABELS = {
    "ok": "签到成功",
    "already": "今天已经签过",
    "failed": "签到失败",
    "skipped": "跳过",
}


class CheckinService:
    def __init__(
        self,
        config: AppConfig,
        db: Database,
        client_factory: Callable[[SiteConfig], Any] | None = None,
    ):
        self.config = config
        self.db = db
        self.client_factory = client_factory

    def run(self, site_id: str | None = None) -> list[StepResult]:
        sites = list(self.config.sites)
        if site_id is not None:
            sites = [site for site in sites if site.id == site_id]
            if not sites:
                return [StepResult("error", f"没有这个站点：{site_id}")]
        if not sites:
            return [StepResult("warn", "还没有配置站点")]

        results: list[StepResult] = []
        counts = {"ok": 0, "already": 0, "failed": 0, "skipped": 0}
        # 多个不同站点并发签到，避免单站慢响应阻塞其他站；测试注入单 client_factory 时保持顺序
        if len(sites) > 1 and self.client_factory is None:
            with ThreadPoolExecutor(max_workers=min(4, len(sites))) as pool:
                outcomes = list(pool.map(self._one, sites))
            for site, (status, message, _sent) in zip(sites, outcomes):
                counts[status] = counts.get(status, 0) + 1
                self._record(site, status, message, results)
        else:
            sent_request = False
            for site in sites:
                if sent_request and self.config.checkin.pause_seconds:
                    time.sleep(self.config.checkin.pause_seconds)
                status, message, sent_request = self._one(site)
                counts[status] = counts.get(status, 0) + 1
                self._record(site, status, message, results)
        results.append(
            StepResult(
                "info",
                "签到结束："
                f"成功 {counts['ok']}，已签 {counts['already']}，"
                f"失败 {counts['failed']}，跳过 {counts['skipped']}",
            )
        )
        return results

    def _one(self, site: SiteConfig) -> tuple[str, str, bool]:
        if not site.checkin.enabled:
            return "skipped", "未开启签到", False
        if not site.cookie:
            return "skipped", "未配置 Cookie", False
        if is_placeholder(site.url):
            return "skipped", "这是示例站点，没有发起请求", False
        if site.type != "nexusphp":
            return "failed", f"不支持的站点类型 {site.type}", False
        adapter = NexusPHPAdapter(
            site,
            self.config.http,
            fallback_proxy=self.config.telegram.proxy,
            db=self.db,
            timezone=self.config.scheduler.timezone,
        )
        try:
            if self.client_factory is not None:
                status, message = adapter.checkin(self.client_factory(site))
            else:
                with adapter.open_client() as client:
                    status, message = adapter.checkin(client)
        except (SiteError, CurlError, httpx.HTTPError, OSError) as exc:
            return "failed", f"请求失败：{exc}", True
        return status, message, True

    def _record(self, site: SiteConfig, status: str, message: str, results: list[StepResult]) -> None:
        label = _LABELS.get(status, status)
        if status == "failed":
            level = "error"
        elif status == "skipped":
            level = "warn"
        else:
            level = "ok"
        text = f"{site.name}：{label}。{message}" if message else f"{site.name}：{label}"
        results.append(StepResult(level, text))
        self.db.add_checkin(
            site.id,
            status,
            message,
            now_text(self.config.scheduler.timezone),
        )
