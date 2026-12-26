from __future__ import annotations

from html import escape
import os

from ptmanager.config import AppConfig
from ptmanager.models import StepResult
from ptmanager.store import format_update_interval
from ptmanager.telegram import BotReply

_LEVEL_ICON = {
    "ok": "✅",
    "info": "ℹ️",
    "warn": "⚠️",
    "error": "❌",
}

_DISCOUNT_BADGE = {
    "2xFree": "🔥 <b>2xFree</b>",
    "Free": "🆓 <b>Free</b>",
    "2x50%": "🏷 <b>2x50%</b>",
    "50%": "🏷 <b>50%</b>",
    "30%": "🏷 <b>30%</b>",
    "2x": "⬆️ <b>2x</b>",
}

_CHECKIN_ICON = {
    "ok": "🟢",
    "already": "🟢",
    "skipped": "⚪",
    "failed": "🔴",
}

DEFAULT_SEARCH_PAGE_SIZE = 6


def _e(value: object) -> str:
    return escape(str(value or ""), quote=False)


def render_help_card() -> BotReply:
    text = "\n\n".join(
        [
            "🤖 <b>PT 管家 · 使用指南</b>",
            "<b>🔍 搜片与自动下载</b>\n"
            "<blockquote>"
            "• <code>/search 关键词</code>（简写 <code>/s</code>）：搜索 PT 站点并展示卡片，点按钮直接下到 qB\n"
            "• <code>/search @站点id 关键词</code>：只在指定站点搜索\n"
            "• <code>/search go 关键词</code>：搜索并自动选最优种子推送给 qB\n"
            "• <code>/dl 1</code> 或 <code>/dl 1 3</code>：按编号下载；发 <code>/dl</code> 重看上次列表"
            "</blockquote>",
            "<b>🔗 媒体库整理与入库</b>\n"
            "<blockquote>"
            "• <code>/link</code> / <code>/link go</code>：预览或执行 TMDB 中文硬链接（已有同 inode 自动跳过）\n"
            "• <code>/tidy</code> / <code>/tidy go</code>：整理下载目录裸视频并合并单集剧集文件夹\n"
            "• <code>/reseed</code> / <code>/reseed go</code>：预览或执行跨站自动辅种"
            "</blockquote>",
            "<b>✅ 签到与运行维护</b>\n"
            "<blockquote>"
            "• <code>/status</code>：仪表盘状态总览\n"
            "• <code>/checkin</code> [站点id]：立即执行站点签到\n"
            "• <code>/config</code> · <code>/sites</code> · <code>/logs 50</code> · <code>/update</code>"
            "</blockquote>",
            "💬 <i>最省事的用法：直接发一句话（如「搜一下哈利波特」「下载第 1 个」「搜一下沙丘2直接下到 qb」），或整段粘贴站点/Cookie/路径配置（也支持 .txt/.yaml 文件），DeepSeek 会自动识别处理。</i>",
        ]
    )
    buttons = (
        (("📊 运行状态", "act:status"), ("✅ 立即签到", "act:checkin")),
        (("🔗 硬链接预览", "act:link_preview"), ("🧹 整理预览", "act:tidy_preview")),
        (("⚙️ 查看配置", "act:config"), ("🌐 站点状态", "act:sites")),
    )
    return BotReply(text=text, html=True, buttons=buttons)


def render_status_card(
    config: AppConfig,
    *,
    qb_version: str | None,
    qb_error: str | None,
    pending_link: int,
    waiting_reseed: int,
    latest_checkins: dict[str, dict],
    edit_in_place: bool = False,
) -> BotReply:
    sections: list[str] = ["📊 <b>PT 管家 · 运行仪表盘</b>"]

    if qb_error:
        qb_lines = [f"🔴 qBittorrent：{_e(qb_error)}"]
    else:
        pending_dot = "🟢" if pending_link == 0 else "🟡"
        qb_lines = [
            f"🟢 qBittorrent：<code>{_e(qb_version)}</code>",
            f"{pending_dot} 待硬链接：<code>{pending_link}</code> 个  ·  待校验辅种：<code>{waiting_reseed}</code> 个",
        ]
    qb_lines.append(f"📥 下载目录：<code>{_e(config.paths.local_prefix or '未设置')}</code>")
    qb_lines.append(f"🎬 硬链接库：<code>{_e(config.hardlink.root or '未设置')}</code>")
    sections.append("<b>📥 下载器与媒体库</b>\n<blockquote>" + "\n".join(qb_lines) + "</blockquote>")

    if not config.sites:
        site_lines = ["⚪ 还没有配置站点，直接把网址和 Cookie 发给我即可"]
    else:
        site_lines = []
        for site in config.sites:
            last = latest_checkins.get(site.id)
            if last:
                icon = _CHECKIN_ICON.get(str(last.get("status") or ""), "⚪")
                msg = _short(str(last.get("message") or ""), 46)
                when = str(last.get("created_at") or "")
                stamp = when[5:16] if len(when) >= 16 else when
                site_lines.append(f"{icon} <b>{_e(site.name)}</b>  <code>{_e(stamp)}</code>  {_e(msg)}")
            else:
                dot = "🟡" if site.cookie else "⚪"
                site_lines.append(f"{dot} <b>{_e(site.name)}</b>  <i>还没有签到记录</i>")
    sections.append("<b>✅ 站点签到</b>\n<blockquote>" + "\n".join(site_lines) + "</blockquote>")

    tmdb_state = "🟢 已填写" if config.tmdb.api_key else "🔴 未填写"
    upd_state = format_update_interval(config.update.interval_minutes) if config.update.enabled else "关"
    auto_lines = [
        f"⏰ 定时签到：<code>{_e(config.scheduler.checkin_cron)}</code>（{_e(config.scheduler.timezone)}）",
        f"🎞 TMDB Key：{tmdb_state}  ·  热更新：<code>{_e(upd_state)}</code>",
    ]
    sections.append("<b>⚙️ 自动化状态</b>\n<blockquote>" + "\n".join(auto_lines) + "</blockquote>")

    buttons = (
        (("✅ 立即签到", "act:checkin"), ("🔗 硬链接预览", "act:link_preview"), ("🔄 刷新", "act:status_refresh")),
        (("🧹 整理预览", "act:tidy_preview"), ("⚙️ 完整配置", "act:config"), ("⬆️ 检查更新", "act:update")),
    )
    return BotReply(text="\n\n".join(sections), html=True, buttons=buttons, edit_in_place=edit_in_place)


def render_config_card(config: AppConfig) -> BotReply:
    llm_state = (
        "🟢 已填写"
        if config.llm.api_key
        else ("🔑 环境变量" if os.environ.get("DEEPSEEK_API_KEY", "").strip() else "🔴 未填写")
    )
    tmdb_state = "🟢 已填写" if config.tmdb.api_key else "🔴 未填写"
    qb_pwd = "🟢 已填写" if config.qbittorrent.password else "⚪ 免密/未填"
    users = "、".join(str(uid) for uid in config.telegram.allowed_user_ids) or "未设置"
    lang = "中文" if config.library.language == "zh" else "英文"
    subfolder = "开" if config.qbittorrent.enforce_subfolder else "关"
    orphans = "开" if config.qbittorrent.tidy_orphans else "关"

    qb_block = [
        f"• 地址：<code>{_e(config.qbittorrent.url)}</code>",
        f"• 账号：<code>{_e(config.qbittorrent.username or '免登录')}</code>  ·  密码：{qb_pwd}",
        f"• 自动套文件夹：<code>{subfolder}</code>  ·  裸视频整理：<code>{orphans}</code>",
        f"• 本机下载目录：<code>{_e(config.paths.local_prefix or '未设置')}</code>",
    ]
    if config.paths.qb_prefix:
        qb_block.append(f"• qB 路径前缀：<code>{_e(config.paths.qb_prefix)}</code>")
    qb_block.append(f"• 硬链接目录：<code>{_e(config.hardlink.root or '未设置')}</code>")
    if config.reseed.mirror_root:
        qb_block.append(f"• 辅种镜像目录：<code>{_e(config.reseed.mirror_root)}</code>")
    if config.reseed.watch_dir:
        qb_block.append(f"• 辅种监听目录：<code>{_e(config.reseed.watch_dir)}</code>")

    ai_block = [
        f"• 模型：<code>{_e(config.llm.model)}</code>（{llm_state}）",
        f"• TMDB Key：{tmdb_state}  ·  目录语言：<code>{lang}</code>",
        f"• 允许用户：<code>{_e(users)}</code>",
    ]
    if config.http.proxy:
        ai_block.append(f"• HTTP 代理：<code>{_e(config.http.proxy)}</code>")
    if config.telegram.proxy:
        ai_block.append(f"• Telegram 代理：<code>{_e(config.telegram.proxy)}</code>")

    upd = config.update
    upd_line = (
        f"🟢 <code>{_e(format_update_interval(upd.interval_minutes))}</code> · 分支 <code>{_e(upd.branch or '当前')}</code>"
        if upd.enabled
        else "⚪ 关闭"
    )
    sched_block = [
        f"• 签到 Cron：<code>{_e(config.scheduler.checkin_cron)}</code>（{_e(config.scheduler.timezone)}）",
        f"• 热更新：{upd_line}",
    ]

    sections = [
        "⚙️ <b>当前配置总览</b>（密钥已脱敏）",
        "<b>📥 qBittorrent 与路径</b>\n<blockquote>" + "\n".join(qb_block) + "</blockquote>",
        "<b>🤖 识别、模型与网络</b>\n<blockquote>" + "\n".join(ai_block) + "</blockquote>",
        "<b>🔄 调度与热更新</b>\n<blockquote>" + "\n".join(sched_block) + "</blockquote>",
        "<b>🌐 PT 站点</b>\n<blockquote>" + "\n".join(_site_summary_lines(config)) + "</blockquote>",
    ]
    buttons = (
        (("📊 运行状态", "act:status"), ("🌐 站点详情", "act:sites"), ("🔄 重载配置", "act:reload")),
    )
    return BotReply(text="\n\n".join(sections), html=True, buttons=buttons)


def render_sites_card(config: AppConfig) -> BotReply:
    text = "🌐 <b>PT 站点与 Cookie 状态</b>\n\n<blockquote>" + "\n".join(_site_summary_lines(config)) + "</blockquote>"
    buttons = (
        (("✅ 立即全部签到", "act:checkin"), ("⚙️ 完整配置", "act:config")),
    )
    return BotReply(text=text, html=True, buttons=buttons)


def render_search_page(
    query: str,
    rows: list[dict],
    *,
    total_found: int | None = None,
    page: int = 1,
    page_size: int = DEFAULT_SEARCH_PAGE_SIZE,
    warnings: list[str] | None = None,
    edit_in_place: bool = False,
) -> BotReply:
    if not rows:
        warn_block = _warn_lines(warnings)
        body = f"🔍 <b>搜索「{_e(query)}」</b>\n\n<blockquote>ℹ️ 没有找到相关种子，换个关键词或英文片名试试。</blockquote>"
        if warn_block:
            body += "\n\n" + warn_block
        return BotReply(text=body, html=True, edit_in_place=edit_in_place)

    total_cached = len(rows)
    total_pages = max(1, (total_cached + page_size - 1) // page_size)
    page = max(1, min(page, total_pages))
    start = (page - 1) * page_size
    page_rows = rows[start : start + page_size]
    end = start + len(page_rows)
    found_num = total_found if total_found and total_found >= total_cached else total_cached

    header = (
        f"🔍 <b>搜索「{_e(query)}」</b>\n"
        f"共找到 <code>{found_num}</code> 条 · 展示第 <code>{start + 1}–{end}</code> 条"
        f"（第 <code>{page}/{total_pages}</code> 页 · 按做种数排序）"
    )
    cards: list[str] = [header]
    for row in page_rows:
        idx = int(row["idx"])
        cards.append(_format_search_card(idx, row))

    if warnings:
        cards.append(_warn_lines(warnings))

    cards.append("💡 <i>点击下方按钮直接下载并推送给 qBittorrent，或发 <code>/dl 1 3</code> 批量下载。</i>")

    button_rows: list[tuple[tuple[str, str], ...]] = []
    dl_buttons = [(f"⬇️ #{int(row['idx'])}", f"dl:{int(row['idx'])}") for row in page_rows]
    for i in range(0, len(dl_buttons), 3):
        button_rows.append(tuple(dl_buttons[i : i + 3]))

    nav_row: list[tuple[str, str]] = []
    if page > 1:
        nav_row.append((f"⬅️ 第 {page - 1} 页", f"sp:{page - 1}"))
    nav_row.append(("⚡ 自动下最优", "dl:best"))
    if page < total_pages:
        nav_row.append((f"第 {page + 1} 页 ➡️", f"sp:{page + 1}"))
    button_rows.append(tuple(nav_row))

    return BotReply(
        text="\n\n".join(cards),
        html=True,
        buttons=tuple(button_rows),
        edit_in_place=edit_in_place,
    )


def render_download_results(
    results: list[StepResult],
    *,
    alternatives: list[dict] | None = None,
) -> BotReply:
    sections: list[str] = ["🚀 <b>推送种子到 qBittorrent</b>"]
    lines: list[str] = []
    for item in results:
        icon = _LEVEL_ICON.get(item.level, "•")
        lines.append(f"{icon} {_e(item.message)}")
    sections.append("<blockquote>" + "\n".join(lines) + "</blockquote>")

    buttons: list[tuple[tuple[str, str], ...]] = []
    if alternatives:
        alt_lines = []
        alt_btns: list[tuple[str, str]] = []
        for row in alternatives[:4]:
            idx = int(row["idx"])
            badge = _DISCOUNT_BADGE.get(str(row.get("discount") or ""), "")
            badge_part = f"{badge} · " if badge else ""
            size_part = f"<code>{_e(row['size_text'])}</code> · " if row.get("size_text") else ""
            seed_part = f"🌱<code>{row['seeders']}</code> " if row.get("seeders") is not None else ""
            title = _short(str(row.get("name") or f"#{row.get('torrent_id')}"), 64)
            alt_lines.append(f"<b>{idx}.</b> {badge_part}{size_part}{seed_part}{_e(title)}")
            alt_btns.append((f"⬇️ 改下 #{idx}", f"dl:{idx}"))
        sections.append("<b>🔀 其他候选版本</b>\n<blockquote>" + "\n".join(alt_lines) + "</blockquote>")
        for i in range(0, len(alt_btns), 2):
            buttons.append(tuple(alt_btns[i : i + 2]))
    buttons.append((("📄 查看搜索列表", "sp:1"), ("📊 查看状态", "act:status")))
    return BotReply(text="\n\n".join(sections), html=True, buttons=tuple(buttons))


def render_step_results(
    title: str,
    icon: str,
    results: list[StepResult],
    *,
    confirm_button: tuple[str, str] | None = None,
    extra_buttons: tuple[tuple[str, str], ...] = (),
    max_lines: int = 32,
) -> BotReply:
    shown = results[:max_lines]
    body_lines = [f"{_LEVEL_ICON.get(item.level, '•')} {_e(item.message)}" for item in shown]
    if len(results) > max_lines:
        body_lines.append(f"<i>… 另有 {len(results) - max_lines} 条已省略</i>")
    if not body_lines:
        body_lines = ["ℹ️ 没有新的结果"]

    text = f"{icon} <b>{_e(title)}</b>\n\n<blockquote>" + "\n".join(body_lines) + "</blockquote>"
    rows: list[tuple[tuple[str, str], ...]] = []
    if confirm_button is not None:
        rows.append((confirm_button,))
    if extra_buttons:
        rows.append(extra_buttons)
    return BotReply(text=text, html=True, buttons=tuple(rows))


def render_logs_card(log_text: str, count: int) -> BotReply:
    trimmed = log_text.strip()
    if len(trimmed) > 3300:
        trimmed = "…（已截取末尾）\n" + trimmed[-3250:]
    text = (
        f"📋 <b>最近 {count} 行运行日志</b>\n\n"
        f"<blockquote expandable><pre>{_e(trimmed)}</pre></blockquote>"
    )
    buttons = ((("🔄 刷新日志", f"act:logs:{count}"), ("📊 运行状态", "act:status")),)
    return BotReply(text=text, html=True, buttons=buttons)


def render_notice_card(title: str, icon: str, message: str) -> BotReply:
    text = f"{icon} <b>{_e(title)}</b>\n\n<blockquote>{_e(message)}</blockquote>"
    return BotReply(text=text, html=True)


def _format_search_card(idx: int, row: dict) -> str:
    meta: list[str] = []
    badge = _DISCOUNT_BADGE.get(str(row.get("discount") or ""), "")
    if badge:
        meta.append(badge)
    size_text = str(row.get("size_text") or "")
    if size_text:
        meta.append(f"<code>{_e(size_text)}</code>")
    seeders = row.get("seeders")
    leechers = row.get("leechers")
    if seeders is not None or leechers is not None:
        seed_icon = "🥀" if seeders == 0 else "🌱"
        up = "?" if seeders is None else str(seeders)
        down = "?" if leechers is None else str(leechers)
        meta.append(f"{seed_icon} <code>{up}</code> / ⬇️ <code>{down}</code>")
    site_name = str(row.get("site_name") or row.get("site_id") or "")
    if site_name:
        meta.append(f"<code>{_e(site_name)}</code>")

    head = f"<b>#{idx}</b>  " + " · ".join(meta)
    title = str(row.get("name") or f"种子 #{row.get('torrent_id')}")
    subtitle = str(row.get("subtitle") or "").strip()
    lines = [f"<b>{_e(title)}</b>"]
    if subtitle and subtitle != title:
        lines.append(f"<i>{_e(_short(subtitle, 100))}</i>")
    return f"{head}\n<blockquote>" + "\n".join(lines) + "</blockquote>"


def _site_summary_lines(config: AppConfig) -> list[str]:
    if not config.sites:
        return ["⚪ 还没有配置站点，直接发站点网址和 Cookie 给我即可"]
    lines: list[str] = []
    for site in config.sites:
        ck = "🟢 Cookie" if site.cookie else "🔴 无Cookie"
        ci = "签到开" if site.checkin.enabled else "签到关"
        sr = "辅种搜开" if site.search.enabled else "辅种搜关"
        lines.append(
            f"• <b>{_e(site.name)}</b> (<code>{_e(site.id)}</code>) — {ck} · {ci} · {sr}\n"
            f"  <code>{_e(site.url)}</code>"
        )
    return lines


def _warn_lines(warnings: list[str] | None) -> str:
    if not warnings:
        return ""
    return "<blockquote>" + "\n".join(f"⚠️ {_e(w)}" for w in warnings) + "</blockquote>"


def _short(text: str, limit: int) -> str:
    compact = " ".join(text.split())
    if len(compact) <= limit:
        return compact
    return compact[: limit - 1] + "…"
