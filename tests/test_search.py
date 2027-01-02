from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path

from ptmanager.botcmd import CommandActions, execute
from ptmanager.config import AppConfig, PathConfig, QbConfig, SearchSiteConfig, SiteConfig
from ptmanager.db import Database
from ptmanager.llmconfig import configure
from ptmanager.models import DOWNLOAD_TAG, RESEED_TAG, SearchHit
from ptmanager.search import SearchService, parse_download_args, parse_search_args
from ptmanager.sites.nexusphp import parse_search_results
from ptmanager.store import ConfigStore

from helpers import FakeQB, make_torrent


_AUDIENCES_SAMPLE_HTML = """
<div class="userbar"><a href="userdetails.php?id=27728">rico</a></div>
<table class="torrents">
<tr data-torrent-row="1" data-torrent-id="763708" data-size-bytes="19390206204" data-seeders="257">
  <td class="embedded torrent-title-cell">
    <a class="torrent-title-link" title="Harry Potter S01E01-E02 2026 2160p AMZN WEB-DL" href="details.php?id=763708&amp;hit=1"><b>Harry Potter S01E01-E02...</b></a>
    <img class="pro_free" src="pic/trans.gif" alt="Free" />
    <br /><span class="torrent-subtitle-line"><span class="torrent-subtitle-tags"><span class="tags tgf">官方</span></span><span class="torrent-subtitle-text">哈利·波特(剧版) 第一季 【第1-2集】【中英双语字幕】</span></span>
  </td>
  <td><a href="download.php?id=763708" title="下载本种">dl</a></td>
  <td class="rowfollow"><b><a href="details.php?id=763708&amp;hit=1&amp;cmtpage=1#startcomments">9</a></b></td>
  <td class="rowfollow">21时<br />16分</td>
  <td class="rowfollow">18.06<br />GB</td>
  <td class="rowfollow"><b><a href="details.php?id=763708&amp;hit=1&amp;dllist=1#seeders">257</a></b></td>
  <td class="rowfollow"><b><a href="details.php?id=763708&amp;hit=1&amp;dllist=1#leechers">11</a></b></td>
</tr>
<tr data-torrent-row="1" data-torrent-id="763733">
  <td class="embedded">
    <a href="details.php?id=763733&amp;hit=1" title="Harry Potter S01E02 1080p WEB-DL"><b>Harry Potter S01E02</b></a>
    <img class="pro_free2up" src="pic/trans.gif" alt="2X Free" />
    <br />哈利·波特 第2集 1080p 官字组</td>
  <td><a href="download.php?id=763733">dl</a></td>
  <td class="rowfollow"><a href="details.php?id=763733&amp;cmtpage=1#startcomments">3</a></td>
  <td class="rowfollow">3时</td>
  <td class="rowfollow">7.95<br />GB</td>
  <td class="rowfollow"><span class="red">0</span></td>
  <td class="rowfollow">2</td>
</tr>
</table>
"""


class _FakeAdapter:
    def __init__(self, hits: list[SearchHit], torrents: dict[str, bytes]):
        self._hits = hits
        self._torrents = torrents

    @contextmanager
    def open_client(self):
        yield object()

    def search(self, _client, _query: str) -> list[SearchHit]:
        return list(self._hits)

    def download(self, _client, hit: SearchHit) -> bytes:
        return self._torrents[hit.torrent_id]


def test_parse_search_results_preserves_real_title_and_extracts_metadata():
    hits = parse_search_results(_AUDIENCES_SAMPLE_HTML, "audiences_me", site_name="观众")
    assert len(hits) == 2

    first = hits[0]
    assert first.torrent_id == "763708"
    assert first.name == "Harry Potter S01E01-E02 2026 2160p AMZN WEB-DL"
    assert first.subtitle == "哈利·波特(剧版) 第一季 【第1-2集】【中英双语字幕】"
    assert first.discount == "Free"
    assert first.size_bytes == 19390206204
    assert first.seeders == 257
    assert first.leechers == 11
    assert first.site_name == "观众"

    second = hits[1]
    assert second.torrent_id == "763733"
    assert second.name == "Harry Potter S01E02 1080p WEB-DL"
    assert "第2集" in second.subtitle
    assert second.discount == "2xFree"
    assert second.size_text == "7.95 GB"
    assert second.seeders == 0
    assert second.leechers == 2


def test_search_caches_results_and_download_pushes_to_qb_with_subfolder(tmp_path):
    raw_a = make_torrent("Dune.Part.Two.2024.2160p", [(("Dune.Part.Two.2024.mkv",), 120)], source=b"siteA")
    raw_b = make_torrent("Dune.Part.Two.2024.1080p", [(("Dune.1080p.mkv",), 60)], source=b"siteA")
    site = SiteConfig(
        id="aud",
        name="观众",
        url="https://aud.test",
        cookie="uid=1; pass=abc",
        search=SearchSiteConfig(enabled=False),  # 即使自动辅种搜索关闭，手动搜索也会兜底使用有 Cookie 的站点
    )
    config = AppConfig(
        data_dir=str(tmp_path / "data"),
        qbittorrent=QbConfig(enforce_subfolder=True),
        paths=PathConfig(qb_prefix="", local_prefix="/share/Public/Media/Audio"),
        sites=[site],
    )
    db = Database(tmp_path / "data" / "pt.db")
    hits = [
        SearchHit("aud", "101", "Dune.Dead.2024", site_name="观众", size_text="10.0 GB", seeders=0, leechers=1),
        SearchHit("aud", "102", "Dune.Part.Two.2024.2160p", site_name="观众", size_text="22.5 GB", seeders=95, leechers=4, discount="Free"),
        SearchHit("aud", "103", "Dune.Part.Two.2024.1080p", site_name="观众", size_text="8.0 GB", seeders=30, leechers=2),
    ]
    adapter = _FakeAdapter(hits, {"102": raw_a, "103": raw_b})
    service = SearchService(config, db, adapter_factory=lambda _s: adapter)

    cached, results = service.search("Dune")
    # 有做种的排在 0 做种前面，且按做种数降序
    assert [h.torrent_id for h in cached] == ["102", "103", "101"]
    assert any("[Free]" in item.message and "↑95" in item.message for item in results)

    # 模拟热重启后用新 SearchService 实例按编号下载推送到 qB
    qb = FakeQB()
    fresh_service = SearchService(config, db, adapter_factory=lambda _s: adapter)
    dl_results = fresh_service.download_by_indices(qb, [1])
    assert len(qb.added) == 1
    added = qb.added[0]
    assert added["save_path"] == "/share/Public/Media/Audio"
    assert added["stopped"] is False
    assert added["content_layout"] == "Subfolder"
    assert DOWNLOAD_TAG in added["tags"]
    assert RESEED_TAG not in added["tags"]
    assert "from-aud" in added["tags"]
    assert any("已推送到 qBittorrent 开始下载" in item.message for item in dl_results)

    # 重复推送同一个种子时自动去重提示
    again = fresh_service.download_by_indices(qb, [1])
    assert len(qb.added) == 1
    assert any("已在 qBittorrent 中" in item.message for item in again)


def test_search_and_download_prefers_healthy_free_torrent(tmp_path):
    raw_normal = make_torrent("Show.S01E03.Normal", [(("ep3.mkv",), 80)], source=b"n")
    raw_free = make_torrent("Show.S01E03.Free", [(("ep3.mkv",), 90)], source=b"f")
    site = SiteConfig(
        id="aud",
        name="观众",
        url="https://aud.test",
        cookie="uid=1",
        search=SearchSiteConfig(enabled=True),
    )
    config = AppConfig(
        data_dir=str(tmp_path / "data"),
        paths=PathConfig(qb_prefix="/downloads", local_prefix=str(tmp_path / "down")),
        sites=[site],
    )
    db = Database(tmp_path / "data" / "pt.db")
    hits = [
        SearchHit("aud", "201", "Show.S01E03.Normal", site_name="观众", size_text="12 GB", seeders=120, leechers=3, discount=""),
        SearchHit("aud", "202", "Show.S01E03.Free", site_name="观众", size_text="14 GB", seeders=40, leechers=5, discount="Free"),
    ]
    adapter = _FakeAdapter(hits, {"201": raw_normal, "202": raw_free})
    qb = FakeQB()
    results = SearchService(config, db, adapter_factory=lambda _s: adapter).search_and_download(qb, "Show S01E03")

    assert len(qb.added) == 1
    assert qb.added[0]["save_path"] == "/downloads"
    assert qb.added[0]["filename"] == "aud-202.torrent"
    assert any("Show.S01E03.Free" in item.message for item in results)
    assert any("其他候选" in item.message for item in results)


def test_arg_parsers_and_bot_commands_and_llm_search_intents(tmp_path):
    assert parse_search_args("哈利波特 2160p") == ("哈利波特 2160p", None, False)
    assert parse_search_args("go 哈利波特 S01E03") == ("哈利波特 S01E03", None, True)
    assert parse_search_args("@audiences_me 沙丘 2") == ("沙丘 2", "audiences_me", False)
    assert parse_search_args("--site aud go 沙丘") == ("沙丘", "aud", True)

    assert parse_download_args("") == ([], None, None)
    assert parse_download_args("1 3") == ([1, 3], None, None)
    assert parse_download_args("2, 4") == ([2, 4], None, None)
    assert parse_download_args("audiences_me 763708") == ([], "audiences_me", "763708")
    assert parse_download_args("audiences_me:763708") == ([], "audiences_me", "763708")

    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text("telegram:\n  allowed_user_ids: [1]\n", encoding="utf-8")
    store = ConfigStore(cfg_path)
    seen: list[tuple[str, str]] = []
    actions = CommandActions(
        status=lambda: "ok",
        checkin=lambda _s: "ok",
        link=lambda _g: "ok",
        reseed=lambda _g: "ok",
        reload=lambda: "ok",
        update=lambda: "ok",
        configure=lambda _t: "ok",
        search=lambda arg: (seen.append(("search", arg)), f"S:{arg}")[1],
        download=lambda arg: (seen.append(("dl", arg)), f"D:{arg}")[1],
    )
    assert execute("/search 哈利波特", 1, store, actions) == "S:哈利波特"
    assert execute("/s go 沙丘", 1, store, actions) == "S:go 沙丘"
    assert execute("/dl 1 2", 1, store, actions) == "D:1 2"
    assert execute("/download aud:763708", 1, store, actions) == "D:aud:763708"
    assert seen == [
        ("search", "哈利波特"),
        ("search", "go 沙丘"),
        ("dl", "1 2"),
        ("dl", "aud:763708"),
    ]

    # DeepSeek 意图路由：search_download 与 download
    class _StubLlm:
        def __init__(self, payload: dict):
            self.payload = payload

        def complete_json(self, _sys: str, _user: str) -> dict:
            return self.payload

    dispatched: list[tuple[str, dict]] = []
    out = configure(
        store,
        "帮我搜一下沙丘2 2160p直接下到qb",
        client=_StubLlm({"intent": "search_download", "action_query": "沙丘2 2160p", "reply": "马上搜索并推送给 qB"}),
        dispatch=lambda intent, data: (dispatched.append((intent, data)), "已推送到 qB")[1],
    )
    assert dispatched[0][0] == "search_download"
    assert dispatched[0][1]["action_query"] == "沙丘2 2160p"
    assert "已推送到 qB" in out


def test_download_from_uploaded_torrent_file_detects_site_from_tracker_and_dedupes(tmp_path):
    raw = make_torrent(
        "Interstellar.2014.2160p.REMUX",
        [(("Interstellar.2014.mkv",), 500)],
        source=b"aud",
        announce=b"https://t.audiences.me/announce.php?passkey=secret",
    )
    site = SiteConfig(id="audiences_me", name="观众", url="https://audiences.me", cookie="uid=1")
    config = AppConfig(
        data_dir=str(tmp_path / "data"),
        qbittorrent=QbConfig(enforce_subfolder=True),
        paths=PathConfig(qb_prefix="/downloads", local_prefix=str(tmp_path / "down")),
        sites=[site],
    )
    db = Database(tmp_path / "data" / "pt.db")
    qb = FakeQB()
    service = SearchService(config, db)

    res = service.download_from_file(qb, raw, filename="Interstellar.torrent")
    assert len(qb.added) == 1
    assert qb.added[0]["save_path"] == "/downloads"
    assert qb.added[0]["content_layout"] == "Subfolder"
    assert qb.added[0]["stopped"] is False
    assert DOWNLOAD_TAG in qb.added[0]["tags"]
    assert "from-audiences_me" in qb.added[0]["tags"]
    assert any("来自 观众" in item.message and "Interstellar.2014.2160p.REMUX" in item.message for item in res)

    # 重复上传同一份种子自动提示已存在
    dup = service.download_from_file(qb, raw, filename="Interstellar.torrent")
    assert len(qb.added) == 1
    assert any("已在 qBittorrent 中" in item.message for item in dup)

    # 非法文件给出清晰错误
    bad = service.download_from_file(qb, b"<html>not a torrent</html>", filename="bad.torrent")
    assert bad[0].level == "error"
    assert "解析失败" in bad[0].message


def test_download_from_urls_handles_site_details_passkey_external_and_magnet(tmp_path):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading
    from ptmanager.config import HttpConfig

    raw_site = make_torrent("Dune.2021.2160p", [(("Dune.mkv",), 300)], source=b"s1")
    raw_pk = make_torrent("Arrival.2016.2160p", [(("Arrival.mkv",), 250)], source=b"s2")
    raw_ext = make_torrent("Blade.Runner.2049", [(("BR2049.mkv",), 400)], source=b"ext")
    seen_reqs: list[dict[str, str]] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen_reqs.append(
                {
                    "path": self.path,
                    "cookie": "; ".join(self.headers.get_all("Cookie") or []),
                    "ua": self.headers.get("User-Agent", ""),
                }
            )
            if self.path == "/download.php?id=763708":
                self.send_response(200)
                self.send_header("Content-Type", "application/x-bittorrent")
                self.end_headers()
                self.wfile.write(raw_site)
                return
            if self.path == "/download.php?id=888&passkey=secret_pk_123":
                self.send_response(200)
                self.send_header("Content-Type", "application/x-bittorrent")
                self.end_headers()
                self.wfile.write(raw_pk)
                return
            if self.path == "/files/br2049.torrent":
                self.send_response(200)
                self.send_header("Content-Type", "application/x-bittorrent")
                self.end_headers()
                self.wfile.write(raw_ext)
                return
            self.send_response(403)
            self.end_headers()
            self.wfile.write(b"Just a moment...")

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{port}"
        custom_ua = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/134.0.0.0 Safari/537.36"
        site_with_cookie = SiteConfig(id="aud", name="观众", url=base, cookie="c_secure_uid=42")
        config = AppConfig(
            data_dir=str(tmp_path / "data"),
            http=HttpConfig(user_agent=custom_ua),
            paths=PathConfig(qb_prefix="/downloads", local_prefix=str(tmp_path / "down")),
            sites=[site_with_cookie],
        )
        db = Database(tmp_path / "data" / "pt.db")
        qb = FakeQB()
        service = SearchService(config, db)

        # 1) 站点详情页 URL 自动转为 download.php 并带出 Cookie + 通用 UA
        res1 = service.download_from_url(qb, f"{base}/details.php?id=763708&hit=1")
        assert res1[0].level == "ok"
        assert "Dune.2021.2160p" in res1[0].message
        assert seen_reqs[0]["path"] == "/download.php?id=763708"
        assert "c_secure_uid=42" in seen_reqs[0]["cookie"]
        assert seen_reqs[0]["ua"] == custom_ua

        # 2) 无 Cookie 站点，但链接带 passkey -> 直接下载成功；不带 passkey -> 清晰提示；失败不泄露 passkey
        site_no_cookie = SiteConfig(id="hdh", name="HDHome", url=base, cookie="")
        svc_no_ck = SearchService(config.model_copy(update={"sites": [site_no_cookie]}), db)
        res2 = svc_no_ck.download_from_url(qb, f"{base}/download.php?id=888&passkey=secret_pk_123")
        assert res2[0].level == "ok"
        assert "Arrival.2016.2160p" in res2[0].message

        res_missing_auth = svc_no_ck.download_from_url(qb, f"{base}/download.php?id=888")
        assert res_missing_auth[0].level == "error"
        assert "Cookie" in res_missing_auth[0].message

        res_403 = svc_no_ck.download_from_url(qb, f"{base}/blocked?passkey=secret_pk_123")
        assert res_403[0].level == "error"
        assert "secret_pk_123" not in res_403[0].message

        # 3) 未配置外部域名直链 -> 同样正常下载并推送
        svc_ext = SearchService(config.model_copy(update={"sites": []}), db)
        res_ext = svc_ext.download_from_url(qb, f"{base}/files/br2049.torrent")
        assert res_ext[0].level == "ok"
        assert "Blade.Runner.2049" in res_ext[0].message

        # 4) 磁力链（40 位 hex 与 32 位 base32）+ 去重
        hex_magnet = "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=Oppenheimer+2023"
        res_mag = service.download_from_url(qb, hex_magnet)
        assert res_mag[0].level == "ok"
        assert "Oppenheimer 2023" in res_mag[0].message
        assert len(qb.added_urls) == 1
        assert qb.added_urls[0]["content_layout"] == "Subfolder"
        assert qb.added_urls[0]["stopped"] is False

        dup_mag = service.download_from_url(qb, hex_magnet)
        assert dup_mag[0].level == "info"
        assert "已在 qBittorrent 中" in dup_mag[0].message

        b32_magnet = "magnet:?xt=urn:btih:MFRGGZDFMZTWQ2LKNNWG23TPOBYXE43U&dn=Base32Movie"
        res_b32 = service.download_from_url(qb, b32_magnet)
        assert res_b32[0].level == "ok"
        assert len(qb.added_urls) == 2
        assert len(qb.added_urls[1]["hash"]) == 40
    finally:
        server.shutdown()
        server.server_close()


def test_direct_url_paste_routes_to_download_without_llm_and_telegram_torrent_upload(tmp_path):
    import json
    import httpx
    from ptmanager.config import TelegramConfig
    from ptmanager.qbittorrent import QbittorrentClient
    from ptmanager.search import extract_download_urls
    from ptmanager.telegram import BotReply, TelegramBot, TorrentUpload

    # 纯下载链接直接拦截走 download，不发给 DeepSeek（避免泄露 passkey）
    assert extract_download_urls("https://audiences.me/download.php?id=12&passkey=abc", strict_torrent_only=True) == [
        "https://audiences.me/download.php?id=12&passkey=abc"
    ]
    assert extract_download_urls("https://audiences.me/details.php?id=763708&hit=1", strict_torrent_only=True) == [
        "https://audiences.me/details.php?id=763708&hit=1"
    ]
    assert extract_download_urls(
        "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567",
        strict_torrent_only=True,
    )
    # 站点配置消息不得被误拦截为下载链接
    assert extract_download_urls("https://audiences.me/index.php cookie: uid=1", strict_torrent_only=True) == []
    assert extract_download_urls("https://audiences.me", strict_torrent_only=True) == []

    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text("telegram:\n  allowed_user_ids: [1]\n", encoding="utf-8")
    store = ConfigStore(cfg_path)
    routed: list[tuple[str, str]] = []
    actions = CommandActions(
        status=lambda: "ok",
        checkin=lambda _s: "ok",
        link=lambda _g: "ok",
        reseed=lambda _g: "ok",
        reload=lambda: "ok",
        update=lambda: "ok",
        configure=lambda t: (routed.append(("llm", t)), "LLM")[1],
        download=lambda a: (routed.append(("dl", a)), "DL")[1],
    )
    assert execute("https://hdhome.org/download.php?id=55&passkey=pk", 1, store, actions) == "DL"
    assert execute("https://audiences.me/index.php cookie: uid=1", 1, store, actions) == "LLM"
    assert routed == [
        ("dl", "https://hdhome.org/download.php?id=55&passkey=pk"),
        ("llm", "https://audiences.me/index.php cookie: uid=1"),
    ]

    # Telegram 上传 .torrent 文件接收、权限校验与回复
    raw_torrent = make_torrent("Uploaded.Movie.2026", [(("Uploaded.Movie.2026.mkv",), 128)], source=b"tg")
    sent_messages: list[str] = []
    received_uploads: list[TorrentUpload] = []

    def tg_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/getUpdates"):
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": [
                        {
                            "update_id": 100,
                            "message": {
                                "from": {"id": 999},
                                "chat": {"id": 999},
                                "document": {
                                    "file_id": "bad_stranger",
                                    "file_name": "stranger.torrent",
                                    "file_size": 100,
                                },
                            },
                        },
                        {
                            "update_id": 101,
                            "message": {
                                "from": {"id": 5},
                                "chat": {"id": 5},
                                "document": {
                                    "file_id": "too_big",
                                    "file_name": "huge.torrent",
                                    "file_size": 20 * 1024 * 1024,
                                },
                            },
                        },
                        {
                            "update_id": 102,
                            "message": {
                                "from": {"id": 5},
                                "chat": {"id": 5},
                                "document": {
                                    "file_id": "valid_tid",
                                    "file_name": "Uploaded.Movie.2026.torrent",
                                    "file_size": len(raw_torrent),
                                    "mime_type": "application/x-bittorrent",
                                },
                            },
                        },
                    ],
                },
            )
        if path.endswith("/getFile"):
            return httpx.Response(200, json={"ok": True, "result": {"file_path": "documents/file_1.torrent"}})
        if path.endswith("/documents/file_1.torrent"):
            return httpx.Response(200, content=raw_torrent)
        if path.endswith("/sendMessage"):
            sent_messages.append(json.loads(request.content.decode("utf-8"))["text"])
        return httpx.Response(200, json={"ok": True, "result": {}})

    bot_cfg = AppConfig(telegram=TelegramConfig(token="123:abc", allowed_user_ids=[5]))
    bot = TelegramBot(lambda: bot_cfg, transport=httpx.MockTransport(tg_handler))
    bot.poll_once(
        lambda _u, _t: "",
        on_torrent=lambda _u, up: (received_uploads.append(up), BotReply(f"收到:{up.filename}"))[1],
        timeout=0,
    )
    assert len(received_uploads) == 1
    assert received_uploads[0].filename == "Uploaded.Movie.2026.torrent"
    assert received_uploads[0].data == raw_torrent
    assert any("超过 16 MB" in msg for msg in sent_messages)
    assert any("收到:Uploaded.Movie.2026.torrent" in msg for msg in sent_messages)

    # QbittorrentClient.add_url 表单参数校验
    qb_calls: list[tuple[str, str]] = []

    def qb_handler(request: httpx.Request) -> httpx.Response:
        qb_calls.append((request.url.path, request.content.decode("utf-8")))
        if request.url.path == "/api/v2/app/version":
            return httpx.Response(200, text="v5.0.4")
        return httpx.Response(200, text="Ok.")

    qb_client = QbittorrentClient("http://127.0.0.1:8080", "", "")
    qb_client._client = httpx.Client(base_url="http://127.0.0.1:8080", transport=httpx.MockTransport(qb_handler))
    try:
        qb_client.add_url(
            "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567",
            save_path="/downloads",
            category="",
            tags=[DOWNLOAD_TAG],
            stopped=False,
            content_layout="Subfolder",
        )
    finally:
        qb_client.close()
    add_body = next(body for path, body in qb_calls if path == "/api/v2/torrents/add")
    assert "urls=magnet" in add_body
    assert "contentLayout=Subfolder" in add_body
    assert "savepath=%2Fdownloads" in add_body
    assert "tags=ptmanager-dl" in add_body
    assert "stopped=" not in add_body
