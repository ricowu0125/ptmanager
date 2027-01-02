from __future__ import annotations

from datetime import datetime, timezone as _dt_timezone
from email.utils import parsedate_to_datetime
import hashlib
import importlib
import ipaddress
import json
import re
from contextlib import contextmanager
from html import unescape
import logging
from typing import TYPE_CHECKING, Any, Iterator
from urllib.parse import urlparse

import httpx

try:
    from curl_cffi import CurlError as _CurlError, requests as _curl_requests
except ImportError:  # 旧镜像热更新补装 curl_cffi 前的平滑回退，避免进程启动崩溃
    _CurlError = None  # type: ignore[assignment,misc]
    _curl_requests = None  # type: ignore[assignment]

from ptmanager.config import (
    DEFAULT_USER_AGENT,
    HttpConfig,
    SiteConfig,
    clean_user_agent,
    format_cookie_pairs,
    is_legacy_default_user_agent,
    parse_cookie_pairs,
)
from ptmanager.models import SearchHit
from ptmanager.textutil import decode_body, html_to_text, human_bytes
from ptmanager.timeutil import now_text

if TYPE_CHECKING:
    from ptmanager.db import Database

log = logging.getLogger("ptmanager.site")
# 记住本次进程中直连超时、需要走代理才通的站点，避免每次请求重复等超时
_SITE_PREFERRED_PROXY: dict[str, str | None] = {}


def _ensure_curl_cffi():
    """延迟加载 curl_cffi（允许后台补装依赖后当前进程立即切换，无需崩溃）。"""
    global _CurlError, _curl_requests
    if _curl_requests is not None:
        return _curl_requests, _CurlError
    importlib.invalidate_caches()
    try:
        from curl_cffi import CurlError as ce, requests as cr
    except ImportError:
        return None, None
    _CurlError = ce
    _curl_requests = cr
    return cr, ce


def _http_error_types() -> tuple[type[BaseException], ...]:
    if _CurlError is not None:
        return (_CurlError, httpx.HTTPError)
    return (httpx.HTTPError,)

DEFAULT_ALREADY = (
    "已经签到",
    "已签到",
    "重复签到",
    "今日已签",
    "请勿重复",
    "already attended",
    "already signed",
    "already checked in",
)
DEFAULT_SUCCESS = (
    "签到成功",
    "签到所得",
    "本次签到获得",
    "attendance successful",
    "successfully checked in",
    "check-in successful",
)
_DETAIL_RE = re.compile(
    r"""href=['"]([^'"]*?(?<![a-zA-Z0-9_])details\.php\?id=(\d+)[^'"]*)['"]([^>]*)>(.*?)</a>""",
    re.I | re.S,
)
_DOWNLOAD_RE = re.compile(r"""download\.php\?id=(\d+)""", re.I)
_TITLE_RE = re.compile(r"""title=['"]([^'"]+)['"]""", re.I)
_SUBTITLE_SPAN_RE = re.compile(
    r"""<span[^>]*class=['"][^'"]*torrent-subtitle-text[^'"]*['"][^>]*>(.*?)</span>""",
    re.I | re.S,
)
_DATA_SIZE_RE = re.compile(r"""data-size-bytes=['"](\d+)['"]""", re.I)
_DATA_SEEDERS_RE = re.compile(r"""data-seeders=['"](\d+)['"]""", re.I)
_DATA_LEECHERS_RE = re.compile(r"""data-leechers=['"](\d+)['"]""", re.I)
_SIZE_TEXT_RE = re.compile(
    r"""(\d+(?:\.\d+)?)\s*(?:<br\s*/?>\s*)?(TiB|GiB|MiB|KiB|TB|GB|MB|KB)\b""",
    re.I,
)
_DISCOUNT_PATTERNS = (
    (re.compile(r"""class=['"][^'"]*\bpro_free2up\b""", re.I), "2xFree"),
    (re.compile(r"""class=['"][^'"]*\bpro_free\b""", re.I), "Free"),
    (re.compile(r"""class=['"][^'"]*\bpro_50pctdown2up\b""", re.I), "2x50%"),
    (re.compile(r"""class=['"][^'"]*\bpro_50pctdown\b""", re.I), "50%"),
    (re.compile(r"""class=['"][^'"]*\bpro_30pctdown\b""", re.I), "30%"),
    (re.compile(r"""class=['"][^'"]*\bpro_2up\b""", re.I), "2x"),
)
_SIZE_UNITS = {
    "KB": 1024,
    "KIB": 1024,
    "MB": 1024**2,
    "MIB": 1024**2,
    "GB": 1024**3,
    "GIB": 1024**3,
    "TB": 1024**4,
    "TIB": 1024**4,
}


class SiteError(RuntimeError):
    pass


def is_placeholder(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in {"example.com", "example.org", "www.example.com"}


def classify_checkin(
    status_code: int,
    body: str,
    final_url: str,
    *,
    already_keywords: list[str] | None = None,
    success_keywords: list[str] | None = None,
) -> tuple[str, str]:
    if status_code >= 400:
        return "failed", f"HTTP {status_code}"
    lowered_url = final_url.lower()
    if "login.php" in lowered_url or "takelogin" in lowered_url:
        return "failed", "未登录，Cookie 无效或已过期"
    data = _json_object(body)
    text = _json_text(data) if data is not None else html_to_text(body)
    has_auth = data is None and _has_auth_markers(body)
    if not has_auth and _has_any(text, ("请先登录", "请登录", "未登录", "没有登录", "not logged in")):
        return "failed", "未登录，Cookie 无效或已过期"
    if _has_any(text, ("验证码", "人机验证", "captcha")):
        return "failed", "站点要求验证码，这次签到需要在浏览器里手动完成"
    already = [*DEFAULT_ALREADY, *(already_keywords or [])]
    success = [*DEFAULT_SUCCESS, *(success_keywords or [])]
    matched_already = _first_match(text, already)
    if matched_already:
        return "already", _clean_checkin_excerpt(text, matched_already)
    matched_success = _first_match(text, success)
    if matched_success:
        return "ok", _clean_checkin_excerpt(text, matched_success)
    if data is not None and _json_success(data) and not _has_any(text, ("失败", "错误", "error", "fail")):
        return "ok", _excerpt(text) or "签到接口返回成功"
    matched_fail = _first_match(text, ("失败", "错误"))
    if matched_fail:
        return "failed", _clean_checkin_excerpt(text, matched_fail)
    if not text:
        return "failed", "站点返回空内容"
    return "failed", "无法判断签到结果：" + _excerpt(text)


def parse_search_results(html: str, site_id: str, site_name: str = "") -> list[SearchHit]:
    # 先收集每个种子的主标题链接（跳过 #startcomments / #seeders / #leechers 等评论/做种数链接，避免覆盖真实标题）
    names: dict[str, str] = {}
    title_pos: dict[str, int] = {}
    title_end: dict[str, int] = {}
    for match in _DETAIL_RE.finditer(html):
        href = match.group(1).lower()
        torrent_id = match.group(2)
        if any(token in href for token in ("#startcomments", "#seeders", "#leechers", "cmtpage=", "dllist=1")):
            continue
        attrs = match.group(3)
        title_match = _TITLE_RE.search(attrs)
        # 有些 NexusPHP 的 title="..." 写在 href 前面，向后回看 <a 标签开头兜底
        if not title_match:
            tag_start = html.rfind("<a", max(0, match.start() - 400), match.start())
            if tag_start >= 0:
                title_match = _TITLE_RE.search(html[tag_start : match.start()])
        title = unescape(title_match.group(1)).strip() if title_match else ""
        inner = html_to_text(match.group(4))
        candidate = title or inner
        if not candidate:
            continue
        if torrent_id not in names:
            names[torrent_id] = candidate
            title_pos[torrent_id] = match.start()
            title_end[torrent_id] = match.end()

    entries: list[tuple[str, int]] = []
    seen: set[str] = set()
    for match in _DOWNLOAD_RE.finditer(html):
        torrent_id = match.group(1)
        if torrent_id in seen:
            continue
        seen.add(torrent_id)
        entries.append((torrent_id, match.start()))

    hits: list[SearchHit] = []
    for idx, (torrent_id, dl_pos) in enumerate(entries):
        t_pos = title_pos.get(torrent_id, dl_pos)
        prev_dl = entries[idx - 1][1] if idx > 0 else 0
        next_tid, next_dl = entries[idx + 1] if idx + 1 < len(entries) else ("", len(html))
        next_anchor = min(title_pos.get(next_tid, next_dl), next_dl) if next_tid else len(html)

        row_start = max(prev_dl, min(t_pos, dl_pos) - 900)
        # 如果现代 NexusPHP 在 <tr data-torrent-id="..."> 上标了元数据，把切片精确对齐到该 <tr>
        marker = f'data-torrent-id="{torrent_id}"'
        marker_pos = html.rfind(marker, max(prev_dl, row_start - 1500), min(t_pos, dl_pos) + 1)
        if marker_pos >= 0:
            tr_pos = html.rfind("<tr", max(prev_dl, marker_pos - 200), marker_pos)
            if tr_pos >= 0:
                row_start = tr_pos
        row_end = min(next_anchor, max(t_pos, dl_pos) + 5000)
        chunk = html[row_start:row_end]

        subtitle = _extract_subtitle(chunk, title_end.get(torrent_id, t_pos) - row_start)
        size_text, size_bytes = _extract_size(chunk)
        seeders, leechers = _extract_peers(chunk, torrent_id)
        discount = _extract_discount(chunk)
        hits.append(
            SearchHit(
                site_id=site_id,
                torrent_id=torrent_id,
                name=names.get(torrent_id, ""),
                site_name=site_name or site_id,
                subtitle=subtitle,
                size_text=size_text,
                size_bytes=size_bytes,
                seeders=seeders,
                leechers=leechers,
                discount=discount,
            )
        )
    return hits


class NexusPHPAdapter:
    def __init__(
        self,
        site: SiteConfig,
        http: HttpConfig,
        *,
        fallback_proxy: str = "",
        db: Database | None = None,
        timezone: str = "Asia/Shanghai",
    ):
        self.site = site
        self.http = http
        self.fallback_proxy = fallback_proxy.strip()
        self._db = db
        self._timezone = timezone
        self._source_cookie_hash = cookie_source_hash(site.cookie) if site.cookie else ""
        self._cookie = resolve_site_cookie(site, db)

    def _raw_impersonate(self) -> str | None:
        value = (self.site.impersonate or self.http.impersonate or "").strip()
        if not value or value.lower() in {"none", "off", "false"}:
            return None
        return value

    def _effective_user_agent(self) -> str:
        if self.site.user_agent:
            return self.site.user_agent
        global_ua = clean_user_agent(self.http.user_agent)
        if global_ua and not is_legacy_default_user_agent(global_ua):
            return global_ua
        if self._raw_impersonate() is None:
            return DEFAULT_USER_AGENT
        return ""

    def _impersonate(self) -> str | None:
        raw = self._raw_impersonate()
        if raw is None:
            return None
        return _impersonate_for_ua(raw, self._effective_user_agent())

    def _headers(self, *, include_cookie: bool = False) -> dict[str, str]:
        ua = self._effective_user_agent()
        cookie = self._cookie
        referer = self.site.url + "/"
        impersonate = self._impersonate()
        if cookie and not cookie.isascii():
            raise SiteError(f"站点 {self.site.name} 的 Cookie 包含非 ASCII 字符（疑似被误填为占位文本），请重新发送正确的浏览器 Cookie")
        if ua and not ua.isascii():
            raise SiteError(f"站点 {self.site.name} 的 User-Agent 包含非 ASCII 字符")
        if referer and not referer.isascii():
            raise SiteError(f"站点 {self.site.name} 的地址包含非 ASCII 字符")
        if impersonate and not impersonate.isascii():
            raise SiteError(f"站点 {self.site.name} 的 impersonate 配置包含非 ASCII 字符")
        headers: dict[str, str] = {
            "Referer": referer,
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6",
        }
        if ua:
            headers["User-Agent"] = ua
            if impersonate is not None and _is_chromium_impersonate(impersonate):
                headers.update(_chromium_client_hints(ua))
        if impersonate is None:
            headers["Accept"] = "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8"
        if include_cookie and cookie:
            headers["Cookie"] = cookie
        return headers

    def _request_kwargs(self, client: object) -> dict[str, Any]:
        curl_requests, _ = _ensure_curl_cffi()
        if getattr(client, "_ptmanager_cookies_loaded", False):
            _jar, raw_cookie_fallback = _parse_cookies(self._cookie, self.site.url)
            return {"headers": self._headers(include_cookie=raw_cookie_fallback)}
        if curl_requests is not None and isinstance(client, curl_requests.Session):
            jar, raw_cookie_fallback = _parse_cookies(self._cookie, self.site.url)
            kwargs: dict[str, Any] = {"headers": self._headers(include_cookie=raw_cookie_fallback)}
            if jar is not None:
                kwargs["cookies"] = jar
            return kwargs
        return {"headers": self._headers(include_cookie=bool(self._cookie))}

    @contextmanager
    def open_client(self) -> Iterator[Any]:
        curl_requests, curl_error = _ensure_curl_cffi()
        impersonate = self._impersonate() if curl_requests is not None else None
        if curl_requests is not None:
            jar, raw_cookie_fallback = _parse_cookies(self._cookie, self.site.url)
            headers = self._headers(include_cookie=raw_cookie_fallback)
        else:
            log.warning("curl_cffi 尚未安装，站点 %s 暂回退到 httpx（等待自动补装依赖完成）", self.site.id)
            jar, raw_cookie_fallback = None, True
            headers = self._headers(include_cookie=bool(self._cookie))
            headers.setdefault("User-Agent", self._effective_user_agent() or DEFAULT_USER_AGENT)
            headers.setdefault("Accept", "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8")
        primary = self.site.proxy or self.http.proxy or None
        alternate: str | None = None
        if primary is None and self.fallback_proxy:
            alternate = self.fallback_proxy
        elif primary is not None:
            alternate = None

        routes: list[str | None] = [primary]
        if alternate != primary and (alternate is not None or primary is not None):
            routes.append(alternate)

        preferred = _SITE_PREFERRED_PROXY.get(self.site.id)
        if preferred in routes and routes[0] != preferred:
            routes.remove(preferred)
            routes.insert(0, preferred)

        if len(routes) == 1:
            if curl_requests is not None:
                try:
                    client: Any = _create_curl_session(
                        curl_requests,
                        timeout=self.http.timeout_seconds,
                        proxies=_proxy_spec(routes[0]),
                        headers=headers,
                        cookies=jar,
                        impersonate=impersonate,
                    )
                except Exception as exc:
                    if curl_error is not None and isinstance(exc, curl_error):
                        raise SiteError(f"初始化请求客户端失败：{exc}") from exc
                    raise
                client._ptmanager_cookies_loaded = True
            else:
                client = httpx.Client(
                    timeout=self.http.timeout_seconds,
                    follow_redirects=True,
                    trust_env=False,
                    proxy=routes[0],
                    headers=headers,
                )
            try:
                yield client
            finally:
                client.close()
            return

        failover = _AutoProxyClient(
            site_id=self.site.id,
            routes=routes,
            timeout=self.http.timeout_seconds,
            headers=headers,
            raw_cookie="" if raw_cookie_fallback else self._cookie,
            site_url=self.site.url,
            impersonate=impersonate,
        )
        try:
            yield failover
        finally:
            failover.close()

    def _persist_cookies(self, client: Any, response: Any) -> None:
        if not self._cookie:
            return
        status_code = int(getattr(response, "status_code", 0) or 0)
        if status_code <= 0 or status_code >= 400:
            return
        final_url = str(getattr(response, "url", "") or "").lower()
        if "login.php" in final_url or "takelogin" in final_url:
            return
        merged, changed = merge_response_cookies(self._cookie, client=client, response=response)
        if not changed or not merged or merged == self._cookie:
            return
        self._cookie = merged
        if self._db is not None and self._source_cookie_hash:
            try:
                self._db.save_site_cookie(
                    self.site.id,
                    merged,
                    self._source_cookie_hash,
                    now_text(self._timezone),
                )
            except Exception as exc:
                log.warning("站点 %s 持久化更新 Cookie 失败：%s", self.site.id, exc)
                return
        log.info("站点 %s 已自动持久化更新 Cookie（变更键：%s）", self.site.id, ", ".join(changed))

    def checkin(self, client: Any) -> tuple[str, str]:
        url = _join(self.site.url, self.site.checkin.path)
        method = self.site.checkin.method
        kwargs = self._request_kwargs(client)
        try:
            if method == "POST":
                response = client.post(url, data=self.site.checkin.body or None, **kwargs)
            else:
                response = client.get(url, **kwargs)
        except _http_error_types() as exc:
            raise SiteError(f"请求失败：{exc}") from exc
        # 部分 NexusPHP 站点（如 audiences.me）已取消 /attendance.php，404 时自动改走首页模拟登录保活
        if (
            response.status_code == 404
            and method == "GET"
            and self.site.checkin.path.rstrip("/").lower() == "/attendance.php"
        ):
            return self._keepalive_home(client)
        text = decode_body(response.content, response.headers.get("content-type", ""))
        status, message = classify_checkin(
            response.status_code,
            text,
            str(response.url),
            already_keywords=self.site.checkin.already_keywords,
            success_keywords=self.site.checkin.success_keywords,
        )
        if status in {"ok", "already"}:
            self._persist_cookies(client, response)
        return status, message

    def _keepalive_home(self, client: Any) -> tuple[str, str]:
        home_url = _join(self.site.url, "/index.php")
        kwargs = self._request_kwargs(client)
        try:
            home = client.get(home_url, **kwargs)
        except _http_error_types() as exc:
            raise SiteError(f"首页保活请求失败：{exc}") from exc
        if home.status_code >= 400:
            return "failed", f"HTTP {home.status_code}"
        final_url = str(home.url).lower()
        if "login.php" in final_url or "takelogin" in final_url:
            return "failed", "未登录，Cookie 无效或已过期"
        html = decode_body(home.content, home.headers.get("content-type", ""))
        if _has_auth_markers(html):
            self._persist_cookies(client, home)
            return "ok", "已访问首页保活（该站点无独立签到页）"
        text = html_to_text(html)
        if _has_any(text, ("请先登录", "请登录", "未登录", "没有登录", "not logged in")):
            return "failed", "未登录，Cookie 无效或已过期"
        return "failed", "无法确认登录状态（/attendance.php 返回 404）"

    def search(self, client: Any, query: str) -> list[SearchHit]:
        params = dict(self.site.search.extra_params)
        params["search"] = query
        url = _join(self.site.url, self.site.search.path)
        kwargs = self._request_kwargs(client)
        try:
            response = client.get(url, params=params, **kwargs)
        except _http_error_types() as exc:
            raise SiteError(f"搜索失败：{exc}") from exc
        html = decode_body(response.content, response.headers.get("content-type", ""))
        if response.status_code >= 400:
            if _looks_like_cf_challenge(html):
                raise SiteError(
                    f"HTTP {response.status_code}（触发 Cloudflare 验证，可能是代理 IP 被拦截或 cf_clearance 过期）"
                )
            raise SiteError(f"搜索返回 HTTP {response.status_code}")
        if "login.php" in str(response.url):
            raise SiteError("搜索时未登录，Cookie 无效或已过期")
        hits = parse_search_results(html, self.site.id, site_name=self.site.name)
        if not hits:
            text = html_to_text(html)
            if _has_any(text, ("人机验证", "搜索人机验证", "请先通过验证", "captcha")) or _looks_like_cf_challenge(html):
                raise SiteError("站点搜索触发人机验证，无法自动检索，请在浏览器里访问站点完成验证")
        self._persist_cookies(client, response)
        return hits

    def download(self, client: Any, hit: SearchHit) -> bytes:
        try:
            path = self.site.search.download_path.format(id=hit.torrent_id)
        except (KeyError, IndexError, ValueError) as exc:
            raise SiteError("download_path 写法不正确，需要包含 {id}") from exc
        url = path if path.startswith(("http://", "https://")) else _join(self.site.url, path)
        return self.download_url(client, url)

    def download_url(self, client: Any, url: str) -> bytes:
        target = url if url.startswith(("http://", "https://")) else _join(self.site.url, url)
        kwargs = self._request_kwargs(client)
        try:
            response = client.get(target, **kwargs)
        except _http_error_types() as exc:
            raise SiteError(f"下载种子失败：{exc}") from exc
        if response.status_code >= 400:
            html = decode_body(response.content, response.headers.get("content-type", ""))
            if _looks_like_cf_challenge(html):
                raise SiteError(
                    f"下载种子失败：HTTP {response.status_code}（触发 Cloudflare 验证，可能是代理 IP 被拦截或 cf_clearance 过期）"
                )
            raise SiteError(f"下载种子失败：HTTP {response.status_code}")
        if "login.php" in str(response.url) or not response.content.startswith(b"d"):
            html = decode_body(response.content, response.headers.get("content-type", ""))
            if _looks_like_cf_challenge(html) or _has_any(html_to_text(html), ("人机验证", "captcha")):
                raise SiteError(f"站点 {self.site.name} 下载种子触发人机验证，请先在浏览器完成验证或直接上传 .torrent 文件")
            raise SiteError(f"站点 {self.site.name} 没有返回种子文件，可能是登录失效或没有下载权限")
        self._persist_cookies(client, response)
        return response.content


def download_external_torrent(url: str, http: HttpConfig, *, fallback_proxy: str = "") -> bytes:
    """下载未在 sites 中配置的外部 HTTP(S) 种子直链，复用通用 UA、指纹与代理容错。"""
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise SiteError("下载链接必须以 http:// 或 https:// 开头")
    origin = f"{parsed.scheme}://{parsed.netloc}"
    host_label = (parsed.hostname or "外部链接").lower()
    temp_site = SiteConfig(id="external", name=host_label, url=origin, cookie="")
    adapter = NexusPHPAdapter(temp_site, http, fallback_proxy=fallback_proxy)
    with adapter.open_client() as client:
        return adapter.download_url(client, url)


def _join(base: str, path: str) -> str:
    if path.startswith(("http://", "https://")):
        return path
    if not path.startswith("/"):
        path = "/" + path
    return base.rstrip("/") + path


def _json_object(body: str) -> dict | None:
    stripped = body.strip()
    if not stripped.startswith("{"):
        return None
    try:
        data = json.loads(stripped)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _json_text(data: dict) -> str:
    parts: list[str] = []
    for key in ("message", "msg", "data"):
        value = data.get(key)
        if isinstance(value, str):
            parts.append(value)
    for key in ("status", "ret", "code"):
        if key in data:
            parts.append(str(data[key]))
    return " ".join(parts).strip()


def _json_success(data: dict) -> bool:
    status = data.get("status")
    if status in {1, True} or str(status).lower() in {"1", "success", "ok"}:
        return True
    if data.get("ret") in {0, "0"} and "status" not in data:
        return True
    code = data.get("code")
    return code in {0, 200, "0", "200"}


def _first_match(text: str, words: tuple[str, ...] | list[str]) -> str | None:
    lowered = text.lower()
    for word in words:
        if word and word.lower() in lowered:
            return word
    return None


def _has_any(text: str, words: tuple[str, ...] | list[str]) -> bool:
    return _first_match(text, words) is not None


def _has_auth_markers(html: str) -> bool:
    lowered = html.lower()
    if "action=\"takelogin.php\"" in lowered or "action='takelogin.php'" in lowered:
        return False
    return any(marker in lowered for marker in ("logout.php", "userdetails.php", "usercp.php", "mybonus.php"))


def _looks_like_cf_challenge(html: str) -> bool:
    lowered = html.lower()
    return any(
        marker in lowered
        for marker in ("just a moment...", "cf_chl_opt", "challenge-platform", "attention required! | cloudflare")
    )


def _clean_checkin_excerpt(text: str, anchor: str) -> str:
    compact = re.sub(r"\s+", " ", text).strip()
    if not compact:
        return ""
    pos = compact.lower().find(anchor.lower()) if anchor.isascii() else compact.find(anchor)
    if pos < 0:
        return _excerpt(compact)
    # 向前只回溯到最近的分句符/常见前缀，避免把顶部导航栏、公告或 QQ 群号带进来
    left_window = compact[max(0, pos - 40) : pos]
    start = pos - len(left_window)
    for sep in ("抱歉 ", "提示：", "提示:", "。", "！", "!", "\n", "]", "】", "群:"):
        cut = left_window.rfind(sep)
        if cut >= 0:
            candidate_start = (pos - len(left_window)) + cut + len(sep)
            if candidate_start > start:
                start = candidate_start
    prefix = compact[start:pos]
    # 如果前面是类似 "815853113 您今天" 的数字/空格分隔，去掉前面的纯数字垃圾
    num_prefix = re.search(r"(?:^|\s)\d{5,}\s+", prefix)
    if num_prefix:
        start += num_prefix.end()
        prefix = compact[start:pos]
    # 如果命中的本身就是句首关键词（如「签到成功」「本次签到获得」），且前面不是同一句主语（如「您今天」「恭喜」），直接从关键词开始
    if anchor in {"签到成功", "本次签到获得", "签到所得"} and prefix.endswith(" "):
        if not re.search(r"(?:您|恭喜|今日|今天|已经|已)\s*$", prefix):
            start = pos

    tail = compact[start : pos + 140]
    anchor_end_in_tail = (pos - start) + len(anchor)
    # 向后截断只在关键词之后查找页脚/侧栏标记，避免前面的公告含「分享率」把正文误截断
    stop = len(tail)
    for stopper in ("(c)", "©", "Powered by", "[page created", "做种积分", "分享率", "上传量", "下载量"):
        idx = (
            tail.lower().find(stopper.lower(), anchor_end_in_tail)
            if stopper.isascii()
            else tail.find(stopper, anchor_end_in_tail)
        )
        if anchor_end_in_tail <= idx < stop:
            stop = idx
    segment = tail[:stop].strip()
    # 优先截取到句号/感叹号为止（只要句号在命中关键词之后）
    anchor_in_seg = (
        segment.lower().find(anchor.lower()) if anchor.isascii() else segment.find(anchor)
    )
    if anchor_in_seg >= 0:
        after_anchor = segment[anchor_in_seg + len(anchor) :]
        sent_end = re.search(r"[。！!]", after_anchor)
        if sent_end:
            segment = segment[: anchor_in_seg + len(anchor) + sent_end.end()].strip()

    # 若页面顶部用户栏带 "(签到已得70)" 而正文中没提到具体数值，简洁附上
    bonus = re.search(r"签到已得\s*(\d+(?:\.\d+)?)", compact)
    if bonus and bonus.group(1) not in segment:
        segment = segment.rstrip("。") + f"（签到已得 {bonus.group(1)}）"
    return segment[:140]


def _excerpt(text: str) -> str:
    compact = re.sub(r"\s+", " ", text).strip()
    for token in ("签到", "attendance", "check in", "check-in"):
        index = compact.lower().find(token.lower()) if token.isascii() else compact.find(token)
        if index >= 0:
            start = max(0, index - 12)
            return compact[start : start + 160]
    return compact[:160]


def _extract_subtitle(chunk: str, after_title: int) -> str:
    span = _SUBTITLE_SPAN_RE.search(chunk)
    if span:
        return html_to_text(span.group(1))[:160]
    if after_title < 0 or after_title >= len(chunk):
        return ""
    tail = chunk[after_title : after_title + 1600]
    td_end = tail.lower().find("</td>")
    if td_end <= 0:
        return ""
    cell = tail[:td_end]
    br = re.search(r"<br\s*/?>", cell, re.I)
    if not br:
        return ""
    after_br = cell[br.end() :]
    after_br = re.sub(r"(?is)<span[^>]*class=['\"][^'\"]*\btags\b[^'\"]*['\"][^>]*>.*?</span>", " ", after_br)
    text = html_to_text(after_br)
    if not text or text.startswith("剩余时间"):
        return ""
    return text[:160]


def _extract_size(chunk: str) -> tuple[str, int]:
    data_match = _DATA_SIZE_RE.search(chunk)
    if data_match:
        size_bytes = int(data_match.group(1))
        return human_bytes(size_bytes), size_bytes
    text_match = _SIZE_TEXT_RE.search(chunk)
    if not text_match:
        return "", 0
    num = float(text_match.group(1))
    unit = text_match.group(2).upper()
    size_bytes = int(num * _SIZE_UNITS.get(unit, 1))
    shown_unit = unit.replace("IB", "B")
    return f"{text_match.group(1)} {shown_unit}", size_bytes


def _extract_peers(chunk: str, torrent_id: str) -> tuple[int | None, int | None]:
    seeders = _extract_peer_count(chunk, torrent_id, "seeders", _DATA_SEEDERS_RE)
    leechers = _extract_peer_count(chunk, torrent_id, "leechers", _DATA_LEECHERS_RE)
    if seeders is None or leechers is None:
        size_match = _SIZE_TEXT_RE.search(chunk)
        if size_match:
            after_size = chunk[size_match.end() :]
            cells = re.findall(r"(?is)<td\b[^>]*>(.*?)</td>", after_size)[:3]
            nums = [_parse_int(html_to_text(cell)) for cell in cells]
            if seeders is None and len(nums) >= 1 and nums[0] is not None:
                seeders = nums[0]
            if leechers is None and len(nums) >= 2 and nums[1] is not None:
                leechers = nums[1]
    return seeders, leechers


def _extract_peer_count(chunk: str, torrent_id: str, anchor: str, data_re: re.Pattern[str]) -> int | None:
    link = re.search(
        rf"""href=['"][^'"]*details\.php\?id={re.escape(torrent_id)}[^'"]*#{anchor}['"][^>]*>(.*?)</a>""",
        chunk,
        re.I | re.S,
    )
    if link:
        parsed = _parse_int(html_to_text(link.group(1)))
        if parsed is not None:
            return parsed
    data = data_re.search(chunk)
    if data:
        return int(data.group(1))
    return None


def _extract_discount(chunk: str) -> str:
    for pattern, label in _DISCOUNT_PATTERNS:
        if pattern.search(chunk):
            return label
    return ""


def _parse_int(text: str) -> int | None:
    cleaned = text.replace(",", "").strip()
    if cleaned.isdigit():
        return int(cleaned)
    return None


def _normalize_proxy(proxy: str | None) -> str | None:
    if not proxy:
        return None
    if proxy.startswith("socks5://"):
        return "socks5h://" + proxy[len("socks5://") :]
    return proxy


def _proxy_spec(proxy: str | None) -> dict[str, str] | None:
    normalized = _normalize_proxy(proxy)
    if not normalized:
        return None
    return {"http": normalized, "https": normalized}


def _curl_timeout(total_seconds: float, connect_cap: float | None = None) -> float | tuple[float, float]:
    total = float(total_seconds)
    if connect_cap is not None and connect_cap < total:
        return (float(connect_cap), total - float(connect_cap))
    return total


def _cookie_domain(site_url: str) -> str:
    host = (urlparse(site_url).hostname or "").strip().lower().rstrip(".")
    if not host or host == "localhost" or "." not in host:
        return ""
    try:
        ipaddress.ip_address(host)
        return ""
    except ValueError:
        pass
    if host.startswith("www.") and host.count(".") >= 2:
        return host[4:]
    return host


def _parse_cookies(raw: str, site_url: str) -> tuple[Any, bool]:
    """将浏览器 Cookie 字符串解析为 curl_cffi Cookies；无有效键值对时回退原始 Cookie 头。"""
    if not raw:
        return None, False
    curl_requests, _ = _ensure_curl_cffi()
    if curl_requests is None:
        return None, True
    pairs: list[tuple[str, str]] = []
    seen: set[str] = set()
    for part in raw.split(";"):
        item = part.strip()
        if not item or "=" not in item:
            continue
        name, value = item.split("=", 1)
        name = name.strip()
        if name and name not in seen:
            seen.add(name)
            pairs.append((name, value.strip()))
    if not pairs:
        return None, True
    jar = curl_requests.Cookies()
    domain = _cookie_domain(site_url)
    for name, value in pairs:
        if domain:
            jar.set(name, value, domain=domain)
        else:
            jar.set(name, value)
    return jar, False


_PROTECTED_AUTH_COOKIE_HINTS = ("c_secure_", "uid", "pass", "auth", "login", "token")


def cookie_source_hash(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def resolve_site_cookie(site: SiteConfig, db: Database | None) -> str:
    base = site.cookie
    if not base:
        return ""
    if db is None:
        return base
    expected_hash = cookie_source_hash(base)
    try:
        row = db.get_site_cookie(site.id)
    except Exception:
        return base
    if row is None:
        return base
    if str(row.get("source_hash") or "") == expected_hash and str(row.get("cookie") or "").strip():
        return str(row["cookie"])
    # 配置里的源 Cookie 已被用户手动更新，清理旧的持久化记录，立即启用新 Cookie
    try:
        db.delete_site_cookie(site.id)
    except Exception:
        pass
    return base


def _is_chromium_impersonate(impersonate: str) -> bool:
    lowered = impersonate.lower()
    return lowered.startswith(("chrome", "edge"))


def _impersonate_for_ua(configured: str, ua: str) -> str:
    if not ua or configured.lower() != "chrome":
        return configured
    lowered = ua.lower()
    if "firefox/" in lowered:
        return "firefox"
    if "safari/" in lowered and not any(
        token in lowered for token in ("chrome/", "chromium/", "crios/", "edg/", "opr/")
    ):
        if "iphone" in lowered or "ipad" in lowered:
            return "safari_ios"
        return "safari"
    if "android" in lowered and "chrome/" in lowered:
        return "chrome_android"
    return configured


def _chromium_client_hints(ua: str) -> dict[str, str]:
    edge = re.search(r"Edg/(\d+)", ua)
    chrome = re.search(r"Chrome/(\d+)", ua)
    chromium = re.search(r"Chromium/(\d+)", ua)
    if edge:
        ver = edge.group(1)
        sec_ch_ua = f'"Microsoft Edge";v="{ver}", "Chromium";v="{ver}", "Not_A Brand";v="24"'
    elif chrome:
        ver = chrome.group(1)
        sec_ch_ua = f'"Google Chrome";v="{ver}", "Chromium";v="{ver}", "Not_A Brand";v="24"'
    elif chromium:
        ver = chromium.group(1)
        sec_ch_ua = f'"Chromium";v="{ver}", "Not_A Brand";v="24"'
    else:
        return {}
    lowered = ua.lower()
    mobile = "?1" if ("mobile" in lowered or "android" in lowered) else "?0"
    if "windows" in lowered:
        platform = '"Windows"'
    elif "android" in lowered:
        platform = '"Android"'
    elif "macintosh" in lowered or "mac os x" in lowered:
        platform = '"macOS"'
    elif "cros" in lowered:
        platform = '"Chrome OS"'
    elif "linux" in lowered or "x11" in lowered:
        platform = '"Linux"'
    else:
        platform = '"Unknown"'
    return {
        "sec-ch-ua": sec_ch_ua,
        "sec-ch-ua-mobile": mobile,
        "sec-ch-ua-platform": platform,
    }


def _create_curl_session(
    curl_requests: Any,
    *,
    timeout: float | tuple[float, float],
    proxies: dict[str, str] | None,
    headers: dict[str, str],
    cookies: Any,
    impersonate: str | None,
) -> Any:
    try:
        return curl_requests.Session(
            timeout=timeout,
            allow_redirects=True,
            trust_env=False,
            proxies=proxies,
            headers=headers,
            cookies=cookies,
            impersonate=impersonate,
        )
    except Exception as exc:
        if impersonate and impersonate != "chrome" and "impersonat" in str(exc).lower():
            log.debug("当前 curl_cffi 不支持指纹 %s，回退 chrome：%s", impersonate, exc)
            return curl_requests.Session(
                timeout=timeout,
                allow_redirects=True,
                trust_env=False,
                proxies=proxies,
                headers=headers,
                cookies=cookies,
                impersonate="chrome",
            )
        raise


def _extract_set_cookie_headers(headers: Any) -> list[str]:
    if headers is None:
        return []
    get_list = getattr(headers, "get_list", None)
    if callable(get_list):
        try:
            items = get_list("set-cookie")
            if items:
                return [str(item) for item in items if item]
        except Exception:
            pass
    get_all = getattr(headers, "get_all", None)
    if callable(get_all):
        try:
            items = get_all("set-cookie")
            if items:
                return [str(item) for item in items if item]
        except Exception:
            pass
    if isinstance(headers, dict):
        for key, value in headers.items():
            if str(key).lower() != "set-cookie":
                continue
            if isinstance(value, (list, tuple)):
                return [str(item) for item in value if item]
            if value:
                return [str(value)]
    return []


def _parse_set_cookie(raw_header: str) -> tuple[str, str, bool] | None:
    parts = raw_header.split(";")
    first = parts[0].strip()
    if "=" not in first:
        return None
    name, value = first.split("=", 1)
    name = name.strip()
    value = value.strip()
    if not name:
        return None
    expired = not value or value.lower() == "deleted"
    for attr in parts[1:]:
        token = attr.strip()
        if "=" not in token:
            continue
        ak, av = token.split("=", 1)
        ak_low = ak.strip().lower()
        av_val = av.strip()
        if ak_low == "max-age":
            try:
                if int(av_val) <= 0:
                    expired = True
            except ValueError:
                pass
        elif ak_low == "expires":
            try:
                dt = parsedate_to_datetime(av_val)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=_dt_timezone.utc)
                if dt <= datetime.now(_dt_timezone.utc):
                    expired = True
            except (TypeError, ValueError):
                pass
    return name, value, expired


def _is_protected_auth_cookie(name: str) -> bool:
    low = name.lower()
    return any(hint in low for hint in _PROTECTED_AUTH_COOKIE_HINTS)


def _client_cookie_items(client: Any) -> list[tuple[str, str]]:
    if client is None:
        return []
    active = getattr(client, "active_cookies", None)
    jar = active() if callable(active) else getattr(client, "cookies", None)
    if jar is None:
        return []
    items_fn = getattr(jar, "items", None)
    if not callable(items_fn):
        return []
    out: list[tuple[str, str]] = []
    try:
        for name, value in items_fn():
            out.append((str(name), str(value)))
    except Exception:
        return []
    return out


def merge_response_cookies(
    base_cookie: str,
    *,
    client: Any = None,
    response: Any = None,
) -> tuple[str, list[str]]:
    """合并会话与响应 Set-Cookie，返回更新后的完整 Cookie 字符串及发生变更的键名列表。"""
    before = parse_cookie_pairs(base_cookie)
    merged = dict(before)
    deleted: set[str] = set()

    # 1) 先汇总响应头 Set-Cookie（准确识别删除/过期指令）
    set_cookie_updates: list[tuple[str, str, bool]] = []
    if response is not None:
        for raw_header in _extract_set_cookie_headers(getattr(response, "headers", None)):
            parsed = _parse_set_cookie(raw_header)
            if parsed is not None:
                set_cookie_updates.append(parsed)
                if parsed[2]:
                    deleted.add(parsed[0])

    # 2) 读取会话 CookieJar（覆盖 302 重定向链上提前下发的 Cookie）
    for name, value in _client_cookie_items(client):
        if name in deleted or not name or not value or value.lower() == "deleted":
            continue
        if not (name.isascii() and value.isascii()):
            continue
        merged[name] = value

    # 3) 应用最终响应 Set-Cookie（优先级最高）
    for name, value, expired in set_cookie_updates:
        if expired:
            if not _is_protected_auth_cookie(name):
                merged.pop(name, None)
            continue
        if name.isascii() and value.isascii():
            merged[name] = value

    changed = [k for k, v in merged.items() if before.get(k) != v]
    changed.extend(k for k in before if k not in merged)
    return format_cookie_pairs(merged), changed


class _AutoProxyClient:
    """在直连与备用代理之间自动故障切换，并记住可用链路避免反复等待超时。"""

    _ptmanager_cookies_loaded = True

    def __init__(
        self,
        *,
        site_id: str,
        routes: list[str | None],
        timeout: float,
        headers: dict[str, str],
        raw_cookie: str = "",
        site_url: str = "",
        impersonate: str | None = "chrome",
    ):
        self.site_id = site_id
        self.routes = list(routes)
        self.timeout = timeout
        self.headers = headers
        self.raw_cookie = raw_cookie
        self.site_url = site_url
        self.impersonate = impersonate
        self._clients: dict[str | None, Any] = {}
        self._last_client: Any = None

    def active_cookies(self) -> Any:
        if self._last_client is None:
            return None
        return getattr(self._last_client, "cookies", None)

    def get(self, url: str, **kwargs: object) -> Any:
        return self._request("GET", url, **kwargs)

    def post(self, url: str, **kwargs: object) -> Any:
        return self._request("POST", url, **kwargs)

    def close(self) -> None:
        for client in self._clients.values():
            client.close()
        self._clients.clear()
        self._last_client = None

    def _client_for(self, proxy: str | None) -> Any:
        existing = self._clients.get(proxy)
        if existing is not None:
            return existing
        curl_requests, _ = _ensure_curl_cffi()
        if curl_requests is not None:
            jar, _ = _parse_cookies(self.raw_cookie, self.site_url)
            created: Any = _create_curl_session(
                curl_requests,
                timeout=_curl_timeout(self.timeout, connect_cap=8.0),
                proxies=_proxy_spec(proxy),
                headers=self.headers,
                cookies=jar,
                impersonate=self.impersonate,
            )
        else:
            connect_timeout = min(8.0, float(self.timeout))
            created = httpx.Client(
                timeout=httpx.Timeout(self.timeout, connect=connect_timeout),
                follow_redirects=True,
                trust_env=False,
                proxy=proxy,
                headers=self.headers,
            )
        self._clients[proxy] = created
        return created

    def _request(self, method: str, url: str, **kwargs: object) -> Any:
        last_exc: BaseException | None = None
        last_response: Any = None
        for idx, route in enumerate(list(self.routes)):
            client = self._client_for(route)
            try:
                response = client.request(method, url, **kwargs)
            except _http_error_types() as exc:
                last_exc = exc
                if idx + 1 < len(self.routes):
                    nxt = self.routes[idx + 1]
                    log.debug(
                        "站点 %s 经 %s 请求失败（%s），自动重试 %s",
                        self.site_id,
                        route or "直连",
                        exc,
                        nxt or "直连",
                    )
                continue
            # 某条链路返回 403/503（如代理 IP 触发 Cloudflare 盾）时，不要把它固化为首选，先尝试另一条链路
            if response.status_code in {403, 503} and idx + 1 < len(self.routes):
                last_response = response
                nxt = self.routes[idx + 1]
                log.debug(
                    "站点 %s 经 %s 返回 HTTP %d，尝试切换 %s",
                    self.site_id,
                    route or "直连",
                    response.status_code,
                    nxt or "直连",
                )
                continue
            if idx > 0 and response.status_code < 400:
                # 备用链路成功，提升为本次会话及进程首选链路
                self.routes.remove(route)
                self.routes.insert(0, route)
                _SITE_PREFERRED_PROXY[self.site_id] = route
                log.info("站点 %s 已自动切换至%s链路", self.site_id, route or "直连")
            self._last_client = client
            return response
        if last_response is not None:
            return last_response
        assert last_exc is not None
        raise last_exc
