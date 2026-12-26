from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
import struct

from ptmanager.naming import SUBTITLE_SUFFIXES, TEXT_SUBTITLE_SUFFIXES, has_cjk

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
    """纯 Python 读取常见视频容器头，提取内封字幕轨与视频时长（毫秒级，不依赖 ffprobe）。

    原生支持：
    - Matroska / WebM (.mkv / .webm / .mka / .mks)
    - ISO BMFF / QuickTime (.mp4 / .m4v / .mov / .3gp / .3g2 / .f4v)
    - MPEG-TS / Blu-ray M2TS (.ts / .m2ts / .mts / .tp / .trp)
    - RIFF AVI / DivX (.avi / .divx)
    - Windows Media ASF / WMV (.wmv / .asf)
    - Flash Video (.flv)
    其余容器（如 .rmvb/.mpg/.vob/.ogm 等）优雅降级为空探测，仍可正常走外挂字幕检测与在线匹配下载。
    """
    suffix = path.suffix.lower()
    if suffix in {".mkv", ".webm", ".mka", ".mks"}:
        return _probe_mkv(path)
    if suffix in {".mp4", ".m4v", ".mov", ".3gp", ".3g2", ".f4v"}:
        return _probe_mp4(path)
    if suffix in {".ts", ".m2ts", ".mts", ".tp", ".trp"}:
        return _probe_mpegts(path)
    if suffix in {".avi", ".divx"}:
        return _probe_avi(path)
    if suffix in {".wmv", ".asf"}:
        return _probe_asf(path)
    if suffix == ".flv":
        return _probe_flv(path)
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
        # 无语言后缀的文本字幕（如 Movie.srt / Movie.vtt）：抽查前 12KB 是否包含中文；.mks 直接读容器轨
        ext_lower = entry.suffix.lower()
        if ext_lower in TEXT_SUBTITLE_SUFFIXES or ext_lower == ".smi":
            if _file_has_cjk(entry):
                return entry
        elif ext_lower == ".mks":
            if _probe_mkv(entry).has_chinese_subtitle:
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


# ---- MPEG-TS / M2TS / MTS / TP / TRP parser ----

_TS_SCAN_BYTES = 2 * 1024 * 1024
_TS_TAIL_BYTES = 2 * 1024 * 1024
_TS_PCR_WRAP = 1 << 33


def _probe_mpegts(path: Path) -> MediaProbe:
    try:
        file_size = path.stat().st_size
        if file_size < 188 * 5:
            return MediaProbe()
        with path.open("rb") as fh:
            head = fh.read(min(file_size, _TS_SCAN_BYTES))
            detected = _detect_ts_layout(head)
            if detected is None:
                return MediaProbe()
            stride, start_off = detected
            tracks, pcr_pid, first_pcr = _parse_ts_head(head, stride, start_off)
            duration: float | None = None
            if first_pcr is not None and pcr_pid is not None:
                tail_pos = max(0, file_size - _TS_TAIL_BYTES)
                fh.seek(tail_pos)
                tail = fh.read(file_size - tail_pos)
                tail_layout = _detect_ts_layout(tail, preferred_stride=stride)
                if tail_layout is not None:
                    t_stride, t_start = tail_layout
                    last_pcr = _find_last_pcr(tail, t_stride, t_start, pcr_pid)
                    if last_pcr is not None:
                        delta = (last_pcr - first_pcr) % _TS_PCR_WRAP
                        secs = delta / 90_000.0
                        if 1.0 <= secs <= 43_200.0:
                            duration = secs
            return MediaProbe(duration_seconds=duration, subtitle_tracks=tracks)
    except OSError:
        return MediaProbe()


def _detect_ts_layout(buf: bytes, *, preferred_stride: int | None = None) -> tuple[int, int] | None:
    """自动识别 188 字节标准 TS 或 192 字节蓝光 M2TS 封包步长与首个 0x47 同步偏移。"""
    strides = (preferred_stride,) if preferred_stride in (188, 192) else (188, 192)
    search_end = min(len(buf), 4096)
    for stride in strides:
        needed = stride * 5
        if len(buf) < needed:
            continue
        pos = 0
        while pos < search_end:
            idx = buf.find(0x47, pos, search_end)
            if idx < 0:
                break
            if idx + stride * 4 < len(buf) and all(buf[idx + stride * k] == 0x47 for k in range(1, 5)):
                return stride, idx
            pos = idx + 1
    return None


def _parse_ts_head(buf: bytes, stride: int, start_off: int) -> tuple[tuple[SubtitleTrack, ...], int | None, int | None]:
    pmt_pids: set[int] = set()
    pmt_buffers: dict[int, bytearray] = {}
    pmt_expected: dict[int, int] = {}
    parsed_pmts: set[int] = set()
    tracks: list[SubtitleTrack] = []
    seen_es_pids: set[int] = set()
    pcr_pid_hint: int | None = None
    first_pcr_by_pid: dict[int, int] = {}

    total = len(buf)
    pos = start_off
    while pos + 188 <= total:
        if buf[pos] != 0x47:
            nxt = buf.find(0x47, pos + 1, min(total, pos + stride * 2))
            if nxt < 0:
                break
            pos = nxt
            continue
        pkt = buf[pos : pos + 188]
        pos += stride

        pid = ((pkt[1] & 0x1F) << 8) | pkt[2]
        pusi = bool(pkt[1] & 0x40)
        afc = (pkt[3] >> 4) & 0x03

        if afc in (2, 3) and pid not in first_pcr_by_pid:
            pcr = _extract_ts_pcr(pkt)
            if pcr is not None:
                first_pcr_by_pid[pid] = pcr

        if afc not in (1, 3):
            continue
        payload_off = 4
        if afc == 3:
            af_len = pkt[4]
            payload_off = 5 + af_len
            if payload_off >= 188:
                continue

        if pid == 0x0000 and pusi:
            ptr = pkt[payload_off]
            sec_off = payload_off + 1 + ptr
            if sec_off + 8 <= 188 and pkt[sec_off] == 0x00:
                sec_len = ((pkt[sec_off + 1] & 0x0F) << 8) | pkt[sec_off + 2]
                sec_end = min(188, sec_off + 3 + sec_len - 4)
                cur = sec_off + 8
                while cur + 4 <= sec_end:
                    prog_num = (pkt[cur] << 8) | pkt[cur + 1]
                    prog_pid = ((pkt[cur + 2] & 0x1F) << 8) | pkt[cur + 3]
                    if prog_num != 0 and prog_pid not in parsed_pmts:
                        pmt_pids.add(prog_pid)
                    cur += 4
        elif pid in pmt_pids and pid not in parsed_pmts:
            if pusi:
                ptr = pkt[payload_off]
                sec_off = payload_off + 1 + ptr
                if sec_off + 3 <= 188 and pkt[sec_off] == 0x02:
                    sec_len = ((pkt[sec_off + 1] & 0x0F) << 8) | pkt[sec_off + 2]
                    pmt_expected[pid] = 3 + sec_len
                    pmt_buffers[pid] = bytearray(pkt[sec_off:188])
            elif pid in pmt_buffers:
                pmt_buffers[pid].extend(pkt[payload_off:188])

            if pid in pmt_buffers and len(pmt_buffers[pid]) >= pmt_expected[pid]:
                sec = bytes(pmt_buffers[pid][: pmt_expected[pid]])
                parsed_pmts.add(pid)
                pmt_pcr_pid, pmt_tracks = _parse_ts_pmt(sec, seen_es_pids)
                if pcr_pid_hint is None and pmt_pcr_pid is not None:
                    pcr_pid_hint = pmt_pcr_pid
                tracks.extend(pmt_tracks)
                if parsed_pmts >= pmt_pids and first_pcr_by_pid:
                    if pcr_pid_hint is None or pcr_pid_hint in first_pcr_by_pid:
                        break

    chosen_pid: int | None = None
    first_pcr: int | None = None
    if pcr_pid_hint is not None and pcr_pid_hint in first_pcr_by_pid:
        chosen_pid = pcr_pid_hint
        first_pcr = first_pcr_by_pid[pcr_pid_hint]
    elif first_pcr_by_pid:
        chosen_pid, first_pcr = next(iter(first_pcr_by_pid.items()))
    return tuple(tracks), chosen_pid, first_pcr


def _parse_ts_pmt(sec: bytes, seen_es_pids: set[int]) -> tuple[int | None, list[SubtitleTrack]]:
    if len(sec) < 16 or sec[0] != 0x02:
        return None, []
    pcr_pid = ((sec[8] & 0x1F) << 8) | sec[9]
    if pcr_pid == 0x1FFF:
        pcr_pid = None
    prog_info_len = ((sec[10] & 0x0F) << 8) | sec[11]
    pos = 12 + prog_info_len
    end = len(sec) - 4  # CRC32
    found: list[SubtitleTrack] = []
    while pos + 5 <= end:
        stream_type = sec[pos]
        es_pid = ((sec[pos + 1] & 0x1F) << 8) | sec[pos + 2]
        es_info_len = ((sec[pos + 3] & 0x0F) << 8) | sec[pos + 4]
        desc_start = pos + 5
        desc_end = min(end, desc_start + es_info_len)
        pos = desc_end

        if es_pid in seen_es_pids:
            continue
        descs = sec[desc_start:desc_end]
        lang, is_dvb_sub = _parse_ts_descriptors(descs)
        if stream_type == 0x90:  # HDMV PGS Blu-ray subtitle
            seen_es_pids.add(es_pid)
            found.append(SubtitleTrack(language=lang, codec="hdmv_pgs"))
        elif stream_type == 0x92:  # HDMV text subtitle
            seen_es_pids.add(es_pid)
            found.append(SubtitleTrack(language=lang, codec="hdmv_text"))
        elif stream_type == 0x06 and is_dvb_sub:  # DVB subtitle
            seen_es_pids.add(es_pid)
            found.append(SubtitleTrack(language=lang, codec="dvb_subtitle"))
    return pcr_pid, found


def _parse_ts_descriptors(buf: bytes) -> tuple[str, bool]:
    pos = 0
    total = len(buf)
    lang = ""
    is_dvb_sub = False
    while pos + 2 <= total:
        tag = buf[pos]
        length = buf[pos + 1]
        body_start = pos + 2
        body_end = body_start + length
        if body_end > total:
            break
        body = buf[body_start:body_end]
        if tag == 0x59 and len(body) >= 3:  # DVB subtitling descriptor
            is_dvb_sub = True
            code = body[:3].decode("ascii", errors="ignore").strip("\x00 ")
            if code.isalpha():
                lang = code
        elif tag == 0x0A and len(body) >= 3 and not lang:  # ISO 639 language descriptor
            code = body[:3].decode("ascii", errors="ignore").strip("\x00 ")
            if code.isalpha():
                lang = code
        pos = body_end
    return lang, is_dvb_sub


def _extract_ts_pcr(pkt: bytes) -> int | None:
    af_len = pkt[4]
    if af_len < 7 or 5 + af_len > 188:
        return None
    if not (pkt[5] & 0x10):
        return None
    return (
        (pkt[6] << 25)
        | (pkt[7] << 17)
        | (pkt[8] << 9)
        | (pkt[9] << 1)
        | (pkt[10] >> 7)
    )


def _find_last_pcr(buf: bytes, stride: int, start_off: int, target_pid: int) -> int | None:
    last_pcr: int | None = None
    total = len(buf)
    pos = start_off
    while pos + 188 <= total:
        if buf[pos] != 0x47:
            nxt = buf.find(0x47, pos + 1, min(total, pos + stride * 2))
            if nxt < 0:
                break
            pos = nxt
            continue
        pkt = buf[pos : pos + 188]
        pos += stride
        pid = ((pkt[1] & 0x1F) << 8) | pkt[2]
        if pid != target_pid:
            continue
        afc = (pkt[3] >> 4) & 0x03
        if afc in (2, 3):
            pcr = _extract_ts_pcr(pkt)
            if pcr is not None:
                last_pcr = pcr
    return last_pcr


# ---- RIFF / AVI / DivX parser ----


def _probe_avi(path: Path) -> MediaProbe:
    try:
        with path.open("rb") as fh:
            buf = fh.read(512 * 1024)
        if len(buf) < 24 or buf[:4] != b"RIFF" or buf[8:12] != b"AVI ":
            return MediaProbe()
        duration: float | None = None
        tracks: list[SubtitleTrack] = []
        for fourcc, body in _iter_riff_chunks(buf, 12, len(buf)):
            if fourcc != b"LIST" or len(body) < 4:
                continue
            list_type = body[:4]
            if list_type != b"hdrl":
                continue
            for sub_cc, sub_body in _iter_riff_chunks(body, 4, len(body)):
                if sub_cc == b"avih" and len(sub_body) >= 20:
                    usec_per_frame, _, _, _, total_frames = struct.unpack("<5I", sub_body[:20])
                    if usec_per_frame > 0 and total_frames > 0:
                        duration = (usec_per_frame * total_frames) / 1_000_000.0
                elif sub_cc == b"LIST" and len(sub_body) >= 4 and sub_body[:4] == b"strl":
                    track = _parse_avi_strl(sub_body[4:])
                    if track is not None:
                        tracks.append(track)
            break
        return MediaProbe(duration_seconds=duration, subtitle_tracks=tuple(tracks))
    except OSError:
        return MediaProbe()


def _iter_riff_chunks(buf: bytes, start: int, end: int) -> list[tuple[bytes, bytes]]:
    chunks: list[tuple[bytes, bytes]] = []
    pos = start
    while pos + 8 <= end:
        fourcc = buf[pos : pos + 4]
        size = struct.unpack("<I", buf[pos + 4 : pos + 8])[0]
        data_start = pos + 8
        data_end = min(end, data_start + size)
        chunks.append((fourcc, buf[data_start:data_end]))
        pos = data_start + size + (size & 1)
    return chunks


def _parse_avi_strl(buf: bytes) -> SubtitleTrack | None:
    fcc_type = b""
    fcc_handler = b""
    name = ""
    for fourcc, body in _iter_riff_chunks(buf, 0, len(buf)):
        if fourcc == b"strh" and len(body) >= 8:
            fcc_type = body[:4]
            fcc_handler = body[4:8]
        elif fourcc == b"strn" and body:
            raw = body.rstrip(b"\x00")
            for enc in ("utf-8", "gb18030"):
                try:
                    name = raw.decode(enc).strip()
                    break
                except UnicodeDecodeError:
                    continue
    if fcc_type in {b"txts", b"subs"} or fcc_handler.lower() in {b"dxsa", b"dxsb", b"xsub"}:
        codec = fcc_handler.decode("ascii", errors="ignore").strip("\x00 ") or fcc_type.decode("ascii", errors="ignore")
        return SubtitleTrack(language="", name=name, codec=codec)
    return None


# ---- ASF / WMV parser ----

_ASF_HEADER_GUID = b"\x30\x26\xb2\x75\x8e\x66\xcf\x11\xa6\xd9\x00\xaa\x00\x62\xce\x6c"
_ASF_FILE_PROPS_GUID = b"\xa1\xdc\xab\x8c\x47\xa9\xcf\x11\x8e\xe4\x00\xc0\x0c\x20\x53\x65"


def _probe_asf(path: Path) -> MediaProbe:
    try:
        with path.open("rb") as fh:
            buf = fh.read(256 * 1024)
        if len(buf) < 30 or buf[:16] != _ASF_HEADER_GUID:
            return MediaProbe()
        header_size = struct.unpack("<Q", buf[16:24])[0]
        limit = min(len(buf), int(header_size))
        pos = 30
        while pos + 24 <= limit:
            guid = buf[pos : pos + 16]
            obj_size = struct.unpack("<Q", buf[pos + 16 : pos + 24])[0]
            if obj_size < 24 or pos + obj_size > limit:
                break
            if guid == _ASF_FILE_PROPS_GUID and obj_size >= 88:
                play_dur = struct.unpack("<Q", buf[pos + 64 : pos + 72])[0]
                preroll_ms = struct.unpack("<Q", buf[pos + 80 : pos + 88])[0]
                secs = play_dur / 10_000_000.0 - preroll_ms / 1000.0
                if secs > 0:
                    return MediaProbe(duration_seconds=secs)
                break
            pos += int(obj_size)
        return MediaProbe()
    except OSError:
        return MediaProbe()


# ---- FLV parser ----


def _probe_flv(path: Path) -> MediaProbe:
    try:
        with path.open("rb") as fh:
            buf = fh.read(64 * 1024)
        if len(buf) < 24 or buf[:3] != b"FLV":
            return MediaProbe()
        marker = b"\x00\x08duration\x00"
        idx = buf.find(marker)
        if idx >= 0 and idx + len(marker) + 8 <= len(buf):
            secs = struct.unpack(">d", buf[idx + len(marker) : idx + len(marker) + 8])[0]
            if 0 < secs <= 86_400:
                return MediaProbe(duration_seconds=secs)
        return MediaProbe()
    except OSError:
        return MediaProbe()
