from __future__ import annotations

import copy
import os
import threading
from collections.abc import Callable
from pathlib import Path

import yaml

from ptmanager.config import (
    AppConfig,
    clean_cookie,
    clean_user_agent,
    load_config,
    merge_cookie_update,
    summarize_user_agent,
)
from ptmanager.reseed import clear_site_cooldown


_SETTERS = {
    "qb_url": ("qbittorrent", "url"),
    "download_path": ("paths", "local_prefix"),
    "qb_prefix": ("paths", "qb_prefix"),
    "hardlink_path": ("hardlink", "root"),
    "tmdb_key": ("tmdb", "api_key"),
    "assrt_token": ("subtitles", "assrt_token"),
    "opensubtitles_key": ("subtitles", "opensubtitles_api_key"),
    "user_agent": ("http", "user_agent"),
    "reseed_hours": ("scheduler", "reseed_hours"),
    "reseed_pause": ("reseed", "pause_seconds"),
    "reseed_max_locals": ("reseed", "max_locals_per_run"),
    "reseed_cooldown_days": ("reseed", "search_cooldown_days"),
}
_INT_SETTERS = {"reseed_hours", "reseed_max_locals", "reseed_cooldown_days"}
_FLOAT_SETTERS = {"reseed_pause"}


class ConfigStore:
    def __init__(self, path: Path):
        self.path = path.expanduser().resolve()
        self._lock = threading.Lock()
        self._config = load_config(self.path)
        self._stamp = _stamp(self.path)
        self._failed_stamp: tuple[int, int] | None = None
        self._revision = 0

    def get(self) -> AppConfig:
        with self._lock:
            return self._config

    @property
    def revision(self) -> int:
        with self._lock:
            return self._revision

    def reload_if_changed(self) -> tuple[bool, str | None]:
        stamp = _stamp(self.path)
        with self._lock:
            if stamp == self._stamp or stamp == self._failed_stamp:
                return False, None
        try:
            config = load_config(self.path)
        except (OSError, yaml.YAMLError, ValueError) as exc:
            with self._lock:
                self._failed_stamp = stamp
            return False, f"配置没有热更新，仍使用上一份：{exc}"
        with self._lock:
            self._config = config
            self._stamp = stamp
            self._failed_stamp = None
            self._revision += 1
        return True, None

    def force_reload(self) -> tuple[bool, str | None]:
        with self._lock:
            self._stamp = None
            self._failed_stamp = None
        return self.reload_if_changed()

    def set_value(self, key: str, value: str) -> None:
        if key not in _SETTERS:
            names = "、".join(_SETTERS)
            raise ValueError(f"可设置的项：{names}")
        section, field = _SETTERS[key]
        parsed_value: object = value
        if key == "user_agent":
            cleaned = clean_user_agent(value)
            if cleaned.lower() in {"clear", "reset", "default", "清空", "默认"}:
                cleaned = ""
            if cleaned and not cleaned.isascii():
                raise ValueError("User-Agent 不能包含中文或非 ASCII 字符")
            parsed_value = cleaned
        elif key in _INT_SETTERS:
            try:
                parsed_value = int(value.strip())
            except ValueError as exc:
                raise ValueError(f"{key} 必须是整数") from exc
        elif key in _FLOAT_SETTERS:
            try:
                parsed_value = float(value.strip())
            except ValueError as exc:
                raise ValueError(f"{key} 必须是数字") from exc
        raw = self._raw()
        block = raw.get(section)
        if not isinstance(block, dict):
            block = {}
            raw[section] = block
        block[field] = parsed_value
        self._commit(raw)
        if key == "user_agent":
            clear_site_cooldown(None)

    def upsert_site(self, site_id: str, url: str, name: str = "") -> None:
        raw = self._raw()
        sites = _site_list(raw)
        found = _find_site(sites, site_id)
        if found is None:
            found = {
                "id": site_id,
                "name": name or site_id,
                "type": "nexusphp",
                "url": url,
                "cookie": "",
                "checkin": {"enabled": True, "method": "GET", "path": "/attendance.php"},
                "search": {"enabled": True, "path": "/torrents.php", "download_path": "/download.php?id={id}"},
            }
            sites.append(found)
        else:
            found["url"] = url
            if name:
                found["name"] = name
        raw["sites"] = sites
        self._commit(raw)

    def set_site_cookie(self, site_id: str, cookie: str) -> None:
        raw = self._raw()
        sites = _site_list(raw)
        found = _find_site(sites, site_id)
        if found is None:
            raise ValueError(f"没有这个站点：{site_id}。先用 /site add 添加")
        cleaned = clean_cookie(cookie)
        if cleaned and not cleaned.isascii():
            raise ValueError("站点 Cookie 包含中文或非 ASCII 字符，请重新复制浏览器请求头中的 Cookie")
        found["cookie"] = merge_cookie_update(str(found.get("cookie") or ""), cleaned)
        raw["sites"] = sites
        self._commit(raw)
        clear_site_cooldown(site_id)

    def set_site_enabled(self, site_id: str, feature: str, enabled: bool) -> None:
        if feature == "search":
            raise ValueError("所有已配置站点默认全部参与辅种和搜索，不支持单独开关")
        if feature != "checkin":
            raise ValueError("只能开关 checkin")
        raw = self._raw()
        sites = _site_list(raw)
        found = _find_site(sites, site_id)
        if found is None:
            raise ValueError(f"没有这个站点：{site_id}")
        block = found.get(feature)
        if not isinstance(block, dict):
            block = {}
            found[feature] = block
        block["enabled"] = enabled
        raw["sites"] = sites
        self._commit(raw)

    def remove_site(self, site_id: str) -> None:
        raw = self._raw()
        sites = _site_list(raw)
        kept = [item for item in sites if not (isinstance(item, dict) and str(item.get("id")) == site_id)]
        if len(kept) == len(sites):
            raise ValueError(f"没有这个站点：{site_id}")
        raw["sites"] = kept
        self._commit(raw)

    def edit(self, mutate: Callable[[dict], None]) -> bool:
        """改内存里的配置。内容没变就不写文件，避免把注释冲掉。"""
        raw = self._raw()
        before = copy.deepcopy(raw)
        mutate(raw)
        if raw == before:
            return False
        self._commit(raw)
        return True

    def _raw(self) -> dict:
        raw = yaml.safe_load(self.path.read_text(encoding="utf-8")) or {}
        if not isinstance(raw, dict):
            raise ValueError("配置文件的顶层必须是映射")
        return raw

    def _commit(self, raw: dict) -> None:
        text = yaml.safe_dump(raw, allow_unicode=True, sort_keys=False)
        temp = self.path.with_suffix(self.path.suffix + ".tmp")
        temp.write_text(text, encoding="utf-8")
        try:
            load_config(temp)
        except (OSError, yaml.YAMLError, ValueError):
            temp.unlink(missing_ok=True)
            raise
        temp.replace(self.path)
        _applied, error = self.reload_if_changed()
        if error:
            raise ValueError(error)


def describe_config(config: AppConfig) -> str:
    users = "、".join(str(item) for item in config.telegram.allowed_user_ids) or "未设置"
    lines = [
        f"qB：{config.qbittorrent.url}",
        f"qB 用户名：{config.qbittorrent.username or '未设置'}",
        f"qB 密码：{'已填写' if config.qbittorrent.password else '未填写'}",
        f"下载自动套文件夹：{'开' if config.qbittorrent.enforce_subfolder else '关'}（历史裸视频整理：{'开' if config.qbittorrent.tidy_orphans else '关'}）",
        f"qB 下载路径前缀：{config.paths.qb_prefix or '未设置'}",
        f"本机下载路径：{config.paths.local_prefix or '未设置'}",
        f"硬链接目录：{config.hardlink.root or '未设置'}",
        f"目录语言：{'中文' if config.library.language == 'zh' else '英文'}",
        _describe_subtitles(config),
        f"TMDB Key：{'已填写' if config.tmdb.api_key else '未填写'}",
        _describe_llm(config),
        f"签到时间：{config.scheduler.checkin_cron}（{config.scheduler.timezone}）",
        f"辅种频率：每 {config.scheduler.reseed_hours} 小时，间隔 {config.reseed.pause_seconds:g}s，每轮最多 {config.reseed.max_locals_per_run} 部，{config.reseed.search_cooldown_days} 天内不重搜",
        f"通用 User-Agent：{summarize_user_agent(config.http.user_agent) if config.http.user_agent else '未设置（跟随浏览器指纹）'}",
        f"允许的用户：{users}",
        _describe_update(config),
    ]
    if config.reseed.mirror_root:
        lines.append(f"辅种镜像目录：{config.reseed.mirror_root}")
    if config.reseed.watch_dir:
        lines.append(f"辅种监听目录：{config.reseed.watch_dir}")
    if config.http.proxy:
        lines.append(f"HTTP 代理：{config.http.proxy}")
    if config.telegram.proxy:
        lines.append(f"Telegram 代理：{config.telegram.proxy}")
    lines.append(describe_sites(config))
    return "\n".join(lines)


def _describe_llm(config: AppConfig) -> str:
    if config.llm.api_key:
        state = "已填写"
    elif os.environ.get("DEEPSEEK_API_KEY", "").strip():
        state = "使用环境变量"
    else:
        state = "未填写"
    return f"模型：{config.llm.model}，Key {state}"


def _describe_subtitles(config: AppConfig) -> str:
    sub = config.subtitles
    if not sub.enabled:
        return "中文字幕：关"
    sources = ["迅雷(免Key)"]
    if sub.assrt_token:
        sources.append("Assrt(已填Token)")
    if sub.opensubtitles_api_key:
        sources.append("OpenSubtitles(已填Key)")
    skip = "跳过已有内封" if sub.skip_if_embedded else "强制外挂"
    return f"中文字幕：开（{' / '.join(sources)}，{skip}）"


def format_update_interval(minutes: int) -> str:
    if minutes == 1440:
        return "每天一次"
    if minutes % 1440 == 0:
        return f"每 {minutes // 1440} 天"
    if minutes % 60 == 0:
        return f"每 {minutes // 60} 小时"
    return f"每 {minutes} 分钟"


def _describe_update(config: AppConfig) -> str:
    options = config.update
    if not options.enabled:
        return "自动更新：关"
    branch = options.branch or "当前分支"
    repo = options.repository or os.environ.get("PT_REPOSITORY", "").strip()
    repo_part = f"，仓库 {repo}" if repo else ""
    token = "，Token 已填写" if options.token else ""
    return f"自动更新：{format_update_interval(options.interval_minutes)}，分支 {branch}{repo_part}{token}"


def describe_sites(config: AppConfig) -> str:
    if not config.sites:
        return "站点：还没有。可直接发站点地址和 Cookie 给机器人，或用 /site add 添加"
    lines = []
    for site in config.sites:
        cookie = "已填写" if site.cookie else "未填写"
        checkin = "开" if site.checkin.enabled else "关"
        lines.append(f"站点 {site.id}（{site.name}）：{site.url}，Cookie {cookie}，签到 {checkin}，自动辅种")
    return "\n".join(lines)


def _site_list(raw: dict) -> list:
    sites = raw.get("sites")
    if sites is None:
        return []
    if not isinstance(sites, list):
        raise ValueError("sites 必须是列表")
    return sites


def _find_site(sites: list, site_id: str) -> dict | None:
    for item in sites:
        if isinstance(item, dict) and str(item.get("id")) == site_id:
            return item
    return None


def _stamp(path: Path) -> tuple[int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return stat.st_mtime_ns, stat.st_size
