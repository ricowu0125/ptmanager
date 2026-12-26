from ptmanager.health import HealthMonitor
from ptmanager.store import ConfigStore, describe_config
from ptmanager.config import AppConfig, HardlinkConfig


def test_reload_and_set_value(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        "qbittorrent:\n  url: http://127.0.0.1:9\nhardlink:\n  root: /data/media\n",
        encoding="utf-8",
    )
    store = ConfigStore(path)
    assert store.get().qbittorrent.url == "http://127.0.0.1:9"

    path.write_text(
        "qbittorrent:\n  url: http://127.0.0.1:8080\nhardlink:\n  root: /data/media\n",
        encoding="utf-8",
    )
    applied, error = store.reload_if_changed()
    assert applied and error is None
    assert store.get().qbittorrent.url == "http://127.0.0.1:8080"

    path.write_text("qbittorrent: [\n", encoding="utf-8")
    applied, error = store.reload_if_changed()
    assert not applied
    assert error and "没有热更新" in error
    assert store.get().qbittorrent.url == "http://127.0.0.1:8080"
    assert store.reload_if_changed() == (False, None)

    path.write_text(
        "qbittorrent:\n  url: http://127.0.0.1:8080\nhardlink:\n  root: /data/media\n",
        encoding="utf-8",
    )
    store.set_value("tmdb_key", "secret-key")
    assert store.get().tmdb.api_key == "secret-key"
    assert "secret-key" in path.read_text(encoding="utf-8")
    try:
        store.set_value("qb_url", "not-a-url")
    except ValueError:
        pass
    else:
        raise AssertionError("非法地址应该拒绝")
    assert store.get().qbittorrent.url == "http://127.0.0.1:8080"


def test_site_and_cookie_round_trip_without_echoing_cookie(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("qbittorrent:\n  url: http://127.0.0.1:9\n", encoding="utf-8")
    store = ConfigStore(path)
    store.upsert_site("mteam", "https://kp.example/", "馒头")
    site = store.get().sites[0]
    assert site.id == "mteam"
    assert site.url == "https://kp.example"
    assert site.name == "馒头"
    assert site.cookie == ""
    assert site.checkin.enabled is True
    assert site.search.enabled is True

    secret = "uid=1; pass=abc"
    store.set_site_cookie("mteam", secret)
    assert store.get().sites[0].cookie == secret
    try:
        store.set_site_enabled("mteam", "search", False)
    except ValueError:
        pass
    else:
        raise AssertionError("辅种搜索不允许按站点关闭")
    assert store.get().sites[0].search.enabled is True
    text = describe_config(store.get())
    assert "mteam" in text and "已填写" in text and secret not in text

    store.remove_site("mteam")
    assert store.get().sites == []


def test_health_notifies_once_and_again_on_recovery(tmp_path):
    root = tmp_path / "library"
    config = AppConfig(hardlink=HardlinkConfig(root=str(root)))
    monitor = HealthMonitor()
    first = monitor.observe(config, "无法连接 qBittorrent")
    assert any("无法连接" in item for item in first)
    assert any("硬链接目录不存在" in item for item in first)
    assert monitor.observe(config, "无法连接 qBittorrent") == []
    root.mkdir()
    recovered = monitor.observe(config, None)
    assert "qBittorrent已恢复" in recovered
    assert "硬链接目录已恢复" in recovered
    assert monitor.observe(config, None) == []


def test_qb_login_connection_error_raises_qb_error():
    import httpx
    import pytest
    from ptmanager.qbittorrent import QbError, QbittorrentClient

    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    client = QbittorrentClient("http://127.0.0.1:9", "admin", "secret", timeout=1)
    client._client = httpx.Client(base_url="http://127.0.0.1:9", transport=httpx.MockTransport(boom))
    try:
        with pytest.raises(QbError, match="无法连接 qBittorrent"):
            client.version()
    finally:
        client.close()


def test_qb_version_supports_lan_bypass_even_when_default_creds_present():
    import httpx
    from ptmanager.qbittorrent import QbittorrentClient

    called = []

    def handler(request: httpx.Request) -> httpx.Response:
        called.append(request.url.path)
        if request.url.path == "/api/v2/app/version":
            return httpx.Response(200, text="v5.0.4")
        raise AssertionError("免登录时不应该调用 auth/login")

    client = QbittorrentClient("http://127.0.0.1:6363", "admin", "adminadmin", timeout=1)
    client._client = httpx.Client(base_url="http://127.0.0.1:6363", transport=httpx.MockTransport(handler))
    try:
        assert client.version() == "v5.0.4"
        assert called == ["/api/v2/app/version"]
    finally:
        client.close()
