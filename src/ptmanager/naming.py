from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

VIDEO_SUFFIXES = frozenset(
    {
        # Matroska / WebM
        ".mkv",
        ".webm",
        # ISO BMFF / QuickTime / Flash HD
        ".mp4",
        ".m4v",
        ".mov",
        ".3gp",
        ".3g2",
        ".f4v",
        # MPEG Transport / Program Streams (HDTV / Blu-ray / DVD)
        ".ts",
        ".m2ts",
        ".mts",
        ".tp",
        ".trp",
        ".mpg",
        ".mpeg",
        ".mpe",
        ".m2v",
        ".mpv",
        ".vob",
        # RIFF / AVI / DivX
        ".avi",
        ".divx",
        # Windows Media / RealMedia / Flash / Ogg
        ".wmv",
        ".asf",
        ".rmvb",
        ".rm",
        ".flv",
        ".ogv",
        ".ogm",
        # Disc Images
        ".iso",
    }
)
DISC_IMAGE_SUFFIXES = frozenset({".iso"})
SUBTITLE_SUFFIXES = frozenset({".srt", ".ass", ".ssa", ".vtt", ".sub", ".sup", ".idx", ".mks", ".smi"})
TEXT_SUBTITLE_SUFFIXES = frozenset({".srt", ".ass", ".ssa", ".vtt"})
DISC_FOLDER_DIRS = frozenset({"bdmv", "certificate", "video_ts", "audio_ts"})

_JUNK = re.compile(
    r"(?i)\b(?:2160p|1080p|720p|480p|576p|4k|8k|uhd|hdr10?\+?|dolby|atmos|truehd|"
    r"dts(?:-hd)?|aac|ac3|eac3|x264|x265|h\.?264|h\.?265|hevc|avc|"
    r"blu-?ray|bdrip|brrip|web-?dl|webrip|hdtv|dvdrip|remux|proper|repack|"
    r"extended|unrated|remastered|10bit|8bit|flac|opus|complete|season|"
    r"内封|外挂|国语|粤语|中字|中英|字幕|高清|蓝光|特效)\b"
)
_EPISODE = re.compile(r"(?i)[Ss](\d{1,2})[ ._-]*[Ee](\d{1,3})")
_X_EPISODE = re.compile(r"(?<!\d)(\d{1,2})[xX](\d{2})(?!\d)")
_SEASON_ONLY = re.compile(r"(?i)\b[Ss]\d{1,2}(?:-[Ss]?\d{1,2})?\b")
_CN_SEASON = re.compile(r"第\s*(\d{1,2})\s*季")
_CN_SEASON_WORDS = re.compile(r"第\s*[一二三四五六七八九十百零\d]+\s*季")
_CN_EPISODE = re.compile(r"第\s*(\d{1,3})\s*[集话]")
_EN_SEASON = re.compile(r"(?i)Season\s*(\d{1,2})")
_YEAR = re.compile(r"(?:19|20)\d{2}")
_INVALID = re.compile(r'[<>:"/\\|?*\x00]')
_BDMV_DIRS = {"bdmv", "certificate"}
_DVD_DIRS = {"video_ts", "audio_ts"}


@dataclass(frozen=True)
class PlannedLink:
    src: Path
    dest: Path


def has_cjk(text: str) -> bool:
    return any("\u4e00" <= char <= "\u9fff" for char in text)


def parse_release(name: str) -> tuple[str, int | None]:
    # 先去掉末尾视频扩展名，避免无年份剧集把 mkv/mp4 留在标题里
    if Path(name).suffix.lower() in VIDEO_SUFFIXES:
        name = Path(name).stem
    text = name.replace(".", " ").replace("_", " ")
    text = re.sub(r"[\[\]【】()（）]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    match = _YEAR.search(text)
    year = int(match.group()) if match else None
    head = text[: match.start()] if match else text
    # 无年份时，直接从季集/分辨率标记截断，避免把 AMZN/WEB-DL/DDP5.1/FLUX 带进 TMDB 搜索词
    if year is None:
        cut_positions = [
            m.start()
            for pat in (_EPISODE, _X_EPISODE, _SEASON_ONLY, _EN_SEASON, _JUNK)
            if (m := pat.search(head)) is not None and m.start() > 0
        ]
        if cut_positions:
            head = head[: min(cut_positions)]
    head = _EPISODE.sub(" ", head)
    head = _X_EPISODE.sub(" ", head)
    head = _SEASON_ONLY.sub(" ", head)
    head = _CN_SEASON_WORDS.sub(" ", head)
    head = _CN_EPISODE.sub(" ", head)
    head = _EN_SEASON.sub(" ", head)
    head = _JUNK.sub(" ", head)
    head = re.sub(r"\s+", " ", head).strip(" -")
    return head or text, year


def search_queries(name: str) -> tuple[list[str], int | None]:
    primary, year = parse_release(name)
    candidates: list[str] = []

    def add(value: str) -> None:
        cleaned = re.sub(r"\s+", " ", value).strip(" -")
        if cleaned and cleaned not in candidates:
            candidates.append(cleaned)

    add(primary)
    if has_cjk(primary) and re.search(r"[A-Za-z]", primary):
        cjk_part = re.sub(r"[A-Za-z]+", " ", primary)
        cjk_part = re.sub(r"\s+", " ", cjk_part).strip(" -")
        en_part = re.sub(r"[\u4e00-\u9fff·：:，,]+", " ", primary)
        en_part = re.sub(r"\s+", " ", en_part).strip(" -")
        if has_cjk(cjk_part):
            add(cjk_part)
            stripped_num = re.sub(r"\s*\d+$", "", cjk_part).strip()
            if has_cjk(stripped_num):
                add(stripped_num)
        if re.search(r"[A-Za-z]{2,}", en_part):
            add(en_part)
            trimmed_en = re.sub(r"^\d+\s+", "", en_part).strip()
            if re.search(r"[A-Za-z]{2,}", trimmed_en):
                add(trimmed_en)
    return candidates, year


def parse_episode(rel: str) -> tuple[int, int] | None:
    match = _EPISODE.search(rel)
    if match:
        return int(match.group(1)), int(match.group(2))
    match = _X_EPISODE.search(rel)
    if match:
        return int(match.group(1)), int(match.group(2))
    season_match = _CN_SEASON.search(rel) or _EN_SEASON.search(rel)
    season = int(season_match.group(1)) if season_match else None
    episode_match = _CN_EPISODE.search(rel)
    if episode_match:
        return season or 1, int(episode_match.group(1))
    return None


def folder_name(title: str, year: int | None) -> str:
    title = sanitize_name(title)
    if year:
        return f"{title} ({year})"
    return title


def sanitize_name(name: str) -> str:
    cleaned = _INVALID.sub(" ", name)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    return cleaned or "未命名"


def looks_like_tv(paths: list[str], release_name: str = "") -> bool:
    if any(parse_episode(path) for path in paths):
        return True
    if release_name and (
        _SEASON_ONLY.search(release_name)
        or _CN_SEASON_WORDS.search(release_name)
        or _EN_SEASON.search(release_name)
    ):
        return True
    return False


def is_bdmv(rels: list[str]) -> bool:
    return any("bdmv" in {part.lower() for part in Path(rel).parts} for rel in rels)


def is_dvd(rels: list[str]) -> bool:
    return any("video_ts" in {part.lower() for part in Path(rel).parts} for rel in rels)


def is_disc_folder(rels: list[str]) -> bool:
    """判断任务是否为蓝光 BDMV 或 DVD VIDEO_TS 原盘目录结构。"""
    return is_bdmv(rels) or is_dvd(rels)


def is_in_disc_folder(path: Path | str) -> bool:
    return any(part.lower() in DISC_FOLDER_DIRS for part in Path(path).parts)


def plan_layout(
    root: Path,
    *,
    kind: str,
    title: str,
    year: int | None,
    files: list[tuple[Path, str]],
) -> list[PlannedLink] | str:
    """files 是 (本地路径, 原始相对路径)。返回链接计划，或一条失败原因。"""
    show = sanitize_name(title)
    folder = root / folder_name(show, year)
    rels = [rel for _, rel in files]
    if is_bdmv(rels):
        return _plan_disc(folder, files, _BDMV_DIRS, "原盘目录缺少 BDMV 文件")
    if is_dvd(rels):
        return _plan_disc(folder, files, _DVD_DIRS, "原盘目录缺少 VIDEO_TS 文件")
    videos = [(src, rel) for src, rel in files if Path(rel).suffix.lower() in VIDEO_SUFFIXES]
    if not videos:
        return "没有可硬链接的视频文件"
    if kind == "tv":
        return _plan_tv(folder, show, videos, files)
    return _plan_movie(folder, videos, files)


def _plan_disc(
    folder: Path,
    files: list[tuple[Path, str]],
    anchor_dirs: set[str],
    empty_error: str,
) -> list[PlannedLink] | str:
    links: list[PlannedLink] = []
    for src, rel in files:
        parts = Path(rel).parts
        lowered = [part.lower() for part in parts]
        anchor = next((idx for idx, part in enumerate(lowered) if part in anchor_dirs), None)
        if anchor is None:
            continue
        subparts = parts[anchor:]
        links.append(PlannedLink(src, folder.joinpath(*subparts)))
    if not links:
        return empty_error
    return links


def _plan_movie(
    folder: Path,
    videos: list[tuple[Path, str]],
    files: list[tuple[Path, str]],
) -> list[PlannedLink]:
    ordered = sorted(videos, key=lambda item: item[0].name)
    largest = max(videos, key=lambda item: _size_hint(item[0]))
    links: list[PlannedLink] = []
    used: set[str] = set()
    for src, rel in ordered:
        suffix = Path(rel).suffix.lower()
        if src == largest[0] and rel == largest[1]:
            name = f"{folder.name}{suffix}"
        else:
            name = _unique(sanitize_name(Path(rel).stem) + suffix, used)
        used.add(name.lower())
        links.append(PlannedLink(src, folder / name))
    links.extend(_subtitles(folder, files, links))
    return links


def _plan_tv(
    folder: Path,
    show: str,
    videos: list[tuple[Path, str]],
    files: list[tuple[Path, str]],
) -> list[PlannedLink] | str:
    links: list[PlannedLink] = []
    used: set[str] = set()
    for src, rel in videos:
        episode = parse_episode(rel)
        if episode is None:
            return f"剧集文件认不出季集：{rel}"
        season, number = episode
        name = f"{show} S{season:02d}E{number:02d}{Path(rel).suffix.lower()}"
        if name.lower() in used:
            return f"季集重复：{name}"
        used.add(name.lower())
        links.append(PlannedLink(src, _season_dir(folder, season) / name))
    links.extend(_subtitles(folder, files, links))
    return links


def _season_dir(folder: Path, season: int) -> Path:
    preferred = folder / f"第 {season} 季"
    if preferred.is_dir():
        return preferred
    for alias in (f"Season {season}", f"Season {season:02d}", f"S{season:02d}"):
        candidate = folder / alias
        if candidate.is_dir():
            return candidate
    return preferred


def _subtitles(
    folder: Path,
    files: list[tuple[Path, str]],
    videos: list[PlannedLink],
) -> list[PlannedLink]:
    by_episode: dict[tuple[int, int], PlannedLink] = {}
    for item in videos:
        episode = parse_episode(item.dest.name) or parse_episode(item.src.name)
        if episode and episode not in by_episode:
            by_episode[episode] = item
    extra: list[PlannedLink] = []
    for src, rel in files:
        if Path(rel).suffix.lower() not in SUBTITLE_SUFFIXES:
            continue
        episode = parse_episode(rel)
        target = by_episode.get(episode) if episode else None
        if target is None and len(videos) == 1:
            target = videos[0]
        if target is None:
            continue
        suffix = Path(rel).suffix.lower()
        dest = target.dest.with_suffix(suffix)
        taken = {item.dest for item in extra}
        index = 2
        while dest in taken:
            dest = target.dest.with_name(f"{target.dest.stem}.{index}{suffix}")
            index += 1
        extra.append(PlannedLink(src, dest))
    return extra


def _unique(name: str, used: set[str]) -> str:
    if name.lower() not in used:
        return name
    stem = Path(name).stem
    suffix = Path(name).suffix
    index = 2
    while f"{stem}-{index}{suffix}".lower() in used:
        index += 1
    return f"{stem}-{index}{suffix}"


def _size_hint(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0
