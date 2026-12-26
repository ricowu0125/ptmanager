from __future__ import annotations

import json
import re
from contextlib import contextmanager
from html import unescape
from typing import Iterator
from urllib.parse import urlparse

import httpx

from ptmanager.config import HttpConfig, SiteConfig
from ptmanager.models import SearchHit
from ptmanager.textutil import decode_body, html_to_text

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
    r"""href=['"][^'"]*?details\.php\?id=(\d+)[^'"]*['"]([^>]*)>(.*?)</a>""",
    re.I | re.S,
)
_DOWNLOAD_RE = re.compile(r"""download\.php\?id=(\d+)""", re.I)
_TITLE_RE = re.compile(r"""title=['"]([^'"]+)['"]""", re.I)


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
    if _has_any(text, ("请先登录", "请登录", "未登录", "没有登录", "not logged in")):
        return "failed", "未登录，Cookie 无效或已过期"
    if _has_any(text, ("验证码", "captcha")):
        return "failed", "站点要求验证码，这次签到需要在浏览器里手动完成"
    already = [*DEFAULT_ALREADY, *(already_keywords or [])]
    success = [*DEFAULT_SUCCESS, *(success_keywords or [])]
    if _has_any(text, already):
        return "already", _excerpt(text)
    if _has_any(text, success):
        return "ok", _excerpt(text)
    if data is not None and _json_success(data) and not _has_any(text, ("失败", "错误", "error", "fail")):
        return "ok", _excerpt(text) or "签到接口返回成功"
    if _has_any(text, ("失败", "错误")):
        return "failed", _excerpt(text)
    if not text:
        return "failed", "站点返回空内容"
    return "failed", "无法判断签到结果：" + _excerpt(text)


def parse_search_results(html: str, site_id: str) -> list[SearchHit]:
    names: dict[str, str] = {}
    for match in _DETAIL_RE.finditer(html):
        torrent_id = match.group(1)
        title = ""
        title_match = _TITLE_RE.search(match.group(2))
        if title_match:
            title = unescape(title_match.group(1)).strip()
        inner = html_to_text(match.group(3))
        names[torrent_id] = title or inner or names.get(torrent_id, "")
    hits: list[SearchHit] = []
    seen: set[str] = set()
    for match in _DOWNLOAD_RE.finditer(html):
        torrent_id = match.group(1)
        if torrent_id in seen:
            continue
        seen.add(torrent_id)
        hits.append(SearchHit(site_id, torrent_id, names.get(torrent_id, "")))
    return hits


class NexusPHPAdapter:
    def __init__(self, site: SiteConfig, http: HttpConfig):
        self.site = site
        self.http = http

    def _headers(self) -> dict[str, str]:
        ua = self.site.user_agent or self.http.user_agent
        cookie = self.site.cookie
        referer = self.site.url + "/"
        if cookie and not cookie.isascii():
            raise SiteError(f"站点 {self.site.name} 的 Cookie 包含非 ASCII 字符（疑似被误填为占位文本），请重新发送正确的浏览器 Cookie")
        if ua and not ua.isascii():
            raise SiteError(f"站点 {self.site.name} 的 User-Agent 包含非 ASCII 字符")
        if referer and not referer.isascii():
            raise SiteError(f"站点 {self.site.name} 的地址包含非 ASCII 字符")
        return {
            "User-Agent": ua,
            "Cookie": cookie,
            "Referer": referer,
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6",
            "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
        }

    @contextmanager
    def open_client(self) -> Iterator[httpx.Client]:
        headers = self._headers()
        client = httpx.Client(
            timeout=self.http.timeout_seconds,
            follow_redirects=True,
            trust_env=False,
            proxy=self.site.proxy or None,
            headers=headers,
        )
        try:
            yield client
        finally:
            client.close()

    def checkin(self, client: httpx.Client) -> tuple[str, str]:
        url = _join(self.site.url, self.site.checkin.path)
        method = self.site.checkin.method
        try:
            if method == "POST":
                response = client.post(url, data=self.site.checkin.body or None, headers=self._headers())
            else:
                response = client.get(url, headers=self._headers())
        except httpx.HTTPError as exc:
            raise SiteError(f"请求失败：{exc}") from exc
        text = decode_body(response.content, response.headers.get("content-type", ""))
        return classify_checkin(
            response.status_code,
            text,
            str(response.url),
            already_keywords=self.site.checkin.already_keywords,
            success_keywords=self.site.checkin.success_keywords,
        )

    def search(self, client: httpx.Client, query: str) -> list[SearchHit]:
        params = dict(self.site.search.extra_params)
        params["search"] = query
        url = _join(self.site.url, self.site.search.path)
        try:
            response = client.get(url, params=params, headers=self._headers())
        except httpx.HTTPError as exc:
            raise SiteError(f"搜索失败：{exc}") from exc
        if "login.php" in str(response.url):
            raise SiteError("搜索时未登录，Cookie 无效或已过期")
        html = decode_body(response.content, response.headers.get("content-type", ""))
        return parse_search_results(html, self.site.id)

    def download(self, client: httpx.Client, hit: SearchHit) -> bytes:
        try:
            path = self.site.search.download_path.format(id=hit.torrent_id)
        except (KeyError, IndexError, ValueError) as exc:
            raise SiteError("download_path 写法不正确，需要包含 {id}") from exc
        url = path if path.startswith(("http://", "https://")) else _join(self.site.url, path)
        try:
            response = client.get(url, headers=self._headers())
        except httpx.HTTPError as exc:
            raise SiteError(f"下载种子失败：{exc}") from exc
        if "login.php" in str(response.url) or not response.content.startswith(b"d"):
            raise SiteError(f"站点 {self.site.name} 没有返回种子文件，可能是登录失效或没有下载权限")
        return response.content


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


def _has_any(text: str, words: tuple[str, ...] | list[str]) -> bool:
    lowered = text.lower()
    return any(word.lower() in lowered for word in words if word)


def _excerpt(text: str) -> str:
    compact = re.sub(r"\s+", " ", text).strip()
    for token in ("签到", "attendance", "check in", "check-in"):
        index = compact.lower().find(token.lower()) if token.isascii() else compact.find(token)
        if index >= 0:
            start = max(0, index - 12)
            return compact[start : start + 160]
    return compact[:160]
