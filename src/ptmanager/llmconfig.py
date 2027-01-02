from __future__ import annotations

from collections.abc import Callable
import json
import logging
import os
import re
import time
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import httpx
import yaml
from apscheduler.triggers.cron import CronTrigger

from ptmanager.config import (
    AppConfig,
    UpdateConfig,
    clean_cookie,
    clean_user_agent,
    merge_cookie_update,
    normalize_site_url,
    summarize_user_agent,
)
from ptmanager.reseed import clear_site_cooldown
from ptmanager.store import ConfigStore, describe_config

log = logging.getLogger("ptmanager.llm")


class LlmError(RuntimeError):
    pass


_SYSTEM = """你是 PT 管理机器人的智能理解与配置助手。用户发送的不是斜杠命令，请先判断用户的真实意图（可能是在配置站点/Cookie/qB/路径，也可能是在让你搜索/下载 PT 种子给 qB、执行签到、查看状态、硬链接、整理裸视频、辅种、查看配置、更新代码、查看日志，或者纯粹咨询问题），并只返回一个 json 对象，不要使用 Markdown。
规则：
1. 绝对不要编造没有出现的 Cookie、密码、Key 或 Token；也不要截断、改写用户给的 Cookie，只需去掉开头可能附带的 "Cookie:" 标签。
2. 只输出用户**本次消息明确提到要新增或修改**的字段和站点！不要把「当前配置摘要」里未改动的旧字段或旧站点抄回结果里，更**绝对不要**把摘要里的占位文字（如「已填写」「未填写」「未设置」「使用环境变量」）填进任何字段！
3. reply 里写一句简短中文反馈，不要在 reply 中重复任何 Cookie、密码、Key 或 Token。
4. 没提到的字符串字段用空字符串 ""；没提到的布尔开关不要写或用 null。
5. 不能修改 Telegram 机器人 token。
6. 如果用户一次性给了多个站点（无论按行、按段落、表格、YAML 还是网址+Cookie），全部拆进 sites 数组；站点网址若带 /index.php、/torrents.php 等页面路径，请保留站点根地址（例如 https://audiences.me）。
7. sites 每项的 id 只能用小写英文字母、数字、下划线或连字符（如 audiences、mteam、hdsky）；若无法确定 id 但有 url，就把 id 留空字符串，程序会自动按域名生成。若只是更新已有站点的 Cookie/开关，可填对应的 id 或与当前配置一致的站点 name。

json 字段：
- intent：用户意图，必须是以下之一：
  - "config"：用户在提供或修改配置（站点、Cookie、qB、路径、Key、代理、开关等）
  - "search"：搜索 PT 站点种子并返回候选列表（用户说「搜一下/找一下某某电影/剧集」时使用，必填 action_query，可选 action_site）
  - "download"：下载种子并推送给 qBittorrent（用户说「下载第 1 个」「下 2 和 3」时填 action_indices 整数数组；若用户给了站点和种子 ID，填 action_site 和 action_torrent_id；若用户给了种子下载 URL / 详情页链接 / 磁力链，填 action_url）
  - "search_download"：用户明确要求**搜索并直接自动下载推送给 qB**（如「搜一下哈利波特 S01E03 直接下到 qb」「帮我找沙丘2 2160p 并下载」；必填 action_query，可选 action_site）
  - "progress"：查询 qBittorrent 当前正在下载的任务进度、下载速度和剩余时间（如「看看下载进度」「正在下什么」「下完了吗」）
  - "status"：查看当前运行状态 / qB / 签到与辅种状态
  - "checkin"：立即执行站点签到（若指定某站，把站点 id 或名称放进 action_site）
  - "link_preview"：预览硬链接；"link_go"：执行硬链接并辅种
  - "sub_preview"：扫描媒体库里缺少中文字幕的影片（可选 action_query 按片名过滤）；"sub_go"：为缺少中文字幕的影片下载中文字幕（可选 action_query 按片名过滤）
  - "tidy_preview"：预览下载目录裸视频整理；"tidy_go"：执行裸视频整理
  - "reseed_preview"：预览辅种；"reseed_go"：执行辅种
  - "config_show"：查看当前配置；"sites_show"：查看站点和 Cookie 状态
  - "update"：检查并热更新代码
  - "logs"：查看最近调试日志（可选 action_lines 整数行数）
  - "help"：查看帮助 / 命令列表
  - "chat"：普通咨询、问答或信息不足需要追问
  （注：如果用户既给了配置又要求执行动作，如“加上站点 cookie 并马上签到”，请同时填写配置字段和对应 intent）
- action_site：intent 为 checkin / search / download / search_download 时可选的目标站点 id/名称
- action_query：intent 为 search / search_download / sub_preview / sub_go 时的关键词（去掉「帮我搜一下」「下到qb」「补字幕」等口语，只留片名/剧名/季集/清晰度等有效词）
- action_indices：intent 为 download 时的候选编号整数数组（例如 [1] 或 [1, 3]）
- action_torrent_id：intent 为 download 时若用户直接给出了站点种子数字 ID 则填写
- action_url：intent 为 download 时若用户给出了种子下载 URL、详情页 URL 或磁力链则原样填写（不要在 reply 中复述含 passkey/token 的链接）
- action_lines：intent 为 logs 时可选的行数（整数）
- reply：给用户的一句中文
- qb_url、qb_username、qb_password：qBittorrent 地址、用户名、密码（若用户说明免登录/不用账号密码，设 qb_no_auth 为 true）
- download_path：本机/容器里的下载目录（如 /volume1/downloads）
- qb_prefix：qBittorrent 里看到的下载路径前缀（如 /downloads；若用户只给了一个下载目录且未说明不同前缀，放进 download_path 即可）
- hardlink_path：硬链接媒体库根目录（如 /volume1/media）
- mirror_root：辅种硬链接镜像目录（可选）
- watch_dir：辅种种子监控目录（可选）
- tmdb_key、llm_key、assrt_token、opensubtitles_key：TMDB API Key、DeepSeek API Key、伪射手 Assrt Token、OpenSubtitles API Key
- http_proxy、telegram_proxy：通用代理、Telegram/TMDB 代理
- user_agent：所有 PT 站点共用的浏览器 User-Agent（如用户发送了 User-Agent 或 UA，原样填入并去掉开头的 "User-Agent:" 标签）
- language：目录语言（zh 或 en）
- checkin_cron：5 段 cron 签到时间
- reseed_hours、reseed_pause_seconds、reseed_max_locals、reseed_cooldown_days：可选的辅种降频数字参数（定时辅种间隔小时、请求间隔秒数、每轮单站最多搜索部数、同片冷却天数）
- update_repository、update_branch、update_token：Git 更新仓库、分支、Token
- reseed_enabled、update_enabled、enforce_subfolder、tidy_orphans、subtitles_enabled、subtitles_skip_embedded、qb_no_auth：可选布尔开关
- sites：数组，每项支持 id、name、url、cookie、proxy、checkin（布尔）、checkin_method（GET/POST）、checkin_path、checkin_body（对象）、remove（布尔，true 表示删除站点）。（注：所有已配置站点默认统一参与辅种和搜索，无需配置 search 开关；UA 为全局通用配置，统一放顶层 user_agent，Cookie 按站点分别配置。）

示例：{"intent":"config","action_site":"","action_query":"","action_indices":[],"action_torrent_id":"","action_lines":0,"reply":"","qb_url":"","qb_username":"","qb_password":"","qb_prefix":"","download_path":"","hardlink_path":"","mirror_root":"","watch_dir":"","tmdb_key":"","llm_key":"","http_proxy":"","telegram_proxy":"","user_agent":"","language":"","checkin_cron":"","update_repository":"","update_branch":"","update_token":"","sites":[]}
当前配置如下（所有密钥仅标明是否已填写）：
"""

_LANG = {
    "zh": "zh",
    "en": "en",
    "中文": "zh",
    "英文": "en",
    "chinese": "zh",
    "english": "en",
}

_FIELDS = {
    "qb_url": ("qbittorrent", "url"),
    "qb_username": ("qbittorrent", "username"),
    "qb_password": ("qbittorrent", "password"),
    "qb_prefix": ("paths", "qb_prefix"),
    "download_path": ("paths", "local_prefix"),
    "hardlink_path": ("hardlink", "root"),
    "mirror_root": ("reseed", "mirror_root"),
    "watch_dir": ("reseed", "watch_dir"),
    "tmdb_key": ("tmdb", "api_key"),
    "llm_key": ("llm", "api_key"),
    "assrt_token": ("subtitles", "assrt_token"),
    "opensubtitles_key": ("subtitles", "opensubtitles_api_key"),
    "http_proxy": ("http", "proxy"),
    "telegram_proxy": ("telegram", "proxy"),
    "user_agent": ("http", "user_agent"),
    "language": ("library", "language"),
    "checkin_cron": ("scheduler", "checkin_cron"),
    "update_repository": ("update", "repository"),
    "update_branch": ("update", "branch"),
    "update_token": ("update", "token"),
}

_INT_FIELDS = {
    "reseed_hours": ("scheduler", "reseed_hours"),
    "reseed_max_locals": ("reseed", "max_locals_per_run"),
    "reseed_cooldown_days": ("reseed", "search_cooldown_days"),
}

_FLOAT_FIELDS = {
    "reseed_pause_seconds": ("reseed", "pause_seconds"),
}

_BOOL_FIELDS = {
    "reseed_enabled": ("reseed", "enabled"),
    "update_enabled": ("update", "enabled"),
    "enforce_subfolder": ("qbittorrent", "enforce_subfolder"),
    "tidy_orphans": ("qbittorrent", "tidy_orphans"),
    "subtitles_enabled": ("subtitles", "enabled"),
    "subtitles_skip_embedded": ("subtitles", "skip_if_embedded"),
}

_SECRET_FIELDS = {"qb_password", "tmdb_key", "llm_key", "update_token", "assrt_token", "opensubtitles_key"}
_ASCII_SECRET_FIELDS = {"tmdb_key", "llm_key", "update_token", "assrt_token", "opensubtitles_key"}
_EMPTY_PLACEHOLDERS = {
    "未设置",
    "未填写",
    "未配置",
    "无",
    "none",
    "null",
    "n/a",
}
_SECRET_PLACEHOLDERS = {
    *_EMPTY_PLACEHOLDERS,
    "已填写",
    "已设置",
    "已配置",
    "已隐藏",
    "已清空",
    "使用环境变量",
    "保持不变",
    "不变",
    "***",
    "****",
    "******",
    "redacted",
    "<redacted>",
}


class LlmClient:
    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        proxy: str = "",
        timeout: float = 90,
        transport: httpx.BaseTransport | None = None,
    ):
        self.model = model
        self._client = httpx.Client(
            base_url=base_url.rstrip("/"),
            timeout=timeout,
            proxy=proxy or None,
            trust_env=False,
            transport=transport,
            headers={"Authorization": f"Bearer {api_key}"},
        )

    def close(self) -> None:
        self._client.close()

    def complete_json(self, system: str, user: str) -> dict:
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "response_format": {"type": "json_object"},
            "max_tokens": 8192,
            "thinking": {"type": "disabled"},
            "stream": False,
        }
        started = time.monotonic()
        log.info("请求模型拆分配置 model=%s input_len=%d", self.model, len(user))
        try:
            response = self._client.post("/chat/completions", json=payload)
        except httpx.HTTPError as exc:
            log.warning("模型请求异常 model=%s err=%s", self.model, exc)
            raise LlmError(f"无法连接模型：{exc}") from exc
        elapsed = time.monotonic() - started
        log.info("模型响应 model=%s status=%d elapsed=%.2fs", self.model, response.status_code, elapsed)
        if response.status_code in {401, 403}:
            raise LlmError("模型 Key 无效")
        if response.status_code >= 400:
            raise LlmError(f"模型没有响应（HTTP {response.status_code}）")
        try:
            body = response.json()
        except json.JSONDecodeError as exc:
            raise LlmError("模型没有返回配置") from exc
        if not isinstance(body, dict):
            raise LlmError("模型没有返回配置")
        parsed = parse_model_json(_output_text(body))
        log.debug(
            "模型拆分结果字段：%s，站点数=%d",
            sorted(k for k, v in parsed.items() if v not in ("", None, [])),
            len(parsed.get("sites") or []) if isinstance(parsed.get("sites"), list) else 0,
        )
        return parsed


def configure(
    store: ConfigStore,
    text: str,
    *,
    client: LlmClient | None = None,
    transport: httpx.BaseTransport | None = None,
    dispatch: Callable[[str, dict], str | None] | None = None,
) -> str:
    """让模型理解用户输入的意图（配置拆分或触发对应操作），校验通过后执行。失败时不改文件。"""
    data, error = _ask(store, text, client=client, transport=transport)
    if error or data is None:
        return error or "没有识别出你的意图。"
    secrets = _known_secrets(store.get(), data)
    note = "机器人 Token 不能在对话里修改。" if _token_mentioned(data) else ""
    reply = redact(_text(data.get("reply")), secrets)
    try:
        changed = apply_config_patch(store, data)
    except (OSError, yaml.YAMLError, ValueError) as exc:
        return "没有写入：" + redact(str(exc), secrets)

    parts = [part for part in (reply, note) if part]
    if changed is not None:
        if changed:
            parts.append("已保存：\n" + "\n".join(redact(line, secrets) for line in changed))
        elif not parts:
            parts.append("这些配置已经是这样了。")

    intent = _text(data.get("intent")).lower()
    if dispatch is not None and intent and intent not in {"config", "chat"}:
        log.info("大模型识别到操作意图 intent=%s", intent)
        action_out = dispatch(intent, data)
        if action_out:
            parts.append(redact(action_out, secrets))

    if parts:
        return "\n".join(parts)
    return "没有识别出要改的配置或操作。你可以直接说想做什么（如签到、查状态、看日志、整理裸视频），或发送站点地址和 Cookie。"


def apply_config_patch(store: ConfigStore, patch: dict) -> list[str] | None:
    """返回变更说明。什么都没提到时返回 None，提到了但值相同返回空列表。"""
    fields = _normalize_fields(patch)
    numbers = _normalize_numbers(patch)
    bools = _normalize_bools(patch)
    qb_no_auth = _optional_bool(patch.get("qb_no_auth")) is True
    sites = _normalize_sites(patch.get("sites"))
    if not fields and not numbers and not bools and not sites and not qb_no_auth:
        return None
    before = store.get()

    def mutate(raw: dict) -> None:
        _write_fields(raw, fields)
        _write_numbers(raw, numbers)
        _write_bools(raw, bools)
        if qb_no_auth:
            block = raw.get("qbittorrent")
            if not isinstance(block, dict):
                block = {}
                raw["qbittorrent"] = block
            block["username"] = ""
            block["password"] = ""
        _write_sites(raw, sites)

    store.edit(mutate)
    after = store.get()
    if before.http.user_agent != after.http.user_agent:
        clear_site_cooldown(None)
    else:
        old_cookies = {site.id: site.cookie for site in before.sites}
        for site in after.sites:
            if old_cookies.get(site.id) != site.cookie:
                clear_site_cooldown(site.id)
    return _diff(before, after, _patch_secrets(patch))


def parse_model_json(text: str) -> dict:
    cleaned = text.strip()
    fenced = re.search(r"```(?:json)?\s*(.*)```", cleaned, re.DOTALL | re.IGNORECASE)
    if fenced:
        cleaned = fenced.group(1).strip()
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError:
        start, end = cleaned.find("{"), cleaned.rfind("}")
        if start < 0 or end <= start:
            raise LlmError("模型返回的不是 JSON")
        try:
            data = json.loads(cleaned[start : end + 1])
        except json.JSONDecodeError as exc:
            raise LlmError("模型返回的不是 JSON") from exc
    if not isinstance(data, dict):
        raise LlmError("模型返回的不是配置对象")
    return data


def redact(text: str, secrets: list[str]) -> str:
    for secret in sorted({item for item in secrets if len(item) >= 4}, key=len, reverse=True):
        text = text.replace(secret, "已填写")
    text = re.sub(r"(?i)((?:passkey|authkey|torrent_pass|downhash)=)[^&\s\"']+", r"\1***", text)
    return text


def client_for(config: AppConfig, transport: httpx.BaseTransport | None = None) -> LlmClient:
    key = config.llm.api_key or os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not key:
        raise LlmError("还没有模型 Key。在配置里填 llm.api_key，或设置环境变量 DEEPSEEK_API_KEY。")
    return LlmClient(
        base_url=config.llm.base_url,
        api_key=key,
        model=config.llm.model,
        proxy=config.llm.proxy or config.http.proxy,
        transport=transport,
    )


def _ask(
    store: ConfigStore,
    text: str,
    *,
    client: LlmClient | None,
    transport: httpx.BaseTransport | None,
) -> tuple[dict | None, str]:
    owned = client is None
    active = client
    try:
        if active is None:
            active = client_for(store.get(), transport)
        return active.complete_json(_SYSTEM + describe_config(store.get()), text), ""
    except LlmError as exc:
        return None, str(exc)
    finally:
        if owned and active is not None:
            active.close()


def _output_text(body: dict) -> str:
    choices = body.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise LlmError("模型没有返回配置")
    choice = choices[0]
    if choice.get("finish_reason") == "length":
        raise LlmError("模型输出被截断，可以分两次发送站点配置")
    message = choice.get("message")
    if not isinstance(message, dict):
        raise LlmError("模型没有返回配置")
    content = message.get("content")
    if not isinstance(content, str) or not content.strip():
        raise LlmError("模型没有返回配置")
    return content


def _normalize_fields(patch: dict) -> dict[str, str]:
    fields: dict[str, str] = {}
    for key in _FIELDS:
        value = _text(patch.get(key))
        if not value:
            continue
        if key in _SECRET_FIELDS:
            if _is_secret_placeholder(value):
                continue
        elif _is_empty_placeholder(value):
            continue
        if key in {"qb_password", "tmdb_key", "llm_key", "update_token", "qb_username", "assrt_token", "opensubtitles_key"}:
            value = value.replace("\n", "").replace("\r", "").strip()
        if key in _ASCII_SECRET_FIELDS and not value.isascii():
            raise ValueError(f"{key} 包含非 ASCII 字符，请检查是否填写正确")
        if key == "user_agent":
            value = clean_user_agent(value)
            if not value or _is_secret_placeholder(value):
                continue
            if not value.isascii():
                raise ValueError("User-Agent 不能包含中文或非 ASCII 字符")
        if key == "qb_url":
            value = _with_scheme(value, "http://")
        elif key in {"http_proxy", "telegram_proxy"}:
            value = _with_scheme(value, "http://")
        elif key == "update_repository":
            value = _repository(value)
        elif key == "language":
            value = _language(value)
        elif key == "checkin_cron":
            value = " ".join(value.split())
        fields[key] = value
    return fields


def _normalize_numbers(patch: dict) -> dict[str, int | float]:
    result: dict[str, int | float] = {}
    for key in _INT_FIELDS:
        raw = patch.get(key)
        if raw is None or raw == "":
            continue
        if isinstance(raw, bool):
            raise ValueError(f"{key} 必须是整数")
        if isinstance(raw, int):
            if raw > 0:
                result[key] = raw
            continue
        text = str(raw).strip()
        if not text or _is_empty_placeholder(text):
            continue
        try:
            num = int(text)
        except ValueError as exc:
            raise ValueError(f"{key} 必须是整数") from exc
        if num > 0:
            result[key] = num
    for key in _FLOAT_FIELDS:
        raw = patch.get(key)
        if raw is None or raw == "":
            continue
        if isinstance(raw, bool):
            raise ValueError(f"{key} 必须是数字")
        if isinstance(raw, (int, float)):
            if raw >= 0:
                result[key] = float(raw)
            continue
        text = str(raw).strip()
        if not text or _is_empty_placeholder(text):
            continue
        try:
            num = float(text)
        except ValueError as exc:
            raise ValueError(f"{key} 必须是数字") from exc
        if num >= 0:
            result[key] = num
    return result


def _normalize_bools(patch: dict) -> dict[str, bool]:
    result: dict[str, bool] = {}
    for key in _BOOL_FIELDS:
        parsed = _optional_bool(patch.get(key))
        if parsed is not None:
            result[key] = parsed
    return result


def _normalize_sites(value: object) -> list[dict]:
    if value is None or value == "" or value == []:
        return []
    if isinstance(value, dict):
        value = [value]
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError("站点需要是列表") from exc
        if isinstance(value, dict):
            value = [value]
    if not isinstance(value, list):
        raise ValueError("站点需要是列表")
    sites: list[dict] = []
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("站点需要是对象")
        url = _with_scheme(_text(item.get("url")), "https://")
        if url:
            url = normalize_site_url(url)
        site_id = _text(item.get("id"))
        if site_id and not re.fullmatch(r"[A-Za-z0-9_-]+", site_id):
            raise ValueError("站点 id 只允许字母、数字、下划线和连字符")
        if not site_id and url:
            site_id = _site_id_from_url(url)
        if site_id:
            site_id = site_id.lower()
        remove = _optional_bool(item.get("remove"))
        name = _text(item.get("name"))
        cookie = clean_cookie(item.get("cookie"))
        if _is_secret_placeholder(cookie):
            cookie = ""
        if cookie and not cookie.isascii():
            raise ValueError("站点 Cookie 包含中文或非 ASCII 字符，请重新复制浏览器请求头中的 Cookie")
        proxy = _text(item.get("proxy"))
        if _is_empty_placeholder(proxy):
            proxy = ""
        proxy = _with_scheme(proxy, "http://")
        checkin = _optional_bool(item.get("checkin"))
        search = _optional_bool(item.get("search"))
        checkin_method = _text(item.get("checkin_method")).upper()
        if checkin_method and checkin_method not in {"GET", "POST"}:
            raise ValueError("签到 method 只支持 GET 或 POST")
        checkin_path = _text(item.get("checkin_path"))
        checkin_body = _optional_dict(item.get("checkin_body"))
        has_payload = any(
            (
                url,
                name,
                cookie,
                proxy,
                checkin is not None,
                search is not None,
                checkin_method,
                checkin_path,
                checkin_body is not None,
            )
        )
        if remove is not True and not has_payload:
            continue
        if not site_id and not name:
            raise ValueError("新站点需要地址")
        sites.append(
            {
                "id": site_id,
                "name": name,
                "url": url,
                "cookie": cookie,
                "proxy": proxy,
                "checkin": checkin,
                "search": search,
                "checkin_method": checkin_method,
                "checkin_path": checkin_path,
                "checkin_body": checkin_body,
                "remove": remove is True,
            }
        )
    return sites


def _write_fields(raw: dict, fields: dict[str, str]) -> None:
    if "checkin_cron" in fields:
        _check_cron(fields["checkin_cron"], _timezone(raw))
    for key, value in fields.items():
        section, name = _FIELDS[key]
        block = raw.get(section)
        if not isinstance(block, dict):
            block = {}
            raw[section] = block
        block[name] = value


def _write_numbers(raw: dict, numbers: dict[str, int | float]) -> None:
    mapping = {**_INT_FIELDS, **_FLOAT_FIELDS}
    for key, value in numbers.items():
        section, name = mapping[key]
        block = raw.get(section)
        if not isinstance(block, dict):
            block = {}
            raw[section] = block
        block[name] = value


def _write_bools(raw: dict, bools: dict[str, bool]) -> None:
    for key, value in bools.items():
        section, name = _BOOL_FIELDS[key]
        block = raw.get(section)
        if not isinstance(block, dict):
            block = {}
            raw[section] = block
        block[name] = value


def _write_sites(raw: dict, sites: list[dict]) -> None:
    current = raw.get("sites")
    if current is None:
        current = []
    elif not isinstance(current, list):
        raise ValueError("sites 必须是列表")
    raw["sites"] = current
    for item in sites:
        found = _match_site(current, item["id"], item["name"], item["url"])
        if item["remove"]:
            if found is None:
                raise ValueError(f"没有这个站点：{item['id'] or item['name']}")
            current.remove(found)
            continue
        if found is None:
            if not item["url"] or not item["id"]:
                raise ValueError("新站点需要地址")
            checkin_block: dict[str, object] = {
                "enabled": True if item["checkin"] is None else item["checkin"],
                "method": item["checkin_method"] or "GET",
                "path": item["checkin_path"] or "/attendance.php",
            }
            if item["checkin_body"]:
                checkin_block["body"] = item["checkin_body"]
            found = {
                "id": item["id"],
                "name": item["name"] or item["id"],
                "type": "nexusphp",
                "url": item["url"],
                "cookie": item["cookie"],
                "checkin": checkin_block,
                "search": {
                    "enabled": True,
                    "path": "/torrents.php",
                    "download_path": "/download.php?id={id}",
                },
            }
            if item["proxy"]:
                found["proxy"] = item["proxy"]
            current.append(found)
            continue
        if item["url"]:
            found["url"] = item["url"]
        if item["name"]:
            found["name"] = item["name"]
        if item["cookie"]:
            found["cookie"] = merge_cookie_update(str(found.get("cookie") or ""), item["cookie"])
        if item["proxy"]:
            found["proxy"] = item["proxy"]
        if item["checkin"] is not None or item["checkin_method"] or item["checkin_path"] or item["checkin_body"] is not None:
            block = found.get("checkin")
            if not isinstance(block, dict):
                block = {}
                found["checkin"] = block
            if item["checkin"] is not None:
                block["enabled"] = item["checkin"]
            if item["checkin_method"]:
                block["method"] = item["checkin_method"]
            if item["checkin_path"]:
                block["path"] = item["checkin_path"]
            if item["checkin_body"] is not None:
                block["body"] = item["checkin_body"]
        # 所有已配置站点默认全部参与辅种和搜索，强制保持 enabled=True
        search_block = found.get("search")
        if isinstance(search_block, dict) and search_block.get("enabled") is False:
            search_block["enabled"] = True
    _prune_placeholder_example(current)


def _prune_placeholder_example(sites: list) -> None:
    has_real = any(
        isinstance(item, dict)
        and str(item.get("id", "")).lower() != "example"
        and _host_of(str(item.get("url", ""))) not in {"", "example.com", "example.org"}
        for item in sites
    )
    if not has_real:
        return
    sites[:] = [
        item
        for item in sites
        if not (
            isinstance(item, dict)
            and str(item.get("id", "")).lower() == "example"
            and _host_of(str(item.get("url", ""))) in {"example.com", "example.org"}
            and not str(item.get("cookie", "")).strip()
        )
    ]


def _diff(before: AppConfig, after: AppConfig, secrets: list[str]) -> list[str]:
    lines: list[str] = []

    def show(value: str) -> str:
        return redact(value, secrets)

    if before.qbittorrent.url != after.qbittorrent.url:
        lines.append(f"qB 地址：{show(after.qbittorrent.url)}")
    if before.qbittorrent.username != after.qbittorrent.username:
        lines.append(f"qB 用户名：{show(after.qbittorrent.username) or '未设置'}")
    if before.qbittorrent.password != after.qbittorrent.password:
        lines.append("qB 密码：已填写" if after.qbittorrent.password else "qB 密码：未填写")
    if before.qbittorrent.enforce_subfolder != after.qbittorrent.enforce_subfolder:
        lines.append("下载自动套文件夹：" + ("开" if after.qbittorrent.enforce_subfolder else "关"))
    if before.qbittorrent.tidy_orphans != after.qbittorrent.tidy_orphans:
        lines.append("历史裸视频自动整理：" + ("开" if after.qbittorrent.tidy_orphans else "关"))
    if before.paths.qb_prefix != after.paths.qb_prefix:
        lines.append(f"qB 下载路径前缀：{show(after.paths.qb_prefix) or '未设置'}")
    if before.paths.local_prefix != after.paths.local_prefix:
        lines.append(f"本机下载路径：{show(after.paths.local_prefix) or '未设置'}")
    if before.hardlink.root != after.hardlink.root:
        lines.append(f"硬链接目录：{show(after.hardlink.root) or '未设置'}")
    if before.reseed.enabled != after.reseed.enabled:
        lines.append("辅种：" + ("开" if after.reseed.enabled else "关"))
    if before.reseed.mirror_root != after.reseed.mirror_root:
        lines.append(f"辅种镜像目录：{show(after.reseed.mirror_root) or '未设置'}")
    if before.reseed.watch_dir != after.reseed.watch_dir:
        lines.append(f"辅种监听目录：{show(after.reseed.watch_dir) or '未设置'}")
    if before.tmdb.api_key != after.tmdb.api_key:
        lines.append("TMDB Key：已填写" if after.tmdb.api_key else "TMDB Key：未填写")
    if before.subtitles.enabled != after.subtitles.enabled:
        lines.append("自动中文字幕：" + ("开" if after.subtitles.enabled else "关"))
    if before.subtitles.skip_if_embedded != after.subtitles.skip_if_embedded:
        lines.append("跳过已有内封中字：" + ("开" if after.subtitles.skip_if_embedded else "关"))
    if before.subtitles.assrt_token != after.subtitles.assrt_token:
        lines.append("Assrt 字幕 Token：已填写" if after.subtitles.assrt_token else "Assrt 字幕 Token：未填写")
    if before.subtitles.opensubtitles_api_key != after.subtitles.opensubtitles_api_key:
        lines.append(
            "OpenSubtitles Key：已填写" if after.subtitles.opensubtitles_api_key else "OpenSubtitles Key：未填写"
        )
    if before.llm.api_key != after.llm.api_key:
        lines.append("模型 Key：已填写" if after.llm.api_key else "模型 Key：未填写")
    if before.http.proxy != after.http.proxy:
        lines.append(f"HTTP 代理：{show(after.http.proxy) or '未设置'}")
    if before.http.user_agent != after.http.user_agent:
        lines.append(
            f"通用 User-Agent：{summarize_user_agent(after.http.user_agent) if after.http.user_agent else '未设置（跟随浏览器指纹）'}"
        )
    if before.telegram.proxy != after.telegram.proxy:
        lines.append(f"Telegram 代理：{show(after.telegram.proxy) or '未设置'}")
    if before.library.language != after.library.language:
        lines.append("目录语言：" + ("中文" if after.library.language == "zh" else "英文"))
    if before.scheduler.checkin_cron != after.scheduler.checkin_cron:
        lines.append(f"签到时间：{after.scheduler.checkin_cron}")
    if (
        before.scheduler.reseed_hours != after.scheduler.reseed_hours
        or before.reseed.pause_seconds != after.reseed.pause_seconds
        or before.reseed.max_locals_per_run != after.reseed.max_locals_per_run
        or before.reseed.search_cooldown_days != after.reseed.search_cooldown_days
    ):
        lines.append(
            f"辅种频率：每 {after.scheduler.reseed_hours} 小时，"
            f"间隔 {after.reseed.pause_seconds:g}s，"
            f"每轮最多 {after.reseed.max_locals_per_run} 部，"
            f"{after.reseed.search_cooldown_days} 天内不重搜"
        )
    if before.update.enabled != after.update.enabled:
        lines.append("自动更新：" + ("开" if after.update.enabled else "关"))
    if before.update.repository != after.update.repository:
        lines.append(f"更新仓库：{show(after.update.repository) or '未设置'}")
    if before.update.branch != after.update.branch:
        lines.append(f"更新分支：{show(after.update.branch) or '当前分支'}")
    if before.update.token != after.update.token:
        lines.append("更新 Token：已填写" if after.update.token else "更新 Token：未填写")
    old = {site.id: site for site in before.sites}
    new = {site.id: site for site in after.sites}
    for site_id in old:
        if site_id not in new:
            lines.append(f"已移除站点 {site_id}")
    for site_id, site in new.items():
        prev = old.get(site_id)
        if prev is None:
            cookie = "Cookie 已填写" if site.cookie else "Cookie 未填写"
            checkin = "开" if site.checkin.enabled else "关"
            lines.append(f"站点 {site.id}（{site.name}）：{show(site.url)}，{cookie}，签到 {checkin}，自动辅种")
            continue
        bits: list[str] = []
        if prev.url != site.url:
            bits.append(f"地址 {show(site.url)}")
        if prev.name != site.name:
            bits.append(f"名称 {site.name}")
        if prev.cookie != site.cookie:
            bits.append("Cookie 已填写" if site.cookie else "Cookie 已清空")
        if prev.proxy != site.proxy:
            bits.append(f"代理 {show(site.proxy) or '未设置'}")
        if prev.checkin.enabled != site.checkin.enabled:
            bits.append("签到 " + ("开" if site.checkin.enabled else "关"))
        if prev.checkin.method != site.checkin.method or prev.checkin.path != site.checkin.path:
            bits.append(f"签到接口 {site.checkin.method} {site.checkin.path}")
        if prev.search.enabled != site.search.enabled:
            bits.append("搜索 " + ("开" if site.search.enabled else "关"))
        if bits:
            lines.append(f"站点 {site.id}：" + "，".join(bits))
    return lines


def _known_secrets(config: AppConfig, patch: dict) -> list[str]:
    values = [
        config.llm.api_key,
        os.environ.get("DEEPSEEK_API_KEY", ""),
        config.tmdb.api_key,
        config.subtitles.assrt_token,
        config.subtitles.opensubtitles_api_key,
        config.qbittorrent.password,
        config.update.token,
        config.telegram.token,
    ]
    values.extend(site.cookie for site in config.sites)
    values.extend(_patch_secrets(patch))
    return values


def _patch_secrets(patch: dict) -> list[str]:
    values = [_text(patch.get(key)) for key in _SECRET_FIELDS]
    sites = patch.get("sites")
    if isinstance(sites, dict):
        sites = [sites]
    if isinstance(sites, list):
        for item in sites:
            if isinstance(item, dict):
                raw_cookie = _text(item.get("cookie"))
                if raw_cookie:
                    values.append(raw_cookie)
                    cleaned = clean_cookie(raw_cookie)
                    if cleaned and cleaned != raw_cookie:
                        values.append(cleaned)
    return values


def _token_mentioned(patch: dict) -> bool:
    if _text(patch.get("telegram_token")) or _text(patch.get("bot_token")):
        return True
    telegram = patch.get("telegram")
    return isinstance(telegram, dict) and bool(_text(telegram.get("token")))


def _with_scheme(value: str, default: str) -> str:
    value = value.strip()
    if not value or re.match(r"^[a-z][a-z0-9+.-]*://", value, re.IGNORECASE):
        return value
    return default + value


def _repository(value: str) -> str:
    value = value.strip()
    if value.startswith("git@"):
        checked = value
    else:
        checked = _with_scheme(value, "https://")
    try:
        return UpdateConfig(repository=checked).repository
    except ValueError as exc:
        raise ValueError("Git 仓库地址无效") from exc


def _language(value: str) -> str:
    mapped = _LANG.get(value.strip().lower(), _LANG.get(value.strip()))
    if mapped is None:
        raise ValueError("目录语言只支持中文或英文")
    return mapped


def _check_cron(cron: str, timezone: str) -> None:
    try:
        zone = ZoneInfo(timezone or "Asia/Shanghai")
    except Exception as exc:
        raise ValueError("时区无效") from exc
    try:
        CronTrigger.from_crontab(cron, timezone=zone)
    except Exception as exc:
        raise ValueError(f"签到时间无效：{cron}") from exc


def _timezone(raw: dict) -> str:
    scheduler = raw.get("scheduler")
    if isinstance(scheduler, dict) and scheduler.get("timezone"):
        return str(scheduler["timezone"])
    return "Asia/Shanghai"


def _site_id_from_url(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    return re.sub(r"[^a-z0-9_-]+", "_", host).strip("_")


def _host_of(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def _match_site(sites: list, site_id: str, name: str = "", url: str = "") -> dict | None:
    if site_id:
        for item in sites:
            if isinstance(item, dict) and str(item.get("id", "")).lower() == site_id.lower():
                return item
    target_host = _host_of(url) if url else ""
    if target_host:
        for item in sites:
            if isinstance(item, dict) and _host_of(str(item.get("url", ""))) == target_host:
                return item
    if name and not url:
        lowered = name.lower()
        for item in sites:
            if isinstance(item, dict) and str(item.get("name", "")).strip().lower() == lowered:
                return item
    return None


def _optional_dict(value: object) -> dict[str, str] | None:
    if value is None or value == "":
        return None
    if not isinstance(value, dict):
        raise ValueError("checkin_body 必须是对象")
    return {str(k): "" if v is None else str(v) for k, v in value.items()}


def _optional_bool(value: object) -> bool | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in {0, 1}:
        return bool(value)
    text = str(value).strip().lower()
    if text in {"on", "1", "true", "yes", "开", "开启"}:
        return True
    if text in {"off", "0", "false", "no", "关", "关闭"}:
        return False
    raise ValueError("开关只能是开或关")


def _is_empty_placeholder(value: str) -> bool:
    return value.strip().lower() in _EMPTY_PLACEHOLDERS


def _is_secret_placeholder(value: str) -> bool:
    cleaned = value.strip()
    if not cleaned:
        return True
    if cleaned.lower() in _SECRET_PLACEHOLDERS:
        return True
    return set(cleaned) <= {"*", "•"}


def _text(value: object) -> str:
    if value is None:
        return ""
    return str(value).strip()
