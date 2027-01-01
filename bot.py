import asyncio
import json
import logging
import os
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional

from flask import Flask
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity, Update
from telegram.constants import ChatMemberStatus, ParseMode
from telegram.error import Forbidden, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    ChatJoinRequestHandler,
    ChatMemberHandler,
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

# ----------------- Firebase Admin SDK Support -----------------
FIREBASE_READY = False
FIREBASE_BUCKET_REF = None
try:
    creds_raw = (
        os.getenv("FIREBASE_CRED_JSON") or os.getenv("FIREBASE_CREDS_JSON") or ""
    ).strip()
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
        logger.info("✅ Firebase Realtime Database initialized successfully!")
    else:
        logger.warning(
            "FIREBASE_CRED_JSON ya FIREBASE_DB_URL missing hai. Local storage use ho raha hai."
        )
except Exception as exc:
    logger.warning("Firebase init failed, using local DB/JSON: %s", exc)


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
        CREATE TABLE IF NOT EXISTS left_users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            first_name TEXT,
            left_at INTEGER DEFAULT 0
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


def sync_from_firebase() -> None:
    """Bot start hone par Firebase se saara permanent data (users, left_users & admins) local DB mein load karta hai."""
    if not (FIREBASE_READY and FIREBASE_BUCKET_REF is not None):
        return

    try:
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()

        # 1. Sync Users
        remote_users = FIREBASE_BUCKET_REF.child("users").get()
        if isinstance(remote_users, dict):
            for uid_str, udata in remote_users.items():
                if not isinstance(udata, dict):
                    continue
                uid = int(udata.get("user_id", uid_str))
                uname = str(udata.get("username") or "")
                fname = str(udata.get("first_name") or "")
                left_ch = int(udata.get("left_channel") or 0)
                cur.execute(
                    """
                    INSERT INTO users (user_id, username, first_name, left_channel)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        username = COALESCE(NULLIF(excluded.username, ''), users.username),
                        first_name = COALESCE(NULLIF(excluded.first_name, ''), users.first_name),
                        left_channel = excluded.left_channel
                    """,
                    (uid, uname, fname, left_ch),
                )
            logger.info("Synced %s users from Firebase.", len(remote_users))

        # 2. Sync Dedicated Left Users Node
        remote_left = FIREBASE_BUCKET_REF.child("left_users").get()
        if isinstance(remote_left, dict):
            for uid_str, ldata in remote_left.items():
                if not isinstance(ldata, dict):
                    continue
                uid = int(ldata.get("user_id", uid_str))
                uname = str(ldata.get("username") or "")
                fname = str(ldata.get("first_name") or "")
                left_at = int(ldata.get("left_at") or 0)
                cur.execute(
                    """
                    INSERT INTO left_users (user_id, username, first_name, left_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        username = COALESCE(NULLIF(excluded.username, ''), left_users.username),
                        first_name = COALESCE(NULLIF(excluded.first_name, ''), left_users.first_name),
                        left_at = excluded.left_at
                    """,
                    (uid, uname, fname, left_at),
                )
            logger.info("Synced %s left_users from Firebase.", len(remote_left))

        # 3. Sync Admins
        remote_admins = FIREBASE_BUCKET_REF.child("admins").get()
        if isinstance(remote_admins, dict):
            for aid_str, is_adm in remote_admins.items():
                if is_adm:
                    cur.execute(
                        "INSERT OR IGNORE INTO admins (user_id) VALUES (?)",
                        (int(aid_str),),
                    )
            logger.info("Synced %s admins from Firebase.", len(remote_admins))

        conn.commit()
        conn.close()
    except Exception as exc:
        logger.warning("Firebase initial sync failed: %s", exc)


def default_state() -> Dict[str, Any]:
    return {
        "welcomes": [],  # List of dicts: {type, text, file_id, file_name, entities, buttons}
        "delay_seconds": 0.6,
    }


def _normalize_welcomes(raw_welcomes: Any) -> List[Dict[str, Any]]:
    if isinstance(raw_welcomes, list):
        return [w for w in raw_welcomes if isinstance(w, dict)]
    if isinstance(raw_welcomes, dict):
        try:
            keys = sorted(
                raw_welcomes.keys(), key=lambda x: int(x) if str(x).isdigit() else 999999
            )
            return [raw_welcomes[k] for k in keys if isinstance(raw_welcomes[k], dict)]
        except Exception:
            return [v for v in raw_welcomes.values() if isinstance(v, dict)]
    return []


def load_state() -> Dict[str, Any]:
    state = default_state()
    if FIREBASE_READY and FIREBASE_BUCKET_REF is not None:
        try:
            remote = FIREBASE_BUCKET_REF.child("state").get()
            if isinstance(remote, dict):
                if "welcomes" in remote:
                    state["welcomes"] = _normalize_welcomes(remote["welcomes"])
                elif "welcome" in remote and isinstance(remote["welcome"], dict):
                    state["welcomes"] = [remote["welcome"]]
                if "delay_seconds" in remote:
                    state["delay_seconds"] = float(remote["delay_seconds"])
                return state
        except Exception as exc:
            logger.warning("Firebase load_state failed: %s", exc)

    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    if "welcomes" in loaded:
                        state["welcomes"] = _normalize_welcomes(loaded["welcomes"])
                    elif "welcome" in loaded and isinstance(loaded["welcome"], dict):
                        state["welcomes"] = [loaded["welcome"]]
                    if "delay_seconds" in loaded:
                        state["delay_seconds"] = float(loaded["delay_seconds"])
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


def upsert_user(
    user_id: int,
    username: str = "",
    first_name: str = "",
    left_channel: Optional[int] = None,
) -> None:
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

    now_ts = int(time.time())
    if left_channel == 1:
        cur.execute(
            """
            INSERT INTO left_users (user_id, username, first_name, left_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = COALESCE(NULLIF(excluded.username, ''), left_users.username),
                first_name = COALESCE(NULLIF(excluded.first_name, ''), left_users.first_name),
                left_at = excluded.left_at
            """,
            (user_id, username, first_name, now_ts),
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

            # Channel chhodne par alag permanent 'left_users' node mein save karega
            if left_channel == 1:
                left_payload = {
                    "user_id": user_id,
                    "username": username,
                    "first_name": first_name,
                    "left_at": now_ts,
                }
                FIREBASE_BUCKET_REF.child("left_users").child(str(user_id)).update(
                    left_payload
                )
        except Exception as exc:
            logger.warning("Firebase upsert_user failed: %s", exc)


def get_all_users(only_left: bool = False) -> List[int]:
    if FIREBASE_READY and FIREBASE_BUCKET_REF is not None:
        try:
            ids_set = set()
            if only_left:
                remote_left = FIREBASE_BUCKET_REF.child("left_users").get()
                if isinstance(remote_left, dict):
                    for uid_str, ldata in remote_left.items():
                        if isinstance(ldata, dict):
                            ids_set.add(int(ldata.get("user_id", uid_str)))
                remote_users = FIREBASE_BUCKET_REF.child("users").get()
                if isinstance(remote_users, dict):
                    for uid_str, udata in remote_users.items():
                        if (
                            isinstance(udata, dict)
                            and int(udata.get("left_channel") or 0) == 1
                        ):
                            ids_set.add(int(udata.get("user_id", uid_str)))
                return list(ids_set)
            else:
                remote_users = FIREBASE_BUCKET_REF.child("users").get()
                if isinstance(remote_users, dict):
                    for uid_str, udata in remote_users.items():
                        if isinstance(udata, dict):
                            ids_set.add(int(udata.get("user_id", uid_str)))
                return list(ids_set)
        except Exception as exc:
            logger.warning("Firebase get_all_users failed, using SQLite: %s", exc)

    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    if only_left:
        cur.execute(
            "SELECT user_id FROM left_users UNION SELECT user_id FROM users WHERE left_channel = 1"
        )
    else:
        cur.execute("SELECT user_id FROM users")
    rows = [int(r[0]) for r in cur.fetchall()]
    conn.close()
    return rows


def get_stats() -> Dict[str, int]:
    if FIREBASE_READY and FIREBASE_BUCKET_REF is not None:
        try:
            remote_users = FIREBASE_BUCKET_REF.child("users").get() or {}
            remote_left = FIREBASE_BUCKET_REF.child("left_users").get() or {}
            total_ids = set()
            left_ids = set()

            if isinstance(remote_users, dict):
                for uid_str, udata in remote_users.items():
                    if isinstance(udata, dict):
                        uid = int(udata.get("user_id", uid_str))
                        total_ids.add(uid)
                        if int(udata.get("left_channel") or 0) == 1:
                            left_ids.add(uid)

            if isinstance(remote_left, dict):
                for uid_str, ldata in remote_left.items():
                    if isinstance(ldata, dict):
                        left_ids.add(int(ldata.get("user_id", uid_str)))

            total = len(total_ids)
            left_cnt = len(left_ids)
            return {
                "total": total,
                "left": left_cnt,
                "active": max(0, total - left_cnt),
            }
        except Exception as exc:
            logger.warning("Firebase get_stats failed, using SQLite: %s", exc)

    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*) FROM users")
    total = int(cur.fetchone()[0])
    cur.execute(
        "SELECT COUNT(*) FROM (SELECT user_id FROM left_users UNION SELECT user_id FROM users WHERE left_channel = 1)"
    )
    left_cnt = int(cur.fetchone()[0])
    conn.close()
    return {"total": total, "left": left_cnt, "active": max(0, total - left_cnt)}


def is_owner(user_id: int) -> bool:
    return bool(OWNER_ID and user_id == OWNER_ID)


def is_admin(user_id: int) -> bool:
    if is_owner(user_id):
        return True
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT 1 FROM admins WHERE user_id = ?", (user_id,))
    row = cur.fetchone()
    conn.close()
    if row is not None:
        return True

    if FIREBASE_READY and FIREBASE_BUCKET_REF is not None:
        try:
            val = FIREBASE_BUCKET_REF.child("admins").child(str(user_id)).get()
            return bool(val)
        except Exception:
            pass
    return False


def add_admin_db(user_id: int) -> None:
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("INSERT OR IGNORE INTO admins (user_id) VALUES (?)", (user_id,))
    conn.commit()
    conn.close()

    if FIREBASE_READY and FIREBASE_BUCKET_REF is not None:
        try:
            FIREBASE_BUCKET_REF.child("admins").child(str(user_id)).set(True)
        except Exception as exc:
            logger.warning("Firebase add_admin failed: %s", exc)


def remove_admin_db(user_id: int) -> None:
    if is_owner(user_id):
        return
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("DELETE FROM admins WHERE user_id = ?", (user_id,))
    conn.commit()
    conn.close()

    if FIREBASE_READY and FIREBASE_BUCKET_REF is not None:
        try:
            FIREBASE_BUCKET_REF.child("admins").child(str(user_id)).delete()
        except Exception as exc:
            logger.warning("Firebase remove_admin failed: %s", exc)


def get_admins_list() -> List[int]:
    admins_set = set()
    if OWNER_ID:
        admins_set.add(OWNER_ID)

    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT user_id FROM admins")
    for r in cur.fetchall():
        admins_set.add(int(r[0]))
    conn.close()

    if FIREBASE_READY and FIREBASE_BUCKET_REF is not None:
        try:
            remote_admins = FIREBASE_BUCKET_REF.child("admins").get()
            if isinstance(remote_admins, dict):
                for aid_str, is_adm in remote_admins.items():
                    if is_adm:
                        admins_set.add(int(aid_str))
        except Exception:
            pass

    rows = sorted(admins_set)
    if OWNER_ID and OWNER_ID in rows:
        rows.remove(OWNER_ID)
        rows.insert(0, OWNER_ID)
    return rows


# ----------------- Entity Helpers (for Telegram Premium Emoji) -----------------
def serialize_entities(entities: Optional[List[MessageEntity]]) -> List[Dict[str, Any]]:
    if not entities:
        return []
    out: List[Dict[str, Any]] = []
    for e in entities:
        try:
            out.append(e.to_dict())
        except Exception:
            continue
    return out


def deserialize_entities(
    raw_entities: Optional[List[Dict[str, Any]]],
) -> Optional[List[MessageEntity]]:
    if not raw_entities:
        return None
    result: List[MessageEntity] = []
    for d in raw_entities:
        if not isinstance(d, dict):
            continue
        try:
            result.append(MessageEntity.de_json(d, None))
        except Exception:
            continue
    return result or None


def replace_placeholder_with_entities(
    text: str,
    entities: Optional[List[Dict[str, Any]]],
    placeholder: str,
    replacement: str,
) -> tuple[str, Optional[List[MessageEntity]]]:
    if not text:
        return text, None
    if placeholder not in text:
        return text, deserialize_entities(entities)

    def utf16_len(s: str) -> int:
        return len(s.encode("utf-16-le")) // 2

    raw_list = [dict(e) for e in (entities or []) if isinstance(e, dict)]
    search_start = 0
    while True:
        idx = text.find(placeholder, search_start)
        if idx == -1:
            break
        u_start = utf16_len(text[:idx])
        u_old_len = utf16_len(placeholder)
        u_new_len = utf16_len(replacement)
        delta = u_new_len - u_old_len

        text = text[:idx] + replacement + text[idx + len(placeholder) :]
        for e in raw_list:
            e_off = int(e.get("offset", 0))
            if e_off >= u_start + u_old_len:
                e["offset"] = e_off + delta
        search_start = idx + len(replacement)

    return text, deserialize_entities(raw_list)


# ----------------- UI Helpers -----------------
def admin_panel_keyboard(user_id: int) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton("➕ Add Welcome Msg", callback_data="add_welcome"),
            InlineKeyboardButton("📝 List/Delete Welcome", callback_data="list_welcome"),
        ],
        [
            InlineKeyboardButton("🔗 Add URL Button", callback_data="add_btn"),
            InlineKeyboardButton("👁 Preview All Welcomes", callback_data="preview_welcome"),
        ],
        [
            InlineKeyboardButton("📢 Broadcast (Left Users)", callback_data="bcast_left"),
        ],
        [
            InlineKeyboardButton("📣 Broadcast (All Users)", callback_data="bcast_all"),
        ],
        [
            InlineKeyboardButton("📊 Stats", callback_data="stats"),
        ],
    ]
    if is_owner(user_id):
        rows.append([InlineKeyboardButton("👑 Manage Admins", callback_data="manage_admins")])
    return InlineKeyboardMarkup(rows)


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


async def send_single_welcome(
    bot: Any,
    chat_id: int,
    item: Dict[str, Any],
    first_name: str = "",
    username: str = "",
) -> None:
    display_name = first_name or (f"@{username}" if username else "Member")
    raw_text = item.get("text") or ""
    raw_entities = item.get("entities") or []

    text, entities = replace_placeholder_with_entities(
        raw_text, raw_entities, "{user_name}", display_name
    )
    text, entities = replace_placeholder_with_entities(
        text, serialize_entities(entities), "{username}", username or display_name
    )

    markup = build_buttons_markup(item.get("buttons") or [])
    msg_type = item.get("type") or "text"
    file_id = item.get("file_id")

    if msg_type == "photo" and file_id:
        await bot.send_photo(
            chat_id=chat_id,
            photo=file_id,
            caption=text or None,
            caption_entities=entities,
            reply_markup=markup,
        )
    elif msg_type == "video" and file_id:
        await bot.send_video(
            chat_id=chat_id,
            video=file_id,
            caption=text or None,
            caption_entities=entities,
            reply_markup=markup,
        )
    elif msg_type == "document" and file_id:
        await bot.send_document(
            chat_id=chat_id,
            document=file_id,
            caption=text or None,
            caption_entities=entities,
            reply_markup=markup,
        )
    else:
        await bot.send_message(
            chat_id=chat_id,
            text=text or f"Welcome {display_name}! 👋",
            entities=entities,
            reply_markup=markup,
            disable_web_page_preview=True,
        )


async def send_welcome_sequence(
    bot: Any,
    chat_id: int,
    first_name: str = "",
    username: str = "",
) -> None:
    state = load_state()
    welcomes = state.get("welcomes") or []
    delay = float(state.get("delay_seconds", 0.6))

    if not welcomes:
        await bot.send_message(
            chat_id=chat_id,
            text=f"Welcome {first_name or 'Member'}! 👋",
            disable_web_page_preview=True,
        )
        return

    for idx, item in enumerate(welcomes):
        await send_single_welcome(bot, chat_id, item, first_name, username)
        if idx < len(welcomes) - 1 and delay > 0:
            await asyncio.sleep(delay)


# ----------------- Handlers -----------------
async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user or not update.message:
        return
    upsert_user(user.id, user.username or "", user.first_name or "", left_channel=0)

    if is_admin(user.id):
        fb_status = "🟢 Connected" if FIREBASE_READY else "🔴 Local Only"
        await update.message.reply_text(
            f"🛠 <b>Admin Panel</b>\nFirebase Status: {fb_status}\n"
            "Multiple Welcome Messages (Text, Photo, Video, APK), Premium Emoji, Permanent Left Users Tracking, Broadcast & Admins manage karein:",
            parse_mode=ParseMode.HTML,
            reply_markup=admin_panel_keyboard(user.id),
        )
    else:
        await send_welcome_sequence(
            context.bot,
            chat_id=user.id,
            first_name=user.first_name or "",
            username=user.username or "",
        )


async def addadmin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user or not update.message or not is_owner(user.id):
        return
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text(
            "Usage: <code>/addadmin 123456789</code>", parse_mode=ParseMode.HTML
        )
        return
    new_admin_id = int(context.args[0])
    add_admin_db(new_admin_id)
    await update.message.reply_text(
        f"✅ User <code>{new_admin_id}</code> ko Admin bana diya gaya!",
        parse_mode=ParseMode.HTML,
    )


async def deladmin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user or not update.message or not is_owner(user.id):
        return
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text(
            "Usage: <code>/deladmin 123456789</code>", parse_mode=ParseMode.HTML
        )
        return
    target_id = int(context.args[0])
    if is_owner(target_id):
        await update.message.reply_text("❌ Owner ko remove nahi kiya ja sakta.")
        return
    remove_admin_db(target_id)
    await update.message.reply_text(
        f"✅ User <code>{target_id}</code> ko Admin se hata diya gaya.",
        parse_mode=ParseMode.HTML,
    )


async def admins_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user or not update.message or not is_owner(user.id):
        return
    admins = get_admins_list()
    text = "👑 <b>Current Admins:</b>\n" + "\n".join(
        [f"• <code>{aid}</code> {'(Owner)' if is_owner(aid) else ''}" for aid in admins]
    )
    await update.message.reply_text(text, parse_mode=ParseMode.HTML)


async def handle_join_request(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    req = update.chat_join_request
    if not req or not req.from_user:
        return

    user = req.from_user
    upsert_user(user.id, user.username or "", user.first_name or "", left_channel=0)

    try:
        await send_welcome_sequence(
            context.bot,
            chat_id=user.id,
            first_name=user.first_name or "",
            username=user.username or "",
        )
        logger.info("Instant welcome sequence sent to user_id=%s", user.id)
    except Forbidden:
        logger.warning(
            "User %s has not started/blocked the bot; DM blocked by Telegram.", user.id
        )
    except TelegramError as exc:
        logger.error("Failed to send welcome sequence to %s: %s", user.id, exc)


async def handle_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    cm = update.chat_member
    if not cm or not cm.new_chat_member or not cm.new_chat_member.user:
        return
    user = cm.new_chat_member.user
    if user.is_bot:
        return
    status = cm.new_chat_member.status
    if status in (ChatMemberStatus.LEFT, ChatMemberStatus.BANNED):
        upsert_user(user.id, user.username or "", user.first_name or "", left_channel=1)
        logger.info("Saved user_id=%s permanently in left_users.", user.id)
    elif status in (
        ChatMemberStatus.MEMBER,
        ChatMemberStatus.ADMINISTRATOR,
        ChatMemberStatus.OWNER,
    ):
        upsert_user(user.id, user.username or "", user.first_name or "", left_channel=0)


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
            "➕ <b>Naya Welcome Message bhejein</b> (Text / Photo / Video / APK Document).\n"
            "• Naam ke liye <code>{user_name}</code> likhein.\n"
            "• Premium Emoji direct message mein use karein—wo preserve honge.\n"
            "• Yeh sequence mein agle number par permanently save ho jayega.",
            parse_mode=ParseMode.HTML,
        )
    elif data == "list_welcome":
        welcomes = state.get("welcomes") or []
        if not welcomes:
            await query.message.reply_text(
                "Abhi koi Welcome Message set nahi hai.",
                reply_markup=admin_panel_keyboard(user_id),
            )
            return
        lines = ["📝 <b>Welcome Sequence (Order Wise):</b>"]
        kb = []
        for idx, w in enumerate(welcomes):
            w_type = (w.get("type") or "text").upper()
            snippet = (w.get("text") or w.get("file_name") or "")[:30]
            btn_cnt = len(w.get("buttons") or [])
            lines.append(f"<b>#{idx + 1}</b> [{w_type}] {snippet} (Buttons: {btn_cnt})")
            kb.append(
                [
                    InlineKeyboardButton(
                        f"🗑 Delete #{idx + 1}", callback_data=f"del_w_{idx}"
                    )
                ]
            )
        kb.append(
            [InlineKeyboardButton("🧹 Clear All Welcomes", callback_data="clear_welcomes")]
        )
        await query.message.reply_text(
            "\n".join(lines),
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(kb),
        )
    elif data.startswith("del_w_"):
        try:
            idx = int(data.replace("del_w_", ""))
            welcomes = state.get("welcomes") or []
            if 0 <= idx < len(welcomes):
                welcomes.pop(idx)
                state["welcomes"] = welcomes
                save_state(state)
                await query.message.reply_text(
                    f"✅ Welcome #{idx + 1} delete ho gaya!",
                    reply_markup=admin_panel_keyboard(user_id),
                )
        except Exception as exc:
            logger.error("Delete welcome error: %s", exc)
    elif data == "clear_welcomes":
        state["welcomes"] = []
        save_state(state)
        await query.message.reply_text(
            "🧹 Saare Welcome Messages clear ho gaye!",
            reply_markup=admin_panel_keyboard(user_id),
        )
    elif data == "add_btn":
        welcomes = state.get("welcomes") or []
        if not welcomes:
            await query.message.reply_text(
                "Pehle kam se kam 1 Welcome Message add karein.",
                reply_markup=admin_panel_keyboard(user_id),
            )
            return
        context.user_data["mode"] = "await_button"
        await query.message.reply_text(
            f"🔗 Aakhiri Welcome Message (<b>#{len(welcomes)}</b>) ke liye button bhejein:\n"
            "<code>Button Name | https://example.com</code>",
            parse_mode=ParseMode.HTML,
        )
    elif data == "preview_welcome":
        await send_welcome_sequence(
            context.bot,
            chat_id=query.message.chat_id,
            first_name=query.from_user.first_name or "User",
            username=query.from_user.username or "",
        )
        await query.message.reply_text(
            "✅ Full sequence preview poora hua.",
            reply_markup=admin_panel_keyboard(user_id),
        )
    elif data == "stats":
        st = get_stats()
        fb_status = "🟢 Firebase Synced" if FIREBASE_READY else "🔴 Local DB Only"
        await query.message.reply_text(
            f"📊 <b>Bot Stats</b> ({fb_status})\n"
            f"• Total Users Started: <b>{st['total']}</b>\n"
            f"• Active Users: <b>{st['active']}</b>\n"
            f"• Left Channel Users (Permanent): <b>{st['left']}</b>",
            parse_mode=ParseMode.HTML,
            reply_markup=admin_panel_keyboard(user_id),
        )
    elif data == "manage_admins":
        if not is_owner(user_id):
            await query.answer("Owner only.", show_alert=True)
            return
        admins = get_admins_list()
        admin_lines = "\n".join(
            [f"• <code>{aid}</code> {'(Owner)' if is_owner(aid) else ''}" for aid in admins]
        )
        await query.message.reply_text(
            f"👑 <b>Manage Admins</b>\n{admin_lines}\n\n"
            "Add karne ke liye: <code>/addadmin USER_ID</code>\n"
            "Remove karne ke liye: <code>/deladmin USER_ID</code>",
            parse_mode=ParseMode.HTML,
            reply_markup=admin_panel_keyboard(user_id),
        )
    elif data in ("bcast_all", "bcast_left"):
        context.user_data["mode"] = "bcast_all" if data == "bcast_all" else "bcast_left"
        target_label = "All Users" if data == "bcast_all" else "Left Channel Users"
        await query.message.reply_text(
            f"📣 <b>{target_label}</b> ke liye broadcast message bhejein (Text / Photo / Video / APK — Premium Emoji supported):",
            parse_mode=ParseMode.HTML,
        )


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
        entry: Dict[str, Any] = {
            "type": "text",
            "text": "",
            "file_id": None,
            "file_name": "",
            "entities": [],
            "buttons": [],
        }
        if msg.photo:
            entry["type"] = "photo"
            entry["file_id"] = msg.photo[-1].file_id
            entry["text"] = msg.caption or ""
            entry["entities"] = serialize_entities(msg.caption_entities)
        elif msg.video:
            entry["type"] = "video"
            entry["file_id"] = msg.video.file_id
            entry["text"] = msg.caption or ""
            entry["entities"] = serialize_entities(msg.caption_entities)
        elif msg.document:
            entry["type"] = "document"
            entry["file_id"] = msg.document.file_id
            entry["file_name"] = msg.document.file_name or "file"
            entry["text"] = msg.caption or ""
            entry["entities"] = serialize_entities(msg.caption_entities)
        else:
            entry["type"] = "text"
            entry["text"] = msg.text or ""
            entry["entities"] = serialize_entities(msg.entities)

        state.setdefault("welcomes", []).append(entry)
        save_state(state)
        context.user_data["mode"] = None
        await msg.reply_text(
            f"✅ Welcome Message <b>#{len(state['welcomes'])}</b> ({entry['type'].upper()}) sequence mein save ho gaya!",
            parse_mode=ParseMode.HTML,
            reply_markup=admin_panel_keyboard(user.id),
        )

    elif mode == "await_button":
        raw = (msg.text or "").strip()
        if "|" not in raw:
            await msg.reply_text(
                "❌ Format galat hai. Use: <code>VIP | https://t.me/...</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        name, url = [part.strip() for part in raw.split("|", 1)]
        if not name or not (url.startswith("http://") or url.startswith("https://")):
            await msg.reply_text("❌ Valid URL (https://...) aur button name bhejein.")
            return
        welcomes = state.get("welcomes") or []
        if not welcomes:
            context.user_data["mode"] = None
            return
        welcomes[-1].setdefault("buttons", []).append({"text": name, "url": url})
        state["welcomes"] = welcomes
        save_state(state)
        context.user_data["mode"] = None
        await msg.reply_text(
            f"✅ Button <b>{name}</b> Welcome #{len(welcomes)} par add ho gaya!",
            parse_mode=ParseMode.HTML,
            reply_markup=admin_panel_keyboard(user.id),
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
        label = "Left Channel Users" if only_left else "All Users"
        await msg.reply_text(
            f"✅ Broadcast ({label}) complete!\nSent: <b>{sent}</b> | Failed: <b>{failed}</b>",
            parse_mode=ParseMode.HTML,
            reply_markup=admin_panel_keyboard(user.id),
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
    sync_from_firebase()
    threading.Thread(target=run_flask, daemon=True).start()

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("addadmin", addadmin_cmd))
    app.add_handler(CommandHandler("deladmin", deladmin_cmd))
    app.add_handler(CommandHandler("admins", admins_cmd))
    app.add_handler(ChatJoinRequestHandler(handle_join_request))
    app.add_handler(ChatMemberHandler(handle_chat_member, ChatMemberHandler.CHAT_MEMBER))
    app.add_handler(CallbackQueryHandler(callback_handler))
    app.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, message_handler))

    logger.info(
        "Bot started with Permanent Firebase Sync, Left Users Node, Multi-Welcome & Premium Emoji support."
    )
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)


if __name__ == "__main__":
    main()
