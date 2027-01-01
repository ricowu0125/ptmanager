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
_YEAR_RANGE = re.compile(r"(?:19|20)\d{2}\s*[-~～]\s*(?:19|20)\d{2}")
_COLLECTION_HINT = re.compile(
    r"(?i)(?:\b(?:trilogy|quadrilogy|pentalogy|hexalogy|anthology|collection|box[\s._-]?set|saga|pack)\b|"
    r"合集|三部曲|四部曲|五部曲|全集|系列|典藏)"
)
_EXTRA_DIR_NAMES = frozenset(
    {
        "extra",
        "extras",
        "featurette",
        "featurettes",
        "bonus",
        "special",
        "specials",
        "deleted scenes",
        "trailer",
        "trailers",
        "sample",
        "samples",
        "sp",
        "花絮",
        "特典",
        "预告",
    }
)
_EXTRA_FILE_HINT = re.compile(r"(?i)(?:\b(?:sample|trailer|teaser|featurette|bonus|deleted|interview|behind[\s._-]?the[\s._-]?scenes)\b|花絮|特典|预告)")
_SPLIT_PART_TAIL = re.compile(r"(?i)\s*(?:cd|disc|disk)\s*\d+$")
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


def looks_like_movie_collection(name: str) -> bool:
    return bool(_COLLECTION_HINT.search(name) or _YEAR_RANGE.search(name))


def split_movie_pack(
    release_name: str,
    files: list[tuple[Path, str, int]],
) -> list[tuple[str, list[tuple[Path, str, int]]]] | None:
    """将多部电影合集/三部曲任务按单部影片拆分；普通单电影、剧集或单原盘返回 None。"""
    rels = [rel for _, rel, _ in files]
    if looks_like_tv(rels, release_name):
        return None
    video_files = [item for item in files if Path(item[1]).suffix.lower() in VIDEO_SUFFIXES]
    if len(video_files) < 2:
        return None

    collection_hint = looks_like_movie_collection(release_name)

    # 策略 A：子目录分片（如 Trilogy/Movie.I.2002/xxx.mkv, Trilogy/Movie.II.2003/xxx.mkv 或多 BDMV 子目录）
    parts_list = [Path(rel).parts for _, rel, _ in files]
    top_names = {parts[0] for parts in parts_list if parts}
    strip_root = len(top_names) == 1 and all(len(parts) >= 2 for parts in parts_list)
    by_subdir: dict[str, list[tuple[Path, str, int]]] = {}
    loose_files: list[tuple[Path, str, int]] = []
    for item, parts in zip(files, parts_list):
        rem = parts[1:] if strip_root else parts
        if len(rem) >= 2:
            by_subdir.setdefault(rem[0], []).append(item)
        else:
            loose_files.append(item)

    sub_groups: list[tuple[str, list[tuple[Path, str, int]], tuple[str, int | None]]] = []
    for subdir, group in by_subdir.items():
        lowered = subdir.strip().lower()
        if lowered in DISC_FOLDER_DIRS or lowered in _EXTRA_DIR_NAMES:
            continue
        group_videos = [item for item in group if Path(item[1]).suffix.lower() in VIDEO_SUFFIXES]
        if not group_videos:
            continue
        rep_name = subdir
        t, y = parse_release(rep_name)
        if y is None:
            largest_video = max(group_videos, key=lambda item: item[2] or _size_hint(item[0]))
            vt, vy = parse_release(Path(largest_video[1]).name)
            if vy is not None:
                rep_name, t, y = Path(largest_video[1]).name, vt, vy
        key = (_movie_key(t), y)
        sub_groups.append((rep_name, group, key))

    if len(sub_groups) >= 2 and not any(Path(item[1]).suffix.lower() in VIDEO_SUFFIXES for item in loose_files):
        distinct_keys = {key for _, _, key in sub_groups if key[0]}
        with_years = sum(1 for _, _, (_, y) in sub_groups if y is not None)
        if len(distinct_keys) >= 2 and len(distinct_keys) == len(sub_groups) and (with_years >= 2 or collection_hint):
            return [(rep_name, group) for rep_name, group, _ in sub_groups]

    # 策略 B：扁平合集目录（同一目录下直接放多部不同电影文件，如 Movie.I.2002.mkv / Movie.II.2003.mkv）
    if is_disc_folder(rels):
        return None
    max_size = max((item[2] or _size_hint(item[0])) for item in video_files)
    feature_videos: list[tuple[tuple[Path, str, int], tuple[str, int | None]]] = []
    for item in video_files:
        fname = Path(item[1]).name
        if _EXTRA_FILE_HINT.search(fname):
            continue
        sz = item[2] or _size_hint(item[0])
        if max_size > 0 and sz > 0 and sz < max_size * 0.15:
            continue
        t, y = parse_release(fname)
        feature_videos.append((item, (_movie_key(t), y)))

    if len(feature_videos) < 2:
        return None
    distinct_flat = {key for _, key in feature_videos if key[0]}
    all_have_year = all(y is not None for _, (_, y) in feature_videos)
    if len(distinct_flat) != len(feature_videos) or not (all_have_year or collection_hint):
        return None

    subtitles = [item for item in files if Path(item[1]).suffix.lower() in SUBTITLE_SUFFIXES]
    assigned_subs: set[int] = set()
    flat_groups: list[tuple[str, list[tuple[Path, str, int]]]] = []
    for item, _key in feature_videos:
        v_path = Path(item[1])
        v_parent = v_path.parent
        v_stem = v_path.stem.lower()
        group = [item]
        for s_idx, sub in enumerate(subtitles):
            if s_idx in assigned_subs:
                continue
            s_path = Path(sub[1])
            if s_path.parent == v_parent and s_path.stem.lower().startswith(v_stem):
                group.append(sub)
                assigned_subs.add(s_idx)
        flat_groups.append((v_path.name, group))
    return flat_groups


def _movie_key(title: str) -> str:
    cleaned = _SPLIT_PART_TAIL.sub("", title.strip()).strip()
    return re.sub(r"\s+", " ", cleaned).lower()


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
