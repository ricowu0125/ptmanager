from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
import logging
import re

from ptmanager.config import AppConfig, SiteConfig
from ptmanager.db import Database
from ptmanager.models import DOWNLOAD_TAG, SearchHit, StepResult
from ptmanager.qbittorrent import QbError
from ptmanager.sites.nexusphp import NexusPHPAdapter, SiteError, is_placeholder
from ptmanager.textutil import human_bytes
from ptmanager.timeutil import now_text
from ptmanager.torrent import parse_torrent

log = logging.getLogger("ptmanager.search")

_MAX_CACHE = 25
_FREE_DISCOUNTS = {"2xFree", "Free"}


class SearchService:
    """在已配置的 PT 站点搜索种子，并下载 .torrent 推送给 qBittorrent 自动开始下载。"""

    def __init__(
        self,
        config: AppConfig,
        db: Database,
        *,
        adapter_factory: Callable[[SiteConfig], NexusPHPAdapter] | None = None,
    ):
        self.config = config
        self.db = db
        self._adapter_factory = adapter_factory
        self.last_total_found = 0
        self.last_picked_indices: list[int] = []

    def search(
        self,
        query: str,
        *,
        site_id: str | None = None,
        limit: int = 10,
    ) -> tuple[list[SearchHit], list[StepResult]]:
        cleaned = query.strip()
        if not cleaned:
            return [], [StepResult("warn", "请输入搜索关键词，例如：/search 哈利波特")]

        sites, error = self._target_sites(site_id)
        if error:
            return [], [StepResult("warn", error)]

        collected: list[SearchHit] = []
        seen: set[tuple[str, str]] = set()
        notes: list[StepResult] = []

        def query_site(site: SiteConfig) -> tuple[SiteConfig, list[SearchHit], str]:
            adapter = self._make_adapter(site)
            try:
                with adapter.open_client() as client:
                    return site, adapter.search(client, cleaned), ""
            except SiteError as exc:
                log.warning("站点 %s 搜索《%s》失败：%s", site.id, cleaned, exc)
                return site, [], f"{site.name} 搜索失败：{exc}"

        if len(sites) > 1:
            with ThreadPoolExecutor(max_workers=min(4, len(sites))) as pool:
                site_outcomes = list(pool.map(query_site, sites))
        else:
            site_outcomes = [query_site(sites[0])]

        for site, hits, err in site_outcomes:
            if err:
                notes.append(StepResult("warn", err))
                continue
            log.info("站点 %s 搜索《%s》返回 %d 条结果", site.id, cleaned, len(hits))
            for hit in hits:
                key = (hit.site_id, hit.torrent_id)
                if key in seen:
                    continue
                seen.add(key)
                if not hit.site_name:
                    hit = SearchHit(
                        site_id=hit.site_id,
                        torrent_id=hit.torrent_id,
                        name=hit.name,
                        site_name=site.name,
                        subtitle=hit.subtitle,
                        size_text=hit.size_text,
                        size_bytes=hit.size_bytes,
                        seeders=hit.seeders,
                        leechers=hit.leechers,
                        discount=hit.discount,
                    )
                collected.append(hit)

        if not collected:
            self.last_total_found = 0
            if notes:
                return [], [*notes, StepResult("info", f"没有搜到「{cleaned}」相关种子")]
            return [], [StepResult("info", f"没有搜到「{cleaned}」相关种子")]

        self.last_total_found = len(collected)
        ranked = _rank_hits(collected)
        cached = ranked[: max(limit, _MAX_CACHE)]
        self.db.save_search_results(cleaned, cached, now_text(self.config.scheduler.timezone))

        shown = cached[:limit]
        lines = [f"搜索「{cleaned}」找到 {len(collected)} 条（显示前 {len(shown)} 条）："]
        for idx, hit in enumerate(shown, start=1):
            lines.append(_format_hit(idx, hit))
        lines.append("回复 /dl 编号（可多选，如 /dl 1 3）或直接说「下载第 1 个」即可自动下载并推送给 qBittorrent。")
        results = [*notes, StepResult("ok", "\n\n".join(lines))]
        return cached, results

    def show_cached(self, *, limit: int = 10) -> list[StepResult]:
        rows = self.db.list_search_results()
        if not rows:
            return [StepResult("info", "还没有搜索记录。先用 /search 关键词 搜索，或直接说「帮我搜一下某某电影」。")]
        query = str(rows[0].get("query") or "")
        shown = rows[:limit]
        lines = [f"最近一次搜索「{query}」（共缓存 {len(rows)} 条，显示前 {len(shown)} 条）："]
        for row in shown:
            hit = _row_to_hit(row)
            lines.append(_format_hit(int(row["idx"]), hit))
        lines.append("回复 /dl 编号（如 /dl 1）即可下载并推送到 qBittorrent。")
        return [StepResult("info", "\n\n".join(lines))]

    def download_by_indices(self, qb, indices: list[int]) -> list[StepResult]:
        unique: list[int] = []
        for idx in indices:
            if idx > 0 and idx not in unique:
                unique.append(idx)
        if not unique:
            return self.show_cached()
        results: list[StepResult] = []
        for idx in unique:
            row = self.db.get_search_result(idx)
            if row is None:
                results.append(StepResult("warn", f"没有编号 {idx} 的搜索结果。发 /dl 查看当前列表，或重新 /search 搜索。"))
                continue
            results.append(
                self._download_and_push(
                    qb,
                    site_id=str(row["site_id"]),
                    torrent_id=str(row["torrent_id"]),
                    fallback_name=str(row["name"] or f"#{row['torrent_id']}"),
                )
            )
        return results

    def download_direct(self, qb, site_id: str, torrent_id: str) -> list[StepResult]:
        site = self._find_site(site_id)
        if site is None:
            return [StepResult("error", f"没有找到站点：{site_id}")]
        tid = torrent_id.strip()
        if not tid.isdigit():
            return [StepResult("error", f"种子 ID 必须是数字：{torrent_id}")]
        return [self._download_and_push(qb, site_id=site.id, torrent_id=tid, fallback_name=f"#{tid}")]

    def search_and_download(
        self,
        qb,
        query: str,
        *,
        site_id: str | None = None,
        count: int = 1,
    ) -> list[StepResult]:
        hits, search_results = self.search(query, site_id=site_id, limit=10)
        if not hits:
            return search_results
        notes = [item for item in search_results if item.level == "warn"]
        picked_indices = _pick_best_indices(hits, max(1, min(count, 5)))
        self.last_picked_indices = list(picked_indices)
        pushed = self.download_by_indices(qb, picked_indices)
        alternatives = [
            (idx, hits[idx - 1])
            for idx in range(1, min(len(hits), 5) + 1)
            if idx not in picked_indices
        ]
        if alternatives:
            alt_lines = ["其他候选（如需切换可发 /dl 编号）："]
            for idx, hit in alternatives[:4]:
                alt_lines.append(_format_hit_compact(idx, hit))
            pushed.append(StepResult("info", "\n".join(alt_lines)))
        return [*notes, *pushed]

    def _download_and_push(
        self,
        qb,
        *,
        site_id: str,
        torrent_id: str,
        fallback_name: str,
    ) -> StepResult:
        site = self._find_site(site_id)
        if site is None:
            return StepResult("error", f"站点 {site_id} 已不在配置中，无法下载")
        if not site.cookie:
            return StepResult("error", f"站点 {site.name} 未配置 Cookie，无法下载种子")
        if is_placeholder(site.url):
            return StepResult("error", f"站点 {site.name} 地址还是示例占位符")

        adapter = self._make_adapter(site)
        try:
            with adapter.open_client() as client:
                data = adapter.download(client, SearchHit(site.id, torrent_id, fallback_name))
        except SiteError as exc:
            return StepResult("error", f"下载《{fallback_name}》种子失败：{exc}")

        try:
            parsed = parse_torrent(data)
        except ValueError as exc:
            return StepResult("error", f"《{fallback_name}》种子文件解析失败：{exc}")

        try:
            existing = qb.torrent(parsed.infohash)
        except QbError as exc:
            return StepResult("error", f"查询 qBittorrent 失败：{exc}")
        if existing is not None:
            state = str(existing.get("state") or "已存在")
            return StepResult("info", f"《{parsed.name}》已在 qBittorrent 中（状态：{state}）")

        save_path = _download_save_path(self.config)
        content_layout = "Subfolder" if self.config.qbittorrent.enforce_subfolder else "Original"
        tags = [DOWNLOAD_TAG, f"from-{site.id}"]
        try:
            qb.add_torrent(
                data,
                save_path=save_path,
                category="",
                tags=tags,
                stopped=False,
                content_layout=content_layout,
                filename=f"{site.id}-{torrent_id}.torrent",
            )
        except QbError as exc:
            return StepResult("error", f"推送《{parsed.name}》到 qBittorrent 失败：{exc}")

        log.info(
            "已下载种子并推送至 qBittorrent：site=%s id=%s hash=%s name=%s save_path=%s layout=%s",
            site.id,
            torrent_id,
            parsed.infohash[:12],
            parsed.name,
            save_path or "(default)",
            content_layout,
        )
        where = save_path or "qB 默认目录"
        return StepResult(
            "ok",
            f"已推送到 qBittorrent 开始下载：《{parsed.name}》"
            f"（{human_bytes(parsed.total_bytes)}，来自 {site.name}，保存至 {where}，下完后将自动硬链接）",
        )

    def _target_sites(self, site_id: str | None) -> tuple[list[SiteConfig], str]:
        if site_id:
            site = self._find_site(site_id)
            if site is None:
                return [], f"没有找到站点：{site_id}"
            if is_placeholder(site.url):
                return [], f"站点 {site.name} 地址还是示例，请先配置真实地址"
            if not site.cookie:
                return [], f"站点 {site.name} 还没有配置 Cookie"
            return [site], ""

        valid = [
            site
            for site in self.config.sites
            if site.type == "nexusphp" and site.cookie and not is_placeholder(site.url)
        ]
        if not valid:
            return [], "还没有可搜索的站点。请先发站点网址和 Cookie 给机器人。"
        return valid, ""

    def _find_site(self, target: str) -> SiteConfig | None:
        lowered = target.strip().lower()
        for site in self.config.sites:
            if site.id.lower() == lowered or site.name.strip().lower() == lowered:
                return site
        return None

    def _make_adapter(self, site: SiteConfig) -> NexusPHPAdapter:
        if self._adapter_factory is not None:
            return self._adapter_factory(site)
        return NexusPHPAdapter(
            site,
            self.config.http,
            fallback_proxy=self.config.telegram.proxy,
            db=self.db,
            timezone=self.config.scheduler.timezone,
        )


def parse_search_args(arg: str) -> tuple[str, str | None, bool]:
    """解析 /search 参数，支持 '/search 关键词'、'/search go 关键词'、'/search @站点id 关键词'、'/search --site 站点id 关键词'。"""
    tokens = arg.strip().split()
    site_id: str | None = None
    auto_download = False
    rest: list[str] = []
    idx = 0
    while idx < len(tokens):
        token = tokens[idx]
        if not rest and token.lower() == "go":
            auto_download = True
            idx += 1
            continue
        if not rest and token.startswith("@") and len(token) > 1:
            site_id = token[1:]
            idx += 1
            continue
        if not rest and token in {"--site", "-s"} and idx + 1 < len(tokens):
            site_id = tokens[idx + 1]
            idx += 2
            continue
        rest.append(token)
        idx += 1
    return " ".join(rest).strip(), site_id, auto_download


def parse_download_args(arg: str) -> tuple[list[int], str | None, str | None]:
    """解析 /dl 参数：支持编号列表（'1'、'1 3'、'1,2'）或直链（'站点id 种子id' / '站点id:种子id'）。"""
    stripped = arg.strip()
    if not stripped:
        return [], None, None
    colon = re.fullmatch(r"([A-Za-z0-9_-]+)\s*:\s*(\d+)", stripped)
    if colon:
        return [], colon.group(1), colon.group(2)
    parts = stripped.split()
    if len(parts) == 2 and re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", parts[0]) and parts[1].isdigit():
        return [], parts[0], parts[1]
    return parse_download_indices(stripped), None, None


def parse_download_indices(text: str) -> list[int]:
    """把 '1 3'、'1,2,3'、'第1个和第2个' 提取为正整数编号列表。"""
    found: list[int] = []
    for token in re.findall(r"\d+", text):
        value = int(token)
        if value > 0 and value not in found:
            found.append(value)
    return found


def _download_save_path(config: AppConfig) -> str:
    if config.paths.qb_prefix:
        return config.paths.qb_prefix.rstrip("/\\")
    if config.paths.local_prefix:
        return config.paths.local_prefix.rstrip("/\\")
    return ""


def _rank_hits(hits: list[SearchHit]) -> list[SearchHit]:
    if all(hit.seeders is None for hit in hits):
        return list(hits)
    indexed = list(enumerate(hits))
    indexed.sort(
        key=lambda pair: (
            1 if (pair[1].seeders is None or pair[1].seeders > 0) else 0,
            pair[1].seeders if pair[1].seeders is not None else -1,
            -pair[0],
        ),
        reverse=True,
    )
    return [item for _, item in indexed]


def pick_best_cached_index(rows: list[dict]) -> int | None:
    if not rows:
        return None
    hits = [_row_to_hit(row) for row in rows]
    picked = _pick_best_indices(hits, 1)
    if not picked:
        return None
    chosen = picked[0] - 1
    if 0 <= chosen < len(rows):
        return int(rows[chosen]["idx"])
    return None


def _pick_best_indices(hits: list[SearchHit], count: int) -> list[int]:
    scored = []
    for idx, hit in enumerate(hits, start=1):
        alive = 1 if (hit.seeders is None or hit.seeders > 0) else 0
        healthy_free = 1 if (hit.discount in _FREE_DISCOUNTS and (hit.seeders is None or hit.seeders >= 3)) else 0
        seeders = hit.seeders if hit.seeders is not None else 0
        scored.append((alive, healthy_free, seeders, -idx, idx))
    scored.sort(reverse=True)
    return [item[-1] for item in scored[:count]]


def _format_hit(idx: int, hit: SearchHit) -> str:
    meta: list[str] = []
    if hit.discount:
        meta.append(f"[{hit.discount}]")
    if hit.size_text:
        meta.append(hit.size_text)
    if hit.seeders is not None or hit.leechers is not None:
        up = "?" if hit.seeders is None else str(hit.seeders)
        down = "?" if hit.leechers is None else str(hit.leechers)
        meta.append(f"↑{up} ↓{down}")
    meta.append(hit.site_name or hit.site_id)
    head = f"{idx}. {' | '.join(meta)}"
    title = hit.name or f"种子 #{hit.torrent_id}"
    if hit.subtitle and hit.subtitle != title:
        sub = hit.subtitle if len(hit.subtitle) <= 110 else hit.subtitle[:107] + "..."
        return f"{head}\n   {title}\n   {sub}"
    return f"{head}\n   {title}"


def _format_hit_compact(idx: int, hit: SearchHit) -> str:
    badge = f"[{hit.discount}] " if hit.discount else ""
    size = f"{hit.size_text} | " if hit.size_text else ""
    peers = f"↑{hit.seeders} " if hit.seeders is not None else ""
    title = hit.name or f"种子 #{hit.torrent_id}"
    if len(title) > 72:
        title = title[:69] + "..."
    return f"{idx}. {badge}{size}{peers}{title}"


def _row_to_hit(row: dict) -> SearchHit:
    return SearchHit(
        site_id=str(row["site_id"]),
        torrent_id=str(row["torrent_id"]),
        name=str(row["name"]),
        site_name=str(row["site_name"]),
        subtitle=str(row["subtitle"]),
        size_text=str(row["size_text"]),
        size_bytes=int(row["size_bytes"] or 0),
        seeders=row["seeders"],
        leechers=row["leechers"],
        discount=str(row["discount"]),
    )
