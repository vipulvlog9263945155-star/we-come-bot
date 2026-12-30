import asyncio
import json
import logging
import os
import sqlite3
import threading
from typing import Any, Dict, List, Optional

from flask import Flask
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import Forbidden, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    ChatJoinRequestHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
OWNER_ID = int(os.getenv("OWNER_ID", "0") or "0")
PORT = int(os.getenv("PORT", "10000") or "10000")

DB_PATH = "bot_data.db"
STATE_FILE = "bot_state.json"

# Optional Firebase Admin SDK support
FIREBASE_READY = False
FIREBASE_BUCKET_REF = None
try:
    creds_raw = os.getenv("FIREBASE_CREDS_JSON", "").strip()
    db_url = os.getenv("FIREBASE_DB_URL", "").strip()
    if creds_raw and db_url:
        import firebase_admin
        from firebase_admin import credentials, db as fb_db

        creds_dict = json.loads(creds_raw)
        if not firebase_admin._apps:
            cred = credentials.Certificate(creds_dict)
            firebase_admin.initialize_app(cred, {"databaseURL": db_url})
        FIREBASE_BUCKET_REF = fb_db.reference("joinwelcomebot")
        FIREBASE_READY = True
        logger.info("Firebase Realtime Database initialized.")
except Exception as exc:
    logger.warning("Firebase init skipped/failed, using local DB/JSON: %s", exc)


# ----------------- Persistence Layer -----------------
def init_sqlite() -> None:
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            first_name TEXT,
            left_channel INTEGER DEFAULT 0
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS admins (
            user_id INTEGER PRIMARY KEY
        )
        """
    )
    if OWNER_ID:
        cur.execute("INSERT OR IGNORE INTO admins (user_id) VALUES (?)", (OWNER_ID,))
    conn.commit()
    conn.close()


def default_state() -> Dict[str, Any]:
    return {
        "welcome": {
            "type": "text",  # text | photo | video
            "text": "Welcome {user_name}! 👋",
            "file_id": None,
            "entities": None,
            "buttons": [],  # [{"text": "VIP", "url": "https://..."}]
        },
        "draft_buttons": [],
    }


def load_state() -> Dict[str, Any]:
    state = default_state()
    if FIREBASE_READY and FIREBASE_BUCKET_REF is not None:
        try:
            remote = FIREBASE_BUCKET_REF.child("state").get()
            if isinstance(remote, dict):
                state["welcome"].update(remote.get("welcome") or {})
                state["draft_buttons"] = remote.get("draft_buttons") or []
                return state
        except Exception as exc:
            logger.warning("Firebase load_state failed: %s", exc)

    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    state["welcome"].update(loaded.get("welcome") or {})
                    state["draft_buttons"] = loaded.get("draft_buttons") or []
        except Exception as exc:
            logger.warning("Local state load failed: %s", exc)
    return state


def save_state(state: Dict[str, Any]) -> None:
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception as exc:
        logger.warning("Local state save failed: %s", exc)

    if FIREBASE_READY and FIREBASE_BUCKET_REF is not None:
        try:
            FIREBASE_BUCKET_REF.child("state").set(state)
        except Exception as exc:
            logger.warning("Firebase save_state failed: %s", exc)


def upsert_user(user_id: int, username: str = "", first_name: str = "", left_channel: Optional[int] = None) -> None:
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO users (user_id, username, first_name, left_channel)
        VALUES (?, ?, ?, COALESCE(?, 0))
        ON CONFLICT(user_id) DO UPDATE SET
            username = COALESCE(NULLIF(excluded.username, ''), users.username),
            first_name = COALESCE(NULLIF(excluded.first_name, ''), users.first_name),
            left_channel = COALESCE(?, users.left_channel)
        """,
        (user_id, username, first_name, left_channel, left_channel),
    )
    conn.commit()
    conn.close()

    if FIREBASE_READY and FIREBASE_BUCKET_REF is not None:
        try:
            payload: Dict[str, Any] = {
                "user_id": user_id,
                "username": username,
                "first_name": first_name,
            }
            if left_channel is not None:
                payload["left_channel"] = left_channel
            FIREBASE_BUCKET_REF.child("users").child(str(user_id)).update(payload)
        except Exception as exc:
            logger.warning("Firebase upsert_user failed: %s", exc)


def get_all_users(only_left: bool = False) -> List[int]:
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    if only_left:
        cur.execute("SELECT user_id FROM users WHERE left_channel = 1")
    else:
        cur.execute("SELECT user_id FROM users")
    rows = [int(r[0]) for r in cur.fetchall()]
    conn.close()
    return rows


def get_stats() -> Dict[str, int]:
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*) FROM users")
    total = int(cur.fetchone()[0])
    cur.execute("SELECT COUNT(*) FROM users WHERE left_channel = 1")
    left_cnt = int(cur.fetchone()[0])
    conn.close()
    return {"total": total, "left": left_cnt}


def is_admin(user_id: int) -> bool:
    if OWNER_ID and user_id == OWNER_ID:
        return True
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT 1 FROM admins WHERE user_id = ?", (user_id,))
    row = cur.fetchone()
    conn.close()
    return row is not None


# ----------------- UI Helpers -----------------
def admin_panel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("➕ Add Welcome Msg", callback_data="add_welcome"),
                InlineKeyboardButton("📝 List/Edit Welcome", callback_data="edit_welcome"),
            ],
            [
                InlineKeyboardButton("🔗 Add URL Button", callback_data="add_btn"),
                InlineKeyboardButton("👁 Preview Welcome", callback_data="preview_welcome"),
            ],
            [
                InlineKeyboardButton("📢 Broadcast (Left Users)", callback_data="bcast_left"),
                InlineKeyboardButton("📣 Broadcast (All Users)", callback_data="bcast_all"),
            ],
            [InlineKeyboardButton("📊 Stats", callback_data="stats")],
        ]
    )


def build_buttons_markup(buttons: List[Dict[str, str]]) -> Optional[InlineKeyboardMarkup]:
    if not buttons:
        return None
    rows = []
    for btn in buttons:
        text = (btn.get("text") or "").strip()
        url = (btn.get("url") or "").strip()
        if text and url:
            rows.append([InlineKeyboardButton(text=text, url=url)])
    return InlineKeyboardMarkup(rows) if rows else None


def format_welcome_text(template: str, first_name: str, username: str) -> str:
    display_name = first_name or (f"@{username}" if username else "Member")
    return template.replace("{user_name}", display_name).replace("{username}", username or display_name)


async def send_welcome_payload(
    bot: Any,
    chat_id: int,
    welcome: Dict[str, Any],
    first_name: str = "",
    username: str = "",
) -> None:
    text = format_welcome_text(welcome.get("text") or "Welcome {user_name}!", first_name, username)
    markup = build_buttons_markup(welcome.get("buttons") or [])
    msg_type = welcome.get("type") or "text"
    file_id = welcome.get("file_id")

    if msg_type == "photo" and file_id:
        await bot.send_photo(
            chat_id=chat_id,
            photo=file_id,
            caption=text,
            reply_markup=markup,
        )
    elif msg_type == "video" and file_id:
        await bot.send_video(
            chat_id=chat_id,
            video=file_id,
            caption=text,
            reply_markup=markup,
        )
    else:
        await bot.send_message(
            chat_id=chat_id,
            text=text,
            reply_markup=markup,
            disable_web_page_preview=True,
        )


# ----------------- Handlers -----------------
async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user:
        return
    upsert_user(user.id, user.username or "", user.first_name or "", left_channel=0)

    if is_admin(user.id):
        await update.message.reply_text(
            "🛠 <b>Admin Panel</b>\nApna welcome message, URL button ya broadcast manage karein:",
            parse_mode=ParseMode.HTML,
            reply_markup=admin_panel_keyboard(),
        )
    else:
        state = load_state()
        await send_welcome_payload(
            context.bot,
            chat_id=user.id,
            welcome=state["welcome"],
            first_name=user.first_name or "",
            username=user.username or "",
        )


async def handle_join_request(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    req = update.chat_join_request
    if not req or not req.from_user:
        return

    user = req.from_user
    upsert_user(user.id, user.username or "", user.first_name or "", left_channel=0)

    state = load_state()
    try:
        await send_welcome_payload(
            context.bot,
            chat_id=user.id,
            welcome=state["welcome"],
            first_name=user.first_name or "",
            username=user.username or "",
        )
        logger.info("Instant welcome DM sent to user_id=%s", user.id)
    except Forbidden:
        logger.warning("User %s has not started/blocked the bot; DM blocked by Telegram.", user.id)
    except TelegramError as exc:
        logger.error("Failed to send welcome DM to %s: %s", user.id, exc)


async def callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.from_user:
        return
    user_id = query.from_user.id
    if not is_admin(user_id):
        await query.answer("Admin only.", show_alert=True)
        return

    await query.answer()
    data = query.data or ""
    state = load_state()

    if data == "add_welcome":
        context.user_data["mode"] = "await_welcome"
        await query.message.reply_text(
            "✉️ Naya Welcome Message bhejein (Text / Photo / Video).\nNaam ke liye <code>{user_name}</code> likh sakte hain.",
            parse_mode=ParseMode.HTML,
        )
    elif data == "edit_welcome":
        w = state["welcome"]
        btns = w.get("buttons") or []
        btn_summary = "\n".join([f"• {b.get('text')} -> {b.get('url')}" for b in btns]) or "Koi button nahi"
        await query.message.reply_text(
            f"📝 <b>Current Welcome</b>\nType: <code>{w.get('type')}</code>\nText:\n{w.get('text')}\n\n<b>Buttons:</b>\n{btn_summary}",
            parse_mode=ParseMode.HTML,
            reply_markup=admin_panel_keyboard(),
        )
    elif data == "add_btn":
        context.user_data["mode"] = "await_button"
        await query.message.reply_text(
            "🔗 Button is format mein bhejein:\n<code>Button Name | https://example.com</code>",
            parse_mode=ParseMode.HTML,
        )
    elif data == "preview_welcome":
        await send_welcome_payload(
            context.bot,
            chat_id=query.message.chat_id,
            welcome=state["welcome"],
            first_name=query.from_user.first_name or "User",
            username=query.from_user.username or "",
        )
        await query.message.reply_text("✅ Preview poora hua.", reply_markup=admin_panel_keyboard())
    elif data == "stats":
        st = get_stats()
        await query.message.reply_text(
            f"📊 <b>Bot Stats</b>\nTotal Users: <b>{st['total']}</b>\nLeft Users: <b>{st['left']}</b>",
            parse_mode=ParseMode.HTML,
            reply_markup=admin_panel_keyboard(),
        )
    elif data in ("bcast_all", "bcast_left"):
        context.user_data["mode"] = "bcast_all" if data == "bcast_all" else "bcast_left"
        target_label = "All Users" if data == "bcast_all" else "Left Users"
        await query.message.reply_text(f"📣 {target_label} ke liye broadcast message bhejein:")


async def message_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    user = update.effective_user
    if not msg or not user:
        return

    upsert_user(user.id, user.username or "", user.first_name or "")

    if not is_admin(user.id):
        return

    mode = context.user_data.get("mode")
    state = load_state()

    if mode == "await_welcome":
        if msg.photo:
            state["welcome"]["type"] = "photo"
            state["welcome"]["file_id"] = msg.photo[-1].file_id
            state["welcome"]["text"] = msg.caption or "Welcome {user_name}! 👋"
        elif msg.video:
            state["welcome"]["type"] = "video"
            state["welcome"]["file_id"] = msg.video.file_id
            state["welcome"]["text"] = msg.caption or "Welcome {user_name}! 👋"
        else:
            state["welcome"]["type"] = "text"
            state["welcome"]["file_id"] = None
            state["welcome"]["text"] = msg.text or "Welcome {user_name}! 👋"
        save_state(state)
        context.user_data["mode"] = None
        await msg.reply_text("✅ Welcome Message save ho gaya!", reply_markup=admin_panel_keyboard())

    elif mode == "await_button":
        raw = (msg.text or "").strip()
        if "|" not in raw:
            await msg.reply_text("❌ Format galat hai. Use: <code>VIP | https://t.me/...</code>", parse_mode=ParseMode.HTML)
            return
        name, url = [part.strip() for part in raw.split("|", 1)]
        if not name or not (url.startswith("http://") or url.startswith("https://")):
            await msg.reply_text("❌ Valid URL (https://...) aur button name bhejein.")
            return
        state["welcome"].setdefault("buttons", []).append({"text": name, "url": url})
        save_state(state)
        context.user_data["mode"] = None
        await msg.reply_text(
            f"✅ 1 button jode gaye! (<b>{name}</b>)",
            parse_mode=ParseMode.HTML,
            reply_markup=admin_panel_keyboard(),
        )

    elif mode in ("bcast_all", "bcast_left"):
        only_left = mode == "bcast_left"
        targets = get_all_users(only_left=only_left)
        sent = 0
        failed = 0
        for uid in targets:
            try:
                await msg.copy(chat_id=uid)
                sent += 1
                await asyncio.sleep(0.05)
            except Exception:
                failed += 1
        context.user_data["mode"] = None
        await msg.reply_text(
            f"✅ Broadcast complete: Sent={sent}, Failed={failed}",
            reply_markup=admin_panel_keyboard(),
        )


# ----------------- Flask Health Server -----------------
flask_app = Flask(__name__)


@flask_app.route("/")
@flask_app.route("/health")
def health() -> str:
    return "OK", 200


def run_flask() -> None:
    flask_app.run(host="0.0.0.0", port=PORT, debug=False, use_reloader=False)


def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN environment variable is missing.")

    init_sqlite()
    threading.Thread(target=run_flask, daemon=True).start()

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(ChatJoinRequestHandler(handle_join_request))
    app.add_handler(CallbackQueryHandler(callback_handler))
    app.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, message_handler))

    logger.info("Bot started with ChatJoinRequestHandler enabled.")
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)


if __name__ == "__main__":
    main()
