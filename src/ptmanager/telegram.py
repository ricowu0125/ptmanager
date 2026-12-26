from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path

import httpx

from ptmanager.config import AppConfig

log = logging.getLogger("ptmanager.telegram")

_MAX_MESSAGE_LEN = 3800
_MAX_DOC_BYTES = 64 * 1024
_TEXT_DOC_SUFFIXES = {".txt", ".yaml", ".yml", ".json", ".conf", ".ini", ".cfg", ".md"}

BOT_COMMANDS = [
    {"command": "status", "description": "查看 qB、签到和辅种状态"},
    {"command": "search", "description": "搜索 PT 种子（/search 关键词，/search go 自动下）"},
    {"command": "dl", "description": "下载搜索结果并推送给 qB（如 /dl 1）"},
    {"command": "checkin", "description": "立即签到（可加站点 id）"},
    {"command": "link", "description": "预览硬链接，/link go 执行并辅种"},
    {"command": "tidy", "description": "预览/整理下载目录裸视频文件（/tidy go）"},
    {"command": "reseed", "description": "预览辅种，/reseed go 执行"},
    {"command": "config", "description": "查看当前配置（密钥脱敏）"},
    {"command": "sites", "description": "查看站点和 Cookie 状态"},
    {"command": "update", "description": "拉取 Git 新版本并热部署（无需重启 Docker）"},
    {"command": "logs", "description": "查看最近运行和调试日志（可加行数）"},
    {"command": "reload", "description": "重新读取配置文件"},
    {"command": "help", "description": "查看帮助（也可直接发整段配置让 DeepSeek 拆分）"},
]


class TelegramBot:
    def __init__(
        self,
        get_config: Callable[[], AppConfig],
        transport: httpx.BaseTransport | None = None,
        offset_path: Path | None = None,
    ):
        self.get_config = get_config
        self._transport = transport
        self._offset_path = offset_path
        self._offset = _load_offset(offset_path)

    def register_commands(self) -> bool:
        config = self.get_config()
        if not config.telegram.token:
            return False
        try:
            self._call(config, "setMyCommands", {"commands": BOT_COMMANDS}, timeout=15)
            log.info("Telegram 菜单命令注册成功（共 %d 条）", len(BOT_COMMANDS))
            return True
        except httpx.HTTPError as exc:
            log.warning("Telegram 注册菜单命令失败：%s", exc)
            return False

    def poll_once(self, on_text: Callable[[int, str], str], *, timeout: int = 25) -> None:
        config = self.get_config()
        token = config.telegram.token
        if not token:
            return
        try:
            data = self._call(
                config,
                "getUpdates",
                {"offset": self._offset, "timeout": timeout},
                timeout=timeout + 10,
            )
        except httpx.HTTPError as exc:
            log.warning("Telegram 拉取消息失败：%s", exc)
            return
        updates = data.get("result") if isinstance(data, dict) else None
        if not isinstance(updates, list):
            return
        for update in updates:
            if not isinstance(update, dict):
                continue
            update_id = int(update.get("update_id") or 0)
            if update_id >= self._offset:
                self._offset = update_id + 1
                _save_offset(self._offset_path, self._offset)
            message = update.get("message") or update.get("edited_message") or {}
            if not isinstance(message, dict):
                continue
            user = message.get("from") or {}
            chat = message.get("chat") or {}
            if "id" not in user or "id" not in chat:
                continue
            user_id = int(user["id"])
            chat_id = int(chat["id"])
            text = self._extract_text(config, message, user_id)
            if not text:
                continue
            is_cmd = text.lstrip().startswith("/")
            cmd_tag = text.strip().split()[0][:32] if is_cmd else f"text(len={len(text)})"
            allowed = user_id in config.telegram.allowed_user_ids
            log.info(
                "收到 Telegram 消息 update_id=%d user_id=%d allowed=%s kind=%s",
                update_id,
                user_id,
                allowed,
                cmd_tag,
            )
            slow_cmd = is_cmd and cmd_tag.split("@", 1)[0].lower() in {
                "/update",
                "/checkin",
                "/link",
                "/tidy",
                "/reseed",
                "/search",
                "/s",
                "/dl",
                "/download",
            }
            if allowed and (not is_cmd or slow_cmd):
                self._send_typing(config, chat_id)
            reply = on_text(user_id, text)
            if reply:
                ok = self.send(reply, chat_id=chat_id)
                log.debug("已回复 user_id=%d len=%d ok=%s", user_id, len(reply), ok)

    def send(self, text: str, chat_id: int | None = None) -> bool:
        config = self.get_config()
        if not config.telegram.token or not text.strip():
            return False
        targets = [chat_id] if chat_id is not None else list(config.telegram.allowed_user_ids)
        chunks = split_chunks(text, _MAX_MESSAGE_LEN)
        ok = True
        for target in targets:
            for chunk in chunks:
                try:
                    self._call(
                        config,
                        "sendMessage",
                        {"chat_id": target, "text": chunk},
                        timeout=20,
                    )
                except httpx.HTTPError as exc:
                    ok = False
                    log.warning("Telegram 发送失败：%s", exc)
        return ok

    def _extract_text(self, config: AppConfig, message: dict, user_id: int) -> str:
        text = str(message.get("text") or message.get("caption") or "").strip()
        document = message.get("document")
        if (
            isinstance(document, dict)
            and user_id in config.telegram.allowed_user_ids
            and _is_text_document(document)
        ):
            doc_text = self._download_text_document(config, document)
            if doc_text:
                return f"{text}\n{doc_text}".strip() if text else doc_text
        return text

    def _download_text_document(self, config: AppConfig, document: dict) -> str:
        file_id = str(document.get("file_id") or "")
        if not file_id:
            return ""
        try:
            meta = self._call(config, "getFile", {"file_id": file_id}, timeout=15)
            file_path = str((meta.get("result") or {}).get("file_path") or "")
            if not file_path:
                return ""
            proxy = config.telegram.proxy or config.http.proxy or None
            url = f"https://api.telegram.org/file/bot{config.telegram.token}/{file_path.lstrip('/')}"
            with httpx.Client(timeout=20, proxy=proxy, trust_env=False, transport=self._transport) as client:
                response = client.get(url)
            response.raise_for_status()
            if len(response.content) > _MAX_DOC_BYTES:
                return ""
            return response.content.decode("utf-8", errors="replace").strip()
        except httpx.HTTPError as exc:
            log.warning("Telegram 下载配置文档失败：%s", exc)
            return ""

    def _send_typing(self, config: AppConfig, chat_id: int) -> None:
        try:
            self._call(config, "sendChatAction", {"chat_id": chat_id, "action": "typing"}, timeout=10)
        except httpx.HTTPError:
            return

    def _call(self, config: AppConfig, method: str, payload: dict, *, timeout: float) -> dict:
        proxy = config.telegram.proxy or config.http.proxy or None
        url = f"https://api.telegram.org/bot{config.telegram.token}/{method}"
        with httpx.Client(timeout=timeout, proxy=proxy, trust_env=False, transport=self._transport) as client:
            response = client.post(url, json=payload)
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict) or not data.get("ok"):
            raise httpx.HTTPError(f"Telegram {method} 返回异常")
        return data


def split_chunks(text: str, limit: int = _MAX_MESSAGE_LEN) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    current: list[str] = []
    size = 0
    for line in text.splitlines(keepends=True):
        if len(line) > limit:
            if current:
                chunks.append("".join(current).rstrip("\n"))
                current = []
                size = 0
            for idx in range(0, len(line), limit):
                chunks.append(line[idx : idx + limit])
            continue
        if size + len(line) > limit and current:
            chunks.append("".join(current).rstrip("\n"))
            current = [line]
            size = len(line)
        else:
            current.append(line)
            size += len(line)
    if current:
        chunks.append("".join(current).rstrip("\n"))
    return [item for item in chunks if item]


def _is_text_document(document: dict) -> bool:
    size = int(document.get("file_size") or 0)
    if size <= 0 or size > _MAX_DOC_BYTES:
        return False
    name = str(document.get("file_name") or "").lower()
    mime = str(document.get("mime_type") or "").lower()
    if mime.startswith("text/"):
        return True
    return Path(name).suffix.lower() in _TEXT_DOC_SUFFIXES


def _load_offset(path: Path | None) -> int:
    if path is None or not path.is_file():
        return 0
    try:
        value = int(path.read_text(encoding="utf-8").strip())
        return max(0, value)
    except (OSError, ValueError):
        return 0


def _save_offset(path: Path | None, value: int) -> None:
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(value), encoding="utf-8")
    except OSError:
        return
