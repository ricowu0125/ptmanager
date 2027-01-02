from __future__ import annotations

from dataclasses import dataclass
import logging
import re
from collections.abc import Callable
from pathlib import Path

import httpx

from ptmanager.config import AppConfig

log = logging.getLogger("ptmanager.telegram")

_MAX_MESSAGE_LEN = 3800
_MAX_DOC_BYTES = 64 * 1024
_MAX_TORRENT_BYTES = 16 * 1024 * 1024
_TEXT_DOC_SUFFIXES = {".txt", ".yaml", ".yml", ".json", ".conf", ".ini", ".cfg", ".md"}


@dataclass(frozen=True)
class TorrentUpload:
    """用户通过 Telegram 上传的 .torrent 种子文件。"""

    filename: str
    data: bytes
    caption: str = ""


@dataclass(frozen=True)
class BotReply:
    """结构化 Telegram 回复，支持 HTML 排版、内联按钮与原位编辑翻页。"""

    text: str
    html: bool = False
    buttons: tuple[tuple[tuple[str, str], ...], ...] = ()
    edit_in_place: bool = False

    def __bool__(self) -> bool:
        return bool(self.text.strip())


ReplyPayload = str | BotReply

BOT_COMMANDS = [
    {"command": "status", "description": "查看 qB、签到和辅种状态"},
    {"command": "progress", "description": "查看正在下载的任务进度与速度"},
    {"command": "search", "description": "搜索 PT 种子（/search 关键词，/search go 自动下）"},
    {"command": "dl", "description": "下载种子（编号、下载URL/磁力链，或直接传 .torrent 文件）"},
    {"command": "checkin", "description": "立即签到（可加站点 id）"},
    {"command": "link", "description": "预览硬链接，/link go 执行并补中文字幕"},
    {"command": "sub", "description": "检查/补齐媒体库中文字幕（/sub go）"},
    {"command": "tidy", "description": "预览/整理下载目录裸视频文件（/tidy go）"},
    {"command": "reseed", "description": "预览辅种，/reseed go 执行"},
    {"command": "config", "description": "查看当前配置（密钥脱敏）"},
    {"command": "sites", "description": "查看站点和 Cookie 状态"},
    {"command": "ua", "description": "查看或设置所有站点共用的浏览器 User-Agent"},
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

    def poll_once(
        self,
        on_text: Callable[[int, str], ReplyPayload],
        *,
        on_callback: Callable[[int, str], ReplyPayload] | None = None,
        on_torrent: Callable[[int, TorrentUpload], ReplyPayload] | None = None,
        timeout: int = 25,
    ) -> None:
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
            callback = update.get("callback_query")
            if isinstance(callback, dict):
                self._handle_callback(config, callback, update_id, on_callback)
                continue
            message = update.get("message") or update.get("edited_message") or {}
            if not isinstance(message, dict):
                continue
            user = message.get("from") or {}
            chat = message.get("chat") or {}
            if "id" not in user or "id" not in chat:
                continue
            user_id = int(user["id"])
            chat_id = int(chat["id"])
            document = message.get("document")
            if isinstance(document, dict) and _is_torrent_document(document):
                self._handle_torrent_document(
                    config,
                    document,
                    caption=str(message.get("caption") or "").strip(),
                    update_id=update_id,
                    user_id=user_id,
                    chat_id=chat_id,
                    on_torrent=on_torrent,
                )
                continue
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
                "/sub",
                "/subs",
            }
            if allowed and (not is_cmd or slow_cmd):
                self._send_typing(config, chat_id)
            try:
                reply = on_text(user_id, text)
            except Exception as exc:
                log.exception("处理 Telegram 消息异常 user_id=%d kind=%s", user_id, cmd_tag)
                reply = f"❌ 处理请求时发生异常：{type(exc).__name__}: {exc}"
            if reply:
                ok = self.send(reply, chat_id=chat_id)
                reply_len = len(reply.text) if isinstance(reply, BotReply) else len(reply)
                log.debug("已回复 user_id=%d len=%d ok=%s", user_id, reply_len, ok)

    def send(self, message: ReplyPayload, chat_id: int | None = None) -> bool:
        config = self.get_config()
        reply = message if isinstance(message, BotReply) else BotReply(str(message))
        if not config.telegram.token or not reply.text.strip():
            return False
        targets = [chat_id] if chat_id is not None else list(config.telegram.allowed_user_ids)
        chunks = split_html_chunks(reply.text, _MAX_MESSAGE_LEN) if reply.html else split_chunks(reply.text, _MAX_MESSAGE_LEN)
        markup = _inline_markup(reply.buttons)
        ok = True
        for target in targets:
            for idx, chunk in enumerate(chunks):
                payload: dict[str, object] = {"chat_id": target, "text": chunk}
                if reply.html:
                    payload["parse_mode"] = "HTML"
                    payload["disable_web_page_preview"] = True
                if markup and idx == len(chunks) - 1:
                    payload["reply_markup"] = markup
                try:
                    self._call(config, "sendMessage", payload, timeout=20)
                except httpx.HTTPError as exc:
                    if reply.html:
                        log.warning("Telegram HTML 发送失败，回退纯文本重试：%s", exc)
                        plain_payload: dict[str, object] = {"chat_id": target, "text": _strip_html(chunk)}
                        if markup and idx == len(chunks) - 1:
                            plain_payload["reply_markup"] = markup
                        try:
                            self._call(config, "sendMessage", plain_payload, timeout=20)
                            continue
                        except httpx.HTTPError as fallback_exc:
                            ok = False
                            log.warning("Telegram 纯文本回退发送仍失败：%s", fallback_exc)
                            continue
                    ok = False
                    log.warning("Telegram 发送失败：%s", exc)
        return ok

    def edit_message(self, message: ReplyPayload, *, chat_id: int, message_id: int) -> bool:
        config = self.get_config()
        reply = message if isinstance(message, BotReply) else BotReply(str(message))
        if not config.telegram.token or not reply.text.strip():
            return False
        if len(reply.text) > _MAX_MESSAGE_LEN:
            return self.send(reply, chat_id=chat_id)
        payload: dict[str, object] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": reply.text,
        }
        if reply.html:
            payload["parse_mode"] = "HTML"
            payload["disable_web_page_preview"] = True
        markup = _inline_markup(reply.buttons)
        if markup:
            payload["reply_markup"] = markup
        try:
            self._call(config, "editMessageText", payload, timeout=20)
            return True
        except httpx.HTTPError as exc:
            if "message is not modified" in str(exc).lower():
                return True
            log.debug("editMessageText 失败，改为发送新消息：%s", exc)
            return self.send(reply, chat_id=chat_id)

    def _handle_callback(
        self,
        config: AppConfig,
        callback: dict,
        update_id: int,
        on_callback: Callable[[int, str], ReplyPayload] | None,
    ) -> None:
        cb_id = str(callback.get("id") or "")
        user = callback.get("from") or {}
        message = callback.get("message") or {}
        chat = message.get("chat") or {}
        if "id" not in user or "id" not in chat:
            return
        user_id = int(user["id"])
        chat_id = int(chat["id"])
        message_id = int(message.get("message_id") or 0)
        cb_data = str(callback.get("data") or "").strip()
        allowed = user_id in config.telegram.allowed_user_ids
        log.info(
            "收到 Telegram 按钮回调 update_id=%d user_id=%d allowed=%s data=%s",
            update_id,
            user_id,
            allowed,
            cb_data[:48],
        )
        if not allowed:
            return
        if cb_id:
            self._answer_callback(config, cb_id)
        if on_callback is None or not cb_data:
            return
        if not cb_data.startswith("sp:"):
            self._send_typing(config, chat_id)
        try:
            reply = on_callback(user_id, cb_data)
        except Exception as exc:
            log.exception("处理 Telegram 按钮回调异常 user_id=%d data=%s", user_id, cb_data[:48])
            reply = f"❌ 处理按钮操作时发生异常：{type(exc).__name__}: {exc}"
        if not reply:
            return
        if isinstance(reply, BotReply) and reply.edit_in_place and message_id:
            self.edit_message(reply, chat_id=chat_id, message_id=message_id)
        else:
            self.send(reply, chat_id=chat_id)

    def _answer_callback(self, config: AppConfig, callback_id: str, text: str = "") -> None:
        payload: dict[str, object] = {"callback_query_id": callback_id}
        if text:
            payload["text"] = text
        try:
            self._call(config, "answerCallbackQuery", payload, timeout=10)
        except httpx.HTTPError:
            return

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

    def _handle_torrent_document(
        self,
        config: AppConfig,
        document: dict,
        *,
        caption: str,
        update_id: int,
        user_id: int,
        chat_id: int,
        on_torrent: Callable[[int, TorrentUpload], ReplyPayload] | None,
    ) -> None:
        filename = str(document.get("file_name") or "upload.torrent").strip() or "upload.torrent"
        size = int(document.get("file_size") or 0)
        if not config.telegram.allowed_user_ids:
            self.send(
                f"还没有允许操作的用户。你的 Telegram ID 是 {user_id}，把它写进 telegram.allowed_user_ids 或环境变量 TELEGRAM_ALLOWED_USER_IDS。",
                chat_id=chat_id,
            )
            return
        if user_id not in config.telegram.allowed_user_ids:
            log.info("忽略未授权用户上传的种子文件 update_id=%d user_id=%d", update_id, user_id)
            return
        if on_torrent is None:
            return
        if size > _MAX_TORRENT_BYTES:
            self.send("❌ 种子文件过大（超过 16 MB 上限），无法处理。", chat_id=chat_id)
            return
        log.info(
            "收到 Telegram 种子文件 update_id=%d user_id=%d filename=%s size=%d",
            update_id,
            user_id,
            filename[:80],
            size,
        )
        self._send_typing(config, chat_id)
        raw = self._download_document_bytes(config, document, max_bytes=_MAX_TORRENT_BYTES)
        if not raw:
            self.send("❌ 下载 Telegram 种子文件失败，请重试。", chat_id=chat_id)
            return
        try:
            reply = on_torrent(user_id, TorrentUpload(filename=filename, data=raw, caption=caption))
        except Exception as exc:
            log.exception("处理 Telegram 种子文件异常 user_id=%d filename=%s", user_id, filename[:80])
            reply = f"❌ 处理种子文件时发生异常：{type(exc).__name__}: {exc}"
        if reply:
            self.send(reply, chat_id=chat_id)

    def _download_document_bytes(self, config: AppConfig, document: dict, *, max_bytes: int) -> bytes:
        file_id = str(document.get("file_id") or "")
        if not file_id:
            return b""
        try:
            meta = self._call(config, "getFile", {"file_id": file_id}, timeout=15)
            file_path = str((meta.get("result") or {}).get("file_path") or "")
            if not file_path:
                return b""
            proxy = config.telegram.proxy or config.http.proxy or None
            url = f"https://api.telegram.org/file/bot{config.telegram.token}/{file_path.lstrip('/')}"
            with httpx.Client(timeout=30, proxy=proxy, trust_env=False, transport=self._transport) as client:
                response = client.get(url)
            response.raise_for_status()
            if len(response.content) > max_bytes:
                return b""
            return response.content
        except httpx.HTTPError as exc:
            log.warning("Telegram 下载附件失败：%s", exc)
            return b""

    def _download_text_document(self, config: AppConfig, document: dict) -> str:
        raw = self._download_document_bytes(config, document, max_bytes=_MAX_DOC_BYTES)
        if not raw:
            return ""
        return raw.decode("utf-8", errors="replace").strip()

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
        if response.status_code >= 400:
            desc = ""
            try:
                body = response.json()
                if isinstance(body, dict) and body.get("description"):
                    desc = str(body["description"])
            except Exception:
                pass
            if desc:
                raise httpx.HTTPError(f"HTTP {response.status_code}: {desc}")
            response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict) or not data.get("ok"):
            desc = str(data.get("description") or "返回异常") if isinstance(data, dict) else "返回异常"
            raise httpx.HTTPError(f"Telegram {method} {desc}")
        return data


def split_html_chunks(text: str, limit: int = _MAX_MESSAGE_LEN) -> list[str]:
    """按空行段落边界拆分 HTML 卡片，避免把 <blockquote>/<b> 标签从中间切裂。"""
    if len(text) <= limit:
        return [text]
    blocks = text.split("\n\n")
    chunks: list[str] = []
    current: list[str] = []
    size = 0
    for block in blocks:
        addition = len(block) + (2 if current else 0)
        if len(block) > limit:
            if current:
                chunks.append("\n\n".join(current))
                current = []
                size = 0
            chunks.extend(split_chunks(_strip_html(block), limit))
            continue
        if size + addition > limit and current:
            chunks.append("\n\n".join(current))
            current = [block]
            size = len(block)
        else:
            current.append(block)
            size += addition
    if current:
        chunks.append("\n\n".join(current))
    return [item for item in chunks if item.strip()]


def _inline_markup(buttons: tuple[tuple[tuple[str, str], ...], ...]) -> dict | None:
    rows = [
        [{"text": label, "callback_data": cb} for label, cb in row if label and cb]
        for row in buttons
    ]
    rows = [row for row in rows if row]
    return {"inline_keyboard": rows} if rows else None


def _strip_html(text: str) -> str:
    plain = re.sub(r"<[^>]+>", "", text)
    return plain.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&").replace("&quot;", '"')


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


def _is_torrent_document(document: dict) -> bool:
    name = str(document.get("file_name") or "").strip().lower()
    mime = str(document.get("mime_type") or "").strip().lower()
    if Path(name).suffix.lower() == ".torrent":
        return True
    return mime == "application/x-bittorrent"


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
