"""
Telegram Join Manager
- Auto-approves join requests in configured channels
- Attempts an immediate welcome DM using Telegram's temporary user_chat_id
- Admin commands for welcome text/media/buttons/channels/broadcast
- aiohttp webhook server for Render Web Service
"""

import asyncio
import hashlib
import logging
import os
import re
import sqlite3
from contextlib import closing
from urllib.parse import urlparse

from aiohttp import web
from aiogram import Bot, Dispatcher, Router, types
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application

# -------------------- Configuration --------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
log = logging.getLogger("telegram-join-manager")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID_RAW = os.getenv("ADMIN_ID", "").strip()
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()
WELCOME_DEFAULT = os.getenv(
    "WELCOME_MESSAGE",
    "Hello {first_name}! Your join request for {chat_title} has been approved. Welcome!",
)
PORT = int(os.getenv("PORT", "10000"))

# Render Free filesystem is temporary. Set DB_PATH to a persistent mounted
# disk path if you later attach one. The default is intentionally explicit.
DB_PATH = os.getenv("DB_PATH", "/tmp/join_manager.sqlite3")

if not BOT_TOKEN:
    raise RuntimeError("Missing BOT_TOKEN environment variable.")
if not ADMIN_ID_RAW.isdigit():
    raise RuntimeError("ADMIN_ID must be your numeric Telegram user ID.")
if not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", WEBHOOK_SECRET):
    # Missing or invalid: derive a stable private secret from the bot token.
    WEBHOOK_SECRET = hashlib.sha256(f"webhook:{BOT_TOKEN}".encode()).hexdigest()
    log.info("Using a webhook secret generated from BOT_TOKEN.")

ADMIN_ID = int(ADMIN_ID_RAW)
WEBHOOK_PATH = "/telegram/webhook"

dp = Dispatcher()
router = Router()
dp.include_router(router)


# -------------------- Database --------------------

def db_connect():
    connection = sqlite3.connect(DB_PATH, timeout=30)
    connection.row_factory = sqlite3.Row
    return connection


def init_db():
    db_dir = os.path.dirname(DB_PATH)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)

    with closing(db_connect()) as con:
        con.execute("PRAGMA journal_mode=WAL")
        con.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                full_name TEXT,
                started_bot INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS buttons (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                label TEXT NOT NULL,
                url TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS channels (
                chat_id INTEGER PRIMARY KEY,
                title TEXT
            );
            """
        )

        # Safe migration for an earlier database made by version 1.
        columns = {
            row["name"]
            for row in con.execute("PRAGMA table_info(users)").fetchall()
        }
        if "started_bot" not in columns:
            con.execute(
                "ALTER TABLE users ADD COLUMN started_bot INTEGER NOT NULL DEFAULT 0"
            )
        if "created_at" not in columns:
            con.execute("ALTER TABLE users ADD COLUMN created_at TEXT")

        con.execute(
            "INSERT OR IGNORE INTO settings(key, value) VALUES('welcome', ?)",
            (WELCOME_DEFAULT,),
        )
        con.commit()


def get_setting(key, default=""):
    with closing(db_connect()) as con:
        row = con.execute(
            "SELECT value FROM settings WHERE key = ?", (key,)
        ).fetchone()
        return row["value"] if row else default


def set_setting(key, value):
    with closing(db_connect()) as con:
        con.execute(
            """
            INSERT INTO settings(key, value) VALUES(?, ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value
            """,
            (key, value),
        )
        con.commit()


def save_user(user: types.User, started_bot=False):
    with closing(db_connect()) as con:
        con.execute(
            """
            INSERT INTO users(user_id, username, full_name, started_bot)
            VALUES(?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username=excluded.username,
                full_name=excluded.full_name,
                started_bot=MAX(users.started_bot, excluded.started_bot)
            """,
            (
                user.id,
                user.username,
                user.full_name,
                1 if started_bot else 0,
            ),
        )
        con.commit()


def get_buttons():
    with closing(db_connect()) as con:
        return con.execute(
            "SELECT id, label, url FROM buttons ORDER BY id"
        ).fetchall()


def build_keyboard():
    records = get_buttons()
    if not records:
        return None

    # Two URL buttons per row; keep the total within a sensible Telegram limit.
    rows = []
    for start in range(0, min(len(records), 20), 2):
        row = [
            InlineKeyboardButton(text=item["label"], url=item["url"])
            for item in records[start : start + 2]
        ]
        rows.append(row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def channel_is_enabled(chat_id):
    with closing(db_connect()) as con:
        count = con.execute(
            "SELECT COUNT(*) AS total FROM channels"
        ).fetchone()["total"]
        if count == 0:
            return True
        return con.execute(
            "SELECT 1 FROM channels WHERE chat_id = ?", (chat_id,)
        ).fetchone() is not None


# -------------------- Helpers --------------------

async def require_admin(message: types.Message) -> bool:
    if not message.from_user or message.from_user.id != ADMIN_ID:
        await message.answer("You are not authorised to use this command.")
        return False
    return True


def render_welcome(user: types.User, chat: types.Chat) -> str:
    message = get_setting("welcome", WELCOME_DEFAULT)
    values = {
        "{first_name}": user.first_name or "",
        "{last_name}": user.last_name or "",
        "{full_name}": user.full_name or "",
        "{username}": f"@{user.username}" if user.username else "",
        "{user_id}": str(user.id),
        "{chat_title}": chat.title or "",
        "{chat_id}": str(chat.id),
    }
    for placeholder, value in values.items():
        message = message.replace(placeholder, value)
    return message


async def deliver_welcome(bot: Bot, private_chat_id: int, user: types.User, chat: types.Chat):
    text = render_welcome(user, chat)
    keyboard = build_keyboard()
    media_type = get_setting("media_type")
    media_id = get_setting("media_id")

    # Telegram media captions are limited to 1024 characters.
    # If text is longer, send media without caption, then a separate text message.
    if media_type == "photo" and media_id:
        if len(text) <= 1024:
            await bot.send_photo(
                private_chat_id, media_id, caption=text, reply_markup=keyboard
            )
        else:
            await bot.send_photo(private_chat_id, media_id)
            await bot.send_message(private_chat_id, text, reply_markup=keyboard)
    elif media_type == "video" and media_id:
        if len(text) <= 1024:
            await bot.send_video(
                private_chat_id, media_id, caption=text, reply_markup=keyboard
            )
        else:
            await bot.send_video(private_chat_id, media_id)
            await bot.send_message(private_chat_id, text, reply_markup=keyboard)
    else:
        await bot.send_message(private_chat_id, text, reply_markup=keyboard)


# -------------------- Join request handler --------------------

@router.chat_join_request()
async def handle_join_request(request: types.ChatJoinRequest, bot: Bot):
    user = request.from_user
    chat = request.chat

    if not channel_is_enabled(chat.id):
        log.info("Ignoring request from non-configured chat %s", chat.id)
        return

    save_user(user, started_bot=False)

    # Telegram permits this temporary user_chat_id for a limited period
    # after a join request, subject to Telegram's conditions.
    private_chat_id = request.user_chat_id or user.id

    try:
        await deliver_welcome(bot, private_chat_id, user, chat)
        log.info("Welcome DM sent to user %s", user.id)
    except TelegramAPIError as exc:
        # Do not block approval just because the welcome DM failed.
        log.warning("Welcome DM failed for user %s: %s", user.id, exc)

    try:
        await request.approve()
        log.info("Approved user %s in chat %s", user.id, chat.id)
    except TelegramAPIError:
        log.exception("Approval failed for user %s in chat %s", user.id, chat.id)


# -------------------- User commands --------------------

@router.message(Command("start"))
async def start_command(message: types.Message):
    if message.from_user:
        save_user(message.from_user, started_bot=True)
    await message.answer(
        "The bot is running.\n"
        "If you are the administrator, send /panel to manage it."
    )


# -------------------- Admin commands --------------------

@router.message(Command("panel"))
async def panel_command(message: types.Message):
    if not await require_admin(message):
        return

    await message.answer(
        "ADMIN PANEL\n\n"
        "/setwelcome TEXT — change welcome text\n"
        "Reply to a photo/video with /setmedia — set welcome media\n"
        "/clearmedia — remove welcome media\n"
        "/addbutton Label | https://example.com — add URL button\n"
        "/buttons — list buttons\n"
        "/removebutton ID — remove a button\n"
        "/addchannel -1001234567890 — enable a channel\n"
        "/removechannel -1001234567890 — remove a channel\n"
        "/channels — list enabled channels\n"
        "/stats — show statistics\n"
        "/broadcast TEXT — broadcast text to users who started the bot\n"
        "Reply to a message with /broadcast to copy it to those users\n\n"
        "Welcome placeholders:\n"
        "{first_name}, {last_name}, {full_name}, {username}, "
        "{user_id}, {chat_title}, {chat_id}"
    )


@router.message(Command("setwelcome"))
async def set_welcome_command(message: types.Message):
    if not await require_admin(message):
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await message.answer("Usage: /setwelcome Your welcome message")
        return
    set_setting("welcome", parts[1])
    await message.answer("Welcome message updated.")


@router.message(Command("setmedia"))
async def set_media_command(message: types.Message):
    if not await require_admin(message):
        return
    replied = message.reply_to_message
    if not replied:
        await message.answer("Reply to a photo or video with /setmedia.")
        return

    if replied.photo:
        media_type, file_id = "photo", replied.photo[-1].file_id
    elif replied.video:
        media_type, file_id = "video", replied.video.file_id
    else:
        await message.answer("Please reply to a Telegram photo or video.")
        return

    set_setting("media_type", media_type)
    set_setting("media_id", file_id)
    await message.answer(f"Welcome {media_type} saved.")


@router.message(Command("clearmedia"))
async def clear_media_command(message: types.Message):
    if not await require_admin(message):
        return
    set_setting("media_type", "")
    set_setting("media_id", "")
    await message.answer("Welcome media removed.")


@router.message(Command("addbutton"))
async def add_button_command(message: types.Message):
    if not await require_admin(message):
        return

    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2 or "|" not in parts[1]:
        await message.answer("Usage: /addbutton Button label | https://example.com")
        return

    label, url = [part.strip() for part in parts[1].split("|", 1)]
    parsed = urlparse(url)
    if (
        not label
        or parsed.scheme not in ("http", "https")
        or not parsed.netloc
        or len(label) > 64
    ):
        await message.answer(
            "Use a button label (maximum 64 characters) and a valid http:// or https:// URL."
        )
        return

    with closing(db_connect()) as con:
        total = con.execute("SELECT COUNT(*) AS n FROM buttons").fetchone()["n"]
        if total >= 20:
            await message.answer("Maximum 20 buttons reached. Remove one first.")
            return
        con.execute(
            "INSERT INTO buttons(label, url) VALUES(?, ?)", (label, url)
        )
        con.commit()

    await message.answer("URL button added.")


@router.message(Command("buttons"))
async def list_buttons_command(message: types.Message):
    if not await require_admin(message):
        return
    records = get_buttons()
    if not records:
        await message.answer("No URL buttons configured.")
        return
    await message.answer(
        "\n".join(
            f'{row["id"]}. {row["label"]} — {row["url"]}'
            for row in records
        )
    )


@router.message(Command("removebutton"))
async def remove_button_command(message: types.Message):
    if not await require_admin(message):
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Usage: /removebutton ID")
        return

    with closing(db_connect()) as con:
        cursor = con.execute(
            "DELETE FROM buttons WHERE id = ?", (int(parts[1]),)
        )
        con.commit()
    await message.answer(
        "Button removed." if cursor.rowcount else "Button ID not found."
    )


@router.message(Command("addchannel"))
async def add_channel_command(message: types.Message):
    if not await require_admin(message):
        return

    parts = (message.text or "").split(maxsplit=1)
    if len(parts) != 2:
        await message.answer("Usage: /addchannel -1001234567890")
        return
    try:
        chat_id = int(parts[1])
        chat = await message.bot.get_chat(chat_id)
        me = await message.bot.get_me()
        member = await message.bot.get_chat_member(chat_id, me.id)
    except (ValueError, TelegramAPIError):
        await message.answer(
            "I cannot access that channel. Check its ID and add this bot as an administrator."
        )
        return

    if member.status != "administrator":
        await message.answer("The bot must be an administrator in that channel.")
        return
    if not getattr(member, "can_invite_users", False):
        await message.answer(
            "The bot needs permission to invite users/manage join requests in that channel."
        )
        return

    with closing(db_connect()) as con:
        con.execute(
            "INSERT OR REPLACE INTO channels(chat_id, title) VALUES(?, ?)",
            (chat_id, chat.title or ""),
        )
        con.commit()
    await message.answer(f"Channel enabled: {chat.title or chat_id}")


@router.message(Command("removechannel"))
async def remove_channel_command(message: types.Message):
    if not await require_admin(message):
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) != 2:
        await message.answer("Usage: /removechannel -1001234567890")
        return
    try:
        chat_id = int(parts[1])
    except ValueError:
        await message.answer("Channel ID must be numeric.")
        return

    with closing(db_connect()) as con:
        cursor = con.execute(
            "DELETE FROM channels WHERE chat_id = ?", (chat_id,)
        )
        con.commit()
    await message.answer(
        "Channel removed." if cursor.rowcount else "Channel was not found."
    )


@router.message(Command("channels"))
async def list_channels_command(message: types.Message):
    if not await require_admin(message):
        return
    with closing(db_connect()) as con:
        records = con.execute(
            "SELECT chat_id, title FROM channels ORDER BY chat_id"
        ).fetchall()

    if not records:
        await message.answer(
            "No channel allowlist is configured. The bot will handle requests "
            "in any chat where it is an administrator."
        )
        return
    await message.answer(
        "\n".join(
            f'{row["title"] or "Channel"}: {row["chat_id"]}'
            for row in records
        )
    )


@router.message(Command("stats"))
async def stats_command(message: types.Message):
    if not await require_admin(message):
        return
    with closing(db_connect()) as con:
        total_users = con.execute(
            "SELECT COUNT(*) AS n FROM users"
        ).fetchone()["n"]
        bot_started_users = con.execute(
            "SELECT COUNT(*) AS n FROM users WHERE started_bot = 1"
        ).fetchone()["n"]
        total_channels = con.execute(
            "SELECT COUNT(*) AS n FROM channels"
        ).fetchone()["n"]

    await message.answer(
        f"Users seen through join requests/start: {total_users}\n"
        f"Users who started the bot (broadcast eligible): {bot_started_users}\n"
        f"Configured channels: {total_channels}"
    )


@router.message(Command("broadcast"))
async def broadcast_command(message: types.Message, bot: Bot):
    if not await require_admin(message):
        return

    parts = (message.text or "").split(maxsplit=1)
    replied = message.reply_to_message
    broadcast_text = parts[1] if len(parts) > 1 else ""

    if not replied and not broadcast_text:
        await message.answer(
            "Use /broadcast your text, or reply to a message with /broadcast."
        )
        return

    with closing(db_connect()) as con:
        user_ids = [
            row["user_id"]
            for row in con.execute(
                "SELECT user_id FROM users WHERE started_bot = 1"
            ).fetchall()
        ]

    status = await message.answer(
        f"Broadcast started for {len(user_ids)} users who started the bot."
    )
    sent = failed = 0

    for user_id in user_ids:
        try:
            if replied:
                await bot.copy_message(
                    chat_id=user_id,
                    from_chat_id=replied.chat.id,
                    message_id=replied.message_id,
                )
            else:
                await bot.send_message(user_id, broadcast_text)
            sent += 1
        except TelegramRetryAfter as exc:
            # Telegram specifies how long the client must wait before retrying.
            await asyncio.sleep(float(exc.retry_after) + 1)
            try:
                if replied:
                    await bot.copy_message(
                        chat_id=user_id,
                        from_chat_id=replied.chat.id,
                        message_id=replied.message_id,
                    )
                else:
                    await bot.send_message(user_id, broadcast_text)
                sent += 1
            except TelegramAPIError:
                failed += 1
        except TelegramAPIError:
            failed += 1

        await asyncio.sleep(0.05)

    await status.edit_text(
        f"Broadcast finished.\nSent: {sent}\nFailed: {failed}"
    )


# -------------------- Webhook / Render --------------------

async def health_check(request: web.Request):
    return web.Response(text="OK")


async def on_startup(app: web.Application):
    init_db()

    base_url = (
        os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")
        or os.getenv("WEBHOOK_BASE_URL", "").rstrip("/")
    )
    if not base_url.startswith("https://"):
        raise RuntimeError(
            "Render URL not found. Set WEBHOOK_BASE_URL to your https:// service URL."
        )

    webhook_url = base_url + WEBHOOK_PATH
    await app["bot"].set_webhook(
        url=webhook_url,
        secret_token=WEBHOOK_SECRET,
        allowed_updates=dp.resolve_used_update_types(),
        drop_pending_updates=False,
    )
    log.info("Webhook configured: %s", webhook_url)


async def on_shutdown(app: web.Application):
    # Keep the webhook registered so Telegram can wake a sleeping service.
    await app["bot"].session.close()


def create_app():
    bot = Bot(
        BOT_TOKEN,
        default=DefaultBotProperties(),
    )
    app = web.Application()
    app["bot"] = bot

    app.router.add_get("/", health_check)
    app.router.add_get("/health", health_check)

    SimpleRequestHandler(
        dispatcher=dp,
        bot=bot,
        secret_token=WEBHOOK_SECRET,
    ).register(app, path=WEBHOOK_PATH)

    setup_application(app, dp, bot=bot)
    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)
    return app


if __name__ == "__main__":
    web.run_app(create_app(), host="0.0.0.0", port=PORT)
