from ptmanager.config import AppConfig, ReSeedConfig
from ptmanager.db import Database
from ptmanager.reseed import ReseedService
from ptmanager.timeutil import now_text
from ptmanager.torrent import parse_torrent

from helpers import FakeQB, add_completed, make_torrent, write_file


def _service(tmp_path, **reseed):
    watch = tmp_path / "watch"
    mirror = tmp_path / "mirror"
    watch.mkdir()
    mirror.mkdir()
    options = {
        "watch_dir": str(watch),
        "mirror_root": str(mirror),
        "pause_seconds": 0,
        "min_total_bytes": 1,
        "min_largest_file_bytes": 1,
        "mismatch_grace_seconds": 60,
    }
    options.update(reseed)
    config = AppConfig(
        data_dir=str(tmp_path / "data"),
        reseed=ReSeedConfig(**options),
    )
    db = Database(tmp_path / "data" / "pt.db")
    return ReseedService(config, db), db, watch, mirror


def test_same_layout_adds_against_the_original_save_path(tmp_path):
    save = tmp_path / "down"
    write_file(save, "Movie/a.mkv", 100)
    service, db, watch, _mirror = _service(tmp_path)
    local = make_torrent("Movie", [(("a.mkv",), 100)], source=b"local")
    remote = make_torrent("Movie", [(("a.mkv",), 100)], source=b"remote")
    local_hash = parse_torrent(local).infohash
    (watch / "remote.torrent").write_bytes(remote)
    fake = FakeQB()
    add_completed(fake, local_hash, "Movie", "movies", save, [("Movie/a.mkv", 100)])

    results = service.run(fake)
    assert fake.added[0]["save_path"] == str(save)
    assert fake.added[0]["stopped"] is True
    assert "ptmanager-reseed" in fake.added[0]["tags"]
    assert fake.rechecked == [parse_torrent(remote).infohash]
    assert any(item.message.startswith("已添加") for item in results)
    assert db.recent_reseed(1)[0]["status"] == "checking"


def test_different_root_is_hardlinked_under_mirror_root(tmp_path):
    save = tmp_path / "down"
    src = write_file(save, "Movie/a.mkv", 80)
    service, _db, watch, mirror = _service(tmp_path)
    local = make_torrent("Movie", [(("a.mkv",), 80)], source=b"local")
    remote = make_torrent("Other", [(("a.mkv",), 80)], source=b"remote")
    remote_hash = parse_torrent(remote).infohash
    (watch / "remote.torrent").write_bytes(remote)
    fake = FakeQB()
    add_completed(fake, parse_torrent(local).infohash, "Movie", "movies", save, [("Movie/a.mkv", 80)])

    service.run(fake)
    linked = mirror / remote_hash / "Other" / "a.mkv"
    assert linked.stat().st_ino == src.stat().st_ino
    assert fake.added[0]["save_path"] == str(mirror / remote_hash)


def test_unrelated_torrent_is_not_added(tmp_path):
    save = tmp_path / "down"
    write_file(save, "Movie/a.mkv", 40)
    service, _db, watch, mirror = _service(tmp_path)
    local = make_torrent("Movie", [(("a.mkv",), 40)], source=b"local")
    remote = make_torrent("Other", [(("b.mkv",), 40)], source=b"remote")
    (watch / "remote.torrent").write_bytes(remote)
    fake = FakeQB()
    add_completed(fake, parse_torrent(local).infohash, "Movie", "movies", save, [("Movie/a.mkv", 40)])
    service.run(fake)
    assert fake.added == []
    assert list(mirror.iterdir()) == []


def test_promote_starts_completed_and_drops_mismatch_without_deleting_bytes(tmp_path):
    service, db, _watch, _mirror = _service(tmp_path, mismatch_grace_seconds=0)
    fake = FakeQB()
    fake.torrents_data.append(
        {
            "hash": "donehash",
            "name": "Done",
            "progress": 1,
            "state": "stoppedUP",
            "save_path": "/tmp",
            "category": "pt-reseed",
            "tags": "ptmanager-reseed",
        }
    )
    fake.torrents_data.append(
        {
            "hash": "badhash",
            "name": "Bad",
            "progress": 0.2,
            "state": "stoppedDL",
            "save_path": "/tmp",
            "category": "pt-reseed",
            "tags": "ptmanager-reseed",
        }
    )
    fake.torrents_data.append(
        {
            "hash": "busyhash",
            "name": "Busy",
            "progress": 0.4,
            "state": "checkingDL",
            "save_path": "/tmp",
            "category": "pt-reseed",
            "tags": "ptmanager-reseed",
        }
    )
    old = "2000-01-01 00:00:00"
    for infohash, name in (("donehash", "Done"), ("badhash", "Bad"), ("busyhash", "Busy")):
        db.save_reseed(
            source_hash="src",
            remote_hash=infohash,
            site_id="watch",
            name=name,
            status="checking",
            message="等待",
            save_path="/tmp",
            now=old,
        )

    service.promote(fake)
    assert fake.started == ["donehash"]
    assert fake.deleted == ["badhash"]
    assert db.get_reseed("src", "donehash")["status"] == "seeding"
    assert db.get_reseed("src", "badhash")["status"] == "mismatch"
    assert "文件还在" in db.get_reseed("src", "badhash")["message"] or "磁盘文件还在" in db.get_reseed("src", "badhash")["message"]
    assert db.get_reseed("src", "busyhash")["status"] == "checking"


def test_fresh_incomplete_check_is_not_marked_mismatch(tmp_path):
    service, db, _watch, _mirror = _service(tmp_path, mismatch_grace_seconds=3600)
    fake = FakeQB()
    fake.torrents_data.append(
        {
            "hash": "newhash",
            "name": "New",
            "progress": 0,
            "state": "stoppedDL",
            "save_path": "/tmp",
            "category": "pt-reseed",
            "tags": "ptmanager-reseed",
        }
    )
    db.save_reseed(
        source_hash="src",
        remote_hash="newhash",
        site_id="watch",
        name="New",
        status="checking",
        message="等待",
        save_path="/tmp",
        now=now_text("Asia/Shanghai"),
    )
    service.promote(fake)
    assert fake.deleted == []
    assert db.get_reseed("src", "newhash")["status"] == "checking"


def test_wrapped_local_single_file_reseeds_bare_remote_into_subfolder(tmp_path):
    from ptmanager.bencode import bencode
    from ptmanager.config import PathConfig

    save = tmp_path / "down"
    write_file(save, "Solo.2024/Solo.2024.mkv", 100)
    watch = tmp_path / "watch"
    watch.mkdir()
    remote_raw = bencode(
        {
            b"announce": b"http://tracker.example/announce",
            b"info": {
                b"name": b"Solo.2024.mkv",
                b"piece length": 16384,
                b"pieces": b"\x22" * 20,
                b"length": 100,
                b"source": b"remote-single",
            },
        }
    )
    (watch / "solo.torrent").write_bytes(remote_raw)
    config = AppConfig(
        data_dir=str(tmp_path / "data"),
        paths=PathConfig(qb_prefix="/downloads", local_prefix=str(save)),
        reseed=ReSeedConfig(
            watch_dir=str(watch),
            pause_seconds=0,
            min_total_bytes=1,
            min_largest_file_bytes=1,
        ),
    )
    db = Database(tmp_path / "data" / "pt.db")
    fake = FakeQB()
    add_completed(fake, "local1", "Solo.2024", "", save.parent / ".." / "downloads", [])
    fake.torrents_data[0]["save_path"] = "/downloads"
    fake.files_data["local1"] = [{"name": "Solo.2024/Solo.2024.mkv", "size": 100, "progress": 1}]

    ReseedService(config, db).run(fake)
    assert len(fake.added) == 1
    assert fake.added[0]["save_path"] == "/downloads/Solo.2024"


def test_reseed_load_locals_ignores_torrents_outside_configured_download_dir(tmp_path):
    from ptmanager.reseed import load_locals

    media = tmp_path / "Audio"
    other = tmp_path / "Other"
    write_file(media, "Movie/Movie.mkv", 100)
    write_file(other, "App/installer.dmg", 100)

    fake = FakeQB()
    add_completed(fake, "m1", "Movie", "", media, [("Movie/Movie.mkv", 100)])
    add_completed(fake, "o1", "App", "", other, [("App/installer.dmg", 100)])

    locals_, notes = load_locals(fake, qb_prefix="", local_prefix=str(media))
    assert [item.infohash for item in locals_] == ["m1"]
    assert notes == []


def test_search_for_reports_reseed_status_skips_origin_site_and_notifier_keeps_summary(tmp_path):
    from contextlib import contextmanager
    from ptmanager.config import SearchSiteConfig, SiteConfig
    from ptmanager.models import SearchHit, StepResult
    from ptmanager.service import Notifier

    save = tmp_path / "down"
    write_file(save, "Ratatouille.2007/Ratatouille.2007.mkv", 100)
    local_raw = make_torrent("Ratatouille.2007", [(("Ratatouille.2007.mkv",), 100)], source=b"aud")
    local_hash = parse_torrent(local_raw).infohash

    site_aud = SiteConfig(
        id="aud",
        name="观众",
        url="https://aud.local",
        cookie="uid=1",
        search=SearchSiteConfig(enabled=True),
    )
    site_hdh = SiteConfig(
        id="hdh",
        name="HDHome",
        url="https://hdh.local",
        cookie="uid=2",
        search=SearchSiteConfig(enabled=False),
    )
    config = AppConfig(
        data_dir=str(tmp_path / "data"),
        reseed=ReSeedConfig(pause_seconds=0, min_total_bytes=1, min_largest_file_bytes=1),
        sites=[site_aud, site_hdh],
    )
    db = Database(tmp_path / "data" / "pt.db")
    fake = FakeQB()
    add_completed(fake, local_hash, "Ratatouille.2007.2160p-ADE", "", save, [("Ratatouille.2007/Ratatouille.2007.mkv", 100)])
    fake.add_tags(local_hash, ["from-aud", "ptmanager-dl"])

    queried: list[tuple[str, str]] = []

    class _Adapter:
        def __init__(self, site):
            self.site = site

        @contextmanager
        def open_client(self):
            yield object()

        def search(self, _c, query: str):
            queried.append((self.site.id, query))
            return []

        def download(self, _c, _hit: SearchHit) -> bytes:
            return b""

    res = ReseedService(config, db, adapter_factory=lambda s: _Adapter(s)).search_for(fake, {local_hash})
    # 不再回查来源站 aud，但即使 hdh 配置里写了 enabled=False 也必须自动参与辅种搜索
    assert all(site_id == "hdh" for site_id, _q in queried)
    assert len(queried) >= 1
    assert any("自动辅种已查（HDHome）" in item.message for item in res)

    # Notifier.emit：当同一批结果里有硬链接 ok 时，附带的辅种 info 汇总一并通知；纯空闲 info 保持静默
    sent = []

    class _StubBot:
        def send(self, msg):
            sent.append(msg)

    notifier = Notifier(_StubBot())
    notifier.emit([StepResult("info", "没有新的已完成任务需要硬链接")], title="自动整理与硬链接")
    assert sent == []

    notifier.emit(
        [
            StepResult("ok", "硬链接《美食总动员》：美食总动员 (2007).mkv"),
            StepResult("info", "自动辅种已查（HDHome）：检查 3 个候选，暂无可辅种资源"),
        ],
        title="自动整理与硬链接",
    )
    assert len(sent) == 1
    assert "美食总动员" in sent[0].text
    assert "自动辅种已查（HDHome）" in sent[0].text


def test_reseed_dedupes_cross_seeded_groups_and_skips_same_tracker_domain(tmp_path):
    from contextlib import contextmanager
    from ptmanager.config import SiteConfig

    save = tmp_path / "down"
    write_file(save, "Shared.2024/Shared.2024.mkv", 200)
    write_file(save, "OnlyAud.2025/OnlyAud.2025.mkv", 150)

    h1 = parse_torrent(make_torrent("Shared.2024", [(("Shared.2024.mkv",), 200)], source=b"a")).infohash
    h2 = parse_torrent(make_torrent("Shared.2024", [(("Shared.2024.mkv",), 200)], source=b"b")).infohash
    h3 = parse_torrent(make_torrent("OnlyAud.2025", [(("OnlyAud.2025.mkv",), 150)], source=b"c")).infohash

    site_aud = SiteConfig(id="aud", name="观众", url="https://audiences.me", cookie="uid=1")
    site_hdh = SiteConfig(id="hdh", name="HDHome", url="https://hdhome.org", cookie="uid=2")
    config = AppConfig(
        data_dir=str(tmp_path / "data"),
        reseed=ReSeedConfig(pause_seconds=0, min_total_bytes=1, min_largest_file_bytes=1),
        sites=[site_aud, site_hdh],
    )
    db = Database(tmp_path / "data" / "pt.db")
    fake = FakeQB()
    add_completed(fake, h1, "Shared.2024", "", save, [("Shared.2024/Shared.2024.mkv", 200)])
    add_completed(fake, h2, "Shared.2024", "", save, [("Shared.2024/Shared.2024.mkv", 200)])
    add_completed(fake, h3, "OnlyAud.2025", "", save, [("OnlyAud.2025/OnlyAud.2025.mkv", 150)])
    # Shared.2024 同时在 audiences.me 和 hdhome.org 做种；OnlyAud.2025 只在 audiences.me 做种
    fake.torrent(h1)["tracker"] = "https://t.audiences.me/announce.php?passkey=1"
    fake.torrent(h2)["tracker"] = "https://t.hdhome.org/announce.php?passkey=2"
    fake.torrent(h3)["tracker"] = "https://t.audiences.me/announce.php?passkey=1"

    queried: list[tuple[str, str]] = []

    class _Adapter:
        def __init__(self, site):
            self.site = site

        @contextmanager
        def open_client(self):
            yield object()

        def search(self, _c, query: str):
            queried.append((self.site.id, query))
            return []

        def download(self, _c, _hit) -> bytes:
            return b""

    ReseedService(config, db, adapter_factory=lambda s: _Adapter(s)).run(fake, dry_run=True)
    # Shared.2024 两站都已有，完全跳过；OnlyAud.2025 已有 audiences.me，只查 hdh
    assert queried
    assert all(site_id == "hdh" for site_id, _q in queried)
    assert all("OnlyAud" in q for _s, q in queried)


def test_reseed_size_prefilter_and_auto_proxy_failover(tmp_path):
    from types import SimpleNamespace
    from curl_cffi.requests import exceptions as curl_exc
    from ptmanager.models import FileNode, LocalTorrent, SearchHit
    from ptmanager.reseed import _filter_hits_by_size
    from ptmanager.sites.nexusphp import _SITE_PREFERRED_PROXY, _AutoProxyClient

    gb = 1024**3
    single_movie = LocalTorrent(
        infohash="m1",
        name="Movie.2024",
        category="",
        tags=(),
        save_path="/down",
        files=(FileNode(("Movie.2024", "Movie.2024.mkv"), 20 * gb),),
    )
    season_pack = LocalTorrent(
        infohash="s1",
        name="Show.S01",
        category="",
        tags=(),
        save_path="/down",
        files=(
            FileNode(("Show.S01", "E01.mkv"), 5 * gb),
            FileNode(("Show.S01", "E02.mkv"), 5 * gb),
        ),
    )
    hits = [
        SearchHit("aud", "1", "Wrong.70G", size_bytes=70 * gb),
        SearchHit("aud", "2", "Right.20G", size_bytes=20 * gb + 10 * 1024**2),
        SearchHit("aud", "3", "Small.3G", size_bytes=3 * gb),
        SearchHit("aud", "4", "UnknownSize", size_bytes=0),
    ]
    filtered_single = _filter_hits_by_size(hits, single_movie, [single_movie])
    assert [h.torrent_id for h in filtered_single] == ["2", "4"]

    # 多集合集允许远端更小的单集子集通过初筛
    filtered_pack = _filter_hits_by_size(hits, season_pack, [season_pack])
    assert [h.torrent_id for h in filtered_pack] == ["3", "4"]

    # _AutoProxyClient：主链路超时后自动切到备用代理，并记住首选链路
    _SITE_PREFERRED_PROXY.pop("pthome_test", None)
    tried = []

    class _StubClient:
        def __init__(self, proxy):
            self.proxy = proxy

        def request(self, method, url, **_kw):
            tried.append(self.proxy)
            if self.proxy is None:
                raise curl_exc.ConnectTimeout("timeout")
            return SimpleNamespace(status_code=200, text="ok", content=b"ok", headers={}, url=url)

        def close(self):
            pass

    auto = _AutoProxyClient(
        site_id="pthome_test",
        routes=[None, "http://192.168.1.4:1082"],
        timeout=5,
        headers={},
    )
    auto._clients[None] = _StubClient(None)  # type: ignore[assignment]
    auto._clients["http://192.168.1.4:1082"] = _StubClient("http://192.168.1.4:1082")  # type: ignore[assignment]
    resp1 = auto.get("https://pthome.test/torrents.php")
    assert resp1.status_code == 200
    assert tried == [None, "http://192.168.1.4:1082"]
    assert _SITE_PREFERRED_PROXY["pthome_test"] == "http://192.168.1.4:1082"

    # 第二次直接走已记住的代理，不再浪费直连超时
    tried.clear()
    resp2 = auto.get("https://pthome.test/torrents.php")
    assert resp2.status_code == 200
    assert tried == ["http://192.168.1.4:1082"]
    _SITE_PREFERRED_PROXY.pop("pthome_test", None)


def test_reseed_throttling_single_clean_query_cooldown_days_and_challenge_backoff(tmp_path):
    from contextlib import contextmanager
    from ptmanager.config import SiteConfig
    from ptmanager.reseed import (
        _SITE_CHALLENGE_COOLDOWN_SECONDS,
        _SITE_COOLDOWN_UNTIL,
        _queries,
        clear_site_cooldown,
    )
    from ptmanager.sites.nexusphp import SiteError
    from ptmanager.timeutil import days_ago_text

    # 1) 清洗后的片名+年份只发起 1 次简洁检索，不再发 2 次
    assert _queries("Our.Planet.2019.S01.2160p.NF.WEBRip.DDP5.1.x264-NTb") == ["Our Planet 2019"]

    save = tmp_path / "down"
    write_file(save, "MovieA.2024/MovieA.2024.mkv", 200)
    write_file(save, "MovieB.2023/MovieB.2023.mkv", 180)
    h_a = parse_torrent(make_torrent("MovieA.2024", [(("MovieA.2024.mkv",), 200)], source=b"a")).infohash
    h_b = parse_torrent(make_torrent("MovieB.2023", [(("MovieB.2023.mkv",), 180)], source=b"b")).infohash

    site = SiteConfig(id="aud_throttle", name="观众", url="https://audiences.me", cookie="uid=1")
    config = AppConfig(
        data_dir=str(tmp_path / "data"),
        reseed=ReSeedConfig(
            pause_seconds=0,
            min_total_bytes=1,
            min_largest_file_bytes=1,
            search_cooldown_days=7,
            max_locals_per_run=5,
        ),
        sites=[site],
    )
    db = Database(tmp_path / "data" / "pt.db")
    # MovieA 在 3 天前搜过（处于 7 天冷却内，应跳过）；MovieB 在 10 天前搜过（已过冷却，应搜）
    db.mark_searched("aud_throttle", h_a, days_ago_text("Asia/Shanghai", 3))
    db.mark_searched("aud_throttle", h_b, days_ago_text("Asia/Shanghai", 10))

    fake = FakeQB()
    add_completed(fake, h_a, "MovieA.2024.2160p-GRP", "", save, [("MovieA.2024/MovieA.2024.mkv", 200)])
    add_completed(fake, h_b, "MovieB.2023.1080p-GRP", "", save, [("MovieB.2023/MovieB.2023.mkv", 180)])

    queried: list[str] = []
    fail_with_captcha = [False]

    class _Adapter:
        @contextmanager
        def open_client(self):
            yield object()

        def search(self, _c, query: str):
            queried.append(query)
            if fail_with_captcha[0]:
                raise SiteError("站点搜索触发人机验证，无法自动检索")
            return []

        def download(self, _c, _hit) -> bytes:
            return b""

    clear_site_cooldown("aud_throttle")
    ReseedService(config, db, adapter_factory=lambda _s: _Adapter()).run(fake, dry_run=True, respect_cooldown=True)
    assert queried == ["MovieB 2023"]

    # 2) 触发人机验证后进入长冷却（6 小时），respect_cooldown=True 时跳过；clear_site_cooldown 后立刻恢复
    queried.clear()
    fail_with_captcha[0] = True
    ReseedService(config, db, adapter_factory=lambda _s: _Adapter()).run(fake, dry_run=True, respect_cooldown=True)
    assert queried == ["MovieB 2023"]
    assert "aud_throttle" in _SITE_COOLDOWN_UNTIL
    assert _SITE_CHALLENGE_COOLDOWN_SECONDS >= 6 * 3600

    queried.clear()
    fail_with_captcha[0] = False
    ReseedService(config, db, adapter_factory=lambda _s: _Adapter()).run(fake, dry_run=True, respect_cooldown=True)
    assert queried == []  # 冷却期内不再继续打扰站点

    clear_site_cooldown("aud_throttle")
    ReseedService(config, db, adapter_factory=lambda _s: _Adapter()).run(fake, dry_run=True, respect_cooldown=True)
    assert queried == ["MovieB 2023"]
    clear_site_cooldown("aud_throttle")
