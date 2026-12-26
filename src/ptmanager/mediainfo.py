from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
import struct

from ptmanager.naming import SUBTITLE_SUFFIXES, has_cjk

_CHINESE_LANG_CODES = {"chi", "zho", "zh", "cmn", "yue", "chs", "cht"}
_CHINESE_NAME_HINTS = re.compile(
    r"(?i)(?:中文|简体|繁体|繁體|简中|繁中|简英|繁英|中英|双语|雙語|国语|國語|粤语|粵語|中字|"
    r"\b(?:chs|cht|sc|tc|zh|zh-cn|zh-tw|zh-hans|zh-hant|chinese|mandarin|cantonese)\b)"
)
_NON_CHINESE_SUB_SUFFIX = re.compile(r"(?i)\.(?:en|eng|english|jp|jpn|ja|ko|kor|fr|fre|de|ger|es|spa)$")
_CHINESE_SUB_SUFFIX = re.compile(r"(?i)(?:\.|_|-)(?:zh|zh-cn|zh-tw|zh-hans|zh-hant|chs|cht|cn|sc|tc|chi|zho|简|繁|中)")


@dataclass(frozen=True)
class SubtitleTrack:
    language: str = ""
    name: str = ""
    codec: str = ""

    @property
    def is_chinese(self) -> bool:
        lang = self.language.strip().lower()
        if lang in _CHINESE_LANG_CODES or lang.startswith(("zh-", "zh_")):
            return True
        return bool(self.name and _CHINESE_NAME_HINTS.search(self.name))


@dataclass(frozen=True)
class MediaProbe:
    duration_seconds: float | None = None
    subtitle_tracks: tuple[SubtitleTrack, ...] = ()

    @property
    def has_chinese_subtitle(self) -> bool:
        return any(track.is_chinese for track in self.subtitle_tracks)


def probe_media(path: Path) -> MediaProbe:
    """纯 Python 读取 MKV/MP4 容器头，提取内封字幕轨与视频时长（毫秒级，不依赖 ffprobe）。"""
    suffix = path.suffix.lower()
    if suffix in {".mkv", ".webm", ".mka"}:
        return _probe_mkv(path)
    if suffix in {".mp4", ".m4v", ".mov"}:
        return _probe_mp4(path)
    return MediaProbe()


def find_external_chinese_subtitle(video_path: Path) -> Path | None:
    """检查视频同目录下是否已有匹配的外挂中文字幕。"""
    parent = video_path.parent
    if not parent.is_dir():
        return None
    stem_lower = video_path.stem.lower()
    try:
        entries = sorted(parent.iterdir(), key=lambda p: p.name)
    except OSError:
        return None
    for entry in entries:
        if not entry.is_file() or entry.suffix.lower() not in SUBTITLE_SUFFIXES:
            continue
        name_stem = entry.stem
        name_lower = name_stem.lower()
        if name_lower != stem_lower and not name_lower.startswith(stem_lower + "."):
            continue
        extra = name_stem[len(video_path.stem) :]
        if _CHINESE_SUB_SUFFIX.search(extra) or has_cjk(extra):
            return entry
        if _NON_CHINESE_SUB_SUFFIX.search(extra):
            continue
        # 无语言后缀的文本字幕（如 Movie.srt）：抽查前 8KB 是否包含中文
        if entry.suffix.lower() in {".srt", ".ass", ".ssa"}:
            if _file_has_cjk(entry):
                return entry
        elif extra == "":
            return entry
    return None


def _file_has_cjk(path: Path) -> bool:
    try:
        raw = path.read_bytes()[:12288]
    except OSError:
        return False
    encodings = ("utf-16",) if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else ("utf-8-sig", "gb18030", "big5")
    for enc in encodings:
        try:
            text = raw.decode(enc)
        except UnicodeDecodeError:
            continue
        if sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff") >= 5:
            return True
    return False


# ---- Matroska / MKV EBML parser ----

_EBML_HEADER = 0x1A45DFA3
_EBML_SEGMENT = 0x18538067
_EBML_SEEKHEAD = 0x114D9B74
_EBML_SEEK = 0x4DBB
_EBML_SEEK_ID = 0x53AB
_EBML_SEEK_POS = 0x53AC
_EBML_INFO = 0x1549A966
_EBML_TIMECODE_SCALE = 0x2AD7B1
_EBML_DURATION = 0x4489
_EBML_TRACKS = 0x1654AE6B
_EBML_TRACK_ENTRY = 0xAE
_EBML_TRACK_TYPE = 0x83
_EBML_TRACK_CODEC = 0x86
_EBML_TRACK_NAME = 0x536E
_EBML_TRACK_LANG = 0x22B59C
_EBML_TRACK_LANG_IETF = 0x22B59D
_EBML_CLUSTER = 0x1F43B675


def _probe_mkv(path: Path) -> MediaProbe:
    try:
        file_size = path.stat().st_size
        with path.open("rb") as fh:
            seg_data_start, seg_end = _find_mkv_segment(fh, file_size)
            if seg_data_start is None:
                return MediaProbe()

            info_bytes: bytes | None = None
            tracks_bytes: bytes | None = None
            seek_targets: dict[int, int] = {}

            fh.seek(seg_data_start)
            scan_limit = min(seg_end, seg_data_start + 4 * 1024 * 1024)
            while fh.tell() < scan_limit:
                elem = _read_ebml_header(fh, seg_end)
                if elem is None:
                    break
                eid, esize, data_pos, next_pos = elem
                if eid == _EBML_SEEKHEAD and esize <= 256 * 1024:
                    seek_targets.update(_parse_seekhead(fh.read(esize)))
                elif eid == _EBML_INFO and esize <= 256 * 1024:
                    info_bytes = fh.read(esize)
                elif eid == _EBML_TRACKS and esize <= 2 * 1024 * 1024:
                    tracks_bytes = fh.read(esize)
                elif eid == _EBML_CLUSTER:
                    break
                if info_bytes is not None and tracks_bytes is not None:
                    break
                if next_pos <= data_pos:
                    break
                fh.seek(next_pos)

            # 若 Tracks 或 Info 位于文件尾部，通过 SeekHead 直接一次 seek 读取
            if info_bytes is None and _EBML_INFO in seek_targets:
                info_bytes = _read_element_at(fh, seg_data_start + seek_targets[_EBML_INFO], _EBML_INFO, seg_end, 256 * 1024)
            if tracks_bytes is None and _EBML_TRACKS in seek_targets:
                tracks_bytes = _read_element_at(
                    fh, seg_data_start + seek_targets[_EBML_TRACKS], _EBML_TRACKS, seg_end, 2 * 1024 * 1024
                )

            duration = _parse_mkv_duration(info_bytes) if info_bytes else None
            tracks = _parse_mkv_tracks(tracks_bytes) if tracks_bytes else ()
            return MediaProbe(duration_seconds=duration, subtitle_tracks=tracks)
    except OSError:
        return MediaProbe()


def _find_mkv_segment(fh, file_size: int) -> tuple[int | None, int]:
    fh.seek(0)
    limit = min(file_size, 1024 * 1024)
    while fh.tell() < limit:
        elem = _read_ebml_header(fh, file_size)
        if elem is None:
            return None, file_size
        eid, _esize, data_pos, next_pos = elem
        if eid == _EBML_SEGMENT:
            return data_pos, next_pos
        if eid != _EBML_HEADER and next_pos <= data_pos:
            return None, file_size
        fh.seek(next_pos)
    return None, file_size


def _read_element_at(fh, pos: int, expected_id: int, seg_end: int, max_size: int) -> bytes | None:
    if pos < 0 or pos >= seg_end:
        return None
    fh.seek(pos)
    elem = _read_ebml_header(fh, seg_end)
    if elem is None:
        return None
    eid, esize, _data_pos, _next_pos = elem
    if eid != expected_id or esize <= 0 or esize > max_size:
        return None
    return fh.read(esize)


def _read_ebml_header(fh, limit: int) -> tuple[int, int, int, int] | None:
    if fh.tell() >= limit:
        return None
    eid = _read_vint_id(fh)
    if eid is None:
        return None
    esize = _read_vint_size(fh)
    if esize is None:
        return None
    data_pos = fh.tell()
    if esize < 0:
        return eid, max(0, limit - data_pos), data_pos, limit
    next_pos = min(limit, data_pos + esize)
    return eid, esize, data_pos, next_pos


def _read_vint_id(fh) -> int | None:
    first = fh.read(1)
    if not first:
        return None
    b0 = first[0]
    if b0 == 0:
        return None
    length = 1
    mask = 0x80
    while (b0 & mask) == 0:
        mask >>= 1
        length += 1
        if length > 4:
            return None
    rest = fh.read(length - 1)
    if len(rest) != length - 1:
        return None
    value = b0
    for byte in rest:
        value = (value << 8) | byte
    return value


def _read_vint_size(fh) -> int | None:
    first = fh.read(1)
    if not first:
        return None
    b0 = first[0]
    if b0 == 0:
        return None
    length = 1
    mask = 0x80
    while (b0 & mask) == 0:
        mask >>= 1
        length += 1
        if length > 8:
            return None
    rest = fh.read(length - 1)
    if len(rest) != length - 1:
        return None
    value = b0 & (mask - 1)
    all_ones = mask - 1
    for byte in rest:
        value = (value << 8) | byte
        all_ones = (all_ones << 8) | 0xFF
    if value == all_ones:
        return -1  # unknown size
    return value


def _iter_ebml_children(buf: bytes) -> list[tuple[int, bytes]]:
    items: list[tuple[int, bytes]] = []
    pos = 0
    total = len(buf)
    while pos < total:
        id_res = _parse_vint_id_buf(buf, pos)
        if id_res is None:
            break
        eid, pos = id_res
        size_res = _parse_vint_size_buf(buf, pos)
        if size_res is None:
            break
        esize, pos = size_res
        if esize < 0 or pos + esize > total:
            break
        items.append((eid, buf[pos : pos + esize]))
        pos += esize
    return items


def _parse_vint_id_buf(buf: bytes, pos: int) -> tuple[int, int] | None:
    if pos >= len(buf):
        return None
    b0 = buf[pos]
    if b0 == 0:
        return None
    length = 1
    mask = 0x80
    while (b0 & mask) == 0:
        mask >>= 1
        length += 1
        if length > 4:
            return None
    if pos + length > len(buf):
        return None
    value = b0
    for idx in range(1, length):
        value = (value << 8) | buf[pos + idx]
    return value, pos + length


def _parse_vint_size_buf(buf: bytes, pos: int) -> tuple[int, int] | None:
    if pos >= len(buf):
        return None
    b0 = buf[pos]
    if b0 == 0:
        return None
    length = 1
    mask = 0x80
    while (b0 & mask) == 0:
        mask >>= 1
        length += 1
        if length > 8:
            return None
    if pos + length > len(buf):
        return None
    value = b0 & (mask - 1)
    all_ones = mask - 1
    for idx in range(1, length):
        value = (value << 8) | buf[pos + idx]
        all_ones = (all_ones << 8) | 0xFF
    return (-1 if value == all_ones else value), pos + length


def _parse_seekhead(buf: bytes) -> dict[int, int]:
    targets: dict[int, int] = {}
    for eid, payload in _iter_ebml_children(buf):
        if eid != _EBML_SEEK:
            continue
        target_id = None
        target_pos = None
        for cid, cdata in _iter_ebml_children(payload):
            if cid == _EBML_SEEK_ID and cdata:
                target_id = int.from_bytes(cdata, "big")
            elif cid == _EBML_SEEK_POS and cdata:
                target_pos = int.from_bytes(cdata, "big")
        if target_id is not None and target_pos is not None and target_id not in targets:
            targets[target_id] = target_pos
    return targets


def _parse_mkv_duration(buf: bytes) -> float | None:
    scale = 1_000_000
    raw_duration: float | None = None
    for eid, data in _iter_ebml_children(buf):
        if eid == _EBML_TIMECODE_SCALE and data:
            scale = int.from_bytes(data, "big")
        elif eid == _EBML_DURATION:
            if len(data) == 4:
                raw_duration = struct.unpack(">f", data)[0]
            elif len(data) == 8:
                raw_duration = struct.unpack(">d", data)[0]
    if raw_duration is None or raw_duration <= 0:
        return None
    return raw_duration * scale / 1_000_000_000.0


def _parse_mkv_tracks(buf: bytes) -> tuple[SubtitleTrack, ...]:
    tracks: list[SubtitleTrack] = []
    for eid, payload in _iter_ebml_children(buf):
        if eid != _EBML_TRACK_ENTRY:
            continue
        track_type = 0
        lang = ""
        lang_ietf = ""
        name = ""
        codec = ""
        for cid, cdata in _iter_ebml_children(payload):
            if cid == _EBML_TRACK_TYPE and cdata:
                track_type = int.from_bytes(cdata, "big")
            elif cid == _EBML_TRACK_LANG:
                lang = cdata.decode("ascii", errors="ignore").strip("\x00 ")
            elif cid == _EBML_TRACK_LANG_IETF:
                lang_ietf = cdata.decode("utf-8", errors="ignore").strip("\x00 ")
            elif cid == _EBML_TRACK_NAME:
                name = cdata.decode("utf-8", errors="ignore").strip("\x00 ")
            elif cid == _EBML_TRACK_CODEC:
                codec = cdata.decode("ascii", errors="ignore").strip("\x00 ")
        if track_type == 17:  # Matroska TrackType 17 = subtitle
            tracks.append(SubtitleTrack(language=lang_ietf or lang, name=name, codec=codec))
    return tuple(tracks)


# ---- MP4 / ISO BMFF parser ----


def _probe_mp4(path: Path) -> MediaProbe:
    try:
        file_size = path.stat().st_size
        with path.open("rb") as fh:
            pos = 0
            moov_data: bytes | None = None
            while pos + 8 <= file_size:
                fh.seek(pos)
                header = fh.read(8)
                if len(header) < 8:
                    break
                size, box_type = struct.unpack(">I4s", header)
                hdr_len = 8
                if size == 1:
                    ext = fh.read(8)
                    if len(ext) < 8:
                        break
                    size = struct.unpack(">Q", ext)[0]
                    hdr_len = 16
                elif size == 0:
                    size = file_size - pos
                if size < hdr_len:
                    break
                if box_type == b"moov":
                    body_len = size - hdr_len
                    if body_len <= 32 * 1024 * 1024:
                        moov_data = fh.read(body_len)
                    break
                pos += size
        if not moov_data:
            return MediaProbe()
        duration: float | None = None
        tracks: list[SubtitleTrack] = []
        for box_type, body in _iter_mp4_boxes(moov_data):
            if box_type == b"mvhd":
                duration = _parse_mvhd_duration(body)
            elif box_type == b"trak":
                track = _parse_mp4_trak(body)
                if track is not None:
                    tracks.append(track)
        return MediaProbe(duration_seconds=duration, subtitle_tracks=tuple(tracks))
    except OSError:
        return MediaProbe()


def _iter_mp4_boxes(buf: bytes) -> list[tuple[bytes, bytes]]:
    items: list[tuple[bytes, bytes]] = []
    pos = 0
    total = len(buf)
    while pos + 8 <= total:
        size, box_type = struct.unpack(">I4s", buf[pos : pos + 8])
        hdr_len = 8
        if size == 1 and pos + 16 <= total:
            size = struct.unpack(">Q", buf[pos + 8 : pos + 16])[0]
            hdr_len = 16
        elif size == 0:
            size = total - pos
        if size < hdr_len or pos + size > total:
            break
        items.append((box_type, buf[pos + hdr_len : pos + size]))
        pos += size
    return items


def _parse_mvhd_duration(body: bytes) -> float | None:
    if len(body) < 20:
        return None
    version = body[0]
    if version == 1 and len(body) >= 32:
        timescale, duration = struct.unpack(">IQ", body[20:32])
    elif version == 0 and len(body) >= 20:
        timescale, duration = struct.unpack(">II", body[12:20])
    else:
        return None
    if timescale <= 0 or duration <= 0:
        return None
    return duration / float(timescale)


def _parse_mp4_trak(body: bytes) -> SubtitleTrack | None:
    mdia = next((payload for btype, payload in _iter_mp4_boxes(body) if btype == b"mdia"), None)
    if not mdia:
        return None
    handler = ""
    lang = ""
    name = ""
    for btype, payload in _iter_mp4_boxes(mdia):
        if btype == b"hdlr" and len(payload) >= 12:
            handler = payload[8:12].decode("ascii", errors="ignore")
            raw_name = payload[24:].decode("utf-8", errors="ignore").strip("\x00 ")
            if raw_name and raw_name.lower() not in {"subtitlehandler", "gpac iso subtitle handler"}:
                name = raw_name
        elif btype == b"mdhd":
            lang = _parse_mdhd_lang(payload)
    if handler in {"sbtl", "subt", "text", "clcp"}:
        return SubtitleTrack(language=lang, name=name, codec=handler)
    return None


def _parse_mdhd_lang(body: bytes) -> str:
    if len(body) < 22:
        return ""
    version = body[0]
    offset = 28 if version == 1 else 20
    if len(body) < offset + 2:
        return ""
    packed = struct.unpack(">H", body[offset : offset + 2])[0]
    c1 = ((packed >> 10) & 0x1F) + 0x60
    c2 = ((packed >> 5) & 0x1F) + 0x60
    c3 = (packed & 0x1F) + 0x60
    code = "".join(chr(c) for c in (c1, c2, c3))
    return code if code.isalpha() else ""
