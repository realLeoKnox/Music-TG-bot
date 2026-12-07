import asyncio
import html
import logging
import os
import re
import secrets
import time
from collections import OrderedDict
from functools import wraps
from typing import Any

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatType, MessageEntityType, ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from config import (
    ADMIN_USER_ID,
    BOT_TOKEN,
    CACHE_DIR,
    CACHE_TTL_SECONDS,
    PERSISTENT_DIR,
    REQUIRE_AUTH_FOR_ALL,
    ROUTE_MODES,
    SOURCE_LABELS,
    SOURCE_PRESETS,
    TEXT_TRIGGER_MODES,
    TG_API_PROXY,
    TG_MAX_UPLOAD_MB,
    load_allowed_users,
    mask_proxy_url,
    runtime_config,
    sanitize_error,
    save_allowed_users,
    validate_proxy_url,
    validate_startup_config,
)
from sources import (
    CONNECTIVITY_TARGETS,
    ROUTE_LABELS,
    TrackItem,
    clean_audio_title,
    download_track,
    format_connectivity_report,
    format_duration,
    parse_source_query,
    probe_route,
    route_health,
    run_connectivity_check,
    search_music,
    track_registry,
)

# --- 日志配置 ---
logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("ytmusic_bot")
logging.getLogger("httpx").setLevel(logging.WARNING)

# 授权列表（持久化到 allowed_users.json）
ALLOWED_USERS: set[int] = load_allowed_users(ADMIN_USER_ID)

# 简易运行统计数据
STATS: dict[str, Any] = {
    "start_time": time.time(),
    "tg_sends": 0,
    "server_saves": 0,
}

# 并发下载锁 & 兜底定时清理任务
_DOWNLOAD_LOCKS: dict[tuple[str, str], asyncio.Lock] = {}
_FALLBACK_CLEANUP_TASK: asyncio.Task | None = None

# 搜索词短令牌（用于“切换备用源重新搜索”按钮，避免超过 Telegram 64 字节限制）
_SEARCH_QUERY_CACHE: OrderedDict[str, tuple[float, str, bool]] = OrderedDict()

# 管理员交互式输入状态（user_id -> state dict）
_ADMIN_INPUT_STATE: dict[int, dict[str, Any]] = {}


def _register_search_token(clean_query: str, force_save: bool) -> str:
    now = time.time()
    expired = [k for k, (ts, _, _) in _SEARCH_QUERY_CACHE.items() if now - ts > 1800]
    for k in expired:
        _SEARCH_QUERY_CACHE.pop(k, None)
    token = secrets.token_urlsafe(6)
    _SEARCH_QUERY_CACHE[token] = (now, clean_query, force_save)
    while len(_SEARCH_QUERY_CACHE) > 500:
        _SEARCH_QUERY_CACHE.popitem(last=False)
    return token


def _get_search_token(token: str) -> tuple[str, bool] | None:
    entry = _SEARCH_QUERY_CACHE.get(token)
    if not entry:
        return None
    ts, query, force_save = entry
    if time.time() - ts > 1800:
        _SEARCH_QUERY_CACHE.pop(token, None)
        return None
    return query, force_save


def is_admin(update: Update) -> bool:
    return bool(update.effective_user and update.effective_user.id == ADMIN_USER_ID)


def is_authorized(update: Update) -> bool:
    user_id = update.effective_user.id if update.effective_user else None
    chat_id = update.effective_chat.id if update.effective_chat else None
    return (user_id in ALLOWED_USERS) or (chat_id in ALLOWED_USERS)


def get_download_lock(target_dir: str, cache_key: str) -> asyncio.Lock:
    key = (os.path.abspath(target_dir), cache_key)
    lock = _DOWNLOAD_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _DOWNLOAD_LOCKS[key] = lock
    return lock


def check_permission(func):
    @wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE, *args, **kwargs):
        if is_authorized(update):
            return await func(update, context, *args, **kwargs)
        if update.effective_message:
            await update.effective_message.reply_text(
                "🔒 抱歉，您没有权限使用此命令。如需授权，请联系管理员。"
            )
        return None

    return wrapper


def check_optional_permission(func):
    @wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE, *args, **kwargs):
        if not REQUIRE_AUTH_FOR_ALL or is_authorized(update):
            return await func(update, context, *args, **kwargs)
        if update.effective_message:
            await update.effective_message.reply_text(
                "🔒 抱歉，您没有权限使用此命令。如需授权，请联系管理员。"
            )
        return None

    return wrapper


# --- 定时任务：清理 24 小时前的缓存 ---
def cleanup_cache_once() -> None:
    if not os.path.isdir(CACHE_DIR):
        return
    now = time.time()
    for filename in os.listdir(CACHE_DIR):
        filepath = os.path.join(CACHE_DIR, filename)
        if os.path.isfile(filepath) and (now - os.path.getmtime(filepath) > CACHE_TTL_SECONDS):
            try:
                os.remove(filepath)
                logger.info("清理过期缓存: %s", filename)
            except Exception as exc:
                logger.warning("清理缓存失败 (%s): %s", filename, exc)


async def cleanup_cache_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    await asyncio.to_thread(cleanup_cache_once)


async def _fallback_cleanup_loop() -> None:
    await asyncio.sleep(10)
    while True:
        try:
            await asyncio.to_thread(cleanup_cache_once)
        except Exception as exc:
            logger.warning("后台缓存清理异常: %s", exc)
        await asyncio.sleep(3600)


# --- 管理员面板构建 ---
def build_admin_panel() -> tuple[str, InlineKeyboardMarkup]:
    uptime = time.time() - STATS["start_time"]
    days, rem = divmod(uptime, 86400)
    hours, rem = divmod(rem, 3600)
    mins, _ = divmod(rem, 60)

    source_chain = " → ".join(SOURCE_LABELS[s] for s in runtime_config.source_order)
    allowed_list_str = html.escape(str(sorted(ALLOWED_USERS)))

    text = (
        "🛠 <b>管理员后台面板</b>\n\n"
        f"⏱ <b>运行时间</b>：{int(days)}天 {int(hours)}小时 {int(mins)}分钟\n"
        f"📊 <b>累计发送到TG</b>：{STATS['tg_sends']} 次\n"
        f"💾 <b>累计存入服务器</b>：{STATS['server_saves']} 次\n\n"
        f"🛰 <b>当前代理</b>：<code>{html.escape(runtime_config.masked_proxy())}</code>\n"
        f"🔀 <b>路由策略</b>：<code>{html.escape(runtime_config.route_mode_label())}</code>\n"
        f"🎯 <b>音乐源顺序</b>：<code>{html.escape(source_chain)}</code>\n"
        f"💬 <b>私聊/@触发</b>：<code>{html.escape(runtime_config.text_trigger_mode_label())}</code>\n"
        f"🩺 <b>最近检测</b>：{html.escape(route_health.last_check_summary)}\n\n"
        f"👥 <b>当前授权列表</b> ({len(ALLOWED_USERS)}人/群组)：\n"
        f"<code>{allowed_list_str}</code>\n\n"
        "👉 <b>快捷命令</b>：\n"
        "• 授权管理：<code>/admin add ID</code> / <code>/admin del ID</code>\n"
        "• 代理命令：<code>/admin proxy set URL</code> / <code>/admin proxy clear</code>"
    )

    keyboard = [
        [
            InlineKeyboardButton("🩺 连通性检测", callback_data="admin|check"),
            InlineKeyboardButton("🔀 路由策略", callback_data="admin|route_menu"),
        ],
        [
            InlineKeyboardButton("✏️ 设置代理", callback_data="admin|proxy_prompt"),
            InlineKeyboardButton("🗑 清除代理", callback_data="admin|proxy_clear"),
        ],
        [
            InlineKeyboardButton("🎯 备用源顺序", callback_data="admin|source_menu"),
            InlineKeyboardButton("💬 触发模式", callback_data="admin|trigger_toggle"),
        ],
        [
            InlineKeyboardButton("🔄 刷新面板", callback_data="admin|panel"),
        ],
    ]
    return text, InlineKeyboardMarkup(keyboard)


def build_route_mode_menu() -> tuple[str, InlineKeyboardMarkup]:
    current = runtime_config.route_mode
    text = (
        "🔀 <b>选择拉取路由策略</b>\n\n"
        f"当前策略：<code>{html.escape(runtime_config.route_mode_label())}</code>\n"
        f"当前代理：<code>{html.escape(runtime_config.masked_proxy())}</code>\n\n"
        "• <b>代理优先 → 自动回退直连</b>：先走代理，失败自动切本机直连\n"
        "• <b>直连优先 → 自动回退代理</b>：先走本机直连，失败自动切代理\n"
        "• <b>仅代理 / 仅本机直连</b>：严格固定单路由，不回退"
    )
    keyboard = []
    for key, label in ROUTE_MODES.items():
        mark = "✅ " if key == current else ""
        keyboard.append([InlineKeyboardButton(f"{mark}{label}", callback_data=f"admin|set_mode|{key}")])
    keyboard.append([InlineKeyboardButton("⬅️ 返回面板", callback_data="admin|panel")])
    return text, InlineKeyboardMarkup(keyboard)


def build_source_order_menu() -> tuple[str, InlineKeyboardMarkup]:
    current = runtime_config.source_order
    current_label = " → ".join(SOURCE_LABELS[s] for s in current)
    text = (
        "🎯 <b>选择音乐平台主备顺序</b>\n\n"
        f"当前顺序：<code>{html.escape(current_label)}</code>\n\n"
        "搜索失败或无结果时将按此顺序自动切换备用源。\n"
        "用户也可随时用前缀指定源，例如 <code>/music bili:稻香</code> 或 <code>/search sc:faded</code>。"
    )
    keyboard = []
    for idx, (label, order) in enumerate(SOURCE_PRESETS):
        mark = "✅ " if order == current else ""
        keyboard.append([InlineKeyboardButton(f"{mark}{label}", callback_data=f"admin|set_src|{idx}")])
    keyboard.append([InlineKeyboardButton("⬅️ 返回面板", callback_data="admin|panel")])
    return text, InlineKeyboardMarkup(keyboard)


async def apply_new_proxy_and_report(proxy_raw: str) -> str:
    """校验、探测并保存新代理，返回 HTML 反馈消息。"""
    normalized = validate_proxy_url(proxy_raw)
    probe = await probe_route(normalized, timeout=6.0)
    runtime_config.set_proxy(normalized)
    route_health.reset()

    ok_count = sum(1 for v in probe.values() if v["ok"])
    lines = [
        f"✅ <b>已保存代理配置</b>：<code>{html.escape(mask_proxy_url(normalized))}</code>",
        f"🔀 当前路由策略：<code>{html.escape(runtime_config.route_mode_label())}</code>\n",
        f"🩺 <b>连通性探测</b> ({ok_count}/{len(CONNECTIVITY_TARGETS)} 可达)：",
    ]
    for key, label, _ in CONNECTIVITY_TARGETS:
        item = probe[key]
        if item["ok"]:
            lines.append(f"  🟢 {label}: <code>{item['ms']} ms</code> (HTTP {item['status']})")
        else:
            lines.append(f"  🔴 {label}: 不可达 ({html.escape(item['error'] or 'timeout')})")
    if ok_count == 0:
        lines.append("\n⚠️ 提示：代理当前所有目标均不可达，自动回退模式下将自动回退到本机直连。")
    return "\n".join(lines)


# --- 公共音频发送逻辑 ---
async def send_audio_result(
    chat_id: int,
    status_msg,
    track: TrackItem,
    result: dict[str, Any],
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    filepath = result["filepath"]
    file_size_mb = os.path.getsize(filepath) / (1024 * 1024)
    filename_clean = os.path.basename(filepath)

    if file_size_mb > TG_MAX_UPLOAD_MB:
        await status_msg.edit_text(
            f"⚠️ 音频文件过大 ({file_size_mb:.2f} MB)，超过 Telegram Bot API 50 MB 上传限制。\n"
            "如需保留该曲目，请由授权用户使用 /download 存入服务器。"
        )
        return

    route_label = ROUTE_LABELS.get(result.get("route", "direct"), result.get("route", "direct"))
    source_label = SOURCE_LABELS.get(result.get("source", track.source), track.source_label)
    cache_tag = "（命中缓存）" if result.get("from_cache") else ""

    await status_msg.edit_text(
        f"✅ 获取完成{cache_tag} ({file_size_mb:.2f} MB | {source_label} · {route_label})，正在发送..."
    )

    audio_title = result.get("title") or clean_audio_title(filename_clean, track.safe_cache_key)
    caption = (
        f"🎵 来源: {source_label} ({route_label})\n"
        f"📊 文件大小: {file_size_mb:.2f} MB\n"
        "⏱ 缓存留存时间: 24小时"
    )
    send_kwargs: dict[str, Any] = {
        "chat_id": chat_id,
        "title": audio_title,
        "caption": caption,
        "read_timeout": 120,
        "write_timeout": 120,
        "connect_timeout": 30,
    }
    if result.get("performer"):
        send_kwargs["performer"] = result["performer"]
    if result.get("duration"):
        send_kwargs["duration"] = result["duration"]

    with open(filepath, "rb") as audio_file:
        await context.bot.send_audio(audio=audio_file, **send_kwargs)

    STATS["tg_sends"] += 1
    try:
        await status_msg.delete()
    except Exception:
        pass


# --- 核心命令回调 ---
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_message:
        return
    source_chain = " → ".join(SOURCE_LABELS[s] for s in runtime_config.source_order)
    bot_username = getattr(context.bot, "username", None) or "Bot"
    menu_text = (
        "🎵 <b>欢迎使用多源点歌宝</b> 🎵\n\n"
        "<b>快捷点歌方式：</b>\n"
        "💬 <b>私聊</b>：直接发送歌曲名即可触发（无需输命令）\n"
        f"👥 <b>群聊</b>：直接 <code>@{html.escape(bot_username)} 歌曲名</code> 即可触发\n"
        f"（当前触发行为：<code>{html.escape(runtime_config.text_trigger_mode_label())}</code>）\n\n"
        "<b>常用命令：</b>\n"
        "▶️ <code>/music 歌曲名</code> - <b>⚡️一键点歌</b>\n"
        "🔍 <code>/search 歌曲名</code> - 搜索列表点歌（支持切换平台）\n"
        "💾 <code>/download 歌曲名</code> - 持久化存入服务器（需授权）\n"
        "⚙️ <code>/admin</code> - 管理面板（代理配置、连通检测、路由与授权）\n\n"
        f"🎯 <b>默认源优先级</b>：<code>{html.escape(source_chain)}</code>\n"
        "💡 <b>指定平台示例</b>：<code>bili:稻香</code>、<code>sc:faded</code>、<code>yt:稻香</code>"
    )
    await update.effective_message.reply_text(menu_text, parse_mode=ParseMode.HTML)


async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_message or not update.effective_user:
        return
    if not is_admin(update):
        await update.effective_message.reply_text("❌ 您不是主管理员，无权查看管理面板。")
        return

    args = context.args or []
    if args:
        sub = args[0].lower()

        if sub in {"add", "del"} and len(args) >= 2:
            try:
                target_id = int(args[1])
            except ValueError:
                await update.effective_message.reply_text("⚠️ 请输入正确的整数型 用户/群组 ID。")
                return
            if sub == "add":
                if target_id not in ALLOWED_USERS:
                    ALLOWED_USERS.add(target_id)
                    save_allowed_users(ALLOWED_USERS)
                    await update.effective_message.reply_text(
                        f"✅ 已成功授权 ID: <code>{target_id}</code>",
                        parse_mode=ParseMode.HTML,
                    )
                else:
                    await update.effective_message.reply_text("💡 该 ID 已经在授权列表中。")
                return
            if sub == "del":
                if target_id == ADMIN_USER_ID:
                    await update.effective_message.reply_text("❌ 无法删除主管理员账号。")
                elif target_id in ALLOWED_USERS:
                    ALLOWED_USERS.remove(target_id)
                    save_allowed_users(ALLOWED_USERS)
                    await update.effective_message.reply_text(
                        f"🗑 已解除授权 ID: <code>{target_id}</code>",
                        parse_mode=ParseMode.HTML,
                    )
                else:
                    await update.effective_message.reply_text("💡 授权列表中未找到该 ID。")
                return

        if sub == "proxy" and len(args) >= 2:
            p_action = args[1].lower()
            if p_action == "set" and len(args) >= 3:
                proxy_raw = args[2]
                # 尝试删除含敏感代理凭据的原命令消息
                try:
                    await update.effective_message.delete()
                except Exception:
                    pass
                msg = await context.bot.send_message(
                    chat_id=update.effective_chat.id,
                    text="🩺 正在校验并探测新代理连通性，请稍候...",
                )
                try:
                    report_html = await apply_new_proxy_and_report(proxy_raw)
                    await msg.edit_text(
                        report_html,
                        parse_mode=ParseMode.HTML,
                        reply_markup=InlineKeyboardMarkup(
                            [[InlineKeyboardButton("⬅️ 返回管理面板", callback_data="admin|panel")]]
                        ),
                    )
                except Exception as exc:
                    await msg.edit_text(f"❌ 代理设置失败：{sanitize_error(exc)}")
                return
            if p_action == "clear":
                runtime_config.set_proxy(None)
                route_health.reset()
                await update.effective_message.reply_text("✅ 已清除代理配置，后续将使用本机直连。")
                return
            if p_action == "check":
                msg = await update.effective_message.reply_text("🩺 正在并发检测直连与代理连通性...")
                report = await run_connectivity_check()
                await msg.edit_text(format_connectivity_report(report), parse_mode=ParseMode.HTML)
                return

        if sub == "mode" and len(args) >= 2:
            target_mode = args[1].lower()
            if target_mode in ROUTE_MODES:
                runtime_config.set_route_mode(target_mode)
                route_health.reset()
                await update.effective_message.reply_text(
                    f"✅ 路由策略已切换为：<code>{html.escape(runtime_config.route_mode_label())}</code>",
                    parse_mode=ParseMode.HTML,
                )
                return
            await update.effective_message.reply_text(
                f"⚠️ 无效模式，可选：{', '.join(ROUTE_MODES.keys())}"
            )
            return

    text, markup = build_admin_panel()
    await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)


def _remove_utf16_spans(text: str, spans: list[tuple[int, int]]) -> str:
    """按 Telegram UTF-16 code unit 偏移安全移除指定片段（兼容 emoji 等非 BMP 字符）。"""
    if not spans:
        return text
    raw = text.encode("utf-16-le")
    for offset, length in sorted(spans, key=lambda x: x[0], reverse=True):
        start_b = max(0, offset * 2)
        end_b = min(len(raw), (offset + length) * 2)
        raw = raw[:start_b] + raw[end_b:]
    return raw.decode("utf-16-le", errors="ignore")


def _extract_text_trigger_query(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> tuple[bool, str]:
    """
    判断纯文本消息是否应触发点歌：
    - 私聊：任意非命令文本直接触发（若顺手带了 @bot 也会自动剥离）
    - 群聊/超级群：仅当消息显式 @ 了当前 Bot 时触发
    返回: (是否触发, 清理后的歌曲查询词)
    """
    message = update.effective_message
    chat = update.effective_chat
    if not message or not chat or not message.text:
        return False, ""

    text = message.text
    bot_username = (getattr(context.bot, "username", None) or "").strip()
    bot_id = getattr(context.bot, "id", None)
    mention_spans: list[tuple[int, int]] = []
    mentioned_bot = False

    for entity in message.entities or ():
        if entity.type == MessageEntityType.MENTION and bot_username:
            ent_text = message.parse_entity(entity)
            if ent_text.lower() == f"@{bot_username.lower()}":
                mentioned_bot = True
                mention_spans.append((entity.offset, entity.length))
        elif entity.type == MessageEntityType.TEXT_MENTION and entity.user and bot_id is not None:
            if entity.user.id == bot_id:
                mentioned_bot = True
                mention_spans.append((entity.offset, entity.length))

    # 兜底：若测试或客户端未附带 entities，则按 @bot_username 匹配
    if not mentioned_bot and bot_username:
        if re.search(rf"(?i)(?<!\S)@{re.escape(bot_username)}(?!\w)", text):
            mentioned_bot = True

    if chat.type == ChatType.PRIVATE:
        cleaned = _remove_utf16_spans(text, mention_spans)
        if bot_username:
            cleaned = re.sub(rf"(?i)(?<!\S)@{re.escape(bot_username)}(?!\w)", "", cleaned)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        return True, cleaned

    if chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
        if not mentioned_bot:
            return False, ""
        cleaned = _remove_utf16_spans(text, mention_spans)
        if bot_username:
            cleaned = re.sub(rf"(?i)(?<!\S)@{re.escape(bot_username)}(?!\w)", "", cleaned)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        return True, cleaned

    return False, ""


async def _consume_admin_proxy_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """处理管理员点击“设置代理”后的交互式文本输入；若消费了消息返回 True。"""
    if not update.effective_user or not update.effective_message or not update.effective_chat:
        return False
    uid = update.effective_user.id
    state = _ADMIN_INPUT_STATE.get(uid)
    if not state or not is_admin(update):
        return False

    # 仅处理等待代理输入且未超时的状态（5 分钟）
    if time.time() - state["ts"] > 300:
        _ADMIN_INPUT_STATE.pop(uid, None)
        return False

    if state.get("action") != "await_proxy":
        return False

    raw_text = (update.effective_message.text or "").strip()
    _ADMIN_INPUT_STATE.pop(uid, None)

    # 立刻删除管理员发的原消息，避免代理账密残留在聊天记录中
    try:
        await update.effective_message.delete()
    except Exception:
        pass

    if raw_text.lower() in {"cancel", "取消"}:
        await context.bot.send_message(chat_id=update.effective_chat.id, text="已取消代理设置。")
        return True

    status_msg = await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text="🩺 收到代理地址（已自动清理原消息），正在检测连通性...",
    )
    try:
        report_html = await apply_new_proxy_and_report(raw_text)
        await status_msg.edit_text(
            report_html,
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("⬅️ 返回管理面板", callback_data="admin|panel")]]
            ),
        )
    except Exception as exc:
        await status_msg.edit_text(
            f"❌ 代理配置失败：{sanitize_error(exc)}\n\n"
            "请检查格式后重试（如 <code>socks5://127.0.0.1:31000</code> 或 <code>socks5://user:pass@host:port</code>）。",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("✏️ 重新输入", callback_data="admin|proxy_prompt")],
                    [InlineKeyboardButton("⬅️ 返回管理面板", callback_data="admin|panel")],
                ]
            ),
        )
    return True


async def handle_text_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """统一处理非命令纯文本：优先管理员代理输入，其次私聊直发或群聊 @Bot 点歌。"""
    if await _consume_admin_proxy_input(update, context):
        return

    triggered, raw_query = _extract_text_trigger_query(update, context)
    if not triggered or not update.effective_message or not update.effective_chat:
        return

    if REQUIRE_AUTH_FOR_ALL and not is_authorized(update):
        await update.effective_message.reply_text(
            "🔒 抱歉，您没有权限使用此功能。如需授权，请联系管理员。"
        )
        return

    bot_username = getattr(context.bot, "username", None) or "Bot"
    if not raw_query:
        if update.effective_chat.type == ChatType.PRIVATE:
            await update.effective_message.reply_text(
                "🎵 请直接发送歌曲名，例如：<code>稻香</code> 或 <code>bili:稻香</code>",
                parse_mode=ParseMode.HTML,
            )
        else:
            await update.effective_message.reply_text(
                f"🎵 请在 @我 后面加上歌曲名，例如：<code>@{html.escape(bot_username)} 稻香</code> "
                f"或 <code>@{html.escape(bot_username)} bili:稻香</code>",
                parse_mode=ParseMode.HTML,
            )
        return

    # 避免私聊误粘贴长段文章触发搜歌
    if len(raw_query) > 120 or "\n" in (update.effective_message.text or "").strip():
        if update.effective_chat.type == ChatType.PRIVATE:
            await update.effective_message.reply_text(
                "💡 消息较长，已跳过自动点歌。如需搜索请发送简短歌名或使用 <code>/music 歌曲名</code>。",
                parse_mode=ParseMode.HTML,
            )
        return

    if runtime_config.text_trigger_mode == "music":
        await _execute_music(update, context, raw_query)
    else:
        await _execute_search(update, context, raw_query, force_save=False)


async def _execute_music(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    raw_query: str,
) -> None:
    if not update.effective_message or not update.effective_chat:
        return

    msg = await update.effective_message.reply_text(f"🔍 正在搜索歌曲: {raw_query} ...")

    try:
        tracks, used_source, used_route, notes = await asyncio.to_thread(search_music, raw_query, 1)
    except Exception as exc:
        err_msg = sanitize_error(exc)
        logger.error("一键点歌搜索失败 (%s): %s", raw_query, err_msg)
        await msg.edit_text(f"❌ 搜索失败：{err_msg}")
        return

    if not tracks:
        await msg.edit_text("❌ 所有可用平台均未找到相关音乐。")
        return

    best_track = tracks[0]
    source_label = SOURCE_LABELS.get(used_source, used_source)
    route_label = ROUTE_LABELS.get(used_route, used_route)
    fallback_hint = f"\nℹ️ {'；'.join(notes)}" if notes else ""
    await msg.edit_text(
        f"⏳ 已从 {source_label}（{route_label}）锁定音源：{best_track.title}\n正在获取音频...{fallback_hint}"
    )

    try:
        async with get_download_lock(CACHE_DIR, best_track.safe_cache_key):
            result = await asyncio.to_thread(download_track, best_track, CACHE_DIR, True)
        await send_audio_result(update.effective_chat.id, msg, best_track, result, context)
    except Exception as exc:
        err_msg = sanitize_error(exc)
        logger.error("一键点歌下载/发送失败 (%s): %s", best_track.url, err_msg)
        await msg.edit_text(f"❌ 发生错误：{err_msg}")


@check_optional_permission
async def music_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_message:
        return

    raw_query = " ".join(context.args or []).strip()
    if not raw_query:
        await update.effective_message.reply_text(
            "⚠️ 请提供歌曲名称！例如：<code>/music 稻香</code> 或 <code>/music bili:稻香</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    await _execute_music(update, context, raw_query)


def _render_search_results(
    tracks: list[TrackItem],
    used_source: str,
    used_route: str,
    clean_query: str,
    force_save: bool,
    notes: list[str],
) -> tuple[str, InlineKeyboardMarkup]:
    action_prefix = "save" if force_save else "send"
    action_label = "存入服务器" if force_save else "发送到聊天"
    source_label = SOURCE_LABELS.get(used_source, used_source)
    route_label = ROUTE_LABELS.get(used_route, used_route)

    lines = [
        f"🎵 <b>搜索结果</b> · {html.escape(source_label)}（{html.escape(route_label)}）",
        f"点击下方编号{action_label}：\n",
    ]
    if notes:
        lines.insert(1, f"<i>⚡ {'；'.join(html.escape(n) for n in notes)}</i>")

    number_buttons: list[InlineKeyboardButton] = []
    for idx, track in enumerate(tracks, start=1):
        token = track_registry.register(track)
        title = html.escape(track.title)
        artist = html.escape(track.artist)
        duration = format_duration(track.duration)
        lines.append(f"<b>{idx}.</b> {title}\n    👤 {artist}  ⏱ {duration}")
        btn_icon = "💾" if force_save else "🎵"
        number_buttons.append(
            InlineKeyboardButton(f"{btn_icon} {idx}", callback_data=f"{action_prefix}|{token}")
        )

    # 快捷切换其他备用源重新搜索
    query_token = _register_search_token(clean_query, force_save)
    alt_buttons = [
        InlineKeyboardButton(
            f"🔄 换 {SOURCE_LABELS[src]}",
            callback_data=f"resrc|{src}|{query_token}",
        )
        for src in runtime_config.source_order
        if src != used_source
    ]

    keyboard: list[list[InlineKeyboardButton]] = [number_buttons]
    if alt_buttons:
        keyboard.append(alt_buttons)
    keyboard.append([InlineKeyboardButton("❌ 取消", callback_data="cancel")])
    return "\n".join(lines), InlineKeyboardMarkup(keyboard)


async def _execute_search(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    raw_query: str,
    force_save: bool,
) -> None:
    if not update.effective_message:
        return

    _, clean_query = parse_source_query(raw_query)
    msg = await update.effective_message.reply_text(f"🔍 正在搜索列表: {raw_query} ...")

    try:
        tracks, used_source, used_route, notes = await asyncio.to_thread(search_music, raw_query, 5)
    except Exception as exc:
        err_msg = sanitize_error(exc)
        logger.error("列表搜索失败 (%s): %s", raw_query, err_msg)
        await msg.edit_text(f"❌ 搜索失败：{err_msg}")
        return

    if not tracks:
        await msg.edit_text("❌ 未找到相关音乐。")
        return

    text, markup = _render_search_results(
        tracks, used_source, used_route, clean_query, force_save, notes
    )
    await msg.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)


async def process_search_and_respond(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    force_save: bool,
) -> None:
    if not update.effective_message:
        return

    raw_query = " ".join(context.args or []).strip()
    if not raw_query:
        cmd_type = "/download" if force_save else "/search"
        await update.effective_message.reply_text(
            f"⚠️ 请提供歌曲名称！例如：<code>{cmd_type} 稻香</code> 或 <code>{cmd_type} bili:稻香</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    await _execute_search(update, context, raw_query, force_save=force_save)


@check_optional_permission
async def search_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await process_search_and_respond(update, context, force_save=False)


@check_permission
async def download_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await process_search_and_respond(update, context, force_save=True)


# --- 按钮回调交互 ---
async def _handle_admin_callback(update: Update, parts: list[str]) -> None:
    query = update.callback_query
    if not query:
        return
    if not is_admin(update):
        await query.edit_message_text("❌ 仅主管理员可操作管理面板。")
        return

    sub = parts[1] if len(parts) > 1 else "panel"
    uid = update.effective_user.id

    if sub == "panel":
        _ADMIN_INPUT_STATE.pop(uid, None)
        text, markup = build_admin_panel()
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        return

    if sub == "check":
        await query.edit_message_text("🩺 正在并发检测本机直连与当前代理的连通性，请稍候...")
        report = await run_connectivity_check()
        await query.edit_message_text(
            format_connectivity_report(report),
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("🔄 重新检测", callback_data="admin|check"),
                        InlineKeyboardButton("⬅️ 返回面板", callback_data="admin|panel"),
                    ]
                ]
            ),
        )
        return

    if sub == "route_menu":
        text, markup = build_route_mode_menu()
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        return

    if sub == "set_mode" and len(parts) >= 3:
        mode = parts[2]
        if mode == "proxy_only" and not runtime_config.proxy_url:
            await query.edit_message_text(
                "⚠️ 尚未配置代理，无法切换到「仅代理」模式。请先设置代理。",
                reply_markup=InlineKeyboardMarkup(
                    [
                        [InlineKeyboardButton("✏️ 设置代理", callback_data="admin|proxy_prompt")],
                        [InlineKeyboardButton("⬅️ 返回路由策略", callback_data="admin|route_menu")],
                    ]
                ),
            )
            return
        runtime_config.set_route_mode(mode)
        route_health.reset()
        text, markup = build_route_mode_menu()
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        return

    if sub == "source_menu":
        text, markup = build_source_order_menu()
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        return

    if sub == "set_src" and len(parts) >= 3:
        try:
            preset_idx = int(parts[2])
            _, order = SOURCE_PRESETS[preset_idx]
            runtime_config.set_source_order(order)
        except Exception:
            await query.edit_message_text("⚠️ 无效的源顺序预设。")
            return
        text, markup = build_source_order_menu()
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        return

    if sub == "trigger_toggle":
        next_mode = "music" if runtime_config.text_trigger_mode == "search" else "search"
        runtime_config.set_text_trigger_mode(next_mode)
        text, markup = build_admin_panel()
        await query.edit_message_text(
            f"✅ 私聊/@直接触发模式已切换为：<code>{html.escape(runtime_config.text_trigger_mode_label())}</code>\n\n"
            + text,
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
        )
        return

    if sub == "proxy_prompt":
        _ADMIN_INPUT_STATE[uid] = {"action": "await_proxy", "ts": time.time()}
        await query.edit_message_text(
            "✏️ <b>交互式代理设置</b>\n\n"
            f"当前代理：<code>{html.escape(runtime_config.masked_proxy())}</code>\n\n"
            "请直接发送新的代理地址（5 分钟内有效）：\n"
            "• 本地 SOCKS5 示例：<code>socks5://127.0.0.1:31000</code>\n"
            "• 带认证代理示例：<code>socks5://user:pass@host:port</code>\n"
            "• HTTP 代理示例：<code>http://127.0.0.1:7890</code>\n\n"
            "🔒 收到后将<b>自动删除您发送的原消息</b>并立即测试连通性。",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("❌ 取消输入", callback_data="admin|panel")]]
            ),
        )
        return

    if sub == "proxy_clear":
        runtime_config.set_proxy(None)
        if runtime_config.route_mode == "proxy_only":
            runtime_config.set_route_mode("direct_only")
        route_health.reset()
        text, markup = build_admin_panel()
        await query.edit_message_text(
            "✅ 已清除代理配置。\n\n" + text,
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
        )
        return


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query:
        return
    await query.answer()

    data = query.data or ""
    if data == "noop":
        return
    if data == "cancel":
        await query.edit_message_text("已取消操作。")
        return

    parts = data.split("|")
    action = parts[0]

    if action == "admin":
        await _handle_admin_callback(update, parts)
        return

    if action == "resrc" and len(parts) == 3:
        target_src, q_token = parts[1], parts[2]
        entry = _get_search_token(q_token)
        if not entry or target_src not in SOURCE_LABELS:
            await query.edit_message_text("⚠️ 该搜索列表已过期，请重新搜索。")
            return
        clean_query, force_save = entry
        if (force_save or REQUIRE_AUTH_FOR_ALL) and not is_authorized(update):
            await query.edit_message_text("🔒 错误：您当前没有执行此操作的权限。")
            return

        await query.edit_message_text(f"🔍 正在切换到 {SOURCE_LABELS[target_src]} 搜索: {clean_query} ...")
        try:
            tracks, used_source, used_route, notes = await asyncio.to_thread(
                search_music,
                f"{target_src}:{clean_query}",
                5,
            )
        except Exception as exc:
            await query.edit_message_text(f"❌ {SOURCE_LABELS[target_src]} 搜索失败：{sanitize_error(exc)}")
            return

        if not tracks:
            await query.edit_message_text(f"❌ {SOURCE_LABELS[target_src]} 未找到相关音乐。")
            return

        text, markup = _render_search_results(
            tracks, used_source, used_route, clean_query, force_save, notes
        )
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        return

    if action not in {"send", "save"} or len(parts) != 2:
        await query.edit_message_text("⚠️ 无效的操作指令。")
        return

    token = parts[1]
    track = track_registry.get(token)
    if not track:
        await query.edit_message_text("⚠️ 该搜索结果已过期，请重新使用 /search 或 /download 搜索。")
        return

    is_persistent = action == "save"
    if (is_persistent or REQUIRE_AUTH_FOR_ALL) and not is_authorized(update):
        await query.edit_message_text("🔒 错误：您当前没有执行此操作的权限。")
        return

    target_dir = PERSISTENT_DIR if is_persistent else CACHE_DIR
    status_text = (
        f"⏳ 正在从 {track.source_label} 下载原声音频并保存至服务器，请稍候..."
        if is_persistent
        else f"⏳ 正在从 {track.source_label} 获取原声音频，请稍候..."
    )
    await query.edit_message_text(status_text)

    try:
        async with get_download_lock(target_dir, track.safe_cache_key):
            result = await asyncio.to_thread(
                download_track,
                track,
                target_dir,
                not is_persistent,
            )

        if is_persistent:
            filepath = result["filepath"]
            file_size_mb = os.path.getsize(filepath) / (1024 * 1024)
            filename_clean = os.path.basename(filepath)
            route_label = ROUTE_LABELS.get(result.get("route", "direct"), "直连")
            STATS["server_saves"] += 1
            await query.edit_message_text(
                "💾 <b>已成功持久化至服务器</b>\n\n"
                f"🎵 <b>来源</b>：{html.escape(track.source_label)}（{html.escape(route_label)}）\n"
                f"📦 <b>文件名</b>：{html.escape(filename_clean)}\n"
                f"📐 <b>文件大小</b>：<code>{file_size_mb:.2f} MB</code>\n"
                f"📂 <b>存储路径</b>：<code>{html.escape(filepath)}</code>",
                parse_mode=ParseMode.HTML,
            )
        else:
            if not update.effective_chat:
                await query.edit_message_text("❌ 无法识别当前聊天会话。")
                return
            await send_audio_result(
                update.effective_chat.id,
                query.message,
                track,
                result,
                context,
            )
    except Exception as exc:
        err_msg = sanitize_error(exc)
        logger.error("回调处理失败 (%s|%s): %s", action, track.url, err_msg)
        await query.edit_message_text(f"❌ 发生错误：{err_msg}")


# --- 启动与生命周期 ---
async def on_post_init(application: Application) -> None:
    global _FALLBACK_CLEANUP_TASK
    if application.job_queue is not None:
        application.job_queue.run_repeating(cleanup_cache_job, interval=3600, first=10)
        logger.info("已通过 JobQueue 注册定时缓存清理任务。")
    else:
        _FALLBACK_CLEANUP_TASK = asyncio.create_task(_fallback_cleanup_loop())
        logger.info("未检测到 JobQueue，已启用内置 asyncio 定时缓存清理任务。")

    try:
        await application.bot.set_my_commands(
            [
                BotCommand("music", "一键点歌（直接下载发送最匹配曲目）"),
                BotCommand("search", "搜索曲目列表（支持选歌与切换平台）"),
                BotCommand("download", "持久化下载到服务器（需授权）"),
                BotCommand("admin", "管理员面板（代理、连通性、路由与触发模式）"),
                BotCommand("start", "查看使用说明"),
            ]
        )
    except Exception as exc:
        logger.warning("注册命令菜单失败（不影响运行）: %s", sanitize_error(exc))


async def on_post_shutdown(application: Application) -> None:
    global _FALLBACK_CLEANUP_TASK
    if _FALLBACK_CLEANUP_TASK is not None:
        _FALLBACK_CLEANUP_TASK.cancel()
        try:
            await _FALLBACK_CLEANUP_TASK
        except asyncio.CancelledError:
            pass
        _FALLBACK_CLEANUP_TASK = None


def main() -> None:
    validate_startup_config()

    builder = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(on_post_init)
        .post_shutdown(on_post_shutdown)
    )
    if TG_API_PROXY:
        builder = builder.proxy(TG_API_PROXY).get_updates_proxy(TG_API_PROXY)

    application = builder.build()

    # 命令注册
    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("admin", admin_command))
    application.add_handler(CommandHandler("music", music_command))
    application.add_handler(CommandHandler("search", search_command))
    application.add_handler(CommandHandler("download", download_command))

    # 按钮回调注册
    application.add_handler(CallbackQueryHandler(handle_callback))

    # 纯文本监听：优先消费管理员代理输入，其次支持私聊直发歌名与群聊 @Bot 歌名
    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_message)
    )

    logger.info(
        "多源点歌宝已启动 | 路由策略=%s | 代理=%s | 源优先级=%s | 文本触发=%s",
        runtime_config.route_mode,
        runtime_config.masked_proxy(),
        ",".join(runtime_config.source_order),
        runtime_config.text_trigger_mode,
    )
    application.run_polling()


if __name__ == "__main__":
    main()
