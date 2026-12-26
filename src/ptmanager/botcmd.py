from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from ptmanager.store import ConfigStore, describe_config, describe_sites


HELP = """可用命令：
/status 查看 qB、签到和辅种
/checkin 立即签到，可加站点 id
/link 预览硬链接
/link go 执行硬链接，并接着辅种
/tidy 预览下载目录裸视频文件整理
/tidy go 整理下载目录裸视频文件（含 qB 已有任务与历史遗留文件）
/reseed 预览辅种
/reseed go 执行辅种
/config 查看当前配置
/sites 查看站点和 Cookie 是否已填写
/site add 站点id 地址 显示名
/site cookie 站点id 从浏览器复制的整段Cookie
/site checkin 站点id on或off
/site search 站点id on或off
/site remove 站点id
/update 从 Git 仓库拉取新版本并热部署（无需重启 Docker）
/logs 查看最近调试日志，可加行数如 /logs 50
/set 项 值  修改配置并立即生效
可设置：qb_url、download_path、qb_prefix、hardlink_path、tmdb_key
/reload 重新读取配置文件

最省事的用法：直接发一句话或一整段配置（也可直接发 .txt/.yaml 文件），包括 qB 地址/账密、下载位置、硬链接位置、各站点网址和 Cookie，DeepSeek 会自动拆分并校验保存。"""

_SITE_USAGE = """用法：
/site add 站点id https://站点地址 显示名
/site cookie 站点id 整段Cookie
/site checkin 站点id on
/site search 站点id off
/site remove 站点id"""


@dataclass
class CommandActions:
    status: Callable[[], str]
    checkin: Callable[[str | None], str]
    link: Callable[[bool], str]
    reseed: Callable[[bool], str]
    reload: Callable[[], str]
    update: Callable[[], str]
    configure: Callable[[str], str]
    tidy: Callable[[bool], str] | None = None
    logs: Callable[[int], str] | None = None


def parse_command(text: str) -> tuple[str, str]:
    stripped = text.strip()
    if not stripped:
        return "", ""
    head, _, rest = stripped.partition(" ")
    name = head.split("@", 1)[0].lower()
    if name.startswith("/"):
        name = name[1:]
    return name, rest.strip()


def execute(text: str, user_id: int, store: ConfigStore, actions: CommandActions) -> str:
    config = store.get()
    if not config.telegram.allowed_user_ids:
        return f"还没有允许操作的用户。你的 Telegram ID 是 {user_id}，把它写进 telegram.allowed_user_ids 或环境变量 TELEGRAM_ALLOWED_USER_IDS。"
    if user_id not in config.telegram.allowed_user_ids:
        return ""
    stripped = text.strip()
    if not stripped.startswith("/"):
        if not stripped:
            return HELP
        try:
            return actions.configure(stripped)
        except Exception:
            return "没有写入：配置解析失败"
    command, arg = parse_command(text)
    if command in {"", "start", "help"}:
        return HELP
    if command == "status":
        return actions.status()
    if command == "config":
        return describe_config(store.get())
    if command == "sites":
        return describe_sites(store.get())
    if command == "site":
        return _site_command(store, arg)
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
    if command == "checkin":
        return actions.checkin(arg or None)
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
            return "用法：/set 项 值\n项可以是 qb_url、download_path、qb_prefix、hardlink_path、tmdb_key"
        try:
            store.set_value(key, value)
        except (OSError, ValueError) as exc:
            return f"没有写入：{exc}"
        shown = "已填写" if key == "tmdb_key" else value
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
        if action in {"checkin", "search"}:
            if len(parts) != 3:
                return _SITE_USAGE
            store.set_site_enabled(parts[1], action, _enabled(parts[2]))
            state = "开" if _enabled(parts[2]) else "关"
            label = "签到" if action == "checkin" else "搜索"
            return f"{parts[1]} 的{label}已{state}"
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


def _enabled(value: str) -> bool:
    text = value.strip().lower()
    if text in {"on", "1", "true", "开", "yes"}:
        return True
    if text in {"off", "0", "false", "关", "no"}:
        return False
    raise ValueError("开关只能是 on 或 off")
