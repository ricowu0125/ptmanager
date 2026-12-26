from __future__ import annotations

import re
from pathlib import Path


def split_tags(value: str | None) -> tuple[str, ...]:
    return tuple(part.strip() for part in (value or "").split(",") if part.strip())


def safe_parts(parts: tuple[str, ...]) -> tuple[str, ...] | None:
    cleaned: list[str] = []
    for part in parts:
        if (
            not isinstance(part, str)
            or part in {"", ".", ".."}
            or "/" in part
            or "\\" in part
            or "\x00" in part
        ):
            return None
        cleaned.append(part)
    return tuple(cleaned) if cleaned else None


def map_save_path(save_path: str, qb_prefix: str, local_prefix: str) -> str:
    """把 qBittorrent 看到的保存路径换成这个进程看得到的路径。"""
    prefix = qb_prefix.rstrip("/\\")
    local = local_prefix.rstrip("/\\")
    normalized = save_path.rstrip("/\\")
    if prefix and local and (normalized == prefix or normalized.startswith(prefix + "/")):
        rest = normalized[len(prefix) :].lstrip("/\\")
        return str(Path(local) / rest) if rest else local
    return save_path


def unmap_save_path(local_path: str, qb_prefix: str, local_prefix: str) -> str:
    """把本机/容器路径换回 qBittorrent 看到的路径。"""
    prefix = qb_prefix.rstrip("/\\")
    local = local_prefix.rstrip("/\\")
    normalized = local_path.rstrip("/\\")
    if prefix and local and (normalized == local or normalized.startswith(local + "/")):
        rest = normalized[len(local) :].lstrip("/\\")
        return f"{prefix}/{rest}" if rest else prefix
    return local_path


def split_rel(value: str | None) -> tuple[str, ...] | None:
    parts: list[str] = []
    for part in re.split(r"[\\/]", value or ""):
        if part in {"", "."}:
            continue
        parts.append(part)
    return safe_parts(tuple(parts))
