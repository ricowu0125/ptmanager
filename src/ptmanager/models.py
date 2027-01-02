from __future__ import annotations

from dataclasses import dataclass

# 辅种任务用这个标签和分类，硬链接默认避开它们，避免把辅种副本再整理一遍。
RESEED_TAG = "ptmanager-reseed"
RESEED_CATEGORY = "pt-reseed"
DOWNLOAD_TAG = "ptmanager-dl"
HARDLINK_TAG = "hardlinked"
HARDLINK_ERROR_TAG = "hardlink-error"


@dataclass(frozen=True)
class StepResult:
    level: str
    message: str

    def __post_init__(self) -> None:
        if self.level not in {"info", "ok", "warn", "error"}:
            raise ValueError(f"未知日志级别：{self.level}")


@dataclass(frozen=True)
class FileNode:
    parts: tuple[str, ...]
    size: int
    abs_path: str = ""


@dataclass(frozen=True)
class ParsedTorrent:
    infohash: str
    name: str
    files: tuple[FileNode, ...]
    trackers: tuple[str, ...] = ()

    @property
    def total_bytes(self) -> int:
        return sum(item.size for item in self.files)

    @property
    def largest_file(self) -> int:
        return max(item.size for item in self.files)


@dataclass(frozen=True)
class LocalTorrent:
    infohash: str
    name: str
    category: str
    tags: tuple[str, ...]
    save_path: str
    files: tuple[FileNode, ...]
    tracker: str = ""

    @property
    def total_bytes(self) -> int:
        return sum(item.size for item in self.files)


@dataclass(frozen=True)
class SearchHit:
    site_id: str
    torrent_id: str
    name: str
    site_name: str = ""
    subtitle: str = ""
    size_text: str = ""
    size_bytes: int = 0
    seeders: int | None = None
    leechers: int | None = None
    discount: str = ""
