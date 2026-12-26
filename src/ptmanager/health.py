from __future__ import annotations

from pathlib import Path

from ptmanager.config import AppConfig


class HealthMonitor:
    """同一种异常只在状态变化时通知一次，恢复时再通知一次。"""

    def __init__(self) -> None:
        self._previous: dict[str, str] = {}

    def observe(self, config: AppConfig, qb_error: str | None) -> list[str]:
        current = {"qb": qb_error or "ok"}
        if config.paths.local_prefix:
            path = Path(config.paths.local_prefix)
            current["download"] = "ok" if path.is_dir() else f"下载目录不存在：{path}"
        if config.hardlink.root:
            path = Path(config.hardlink.root)
            current["hardlink"] = "ok" if path.is_dir() else f"硬链接目录不存在：{path}"
        messages: list[str] = []
        labels = {"qb": "qBittorrent", "download": "下载目录", "hardlink": "硬链接目录"}
        for key, value in current.items():
            old = self._previous.get(key)
            if old == value:
                continue
            if value == "ok":
                if old is not None:
                    messages.append(f"{labels[key]}已恢复")
            else:
                messages.append(value)
        self._previous = current
        return messages
