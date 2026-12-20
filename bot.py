import os
import re
import json
import uuid
import asyncio
import sqlite3
import tempfile
from datetime import datetime, timezone
from urllib.parse import urlparse

from aiohttp import web
from telegram import (
    Update,
    BotCommand,
    BotCommandScopeDefault,
    BotCommandScopeChat,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from telegram.ext import (
    Application,
    CommandHandler,
    ChatJoinRequestHandler,
    ChatMemberHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
PORT = int(os.getenv("PORT", "10000"))
DB_FILE = os.getenv("DB_FILE", "bot_data.db")
BACKUP_CHANNEL_ID = os.getenv("BACKUP_CHANNEL_ID", "").strip()
BACKUP_INTERVAL = 15 * 60
BACKUP_KEEP = 30

DEFAULT_WELCOME = (
    "🎉✨ WELCOME TO MY CINE SPOT ✨🎉\n\n"
    "👋 Welcome, Dear!\n\n"
    "💖 H r u? Hope you're doing great!\n\n"
    "🍿 Enjoy Your Time With My Cine Spot! ❤️"
)
START_MESSAGE = (
    "👋✨ WELCOME TO MY CINE SPOT BOT ✨\n\n"
    "🎬 EVERY UPDATE AVAILABLE HERE!\n\n"
    "🔥 Movies • Web Series • Latest Updates\n\n"
    "📢 Don't Miss Any Updates!\n\n"
    "❤️ Stay Connected With My Cine Spot!"
)

recent_requests = set()
web_runner = None
backup_task = None
status_task = None
awaiting_broadcast = set()
BOT_STARTED_AT = None
LAST_BACKUP_AT = None
LAST_BACKUP_OK = None


def db():
    con = sqlite3.connect(DB_FILE, timeout=30)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=30000")
    return con


def init_db():
    with db() as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS chats (
                chat_id INTEGER PRIMARY KEY, name TEXT,
                joins INTEGER DEFAULT 0, leaves INTEGER DEFAULT 0
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY, value TEXT
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY, full_name TEXT,
                username TEXT, first_seen TEXT, last_seen TEXT,
                is_blocked INTEGER DEFAULT 0
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS smart_links (
                token TEXT PRIMARY KEY, url TEXT NOT NULL,
                created_at TEXT, clicks INTEGER DEFAULT 0
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS broadcasts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT, total INTEGER, sent INTEGER,
                failed INTEGER, details TEXT
            )
        """)
        con.execute(
            "INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)",
            ("welcome", DEFAULT_WELCOME),
        )
        con.execute(
            "INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)",
            ("welcome_enabled", "1"),
        )
        con.execute(
            "INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)",
            ("welcome_delete_seconds", "0"),
        )


def now_text():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def is_admin(user_id):
    return bool(ADMIN_ID) and user_id == ADMIN_ID


async def send_admin(context, message):
    if not ADMIN_ID:
        return
    try:
        await context.bot.send_message(chat_id=ADMIN_ID, text=message)
    except Exception as exc:
        print("Admin notification error:", exc)


def get_welcome():
    with db() as con:
        row = con.execute(
            "SELECT value FROM settings WHERE key='welcome'"
        ).fetchone()
    return row[0] if row else DEFAULT_WELCOME


def save_welcome(message):
    with db() as con:
        con.execute(
            "INSERT OR REPLACE INTO settings(key,value) VALUES('welcome',?)",
            (message,),
        )



def get_setting(key, default=""):
    with db() as con:
        row = con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def set_setting(key, value):
    with db() as con:
        con.execute(
            "INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)",
            (key, str(value)),
        )


def welcome_is_enabled():
    return get_setting("welcome_enabled", "1") == "1"


async def delete_after_delay(bot, chat_id, message_id, seconds):
    await asyncio.sleep(seconds)
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
    except Exception as exc:
        print("Welcome auto-delete error:", exc)


async def send_group_welcome(context, chat, user):
    if not welcome_is_enabled():
        return "Welcome OFF"
    try:
        sent = await context.bot.send_message(
            chat_id=chat.id,
            text=f"🎉 Welcome {user.mention_html()}!\\n\\n"
                 "❤️ நமது Group-க்கு உங்களை அன்புடன் வரவேற்கிறோம்!\\n"
                 "🍿 Enjoy & Stay Connected With My Cine Spot!",
            parse_mode="HTML",
        )
        delay = int(get_setting("welcome_delete_seconds", "0") or 0)
        if delay > 0:
            context.application.create_task(
                delete_after_delay(context.bot, chat.id, sent.message_id, delay)
            )
        return "Welcome sent" + (f"; auto-delete in {delay}s" if delay else "; auto-delete OFF")
    except Exception as exc:
        print("Group welcome error:", exc)
        return "Welcome not sent"


def update_chat(chat):
    with db() as con:
        con.execute("""
            INSERT INTO chats(chat_id,name) VALUES(?,?)
            ON CONFLICT(chat_id) DO UPDATE SET name=excluded.name
        """, (chat.id, chat.title or "Unknown"))


def count_event(chat, event):
    if event not in ("joins", "leaves"):
        return
    with db() as con:
        con.execute(
            f"UPDATE chats SET {event}={event}+1 WHERE chat_id=?",
            (chat.id,),
        )


def get_chats():
    with db() as con:
        return con.execute(
            "SELECT chat_id,name,joins,leaves FROM chats ORDER BY name"
        ).fetchall()


def user_details(user):
    username = f"@{user.username}" if user.username else "No username"
    return (
        f"Name: {user.full_name}\n"
        f"Username: {username}\n"
        f"User ID: {user.id}"
    )


def save_user(user):
    stamp = now_text()
    with db() as con:
        old = con.execute(
            "SELECT user_id FROM users WHERE user_id=?", (user.id,)
        ).fetchone()
        con.execute("""
            INSERT INTO users(user_id,full_name,username,first_seen,last_seen,is_blocked)
            VALUES(?,?,?,?,?,0)
            ON CONFLICT(user_id) DO UPDATE SET
                full_name=excluded.full_name,
                username=excluded.username,
                last_seen=excluded.last_seen,
                is_blocked=0
        """, (user.id, user.full_name, user.username or "", stamp, stamp))
    return old is None


def is_member(member):
    return member.status in ("member", "administrator", "creator") or (
        member.status == "restricted" and member.is_member
    )


def valid_http_url(value):
    try:
        parsed = urlparse(value)
        return parsed.scheme in ("http", "https") and bool(parsed.netloc)
    except Exception:
        return False


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or not update.message:
        return

    is_new = save_user(user)
    payload = context.args[0] if context.args else ""

    if is_new:
        with db() as con:
            total = con.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        await send_admin(
            context,
            "🆕 NEW BOT USER\n\n"
            f"{user_details(user)}\n\n"
            f"👥 Total Bot Users: {total}",
        )

    if payload:
        with db() as con:
            row = con.execute(
                "SELECT url FROM smart_links WHERE token=?", (payload,)
            ).fetchone()
            if row:
                con.execute(
                    "UPDATE smart_links SET clicks=clicks+1 WHERE token=?",
                    (payload,),
                )
        if row:
            await update.message.reply_text(
                "👋 Welcome to My Cine Spot!\n\n"
                "👇 நீங்கள் கேட்ட Link இதோ:\n" + row[0],
                disable_web_page_preview=False,
            )
            return

    await update.message.reply_text(START_MESSAGE)


async def setwelcome(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    message = update.message.text.partition(" ")[2].strip()
    if not message:
        await update.message.reply_text("Usage: /setwelcome Your welcome message")
        return
    save_welcome(message)
    await update.message.reply_text("✅ Group welcome message updated.")


async def welcome(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if is_admin(update.effective_user.id):
        await update.message.reply_text("📩 CURRENT WELCOME MESSAGE\n\n" + get_welcome())



async def welcome_on(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    set_setting("welcome_enabled", "1")
    await update.message.reply_text("✅ Group welcome is ON.")


async def welcome_off(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    set_setting("welcome_enabled", "0")
    await update.message.reply_text("🔕 Group welcome is OFF. Auto-approve will continue.")


async def set_welcome_delete(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    if not context.args:
        current = int(get_setting("welcome_delete_seconds", "0") or 0)
        await update.message.reply_text(
            f"Current welcome auto-delete: {current} seconds\\n"
            "Usage: /setwelcomedelete 60\\nUse 0 to disable auto-delete."
        )
        return
    try:
        seconds = int(context.args[0])
        if seconds < 0 or seconds > 86400:
            raise ValueError
    except ValueError:
        await update.message.reply_text("❌ Enter seconds from 0 to 86400. Example: /setwelcomedelete 60")
        return
    set_setting("welcome_delete_seconds", seconds)
    await update.message.reply_text(
        "✅ Welcome auto-delete OFF." if seconds == 0
        else f"✅ Welcome messages will auto-delete after {seconds} seconds."
    )


async def welcome_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    enabled = "ON" if welcome_is_enabled() else "OFF"
    delay = int(get_setting("welcome_delete_seconds", "0") or 0)
    await update.message.reply_text(
        f"📩 GROUP WELCOME SETTINGS\\n\\nWelcome: {enabled}\\n"
        f"Auto-delete: {'OFF' if delay == 0 else str(delay) + ' seconds'}"
    )


async def stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    chats = get_chats()
    with db() as con:
        users = con.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        links = con.execute("SELECT COUNT(*) FROM smart_links").fetchone()[0]
        last = con.execute(
            "SELECT created_at,total,sent,failed FROM broadcasts ORDER BY id DESC LIMIT 1"
        ).fetchone()
    result = (
        "📊 MY CINE SPOT BOT STATISTICS\n\n"
        f"👥 Bot Users: {users}\n"
        f"🔗 Smart Links: {links}\n"
        f"📢 Tracked Groups/Channels: {len(chats)}\n"
    )
    if last:
        result += (
            f"\n📨 Last Broadcast: {last[0]}\n"
            f"Total: {last[1]} | Sent: {last[2]} | Failed: {last[3]}"
        )
    await update.message.reply_text(result)


async def users_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    with db() as con:
        total = con.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        active = con.execute("SELECT COUNT(*) FROM users WHERE is_blocked=0").fetchone()[0]
        blocked = total - active
    await update.message.reply_text(
        f"👥 USER REPORT\n\nTotal: {total}\nAvailable/Not marked blocked: {active}\nBlocked/Failed earlier: {blocked}"
    )


async def link_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    original = update.message.text.partition(" ")[2].strip()
    if not valid_http_url(original):
        await update.message.reply_text(
            "❌ Valid URL அனுப்புங்கள்.\n\nExample:\n/link https://t.me/YourChannel\n/link https://whatsapp.com/channel/xxxxx"
        )
        return
    token = uuid.uuid4().hex[:12]
    with db() as con:
        con.execute(
            "INSERT INTO smart_links(token,url,created_at) VALUES(?,?,?)",
            (token, original, now_text()),
        )
    me = await context.bot.get_me()
    smart = f"https://t.me/{me.username}?start={token}"
    await update.message.reply_text(
        "✅ SMART LINK CREATED\n\n"
        f"Original: {original}\n\n"
        f"Share this link:\n{smart}",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("📋 OPEN / SHARE SMART LINK", url=smart)]
        ]),
        disable_web_page_preview=True,
    )


async def links_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    with db() as con:
        rows = con.execute(
            "SELECT token,url,clicks FROM smart_links ORDER BY created_at DESC LIMIT 30"
        ).fetchall()
    if not rows:
        await update.message.reply_text("No Smart Links created yet.")
        return
    me = await context.bot.get_me()
    lines = ["🔗 SMART LINK REPORT\n"]
    for token, url, clicks in rows:
        lines.append(
            f"• {url}\nhttps://t.me/{me.username}?start={token}\nClicks: {clicks}\n"
        )
    await update.message.reply_text("\n".join(lines), disable_web_page_preview=True)


async def broadcast_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    awaiting_broadcast.add(update.effective_user.id)
    await update.message.reply_text(
        "📢 Broadcast mode ready.\n\n"
        "இப்போது அனுப்ப வேண்டிய Text / Photo / Video / Document-ஐ அனுப்புங்கள்.\n"
        "Cancel செய்ய /cancel அனுப்புங்கள்."
    )


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    awaiting_broadcast.discard(update.effective_user.id)
    await update.message.reply_text("❎ Cancelled.")


async def receive_broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or not is_admin(user.id) or user.id not in awaiting_broadcast:
        return
    if not update.effective_message:
        return

    awaiting_broadcast.discard(user.id)
    message = update.effective_message
    with db() as con:
        targets = [
            row[0] for row in con.execute(
                "SELECT user_id FROM users WHERE is_blocked=0"
            ).fetchall()
        ]

    total = len(targets)
    sent = 0
    failed = 0
    blocked_ids = []
    status = await message.reply_text(
        f"⏳ BROADCAST STARTED\n\nTotal users: {total}\nSent: 0\nFailed: 0"
    )

    for index, target in enumerate(targets, start=1):
        try:
            await context.bot.copy_message(
                chat_id=target,
                from_chat_id=message.chat_id,
                message_id=message.message_id,
            )
            sent += 1
        except Exception as exc:
            failed += 1
            err = str(exc).lower()
            if "blocked" in err or "chat not found" in err or "deactivated" in err:
                blocked_ids.append(target)
        # Conservative pacing for Telegram rate limits.
        await asyncio.sleep(0.05)
        if index % 50 == 0 or index == total:
            try:
                await status.edit_text(
                    f"⏳ BROADCAST IN PROGRESS\n\n"
                    f"Total: {total}\nSent: {sent}\nFailed: {failed}\n"
                    f"Progress: {index}/{total}"
                )
            except Exception:
                pass

    if blocked_ids:
        with db() as con:
            con.executemany(
                "UPDATE users SET is_blocked=1 WHERE user_id=?",
                [(uid,) for uid in blocked_ids],
            )
    with db() as con:
        con.execute(
            "INSERT INTO broadcasts(created_at,total,sent,failed,details) VALUES(?,?,?,?,?)",
            (now_text(), total, sent, failed, json.dumps(blocked_ids)),
        )

    await status.edit_text(
        "✅ BROADCAST COMPLETED\n\n"
        f"👥 Total Users: {total}\n"
        f"✅ Successfully Sent: {sent}\n"
        f"❌ Failed: {failed}\n"
        f"🚫 Blocked / Unavailable: {len(blocked_ids)}\n"
        f"📊 Success Rate: {(sent / total * 100):.1f}%" if total else
        "✅ BROADCAST COMPLETED\n\nNo users available."
    )


async def approve_request(update: Update, context: ContextTypes.DEFAULT_TYPE):
    request = update.chat_join_request
    chat = request.chat
    user = request.from_user
    update_chat(chat)
    key = (chat.id, user.id)
    recent_requests.add(key)

    try:
        await context.bot.approve_chat_join_request(chat_id=chat.id, user_id=user.id)
    except Exception as exc:
        recent_requests.discard(key)
        await send_admin(
            context,
            f"❌ JOIN APPROVAL FAILED\n\nChannel: {chat.title}\n"
            f"User ID: {user.id}\nError: {exc}",
        )
        return

    count_event(chat, "joins")
    bot = await context.bot.get_me()
    start_url = f"https://t.me/{bot.username}?start=welcome"
    if chat.type in ("group", "supergroup"):
        welcome_status = await send_group_welcome(context, chat, user)
    else:
        welcome_status = "Channel approved; share the bot Start link in channel"

    await send_admin(
        context,
        "🔔 JOIN REQUEST APPROVED\n\n"
        f"Bot: @{bot.username}\nChannel: {chat.title}\n"
        f"Channel ID: {chat.id}\n\n{user_details(user)}\n\n"
        f"Welcome: {welcome_status}",
    )


async def member_update(update: Update, context: ContextTypes.DEFAULT_TYPE):
    change = update.chat_member
    chat = change.chat
    old_member = change.old_chat_member
    new_member = change.new_chat_member
    user = new_member.user
    if user.is_bot:
        return
    update_chat(chat)
    was_member = is_member(old_member)
    now_member = is_member(new_member)
    key = (chat.id, user.id)

    if not was_member and now_member:
        if key in recent_requests:
            recent_requests.discard(key)
            return
        count_event(chat, "joins")
        bot = await context.bot.get_me()
        if chat.type in ("group", "supergroup"):
            welcome_status = await send_group_welcome(context, chat, user)
        else:
            welcome_status = "Channel member joined"
        await send_admin(
            context,
            "🔔 NEW MEMBER JOINED\n\n"
            f"Bot: @{bot.username}\nChat: {chat.title}\n"
            f"Chat ID: {chat.id}\n\n{user_details(user)}\n"
            f"Status: Joined\nWelcome: {welcome_status}",
        )
    elif was_member and not now_member:
        count_event(chat, "leaves")
        await send_admin(
            context,
            "📤 MEMBER LEFT\n\n"
            f"Chat: {chat.title}\nChat ID: {chat.id}\n\n"
            f"{user_details(user)}\nStatus: Left",
        )


def backup_channel_id():
    if not BACKUP_CHANNEL_ID:
        return None
    try:
        return int(BACKUP_CHANNEL_ID)
    except ValueError:
        return BACKUP_CHANNEL_ID


async def restore_from_pinned_backup(application):
    channel_id = backup_channel_id()
    if not channel_id:
        print("BACKUP_CHANNEL_ID not set; automatic restore skipped.")
        return False
    try:
        chat = await application.bot.get_chat(channel_id)
        pinned = chat.pinned_message
        if not pinned or not pinned.document:
            print("No pinned database backup found.")
            return False
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "bot_data_restore.db")
            tg_file = await application.bot.get_file(pinned.document.file_id)
            await tg_file.download_to_drive(path)
            # Validate SQLite before replacing current DB.
            test = sqlite3.connect(path)
            test.execute("PRAGMA integrity_check")
            test.close()
            if os.path.exists(DB_FILE):
                os.replace(DB_FILE, DB_FILE + ".pre_restore")
            os.replace(path, DB_FILE)
        print("Database restored from pinned Telegram backup.")
        return True
    except Exception as exc:
        print("Automatic restore failed:", exc)
        await send_admin(application, f"⚠️ AUTOMATIC RESTORE FAILED\n{exc}")
        return False


async def create_backup(application, notify=True):
    global LAST_BACKUP_AT, LAST_BACKUP_OK
    channel_id = backup_channel_id()
    if not channel_id:
        print("BACKUP_CHANNEL_ID not configured; backup skipped.")
        return False
    if not os.path.exists(DB_FILE):
        print("Database file not found; backup skipped.")
        return False

    try:
        with tempfile.TemporaryDirectory() as folder:
            backup_path = os.path.join(folder, "my_cine_spot_backup.db")
            # SQLite online backup captures committed data consistently.
            source = sqlite3.connect(DB_FILE, timeout=30)
            destination = sqlite3.connect(backup_path)
            source.backup(destination)
            destination.close()
            source.close()

            chat = await application.bot.get_chat(channel_id)
            pinned = chat.pinned_message
            old_ids = []
            if pinned and pinned.caption:
                match = re.search(r"MCS_BACKUP_IDS=(\[[^\]]*\])", pinned.caption)
                if match:
                    try:
                        old_ids = json.loads(match.group(1))
                    except Exception:
                        old_ids = []

            with open(backup_path, "rb") as backup_file:
                sent_msg = await application.bot.send_document(
                    chat_id=channel_id,
                    document=backup_file,
                    filename=f"mcs_backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}.db",
                    caption=f"MY CINE SPOT DATABASE BACKUP\\nCreated: {now_text()}",
                )
            ids = (old_ids + [sent_msg.message_id])[-BACKUP_KEEP:]
            try:
                await application.bot.edit_message_caption(
                    chat_id=channel_id,
                    message_id=sent_msg.message_id,
                    caption=(
                        f"MY CINE SPOT DATABASE BACKUP\\nCreated: {now_text()}\\n"
                        f"Retained backups: {len(ids)}/{BACKUP_KEEP}\\n"
                        f"MCS_BACKUP_IDS={json.dumps(ids)}"
                    ),
                )
                await application.bot.pin_chat_message(
                    chat_id=channel_id,
                    message_id=sent_msg.message_id,
                    disable_notification=True,
                )
            except Exception as exc:
                print("Could not update/pin backup document:", exc)

            # Keep only the newest 30 backup documents; manifest is separate.
            for old_id in old_ids:
                if old_id not in ids:
                    try:
                        await application.bot.delete_message(channel_id, old_id)
                    except Exception as exc:
                        print("Old backup cleanup error:", exc)

        LAST_BACKUP_AT = now_text()
        LAST_BACKUP_OK = True
        print("Telegram backup completed.")
        if notify:
            await send_admin(
                application,
                f"✅ BACKUP COMPLETED\nRetained: {len(ids)}/{BACKUP_KEEP}\n"
                f"Time: {now_text()}",
            )
        return True
    except Exception as exc:
        LAST_BACKUP_AT = now_text()
        LAST_BACKUP_OK = False
        print("Backup error:", exc)
        if notify:
            await send_admin(application, f"❌ BACKUP FAILED\n{exc}")
        return False


async def backup_loop(application):
    # First backup after startup; then every 15 minutes.
    await asyncio.sleep(10)
    await create_backup(application)
    while True:
        await asyncio.sleep(BACKUP_INTERVAL)
        await create_backup(application)


async def backup_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    await update.message.reply_text("⏳ Creating backup...")
    ok = await create_backup(context.application)
    if ok:
        await update.message.reply_text("✅ Backup completed in Telegram Backup Channel.")
    else:
        await update.message.reply_text("❌ Backup failed. Check BACKUP_CHANNEL_ID and bot permissions.")


async def restore_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    await update.message.reply_text(
        "⚠️ Restore will replace the current database with the latest pinned backup.\n"
        "Confirm with /restoreconfirm"
    )


async def restore_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    ok = await restore_from_pinned_backup(context.application)
    if ok:
        init_db()
        await update.message.reply_text("✅ Latest pinned backup restored.")
    else:
        await update.message.reply_text("❌ Restore failed. Check backup channel and pinned manifest.")


async def lastbackup(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    channel_id = backup_channel_id()
    if not channel_id:
        await update.message.reply_text("BACKUP_CHANNEL_ID is not configured.")
        return
    try:
        chat = await context.bot.get_chat(channel_id)
        pinned = chat.pinned_message
        if pinned:
            await update.message.reply_text(
                "📦 LAST BACKUP MANIFEST\n\n" + (pinned.text or pinned.caption or "Pinned backup found.")
            )
        else:
            await update.message.reply_text("No pinned backup manifest found.")
    except Exception as exc:
        await update.message.reply_text(f"Could not read backup status: {exc}")


def format_uptime():
    if not BOT_STARTED_AT:
        return "Unknown"
    seconds = max(0, int((datetime.now(timezone.utc) - BOT_STARTED_AT).total_seconds()))
    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes, _ = divmod(seconds, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes or not parts:
        parts.append(f"{minutes}m")
    return " ".join(parts)


def live_status_text():
    backup_state = "Not configured"
    if backup_channel_id():
        if LAST_BACKUP_OK is True and LAST_BACKUP_AT:
            backup_state = f"🟢 Success ({LAST_BACKUP_AT})"
        elif LAST_BACKUP_OK is False:
            backup_state = "🔴 Last backup failed"
        else:
            backup_state = "🟡 Waiting for first backup"
    return (
        "🟢 BOT LIVE STATUS\\n\\n"
        "Status: Running\\n"
        f"⏱️ Uptime: {format_uptime()}\\n"
        f"🕒 Checked: {now_text()}\\n"
        f"💾 Backup: {backup_state}\\n"
        "📡 Health endpoint: Active"
    )


async def status_loop(application):
    await send_admin(application, "🟢 BOT STARTED / RESTARTED\\n\\n" + live_status_text())
    while True:
        await asyncio.sleep(15 * 60)
        await send_admin(application, live_status_text())


async def health(request):
    return web.Response(text="My Cine Spot Bot is running!", status=200)


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    await update.message.reply_text(live_status_text())


async def post_init(application):
    global web_runner, backup_task, status_task, BOT_STARTED_AT
    BOT_STARTED_AT = datetime.now(timezone.utc)

    # Restore only when the local database is absent/empty.
    if not os.path.exists(DB_FILE) or os.path.getsize(DB_FILE) == 0:
        await restore_from_pinned_backup(application)
    init_db()

    await application.bot.set_my_commands([
        BotCommand("start", "Start My Cine Spot Bot")
    ], scope=BotCommandScopeDefault())

    if ADMIN_ID:
        await application.bot.set_my_commands([
            BotCommand("start", "Start My Cine Spot Bot"),
            BotCommand("setwelcome", "Set Group Welcome Message"),
            BotCommand("welcome", "View Welcome Message"),
            BotCommand("welcomeon", "Turn Group Welcome ON"),
            BotCommand("welcomeoff", "Turn Group Welcome OFF"),
            BotCommand("setwelcomedelete", "Set Welcome Auto-delete Seconds"),
            BotCommand("welcomestatus", "View Welcome Settings"),
            BotCommand("stats", "View Bot Statistics"),
            BotCommand("users", "View Bot Users"),
            BotCommand("link", "Convert Channel / WhatsApp URL"),
            BotCommand("links", "View Smart Links"),
            BotCommand("broadcast", "Broadcast to Bot Users"),
            BotCommand("backup", "Create Backup Now"),
            BotCommand("restore", "Restore Latest Backup"),
            BotCommand("lastbackup", "View Last Backup"),
            BotCommand("status", "View Bot Live Status"),
        ], scope=BotCommandScopeChat(chat_id=ADMIN_ID))

    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    web_runner = web.AppRunner(app)
    await web_runner.setup()
    site = web.TCPSite(web_runner, "0.0.0.0", PORT)
    await site.start()
    print("Health server started")

    status_task = asyncio.create_task(status_loop(application))
    if backup_channel_id():
        backup_task = asyncio.create_task(backup_loop(application))
    else:
        print("WARNING: Set BACKUP_CHANNEL_ID to enable Telegram backups.")


async def post_shutdown(application):
    global web_runner, backup_task, status_task
    if status_task:
        status_task.cancel()
        try:
            await status_task
        except asyncio.CancelledError:
            pass
    if backup_task:
        backup_task.cancel()
        try:
            await backup_task
        except asyncio.CancelledError:
            pass
    if web_runner:
        await web_runner.cleanup()


def main():
    if not BOT_TOKEN or not ADMIN_ID:
        raise RuntimeError("BOT_TOKEN and ADMIN_ID are required")

    init_db()
    application = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("setwelcome", setwelcome))
    application.add_handler(CommandHandler("welcome", welcome))
    application.add_handler(CommandHandler("welcomeon", welcome_on))
    application.add_handler(CommandHandler("welcomeoff", welcome_off))
    application.add_handler(CommandHandler("setwelcomedelete", set_welcome_delete))
    application.add_handler(CommandHandler("welcomestatus", welcome_status))
    application.add_handler(CommandHandler("stats", stats))
    application.add_handler(CommandHandler("users", users_command))
    application.add_handler(CommandHandler("link", link_command))
    application.add_handler(CommandHandler("links", links_command))
    application.add_handler(CommandHandler("broadcast", broadcast_command))
    application.add_handler(CommandHandler("cancel", cancel_command))
    application.add_handler(CommandHandler("backup", backup_command))
    application.add_handler(CommandHandler("restore", restore_command))
    application.add_handler(CommandHandler("restoreconfirm", restore_confirm))
    application.add_handler(CommandHandler("lastbackup", lastbackup))
    application.add_handler(CommandHandler("status", status_command))

    application.add_handler(ChatJoinRequestHandler(approve_request))
    application.add_handler(
        ChatMemberHandler(member_update, ChatMemberHandler.CHAT_MEMBER)
    )
    application.add_handler(
        MessageHandler(
            filters.ALL & ~filters.COMMAND & filters.ChatType.PRIVATE,
            receive_broadcast,
        )
    )

    print("MY CINE SPOT BOT STARTED!")
    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
