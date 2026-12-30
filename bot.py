import os
import json
import logging
import asyncio
from threading import Thread
from flask import Flask
import firebase_admin
from firebase_admin import credentials, firestore
from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MessageEntity,
    ChatMemberUpdated,
)
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ChatMemberHandler,
    ContextTypes,
    filters,
)

# ================= LOGGING =================
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO
)
logger = logging.getLogger(__name__)

# ================= CONFIG =================
BOT_TOKEN = os.environ.get(
    "BOT_TOKEN", "9194746480:AAEyoW51MyVJRPBqmxHltVPNyogPLUSFQZo"
)
OWNER_ID = int(os.environ.get("OWNER_ID", "6054005253"))
FIREBASE_CRED_JSON = os.environ.get("FIREBASE_CRED_JSON", "")

# ================= FIREBASE SETUP =================
def init_firebase():
    if not firebase_admin._apps:
        if FIREBASE_CRED_JSON:
            cred_dict = json.loads(FIREBASE_CRED_JSON)
            cred = credentials.Certificate(cred_dict)
        elif os.path.exists("serviceAccountKey.json"):
            cred = credentials.Certificate("serviceAccountKey.json")
        else:
            raise ValueError(
                "Firebase credentials नहीं मिलीं! Render में FIREBASE_CRED_JSON सेट करें या serviceAccountKey.json रखें।"
            )
        firebase_admin.initialize_app(cred)
    return firestore.client()

db = init_firebase()

# ================= FLASK KEEP-ALIVE (Render Free Tier) =================
flask_app = Flask(__name__)

@flask_app.route("/")
@flask_app.route("/health")
def health():
    return "OK - Welcome Bot Running!", 200

def run_flask():
    port = int(os.environ.get("PORT", 10000))
    flask_app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False)

# ================= HELPER FUNCTIONS =================
def is_admin(user_id: int) -> bool:
    if OWNER_ID and user_id == OWNER_ID:
        return True
    doc = db.collection("admins").document(str(user_id)).get()
    return doc.exists

def serialize_entities(entities):
    if not entities:
        return []
    return [e.to_dict() for e in entities]

def deserialize_entities(entities_data):
    if not entities_data:
        return None
    return [MessageEntity.de_json(e, None) for e in entities_data]

def build_keyboard(buttons):
    if not buttons:
        return None
    keyboard = []
    for btn in buttons:
        text = btn.get("text", "Open")
        url = btn.get("url", "")
        if url.startswith(("http://", "https://", "tg://")):
            keyboard.append([InlineKeyboardButton(text, url=url)])
    return InlineKeyboardMarkup(keyboard) if keyboard else None

async def send_rich_message(bot, chat_id, msg_data, user_name="Member"):
    text = (msg_data.get("text") or "").replace("{user_name}", user_name)
    entities = deserialize_entities(msg_data.get("entities"))
    reply_markup = build_keyboard(msg_data.get("buttons", []))
    media_type = msg_data.get("media_type")
    file_id = msg_data.get("file_id")

    if media_type == "photo" and file_id:
        await bot.send_photo(
            chat_id=chat_id,
            photo=file_id,
            caption=text or None,
            caption_entities=entities if text else None,
            reply_markup=reply_markup,
        )
    elif media_type == "video" and file_id:
        await bot.send_video(
            chat_id=chat_id,
            video=file_id,
            caption=text or None,
            caption_entities=entities if text else None,
            reply_markup=reply_markup,
        )
    elif text:
        await bot.send_message(
            chat_id=chat_id,
            text=text,
            entities=entities,
            reply_markup=reply_markup,
            disable_web_page_preview=True,
        )

def get_admin_menu():
    keyboard = [
        [
            InlineKeyboardButton("➕ Add Welcome Msg", callback_data="w_add"),
            InlineKeyboardButton("📋 List/Edit Welcome", callback_data="w_list"),
        ],
        [InlineKeyboardButton("👁 Preview Welcome", callback_data="w_preview")],
        [
            InlineKeyboardButton("📢 Broadcast (Left Users)", callback_data="b_left_start"),
            InlineKeyboardButton("📣 Broadcast (All Users)", callback_data="b_all_start"),
        ],
        [InlineKeyboardButton("📊 Stats", callback_data="stats")],
    ]
    return InlineKeyboardMarkup(keyboard)

# ================= USER TRACKING (JOIN / LEAVE) =================
async def track_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE):
    result: ChatMemberUpdated = update.chat_member
    if not result:
        return
    user = result.new_chat_member.user
    old_status = result.old_chat_member.status
    new_status = result.new_chat_member.status
    chat_id = str(result.chat.id)
    uid = str(user.id)

    user_info = {
        "user_id": user.id,
        "first_name": user.first_name or "",
        "username": user.username or "",
        "chat_id": chat_id,
    }

    if old_status in ("left", "kicked") and new_status in ("member", "administrator", "creator"):
        user_info["status"] = "joined"
        db.collection("members").document(uid).set(user_info, merge=True)
        db.collection("left_members").document(uid).delete()
        welcome_docs = db.collection("welcome_messages").order_by("order").stream()
        for doc in welcome_docs:
            try:
                await send_rich_message(context.bot, user.id, doc.to_dict(), user.first_name or "Friend")
                await asyncio.sleep(0.3)
            except Exception as e:
                logger.warning(f"Cannot DM new member {uid}: {e}")

    elif old_status in ("member", "administrator", "creator") and new_status in ("left", "kicked"):
        user_info["status"] = "left"
        db.collection("members").document(uid).set(user_info, merge=True)
        db.collection("left_members").document(uid).set(user_info, merge=True)

# ================= COMMANDS =================
async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    uid = str(user.id)
    db.collection("members").document(uid).set(
        {
            "user_id": user.id,
            "first_name": user.first_name or "",
            "username": user.username or "",
            "status": "started",
        },
        merge=True,
    )

    welcome_docs = list(db.collection("welcome_messages").order_by("order").stream())
    if welcome_docs:
        for doc in welcome_docs:
            try:
                await send_rich_message(context.bot, user.id, doc.to_dict(), user.first_name or "Friend")
                await asyncio.sleep(0.3)
            except Exception as e:
                logger.error(f"Error sending welcome msg: {e}")
    else:
        await update.message.reply_text("Welcome! अभी कोई वेलकम मैसेज सेट नहीं है।")

    if is_admin(user.id):
        await update.message.reply_text("👑 **Admin Panel**", reply_markup=get_admin_menu(), parse_mode="Markdown")

async def admin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    await update.message.reply_text("👑 **Admin Control Panel**", reply_markup=get_admin_menu(), parse_mode="Markdown")

async def addadmin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != OWNER_ID:
        return
    if not context.args:
        await update.message.reply_text("Use: `/addadmin <numeric_user_id>`", parse_mode="Markdown")
        return
    new_id = context.args[0]
    db.collection("admins").document(new_id).set({"id": int(new_id)})
    await update.message.reply_text(f"✅ Admin added: `{new_id}`", parse_mode="Markdown")

# ================= CALLBACK HANDLER =================
async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if not is_admin(query.from_user.id):
        return
    data = query.data

    if data == "back_menu":
        context.user_data.clear()
        await query.edit_message_text("👑 **Admin Control Panel**", reply_markup=get_admin_menu(), parse_mode="Markdown")

    elif data == "w_add":
        context.user_data.clear()
        context.user_data["mode"] = "w_add_msg"
        await query.edit_message_text(
            "➕ **नया Welcome Message भेजें** (Text / Photo / Video + Premium Emoji).\n"
            "नाम के लिए `{user_name}` लिख सकते हैं।",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="back_menu")]]),
            parse_mode="Markdown",
        )

    elif data == "w_list":
        docs = list(db.collection("welcome_messages").order_by("order").stream())
        if not docs:
            await query.edit_message_text(
                "कोई Welcome Message सेट नहीं है।",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="back_menu")]]),
            )
            return
        keyboard = []
        for idx, doc in enumerate(docs, 1):
            d = doc.to_dict()
            snippet = (d.get("text") or "Media Message")[:22]
            keyboard.append([
                InlineKeyboardButton(f"#{idx}: {snippet}", callback_data=f"w_view_{doc.id}"),
                InlineKeyboardButton("🗑", callback_data=f"w_del_{doc.id}"),
            ])
        keyboard.append([InlineKeyboardButton("🔙 Back", callback_data="back_menu")])
        await query.edit_message_text("📋 **Configured Welcome Messages:**", reply_markup=InlineKeyboardMarkup(keyboard), parse_mode="Markdown")

    elif data.startswith("w_view_"):
        doc_id = data.replace("w_view_", "")
        doc = db.collection("welcome_messages").document(doc_id).get()
        if doc.exists:
            await send_rich_message(context.bot, query.from_user.id, doc.to_dict(), query.from_user.first_name)
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("➕ Add URL Button", callback_data=f"w_addbtn_{doc_id}")],
                [InlineKeyboardButton("🗑 Delete", callback_data=f"w_del_{doc_id}")],
                [InlineKeyboardButton("🔙 Back", callback_data="w_list")],
            ])
            await context.bot.send_message(query.from_user.id, "ऊपर इस मैसेज का प्रीव्यू है:", reply_markup=kb)

    elif data.startswith("w_addbtn_"):
        doc_id = data.replace("w_addbtn_", "")
        context.user_data["mode"] = "w_add_btn"
        context.user_data["target_doc"] = doc_id
        await context.bot.send_message(
            query.from_user.id,
            "बटन इस फॉर्मेट में भेजें:\n`Button Name | https://example.com`",
            parse_mode="Markdown",
        )

    elif data.startswith("w_del_"):
        doc_id = data.replace("w_del_", "")
        db.collection("welcome_messages").document(doc_id).delete()
        await query.edit_message_text(
            "✅ Welcome Message डिलीट कर दिया गया।",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="w_list")]]),
        )

    elif data == "w_preview":
        docs = list(db.collection("welcome_messages").order_by("order").stream())
        if not docs:
            await context.bot.send_message(query.from_user.id, "कोई Welcome Message नहीं है।")
            return
        for doc in docs:
            await send_rich_message(context.bot, query.from_user.id, doc.to_dict(), query.from_user.first_name)
        await context.bot.send_message(query.from_user.id, "✅ प्रीव्यू पूरा हुआ।", reply_markup=get_admin_menu())

    elif data in ("b_left_start", "b_all_start"):
        context.user_data.clear()
        context.user_data["mode"] = "b_compose"
        context.user_data["b_target"] = "left" if data == "b_left_start" else "all"
        target_label = "चैनल छोड़ चुके मेंबर्स" if data == "b_left_start" else "सभी मेंबर्स"
        await query.edit_message_text(
            f"📢 **{target_label} के लिए Broadcast मैसेज भेजें**:",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Cancel", callback_data="back_menu")]]),
            parse_mode="Markdown",
        )

    elif data == "b_add_btn":
        context.user_data["mode"] = "b_add_btn"
        await context.bot.send_message(
            query.from_user.id,
            "बटन इस फॉर्मेट में भेजें:\n`Button Name | https://example.com`",
            parse_mode="Markdown",
        )

    elif data == "b_preview":
        draft = context.user_data.get("b_draft")
        if not draft:
            await context.bot.send_message(query.from_user.id, "कोई ड्राफ्ट नहीं मिला।")
            return
        await send_rich_message(context.bot, query.from_user.id, draft, query.from_user.first_name)
        await show_broadcast_controls(context.bot, query.from_user.id, context.user_data.get("b_target", "left"))

    elif data == "b_edit":
        context.user_data["mode"] = "b_compose"
        await context.bot.send_message(query.from_user.id, "✏️ नया Broadcast मैसेज भेजें:")

    elif data == "b_clear":
        context.user_data.clear()
        await query.edit_message_text("🗑 ड्राफ्ट क्लियर कर दिया गया।", reply_markup=get_admin_menu())

    elif data == "b_send_now":
        draft = context.user_data.get("b_draft")
        target = context.user_data.get("b_target", "left")
        if not draft:
            await query.edit_message_text("कोई ड्राफ्ट नहीं है।", reply_markup=get_admin_menu())
            return
        await query.edit_message_text("🚀 Broadcast भेजा जा रहा है...")
        col_name = "left_members" if target == "left" else "members"
        users = list(db.collection(col_name).stream())
        sent, failed = 0, 0
        for u in users:
            ud = u.to_dict()
            uid = ud.get("user_id")
            if not uid:
                continue
            try:
                await send_rich_message(context.bot, uid, draft, ud.get("first_name", "Friend"))
                sent += 1
                await asyncio.sleep(0.05)
            except Exception:
                failed += 1
        context.user_data.clear()
        await context.bot.send_message(
            query.from_user.id,
            f"✅ **Broadcast Complete!**\nSent: `{sent}` | Failed: `{failed}`",
            reply_markup=get_admin_menu(),
            parse_mode="Markdown",
        )

    elif data == "stats":
        total = len(list(db.collection("members").stream()))
        left = len(list(db.collection("left_members").stream()))
        w_count = len(list(db.collection("welcome_messages").stream()))
        await query.edit_message_text(
            f"📊 **Bot Stats**\n\n"
            f"👥 Total Tracked Users: `{total}`\n"
            f"🚪 Left Channel Members: `{left}`\n"
            f"👋 Active Welcome Messages: `{w_count}`",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="back_menu")]]),
            parse_mode="Markdown",
        )

async def show_broadcast_controls(bot, chat_id, target):
    label = "Left Users" if target == "left" else "All Users"
    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("➕ Add URL Buttons", callback_data="b_add_btn"),
            InlineKeyboardButton("👁 Preview", callback_data="b_preview"),
        ],
        [
            InlineKeyboardButton("✏️ Edit Msg", callback_data="b_edit"),
            InlineKeyboardButton("🗑 Delete/Clear", callback_data="b_clear"),
        ],
        [InlineKeyboardButton(f"🚀 SEND NOW ({label})", callback_data="b_send_now")],
    ])
    await bot.send_message(chat_id, "Broadcast ड्राफ्ट तैयार है। नीचे से कंट्रोल करें:", reply_markup=kb)

# ================= MESSAGE HANDLER =================
async def message_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_admin(user.id):
        return
    mode = context.user_data.get("mode")
    if not mode:
        return
    msg = update.message

    def extract_msg_data(m):
        if m.photo:
            return {
                "media_type": "photo",
                "file_id": m.photo[-1].file_id,
                "text": m.caption or "",
                "entities": serialize_entities(m.caption_entities),
                "buttons": [],
            }
        if m.video:
            return {
                "media_type": "video",
                "file_id": m.video.file_id,
                "text": m.caption or "",
                "entities": serialize_entities(m.caption_entities),
                "buttons": [],
            }
        return {
            "media_type": "text",
            "file_id": None,
            "text": m.text or "",
            "entities": serialize_entities(m.entities),
            "buttons": [],
        }

    if mode == "w_add_msg":
        data = extract_msg_data(msg)
        existing = list(db.collection("welcome_messages").stream())
        data["order"] = len(existing) + 1
        ref = db.collection("welcome_messages").document()
        ref.set(data)
        context.user_data.clear()
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("➕ Add URL Button", callback_data=f"w_addbtn_{ref.id}")],
            [InlineKeyboardButton("👁 Preview", callback_data=f"w_view_{ref.id}")],
            [InlineKeyboardButton("🔙 Admin Menu", callback_data="back_menu")],
        ])
        await msg.reply_text("✅ Welcome Message सेव हो गया!", reply_markup=kb)

    elif mode == "w_add_btn":
        doc_id = context.user_data.get("target_doc")
        new_btns = []
        for line in (msg.text or "").splitlines():
            if "|" in line:
                name, url = line.split("|", 1)
                new_btns.append({"text": name.strip(), "url": url.strip()})
        if new_btns and doc_id:
            doc_ref = db.collection("welcome_messages").document(doc_id)
            doc = doc_ref.get()
            if doc.exists:
                old_btns = doc.to_dict().get("buttons", [])
                doc_ref.update({"buttons": old_btns + new_btns})
                await msg.reply_text(f"✅ {len(new_btns)} बटन जोड़े गए!", reply_markup=get_admin_menu())
        context.user_data.clear()

    elif mode == "b_compose":
        context.user_data["b_draft"] = extract_msg_data(msg)
        context.user_data["mode"] = None
        await show_broadcast_controls(context.bot, user.id, context.user_data.get("b_target", "left"))

    elif mode == "b_add_btn":
        draft = context.user_data.get("b_draft")
        if draft:
            for line in (msg.text or "").splitlines():
                if "|" in line:
                    name, url = line.split("|", 1)
                    draft.setdefault("buttons", []).append({"text": name.strip(), "url": url.strip()})
            context.user_data["b_draft"] = draft
            context.user_data["mode"] = None
            await msg.reply_text("✅ बटन जोड़े गए!")
            await show_broadcast_controls(context.bot, user.id, context.user_data.get("b_target", "left"))

# ================= MAIN =================
def main():
    Thread(target=run_flask, daemon=True).start()

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("admin", admin_cmd))
    app.add_handler(CommandHandler("addadmin", addadmin_cmd))
    app.add_handler(CallbackQueryHandler(button_handler))
    app.add_handler(ChatMemberHandler(track_chat_member, ChatMemberHandler.CHAT_MEMBER))
    app.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, message_handler))

    logger.info("Bot started successfully!")
    app.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == "__main__":
    main()
