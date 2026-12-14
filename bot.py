"""
Telegram guruhlar uchun Himoyachi (Anti-Spam / Moderator) bot.

Kutubxona: aiogram 3.x  (+ aiohttp — Render uchun kichik veb-server)

Environment Variables (Render -> Environment bo'limida kiritiladi):
    BOT_TOKEN  — BotFather bergan token
    ADMIN_ID   — Bot egasining Telegram ID raqami
    PORT       — Render o'zi beradi (qo'lda kiritish shart emas)
"""

import asyncio
import logging
import os
import re
import time

from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatMemberStatus, ChatType, ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.types import ChatPermissions, Message

# ----------------------------------------------------------------------------
# SOZLAMALAR
# ----------------------------------------------------------------------------
BOT_TOKEN = os.environ.get("BOT_TOKEN")
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0") or 0)
PORT = int(os.environ.get("PORT", "10000"))

# Taqiqlangan so'zlar ro'yxati — o'zingizga kerakli so'zlarni qo'shing.
# Kichik harfda yozing. So'z boshidan moslik tekshiriladi (qo'shimchalar bilan ham ushlaydi).
BAD_WORDS = [
    "ahmoq",
    "tentak",
    "iflos",
    "haromi",
    "jalab",
    "dalbayob",
    "yaramas",
    # "...",  # o'zingizning so'zlaringizni shu yerga qo'shing
]

WARN_DELETE_AFTER = 10   # ogohlantirish xabari necha soniyadan keyin o'chadi
MUTE_HOURS = 1           # /mute necha soatga

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
log = logging.getLogger("moderator-bot")

router = Router()
# Faqat guruh va superguruhlarda ishlasin
router.message.filter(F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}))
router.edited_message.filter(F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}))

# ----------------------------------------------------------------------------
# YORDAMCHI FUNKSIYALAR
# ----------------------------------------------------------------------------
GROUP_ANON_BOT_ID = 1087968824  # "Anonim admin" sifatida yozganda Telegram shu ID ni beradi

_admin_cache: dict[tuple[int, int], tuple[float, bool]] = {}
_bg_tasks: set[asyncio.Task] = set()


def normalize(text: str) -> str:
    """Matnni kichik harfga o'tkazadi va o'zbekcha apostroflarni bir xillashtiradi."""
    text = text.lower()
    for ch in ("ʻ", "ʼ", "’", "‘", "`", "´"):
        text = text.replace(ch, "'")
    return text


# Taqiqlangan so'zlar uchun regex (bir marta tuziladi)
_BAD_RE = (
    re.compile(
        r"(?<!\w)(?:" + "|".join(re.escape(normalize(w)) for w in BAD_WORDS) + r")",
        re.IGNORECASE,
    )
    if BAD_WORDS
    else None
)

URL_RE = re.compile(
    r"(https?://|www\.|t\.me/|telegram\.me/|telegram\.dog/|tg://)", re.IGNORECASE
)
USERNAME_RE = re.compile(r"(?<!\w)@[A-Za-z][A-Za-z0-9_]{3,31}")
DOMAIN_RE = re.compile(
    r"\b[a-z0-9-]+\.(?:com|net|org|uz|ru|me|io|xyz|info|biz|link|site|online|"
    r"top|club|cc|tv|ly|gg|app|dev|co|shop|store)\b",
    re.IGNORECASE,
)


def contains_link(message: Message) -> bool:
    """Xabarda havola, t.me, @username yoki domen bormi?"""
    text = message.text or message.caption or ""
    entities = message.entities or message.caption_entities or []

    for ent in entities:
        if ent.type in ("url", "text_link", "mention"):
            return True

    return bool(URL_RE.search(text) or USERNAME_RE.search(text) or DOMAIN_RE.search(text))


def contains_bad_word(message: Message) -> bool:
    if _BAD_RE is None:
        return False
    text = normalize(message.text or message.caption or "")
    return bool(_BAD_RE.search(text))


async def is_admin_user(bot: Bot, chat_id: int, user_id: int) -> bool:
    """Foydalanuvchi guruh admini (yoki bot egasi) ekanini tekshiradi (60 soniya keshlanadi)."""
    if user_id == ADMIN_ID or user_id == GROUP_ANON_BOT_ID:
        return True

    key = (chat_id, user_id)
    cached = _admin_cache.get(key)
    if cached and time.monotonic() - cached[0] < 60:
        return cached[1]

    try:
        member = await bot.get_chat_member(chat_id, user_id)
        result = member.status in (ChatMemberStatus.CREATOR, ChatMemberStatus.ADMINISTRATOR)
    except TelegramAPIError:
        result = False

    _admin_cache[key] = (time.monotonic(), result)
    return result


async def sender_is_admin(message: Message) -> bool:
    # Guruh nomidan (anonim admin) yoki kanal nomidan yozilgan xabar
    if message.sender_chat and message.sender_chat.id == message.chat.id:
        return True
    if message.from_user is None:
        return False
    return await is_admin_user(message.bot, message.chat.id, message.from_user.id)


async def safe_delete(message: Message) -> None:
    try:
        await message.delete()
    except TelegramAPIError as e:
        log.warning("Xabarni o'chirib bo'lmadi: %s (botga 'Xabarlarni o'chirish' huquqi bering)", e)


async def _delete_later(message: Message, delay: int) -> None:
    await asyncio.sleep(delay)
    await safe_delete(message)


async def temp_reply(message: Message, text: str, delay: int = WARN_DELETE_AFTER) -> None:
    """Xabar yuboradi va bir necha soniyadan keyin o'zi o'chadi (guruh toza qolishi uchun)."""
    try:
        sent = await message.answer(text)
    except TelegramAPIError as e:
        log.warning("Xabar yuborib bo'lmadi: %s", e)
        return
    task = asyncio.create_task(_delete_later(sent, delay))
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)


def mention(user) -> str:
    name = (user.full_name or "Foydalanuvchi").replace("<", "&lt;").replace(">", "&gt;")
    return f'<a href="tg://user?id={user.id}">{name}</a>'


# ----------------------------------------------------------------------------
# 2. KIRDI-CHIQDI TIZIM XABARLARINI O'CHIRISH
# ----------------------------------------------------------------------------
@router.message(F.new_chat_members | F.left_chat_member)
async def remove_service_messages(message: Message) -> None:
    await safe_delete(message)


# ----------------------------------------------------------------------------
# 4. ADMIN BUYRUQLARI: /ban, /mute, /unmute  (xabarga reply qilib yoziladi)
# ----------------------------------------------------------------------------
async def _prepare_admin_command(message: Message):
    """Buyruqni tekshiradi. Hammasi joyida bo'lsa — (nishon foydalanuvchi) qaytaradi."""
    # Buyruq xabarining o'zi har holda o'chiriladi
    if not await sender_is_admin(message):
        await safe_delete(message)
        return None

    reply = message.reply_to_message
    if reply is None or reply.from_user is None:
        await safe_delete(message)
        await temp_reply(message, "⚠️ Buyruqni kerakli foydalanuvchi xabariga <b>reply</b> qilib yozing.")
        return None

    target = reply.from_user
    if target.id == message.bot.id:
        await safe_delete(message)
        return None

    if await is_admin_user(message.bot, message.chat.id, target.id):
        await safe_delete(message)
        await temp_reply(message, "⚠️ Adminlarga nisbatan bu buyruq ishlamaydi.")
        return None

    await safe_delete(message)
    return target


@router.message(Command("ban"))
async def cmd_ban(message: Message) -> None:
    target = await _prepare_admin_command(message)
    if target is None:
        return
    try:
        await message.bot.ban_chat_member(message.chat.id, target.id)
        await temp_reply(message, f"🚫 {mention(target)} guruhdan haydaldi.", 15)
    except TelegramAPIError as e:
        log.warning("Ban xatosi: %s", e)
        await temp_reply(message, "❌ Haydab bo'lmadi. Botga 'Foydalanuvchilarni bloklash' huquqini bering.")


@router.message(Command("mute"))
async def cmd_mute(message: Message) -> None:
    target = await _prepare_admin_command(message)
    if target is None:
        return
    try:
        await message.bot.restrict_chat_member(
            chat_id=message.chat.id,
            user_id=target.id,
            permissions=ChatPermissions(can_send_messages=False),
            until_date=timedelta_hours(MUTE_HOURS),
        )
        await temp_reply(
            message, f"🔇 {mention(target)} {MUTE_HOURS} soatga yozishdan cheklandi.", 15
        )
    except TelegramAPIError as e:
        log.warning("Mute xatosi: %s", e)
        await temp_reply(message, "❌ Cheklab bo'lmadi. Botga 'Foydalanuvchilarni cheklash' huquqini bering.")


@router.message(Command("unmute"))
async def cmd_unmute(message: Message) -> None:
    target = await _prepare_admin_command(message)
    if target is None:
        return
    try:
        await message.bot.restrict_chat_member(
            chat_id=message.chat.id,
            user_id=target.id,
            permissions=ChatPermissions(
                can_send_messages=True,
                can_send_audios=True,
                can_send_documents=True,
                can_send_photos=True,
                can_send_videos=True,
                can_send_video_notes=True,
                can_send_voice_notes=True,
                can_send_polls=True,
                can_send_other_messages=True,
                can_add_web_page_previews=True,
                can_invite_users=True,
            ),
        )
        await temp_reply(message, f"🔊 {mention(target)} uchun cheklov olib tashlandi.", 15)
    except TelegramAPIError as e:
        log.warning("Unmute xatosi: %s", e)
        await temp_reply(message, "❌ Cheklovni olib bo'lmadi.")


def timedelta_hours(hours: int):
    from datetime import timedelta
    return timedelta(hours=hours)


# ----------------------------------------------------------------------------
# 1 va 3. HAVOLA / REKLAMA VA TAQIQLANGAN SO'ZLAR FILTRI
# ----------------------------------------------------------------------------
@router.message(F.text | F.caption)
@router.edited_message(F.text | F.caption)
async def moderate(message: Message) -> None:
    # Bog'langan kanaldan avtomatik forward qilingan postlarga tegmaymiz
    if message.is_automatic_forward:
        return

    # Adminlarga tegilmaydi
    if await sender_is_admin(message):
        return

    user = message.from_user

    if contains_link(message):
        await safe_delete(message)
        if user:
            await temp_reply(
                message,
                f"⚠️ {mention(user)}, guruhda havola va reklama yuborish taqiqlangan!",
            )
        return

    if contains_bad_word(message):
        await safe_delete(message)
        if user:
            await temp_reply(
                message,
                f"⚠️ {mention(user)}, iltimos, so'kinmang va odob saqlang!",
            )
        return


# ----------------------------------------------------------------------------
# RENDER UCHUN VEB-SERVER
# ----------------------------------------------------------------------------
async def handle_root(request: web.Request) -> web.Response:
    return web.Response(text="Bot ishlamoqda!")


async def handle_health(request: web.Request) -> web.Response:
    return web.Response(text="OK")


async def start_web_server() -> web.AppRunner:
    app = web.Application()
    app.router.add_get("/", handle_root)
    app.router.add_get("/health", handle_health)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    log.info("Veb-server %s portda ishga tushdi", PORT)
    return runner


# ----------------------------------------------------------------------------
# ASOSIY ISHGA TUSHIRISH
# ----------------------------------------------------------------------------
async def main() -> None:
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN environment variable topilmadi!")

    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(router)

    runner = await start_web_server()

    try:
        await bot.delete_webhook(drop_pending_updates=True)

        if ADMIN_ID:
            try:
                await bot.send_message(ADMIN_ID, "✅ Himoyachi bot ishga tushdi.")
            except TelegramAPIError:
                log.info("Adminga xabar yuborilmadi (botga avval /start bosing).")

        log.info("Bot polling rejimida ishga tushdi")
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        await runner.cleanup()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
