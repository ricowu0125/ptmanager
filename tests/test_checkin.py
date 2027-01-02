from __future__ import annotations

from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
from urllib.parse import urlparse

from curl_cffi.requests import exceptions as curl_exc

from ptmanager.checkin import CheckinService
from ptmanager.config import AppConfig, CheckinConfig, CheckinSiteConfig, HttpConfig, SiteConfig
from ptmanager.db import Database
from ptmanager.sites.nexusphp import (
    NexusPHPAdapter,
    SiteError,
    _cookie_domain,
    _curl_timeout,
    _normalize_proxy,
    classify_checkin,
    parse_search_results,
)
from ptmanager.textutil import decode_body


@dataclass
class _FakeRequest:
    method: str
    url_text: str
    headers: dict[str, str]
    params: dict[str, str] | None = None
    data: object = None

    @property
    def host(self) -> str:
        return urlparse(self.url_text).hostname or ""

    @property
    def path(self) -> str:
        return urlparse(self.url_text).path or "/"


class _FakeResponse:
    def __init__(
        self,
        status_code: int,
        text: str = "",
        *,
        url: str = "",
        headers: dict[str, str] | None = None,
    ):
        self.status_code = status_code
        self.content = text.encode("utf-8")
        self.url = url
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}


class _FakeClient:
    def __init__(self, handler):
        self._handler = handler

    def get(self, url: str, *, params=None, headers=None, cookies=None):
        req = _FakeRequest(
            "GET",
            url,
            {k.lower(): v for k, v in (headers or {}).items()},
            params=params,
        )
        resp = self._handler(req)
        if not resp.url:
            resp.url = url
        return resp

    def post(self, url: str, *, data=None, headers=None, cookies=None):
        req = _FakeRequest(
            "POST",
            url,
            {k.lower(): v for k, v in (headers or {}).items()},
            data=data,
        )
        resp = self._handler(req)
        if not resp.url:
            resp.url = url
        return resp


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

    def handler(request: _FakeRequest) -> _FakeResponse:
        seen["cookie"] = request.headers["cookie"]
        seen["path"] = request.path
        return _FakeResponse(200, text="<html>签到成功，本次签到获得 10</html>")

    client = _FakeClient(handler)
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
    client = _FakeClient(lambda _req: _FakeResponse(200, text="签到成功"))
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

    def handler(request: _FakeRequest) -> _FakeResponse:
        if request.host == "aud.local":
            if request.path == "/attendance.php":
                return _FakeResponse(404, text="Not Found")
            return _FakeResponse(200, text='<a href="userdetails.php?id=1">me</a><a href="logout.php">out</a>')
        if request.host == "exp.local":
            if request.path == "/attendance.php":
                return _FakeResponse(404, text="Not Found")
            return _FakeResponse(200, text="请先登录", url="https://exp.local/login.php")
        return _FakeResponse(
            200,
            text=(
                "魔力值 [ 使用 ]: 1,123,231.1 (签到已得70) 做种积分： 1045123.7 分享率： 7.378 "
                "会员交流四群:815853113 抱歉 您今天已经签到过了，请勿重复刷新。 "
                "(c) HDHome 2014-2026 Powered by NexusPHP"
            ),
        )

    client = _FakeClient(handler)
    results = CheckinService(config, db, client_factory=lambda _site: client).run()
    by_text = "\n".join(item.message for item in results)
    assert "观众：签到成功。已访问首页保活（该站点无独立签到页）" in by_text
    assert "过期站：签到失败。未登录，Cookie 无效或已过期" in by_text
    hdh_line = next(item.message for item in results if item.message.startswith("HDHome："))
    assert "您今天已经签到过了，请勿重复刷新" in hdh_line
    assert "签到已得 70" in hdh_line
    assert "做种积分" not in hdh_line
    assert "Powered by" not in hdh_line


def test_script_comment_unlogged_text_and_banner_ratio_and_search_captcha(tmp_path):
    # 1. 页面内联 <script> 注释含「未登录」，但页面有 logout.php：绝不应误判为未登录
    aud_html = (
        "<html><head><script>/* 登录用户跨设备一致；未登录 / 无偏好时默认显示 */</script></head>"
        "<body><a href='logout.php'>退出</a><a href='userdetails.php?id=1'>rico</a></body></html>"
    )
    site = SiteConfig(id="aud", name="Audiences", url="https://aud.test", cookie="c=1")
    adapter = NexusPHPAdapter(site, HttpConfig())

    def aud_handler(request: _FakeRequest) -> _FakeResponse:
        if request.path == "/attendance.php":
            return _FakeResponse(404, text="Not Found")
        if request.path == "/index.php":
            return _FakeResponse(200, text=aud_html)
        if request.path == "/torrents.php":
            return _FakeResponse(200, text="<html><body>错误 搜索人机验证未通过或验证接口超时</body></html>")
        return _FakeResponse(404)

    client = _FakeClient(aud_handler)
    status, msg = adapter.checkin(client)
    assert status == "ok"
    assert "首页保活" in msg

    # 3. 搜索触发人机验证应明确报错，而非静默返回空列表
    try:
        adapter.search(client, "Whiplash")
        raise AssertionError("应当抛出人机验证 SiteError")
    except SiteError as exc:
        assert "人机验证" in str(exc)

    # 2. 公告栏里「分享率」出现在「签到成功」之前时，不得把「签到成功」正文截断，也不把公告带进去
    pthome_html = (
        "<html><body><a href='logout.php'>退出</a> 魔力值: 100 (签到已得20) "
        "务必阅读本站盒子规则，并注意：下载大于100GB且分享率低于0.2会被直接封号 "
        "签到成功 这是您的第 100 次签到，本次签到获得 20 个魔力值。 (c) PTHOME</body></html>"
    )
    st, detail = classify_checkin(200, pthome_html, "https://pthome.test/attendance.php")
    assert st == "ok"
    assert "签到成功" in detail
    assert "盒子规则" not in detail


def test_checkin_curl_cffi_real_session_impersonate_cookies_and_post(tmp_path):
    records: list[dict[str, object]] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            records.append(
                {
                    "method": "GET",
                    "path": self.path,
                    "cookies": self.headers.get_all("Cookie") or [],
                    "ua": self.headers.get("User-Agent", ""),
                    "sec_ch_ua": self.headers.get("sec-ch-ua", ""),
                    "referer": self.headers.get("Referer", ""),
                    "accept_lang": self.headers.get("Accept-Language", ""),
                }
            )
            if self.path == "/attendance.php":
                # 模拟 404 同时下发 Set-Cookie，验证切到 /index.php 保活时不会发出重复 Cookie 头
                self.send_response(404)
                self.send_header("Set-Cookie", "sid=fresh123; Path=/")
                self.end_headers()
                self.wfile.write(b"Not Found")
                return
            if self.path == "/index.php":
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(b'<a href="logout.php">out</a><a href="userdetails.php?id=1">me</a>')
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length).decode("utf-8")
            records.append(
                {
                    "method": "POST",
                    "path": self.path,
                    "cookies": self.headers.get_all("Cookie") or [],
                    "ua": self.headers.get("User-Agent", ""),
                    "body": body,
                }
            )
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write('{"status": 1, "message": "签到成功，获得 15 魔力"}'.encode("utf-8"))

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        site_get = SiteConfig(
            id="s_get",
            name="Get站",
            url=base,
            cookie="c_secure_uid=42; c_secure_pass=abc==",
        )
        site_post = SiteConfig(
            id="s_post",
            name="Post站",
            url=base,
            cookie="uid=7",
            user_agent="CustomBrowser/9.9",
            checkin=CheckinSiteConfig(method="POST", path="/ajax.php", body={"action": "attendance"}),
        )
        config = AppConfig(
            data_dir=str(tmp_path),
            sites=[site_get, site_post],
            checkin=CheckinConfig(pause_seconds=0),
        )
        db = Database(tmp_path / "pt.db")
        results = CheckinService(config, db).run()
    finally:
        server.shutdown()
        server.server_close()

    by_text = "\n".join(item.message for item in results)
    assert "Get站：签到成功。已访问首页保活" in by_text
    assert "Post站：签到成功" in by_text

    by_path = {str(rec["path"]): rec for rec in records}
    att = by_path["/attendance.php"]
    idx = by_path["/index.php"]
    ajax = by_path["/ajax.php"]

    # 默认走 curl_cffi Chrome 指纹，不覆盖为 ptmanager/0.1 UA，并带 sec-ch-ua
    assert "ptmanager/" not in str(att["ua"])
    assert "Chrome/" in str(att["ua"])
    assert "Chromium" in str(att["sec_ch_ua"])
    assert att["cookies"] == ["c_secure_uid=42; c_secure_pass=abc=="]

    # 收到 Set-Cookie 后继续访问首页保活：仅发一个 Cookie 头，且合并了原 Cookie 与新 Set-Cookie
    assert len(idx["cookies"]) == 1
    idx_cookie = idx["cookies"][0]
    assert "c_secure_uid=42" in idx_cookie
    assert "c_secure_pass=abc==" in idx_cookie
    assert "sid=fresh123" in idx_cookie

    # 单站显式配置的 user_agent 与 POST body 生效
    assert ajax["ua"] == "CustomBrowser/9.9"
    assert ajax["body"] == "action=attendance"
    assert ajax["cookies"] == ["uid=7"]


def test_curl_cffi_helpers_and_error_wrapping(tmp_path):
    assert _normalize_proxy("socks5://127.0.0.1:1080") == "socks5h://127.0.0.1:1080"
    assert _normalize_proxy("socks5h://127.0.0.1:1080") == "socks5h://127.0.0.1:1080"
    assert _normalize_proxy("http://127.0.0.1:7890") == "http://127.0.0.1:7890"
    assert _normalize_proxy(None) is None

    assert _curl_timeout(20, connect_cap=8.0) == (8.0, 12.0)
    assert _curl_timeout(5, connect_cap=8.0) == 5.0

    assert _cookie_domain("https://hdhome.org") == "hdhome.org"
    assert _cookie_domain("https://www.hdhome.org") == "hdhome.org"
    assert _cookie_domain("https://kp.m-team.cc") == "kp.m-team.cc"
    assert _cookie_domain("http://127.0.0.1:8080") == ""
    assert _cookie_domain("http://localhost:8080") == ""

    off_site = SiteConfig(id="off", name="关指纹", url="https://off.local", cookie="uid=1", impersonate="none")
    off_adapter = NexusPHPAdapter(off_site, HttpConfig())
    assert off_adapter._impersonate() is None
    assert "User-Agent" in off_adapter._headers()

    site = SiteConfig(id="boom", name="超时站", url="https://boom.local", cookie="uid=1")
    config = AppConfig(
        data_dir=str(tmp_path),
        sites=[site],
        checkin=CheckinConfig(pause_seconds=0),
    )
    db = Database(tmp_path / "pt.db")

    class _BoomClient:
        def get(self, *_args, **_kwargs):
            raise curl_exc.ConnectTimeout("connect timed out")

    results = CheckinService(config, db, client_factory=lambda _site: _BoomClient()).run()
    assert any("超时站：签到失败" in item.message and "connect timed out" in item.message for item in results)


def test_search_reports_cloudflare_403_and_auto_proxy_avoids_locking_403_route():
    from ptmanager.sites.nexusphp import _SITE_PREFERRED_PROXY, _AutoProxyClient

    site = SiteConfig(id="hdh", name="HDHome", url="https://hdhome.org", cookie="uid=1")
    adapter = NexusPHPAdapter(site, HttpConfig())

    cf_client = _FakeClient(lambda _req: _FakeResponse(403, text="<html><title>Just a moment...</title></html>"))
    try:
        adapter.search(cf_client, "无间道")
        raise AssertionError("HTTP 403 Cloudflare 拦截应当抛出 SiteError，不能静默返回空列表")
    except SiteError as exc:
        assert "403" in str(exc)
        assert "Cloudflare" in str(exc)

    # _AutoProxyClient：代理链路返回 403 时应切换回直连，并且不能把 403 链路固化为首选
    _SITE_PREFERRED_PROXY.pop("cf_route_test", None)
    tried: list[str | None] = []

    class _RouteClient:
        def __init__(self, proxy: str | None, status: int):
            self.proxy = proxy
            self.status = status

        def request(self, _method, url, **_kw):
            tried.append(self.proxy)
            return _FakeResponse(self.status, text="ok" if self.status == 200 else "Just a moment...", url=url)

        def close(self):
            pass

    auto = _AutoProxyClient(
        site_id="cf_route_test",
        routes=["http://192.168.1.4:1082", None],
        timeout=10,
        headers={},
    )
    auto._clients["http://192.168.1.4:1082"] = _RouteClient("http://192.168.1.4:1082", 403)
    auto._clients[None] = _RouteClient(None, 200)
    resp = auto.get("https://hdhome.org/attendance.php")
    assert resp.status_code == 200
    assert tried == ["http://192.168.1.4:1082", None]
    assert _SITE_PREFERRED_PROXY["cf_route_test"] is None
    _SITE_PREFERRED_PROXY.pop("cf_route_test", None)


def test_global_ua_applies_to_all_sites_aligns_client_hints_and_persists_updated_cookies(tmp_path):
    from ptmanager.sites.nexusphp import _chromium_client_hints, _impersonate_for_ua, resolve_site_cookie

    # 1) UA -> impersonate & Client Hints 自动对齐
    chrome_mac = (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
    )
    edge_win = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36 Edg/133.0.0.0"
    )
    safari_mac = (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Safari/605.1.15"
    )
    firefox_mac = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:135.0) Gecko/20100101 Firefox/135.0"

    assert _impersonate_for_ua("chrome", chrome_mac) == "chrome"
    assert _impersonate_for_ua("chrome", edge_win) == "chrome"
    assert _impersonate_for_ua("chrome", safari_mac) == "safari"
    assert _impersonate_for_ua("chrome", firefox_mac) == "firefox"

    hints_chrome = _chromium_client_hints(chrome_mac)
    assert '"Google Chrome";v="134"' in hints_chrome["sec-ch-ua"]
    assert hints_chrome["sec-ch-ua-platform"] == '"macOS"'
    assert hints_chrome["sec-ch-ua-mobile"] == "?0"

    hints_edge = _chromium_client_hints(edge_win)
    assert '"Microsoft Edge";v="133"' in hints_edge["sec-ch-ua"]
    assert hints_edge["sec-ch-ua-platform"] == '"Windows"'

    # 2) 真实会话：通用 UA 覆盖所有站点 + 响应 Set-Cookie 持久化并在重建 Adapter 后自动带出
    seen: list[dict[str, str]] = []
    call_count = [0]

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            call_count[0] += 1
            seen.append(
                {
                    "path": self.path,
                    "ua": self.headers.get("User-Agent", ""),
                    "sec_ch_ua": self.headers.get("sec-ch-ua", ""),
                    "sec_ch_platform": self.headers.get("sec-ch-ua-platform", ""),
                    "cookie": "; ".join(self.headers.get_all("Cookie") or []),
                }
            )
            if self.path.startswith("/cf403"):
                self.send_response(403)
                self.send_header("Set-Cookie", "cf_clearance=bad_from_403; Path=/")
                self.end_headers()
                self.wfile.write(b"Just a moment...")
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            if call_count[0] == 1:
                self.send_header("Set-Cookie", "cf_clearance=fresh_v2; Path=/; HttpOnly")
                self.send_header("Set-Cookie", "__cf_bm=bm_tok; Path=/")
            self.end_headers()
            self.wfile.write('<a href="download.php?id=99">dl</a><a href="details.php?id=99" title="OK">OK</a>'.encode("utf-8"))

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{port}"
        http_cfg = HttpConfig(user_agent=chrome_mac)
        db = Database(tmp_path / "cookies.db")
        site = SiteConfig(id="hdhome", name="HDHome", url=base, cookie="c_secure_uid=10; cf_clearance=old_v1")

        # 第一次请求：带出通用 UA + 对齐的 sec-ch-ua + 原始 Cookie，并自动持久化 Set-Cookie
        adapter1 = NexusPHPAdapter(site, http_cfg, db=db)
        with adapter1.open_client() as client:
            hits = adapter1.search(client, "test")
        assert len(hits) == 1
        assert seen[0]["ua"] == chrome_mac
        assert '"Google Chrome";v="134"' in seen[0]["sec_ch_ua"]
        assert seen[0]["sec_ch_platform"] == '"macOS"'
        assert "cf_clearance=old_v1" in seen[0]["cookie"]

        saved = db.get_site_cookie("hdhome")
        assert saved is not None
        assert "cf_clearance=fresh_v2" in saved["cookie"]
        assert "__cf_bm=bm_tok" in saved["cookie"]
        assert "c_secure_uid=10" in saved["cookie"]

        # 第二次请求（模拟进程重启新建 Adapter）：自动带出持久化后的 fresh_v2 和 __cf_bm
        adapter2 = NexusPHPAdapter(site, http_cfg, db=db)
        with adapter2.open_client() as client:
            adapter2.search(client, "test2")
        assert "cf_clearance=fresh_v2" in seen[1]["cookie"]
        assert "__cf_bm=bm_tok" in seen[1]["cookie"]

        # 403 拦截响应的 Set-Cookie 绝不能污染已持久化的有效 Cookie
        site_403 = site.model_copy(update={"search": site.search.model_copy(update={"path": "/cf403"})})
        adapter_403 = NexusPHPAdapter(site_403, http_cfg, db=db)
        try:
            with adapter_403.open_client() as client:
                adapter_403.search(client, "blocked")
            raise AssertionError("403 应当报错")
        except SiteError:
            pass
        assert "fresh_v2" in db.get_site_cookie("hdhome")["cookie"]
        assert "bad_from_403" not in db.get_site_cookie("hdhome")["cookie"]

        # 用户手动更新站点 Cookie 后，旧持久化记录立即失效并启用新 Cookie
        updated_site = site.model_copy(update={"cookie": "c_secure_uid=10; cf_clearance=manual_v3"})
        assert resolve_site_cookie(updated_site, db) == "c_secure_uid=10; cf_clearance=manual_v3"
        assert db.get_site_cookie("hdhome") is None
    finally:
        server.shutdown()
        server.server_close()
