from __future__ import annotations

from dataclasses import dataclass
import difflib
import hashlib
import io
import logging
from pathlib import Path
import re
import struct
import unicodedata
import zipfile

import httpx

from ptmanager.config import AppConfig
from ptmanager.mediainfo import MediaProbe, find_external_chinese_subtitle, probe_media
from ptmanager.models import StepResult
from ptmanager.naming import (
    DISC_IMAGE_SUFFIXES,
    TEXT_SUBTITLE_SUFFIXES,
    VIDEO_SUFFIXES,
    has_cjk,
    is_in_disc_folder,
    parse_episode,
    parse_release,
)

log = logging.getLogger("ptmanager.subtitles")

_TEXT_SUB_EXTS = TEXT_SUBTITLE_SUFFIXES
_MIN_SUB_BYTES = 256
_MAX_SUB_BYTES = 10 * 1024 * 1024
_ASSRT_HOSTS = ("https://api.assrt.net", "https://api.makedie.me")
_XUNLEI_URL = "https://api-shoulei-ssl.xunlei.com/oracle/subtitle"
_OPENSUBTITLES_URL = "https://api.opensubtitles.com/api/v1"

_BILINGUAL_RE = re.compile(r"(?i)(?:双语|雙語|中英|简英|繁英|bilingual|chs[.&_ -]*eng|cht[.&_ -]*eng)")
_SIMPLIFIED_RE = re.compile(r"(?i)(?:简体|简中|简英|chs|sc|zh[-_]?cn|zh[-_]?hans|gb)")
_TRADITIONAL_RE = re.compile(r"(?i)(?:繁体|繁體|繁中|繁英|cht|tc|zh[-_]?tw|zh[-_]?hant|big5)")
_NON_ZH_ONLY_RE = re.compile(r"(?i)\b(?:english|eng|japanese|jpn|korean|kor|french|german|spanish)\b")
_YEAR_RE = re.compile(r"\b((?:19|20)\d{2})\b")
_RELEASE_TOKEN_RE = re.compile(r"[A-Za-z0-9]{3,}")


@dataclass(frozen=True)
class SubtitleCandidate:
    provider: str
    url: str
    ext: str
    name: str
    score: float
    duration_ms: int = 0
    is_archive: bool = False
    file_id: int | None = None


@dataclass(frozen=True)
class SubtitleOutcome:
    status: str  # "skipped_external" | "skipped_embedded" | "downloaded" | "would_download" | "not_found" | "error"
    path: Path | None = None
    provider: str = ""
    detail: str = ""


class SubtitleService:
    """为硬链接媒体库中的电影/剧集自动检测并下载中文字幕（只写入硬链接目录，绝不动做种目录）。"""

    def __init__(
        self,
        config: AppConfig,
        *,
        transport: httpx.BaseTransport | None = None,
    ):
        self.config = config
        self._transport = transport

    def ensure_for_video(
        self,
        video_path: Path,
        *,
        src_name: str = "",
        title: str = "",
        year: int | None = None,
        kind: str = "movie",
        dry_run: bool = False,
    ) -> SubtitleOutcome:
        if not self.config.subtitles.enabled:
            return SubtitleOutcome("skipped_embedded", detail="字幕功能已关闭")
        if not video_path.is_file():
            return SubtitleOutcome("error", detail="视频文件不存在")
        if video_path.suffix.lower() in DISC_IMAGE_SUFFIXES or is_in_disc_folder(video_path):
            return SubtitleOutcome("skipped_embedded", detail="原盘格式不下载外挂字幕")

        existing = find_external_chinese_subtitle(video_path)
        if existing is not None:
            log.debug("已有外挂中文字幕，跳过 %s -> %s", video_path.name, existing.name)
            return SubtitleOutcome("skipped_external", path=existing, detail=existing.name)

        probe = probe_media(video_path)
        if self.config.subtitles.skip_if_embedded and probe.has_chinese_subtitle:
            log.debug("已有内封中文字幕，跳过 %s", video_path.name)
            return SubtitleOutcome("skipped_embedded", detail="已有内封中文字幕")

        if dry_run:
            return SubtitleOutcome("would_download", detail="缺少中文字幕")

        episode = parse_episode(src_name) or parse_episode(video_path.name)
        is_tv = kind == "tv" or episode is not None
        if not title:
            parsed_title, parsed_year = _infer_title_year(video_path, src_name)
            title = parsed_title
            year = year or parsed_year

        candidates = self._gather_candidates(
            video_path=video_path,
            src_name=src_name or video_path.name,
            title=title,
            year=year,
            episode=episode,
            is_tv=is_tv,
            probe=probe,
        )
        if not candidates:
            log.info("未找到匹配的中文字幕：%s", video_path.name)
            return SubtitleOutcome("not_found", detail="未找到匹配的中文字幕")

        for cand in candidates[:6]:
            fetched = self._fetch_subtitle_text(cand, episode=episode)
            if fetched is None:
                continue
            sub_ext, text_utf8 = fetched
            dest = _target_subtitle_path(video_path, sub_ext)
            try:
                _atomic_write_utf8(dest, text_utf8)
            except OSError as exc:
                return SubtitleOutcome("error", detail=f"写入字幕失败：{exc}")
            log.info("已下载中文字幕 %s (%s -> %s)", dest.name, cand.provider, cand.name)
            return SubtitleOutcome("downloaded", path=dest, provider=cand.provider, detail=dest.name)

        log.info("候选字幕均未通过中文内容校验：%s", video_path.name)
        return SubtitleOutcome("not_found", detail="未找到有效的中文字幕")

    def backfill_library(
        self,
        root: Path,
        *,
        query_filter: str = "",
        dry_run: bool = False,
        limit: int = 30,
    ) -> list[StepResult]:
        if not root.is_dir():
            return [StepResult("error", f"硬链接目录不存在：{root}")]
        videos = _scan_library_videos(root, query_filter=query_filter)
        if not videos:
            suffix = f"（筛选：{query_filter}）" if query_filter else ""
            return [StepResult("info", f"硬链接目录里没有找到可检查的视频{suffix}")]

        already_embedded = 0
        already_external = 0
        missing: list[Path] = []
        downloaded: list[StepResult] = []
        not_found: list[str] = []

        for video in videos:
            if find_external_chinese_subtitle(video) is not None:
                already_external += 1
                continue
            probe = probe_media(video)
            if self.config.subtitles.skip_if_embedded and probe.has_chinese_subtitle:
                already_embedded += 1
                continue
            missing.append(video)

        if not missing:
            return [
                StepResult(
                    "ok",
                    f"共检查 {len(videos)} 个视频，全部已有中文字幕（内封 {already_embedded}，外挂 {already_external}）。",
                )
            ]

        if dry_run:
            results = [
                StepResult(
                    "info",
                    f"共检查 {len(videos)} 个视频：已有中字 {already_embedded + already_external} 个"
                    f"（内封 {already_embedded}，外挂 {already_external}），缺少中文字幕 {len(missing)} 个。",
                )
            ]
            for video in missing[:20]:
                rel = video.relative_to(root)
                results.append(StepResult("ok", f"待补中文字幕：{rel}"))
            if len(missing) > 20:
                results.append(StepResult("info", f"另有 {len(missing) - 20} 个缺字幕视频未展开"))
            return results

        batch = missing[:limit]
        for video in batch:
            title, year = _infer_title_year(video, "")
            kind = "tv" if parse_episode(video.name) else "movie"
            outcome = self.ensure_for_video(video, title=title, year=year, kind=kind, dry_run=False)
            if outcome.status == "downloaded" and outcome.path is not None:
                downloaded.append(
                    StepResult("ok", f"已下载中文字幕：{outcome.path.name}（{outcome.provider}）")
                )
            elif outcome.status == "not_found":
                not_found.append(video.name)
            elif outcome.status == "error":
                downloaded.append(StepResult("warn", f"《{video.name}》{outcome.detail}"))

        summary = (
            f"本次处理缺字幕视频 {len(batch)}/{len(missing)} 个：成功下载 {sum(1 for r in downloaded if r.level == 'ok')} 个，"
            f"未匹配 {len(not_found)} 个（跳过已有中字 {already_embedded + already_external} 个）。"
        )
        results = [*downloaded, StepResult("info", summary)]
        if not_found and len(not_found) <= 8:
            results.append(StepResult("info", "暂未找到匹配字幕：" + "、".join(not_found)))
        return results

    def _gather_candidates(
        self,
        *,
        video_path: Path,
        src_name: str,
        title: str,
        year: int | None,
        episode: tuple[int, int] | None,
        is_tv: bool,
        probe: MediaProbe,
    ) -> list[SubtitleCandidate]:
        found: list[SubtitleCandidate] = []
        if self.config.subtitles.assrt_token:
            found.extend(self._search_assrt(src_name, title, year, episode, is_tv))
        if self.config.subtitles.opensubtitles_api_key:
            found.extend(self._search_opensubtitles(video_path, src_name, title, year, episode, is_tv))
        found.extend(self._search_xunlei(video_path, src_name, title, year, episode, is_tv, probe))

        # 去重并按综合匹配得分降序
        dedup: dict[str, SubtitleCandidate] = {}
        for item in found:
            key = item.url or f"{item.provider}:{item.file_id}"
            prev = dedup.get(key)
            if prev is None or item.score > prev.score:
                dedup[key] = item
        return sorted(dedup.values(), key=lambda c: c.score, reverse=True)

    # ---- Provider 1: Assrt (伪射手) ----

    def _search_assrt(
        self,
        src_name: str,
        title: str,
        year: int | None,
        episode: tuple[int, int] | None,
        is_tv: bool,
    ) -> list[SubtitleCandidate]:
        token = self.config.subtitles.assrt_token
        queries = _subtitle_queries(src_name, title, year, episode)
        raw_subs: list[dict] = []
        working_host = _ASSRT_HOSTS[0]

        with self._client(use_proxy=True, timeout=15) as client:
            for query_text, is_file in queries:
                if len(query_text) < 2:
                    continue
                for host in _ASSRT_HOSTS:
                    try:
                        resp = client.get(
                            f"{host}/v1/sub/search",
                            params={"token": token, "q": query_text, "is_file": 1 if is_file else 0, "cnt": 10},
                        )
                        if resp.status_code != 200:
                            continue
                        payload = resp.json()
                        subs = ((payload.get("sub") or {}).get("subs") or []) if isinstance(payload, dict) else []
                        if isinstance(subs, list) and subs:
                            raw_subs = subs
                            working_host = host
                            break
                    except (httpx.HTTPError, ValueError) as exc:
                        log.debug("Assrt 搜索异常 (%s): %s", host, exc)
                if raw_subs:
                    break

            candidates: list[SubtitleCandidate] = []
            scored_ids: list[tuple[float, int, str]] = []
            for item in raw_subs:
                if not isinstance(item, dict) or not item.get("id"):
                    continue
                sub_name = str(item.get("native_name") or item.get("videoname") or item.get("filename") or "")
                lang_desc = str(((item.get("lang") or {}).get("desc") or ""))
                combined = f"{sub_name} {lang_desc}"
                if not _looks_chinese_meta(combined):
                    continue
                if is_tv and episode and not _episode_compatible(sub_name, episode, allow_season_pack=True):
                    continue
                score = 120.0 + _score_meta(
                    combined,
                    src_name=src_name,
                    prefer_bilingual=self.config.subtitles.prefer_bilingual,
                    ext=str(item.get("subtype") or ""),
                )
                scored_ids.append((score, int(item["id"]), sub_name))

            scored_ids.sort(reverse=True)
            for base_score, sub_id, sub_name in scored_ids[:3]:
                try:
                    detail_resp = client.get(
                        f"{working_host}/v1/sub/detail",
                        params={"token": token, "id": sub_id},
                    )
                    if detail_resp.status_code != 200:
                        continue
                    detail_json = detail_resp.json()
                    subs_list = ((detail_json.get("sub") or {}).get("subs") or []) if isinstance(detail_json, dict) else []
                    if not isinstance(subs_list, list) or not subs_list:
                        continue
                    detail = subs_list[0]
                    url = str(detail.get("url") or "").strip()
                    fname = str(detail.get("filename") or sub_name)
                    ext = Path(fname).suffix.lower()
                    if url:
                        candidates.append(
                            SubtitleCandidate(
                                provider="Assrt",
                                url=url,
                                ext=ext if ext in _TEXT_SUB_EXTS else "",
                                name=fname,
                                score=base_score,
                                is_archive=ext not in _TEXT_SUB_EXTS,
                            )
                        )
                except (httpx.HTTPError, ValueError) as exc:
                    log.debug("Assrt 详情异常 id=%s: %s", sub_id, exc)
        return candidates

    # ---- Provider 2: OpenSubtitles REST API ----

    def _search_opensubtitles(
        self,
        video_path: Path,
        src_name: str,
        title: str,
        year: int | None,
        episode: tuple[int, int] | None,
        is_tv: bool,
    ) -> list[SubtitleCandidate]:
        api_key = self.config.subtitles.opensubtitles_api_key
        params: dict[str, object] = {"languages": "zh-cn,zh-tw"}
        moviehash = opensubtitles_hash(video_path)
        if moviehash:
            params["moviehash"] = moviehash
        clean_query = title or parse_release(src_name)[0]
        if clean_query:
            params["query"] = clean_query
        if year and not is_tv:
            params["year"] = year
        if is_tv and episode:
            params["season_number"] = episode[0]
            params["episode_number"] = episode[1]

        headers = {
            "Api-Key": api_key,
            "Accept": "application/json",
            "User-Agent": self.config.http.user_agent,
        }
        candidates: list[SubtitleCandidate] = []
        try:
            with self._client(use_proxy=True, timeout=15) as client:
                resp = client.get(f"{_OPENSUBTITLES_URL}/subtitles", params=params, headers=headers)
                if resp.status_code != 200:
                    log.debug("OpenSubtitles 返回 HTTP %d", resp.status_code)
                    return []
                data = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            log.debug("OpenSubtitles 搜索异常：%s", exc)
            return []

        items = data.get("data") if isinstance(data, dict) else None
        if not isinstance(items, list):
            return []
        for item in items[:8]:
            if not isinstance(item, dict):
                continue
            attrs = item.get("attributes") or {}
            files = attrs.get("files") or []
            if not isinstance(files, list) or not files or not isinstance(files[0], dict):
                continue
            file_id = files[0].get("file_id")
            if not file_id:
                continue
            release = str(attrs.get("release") or files[0].get("file_name") or "")
            lang = str(attrs.get("language") or "")
            hash_match = bool(attrs.get("moviehash_match"))
            score = 100.0 + (35.0 if hash_match else 0.0)
            score += _score_meta(
                f"{release} {lang}",
                src_name=src_name,
                prefer_bilingual=self.config.subtitles.prefer_bilingual,
                ext=Path(str(files[0].get("file_name") or "")).suffix,
            )
            candidates.append(
                SubtitleCandidate(
                    provider="OpenSubtitles",
                    url="",
                    ext=Path(str(files[0].get("file_name") or "")).suffix.lower(),
                    name=release,
                    score=score,
                    file_id=int(file_id),
                )
            )
        return candidates

    # ---- Provider 3: 迅雷字幕库（免费免 Key） ----

    def _search_xunlei(
        self,
        video_path: Path,
        src_name: str,
        title: str,
        year: int | None,
        episode: tuple[int, int] | None,
        is_tv: bool,
        probe: MediaProbe,
    ) -> list[SubtitleCandidate]:
        cid = xunlei_cid(video_path)
        queries = _xunlei_queries(src_name, title, year, episode)
        candidates: list[SubtitleCandidate] = []
        seen_urls: set[str] = set()

        with self._client(use_proxy=False, timeout=12) as client:
            for idx, qname in enumerate(queries):
                params: dict[str, str] = {"name": qname}
                if idx == 0 and cid:
                    params["cid"] = cid
                try:
                    resp = client.get(_XUNLEI_URL, params=params)
                    if resp.status_code != 200:
                        continue
                    payload = resp.json()
                except (httpx.HTTPError, ValueError) as exc:
                    log.debug("迅雷字幕搜索异常 query=%s: %s", qname, exc)
                    continue
                items = payload.get("data") if isinstance(payload, dict) else None
                if not isinstance(items, list):
                    continue
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    url = str(item.get("url") or "").strip()
                    if not url or url in seen_urls:
                        continue
                    ext_raw = str(item.get("ext") or Path(str(item.get("name") or "")).suffix).lstrip(".").lower()
                    ext = f".{ext_raw}" if ext_raw else ""
                    if ext not in _TEXT_SUB_EXTS:
                        continue
                    sub_name = str(item.get("name") or "")
                    langs = item.get("languages") or []
                    lang_text = " ".join(str(x) for x in langs) if isinstance(langs, list) else str(langs)
                    extra_name = str(item.get("extra_name") or "")
                    duration_ms = int(item.get("duration") or 0)
                    item_cid = str(item.get("cid") or "").upper()
                    cid_match = bool(cid and item_cid and item_cid == cid)

                    if not _xunlei_language_ok(lang_text, sub_name):
                        continue
                    # 严格过滤剧集/电影错配：剧集必须命中季集或精确 CID/时长
                    if is_tv and episode:
                        ep_ok = _episode_compatible(sub_name, episode, allow_season_pack=False)
                        dur_ok = _duration_close(probe.duration_seconds, duration_ms, tolerance_sec=45)
                        if not cid_match and not ep_ok:
                            if not dur_ok or parse_episode(sub_name) is not None:
                                continue
                    elif not is_tv and probe.duration_seconds and duration_ms > 600_000:
                        # 电影如果双方时长都知道且差距超过 20 分钟，大概率不是同一部/同一剪辑版
                        if abs(probe.duration_seconds - duration_ms / 1000.0) > 1200:
                            continue

                    score = 50.0
                    if cid_match:
                        score += 60.0
                    raw_score = float(item.get("score") or 0)
                    if raw_score > 0:
                        score += min(raw_score, 20.0)
                    if probe.duration_seconds and duration_ms > 300_000:
                        diff = abs(probe.duration_seconds - duration_ms / 1000.0)
                        if diff <= 30:
                            score += 25.0
                        elif diff <= 120:
                            score += 12.0
                    score += _score_meta(
                        f"{sub_name} {lang_text} {extra_name}",
                        src_name=src_name,
                        prefer_bilingual=self.config.subtitles.prefer_bilingual,
                        ext=ext,
                    )
                    seen_urls.add(url)
                    candidates.append(
                        SubtitleCandidate(
                            provider="迅雷字幕",
                            url=url,
                            ext=ext,
                            name=sub_name or f"xunlei{ext}",
                            score=score,
                            duration_ms=duration_ms,
                        )
                    )
                if any(c.score >= 85 for c in candidates):
                    break
        return candidates

    # ---- Download + Extract + Validate UTF-8 Chinese Subtitle ----

    def _fetch_subtitle_text(
        self,
        cand: SubtitleCandidate,
        *,
        episode: tuple[int, int] | None,
    ) -> tuple[str, str] | None:
        raw_url = cand.url
        if cand.provider == "OpenSubtitles" and cand.file_id:
            raw_url = self._resolve_opensubtitles_link(cand.file_id)
            if not raw_url:
                return None

        use_proxy = cand.provider != "迅雷字幕"
        try:
            with self._client(use_proxy=use_proxy, timeout=20) as client:
                resp = client.get(raw_url)
                if resp.status_code != 200:
                    return None
                data = resp.content
        except httpx.HTTPError as exc:
            log.debug("下载字幕失败 %s: %s", raw_url[:80], exc)
            return None

        if len(data) < _MIN_SUB_BYTES or len(data) > _MAX_SUB_BYTES:
            return None

        # 如果是 ZIP 压缩包（常见于 Assrt），直接在内存中解压挑选最佳中文 .ass/.srt
        if cand.is_archive or data[:4] == b"PK\x03\x04":
            extracted = _extract_best_from_zip(
                data,
                episode=episode,
                prefer_bilingual=self.config.subtitles.prefer_bilingual,
            )
            if extracted is None:
                return None
            ext, sub_bytes = extracted
        else:
            ext = cand.ext if cand.ext in _TEXT_SUB_EXTS else _guess_sub_ext(data)
            sub_bytes = data

        if ext not in _TEXT_SUB_EXTS:
            return None
        decoded = _decode_subtitle_bytes(sub_bytes)
        if not decoded or not _is_valid_chinese_subtitle(decoded, ext):
            return None
        return ext, decoded

    def _resolve_opensubtitles_link(self, file_id: int) -> str:
        headers = {
            "Api-Key": self.config.subtitles.opensubtitles_api_key,
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": self.config.http.user_agent,
        }
        try:
            with self._client(use_proxy=True, timeout=15) as client:
                resp = client.post(f"{_OPENSUBTITLES_URL}/download", json={"file_id": file_id}, headers=headers)
                if resp.status_code != 200:
                    return ""
                data = resp.json()
                return str(data.get("link") or "").strip() if isinstance(data, dict) else ""
        except (httpx.HTTPError, ValueError):
            return ""

    def _client(self, *, use_proxy: bool, timeout: float) -> httpx.Client:
        proxy = (self.config.http.proxy or self.config.telegram.proxy or None) if use_proxy else None
        return httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            trust_env=False,
            proxy=None if self._transport is not None else proxy,
            transport=self._transport,
            headers={"User-Agent": self.config.http.user_agent},
        )


def xunlei_cid(path: Path) -> str:
    """迅雷字幕库标准 60KB 抽样 SHA1 CID 算法。"""
    try:
        size = path.stat().st_size
        if size <= 0:
            return ""
        sha1 = hashlib.sha1()
        with path.open("rb") as fh:
            if size < 0xF000:
                sha1.update(fh.read())
            else:
                sha1.update(fh.read(0x5000))
                fh.seek(size // 3)
                sha1.update(fh.read(0x5000))
                fh.seek(size - 0x5000)
                sha1.update(fh.read(0x5000))
        return sha1.hexdigest().upper()
    except OSError:
        return ""


def opensubtitles_hash(path: Path) -> str:
    """OpenSubtitles 标准 64-bit moviehash（文件大小 + 首尾各 64KB 校验和）。"""
    try:
        size = path.stat().st_size
        if size < 131072:
            return ""
        total = size
        with path.open("rb") as fh:
            for offset in (0, size - 65536):
                fh.seek(offset)
                chunk = fh.read(65536)
                for (val,) in struct.iter_unpack("<Q", chunk):
                    total = (total + val) & 0xFFFFFFFFFFFFFFFF
        return f"{total:016x}"
    except (OSError, struct.error):
        return ""


def _target_subtitle_path(video_path: Path, ext: str) -> Path:
    return video_path.with_name(f"{video_path.stem}.zh{ext}")


def _atomic_write_utf8(dest: Path, content: str) -> None:
    tmp = dest.with_name(dest.name + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    tmp.replace(dest)


_NON_ALNUM_CJK_RE = re.compile(r"[^a-z0-9\u4e00-\u9fff]+")
_FILTER_S_E_RE = re.compile(r"(?i)(?<![a-z0-9])s(\d{1,2})\s*e(\d{1,3})(?![0-9])")
_FILTER_CN_SEASON_RE = re.compile(r"第\s*([一二三四五六七八九十百零\d]+)\s*季")
_FILTER_CN_EP_RE = re.compile(r"第\s*([一二三四五六七八九十百零\d]+)\s*[集话]")
_FILTER_EN_SEASON_RE = re.compile(r"(?i)(?<![a-z0-9])(?:season\s*(\d{1,2})|s(\d{1,2}))(?![a-z0-9])")
_FILTER_EN_EP_RE = re.compile(r"(?i)(?<![a-z0-9])(?:ep?|episode)\s*(\d{1,3})(?![a-z0-9])")
_CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def _parse_cn_or_int(raw: str) -> int | None:
    text = raw.strip()
    if text.isdigit():
        return int(text)
    if not text:
        return None
    if text == "十":
        return 10
    if "十" in text:
        left, _, right = text.partition("十")
        tens = _CN_DIGITS.get(left, 1) if left else 1
        ones = _CN_DIGITS.get(right, 0) if right else 0
        return tens * 10 + ones
    if len(text) == 1 and text in _CN_DIGITS:
        return _CN_DIGITS[text]
    return None


def _normalize_fuzzy(text: str) -> str:
    nfkc = unicodedata.normalize("NFKC", text).lower()
    return _NON_ALNUM_CJK_RE.sub("", nfkc)


def _is_subsequence(needle: str, haystack: str) -> bool:
    it = iter(haystack)
    return all(ch in it for ch in needle)


def _extract_filter_parts(query_filter: str) -> tuple[list[str], int | None, int | None]:
    text = unicodedata.normalize("NFKC", query_filter).strip()
    season: int | None = None
    episode: int | None = None

    m = _FILTER_S_E_RE.search(text)
    if m:
        season, episode = int(m.group(1)), int(m.group(2))
        text = _FILTER_S_E_RE.sub(" ", text)

    if season is None:
        m = _FILTER_CN_SEASON_RE.search(text)
        if m:
            parsed = _parse_cn_or_int(m.group(1))
            if parsed is not None:
                season = parsed
                text = _FILTER_CN_SEASON_RE.sub(" ", text)

    if season is None:
        m = _FILTER_EN_SEASON_RE.search(text)
        if m:
            season = int(m.group(1) or m.group(2))
            text = _FILTER_EN_SEASON_RE.sub(" ", text)

    if episode is None:
        m = _FILTER_CN_EP_RE.search(text)
        if m:
            parsed = _parse_cn_or_int(m.group(1))
            if parsed is not None:
                episode = parsed
                text = _FILTER_CN_EP_RE.sub(" ", text)

    if episode is None:
        m = _FILTER_EN_EP_RE.search(text)
        if m:
            episode = int(m.group(1))
            text = _FILTER_EN_EP_RE.sub(" ", text)

    tokens = [_normalize_fuzzy(tok) for tok in re.split(r"[\s/\\|,:：·・•_\-]+", text) if tok.strip()]
    tokens = [tok for tok in tokens if tok]
    return tokens, season, episode


def _matches_season_ep(rel_lower: str, season: int | None, episode: int | None) -> bool:
    if season is not None:
        s_re = rf"(?<![0-9])(?:season\s*0?{season}|s0?{season}(?=e\d|[^a-z0-9]|$)|第\s*0?{season}\s*季)(?![0-9])"
        if not re.search(s_re, rel_lower):
            return False
    if episode is not None:
        e_re = rf"(?<![0-9])(?:e0?{episode}|ep\s*0?{episode}|第\s*0?{episode}\s*[集话])(?![0-9])"
        if not re.search(e_re, rel_lower):
            return False
    return True


def _title_norm_for_path(rel: Path) -> str:
    top = rel.parts[0] if len(rel.parts) > 1 else rel.stem
    stripped = re.sub(r"[\(（]?(?:19|20)\d{2}[\)）]?", "", top)
    return _normalize_fuzzy(stripped)


def _scan_library_videos(root: Path, *, query_filter: str = "") -> list[Path]:
    all_videos: list[tuple[Path, Path]] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        suffix = path.suffix.lower()
        if suffix not in VIDEO_SUFFIXES or suffix in DISC_IMAGE_SUFFIXES:
            continue
        if is_in_disc_folder(path):
            continue
        all_videos.append((path, path.relative_to(root)))

    raw_query = query_filter.strip()
    if not raw_query:
        return [path for path, _rel in all_videos]

    tokens, season, episode = _extract_filter_parts(raw_query)
    full_norm = "".join(tokens)

    # 第一轮：忽略标点/中点/全半角/空格，支持多关键词 AND + 中英文季集别名（如「哈利波特」「一级方程式第4季」「f1 狂飙」）
    tier1: list[Path] = []
    for path, rel in all_videos:
        rel_str = str(rel)
        rel_lower = unicodedata.normalize("NFKC", rel_str).lower()
        if not _matches_season_ep(rel_lower, season, episode):
            continue
        rel_norm = _normalize_fuzzy(rel_str)
        if not tokens or all(tok in rel_norm for tok in tokens):
            tier1.append(path)
    if tier1:
        return tier1

    if not full_norm:
        return []

    # 第二轮模糊兜底：仅当第一轮无命中时，对片名目录执行有序子序列（如「一级争胜」→「一级方程式：疾速争胜」）与拼写容错匹配
    scored: list[tuple[float, Path]] = []
    min_subseq_len = 2 if has_cjk(full_norm) else 3
    for path, rel in all_videos:
        rel_str = str(rel)
        rel_lower = unicodedata.normalize("NFKC", rel_str).lower()
        if not _matches_season_ep(rel_lower, season, episode):
            continue
        title_norm = _title_norm_for_path(rel)
        stem_norm = _normalize_fuzzy(rel.stem)
        candidates_norm = [c for c in (title_norm, stem_norm) if c]
        if not candidates_norm:
            continue

        best_score = 0.0
        for cand in candidates_norm:
            if len(full_norm) >= min_subseq_len and _is_subsequence(full_norm, cand):
                coverage = len(full_norm) / max(len(cand), 1)
                best_score = max(best_score, 0.8 + 0.2 * coverage)
            if len(full_norm) >= 3:
                ratio = difflib.SequenceMatcher(None, full_norm, cand).ratio()
                if ratio >= 0.65:
                    best_score = max(best_score, ratio)
        if best_score > 0:
            scored.append((best_score, path))

    if not scored:
        return []
    top_score = max(score for score, _ in scored)
    cutoff = max(0.65, top_score - 0.10)
    return [path for score, path in scored if score >= cutoff]


def _infer_title_year(video_path: Path, src_name: str) -> tuple[str, int | None]:
    if src_name:
        title, year = parse_release(src_name)
        if title:
            return title, year
    # 媒体库路径形如 <root>/盗梦空间 (2010)/盗梦空间 (2010).mkv 或 <root>/哈利·波特 (2026)/Season 1/哈利·波特 S01E01.mkv
    for candidate in (video_path.parent.name, video_path.parent.parent.name, video_path.stem):
        cleaned = candidate.strip()
        if not cleaned or re.fullmatch(r"(?i)(?:season\s*\d+|第\s*\d+\s*季|s\d{1,2})", cleaned):
            continue
        m = _YEAR_RE.search(cleaned)
        year = int(m.group(1)) if m else None
        title = re.sub(r"\s*[\(（]?(?:19|20)\d{2}[\)）]?\s*", " ", cleaned).strip()
        title = re.sub(r"(?i)\bS\d{1,2}E\d{1,3}\b", "", title).strip(" -_")
        if title:
            return title, year
    return parse_release(video_path.stem)


def _subtitle_queries(src_name: str, title: str, year: int | None, episode: tuple[int, int] | None) -> list[tuple[str, bool]]:
    out: list[tuple[str, bool]] = []
    seen: set[str] = set()

    def add(q: str, is_file: bool) -> None:
        cleaned = re.sub(r"\s+", " ", q).strip()
        if cleaned and cleaned.lower() not in seen:
            seen.add(cleaned.lower())
            out.append((cleaned, is_file))

    if src_name:
        add(Path(src_name).stem, True)
    if title and episode:
        add(f"{title} S{episode[0]:02d}E{episode[1]:02d}", False)
    elif title and year:
        add(f"{title} {year}", False)
    elif title:
        add(title, False)
    return out


def _xunlei_queries(src_name: str, title: str, year: int | None, episode: tuple[int, int] | None) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()

    def add(q: str) -> None:
        cleaned = q.strip()
        if cleaned and cleaned.lower() not in seen:
            seen.add(cleaned.lower())
            out.append(cleaned)

    if src_name:
        add(src_name)
    if title and episode:
        add(f"{title} S{episode[0]:02d}E{episode[1]:02d}")
    elif title and year:
        add(f"{title} {year}")
    elif title:
        add(title)
    return out


def _looks_chinese_meta(text: str) -> bool:
    if has_cjk(text):
        return True
    if _SIMPLIFIED_RE.search(text) or _TRADITIONAL_RE.search(text) or _BILINGUAL_RE.search(text):
        return True
    return False


def _xunlei_language_ok(lang_text: str, sub_name: str) -> bool:
    combined = f"{lang_text} {sub_name}"
    if any(tok in combined for tok in ("简体", "繁体", "繁體", "双语", "雙語", "中文", "中英", "简英", "繁英")):
        return True
    if _SIMPLIFIED_RE.search(combined) or _TRADITIONAL_RE.search(combined) or _BILINGUAL_RE.search(combined):
        return True
    if "默认" in lang_text or not lang_text.strip():
        return not bool(_NON_ZH_ONLY_RE.search(sub_name))
    return False


def _episode_compatible(name: str, target: tuple[int, int], *, allow_season_pack: bool) -> bool:
    parsed = parse_episode(name)
    if parsed is not None:
        return parsed == target
    if allow_season_pack:
        season_match = re.search(rf"(?i)(?:\bS0?{target[0]}\b|Season\s*0?{target[0]}\b|第\s*{target[0]}\s*季)", name)
        return bool(season_match)
    return False


def _duration_close(video_sec: float | None, sub_ms: int, *, tolerance_sec: float) -> bool:
    if not video_sec or video_sec < 300 or sub_ms < 300_000:
        return False
    return abs(video_sec - sub_ms / 1000.0) <= tolerance_sec


def _score_meta(meta: str, *, src_name: str, prefer_bilingual: bool, ext: str) -> float:
    score = 0.0
    if prefer_bilingual and _BILINGUAL_RE.search(meta):
        score += 18.0
    if _SIMPLIFIED_RE.search(meta):
        score += 14.0
    elif _TRADITIONAL_RE.search(meta):
        score += 6.0
    ext_lower = ext.lower().lstrip(".")
    if ext_lower == "ass":
        score += 5.0
    elif ext_lower == "srt":
        score += 3.0
    # 与原始发布名关键词重叠加分（分辨率、片源、字幕/压制组）
    src_tokens = {tok.lower() for tok in _RELEASE_TOKEN_RE.findall(src_name)}
    meta_tokens = {tok.lower() for tok in _RELEASE_TOKEN_RE.findall(meta)}
    overlap = len(src_tokens.intersection(meta_tokens))
    score += min(overlap * 4.0, 20.0)
    return score


def _extract_best_from_zip(
    data: bytes,
    *,
    episode: tuple[int, int] | None,
    prefer_bilingual: bool,
) -> tuple[str, bytes] | None:
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        return None
    best: tuple[float, str, bytes] | None = None
    with zf:
        for info in zf.infolist():
            if info.is_dir() or info.file_size < _MIN_SUB_BYTES or info.file_size > _MAX_SUB_BYTES:
                continue
            name = info.filename
            if "__MACOSX" in name:
                continue
            ext = Path(name).suffix.lower()
            if ext not in _TEXT_SUB_EXTS:
                continue
            if episode is not None:
                ep = parse_episode(name)
                if ep is not None and ep != episode:
                    continue
            score = _score_meta(name, src_name="", prefer_bilingual=prefer_bilingual, ext=ext)
            if episode is not None and parse_episode(name) == episode:
                score += 40.0
            try:
                content = zf.read(info)
            except (OSError, zipfile.BadZipFile):
                continue
            if best is None or score > best[0]:
                best = (score, ext, content)
    return (best[1], best[2]) if best is not None else None


def _guess_sub_ext(data: bytes) -> str:
    head = data[:512].decode("utf-8", errors="ignore")
    if "[Script Info]" in head or "[Events]" in head:
        return ".ass"
    if head.lstrip("\ufeff \r\n").upper().startswith("WEBVTT"):
        return ".vtt"
    if "-->" in head:
        return ".srt"
    return ""


def _decode_subtitle_bytes(data: bytes) -> str:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            text = data.decode("utf-16")
            if text.strip():
                return text.lstrip("\ufeff")
        except UnicodeDecodeError:
            pass
    for enc in ("utf-8-sig", "utf-8", "gb18030", "big5"):
        try:
            text = data.decode(enc)
            if text.strip():
                return text.lstrip("\ufeff")
        except UnicodeDecodeError:
            continue
    return ""


def _is_valid_chinese_subtitle(text: str, ext: str) -> bool:
    if ext in {".srt", ".vtt"}:
        if "-->" not in text:
            return False
    elif ext in {".ass", ".ssa"}:
        if "[Events]" not in text and "Dialogue:" not in text:
            return False
    cjk_count = sum(1 for ch in text[:50000] if "\u4e00" <= ch <= "\u9fff")
    return cjk_count >= 10
