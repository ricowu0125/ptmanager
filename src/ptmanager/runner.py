from __future__ import annotations

import logging
import os
import uuid
from collections.abc import Callable

from ptmanager.db import Database
from ptmanager.models import StepResult
from ptmanager.timeutil import now_text

log = logging.getLogger("ptmanager")

_KIND = {
    "checkin": "签到",
    "hardlink": "硬链接",
    "library": "硬链接",
    "reseed": "辅种",
    "promote": "校验",
    "search": "搜索",
    "download": "下载",
    "subtitles": "字幕",
}


class BusyError(RuntimeError):
    pass


class Runner:
    def __init__(self, db: Database, tz_name: str):
        self.db = db
        self.tz_name = tz_name

    def run(self, kind: str, fn: Callable[[], list[StepResult]]) -> list[StepResult]:
        owner = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
        if not self.db.try_lock(kind, owner):
            raise BusyError(f"{_KIND.get(kind, kind)}正在运行，这一轮先跳过")
        try:
            try:
                results = fn()
            except Exception as exc:
                log.exception("%s 失败", kind)
                results = [StepResult("error", f"任务失败：{exc}")]
            stamp = now_text(self.tz_name)
            self.db.add_events([(kind, item.level, item.message, stamp) for item in results])
            for item in results:
                log.info("%s %s %s", kind, item.level, item.message)
            return results
        finally:
            self.db.unlock(kind, owner)
