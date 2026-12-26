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


def in_download_dir(save_path: str, qb_prefix: str, local_prefix: str) -> bool:
    """判断任务保存路径是否在用户配置的下载目录内；未配置下载目录时默认放行。"""
    if not qb_prefix and not local_prefix:
        return True
    if not save_path:
        return False
    mapped = map_save_path(save_path, qb_prefix, local_prefix)
    if local_prefix:
        return _path_in_root(mapped, local_prefix)
    return _path_in_root(save_path, qb_prefix)


def _path_in_root(target: str, root: str) -> bool:
    if not target or not root:
        return False
    try:
        target_path = Path(target.replace("\\", "/")).expanduser().resolve(strict=False)
        root_path = Path(root.replace("\\", "/")).expanduser().resolve(strict=False)
        return target_path == root_path or target_path.is_relative_to(root_path)
    except (OSError, ValueError):
        return False


def split_rel(value: str | None) -> tuple[str, ...] | None:
    parts: list[str] = []
    for part in re.split(r"[\\/]", value or ""):
        if part in {"", "."}:
            continue
        parts.append(part)
    return safe_parts(tuple(parts))
