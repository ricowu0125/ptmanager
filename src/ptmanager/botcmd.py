from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from ptmanager.search import extract_download_urls
from ptmanager.store import ConfigStore, describe_config, describe_sites


HELP = """可用命令：
/status 查看 qB、签到和辅种
/search 关键词 搜索 PT 种子（可加 @站点id 指定站点；/search go 关键词 搜索并自动选种推送给 qB）
/dl 编号或链接 下载种子推送给 qB（支持编号如 /dl 1 3、种子下载 URL / 详情页 URL / 磁力链；也可直接发送链接或上传 .torrent 文件）
/progress 查看 qB 正在下载的任务进度与速度（简写 /p）
/checkin 立即签到，可加站点 id
/link 预览硬链接
/link go 执行硬链接（自动补齐中文字幕并接着辅种）
/sub 扫描媒体库缺少中文字幕的影片（/sub go 补齐，可加片名筛选）
/tidy 预览下载目录裸视频文件整理
/tidy go 整理下载目录裸视频文件（含 qB 已有任务与历史遗留文件）
/reseed 预览辅种
/reseed go 执行辅种
/config 查看当前配置
/sites 查看站点和 Cookie 是否已填写
/site add 站点id 地址 显示名
/site cookie 站点id 从浏览器复制的整段Cookie
/site checkin 站点id on或off
/site remove 站点id
/ua 浏览器User-Agent  查看或设置所有站点共用的浏览器 UA
/update 从 Git 仓库拉取新版本并热部署（无需重启 Docker）
/logs 查看最近调试日志，可加行数如 /logs 50
/set 项 值  修改配置并立即生效
可设置：qb_url、download_path、qb_prefix、hardlink_path、tmdb_key、assrt_token、opensubtitles_key、user_agent、reseed_hours、reseed_pause、reseed_max_locals、reseed_cooldown_days
/reload 重新读取配置文件

最省事的用法：直接发一句话（如「搜一下哈利波特」「下载第 1 个」「搜一下沙丘2直接下到 qb」），或发一整段站点/路径配置（也支持 .txt/.yaml 文件），DeepSeek 会自动识别并执行。"""

_SITE_USAGE = """用法：
/site add 站点id https://站点地址 显示名
/site cookie 站点id 整段Cookie
/site checkin 站点id on
/site remove 站点id"""


@dataclass
class CommandActions:
    status: Callable[[], Any]
    checkin: Callable[[str | None], Any]
    link: Callable[[bool], Any]
    reseed: Callable[[bool], Any]
    reload: Callable[[], Any]
    update: Callable[[], Any]
    configure: Callable[[str], Any]
    tidy: Callable[[bool], Any] | None = None
    logs: Callable[[int], Any] | None = None
    search: Callable[[str], Any] | None = None
    download: Callable[[str], Any] | None = None
    progress: Callable[[], Any] | None = None
    subtitles: Callable[[str], Any] | None = None
    help_reply: Callable[[], Any] | None = None
    config_reply: Callable[[], Any] | None = None
    sites_reply: Callable[[], Any] | None = None


def parse_command(text: str) -> tuple[str, str]:
    stripped = text.strip()
    if not stripped:
        return "", ""
    head, _, rest = stripped.partition(" ")
    name = head.split("@", 1)[0].lower()
    if name.startswith("/"):
        name = name[1:]
    return name, rest.strip()


def execute(text: str, user_id: int, store: ConfigStore, actions: CommandActions) -> Any:
    config = store.get()
    if not config.telegram.allowed_user_ids:
        return f"还没有允许操作的用户。你的 Telegram ID 是 {user_id}，把它写进 telegram.allowed_user_ids 或环境变量 TELEGRAM_ALLOWED_USER_IDS。"
    if user_id not in config.telegram.allowed_user_ids:
        return ""
    stripped = text.strip()
    if not stripped.startswith("/"):
        if not stripped:
            return actions.help_reply() if actions.help_reply else HELP
        if actions.download is not None and extract_download_urls(stripped, strict_torrent_only=True):
            return actions.download(stripped)
        try:
            return actions.configure(stripped)
        except Exception:
            return "没有写入：配置解析失败"
    command, arg = parse_command(text)
    if command in {"", "start", "help"}:
        return actions.help_reply() if actions.help_reply else HELP
    if command == "status":
        return actions.status()
    if command == "config":
        return actions.config_reply() if actions.config_reply else describe_config(store.get())
    if command == "sites":
        return actions.sites_reply() if actions.sites_reply else describe_sites(store.get())
    if command == "site":
        return _site_command(store, arg)
    if command == "ua":
        return _ua_command(store, arg)
    if command == "reload":
        return actions.reload()
    if command == "update":
        return actions.update()
    if command == "logs":
        if actions.logs is None:
            return "当前未启用日志查看"
        count = 40
        if arg.isdigit():
            count = max(1, min(int(arg), 120))
        return actions.logs(count)
    if command in {"search", "s"}:
        if actions.search is None:
            return "当前未启用搜索功能"
        return actions.search(arg)
    if command in {"dl", "download"}:
        if actions.download is None:
            return "当前未启用下载功能"
        return actions.download(arg)
    if command in {"progress", "p", "downloading"}:
        if actions.progress is None:
            return "当前未启用下载进度查询"
        return actions.progress()
    if command == "checkin":
        return actions.checkin(arg or None)
    if command in {"sub", "subs", "subtitle", "subtitles"}:
        if actions.subtitles is None:
            return "当前未启用字幕功能"
        return actions.subtitles(arg)
    if command == "link":
        return actions.link(arg.lower() == "go")
    if command == "tidy":
        if actions.tidy is None:
            return "当前未启用整理命令"
        return actions.tidy(arg.lower() == "go")
    if command == "reseed":
        return actions.reseed(arg.lower() == "go")
    if command == "set":
        key, _, value = arg.partition(" ")
        if not key or not value:
            return (
                "用法：/set 项 值\n"
                "项可以是 qb_url、download_path、qb_prefix、hardlink_path、tmdb_key、"
                "assrt_token、opensubtitles_key、user_agent、reseed_hours、reseed_pause、"
                "reseed_max_locals、reseed_cooldown_days"
            )
        try:
            store.set_value(key, value)
        except (OSError, ValueError) as exc:
            return f"没有写入：{exc}"
        shown = "已填写" if key in {"tmdb_key", "assrt_token", "opensubtitles_key"} else value
        return f"已更新 {key}：{shown}"
    return "没有这个命令。发送 /help 查看。"


def _site_command(store: ConfigStore, arg: str) -> str:
    parts = arg.split()
    if not parts:
        return _SITE_USAGE
    action = parts[0].lower()
    try:
        if action == "add":
            if len(parts) < 3:
                return _SITE_USAGE
            site_id, url = parts[1], parts[2]
            name = " ".join(parts[3:])
            store.upsert_site(site_id, url, name)
            return f"已保存站点 {site_id}"
        if action == "cookie":
            pieces = arg.split(None, 2)
            if len(pieces) < 3:
                return _SITE_USAGE
            store.set_site_cookie(pieces[1], pieces[2])
            return f"已更新 {pieces[1]} 的 Cookie"
        if action == "search":
            return "所有已配置站点默认全部参与辅种与搜索，无需单独开关"
        if action == "checkin":
            if len(parts) != 3:
                return _SITE_USAGE
            flag = _enabled(parts[2])
            store.set_site_enabled(parts[1], action, flag)
            state = "开" if flag else "关"
            return f"{parts[1]} 的签到已{state}"
        if action == "remove":
            if len(parts) != 2:
                return _SITE_USAGE
            store.remove_site(parts[1])
            return f"已移除站点 {parts[1]}"
    except (OSError, ValueError) as exc:
        secret = arg.split(None, 2)[2] if action == "cookie" and len(arg.split(None, 2)) == 3 else ""
        message = str(exc)
        if secret:
            message = message.replace(secret, "已填写")
        return f"没有写入：{message}"
    return _SITE_USAGE


def _ua_command(store: ConfigStore, arg: str) -> str:
    if not arg.strip():
        current = store.get().http.user_agent
        if current:
            return f"当前通用 User-Agent（所有站点共用）：\n{current}\n\n更新用法：/ua 浏览器User-Agent（发 /ua clear 恢复默认指纹）"
        return "当前未配置通用 User-Agent（默认跟随浏览器指纹）。\n设置用法：/ua 从浏览器复制的完整User-Agent"
    try:
        store.set_value("user_agent", arg)
    except (OSError, ValueError) as exc:
        return f"没有写入：{exc}"
    updated = store.get().http.user_agent
    if not updated:
        return "已清空通用 User-Agent，恢复默认浏览器指纹"
    return f"已更新通用 User-Agent（所有站点生效）：\n{updated}"


def _enabled(value: str) -> bool:
    text = value.strip().lower()
    if text in {"on", "1", "true", "开", "yes"}:
        return True
    if text in {"off", "0", "false", "关", "no"}:
        return False
    raise ValueError("开关只能是 on 或 off")
