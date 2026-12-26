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
