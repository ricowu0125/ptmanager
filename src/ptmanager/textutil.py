from __future__ import annotations

import re
from html import unescape


def human_bytes(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(value)} {unit}"
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} B"


def decode_body(content: bytes, content_type: str = "") -> str:
    """站点页面有的标了 charset，有的实际是 GBK 却没写对。"""
    specified = _charset(content_type)
    if specified:
        try:
            return content.decode(specified)
        except (UnicodeDecodeError, LookupError):
            pass
    head = content[:2500]
    meta = re.search(br"""charset=["']?([\w-]+)""", head, re.I)
    if meta:
        name = meta.group(1).decode("ascii", errors="ignore")
        try:
            return content.decode(name)
        except (UnicodeDecodeError, LookupError):
            pass
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError:
        return content.decode("gb18030", errors="replace")


def html_to_text(body: str) -> str:
    text = re.sub(r"(?is)<(?:script|style|noscript)\b.*?>.*?</(?:script|style|noscript)>", " ", body)
    text = re.sub(r"(?s)<!--.*?-->", " ", text)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def _charset(content_type: str) -> str:
    match = re.search(r"charset=([\w-]+)", content_type or "", re.I)
    return match.group(1) if match else ""
