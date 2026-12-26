from __future__ import annotations

import io
import struct
import zipfile
from pathlib import Path

import httpx

from ptmanager.botcmd import CommandActions, execute
from ptmanager.config import AppConfig, HardlinkConfig, PathConfig, SubtitlesConfig
from ptmanager.library import LibraryService
from ptmanager.logutil import scrub_log_text
from ptmanager.mediainfo import find_external_chinese_subtitle, probe_media
from ptmanager.store import ConfigStore
from ptmanager.subtitles import SubtitleService, xunlei_cid
from ptmanager.tmdb import Identity

from helpers import FakeQB, add_completed, write_file


def _ebml_vint_size(size: int) -> bytes:
    if size < 0x7F:
        return bytes([0x80 | size])
    if size < 0x3FFF:
        return bytes([0x40 | (size >> 8), size & 0xFF])
    raise ValueError("test helper only supports small sizes")


def _ebml_elem(eid: int, payload: bytes) -> bytes:
    if eid <= 0xFF:
        id_bytes = bytes([eid])
    elif eid <= 0xFFFF:
        id_bytes = eid.to_bytes(2, "big")
    elif eid <= 0xFFFFFF:
        id_bytes = eid.to_bytes(3, "big")
    else:
        id_bytes = eid.to_bytes(4, "big")
    return id_bytes + _ebml_vint_size(len(payload)) + payload


def _make_mkv(path: Path, *, duration_sec: float, tracks: list[tuple[int, str, str]]) -> Path:
    """构造标准 Matroska MKV 测试文件：tracks 为 [(track_type, lang, name)]。"""
    ebml = _ebml_elem(0x1A45DFA3, _ebml_elem(0x4282, b"matroska"))
    info = _ebml_elem(
        0x1549A966,
        _ebml_elem(0x2AD7B1, (1_000_000).to_bytes(4, "big"))
        + _ebml_elem(0x4489, struct.pack(">d", duration_sec * 1000.0)),
    )
    entries = b""
    for track_type, lang, name in tracks:
        body = _ebml_elem(0x83, bytes([track_type]))
        if lang:
            body += _ebml_elem(0x22B59C, lang.encode("ascii"))
        if name:
            body += _ebml_elem(0x536E, name.encode("utf-8"))
        entries += _ebml_elem(0xAE, body)
    tracks_elem = _ebml_elem(0x1654AE6B, entries)
    segment = _ebml_elem(0x18538067, info + tracks_elem)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(ebml + segment)
    return path


def _mp4_box(btype: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(payload), btype) + payload


def _make_mp4(path: Path, *, duration_sec: int, sub_lang: str) -> Path:
    # mvhd v0: 12 bytes header + timescale(4) + duration(4)
    mvhd = _mp4_box(b"mvhd", b"\x00" * 12 + struct.pack(">II", 1000, duration_sec * 1000))
    # mdhd v0: 20 bytes + 2 bytes packed ISO-639-2 lang + 2 bytes quality
    c1, c2, c3 = (ord(ch) - 0x60 for ch in sub_lang)
    packed = ((c1 & 0x1F) << 10) | ((c2 & 0x1F) << 5) | (c3 & 0x1F)
    mdhd = _mp4_box(b"mdhd", b"\x00" * 20 + struct.pack(">HH", packed, 0))
    hdlr = _mp4_box(b"hdlr", b"\x00" * 8 + b"sbtl" + b"\x00" * 12 + b"Chinese\x00")
    mdia = _mp4_box(b"mdia", mdhd + hdlr)
    trak = _mp4_box(b"trak", mdia)
    moov = _mp4_box(b"moov", mvhd + trak)
    ftyp = _mp4_box(b"ftyp", b"isom\x00\x00\x02\x00isom")
    path.write_bytes(ftyp + moov)
    return path


def test_probe_mkv_and_mp4_detect_embedded_chinese_subtitles_and_duration(tmp_path):
    zh_mkv = _make_mkv(
        tmp_path / "with_zh.mkv",
        duration_sec=5400.0,
        tracks=[(1, "eng", "Video"), (17, "eng", "English"), (17, "chi", "简体中英双语")],
    )
    probe_zh = probe_media(zh_mkv)
    assert probe_zh.has_chinese_subtitle is True
    assert abs((probe_zh.duration_seconds or 0) - 5400.0) < 1.0

    en_mkv = _make_mkv(
        tmp_path / "en_only.mkv",
        duration_sec=3000.0,
        tracks=[(1, "eng", "Video"), (17, "eng", "English SDH")],
    )
    probe_en = probe_media(en_mkv)
    assert probe_en.has_chinese_subtitle is False
    assert len(probe_en.subtitle_tracks) == 1
    assert abs((probe_en.duration_seconds or 0) - 3000.0) < 1.0

    zh_mp4 = _make_mp4(tmp_path / "with_zh.mp4", duration_sec=6000, sub_lang="zho")
    probe_mp4 = probe_media(zh_mp4)
    assert probe_mp4.has_chinese_subtitle is True
    assert abs((probe_mp4.duration_seconds or 0) - 6000.0) < 1.0


def test_external_subtitle_detection_distinguishes_chinese_from_english(tmp_path):
    video = tmp_path / "Inception (2010).mkv"
    video.write_bytes(b"video")
    # 仅有英文字幕时不应视为已有中文字幕
    (tmp_path / "Inception (2010).eng.srt").write_text("1\n00:00:01,000 --> 00:00:03,000\nHello world\n", encoding="utf-8")
    assert find_external_chinese_subtitle(video) is None

    zh_sub = tmp_path / "Inception (2010).zh.srt"
    zh_sub.write_text("1\n00:00:01,000 --> 00:00:03,000\n欢迎来到盗梦空间的世界\n", encoding="utf-8")
    assert find_external_chinese_subtitle(video) == zh_sub


def test_xunlei_subtitle_skips_embedded_filters_wrong_episode_and_converts_gbk_to_utf8(tmp_path):
    # 1. 有内封中字的直接跳过，不发网络请求
    embedded = _make_mkv(
        tmp_path / "盗梦空间 (2010)" / "盗梦空间 (2010).mkv",
        duration_sec=8880.0,
        tracks=[(17, "chi", "简体")],
    )
    called = {"n": 0}

    def explode_handler(_req: httpx.Request) -> httpx.Response:
        called["n"] += 1
        raise AssertionError("已有内封中字时不应请求字幕接口")

    cfg = AppConfig(data_dir=str(tmp_path / "data"), subtitles=SubtitlesConfig(enabled=True, skip_if_embedded=True))
    out = SubtitleService(cfg, transport=httpx.MockTransport(explode_handler)).ensure_for_video(embedded)
    assert out.status == "skipped_embedded"
    assert called["n"] == 0

    # 2. 缺中字的剧集 S01E01：过滤掉电影误匹配，只下匹配 S01E01 的简体字幕，且把 GB18030 转成 UTF-8
    ep_video = _make_mkv(
        tmp_path / "哈利·波特 (2026)" / "Season 1" / "哈利·波特 S01E01.mkv",
        duration_sec=3300.0,
        tracks=[(17, "eng", "English")],
    )
    gbk_srt = (
        "\n".join(
            f"{i}\n00:00:{i:02d},000 --> 00:00:{i+1:02d},000\n欢迎来到霍格沃茨魔法学校第一集第{i}句中文字幕内容\n"
            for i in range(1, 8)
        )
    ).encode("gb18030")

    def xunlei_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "oracle/subtitle" in url:
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": [
                        # 电影误匹配（2.5 小时，且没有 S01E01）：必须被过滤！
                        {
                            "url": "https://sub.test/wrong_movie.srt",
                            "ext": "srt",
                            "name": "哈利波特与魔法石1.2001.BluRay.srt",
                            "languages": ["简体"],
                            "duration": 9120000,
                            "score": 0,
                        },
                        # 正确单集 S01E01 简体双语
                        {
                            "url": "https://sub.test/right_ep1.srt",
                            "ext": "srt",
                            "name": "Harry.Potter.S01E01.2026.AMZN.WEB-DL.chs.eng.srt",
                            "languages": ["简体"],
                            "duration": 3305000,
                            "score": 8,
                        },
                    ],
                },
            )
        if url == "https://sub.test/right_ep1.srt":
            return httpx.Response(200, content=gbk_srt)
        return httpx.Response(404)

    res = SubtitleService(cfg, transport=httpx.MockTransport(xunlei_handler)).ensure_for_video(
        ep_video,
        src_name="Harry.Potter.S01E01.2026.2160p.AMZN.WEB-DL-FLUX.mkv",
        title="哈利·波特",
        year=2026,
        kind="tv",
    )
    assert res.status == "downloaded"
    assert res.provider == "迅雷字幕"
    assert res.path == ep_video.with_name("哈利·波特 S01E01.zh.srt")
    saved_text = res.path.read_text(encoding="utf-8")
    assert "霍格沃茨魔法学校" in saved_text
    assert len(xunlei_cid(ep_video)) == 40


def test_assrt_zip_extraction_and_library_hardlink_auto_subtitle_integration(tmp_path):
    save = tmp_path / "down"
    root = tmp_path / "library"
    root.mkdir()
    src = _make_mkv(
        save / "Dune.2024" / "Dune.2024.2160p.mkv",
        duration_sec=9900.0,
        tracks=[(17, "eng", "English")],
    )
    size = src.stat().st_size

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("Dune.2024.eng.srt", "1\n00:00:01,000 --> 00:00:04,000\nEnglish only\n")
        zf.writestr(
            "Dune.2024.chs.eng.ass",
            "[Script Info]\nTitle: Dune Part Two\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
            + "\n".join(
                f"Dialogue: 0,0:00:{i:02d}.00,0:00:{i+1:02d}.00,Default,,0,0,0,,沙漠星球沙丘第二部中英双语特效字幕第{i}句"
                for i in range(1, 8)
            ),
        )
    zip_bytes = buf.getvalue()

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/v1/sub/search" in url:
            return httpx.Response(
                200,
                json={"sub": {"subs": [{"id": 999, "native_name": "沙丘2 简英双语", "lang": {"desc": "简体 双语"}}]}},
            )
        if "/v1/sub/detail" in url:
            return httpx.Response(
                200,
                json={"sub": {"subs": [{"id": 999, "filename": "dune2.zip", "url": "https://assrt.dl/dune2.zip"}]}},
            )
        if url == "https://assrt.dl/dune2.zip":
            return httpx.Response(200, content=zip_bytes)
        return httpx.Response(200, json={"code": 0, "data": []})

    config = AppConfig(
        data_dir=str(tmp_path / "data"),
        hardlink=HardlinkConfig(root=str(root)),
        paths=PathConfig(qb_prefix="/downloads", local_prefix=str(save)),
        subtitles=SubtitlesConfig(enabled=True, assrt_token="secret-assrt-tok-123"),
    )
    fake = FakeQB()
    add_completed(fake, "d1", "Dune.2024.2160p", "", Path("/downloads"), [("Dune.2024/Dune.2024.2160p.mkv", size)])

    class _Id:
        def identify(self, _name, _files):
            return Identity(kind="movie", title="沙丘2", year=2024, fallback=False)

    sub_svc = SubtitleService(config, transport=httpx.MockTransport(handler))
    results, ready = LibraryService(config, _Id(), subtitles=sub_svc).run(fake)
    assert "d1" in ready
    dest_video = root / "沙丘2 (2024)" / "沙丘2 (2024).mkv"
    dest_sub = root / "沙丘2 (2024)" / "沙丘2 (2024).zh.ass"
    assert dest_video.is_file()
    assert dest_sub.is_file()
    assert "沙丘第二部中英双语特效字幕" in dest_sub.read_text(encoding="utf-8")
    # 绝不能污染下载/做种目录
    assert not any(p.suffix in {".srt", ".ass"} for p in (save / "Dune.2024").iterdir())
    assert any("中文字幕《沙丘2》" in item.message and "Assrt" in item.message for item in results)

    # /sub 批量补全预览：已下载字幕后再次扫描应全部达标
    preview = sub_svc.backfill_library(root, dry_run=True)
    assert any("全部已有中文字幕" in item.message for item in preview)

    # /set 隐藏密钥与日志脱敏
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text("telegram:\n  allowed_user_ids: [1]\n", encoding="utf-8")
    store = ConfigStore(cfg_path)
    actions = CommandActions(
        status=lambda: "ok",
        checkin=lambda _s: "ok",
        link=lambda _g: "ok",
        reseed=lambda _g: "ok",
        reload=lambda: "ok",
        update=lambda: "ok",
        configure=lambda _t: "ok",
        subtitles=lambda arg: f"SUB:{arg}",
    )
    reply = execute("/set assrt_token secret-assrt-tok-123", 1, store, actions)
    assert "secret-assrt-tok-123" not in reply
    assert execute("/sub go 沙丘", 1, store, actions) == "SUB:go 沙丘"
    assert "secret-assrt-tok-123" not in scrub_log_text("GET /v1/sub/search?token=secret-assrt-tok-123&q=dune")


def _ts_packet(pid: int, payload: bytes, *, pusi: bool = False, pcr_base: int | None = None) -> bytes:
    header = bytearray(4)
    header[0] = 0x47
    header[1] = (0x40 if pusi else 0x00) | ((pid >> 8) & 0x1F)
    header[2] = pid & 0xFF
    af = b""
    if pcr_base is not None:
        pcr_bytes = bytes(
            [
                (pcr_base >> 25) & 0xFF,
                (pcr_base >> 17) & 0xFF,
                (pcr_base >> 9) & 0xFF,
                (pcr_base >> 1) & 0xFF,
                ((pcr_base & 1) << 7) | 0x7E,
                0x00,
            ]
        )
        af_body = bytes([0x10]) + pcr_bytes  # PCR flag set
        af = bytes([len(af_body)]) + af_body
    if af and payload:
        afc = 3
    elif af:
        afc = 2
    else:
        afc = 1
    header[3] = (afc << 4) | 0x00
    pkt = bytes(header) + af + payload
    return pkt[:188].ljust(188, b"\xff")


def _make_ts_or_m2ts(path: Path, *, m2ts: bool, stream_type: int, desc: bytes, duration_sec: int) -> Path:
    # PAT: program 1 -> PMT PID 0x0100
    pat_sec = bytearray([0x00, 0xB0, 0x0D, 0x00, 0x01, 0xC1, 0x00, 0x00, 0x00, 0x01, 0xE1, 0x00]) + b"\x00\x00\x00\x00"
    pat_pkt = _ts_packet(0x0000, b"\x00" + bytes(pat_sec), pusi=True)

    # PMT: PCR PID 0x1011, one subtitle elementary stream PID 0x1200
    es_entry = bytes([stream_type, 0xF2, 0x00, (len(desc) >> 8) & 0x0F, len(desc) & 0xFF]) + desc
    pmt_body = bytes([0x00, 0x01, 0xC1, 0x00, 0x00, 0xF0, 0x11, 0xF0, 0x00]) + es_entry + b"\x00\x00\x00\x00"
    sec_len = len(pmt_body)
    pmt_sec = bytes([0x02, 0xB0 | ((sec_len >> 8) & 0x0F), sec_len & 0xFF]) + pmt_body
    pmt_pkt = _ts_packet(0x0100, b"\x00" + pmt_sec, pusi=True)

    pcr_start = _ts_packet(0x1011, b"", pcr_base=90_000 * 10)
    filler = _ts_packet(0x1FFF, b"\xff" * 184)
    pcr_end = _ts_packet(0x1011, b"", pcr_base=90_000 * (10 + duration_sec))
    packets = [pat_pkt, pmt_pkt, pcr_start, filler, filler, pcr_end]
    prefix = b"\x00\x00\x00\x00" if m2ts else b""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"".join(prefix + p for p in packets))
    return path


def _riff_chunk(fourcc: bytes, body: bytes) -> bytes:
    pad = b"\x00" if len(body) % 2 else b""
    return fourcc + struct.pack("<I", len(body)) + body + pad


def _make_avi(path: Path, *, duration_sec: int, sub_name: str) -> Path:
    # avih: 25 fps -> 40000 usec/frame
    avih = _riff_chunk(b"avih", struct.pack("<5I", 40_000, 0, 0, 0, duration_sec * 25) + b"\x00" * 36)
    strh = _riff_chunk(b"strh", b"txts" + b"xsub" + b"\x00" * 48)
    strn = _riff_chunk(b"strn", sub_name.encode("utf-8") + b"\x00")
    strl = _riff_chunk(b"LIST", b"strl" + strh + strn)
    hdrl = _riff_chunk(b"LIST", b"hdrl" + avih + strl)
    riff = _riff_chunk(b"RIFF", b"AVI " + hdrl)
    path.write_bytes(riff)
    return path


def _make_asf(path: Path, *, duration_sec: int) -> Path:
    file_props_guid = b"\xa1\xdc\xab\x8c\x47\xa9\xcf\x11\x8e\xe4\x00\xc0\x0c\x20\x53\x65"
    hdr_guid = b"\x30\x26\xb2\x75\x8e\x66\xcf\x11\xa6\xd9\x00\xaa\x00\x62\xce\x6c"
    preroll_ms = 3000
    play_dur = (duration_sec + 3) * 10_000_000
    body = b"\x00" * 40 + struct.pack("<Q", play_dur) + b"\x00" * 8 + struct.pack("<Q", preroll_ms) + b"\x00" * 16
    fp_obj = file_props_guid + struct.pack("<Q", 24 + len(body)) + body
    hdr = hdr_guid + struct.pack("<Q", 30 + len(fp_obj)) + struct.pack("<I2B", 1, 1, 2) + fp_obj
    path.write_bytes(hdr)
    return path


def _make_flv(path: Path, *, duration_sec: float) -> Path:
    meta = b"\x02\x00\x0aonMetaData\x08\x00\x00\x00\x01\x00\x08duration\x00" + struct.pack(">d", duration_sec)
    tag = bytes([18]) + len(meta).to_bytes(3, "big") + b"\x00\x00\x00\x00\x00\x00\x00" + meta
    path.write_bytes(b"FLV\x01\x05\x00\x00\x00\x09\x00\x00\x00\x00" + tag)
    return path


def test_probe_media_supports_ts_m2ts_avi_wmv_flv_and_mks_vtt_external(tmp_path):
    # 1. 标准 188B HDTV .ts 含 DVB 中文字幕 (tag 0x59)
    ts_file = _make_ts_or_m2ts(
        tmp_path / "show.ts",
        m2ts=False,
        stream_type=0x06,
        desc=bytes([0x59, 0x08]) + b"chi\x10\x00\x01\x00\x01",
        duration_sec=2700,
    )
    p_ts = probe_media(ts_file)
    assert p_ts.has_chinese_subtitle is True
    assert abs((p_ts.duration_seconds or 0) - 2700.0) < 2.0

    # 2. 192B 蓝光 .m2ts 含 HDMV PGS 中文字幕 (stream_type 0x90 + tag 0x0A)
    m2ts_file = _make_ts_or_m2ts(
        tmp_path / "remux.m2ts",
        m2ts=True,
        stream_type=0x90,
        desc=bytes([0x0A, 0x04]) + b"zho\x00",
        duration_sec=7200,
    )
    p_m2ts = probe_media(m2ts_file)
    assert p_m2ts.has_chinese_subtitle is True
    assert abs((p_m2ts.duration_seconds or 0) - 7200.0) < 2.0

    # 3. RIFF .avi 含内封中文字幕轨与片长
    avi_file = _make_avi(tmp_path / "classic.avi", duration_sec=5400, sub_name="简体中文字幕")
    p_avi = probe_media(avi_file)
    assert p_avi.has_chinese_subtitle is True
    assert abs((p_avi.duration_seconds or 0) - 5400.0) < 2.0

    # 4. ASF .wmv 与 .flv 片长探测
    wmv_file = _make_asf(tmp_path / "clip.wmv", duration_sec=3600)
    assert abs((probe_media(wmv_file).duration_seconds or 0) - 3600.0) < 2.0

    flv_file = _make_flv(tmp_path / "stream.flv", duration_sec=1800.5)
    assert abs((probe_media(flv_file).duration_seconds or 0) - 1800.5) < 1.0

    # 5. 外挂 .vtt 与 .mks 中文字幕识别
    rmvb = tmp_path / "老电影 (1998).rmvb"
    rmvb.write_bytes(b"rmvb-data")
    vtt = tmp_path / "老电影 (1998).vtt"
    vtt.write_text("WEBVTT\n\n00:00:01.000 --> 00:00:04.000\n这是一段外挂中文字幕内容\n", encoding="utf-8")
    assert find_external_chinese_subtitle(rmvb) == vtt

    ts_vid = tmp_path / "剧场版 (2020).ts"
    ts_vid.write_bytes(b"ts-data")
    mks = _make_mkv(tmp_path / "剧场版 (2020).mks", duration_sec=5400.0, tracks=[(17, "chi", "简体")])
    assert find_external_chinese_subtitle(ts_vid) == mks


def test_backfill_handles_all_video_formats_and_skips_only_disc_structures(tmp_path):
    lib = tmp_path / "lib"
    # 独立非 mkv/mp4 视频（.rmvb / .avi / .ts / 独立 Remux .m2ts）都应纳入扫描
    write_file(lib, "无间道 (2002)/无间道 (2002).rmvb", 64)
    write_file(lib, "老友记 (1994)/Season 1/老友记 S01E01.avi", 64)
    write_file(lib, "独立重混 (2023)/独立重混 (2023).m2ts", 64)
    # 蓝光 BDMV / DVD VIDEO_TS / ISO 原盘应跳过
    write_file(lib, "爆裂鼓手 (2014)/BDMV/STREAM/00001.m2ts", 64)
    write_file(lib, "霸王别姬 (1993)/VIDEO_TS/VTS_01_1.VOB", 64)
    write_file(lib, "寻梦环游记 (2017)/寻梦环游记 (2017).iso", 64)

    cfg = AppConfig(data_dir=str(tmp_path / "data"), subtitles=SubtitlesConfig(enabled=True))
    results = SubtitleService(cfg).backfill_library(lib, dry_run=True)
    text = "\n".join(r.message for r in results)
    assert "无间道 (2002).rmvb" in text
    assert "老友记 S01E01.avi" in text
    assert "独立重混 (2023).m2ts" in text
    assert "00001.m2ts" not in text
    assert "VTS_01_1.VOB" not in text
    assert ".iso" not in text


def test_sub_library_filter_supports_fuzzy_punctuation_season_and_typo_matching(tmp_path):
    lib = tmp_path / "lib"
    write_file(lib, "哈利·波特 (2026)/Season 1/哈利·波特 S01E01.mkv", 64)
    write_file(lib, "一级方程式：疾速争胜 (2019)/Season 4/一级方程式：疾速争胜 - S04E01.mkv", 64)
    write_file(lib, "一级方程式：疾速争胜 (2019)/Season 1/一级方程式：疾速争胜 - S01E01.mkv", 64)
    write_file(lib, "F1：狂飙飞车 (2025)/F1：狂飙飞车 (2025).mkv", 64)
    write_file(lib, "Inception (2010)/Inception (2010).mkv", 64)

    svc = SubtitleService(AppConfig(data_dir=str(tmp_path / "data"), subtitles=SubtitlesConfig(enabled=True)))

    def matched_names(q: str) -> str:
        return "\n".join(r.message for r in svc.backfill_library(lib, query_filter=q, dry_run=True))

    # 1. 忽略中点/冒号/空格
    assert "哈利·波特 S01E01.mkv" in matched_names("哈利波特")
    assert "F1：狂飙飞车 (2025).mkv" in matched_names("f1 狂飙")

    # 2. 中文季集别名（「第四季」「第4季」「S04」匹配 Season 4，不误命中 Season 1）
    s4_cn = matched_names("一级方程式第四季")
    assert "S04E01.mkv" in s4_cn and "S01E01.mkv" not in s4_cn
    s4_en = matched_names("一级方程式 s4")
    assert "S04E01.mkv" in s4_en and "S01E01.mkv" not in s4_en

    # 3. 缩写/跳跃子序列模糊兜底（「一级争胜」→「一级方程式：疾速争胜」）
    abbr = matched_names("一级争胜")
    assert "一级方程式：疾速争胜" in abbr and "狂飙飞车" not in abbr

    # 4. 英文轻微拼写容错（「incepiton」→「Inception」）
    typo = matched_names("incepiton")
    assert "Inception (2010).mkv" in typo and "哈利·波特" not in typo

    # 5. 完全无关关键词仍返回无匹配
    assert "没有找到可检查的视频" in matched_names("完全不存在的电影xyz")
