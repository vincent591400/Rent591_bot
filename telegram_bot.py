"""
Telegram 591 租屋通知機器人
主程式：python-telegram-bot（long polling）+ JobQueue 定期推播 + SQLite 狀態管理
"""

import os
import json
import hashlib
import asyncio
import sqlite3
import logging
import threading
from datetime import datetime, timedelta, timezone

from telegram import Update, LinkPreviewOptions
from telegram.error import Forbidden, BadRequest, RetryAfter, TelegramError
from telegram.ext import (
    Application, CommandHandler, MessageHandler, ContextTypes, filters,
)

import scraper_591

# ── 環境變數（密鑰不可有預設值） ──────────────────────────
TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
CHECK_INTERVAL_MINUTES = int(os.getenv("CHECK_INTERVAL_MINUTES", "5"))
DB_PATH = os.getenv("BOT_DB_PATH", "/data/bot_state.db")

# ── 初始化 ────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
# httpx 每次 polling 都會記一行 INFO，太吵
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

db_lock = threading.Lock()

NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
BATCH_SIZE = 5  # 每則訊息最多幾筆物件（Telegram 單則上限 4096 字）


# ── SQLite 資料庫 ─────────────────────────────────────

def _connect() -> sqlite3.Connection:
    return sqlite3.connect(DB_PATH)


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def init_db():
    """建立資料表（若不存在）。"""
    with db_lock:
        conn = _connect()
        try:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS seen_listings (
                    post_id TEXT PRIMARY KEY,
                    seen_at TEXT NOT NULL
                )
            """)
            # LINE 版的 subscribers 表存的是 LINE user_id，與 Telegram chat_id 不相容，另開新表
            conn.execute("""
                CREATE TABLE IF NOT EXISTS tg_subscribers (
                    chat_id    INTEGER PRIMARY KEY,
                    created_at TEXT NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS meta (
                    key   TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
            """)
            conn.commit()
        finally:
            conn.close()


def get_meta(key: str) -> str | None:
    with db_lock:
        conn = _connect()
        try:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
            return row[0] if row else None
        finally:
            conn.close()


def set_meta(key: str, value: str):
    with db_lock:
        conn = _connect()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value)
            )
            conn.commit()
        finally:
            conn.close()


def get_seen_ids() -> set:
    """回傳所有已見過的 post_id 集合。"""
    with db_lock:
        conn = _connect()
        try:
            rows = conn.execute("SELECT post_id FROM seen_listings").fetchall()
            return {r[0] for r in rows}
        finally:
            conn.close()


def mark_seen(post_ids: list):
    """將新的 post_id 批次插入 seen_listings。"""
    now = _utcnow()
    with db_lock:
        conn = _connect()
        try:
            conn.executemany(
                "INSERT OR IGNORE INTO seen_listings (post_id, seen_at) VALUES (?, ?)",
                [(pid, now) for pid in post_ids],
            )
            conn.commit()
        finally:
            conn.close()


def cleanup_old_seen(days: int = 30):
    """清除超過指定天數的 seen_listings 紀錄。"""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    with db_lock:
        conn = _connect()
        try:
            conn.execute("DELETE FROM seen_listings WHERE seen_at < ?", (cutoff,))
            conn.commit()
        finally:
            conn.close()


def add_subscriber(chat_id: int) -> bool:
    """新增訂閱者，若已存在回傳 False。"""
    with db_lock:
        conn = _connect()
        try:
            cursor = conn.execute(
                "INSERT OR IGNORE INTO tg_subscribers (chat_id, created_at) VALUES (?, ?)",
                (chat_id, _utcnow()),
            )
            conn.commit()
            return cursor.rowcount > 0
        finally:
            conn.close()


def remove_subscriber(chat_id: int) -> bool:
    """移除訂閱者，若不存在回傳 False。"""
    with db_lock:
        conn = _connect()
        try:
            cursor = conn.execute("DELETE FROM tg_subscribers WHERE chat_id = ?", (chat_id,))
            conn.commit()
            return cursor.rowcount > 0
        finally:
            conn.close()


def get_all_subscribers() -> list:
    """回傳所有訂閱者的 chat_id list。"""
    with db_lock:
        conn = _connect()
        try:
            rows = conn.execute("SELECT chat_id FROM tg_subscribers").fetchall()
            return [r[0] for r in rows]
        finally:
            conn.close()


# ── 格式化 ────────────────────────────────────────────

def format_listing(listing: dict, idx: int, total: int) -> str:
    """將單一物件格式化為訊息文字（純文字，不需跳脫特殊字元）。"""
    section = listing.get("section_name", "")
    kind = listing.get("kind_name", "")
    shape = listing.get("shape_name", "")
    title = listing.get("title", "")
    price = listing.get("price", "")
    layout = listing.get("layout", "")
    area = listing.get("area", "")
    floor_info = listing.get("floor_info", "")
    address = listing.get("address", "")
    url = listing.get("detail_url", "")

    detail_parts = []
    if layout:
        detail_parts.append(layout)
    if area:
        detail_parts.append(f"{area}坪")
    if floor_info:
        detail_parts.append(floor_info)
    detail_line = " ｜ ".join(detail_parts)

    region = listing.get("region_name", "")
    lines = [
        f"🏠 [{idx}/{total}] {region}{section} ─ {kind}／{shape}",
        f"標題：{title}",
        f"租金：NT${price}/月",
    ]
    if detail_line:
        lines.append(f"格局：{detail_line}")
    if address:
        lines.append(f"地址：{address}")
    lines.append(f"👉 {url}")
    return "\n".join(lines)


def build_messages(listings: list, header: str) -> list:
    """將多筆物件切成每則最多 BATCH_SIZE 筆的訊息。"""
    total = len(listings)
    messages = []
    for i in range(0, total, BATCH_SIZE):
        batch = listings[i:i + BATCH_SIZE]
        body = "\n───────────────\n".join(
            format_listing(l, i + j + 1, total) for j, l in enumerate(batch)
        )
        messages.append(f"{header}\n\n{body}")
    return messages


# ── 推播 ──────────────────────────────────────────────

async def send_text(bot, chat_id: int, text: str) -> bool:
    """
    傳送訊息給單一 chat。
    使用者封鎖 bot（Forbidden）或 chat 不存在時，自動移除訂閱並回傳 False。
    """
    for _ in range(2):
        try:
            await bot.send_message(chat_id=chat_id, text=text, link_preview_options=NO_PREVIEW)
            return True
        except RetryAfter as e:
            logger.warning("Telegram 限流，等待 %s 秒", e.retry_after)
            await asyncio.sleep(float(e.retry_after) + 1)
        except Forbidden as e:
            logger.info("使用者 %s 已封鎖 bot（%s），移除訂閱", chat_id, e)
            remove_subscriber(chat_id)
            return False
        except BadRequest as e:
            if "chat not found" in str(e).lower():
                logger.info("chat %s 不存在，移除訂閱", chat_id)
                remove_subscriber(chat_id)
            else:
                logger.error("傳送訊息給 %s 失敗: %s", chat_id, e)
            return False
        except TelegramError as e:
            logger.error("傳送訊息給 %s 失敗: %s", chat_id, e)
            return False
    return False


async def broadcast(bot, messages: list):
    """將訊息依序推播給所有訂閱者。"""
    for chat_id in get_all_subscribers():
        for text in messages:
            if not await send_text(bot, chat_id, text):
                break
            await asyncio.sleep(0.05)  # Telegram 全域上限約 30 則/秒


# ── 排程核心 ──────────────────────────────────────────

def _fetch_listings() -> list:
    session = scraper_591._init_session()
    return scraper_591.fetch_listings(session)


async def check_and_notify(context: ContextTypes.DEFAULT_TYPE):
    """排程器定期執行：查詢 591 新物件 → 推播給所有訂閱者。"""
    logger.info("開始檢查 591 新物件...")
    try:
        # requests 是同步呼叫，放到執行緒避免卡住 event loop
        all_listings = await asyncio.to_thread(_fetch_listings)
    except Exception as e:
        logger.error("查詢 591 失敗: %s", e)
        return

    if not all_listings:
        logger.info("591 未回傳任何物件")
        return

    # 第一次執行，或搜尋條件有變動時：只記錄目前物件，不推播，避免把架上舊物件一次洗版
    config_hash = hashlib.sha256(
        json.dumps(scraper_591.SEARCH_CONFIGS, sort_keys=True).encode()
    ).hexdigest()
    if get_meta("config_hash") != config_hash:
        mark_seen([l["post_id"] for l in all_listings])
        set_meta("config_hash", config_hash)
        logger.info("首次執行或搜尋條件已變更，已記錄 %d 筆現有物件（不推播）", len(all_listings))
        return

    seen_ids = get_seen_ids()
    new_listings = [l for l in all_listings if l["post_id"] not in seen_ids]
    if not new_listings:
        logger.info("無新物件")
        cleanup_old_seen(days=30)
        return

    messages = build_messages(new_listings, f"【新上架租屋】共 {len(new_listings)} 筆")
    await broadcast(context.bot, messages)

    mark_seen([l["post_id"] for l in new_listings])
    cleanup_old_seen(days=30)
    logger.info("已推播 %d 筆新物件給 %d 位訂閱者",
                len(new_listings), len(get_all_subscribers()))


# ── 指令 Handlers ─────────────────────────────────────

WELCOME_MSG = (
    "歡迎使用 591 租屋通知機器人！🏠\n\n"
    "已自動為您訂閱租屋通知。\n\n"
    "篩選條件：\n"
    "【新北市】\n"
    "📍 板橋、土城、中和、永和、新店、新莊、三重、鶯歌、三峽、樹林\n"
    "🏢 獨立套房＋電梯｜租金 22,000 以下\n"
    "🏢 整層住家＋公寓/電梯｜租金 36,000 以下\n\n"
    "【台北市（全區）】\n"
    "🏢 獨立套房＋電梯｜租金 24,000 以下\n"
    "🏢 整層住家＋公寓/電梯｜租金 39,000 以下\n\n"
    "🚫 排除頂樓加蓋、仲介\n\n"
    "指令：\n"
    "/list — 立即查詢台北市/新北市各最新 10 筆\n"
    "/subscribe — 訂閱通知\n"
    "/unsubscribe — 取消訂閱"
)

HELP_MSG = (
    "591 租屋通知機器人 指令：\n\n"
    "/list — 立即查詢台北市/新北市各最新 10 筆\n"
    "/subscribe — 訂閱通知\n"
    "/unsubscribe — 取消訂閱\n\n"
    f"機器人每 {CHECK_INTERVAL_MINUTES} 分鐘檢查一次新物件並推播給訂閱者。"
)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """使用者第一次開啟 bot（/start）時自動訂閱。"""
    chat_id = update.effective_chat.id
    if add_subscriber(chat_id):
        logger.info("新訂閱者: %s", chat_id)
    await update.message.reply_text(WELCOME_MSG)


async def cmd_subscribe(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if add_subscriber(update.effective_chat.id):
        await update.message.reply_text("✅ 已訂閱租屋通知！有新物件時會主動通知您。")
    else:
        await update.message.reply_text("您已經訂閱囉！")


async def cmd_unsubscribe(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if remove_subscriber(update.effective_chat.id):
        await update.message.reply_text("❌ 已取消訂閱。隨時可用 /subscribe 重新訂閱。")
    else:
        await update.message.reply_text("您目前沒有訂閱。")


async def cmd_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """立即查詢台北市／新北市各最新 10 筆。"""
    chat_id = update.effective_chat.id
    await update.message.reply_text("🔍 查詢中，請稍候...")
    try:
        all_listings = await asyncio.to_thread(_fetch_listings)
    except Exception as e:
        logger.error("/list 查詢失敗: %s", e)
        await update.message.reply_text("查詢失敗，請稍後再試。")
        return

    for region in ("台北市", "新北市"):
        region_listings = [l for l in all_listings if l.get("region_name") == region][:10]
        if not region_listings:
            await send_text(context.bot, chat_id, f"【{region}】目前無符合條件的物件。")
            continue
        header = f"【{region} 最新 {len(region_listings)} 筆】"
        for text in build_messages(region_listings, header):
            await send_text(context.bot, chat_id, text)


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(HELP_MSG)


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    logger.error("處理更新時發生錯誤", exc_info=context.error)


# ── 主程式入口 ────────────────────────────────────────

async def post_init(application: Application):
    """設定 Telegram 指令選單（輸入 / 時出現的提示）。"""
    await application.bot.set_my_commands([
        ("list", "查詢台北市/新北市各最新 10 筆"),
        ("subscribe", "訂閱新物件通知"),
        ("unsubscribe", "取消訂閱"),
        ("help", "顯示說明"),
    ])


def main():
    db_dir = os.path.dirname(DB_PATH)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)
    init_db()

    application = (
        Application.builder()
        .token(TELEGRAM_BOT_TOKEN)
        .post_init(post_init)
        .build()
    )

    application.add_handler(CommandHandler("start", cmd_start))
    application.add_handler(CommandHandler("subscribe", cmd_subscribe))
    application.add_handler(CommandHandler("unsubscribe", cmd_unsubscribe))
    application.add_handler(CommandHandler("list", cmd_list))
    application.add_handler(CommandHandler("help", cmd_help))
    # 其他私訊文字 → 顯示說明（群組中不回應一般訊息，避免干擾）
    application.add_handler(MessageHandler(
        filters.TEXT & filters.ChatType.PRIVATE & ~filters.COMMAND, cmd_help
    ))
    application.add_error_handler(on_error)

    application.job_queue.run_repeating(
        check_and_notify,
        interval=CHECK_INTERVAL_MINUTES * 60,
        first=5,  # 啟動 5 秒後先跑一次
        job_kwargs={"max_instances": 1, "coalesce": True},
    )
    logger.info("排程器已啟動，每 %d 分鐘檢查一次", CHECK_INTERVAL_MINUTES)

    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
