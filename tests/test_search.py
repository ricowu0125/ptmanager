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
