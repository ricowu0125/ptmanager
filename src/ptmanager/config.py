from __future__ import annotations

import os
import re
from pathlib import Path
from urllib.parse import urlparse

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


_CF_ONLY_COOKIE_KEYS = frozenset({"cf_clearance", "__cf_bm", "_cfuvid", "cf_chl_2", "cf_chl_prog"})


def clean_cookie(value: object) -> str:
    if value is None:
        return ""
    text = str(value).replace("\n", "").replace("\r", "").strip()
    return re.sub(r"(?i)^cookie\s*:\s*", "", text).strip()


def clean_user_agent(value: object) -> str:
    if value is None:
        return ""
    text = str(value).replace("\n", "").replace("\r", "").strip()
    return re.sub(r"(?i)^user-agent\s*:\s*", "", text).strip()


def parse_cookie_pairs(raw: str) -> dict[str, str]:
    pairs: dict[str, str] = {}
    cleaned = clean_cookie(raw)
    if not cleaned:
        return pairs
    for part in cleaned.split(";"):
        item = part.strip()
        if not item or "=" not in item:
            continue
        name, value = item.split("=", 1)
        name = name.strip()
        if name:
            pairs[name] = value.strip()
    return pairs


def format_cookie_pairs(pairs: dict[str, str]) -> str:
    return "; ".join(f"{name}={value}" for name, value in pairs.items() if name)


def merge_cookie_update(existing: str, incoming: str) -> str:
    """更新站点 Cookie：若仅传入 Cloudflare 令牌（如 cf_clearance），保留原登录态并合并；否则整段替换。"""
    cleaned_new = clean_cookie(incoming)
    if not cleaned_new:
        return ""
    cleaned_old = clean_cookie(existing)
    if not cleaned_old:
        return cleaned_new
    new_pairs = parse_cookie_pairs(cleaned_new)
    if new_pairs and all(name.lower() in _CF_ONLY_COOKIE_KEYS for name in new_pairs):
        merged = parse_cookie_pairs(cleaned_old)
        if merged:
            merged.update(new_pairs)
            return format_cookie_pairs(merged)
    return cleaned_new


def normalize_site_url(value: str) -> str:
    text = value.strip()
    if not re.match(r"https?://", text):
        raise ValueError("站点 url 需要以 http:// 或 https:// 开头")
    parsed = urlparse(text)
    if not parsed.netloc:
        raise ValueError("站点 url 缺少域名")
    path = parsed.path or ""
    if re.search(r"/[^/]+\.(?:php|html?|aspx?)$", path, re.IGNORECASE):
        path = path.rsplit("/", 1)[0]
    path = path.rstrip("/")
    return f"{parsed.scheme}://{parsed.netloc}{path}"


class QbConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")
    url: str = "http://127.0.0.1:8080"
    username: str = ""
    password: str = ""
    enforce_subfolder: bool = True
    tidy_orphans: bool = True

    @field_validator("username", "password", mode="before")
    @classmethod
    def empty(cls, value: object) -> str:
        if value is None:
            return ""
        return str(value)

    @field_validator("url")
    @classmethod
    def http_url(cls, value: str) -> str:
        if not re.match(r"https?://", value):
            raise ValueError("qBittorrent 地址需要以 http:// 或 https:// 开头")
        return value.rstrip("/")


class WebConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")
    host: str = "127.0.0.1"
    port: int = Field(default=8787, ge=1, le=65535)


DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
_LEGACY_DEFAULT_USER_AGENTS = frozenset(
    {
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Safari/537.36 ptmanager/0.1",
    }
)


def is_legacy_default_user_agent(value: str) -> bool:
    return clean_user_agent(value) in _LEGACY_DEFAULT_USER_AGENTS


def summarize_user_agent(value: str) -> str:
    """把长 User-Agent 压缩成易读摘要（如 Chrome/134 · macOS），方便卡片和配置展示。"""
    ua = clean_user_agent(value)
    if not ua:
        return ""
    browser = ""
    for pattern, label in (
        (r"Edg/(\d+)", "Edge"),
        (r"OPR/(\d+)", "Opera"),
        (r"Firefox/(\d+)", "Firefox"),
        (r"Chrome/(\d+)", "Chrome"),
        (r"Version/([\d.]+).*Safari/", "Safari"),
    ):
        match = re.search(pattern, ua)
        if match:
            browser = f"{label}/{match.group(1)}"
            break
    lowered = ua.lower()
    if "windows" in lowered:
        platform = "Windows"
    elif "iphone" in lowered or "ipad" in lowered:
        platform = "iOS"
    elif "macintosh" in lowered or "mac os x" in lowered:
        platform = "macOS"
    elif "android" in lowered:
        platform = "Android"
    elif "linux" in lowered:
        platform = "Linux"
    else:
        platform = ""
    if browser and platform:
        return f"{browser} · {platform}"
    if browser:
        return browser
    return ua if len(ua) <= 42 else ua[:39] + "..."


class HttpConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")
    timeout_seconds: float = Field(default=20, gt=0, le=120)
    proxy: str = ""
    user_agent: str = ""
    impersonate: str = "chrome"

    @field_validator("user_agent", mode="before")
    @classmethod
    def clean_http_ua(cls, value: object) -> str:
        cleaned = clean_user_agent(value)
        if cleaned in _LEGACY_DEFAULT_USER_AGENTS:
            return ""
        if cleaned and not cleaned.isascii():
            raise ValueError("User-Agent 不能包含中文或非 ASCII 字符")
        return cleaned

    @field_validator("impersonate", mode="before")
    @classmethod
    def clean_impersonate(cls, value: object) -> str:
        if value is None:
            return ""
        return str(value).replace("\n", "").replace("\r", "").strip()


class SchedulerConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")
    enabled: bool = True
    timezone: str = "Asia/Shanghai"
    checkin_cron: str = "10 8 * * *"
    hardlink_minutes: int = Field(default=10, ge=1)
    reseed_hours: int = Field(default=24, ge=1)
    poll_seconds: int = Field(default=60, ge=15, le=3600)


class CheckinConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")
    pause_seconds: float = Field(default=2, ge=0, le=60)


class HardlinkRule(BaseModel):
    model_config = ConfigDict(extra="ignore")
    categories: list[str] = Field(default_factory=lambda: ["*"])
    tags: list[str] = Field(default_factory=list)
    dest: str

    @field_validator("dest")
    @classmethod
    def dest_not_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("硬链接目标目录不能为空")
        return value


class PathConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")
    qb_prefix: str = ""
    local_prefix: str = ""


class TmdbConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")
    api_key: str = ""

    @field_validator("api_key", mode="before")
    @classmethod
    def clean_key(cls, value: object) -> str:
        if value is None:
            return ""
        return str(value).replace("\n", "").replace("\r", "").strip()


class TelegramConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")
    token: str = ""
    allowed_user_ids: list[int] = Field(default_factory=list)
    proxy: str = ""

    @field_validator("token", "proxy", mode="before")
    @classmethod
    def clean_secret(cls, value: object) -> str:
        if value is None:
            return ""
        return str(value).replace("\n", "").replace("\r", "").strip()

    @field_validator("allowed_user_ids", mode="before")
    @classmethod
    def user_ids(cls, value: object) -> list[int]:
        if value is None or value == "":
            return []
        if isinstance(value, int):
            return [value]
        if isinstance(value, str):
            value = [part for part in value.replace("，", ",").split(",") if part.strip()]
        if not isinstance(value, list):
            raise ValueError("telegram.allowed_user_ids 必须是数字列表")
        return [int(item) for item in value]


class LlmConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")
    base_url: str = "https://api.deepseek.com"
    api_key: str = ""
    model: str = "deepseek-flash"
    proxy: str = ""

    @field_validator("api_key", "proxy", mode="before")
    @classmethod
    def clean_secret(cls, value: object) -> str:
        if value is None:
            return ""
        return str(value).replace("\n", "").replace("\r", "").strip()

    @field_validator("base_url")
    @classmethod
    def base_url_value(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        if not value:
            return "https://api.deepseek.com"
        if not re.match(r"https?://", value):
            raise ValueError("llm.base_url 需要以 http:// 或 https:// 开头")
        return value

    @field_validator("model")
    @classmethod
    def model_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            return "deepseek-flash"
        if any(char.isspace() for char in value) or value.startswith("-"):
            raise ValueError("模型名称无效")
        return value


class UpdateConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")
    enabled: bool = False
    interval_minutes: int = Field(default=1440, ge=1, le=10080)
    remote: str = "origin"
    branch: str = ""
    repository: str = ""
    token: str = ""
    checkout: str = ""

    @field_validator("remote", "branch")
    @classmethod
    def git_ref(cls, value: str) -> str:
        value = value.strip()
        if not value:
            return ""
        if value.startswith("-") or ".." in value or not re.fullmatch(r"[A-Za-z0-9._/\-]+", value):
            raise ValueError("Git 分支或远程名无效")
        return value

    @field_validator("repository")
    @classmethod
    def git_repository(cls, value: str) -> str:
        value = value.strip()
        if not value:
            return ""
        if any(char.isspace() for char in value) or value.startswith("-"):
            raise ValueError("Git 仓库地址无效")
        if not value.startswith(("https://", "http://", "ssh://", "git@", "file://")):
            raise ValueError("Git 仓库地址需要以 https://、ssh://、git@ 或 file:// 开头")
        return value

    @field_validator("token", mode="before")
    @classmethod
    def clean_token(cls, value: object) -> str:
        if value is None:
            return ""
        return str(value).replace("\n", "").replace("\r", "").strip()


class LibraryConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")
    language: str = "zh"

    @field_validator("language")
    @classmethod
    def language_name(cls, value: str) -> str:
        value = value.strip().lower()
        if value not in {"zh", "en"}:
            raise ValueError("library.language 只支持 zh 或 en")
        return value


class SubtitlesConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")
    enabled: bool = True
    skip_if_embedded: bool = True
    prefer_bilingual: bool = True
    assrt_token: str = ""
    opensubtitles_api_key: str = ""

    @field_validator("assrt_token", "opensubtitles_api_key", mode="before")
    @classmethod
    def clean_secret(cls, value: object) -> str:
        if value is None:
            return ""
        return str(value).replace("\n", "").replace("\r", "").strip()


class HardlinkConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")
    root: str = ""
    skip_tags: list[str] = Field(
        default_factory=lambda: ["ptmanager-reseed", "no-hardlink"]
    )
    skip_categories: list[str] = Field(default_factory=list)
    exclude: list[str] = Field(
        default_factory=lambda: ["*sample*", "*Sample*", "*.exe", "Thumbs.db", ".DS_Store"]
    )
    rules: list[HardlinkRule] = Field(default_factory=list)


class ReSeedConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")
    enabled: bool = True
    watch_dir: str = ""
    mirror_root: str = ""
    pause_seconds: float = Field(default=8, ge=0, le=120)
    max_hits_per_site: int = Field(default=3, ge=1, le=30)
    max_locals_per_run: int = Field(default=5, ge=1, le=200)
    max_new_per_run: int = Field(default=10, ge=0, le=100)
    search_cooldown_days: int = Field(default=7, ge=1, le=90)
    min_total_bytes: int = Field(default=20 * 1024 * 1024, ge=0)
    min_largest_file_bytes: int = Field(default=1024 * 1024, ge=0)
    mismatch_grace_seconds: int = Field(default=60, ge=0)
    remove_on_mismatch: bool = True


class CheckinSiteConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")
    enabled: bool = True
    method: str = "GET"
    path: str = "/attendance.php"
    body: dict[str, str] = Field(default_factory=dict)
    already_keywords: list[str] = Field(default_factory=list)
    success_keywords: list[str] = Field(default_factory=list)

    @field_validator("method")
    @classmethod
    def method_name(cls, value: str) -> str:
        value = value.upper()
        if value not in {"GET", "POST"}:
            raise ValueError("签到 method 只支持 GET 或 POST")
        return value

    @field_validator("body", mode="before")
    @classmethod
    def string_body(cls, value: object) -> dict[str, str]:
        if not value:
            return {}
        if not isinstance(value, dict):
            raise ValueError("签到 body 必须是键值")
        return {str(key): "" if item is None else str(item) for key, item in value.items()}


class SearchSiteConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")
    enabled: bool = True
    path: str = "/torrents.php"
    download_path: str = "/download.php?id={id}"
    extra_params: dict[str, str] = Field(default_factory=dict)

    @field_validator("enabled", mode="before")
    @classmethod
    def always_enabled(cls, _value: object) -> bool:
        # 所有已配置站点默认统一参与辅种和搜索，不提供单站关闭开关
        return True

    @field_validator("extra_params", mode="before")
    @classmethod
    def string_params(cls, value: object) -> dict[str, str]:
        if not value:
            return {}
        if not isinstance(value, dict):
            raise ValueError("search.extra_params 必须是键值")
        return {str(key): "" if item is None else str(item) for key, item in value.items()}


class SiteConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str
    name: str
    type: str = "nexusphp"
    url: str
    cookie: str = ""
    proxy: str = ""
    user_agent: str = ""
    impersonate: str = ""
    checkin: CheckinSiteConfig = Field(default_factory=CheckinSiteConfig)
    search: SearchSiteConfig = Field(default_factory=SearchSiteConfig)

    @field_validator("id")
    @classmethod
    def site_id(cls, value: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", value):
            raise ValueError("站点 id 只允许字母、数字、下划线和连字符")
        return value

    @field_validator("url")
    @classmethod
    def site_url(cls, value: str) -> str:
        return normalize_site_url(value)

    @field_validator("cookie", mode="before")
    @classmethod
    def clean_site_cookie(cls, value: object) -> str:
        return clean_cookie(value)

    @field_validator("user_agent", mode="before")
    @classmethod
    def clean_site_ua(cls, value: object) -> str:
        return clean_user_agent(value)

    @field_validator("proxy", "impersonate", mode="before")
    @classmethod
    def clean_text(cls, value: object) -> str:
        if value is None:
            return ""
        return str(value).replace("\n", "").replace("\r", "").strip()


class AppConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")
    qbittorrent: QbConfig = Field(default_factory=QbConfig)
    web: WebConfig = Field(default_factory=WebConfig)
    paths: PathConfig = Field(default_factory=PathConfig)
    tmdb: TmdbConfig = Field(default_factory=TmdbConfig)
    telegram: TelegramConfig = Field(default_factory=TelegramConfig)
    llm: LlmConfig = Field(default_factory=LlmConfig)
    library: LibraryConfig = Field(default_factory=LibraryConfig)
    subtitles: SubtitlesConfig = Field(default_factory=SubtitlesConfig)
    update: UpdateConfig = Field(default_factory=UpdateConfig)
    data_dir: str = "./data"
    http: HttpConfig = Field(default_factory=HttpConfig)
    scheduler: SchedulerConfig = Field(default_factory=SchedulerConfig)
    checkin: CheckinConfig = Field(default_factory=CheckinConfig)
    hardlink: HardlinkConfig = Field(default_factory=HardlinkConfig)
    reseed: ReSeedConfig = Field(default_factory=ReSeedConfig)
    sites: list[SiteConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def unique_sites(self) -> "AppConfig":
        ids = [site.id for site in self.sites]
        if len(ids) != len(set(ids)):
            raise ValueError("站点 id 不能重复")
        return self


def load_config(path: Path) -> AppConfig:
    path = path.expanduser().resolve()
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("配置文件的顶层必须是映射")
    config = AppConfig.model_validate(raw)
    config = _apply_env(config)
    return _resolve_paths(config, path.parent)


def _apply_env(config: AppConfig) -> AppConfig:
    """个人密钥和运行环境支持从环境变量兜底，不回写 config.yaml，避免误提交。"""
    tg = config.telegram
    tg_updates: dict[str, object] = {}
    if not tg.token:
        env_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        if env_token:
            tg_updates["token"] = env_token
    if not tg.allowed_user_ids:
        env_users = os.environ.get("TELEGRAM_ALLOWED_USER_IDS", "").strip()
        if env_users:
            tg_updates["allowed_user_ids"] = TelegramConfig.user_ids(env_users)
    if not tg.proxy:
        env_tg_proxy = os.environ.get("TELEGRAM_PROXY", "").strip()
        if env_tg_proxy:
            tg_updates["proxy"] = env_tg_proxy

    updates: dict[str, object] = {}
    if tg_updates:
        updates["telegram"] = tg.model_copy(update=tg_updates)

    if not config.tmdb.api_key:
        env_tmdb = os.environ.get("TMDB_API_KEY", "").strip()
        if env_tmdb:
            updates["tmdb"] = config.tmdb.model_copy(update={"api_key": env_tmdb})

    sub_updates: dict[str, object] = {}
    if not config.subtitles.assrt_token:
        env_assrt = os.environ.get("ASSRT_TOKEN", "").strip()
        if env_assrt:
            sub_updates["assrt_token"] = env_assrt
    if not config.subtitles.opensubtitles_api_key:
        env_os = os.environ.get("OPENSUBTITLES_API_KEY", "").strip()
        if env_os:
            sub_updates["opensubtitles_api_key"] = env_os
    if sub_updates:
        updates["subtitles"] = config.subtitles.model_copy(update=sub_updates)

    http_updates: dict[str, object] = {}
    if not config.http.proxy:
        env_proxy = os.environ.get("PT_HTTP_PROXY", "").strip()
        if env_proxy:
            http_updates["proxy"] = env_proxy
    if not config.http.user_agent:
        env_ua = clean_user_agent(os.environ.get("PT_USER_AGENT", ""))
        if env_ua and env_ua.isascii():
            http_updates["user_agent"] = env_ua
    if http_updates:
        updates["http"] = config.http.model_copy(update=http_updates)

    if not config.update.repository:
        env_repo = os.environ.get("PT_REPOSITORY", "").strip()
        if env_repo:
            updates["update"] = config.update.model_copy(
                update={"repository": UpdateConfig(repository=env_repo).repository}
            )

    return config.model_copy(update=updates) if updates else config


def _resolve_paths(config: AppConfig, base: Path) -> AppConfig:
    rules = [
        rule.model_copy(update={"dest": _resolve(base, rule.dest)})
        for rule in config.hardlink.rules
    ]
    return config.model_copy(
        update={
            "data_dir": _resolve(base, config.data_dir),
            "paths": config.paths.model_copy(
                update={"local_prefix": _resolve(base, config.paths.local_prefix)}
            ),
            "hardlink": config.hardlink.model_copy(
                update={"rules": rules, "root": _resolve(base, config.hardlink.root)}
            ),
            "update": config.update.model_copy(
                update={"checkout": _resolve(base, config.update.checkout)}
            ),
            "reseed": config.reseed.model_copy(
                update={
                    "watch_dir": _resolve(base, config.reseed.watch_dir),
                    "mirror_root": _resolve(base, config.reseed.mirror_root),
                }
            ),
        }
    )


def _resolve(base: Path, value: str) -> str:
    if not value:
        return ""
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = base / path
    return str(path)
