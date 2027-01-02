import json

import httpx

from ptmanager.botcmd import execute, CommandActions
from ptmanager.config import AppConfig, TelegramConfig
from ptmanager.store import ConfigStore
from ptmanager.telegram import TelegramBot, split_chunks


def _store(tmp_path, users):
    path = tmp_path / "config.yaml"
    path.write_text(
        "qbittorrent:\n  url: http://127.0.0.1:9\ntelegram:\n  token: '123:abc'\n  allowed_user_ids: "
        + str(users)
        + "\n",
        encoding="utf-8",
    )
    return ConfigStore(path)


def _actions():
    return CommandActions(
        status=lambda: "状态正常",
        checkin=lambda site: f"签到 {site or '全部'}",
        link=lambda go: "执行硬链接" if go else "预览硬链接",
        reseed=lambda go: "执行辅种" if go else "预览辅种",
        reload=lambda: "配置已重新加载",
        update=lambda: "已检查更新",
        configure=lambda text: f"已解析配置 {text}",
    )


def test_commands_ignore_strangers_and_hide_tmdb_key(tmp_path):
    store = _store(tmp_path, [5])
    assert execute("/status", 9, store, _actions()) == ""
    assert "状态正常" in execute("/status", 5, store, _actions())
    assert "预览硬链接" == execute("/link", 5, store, _actions())
    assert "执行辅种" == execute("/reseed go", 5, store, _actions())
    reply = execute("/set tmdb_key secret-key", 5, store, _actions())
    assert "secret-key" not in reply
    assert store.get().tmdb.api_key == "secret-key"
    cookie = "uid=7; pass=secret-cookie"
    added = execute("/site add mteam https://kp.example 馒头", 5, store, _actions())
    assert "已保存站点 mteam" in added
    saved = execute(f"/site cookie mteam {cookie}", 5, store, _actions())
    assert cookie not in saved
    assert store.get().sites[0].cookie == cookie
    listed = execute("/sites", 5, store, _actions())
    assert "已填写" in listed and cookie not in listed
    assert "无需单独开关" in execute("/site search mteam off", 5, store, _actions())
    assert store.get().sites[0].search.enabled is True

    # 仅更新 cf_clearance 时保留原登录 Cookie
    cf_reply = execute("/site cookie mteam cf_clearance=cf_only_token", 5, store, _actions())
    assert "cf_only_token" not in cf_reply
    assert store.get().sites[0].cookie == "uid=7; pass=secret-cookie; cf_clearance=cf_only_token"

    # /ua 查看、设置与清空通用 User-Agent
    assert "未配置" in execute("/ua", 5, store, _actions())
    ua = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/134.0.0.0 Safari/537.36"
    assert "所有站点生效" in execute(f"/ua User-Agent: {ua}", 5, store, _actions())
    assert store.get().http.user_agent == ua
    assert "已清空" in execute("/ua clear", 5, store, _actions())
    assert store.get().http.user_agent == ""

    # /set 调整辅种降频参数
    assert "已更新 reseed_pause" in execute("/set reseed_pause 12", 5, store, _actions())
    assert store.get().reseed.pause_seconds == 12.0


def test_plain_text_is_parsed_as_config_and_unknown_commands_stay_commands(tmp_path):
    store = _store(tmp_path, [5])
    seen = []
    actions = _actions()
    actions.configure = lambda text: seen.append(text) or "已保存"
    assert execute("qB 在 http://127.0.0.1:9", 5, store, actions) == "已保存"
    assert seen == ["qB 在 http://127.0.0.1:9"]
    assert execute("qB 在 http://127.0.0.1:9", 9, store, actions) == ""
    assert seen == ["qB 在 http://127.0.0.1:9"]
    assert "没有这个命令" in execute("/nope", 5, store, actions)
    assert "一句话" in execute("/help", 5, store, actions)


def test_empty_allow_list_replies_with_the_user_id(tmp_path):
    store = _store(tmp_path, [])
    text = execute("/help", 42, store, _actions())
    assert "42" in text


def test_poll_replies_to_allowed_user():
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/getUpdates"):
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": [
                        {
                            "update_id": 7,
                            "message": {"text": "/help", "from": {"id": 5}, "chat": {"id": 5}},
                        }
                    ],
                },
            )
        sent.append(json.loads(request.content.decode()))
        return httpx.Response(200, json={"ok": True, "result": {}})

    config = AppConfig(telegram=TelegramConfig(token="123:abc", allowed_user_ids=[5]))
    bot = TelegramBot(lambda: config, transport=httpx.MockTransport(handler))
    bot.poll_once(lambda user, text: "帮助", timeout=0)
    assert sent and sent[0]["chat_id"] == 5
    assert "帮助" in sent[0]["text"]


def test_offset_persistence_and_chunked_replies_and_tidy_command(tmp_path):
    offset_file = tmp_path / "telegram-offset"
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/getUpdates"):
            body = json.loads(request.content.decode())
            if body["offset"] == 0:
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "result": [
                            {
                                "update_id": 15,
                                "message": {"text": "/tidy go", "from": {"id": 5}, "chat": {"id": 5}},
                            }
                        ],
                    },
                )
            return httpx.Response(200, json={"ok": True, "result": []})
        sent.append(json.loads(request.content.decode()))
        return httpx.Response(200, json={"ok": True, "result": {}})

    store = _store(tmp_path, [5])
    actions = _actions()
    actions.tidy = lambda go: "执行整理" if go else "预览整理"
    assert execute("/tidy", 5, store, actions) == "预览整理"
    assert execute("/tidy go", 5, store, actions) == "执行整理"

    config = AppConfig(telegram=TelegramConfig(token="123:abc", allowed_user_ids=[5]))
    bot = TelegramBot(lambda: config, transport=httpx.MockTransport(handler), offset_path=offset_file)
    bot.poll_once(lambda user, text: execute(text, user, store, actions), timeout=0)
    assert offset_file.read_text(encoding="utf-8").strip() == "16"

    # 重建实例后仍记住 offset=16，不会重复处理 /tidy 或 /update
    bot2 = TelegramBot(lambda: config, transport=httpx.MockTransport(handler), offset_path=offset_file)
    assert bot2._offset == 16

    long_text = "\n".join(f"line-{i:04d}-" + ("x" * 100) for i in range(60))
    chunks = split_chunks(long_text, 1000)
    assert len(chunks) > 5
    assert all(len(chunk) <= 1000 for chunk in chunks)
    assert "\n".join(chunks) == long_text


def test_logs_command_and_secret_scrubbing(tmp_path):
    from ptmanager.logutil import scrub_log_text, tail_log

    log_file = tmp_path / "ptmanager.log"
    log_file.write_text(
        "2026-12-26 INFO start bot123456:ABCDEFGHIJKLMNOPQRSTUV sk-1234567890abcdef123456\n"
        "2026-12-26 INFO Cookie: uid=1; pass=secret\n",
        encoding="utf-8",
    )
    out = tail_log(log_file, 10)
    assert "ABCDEFGHIJKLMNOPQRSTUV" not in out
    assert "sk-1234567890abcdef123456" not in out
    assert "pass=secret" not in out
    assert "bot***" in out
    assert "sk-***" in out
    assert scrub_log_text("url?api_key=mysecret123&x=1") == "url?api_key=***&x=1"

    store = _store(tmp_path, [5])
    actions = _actions()
    actions.logs = lambda n: f"最近 {n} 行日志"
    assert execute("/logs 25", 5, store, actions) == "最近 25 行日志"
