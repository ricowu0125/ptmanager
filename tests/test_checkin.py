import httpx

from ptmanager.checkin import CheckinService
from ptmanager.config import AppConfig, CheckinConfig, SiteConfig
from ptmanager.db import Database
from ptmanager.sites.nexusphp import classify_checkin, parse_search_results
from ptmanager.textutil import decode_body


def test_classify_already_before_success_words_and_login_page():
    status, _ = classify_checkin(200, "您今天已经签到过了，请勿重复刷新。", "https://pt.local/attendance.php")
    assert status == "already"
    status, message = classify_checkin(200, "本次签到获得 10 个魔力值", "https://pt.local/attendance.php")
    assert status == "ok"
    assert "魔力" in message
    status, message = classify_checkin(200, "欢迎", "https://pt.local/login.php")
    assert status == "failed"
    assert "Cookie" in message


def test_gbk_page_counts_as_success():
    text = decode_body("签到成功".encode("gbk"), "text/html")
    status, _ = classify_checkin(200, text, "https://pt.local/attendance.php")
    assert status == "ok"


def test_parse_search_results_dedupes_download_links():
    html = """
    <a href="download.php?id=42&amp;x=1">DL</a>
    <a href="details.php?id=42" title="Movie.Name">Movie.Name</a>
    <a href="download.php?id=42">DL</a>
    <a href="download.php?id=7">DL</a>
    """
    hits = parse_search_results(html, "hd")
    assert [(hit.torrent_id, hit.name) for hit in hits] == [("42", "Movie.Name"), ("7", "")]


def test_checkin_sends_cookie_and_skips_empty_or_example(tmp_path):
    site = SiteConfig(id="hd", name="HD", url="https://pt.local", cookie="uid=1")
    skipped = SiteConfig(id="ex", name="示例", url="https://example.com", cookie="uid=1")
    blank = SiteConfig(id="blank", name="空白", url="https://pt.local", cookie="")
    config = AppConfig(
        data_dir=str(tmp_path),
        sites=[site, skipped, blank],
        checkin=CheckinConfig(pause_seconds=0),
    )
    db = Database(tmp_path / "pt.db")
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["cookie"] = request.headers["cookie"]
        seen["path"] = request.url.path
        return httpx.Response(200, text="<html>签到成功，本次签到获得 10</html>")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    results = CheckinService(config, db, client_factory=lambda _site: client).run()
    assert seen == {"cookie": "uid=1", "path": "/attendance.php"}
    text = " ".join(item.message for item in results)
    assert "HD：签到成功" in text
    assert "示例站点" in text
    assert "未配置 Cookie" in text
    assert db.latest_checkins()["hd"]["status"] == "ok"


def test_non_ascii_cookie_reports_clean_site_error_instead_of_crashing(tmp_path):
    bad = SiteConfig(id="bad", name="坏Cookie站", url="https://pt.local", cookie="已填写")
    good = SiteConfig(id="good", name="好站", url="https://pt.local", cookie="uid=2")
    config = AppConfig(
        data_dir=str(tmp_path),
        sites=[bad, good],
        checkin=CheckinConfig(pause_seconds=0),
    )
    db = Database(tmp_path / "pt.db")
    client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, text="签到成功")))
    results = CheckinService(config, db, client_factory=lambda _site: client).run()
    text = "\n".join(item.message for item in results)
    assert "坏Cookie站：签到失败" in text
    assert "非 ASCII" in text
    assert "好站：签到成功" in text


def test_checkin_404_falls_back_to_homepage_keepalive_and_cleans_noisy_excerpt(tmp_path):
    aud = SiteConfig(id="aud", name="观众", url="https://aud.local", cookie="uid=1")
    expired = SiteConfig(id="exp", name="过期站", url="https://exp.local", cookie="uid=2")
    hdh = SiteConfig(id="hdh", name="HDHome", url="https://hdh.local", cookie="uid=3")
    config = AppConfig(
        data_dir=str(tmp_path),
        sites=[aud, expired, hdh],
        checkin=CheckinConfig(pause_seconds=0),
    )
    db = Database(tmp_path / "pt.db")

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        path = request.url.path
        if host == "aud.local":
            if path == "/attendance.php":
                return httpx.Response(404, text="Not Found")
            return httpx.Response(200, text='<a href="userdetails.php?id=1">me</a><a href="logout.php">out</a>')
        if host == "exp.local":
            if path == "/attendance.php":
                return httpx.Response(404, text="Not Found")
            return httpx.Response(
                200,
                text="请先登录",
                request=httpx.Request("GET", "https://exp.local/login.php"),
            )
        return httpx.Response(
            200,
            text=(
                "魔力值 [ 使用 ]: 1,123,231.1 (签到已得70) 做种积分： 1045123.7 分享率： 7.378 "
                "会员交流四群:815853113 抱歉 您今天已经签到过了，请勿重复刷新。 "
                "(c) HDHome 2014-2026 Powered by NexusPHP"
            ),
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    results = CheckinService(config, db, client_factory=lambda _site: client).run()
    by_text = "\n".join(item.message for item in results)
    assert "观众：签到成功。已访问首页保活（该站点无独立签到页）" in by_text
    assert "过期站：签到失败。未登录，Cookie 无效或已过期" in by_text
    hdh_line = next(item.message for item in results if item.message.startswith("HDHome："))
    assert "您今天已经签到过了，请勿重复刷新" in hdh_line
    assert "签到已得 70" in hdh_line
    assert "做种积分" not in hdh_line
    assert "Powered by" not in hdh_line
