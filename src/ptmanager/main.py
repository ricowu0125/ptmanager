from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

import yaml
from pydantic import ValidationError

from ptmanager.checkin import CheckinService
from ptmanager.config import AppConfig, load_config
from ptmanager.db import Database
from ptmanager.hardlink import HardlinkService
from ptmanager.layout import DownloadLayoutService
from ptmanager.library import LibraryService
from ptmanager.logutil import setup_logging
from ptmanager.models import StepResult
from ptmanager.qbittorrent import QbError, open_qb
from ptmanager.reseed import ReseedService
from ptmanager.runner import BusyError, Runner
from ptmanager.search import SearchService
from ptmanager.service import run_service
from ptmanager.subtitles import SubtitleService
from ptmanager.textutil import human_bytes
from ptmanager.tmdb import TmdbClient
from ptmanager.ui import collect_download_progress


def main(argv: list[str] | None = None) -> int:
    setup_logging()
    parser = argparse.ArgumentParser(prog="ptmanager", description="PT 签到、硬链接和辅种")
    parser.add_argument(
        "--config",
        default=os.environ.get("PT_CONFIG", "config.yaml"),
        help="配置文件路径，默认 ./config.yaml",
    )
    commands = parser.add_subparsers(dest="cmd", required=True)
    commands.add_parser("init", help="从示例生成 config.yaml")
    commands.add_parser("serve", help="启动机器人和定时任务")
    checkin = commands.add_parser("checkin", help="立刻签到")
    checkin.add_argument("--site", help="只签到这个站点 id")
    hardlink = commands.add_parser("hardlink", help="立刻做硬链接")
    hardlink.add_argument("--dry-run", action="store_true", help="只预览，不创建链接")
    tidy = commands.add_parser("tidy", help="设置 qB 自动套文件夹并整理下载目录裸视频文件")
    tidy.add_argument("--dry-run", action="store_true", help="只预览，不修改或移动文件")
    reseed = commands.add_parser("reseed", help="立刻辅种")
    reseed.add_argument("--dry-run", action="store_true", help="只预览，不添加任务")
    reseed.add_argument("--limit", type=int, help="这一轮最多新增几个任务")
    commands.add_parser("promote", help="检查辅种校验结果，通过的开始做种")
    search_cmd = commands.add_parser("search", help="搜索 PT 站点种子（可选 --go 自动选种推送 qB）")
    search_cmd.add_argument("query", nargs="+", help="搜索关键词")
    search_cmd.add_argument("--site", help="只搜索指定站点 id")
    search_cmd.add_argument("--limit", type=int, default=10, help="最多显示条数")
    search_cmd.add_argument("--go", action="store_true", help="搜索后自动选最合适种子推送给 qBittorrent")
    dl_cmd = commands.add_parser("download", help="按最近搜索编号、种子下载链接或本地 .torrent 文件推送到 qBittorrent")
    dl_cmd.add_argument("indices", nargs="*", type=int, help="搜索结果编号（可多个）")
    dl_cmd.add_argument("--site", help="直接下载时的站点 id")
    dl_cmd.add_argument("--id", dest="torrent_id", help="直接下载时的种子 ID")
    dl_cmd.add_argument("--url", action="append", default=[], help="种子下载 URL 或磁力链接（可多次指定）")
    dl_cmd.add_argument("--file", dest="torrent_file", help="本地 .torrent 种子文件路径")
    commands.add_parser("progress", help="查看 qBittorrent 正在下载的任务进度")
    sub_cmd = commands.add_parser("sub", help="检查并补齐硬链接媒体库中的中文字幕")
    sub_cmd.add_argument("--dry-run", action="store_true", help="只扫描缺字幕影片，不下载")
    sub_cmd.add_argument("--filter", default="", help="按片名关键词过滤")
    sub_cmd.add_argument("--limit", type=int, default=30, help="本次最多补齐多少个视频")
    args = parser.parse_args(argv)
    config_path = Path(args.config).expanduser()

    if args.cmd == "init":
        return _init(config_path)

    _load_dotenv(config_path)
    setup_logging()
    config = _require_config(config_path)
    if args.cmd == "serve":
        return _serve(config, config_path)
    db = Database(Path(config.data_dir) / "ptmanager.db")
    runner = Runner(db, config.scheduler.timezone)
    try:
        if args.cmd == "checkin":
            results = runner.run("checkin", lambda: CheckinService(config, db).run(args.site))
        elif args.cmd == "hardlink":
            results = runner.run("hardlink", lambda: _hardlink(config, dry_run=args.dry_run))
        elif args.cmd == "tidy":
            results = runner.run("hardlink", lambda: _tidy(config, dry_run=args.dry_run))
        elif args.cmd == "reseed":
            results = runner.run(
                "reseed",
                lambda: _reseed(config, db, dry_run=args.dry_run, limit=args.limit),
            )
        elif args.cmd == "promote":
            results = runner.run("promote", lambda: _promote(config, db))
        elif args.cmd == "search":
            query_text = " ".join(args.query)
            results = runner.run(
                "search",
                lambda: _search(config, db, query_text, site_id=args.site, limit=args.limit, go=args.go),
            )
        elif args.cmd == "download":
            results = runner.run(
                "download",
                lambda: _download(
                    config,
                    db,
                    args.indices,
                    site_id=args.site,
                    torrent_id=args.torrent_id,
                    urls=args.url,
                    torrent_file=args.torrent_file,
                ),
            )
        elif args.cmd == "progress":
            results = _progress(config)
        elif args.cmd == "sub":
            results = runner.run(
                "subtitles",
                lambda: _subtitles(config, query_filter=args.filter, dry_run=args.dry_run, limit=args.limit),
            )
        else:
            parser.error(f"未知命令 {args.cmd}")
            return 2
    except BusyError as exc:
        print(exc, file=sys.stderr)
        return 1
    return _emit(results)


def _init(config_path: Path) -> int:
    if config_path.exists():
        print(f"已经存在 {config_path.resolve()}")
        return 0
    example = _example_path()
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
    print(f"已写入 {config_path.resolve()}")
    print("接下来填写 Telegram Token 和 DeepSeek Key（或放到 .env），其余配置直接发给机器人由 DeepSeek 拆分保存。")
    return 0


def _serve(config: AppConfig, config_path: Path) -> int:
    del config
    run_service(config_path)
    return 0


def _tidy(config: AppConfig, *, dry_run: bool) -> list[StepResult]:
    try:
        with open_qb(config) as qb:
            results, _wrapped = DownloadLayoutService(config).run(qb, dry_run=dry_run)
            if not results:
                return [StepResult("info", "下载目录很整洁，没有发现裸视频文件")]
            return results
    except QbError as exc:
        return [StepResult("error", str(exc))]


def _hardlink(config: AppConfig, *, dry_run: bool) -> list[StepResult]:
    if config.hardlink.root:
        return _library(config, dry_run=dry_run)
    if not config.hardlink.rules:
        return [
            StepResult(
                "warn",
                "还没有硬链接目录。设置 hardlink.root，或在 Telegram 里直接发送硬链接路径。",
            )
        ]
    try:
        with open_qb(config) as qb:
            return HardlinkService(config).run(qb, dry_run=dry_run)
    except QbError as exc:
        return [StepResult("error", str(exc))]


def _library(config: AppConfig, *, dry_run: bool) -> list[StepResult]:
    language = "zh-CN" if config.library.language == "zh" else "en-US"
    client = TmdbClient(
        config.tmdb.api_key,
        language=language,
        proxy=config.telegram.proxy or config.http.proxy,
        timeout=config.http.timeout_seconds,
    )
    try:
        with open_qb(config) as qb:
            layout_results: list[StepResult] = []
            wrapped_hashes: set[str] = set()
            if not dry_run:
                layout_results, wrapped_hashes = DownloadLayoutService(config).run(qb, dry_run=False)
            results, ready = LibraryService(
                config,
                client,
                subtitles=SubtitleService(config),
            ).run(
                qb,
                dry_run=dry_run,
                retry_errors=True,
                skip_hashes=wrapped_hashes,
            )
            if ready:
                db = Database(Path(config.data_dir) / "ptmanager.db")
                results.extend(
                    ReseedService(config, db).search_for(qb, set(ready), dry_run=dry_run)
                )
            return [*layout_results, *results]
    except QbError as exc:
        return [StepResult("error", str(exc))]
    finally:
        client.close()


def _reseed(config: AppConfig, db: Database, *, dry_run: bool, limit: int | None) -> list[StepResult]:
    try:
        with open_qb(config) as qb:
            return ReseedService(config, db).run(qb, dry_run=dry_run, limit=limit)
    except QbError as exc:
        return [StepResult("error", str(exc))]


def _promote(config: AppConfig, db: Database) -> list[StepResult]:
    try:
        with open_qb(config) as qb:
            results = ReseedService(config, db).promote(qb)
    except QbError as exc:
        return [StepResult("error", str(exc))]
    if not results:
        return [StepResult("info", "没有等待校验的辅种任务")]
    return results


def _search(
    config: AppConfig,
    db: Database,
    query: str,
    *,
    site_id: str | None,
    limit: int,
    go: bool,
) -> list[StepResult]:
    service = SearchService(config, db)
    if not go:
        _hits, results = service.search(query, site_id=site_id, limit=limit)
        return results
    try:
        with open_qb(config) as qb:
            return service.search_and_download(qb, query, site_id=site_id)
    except QbError as exc:
        return [StepResult("error", str(exc))]


def _download(
    config: AppConfig,
    db: Database,
    indices: list[int],
    *,
    site_id: str | None,
    torrent_id: str | None,
    urls: list[str] | None = None,
    torrent_file: str | None = None,
) -> list[StepResult]:
    service = SearchService(config, db)
    if not indices and not torrent_id and not urls and not torrent_file:
        return service.show_cached()
    try:
        with open_qb(config) as qb:
            if torrent_file:
                path = Path(torrent_file).expanduser()
                if not path.is_file():
                    return [StepResult("error", f"找不到种子文件：{path}")]
                return service.download_from_file(qb, path.read_bytes(), filename=path.name)
            if urls:
                return service.download_from_urls(qb, list(urls))
            if site_id and torrent_id:
                return service.download_direct(qb, site_id, torrent_id)
            return service.download_by_indices(qb, indices)
    except (QbError, OSError) as exc:
        return [StepResult("error", str(exc))]


def _progress(config: AppConfig) -> list[StepResult]:
    try:
        with open_qb(config, timeout=8) as qb:
            torrents = qb.torrents()
    except QbError as exc:
        return [StepResult("error", str(exc))]
    downloading, _recent, total_dl, total_up = collect_download_progress(torrents)
    if not downloading:
        return [StepResult("info", f"当前没有正在下载的任务（总上传 {human_bytes(total_up)}/s）")]
    results = [
        StepResult(
            "info",
            f"正在下载 {len(downloading)} 个任务（总下载 {human_bytes(total_dl)}/s，总上传 {human_bytes(total_up)}/s）",
        )
    ]
    for item in downloading:
        pct = float(item.get("progress") or 0.0) * 100
        speed = human_bytes(max(0, int(item.get("dlspeed") or 0)))
        results.append(StepResult("ok", f"《{item.get('name')}》 {pct:.1f}% ({speed}/s, {item.get('state')})"))
    return results


def _subtitles(config: AppConfig, *, query_filter: str, dry_run: bool, limit: int) -> list[StepResult]:
    if not config.hardlink.root:
        return [StepResult("warn", "还没有配置硬链接目录")]
    return SubtitleService(config).backfill_library(
        Path(config.hardlink.root),
        query_filter=query_filter,
        dry_run=dry_run,
        limit=limit,
    )


def _load_dotenv(config_path: Path) -> None:
    """本地直接运行（非 Docker）时，加载配置同目录或当前目录的 .env，不覆盖已有环境变量。"""
    candidates = [config_path.expanduser().resolve().parent / ".env", Path.cwd() / ".env"]
    seen: set[Path] = set()
    for path in candidates:
        resolved = path.resolve()
        if resolved in seen or not resolved.is_file():
            continue
        seen.add(resolved)
        try:
            lines = resolved.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            key, _, raw_val = stripped.partition("=")
            key = key.strip()
            if not key or key in os.environ:
                continue
            value = raw_val.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
                value = value[1:-1]
            if value:
                os.environ[key] = value


def _require_config(path: Path) -> AppConfig:
    if not path.is_file():
        raise SystemExit(f"找不到配置文件 {path}。可以先运行：python -m ptmanager init")
    try:
        return load_config(path)
    except (OSError, yaml.YAMLError, ValidationError, ValueError) as exc:
        raise SystemExit(f"配置无效：{exc}") from exc


def _example_path() -> Path:
    here = Path(__file__).resolve()
    candidates = [
        here.parents[2] / "config.example.yaml",
        here.with_name("config.example.yaml"),
        Path.cwd() / "config.example.yaml",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise SystemExit("找不到 config.example.yaml")


def _emit(results: list[StepResult]) -> int:
    for item in results:
        print(f"[{item.level}] {item.message}")
    return 1 if any(item.level == "error" for item in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
