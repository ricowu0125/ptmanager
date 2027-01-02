from __future__ import annotations

import json

import httpx

from ptmanager.botcmd import CommandActions, execute
from ptmanager.config import AppConfig, HardlinkConfig, PathConfig, QbConfig, SiteConfig, TelegramConfig, TmdbConfig
from ptmanager.models import StepResult
from ptmanager.store import ConfigStore
from ptmanager.telegram import BotReply, TelegramBot
from ptmanager.ui import (
    collect_download_progress,
    render_config_card,
    render_download_results,
    render_help_card,
    render_logs_card,
    render_progress_card,
    render_search_page,
    render_sites_card,
    render_status_card,
    render_step_results,
)


def _sample_rows(count: int) -> list[dict]:
    rows = []
    for i in range(1, count + 1):
        rows.append(
            {
                "idx": i,
                "query": "Harry Potter",
                "site_id": "aud",
                "site_name": "观众",
                "torrent_id": str(7000 + i),
                "name": f"Harry.Potter.S01E{i:02d} <2160p> & DV",
                "subtitle": f"哈利·波特 第{i}集 <中字>",
                "size_text": f"{10 + i}.5 GB",
                "size_bytes": (10 + i) * 1024**3,
                "seeders": 0 if i == count else 100 - i,
                "leechers": 3,
                "discount": "Free" if i == 1 else ("2xFree" if i == 2 else ""),
            }
        )
    return rows


def test_search_page_renders_html_cards_escapes_special_chars_and_paginates():
    rows = _sample_rows(10)
    page1 = render_search_page("Harry & Potter", rows, total_found=42, page=1, page_size=6)
    assert page1.html is True
    assert "Harry &amp; Potter" in page1.text
    assert "&lt;2160p&gt; &amp; DV" in page1.text
    assert "&lt;中字&gt;" in page1.text
    assert "🆓 <b>Free</b>" in page1.text
    assert "🔥 <b>2xFree</b>" in page1.text
    assert "<blockquote>" in page1.text
    assert "42" in page1.text

    # 按钮包含 #1-#6 下载按钮、自动下最优、以及下一页
    flat_cb = [cb for row in page1.buttons for _label, cb in row]
    assert flat_cb[:6] == ["dl:1", "dl:2", "dl:3", "dl:4", "dl:5", "dl:6"]
    assert "dl:best" in flat_cb
    assert "sp:2" in flat_cb
    assert "sp:0" not in flat_cb

    page2 = render_search_page("Harry & Potter", rows, total_found=42, page=2, page_size=6, edit_in_place=True)
    assert page2.edit_in_place is True
    assert "🥀 <code>0</code>" in page2.text
    flat_cb2 = [cb for row in page2.buttons for _label, cb in row]
    assert flat_cb2[:4] == ["dl:7", "dl:8", "dl:9", "dl:10"]
    assert "sp:1" in flat_cb2
    assert "sp:3" not in flat_cb2


def test_cards_hide_secrets_and_include_interactive_buttons():
    config = AppConfig(
        qbittorrent=QbConfig(url="http://127.0.0.1:6363", username="admin", password="super-secret-password"),
        paths=PathConfig(local_prefix="/share/Public/Media/Audio"),
        hardlink=HardlinkConfig(root="/share/Public/Media/AudioHardlink"),
        tmdb=TmdbConfig(api_key="tmdb-secret-12345"),
        telegram=TelegramConfig(token="tg-secret-token", allowed_user_ids=[7271668190]),
        sites=[SiteConfig(id="aud", name="观众", url="https://audiences.me", cookie="uid=1; pass=secret-cookie-val")],
    )
    cfg_card = render_config_card(config)
    assert cfg_card.html is True
    for secret in ("super-secret-password", "tmdb-secret-12345", "tg-secret-token", "secret-cookie-val"):
        assert secret not in cfg_card.text

    status_card = render_status_card(
        config,
        qb_version="v5.0.4",
        qb_error=None,
        pending_link=0,
        waiting_reseed=2,
        latest_checkins={"aud": {"status": "ok", "created_at": "2026-12-26 08:10:00", "message": "签到成功"}},
    )
    assert "v5.0.4" in status_card.text
    assert "🟢" in status_card.text
    assert any(cb == "act:checkin" for row in status_card.buttons for _, cb in row)
    assert any(cb == "act:status_refresh" for row in status_card.buttons for _, cb in row)

    sites_card = render_sites_card(config)
    assert "secret-cookie-val" not in sites_card.text
    assert "观众" in sites_card.text

    from ptmanager.sites.nexusphp import cookie_source_hash

    sites_card_persisted = render_sites_card(
        config,
        persisted_cookies={
            "aud": {
                "site_id": "aud",
                "cookie": "uid=1; pass=secret-cookie-val; cf_clearance=fresh",
                "source_hash": cookie_source_hash("uid=1; pass=secret-cookie-val"),
                "updated_at": "2027-01-02 10:35:00",
            }
        },
    )
    assert "自动更新 01-02 10:35" in sites_card_persisted.text
    assert "secret-cookie-val" not in sites_card_persisted.text
    assert "fresh" not in sites_card_persisted.text

    help_card = render_help_card()
    assert "/search" in help_card.text and "/dl" in help_card.text

    logs_card = render_logs_card("2026-12-26 INFO <ok> & ready", 40)
    assert "<blockquote expandable><pre>" in logs_card.text
    assert "&lt;ok&gt; &amp; ready" in logs_card.text

    dl_card = render_download_results(
        [StepResult("ok", "已推送《Test》")],
        alternatives=_sample_rows(3)[1:],
    )
    assert any(cb == "dl:2" for row in dl_card.buttons for _, cb in row)

    preview_card = render_step_results(
        "硬链接预览",
        "🔗",
        [StepResult("ok", "将硬链接《盗梦空间》")],
        confirm_button=("▶️ 立即执行", "act:link_go"),
    )
    assert any(cb == "act:link_go" for row in preview_card.buttons for _, cb in row)


def test_telegram_bot_sends_html_falls_back_on_400_and_handles_callbacks():
    calls: list[tuple[str, dict]] = []
    fail_html_once = [True]

    def handler(request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        payload = json.loads(request.content.decode("utf-8"))
        calls.append((method, payload))
        if method == "sendMessage" and payload.get("parse_mode") == "HTML" and fail_html_once[0]:
            fail_html_once[0] = False
            return httpx.Response(400, json={"ok": False, "description": "Bad Request: can't parse entities"})
        if method == "getUpdates":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": [
                        {
                            "update_id": 10,
                            "callback_query": {
                                "id": "cb-stranger",
                                "from": {"id": 999},
                                "message": {"message_id": 50, "chat": {"id": 999}},
                                "data": "dl:1",
                            },
                        },
                        {
                            "update_id": 11,
                            "callback_query": {
                                "id": "cb-allowed",
                                "from": {"id": 5},
                                "message": {"message_id": 51, "chat": {"id": 5}},
                                "data": "sp:2",
                            },
                        },
                    ],
                },
            )
        return httpx.Response(200, json={"ok": True, "result": {}})

    config = AppConfig(telegram=TelegramConfig(token="bot-token", allowed_user_ids=[5]))
    bot = TelegramBot(lambda: config, transport=httpx.MockTransport(handler))

    # HTML 发送返回 400 时自动去标签回退纯文本，并保留内联按钮
    ok = bot.send(BotReply("<b>标题</b>", html=True, buttons=((("按钮", "act:status"),),)), chat_id=5)
    assert ok is True
    send_calls = [p for m, p in calls if m == "sendMessage"]
    assert len(send_calls) == 2
    assert send_calls[0]["parse_mode"] == "HTML"
    assert "parse_mode" not in send_calls[1]
    assert send_calls[1]["text"] == "标题"
    assert send_calls[1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == "act:status"

    # 回调按钮：陌生人忽略，允许用户应答并原位编辑消息
    calls.clear()
    seen_cb: list[tuple[int, str]] = []
    bot.poll_once(
        lambda _u, _t: "",
        on_callback=lambda u, d: (seen_cb.append((u, d)), BotReply("<b>第 2 页</b>", html=True, edit_in_place=True))[1],
    )
    assert seen_cb == [(5, "sp:2")]
    methods = [m for m, _p in calls]
    assert "answerCallbackQuery" in methods
    assert "editMessageText" in methods
    edit_payload = next(p for m, p in calls if m == "editMessageText")
    assert edit_payload["message_id"] == 51
    assert edit_payload["parse_mode"] == "HTML"


def test_telegram_poll_catches_handler_exceptions_instead_of_crashing():
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        payload = json.loads(request.content.decode("utf-8"))
        if method == "getUpdates":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": [
                        {
                            "update_id": 20,
                            "message": {"from": {"id": 5}, "chat": {"id": 5}, "text": "/update"},
                        }
                    ],
                },
            )
        if method == "sendMessage":
            sent.append(payload["text"])
        return httpx.Response(200, json={"ok": True, "result": {}})

    config = AppConfig(telegram=TelegramConfig(token="bot-token", allowed_user_ids=[5]))
    bot = TelegramBot(lambda: config, transport=httpx.MockTransport(handler))

    def boom(_user: int, _text: str):
        raise RuntimeError("boom-error")

    bot.poll_once(boom)
    assert any("boom-error" in msg for msg in sent)


def test_download_progress_collection_card_and_command(tmp_path):
    torrents = [
        {
            "name": "Paused.Show.S01",
            "state": "stoppedDL",
            "progress": 0.25,
            "size": 10 * 1024**3,
            "completed": 2560 * 1024**2,
            "dlspeed": 0,
            "upspeed": 0,
            "eta": 8640000,
        },
        {
            "name": "Harry.Potter.S01E03 <2160p>",
            "state": "downloading",
            "progress": 0.642,
            "size": 8 * 1024**3,
            "completed": int(8 * 1024**3 * 0.642),
            "dlspeed": 20 * 1024**2,
            "upspeed": 1024**2,
            "eta": 192,
        },
        {
            "name": "Done.Old.Movie",
            "state": "stalledUP",
            "progress": 1.0,
            "size": 5 * 1024**3,
            "dlspeed": 0,
            "upspeed": 512 * 1024,
            "completion_on": 1700000100,
        },
        {
            "name": "Done.New.Movie",
            "state": "uploading",
            "progress": 1.0,
            "size": 15 * 1024**3,
            "dlspeed": 0,
            "upspeed": 2 * 1024**2,
            "completion_on": 1700000900,
        },
    ]

    downloading, recent, total_dl, total_up = collect_download_progress(torrents)
    assert [t["name"] for t in downloading] == ["Harry.Potter.S01E03 <2160p>", "Paused.Show.S01"]
    assert [t["name"] for t in recent] == ["Done.New.Movie", "Done.Old.Movie"]
    assert total_dl == 20 * 1024**2
    assert total_up == 3 * 1024**2 + 512 * 1024

    card = render_progress_card(
        downloading,
        recent_completed=recent,
        total_dl_speed=total_dl,
        total_up_speed=total_up,
        checked_at="23:15:00",
        edit_in_place=True,
    )
    assert card.html is True
    assert card.edit_in_place is True
    assert "正在下载（2 个）" in card.text
    assert "Harry.Potter.S01E03 &lt;2160p&gt;" in card.text
    assert "██████░░░░ 64.2%" in card.text
    assert "20.0 MB/s" in card.text
    assert "3分12秒" in card.text
    assert "已停止" in card.text
    assert "23:15:00" in card.text
    assert any(cb == "act:progress_refresh" for row in card.buttons for _, cb in row)

    empty_card = render_progress_card([], recent_completed=recent, total_dl_speed=0, total_up_speed=1024**2)
    assert "当前没有正在下载的任务" in empty_card.text
    assert "Done.New.Movie" in empty_card.text

    # 命令路由 /progress /p /downloading
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text("telegram:\n  allowed_user_ids: [1]\n", encoding="utf-8")
    store = ConfigStore(cfg_path)
    called = []
    actions = CommandActions(
        status=lambda: "ok",
        checkin=lambda _s: "ok",
        link=lambda _g: "ok",
        reseed=lambda _g: "ok",
        reload=lambda: "ok",
        update=lambda: "ok",
        configure=lambda _t: "ok",
        progress=lambda: (called.append("p"), "PROGRESS_OK")[1],
    )
    assert execute("/progress", 1, store, actions) == "PROGRESS_OK"
    assert execute("/p", 1, store, actions) == "PROGRESS_OK"
    assert execute("/downloading", 1, store, actions) == "PROGRESS_OK"
    assert len(called) == 3
