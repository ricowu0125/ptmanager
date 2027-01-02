from __future__ import annotations

import logging
import os
import re
from collections import deque
from logging.handlers import RotatingFileHandler
from pathlib import Path

_PATTERNS = (
    (re.compile(r"bot\d+:[A-Za-z0-9_-]{16,}"), "bot***"),
    (re.compile(r"sk-[A-Za-z0-9_-]{16,}"), "sk-***"),
    (re.compile(r"(?:ghp|gho|github_pat)_[A-Za-z0-9_]{16,}"), "gh_***"),
    (re.compile(r"(?i)((?:api_key|token|passkey|authkey|torrent_pass|downhash|secret)=)[^&\s\"']+"), r"\1***"),
    (re.compile(r"(?i)(authorization\s*:\s*bearer\s+)[^\s\"']+"), r"\1***"),
    (re.compile(r"(?i)(cookie\s*:\s*)[^\r\n]+"), r"\1***"),
)


def scrub_log_text(text: str) -> str:
    result = text
    for pattern, repl in _PATTERNS:
        result = pattern.sub(repl, result)
    return result


class SecretRedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            return True
        scrubbed = scrub_log_text(rendered)
        if scrubbed != rendered:
            record.msg = scrubbed
            record.args = ()
        return True


def resolve_log_level(level_name: str = "") -> int:
    raw = (level_name or os.environ.get("PT_LOG_LEVEL", "INFO")).strip().upper()
    return getattr(logging, raw, logging.INFO)


def setup_logging(log_dir: Path | None = None, level_name: str = "") -> Path | None:
    level = resolve_log_level(level_name)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    redactor = SecretRedactingFilter()

    root = logging.getLogger()
    root.setLevel(level)
    if not root.handlers:
        stream = logging.StreamHandler()
        stream.setFormatter(fmt)
        stream.addFilter(redactor)
        root.addHandler(stream)
    else:
        for handler in root.handlers:
            handler.setFormatter(fmt)
            if not any(isinstance(f, SecretRedactingFilter) for f in handler.filters):
                handler.addFilter(redactor)

    # 第三方 HTTP 库 INFO 会把完整 URL（含 bot token / api_key）打出来，固定降到 WARNING
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("apscheduler").setLevel(logging.WARNING)

    if log_dir is None:
        return None
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = (log_dir / "ptmanager.log").resolve()
    for handler in root.handlers:
        if isinstance(handler, RotatingFileHandler) and Path(handler.baseFilename).resolve() == log_path:
            handler.setLevel(level)
            return log_path
    file_handler = RotatingFileHandler(
        log_path,
        maxBytes=2 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    file_handler.setLevel(level)
    file_handler.setFormatter(fmt)
    file_handler.addFilter(redactor)
    root.addHandler(file_handler)
    return log_path


def tail_log(path: Path, lines: int = 40) -> str:
    limit = max(1, min(lines, 120))
    if not path.is_file():
        return "还没有日志文件"
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            tail = deque(handle, maxlen=limit)
    except OSError as exc:
        return f"读取日志失败：{exc}"
    if not tail:
        return "日志为空"
    return scrub_log_text("".join(tail).strip())
