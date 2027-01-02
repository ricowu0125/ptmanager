import json

import httpx

from ptmanager.llmconfig import LlmClient, configure, parse_model_json, redact
from ptmanager.store import ConfigStore


def _store(tmp_path, body: str = "") -> ConfigStore:
    path = tmp_path / "config.yaml"
    path.write_text(
        "qbittorrent:\n  url: http://127.0.0.1:9\n"
        "llm:\n  api_key: test-key\n"
        "sites:\n"
        "  - id: old\n    name: 旧站\n    url: https://old.example\n"
        "    cookie: stored-cookie-value\n"
        + body,
        encoding="utf-8",
    )
    return ConfigStore(path)


class _Fake:
    def __init__(self, payload):
        self.payload = payload
        self.seen = ("", "")

    def complete_json(self, system, user):
        self.seen = (system, user)
        return self.payload


def test_sentence_is_saved_and_secrets_stay_out_of_the_reply(tmp_path):
    store = _store(tmp_path)
    cookie = "uid=7; pass=super-secret"
    fake = _Fake(
        {
            "reply": f"记下了，cookie 是 {cookie}",
            "qb_url": "127.0.0.1:9",
            "qb_password": "qb-secret",
            "download_path": "/volume1/downloads",
            "hardlink_path": "/volume1/media",
            "tmdb_key": "tmdb-secret",
            "language": "中文",
            "sites": [
                {
                    "name": "馒头",
                    "url": "kp.m-team.cc",
                    "cookie": cookie,
                    "search": "开",
                }
            ],
        }
    )
    reply = configure(store, "随便一句", client=fake)
    assert cookie not in reply
    assert "qb-secret" not in reply
    assert "tmdb-secret" not in reply
    assert "stored-cookie-value" not in fake.seen[0]
    config = store.get()
    assert config.qbittorrent.url == "http://127.0.0.1:9"
    assert config.qbittorrent.password == "qb-secret"
    assert config.paths.local_prefix == "/volume1/downloads"
    assert config.hardlink.root == "/volume1/media"
    assert config.tmdb.api_key == "tmdb-secret"
    assert config.library.language == "zh"
    added = next(site for site in config.sites if site.id == "kp_m-team_cc")
    assert added.url == "https://kp.m-team.cc"
    assert added.name == "馒头"
    assert added.cookie == cookie
    assert added.search.enabled is True
    assert added.checkin.enabled is True
    assert "Cookie 已填写" in reply
    assert store.get().sites[0].cookie == "stored-cookie-value"


def test_invalid_field_rolls_back_the_whole_write_and_hides_the_secret(tmp_path):
    store = _store(tmp_path)
    original = store.path.read_text(encoding="utf-8")
    cookie = "uid=7; pass=super-secret"
    reply = configure(
        store,
        "改配置",
        client=_Fake(
            {
                "qb_url": "http://10.0.0.8:8080",
                "qb_password": cookie,
                "checkin_cron": f"99 99 * * * {cookie}",
                "sites": [{"id": "馒头 站点", "url": "https://kp.example", "cookie": cookie}],
            }
        ),
    )
    assert "没有写入" in reply
    assert cookie not in reply
    assert store.path.read_text(encoding="utf-8") == original
    assert store.get().qbittorrent.url == "http://127.0.0.1:9"


def test_question_without_fields_does_not_write(tmp_path):
    store = _store(tmp_path)
    original = store.path.read_text(encoding="utf-8")
    reply = configure(store, "帮我改一下", client=_Fake({"reply": "硬链接目录是哪一个？", "qb_url": ""}))
    assert reply == "硬链接目录是哪一个？"
    assert store.path.read_text(encoding="utf-8") == original


def test_same_value_does_not_rewrite_the_file(tmp_path):
    store = _store(tmp_path)
    original = store.path.read_text(encoding="utf-8")
    reply = configure(store, "还是这个地址", client=_Fake({"qb_url": "http://127.0.0.1:9"}))
    assert "已经是这样了" in reply
    assert store.path.read_text(encoding="utf-8") == original


def test_remove_site_and_ignore_bot_token(tmp_path):
    store = _store(tmp_path)
    reply = configure(
        store,
        "删掉旧站",
        client=_Fake({"sites": [{"id": "OLD", "remove": True}], "telegram_token": "123:abc"}),
    )
    assert store.get().sites == []
    assert "已移除站点 old" in reply
    assert "机器人 Token" in reply
    assert "123:abc" not in store.path.read_text(encoding="utf-8")


def test_new_site_without_url_saves_nothing(tmp_path):
    store = _store(tmp_path)
    original = store.path.read_text(encoding="utf-8")
    reply = configure(
        store,
        "加一个站",
        client=_Fake({"qb_prefix": "/downloads", "sites": [{"name": "馒头", "cookie": "uid=1; pass=abc"}]}),
    )
    assert "没有写入" in reply
    assert "uid=1; pass=abc" not in reply
    assert store.path.read_text(encoding="utf-8") == original


def test_missing_key_does_not_call_the_network(tmp_path, monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    path = tmp_path / "config.yaml"
    path.write_text("qbittorrent:\n  url: http://127.0.0.1:9\n", encoding="utf-8")
    store = ConfigStore(path)

    def explode(request):
        raise AssertionError("没有 Key 时不应该请求模型")

    reply = configure(store, "qB 地址 http://127.0.0.1:9", transport=httpx.MockTransport(explode))
    assert "还没有模型 Key" in reply


def test_request_uses_deepseek_chat_and_leaves_out_stored_secrets(tmp_path):
    store = _store(tmp_path, "update:\n  token: github-token-value\n")
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        payload = {
            "qb_prefix": "/downloads",
            "update_repository": "github.com/you/pt.git",
            "reply": "好了",
        }
        text = json.dumps(payload, ensure_ascii=False)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "role": "assistant",
                            "reasoning_content": "不要采用这段",
                            "content": text,
                        },
                    }
                ]
            },
        )

    reply = configure(store, "仓库是 github.com/you/pt.git", transport=httpx.MockTransport(handler))
    assert seen
    request = seen[0]
    body = json.loads(request.content.decode())
    raw = request.content.decode()
    assert request.url.path == "/chat/completions"
    assert request.headers["authorization"] == "Bearer test-key"
    assert body["model"] == "deepseek-flash"
    assert body["response_format"]["type"] == "json_object"
    assert body["thinking"] == {"type": "disabled"}
    assert body["stream"] is False
    assert "temperature" not in body
    assert "json" in body["messages"][0]["content"]
    assert "github.com/you/pt.git" in body["messages"][1]["content"]
    assert "stored-cookie-value" not in raw
    assert "github-token-value" not in raw
    assert "test-key" not in raw
    assert store.get().paths.qb_prefix == "/downloads"
    assert store.get().update.repository == "https://github.com/you/pt.git"
    assert store.get().update.token == "github-token-value"
    assert "github-token-value" not in reply


def test_http_error_and_fenced_json(tmp_path):
    store = _store(tmp_path)

    def denied(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "nope", "echo": "stored-cookie-value"})

    reply = configure(store, "改一下", transport=httpx.MockTransport(denied))
    assert reply == "模型 Key 无效"
    assert "stored-cookie-value" not in reply

    fenced = "```json\n" + json.dumps({"llm_key": "llm-secret"}) + "\n```"
    client = LlmClient(
        base_url="https://api.deepseek.com",
        api_key="test-key",
        model="deepseek-flash",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json={"choices": [{"finish_reason": "stop", "message": {"content": fenced}}]},
            )
        ),
    )
    saved = configure(store, "模型 key", client=client)
    assert "llm-secret" not in saved
    assert store.get().llm.api_key == "llm-secret"


def test_parse_model_json_rejects_non_objects():
    assert parse_model_json('说明 {"qb_url": "http://127.0.0.1:9"} 结束')["qb_url"] == "http://127.0.0.1:9"
    try:
        parse_model_json("不是配置")
    except Exception as exc:
        assert "不是 JSON" in str(exc)
    else:
        raise AssertionError("非 JSON 应该拒绝")
    assert redact("密码 qb-secret", ["qb-secret"]) == "密码 已填写"


def test_long_multi_site_config_strips_cookie_prefix_updates_by_name_and_prunes_example(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        "qbittorrent:\n  url: http://127.0.0.1:8080\n"
        "llm:\n  api_key: test-key\n"
        "sites:\n"
        "  - id: example\n    name: 示例站点\n    url: https://example.com\n    cookie: ''\n",
        encoding="utf-8",
    )
    store = ConfigStore(path)
    cookie_a = "c_secure_uid=111; c_secure_pass=secret_alpha_111"
    cookie_b = "c_secure_uid=222; c_secure_pass=secret_beta_222"
    reply = configure(
        store,
        "整段长配置",
        client=_Fake(
            {
                "reply": "已为你拆分保存全部站点和目录配置",
                "qb_url": "192.168.1.5:8080",
                "qb_username": "admin",
                "qb_password": "qb-long-password",
                "download_path": "/volume1/downloads",
                "qb_prefix": "/downloads",
                "hardlink_path": "/volume1/media",
                "mirror_root": "/volume1/downloads/mirror",
                "enforce_subfolder": True,
                "sites": [
                    {
                        "name": "馒头",
                        "url": "https://kp.m-team.cc",
                        "cookie": f"Cookie: {cookie_a}",
                        "search": True,
                    },
                    {
                        "id": "hdsky",
                        "name": "天空",
                        "url": "hdsky.me",
                        "cookie": f"cookie: {cookie_b}",
                        "checkin_method": "POST",
                        "checkin_path": "/ajax.php",
                        "checkin_body": {"action": "attendance"},
                    },
                ],
            }
        ),
    )
    config = store.get()
    assert [site.id for site in config.sites] == ["kp_m-team_cc", "hdsky"]
    assert config.sites[0].cookie == cookie_a
    assert config.sites[1].cookie == cookie_b
    assert config.sites[1].checkin.method == "POST"
    assert config.sites[1].checkin.body == {"action": "attendance"}
    assert config.reseed.mirror_root == "/volume1/downloads/mirror"
    assert cookie_a not in reply
    assert cookie_b not in reply
    assert "qb-long-password" not in reply

    # 后续只给中文站点名更新 Cookie（不重复给 URL）
    new_cookie = "c_secure_uid=111; c_secure_pass=refreshed_999"
    update_reply = configure(
        store,
        "更新馒头的 cookie",
        client=_Fake({"sites": [{"name": "馒头", "cookie": f"Cookie: {new_cookie}"}]}),
    )
    assert store.get().sites[0].cookie == new_cookie
    assert new_cookie not in update_reply
    assert "Cookie 已填写" in update_reply


def test_llm_intent_dispatch_and_site_url_normalization(tmp_path):
    store = _store(tmp_path)
    dispatched = []

    def fake_dispatch(intent, data):
        dispatched.append((intent, data.get("action_site")))
        return "观众：签到成功"

    cookie = "c_secure_uid=123; c_secure_pass=secret_val_999"
    reply = configure(
        store,
        f"https://audiences.me/index.php cookie:{cookie} 然后马上签到",
        client=_Fake(
            {
                "intent": "checkin",
                "action_site": "audiences_me",
                "reply": "已识别为添加站点并立即签到",
                "sites": [
                    {
                        "url": "https://audiences.me/index.php",
                        "cookie": f"cookie:{cookie}",
                    }
                ],
            }
        ),
        dispatch=fake_dispatch,
    )
    added = next(site for site in store.get().sites if site.id == "audiences_me")
    assert added.url == "https://audiences.me"
    assert added.cookie == cookie
    assert dispatched == [("checkin", "audiences_me")]
    assert "观众：签到成功" in reply
    assert cookie not in reply


def test_placeholder_echoes_from_llm_never_overwrite_existing_secrets_and_non_ascii_cookie_rejected(tmp_path):
    store = _store(
        tmp_path,
        "qbittorrent:\n  url: http://127.0.0.1:6363\n  username: admin\n  password: real-qb-pass\n"
        "tmdb:\n  api_key: real-tmdb-key\n"
        "update:\n  token: real-gh-token\n",
    )
    # 模拟模型把当前配置摘要里的「已填写」「未设置」回填到 JSON 补丁里，新增第二个站点时绝不能覆盖旧密钥
    reply = configure(
        store,
        "新增第二站 hdhome",
        client=_Fake(
            {
                "qb_username": "未设置",
                "qb_password": "已填写",
                "tmdb_key": "已填写",
                "llm_key": "使用环境变量",
                "update_token": "***",
                "sites": [
                    {"id": "old", "name": "旧站", "url": "https://old.example", "cookie": "已填写"},
                    {"id": "hdhome", "name": "HDHome", "url": "https://hdhome.org", "cookie": "uid=9; pass=abc"},
                ],
            }
        ),
    )
    cfg = store.get()
    assert cfg.qbittorrent.username == "admin"
    assert cfg.qbittorrent.password == "real-qb-pass"
    assert cfg.tmdb.api_key == "real-tmdb-key"
    assert cfg.llm.api_key == "test-key"
    assert cfg.update.token == "real-gh-token"
    assert cfg.sites[0].cookie == "stored-cookie-value"
    assert cfg.sites[1].cookie == "uid=9; pass=abc"
    assert "hdhome" in reply

    # 显式传入包含中文的非法 Cookie 应该被拒绝，不写入
    bad_reply = configure(
        store,
        "更新 cookie",
        client=_Fake({"sites": [{"id": "old", "cookie": "这是中文Cookie"}]}),
    )
    assert "没有写入" in bad_reply
    assert "ASCII" in bad_reply
    assert store.get().sites[0].cookie == "stored-cookie-value"


def test_global_ua_cf_cookie_merge_and_reseed_throttling_via_llm(tmp_path):
    store = _store(tmp_path)
    store.set_site_cookie("old", "c_secure_uid=7; c_secure_pass=abc; cf_clearance=old_cf")
    ua = (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
    )
    reply = configure(
        store,
        "设置通用 UA、更新 hdhome cf_clearance 并降低辅种频率",
        client=_Fake(
            {
                "reply": "已更新通用 UA 和辅种降频配置",
                "user_agent": f"User-Agent: {ua}",
                "reseed_hours": 24,
                "reseed_pause_seconds": 10,
                "reseed_max_locals": 3,
                "reseed_cooldown_days": 14,
                "sites": [{"id": "old", "cookie": "cf_clearance=fresh_cf_999"}],
            }
        ),
    )
    cfg = store.get()
    assert cfg.http.user_agent == ua
    assert cfg.scheduler.reseed_hours == 24
    assert cfg.reseed.pause_seconds == 10.0
    assert cfg.reseed.max_locals_per_run == 3
    assert cfg.reseed.search_cooldown_days == 14
    # 仅传 cf_clearance 时保留原登录 Cookie，只更新 cf_clearance
    assert cfg.sites[0].cookie == "c_secure_uid=7; c_secure_pass=abc; cf_clearance=fresh_cf_999"
    assert "fresh_cf_999" not in reply
    assert "Chrome/134" in reply
    assert "辅种频率" in reply
