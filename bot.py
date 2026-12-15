"""
Winter Clip Bot / WerthyCap
Aiogram 3, SQLite, Telegram Stars, Render webhook.
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import random
import os
import re
import shutil
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse

from aiohttp import web
from dotenv import load_dotenv

load_dotenv()

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BotCommand, CallbackQuery, FSInputFile, InlineKeyboardButton,
    InlineKeyboardMarkup, LabeledPrice, Message, PreCheckoutQuery, Update,
)

import clipper
import database
from clipper import DownloadError, fmt_time, safe_name

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
log = logging.getLogger("werthycap")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
WEBHOOK_URL = os.getenv("WEBHOOK_URL", "").strip().rstrip("/")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()
TG_PROXY = os.getenv("TG_PROXY", "").strip() or None
COBALT_API_URL = os.getenv("COBALT_API_URL", "").strip() or None
COBALT_API_KEY = os.getenv("COBALT_API_KEY", "").strip() or None
COOKIES_FILE = os.getenv("COOKIES_FILE", "data/cookies.txt")
def parse_proxy_list(raw: str) -> list[str]:
    """Accept full proxy URLs or Webshare IP:PORT rows with shared credentials."""
    username = os.getenv("PROXY_USERNAME", "").strip()
    password = os.getenv("PROXY_PASSWORD", "").strip()
    entries = re.split(r"[\s,;]+", raw or "")
    result = []
    for entry in entries:
        value = entry.strip()
        if not value:
            continue
        if "://" not in value:
            parts = value.split(":")
            if len(parts) == 4:
                host, port, user, secret = parts
                value = f"http://{user}:{secret}@{host}:{port}"
            elif len(parts) == 2 and username and password:
                host, port = parts
                value = f"http://{username}:{password}@{host}:{port}"
            else:
                log.warning("Пропускаю прокси: укажи PROXY_USERNAME и PROXY_PASSWORD для формата IP:PORT")
                continue
        result.append(value)
    return list(dict.fromkeys(result))

PROXIES = parse_proxy_list(os.getenv("PROXY", ""))
TRY_DIRECT = os.getenv("TRY_DIRECT", "0") == "1"
CLIPS_COUNT = max(1, min(2, int(os.getenv("CLIPS_COUNT", "2"))))
CLIP_SECONDS = max(5, int(os.getenv("CLIP_SECONDS", "45")))
MAX_VIDEO_MINUTES = max(1, int(os.getenv("MAX_VIDEO_MINUTES", "180")))
MAX_PARALLEL_JOBS = max(1, int(os.getenv("MAX_PARALLEL_JOBS", "1")))
MAX_FILE_MB = 48.0
PRICE_STARS = 100  # legacy invoice payload kept for payments already in flight
PAYLOAD_UNLIMITED = "werthy_unlimited_100"
PREMIUM_TIERS = {
    50: {"tier": 1, "name": "START", "daily": "3 обработки в день", "length": 30},
    100: {"tier": 2, "name": "PRO", "daily": "10 обработок в день", "length": 45},
    200: {"tier": 3, "name": "MAX", "daily": "безлимит", "length": 60},
}
DEFAULT_FORMAT = os.getenv("CLIP_FORMAT", "blur")
if DEFAULT_FORMAT not in ("blur", "crop"):
    DEFAULT_FORMAT = "blur"

OWNER_ID = 6038097684
UNLIMITED_USER_IDS = {OWNER_ID, 9232896834}  # владелец и его друг
ALLOWED_USERS = {int(x) for x in re.findall(r"\d+", os.getenv("ALLOWED_USERS", ""))}
BASE = Path(__file__).resolve().parent
DATA = BASE / "data"
WORK = BASE / "work"
DATA.mkdir(parents=True, exist_ok=True)
WORK.mkdir(parents=True, exist_ok=True)
SETTINGS_FILE = DATA / "settings.json"
STICKERS_FILE = DATA / "stickers.json"

try:
    STICKERS = json.loads(STICKERS_FILE.read_text(encoding="utf-8"))
    if not isinstance(STICKERS, list):
        STICKERS = []
except (OSError, ValueError):
    STICKERS = []

router = Router()
job_semaphore = asyncio.Semaphore(MAX_PARALLEL_JOBS)


def is_admin(user_id: int) -> bool:
    return user_id in UNLIMITED_USER_IDS


def allowed(user_id: int) -> bool:
    return is_admin(user_id) or not ALLOWED_USERS or user_id in ALLOWED_USERS


SUBSCRIPTION_CHAT = "@WerthyCapVideos"
SUBSCRIPTION_URL = "https://t.me/WerthyCapVideos"
VIDEO_TTL_SECONDS = 10 * 60
PENDING_LINKS: dict[int, str] = {}
PENDING_LOOP_UPLOAD: set[int] = set()
PENDING_AD_UPLOAD: set[int] = set()
PENDING_LOOP_MESSAGES: dict[int, tuple[int, int]] = {}


def subscription_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📢 Подписаться на группу", url=SUBSCRIPTION_URL)],
        [InlineKeyboardButton(text="▶️ Продолжить", callback_data="subscription_continue")],
    ])


async def delete_video_later(bot: Bot, chat_id: int, message_id: int) -> None:
    await asyncio.sleep(VIDEO_TTL_SECONDS)
    try:
        await bot.delete_message(chat_id, message_id)
        log.info("Удалено видео-сообщение chat_id=%s message_id=%s по таймеру", chat_id, message_id)
    except Exception as exc:
        log.warning("Не удалось удалить видео-сообщение %s: %s", message_id, exc)


def extract_url(text: str) -> str | None:
    match = re.search(r"https?://[^\s<>]+", text or "", re.IGNORECASE)
    if not match:
        return None
    return match.group(0).rstrip(".,!?)»]}")


def load_settings() -> dict:
    try:
        data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_settings(data: dict) -> None:
    SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    SETTINGS_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def user_settings(user_id: int) -> dict:
    data = load_settings()
    value = data.get(str(user_id), {})
    if not isinstance(value, dict):
        value = {}
    return {
        "format": value.get("format", DEFAULT_FORMAT) if value.get("format") in ("blur", "crop") else DEFAULT_FORMAT,
        "length": int(value.get("length", CLIP_SECONDS)) if str(value.get("length", CLIP_SECONDS)).isdigit() else CLIP_SECONDS,
        "ad_video_file_id": value.get("ad_video_file_id"),
        "ad_video_enabled": bool(value.get("ad_video_enabled", bool(value.get("ad_video_file_id")))),
        "loop_video_file_id": value.get("loop_video_file_id"),
        "loop_overlay_enabled": bool(value.get("loop_overlay_enabled", False)),
    }


def set_user_setting(user_id: int, key: str, value) -> None:
    data = load_settings()
    current = data.setdefault(str(user_id), {})
    current[key] = value
    save_settings(data)


async def send_winter_sticker(bot: Bot, chat_id: int, mood: str = "happy") -> None:
    """Send a random sticker collected from users; use a festive fallback if empty."""
    if STICKERS:
        try:
            await bot.send_sticker(chat_id, random.choice(STICKERS))
            return
        except Exception:
            log.exception("Не удалось отправить зимний стикер")
    fallback = {"happy": "☃️", "sad": "🥶", "work": "❄️"}.get(mood, "❄️")
    await bot.send_message(chat_id, fallback)


def main_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎬 Сделать клипы", callback_data="guide"),
         InlineKeyboardButton(text="🎁 Мои бонусы", callback_data="gifts")],
        [InlineKeyboardButton(text="💎 Баланс", callback_data="balance"),
         InlineKeyboardButton(text="⚙️ Настройки", callback_data="settings")],
        [InlineKeyboardButton(text="🦌 Позвать друга", callback_data="ref"),
         InlineKeyboardButton(text="⭐ Premium", callback_data="premium")],
        [InlineKeyboardButton(text="🎡 Колесо фортуны", callback_data="fortune"),
         InlineKeyboardButton(text="ℹ️ О боте", callback_data="about")],
        [InlineKeyboardButton(text="📢 Наш канал с видео", url="https://t.me/WerthyCapVideos")],
    ])


def section_keyboard(back: str = "home", back_label: str = "⬅️ Главное меню") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=back_label, callback_data=back)]
    ])


async def show_section(query: CallbackQuery, text: str, keyboard: InlineKeyboardMarkup | None = None) -> None:
    try:
        await query.message.edit_text(text, reply_markup=keyboard or section_keyboard())
    except Exception:
        await query.message.answer(text, reply_markup=keyboard or section_keyboard())


def settings_keyboard(user_id: int) -> InlineKeyboardMarkup:
    s = user_settings(user_id)
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=("Размытый фон ✓" if s["format"] == "blur" else "Размытый фон"),
                              callback_data="format:blur"),
         InlineKeyboardButton(text=("Обрезка ✓" if s["format"] == "crop" else "Обрезка"),
                              callback_data="format:crop")],
        [InlineKeyboardButton(text=f"15 сек{' ✓' if s['length'] == 15 else ''}", callback_data="length:15"),
         InlineKeyboardButton(text=f"30 сек{' ✓' if s['length'] == 30 else ''}", callback_data="length:30"),
         InlineKeyboardButton(text=f"45 сек{' ✓' if s['length'] == 45 else ''}", callback_data="length:45"),
         InlineKeyboardButton(text=f"60 сек{' ✓' if s['length'] == 60 else ''}", callback_data="length:60")],
        [InlineKeyboardButton(text="Загрузить залипалку", callback_data="loop:upload"),
         InlineKeyboardButton(text=("Выключить залипалку" if s["loop_overlay_enabled"] else "Включить залипалку"), callback_data=("loop:off" if s["loop_overlay_enabled"] else "loop:on"))],
        [InlineKeyboardButton(text=("Залипалка включена" if s["loop_overlay_enabled"] and s["loop_video_file_id"] else "Залипалка выключена"), callback_data="loop:status")],
        [InlineKeyboardButton(text="Загрузить рекламу · 5 сек", callback_data="ad:upload"),
         InlineKeyboardButton(text=("Выключить рекламу" if s["ad_video_enabled"] else "Включить рекламу"), callback_data=("ad:off" if s["ad_video_enabled"] else "ad:on"))],
        [InlineKeyboardButton(text=("Реклама включена" if s["ad_video_file_id"] and s["ad_video_enabled"] else "Реклама выключена" if s["ad_video_file_id"] else "Реклама не загружена"), callback_data="ad:status")],
        [InlineKeyboardButton(text="⬅️ Назад в меню", callback_data="home")],
    ])


async def balance_text(user_id: int) -> str:
    u = await database.get_user(user_id)
    tier = u["premium_tier"]
    if tier >= 3:
        return "Тариф: Premium MAX.\nЗапросы не ограничены.\nДлина клипа — до 60 секунд."
    if tier == 2:
        return f"Тариф: Premium PRO.\nОсталось обработок сегодня: {u['premium_remaining']} из 10.\nДлина клипа — до 45 секунд."
    if tier == 1:
        return f"Тариф: Premium START.\nОсталось обработок сегодня: {u['premium_remaining']} из 3.\nДлина клипа — до 30 секунд."
    daily = "доступен" if u["daily_available"] else "использован"
    return (
        f"❄️ Ежедневная бесплатная обработка: {daily}\n"
        f"🎁 Бонусные запросы: {u['bonus_requests']}\n"
        "💎 Premium тарифы: 50 / 100 / 200 ⭐"
    )


def premium_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Купить START · 50 ⭐", callback_data="buy_tier:50")],
        [InlineKeyboardButton(text="Купить PRO · 100 ⭐", callback_data="buy_tier:100")],
        [InlineKeyboardButton(text="Купить MAX · 200 ⭐", callback_data="buy_tier:200")],
        [InlineKeyboardButton(text="⬅️ Главное меню", callback_data="home")],
    ])


async def send_invoice(bot: Bot, chat_id: int, user_id: int, amount: int) -> None:
    tier = PREMIUM_TIERS.get(amount)
    if not tier:
        raise ValueError("Неизвестный тариф Premium")
    await database.register_user(user_id)
    await bot.send_invoice(
        chat_id=chat_id,
        title=f"WerthyCap Premium {tier['name']}",
        description=f"{tier['daily']}; длина клипа до {tier['length']} секунд. Покупка навсегда.",
        payload=f"werthy_tier_{amount}",
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice(label=f"Premium {tier['name']}", amount=amount)],
    )


@router.message(CommandStart())
async def cmd_start(message: Message, bot: Bot):
    user_id = message.from_user.id
    if not allowed(user_id):
        await message.answer("Этот бот сейчас закрыт для твоего аккаунта.")
        return
    args = (message.text or "").split(maxsplit=1)
    referrer_id = None
    if len(args) > 1:
        m = re.fullmatch(r"ref_(\d+)", args[1].strip())
        if m:
            referrer_id = int(m.group(1))
    is_new, referral_awarded = await database.register_user(user_id, referrer_id)
    if is_admin(user_id):
        await database.set_unlimited(user_id, True)
    if referral_awarded:
        try:
            await bot.send_message(referrer_id, "Твой друг присоединился! Начислен 1 бонусный запрос.")
        except Exception:
            log.exception("Не удалось отправить уведомление пригласившему")
    await send_winter_sticker(bot, message.chat.id, "happy")
    await message.answer(
        "❄️ <b>WERTHYCAP · ЗИМНЯЯ ВИДЕОМАСТЕРСКАЯ</b>\n\n"
        "Привет! Я превращаю длинные видео в яркие клипы для TikTok, Shorts и Reels.\n\n"
        "⚠️ <b>YouTube временно не работает</b> из-за технических проблем.\n"
        "Пока принимаю ссылки с <b>Rutube</b>.\n\n"
        "🎬 <b>Отправь ссылку на видео с Rutube</b> — дальше всё сделаю сам.\n\n"
        "🎁 1 бесплатная обработка каждый день\n"
        "🌀 Своя залипалка в нижней половине первого клипа\n"
        "🦌 +1 запрос за нового приглашённого друга\n"
        "⚙️ Настройки длины и оформления\n"
        "⭐ Premium: тарифы от 50 до 200 Telegram Stars\n"
        "🎡 Колесо фортуны: шанс получить бонусную нарезку\n\n"
        "<i>Выбирай раздел меню или сразу отправляй видео!</i>",
        reply_markup=main_keyboard(),
    )


@router.message(Command("admin"))
async def cmd_admin(message: Message):
    if not message.from_user or not is_admin(message.from_user.id):
        return
    total = await database.user_count()
    await message.answer(
        "🎄 <b>АДМИН-ПАНЕЛЬ WERTHYCAP</b>\n\n"
        "👑 Твой аккаунт: вечный безлимит\n"
        f"👥 Пользователей: {total}\n\n"
        "<b>Команды:</b>\n"
        "/dop 123456789 — выдать безлимит по Telegram ID\n"
        "Или ответь командой /dop на сообщение пользователя.\n"
        "/users — количество пользователей\n"
        "/stats — статистика бота"
    )


@router.message(Command("dop"))
async def cmd_dop(message: Message):
    if not message.from_user or not is_admin(message.from_user.id):
        return
    parts = (message.text or "").split()
    target_id = None
    if message.reply_to_message and message.reply_to_message.from_user:
        target_id = message.reply_to_message.from_user.id
    elif len(parts) >= 2 and parts[1].isdigit():
        target_id = int(parts[1])
    if not target_id:
        await message.answer("Использование: /dop 123456789 или ответь /dop на сообщение пользователя.")
        return
    if target_id == OWNER_ID:
        await message.answer("У тебя уже есть вечный безлимит.")
        return
    await database.set_unlimited(target_id, True)
    await message.answer(f"🎁 Пользователю <code>{target_id}</code> выдан вечный безлимит.")


@router.message(Command("users"))
async def cmd_users(message: Message):
    if not message.from_user or not is_admin(message.from_user.id):
        return
    await message.answer(f"👥 Всего пользователей: <b>{await database.user_count()}</b>")


@router.message(Command("stats"))
async def cmd_stats(message: Message):
    if not message.from_user or not is_admin(message.from_user.id):
        return
    total = await database.user_count()
    owner = await database.get_user(OWNER_ID)
    await message.answer(
        "📊 <b>Статистика WerthyCap</b>\n\n"
        f"👥 Пользователей: {total}\n"
        f"👑 Твой безлимит: {'активен' if owner['unlimited'] else 'не активен'}"
    )


@router.message(Command("help"))
async def cmd_help(message: Message):
    await message.answer(
        "🎬 <b>КАК ПОЛЬЗОВАТЬСЯ WERTHYCAP</b>\n\n"
        "① Отправь общедоступную ссылку с YouTube, Rutube или VK Видео.\n"
        "② Дождись обработки — я покажу этапы и прогресс.\n"
        "③ Получи готовые вертикальные клипы и публикуй их!\n\n"
        "🎁 <b>Бесплатные возможности</b>\n"
        "• 1 бесплатная нарезка каждый день\n"
        "• Можно загрузить свою залипалку для первого клипа\n"
        "• +1 бонус за каждого нового приглашённого друга\n"
        "• Настройка длины и оформления клипов\n"
        "• Поддержка Rutube и VK Видео; YouTube временно недоступен\n\n"
        "Выбирай нужный раздел в меню ниже.",
        reply_markup=main_keyboard(),
    )

@router.message(Command("balance"))
async def cmd_balance(message: Message):
    if not allowed(message.from_user.id):
        return
    await message.answer(await balance_text(message.from_user.id), reply_markup=main_keyboard())


@router.message(Command("buy"))
async def cmd_buy(message: Message, bot: Bot):
    if not allowed(message.from_user.id):
        return
    await message.answer("Выбери тариф WerthyCap Premium:", reply_markup=premium_keyboard())


@router.message(Command("ref"))
async def cmd_ref(message: Message, bot: Bot):
    if not allowed(message.from_user.id):
        return
    me = await bot.get_me()
    link = f"https://t.me/{me.username}?start=ref_{message.from_user.id}"
    await message.answer(
        "Твоя пригласительная ссылка:\n"
        f"{html.escape(link)}\n\n"
        "Когда новый пользователь впервые запустит бота по этой ссылке, тебе начислится 1 запрос.",
        reply_markup=main_keyboard(),
    )


@router.message(Command("settings"))
async def cmd_settings(message: Message):
    if not allowed(message.from_user.id):
        return
    await message.answer("❄️☃️ <b>Зимние настройки клипов</b> ☃️❄️", reply_markup=settings_keyboard(message.from_user.id))


@router.pre_checkout_query()
async def on_pre_checkout(query: PreCheckoutQuery):
    legacy_ok = (query.invoice_payload == PAYLOAD_UNLIMITED and
                 query.currency == "XTR" and query.total_amount == PRICE_STARS)
    tier_ok = any(
        query.invoice_payload == f"werthy_tier_{amount}" and
        query.currency == "XTR" and query.total_amount == amount
        for amount in PREMIUM_TIERS
    )
    if not (legacy_ok or tier_ok):
        await query.answer(ok=False, error_message="Платёж не прошёл проверку. Напиши в поддержку.")
        return
    await query.answer(ok=True)


@router.message(F.successful_payment)
async def on_successful_payment(message: Message):
    payment = message.successful_payment
    if not payment:
        return
    # Поддержка старого счёта на 100 звёзд для уже купивших вечный безлимит.
    if payment.invoice_payload == PAYLOAD_UNLIMITED:
        ok = await database.activate_unlimited(
            user_id=message.from_user.id,
            charge_id=payment.telegram_payment_charge_id,
            amount=payment.total_amount,
            currency=payment.currency,
            payload=payment.invoice_payload,
        )
        await message.answer(
            "Оплата подтверждена. Старый вечный безлимит сохранён." if ok else
            "Этот платёж уже обработан. Тариф остаётся активным.",
            reply_markup=main_keyboard(),
        )
        return

    match = re.fullmatch(r"werthy_tier_(50|100|200)", payment.invoice_payload or "")
    if not match:
        await message.answer("Платёж получен, но тариф не распознан. Напиши в поддержку.")
        return
    amount = int(match.group(1))
    tier = PREMIUM_TIERS[amount]["tier"]
    ok = await database.activate_premium_tier(
        user_id=message.from_user.id,
        charge_id=payment.telegram_payment_charge_id,
        amount=payment.total_amount,
        currency=payment.currency,
        payload=payment.invoice_payload,
        tier=tier,
    )
    if ok:
        await message.answer(
            f"Оплата прошла! Тариф Premium {PREMIUM_TIERS[amount]['name']} активирован навсегда.",
            reply_markup=main_keyboard(),
        )
    else:
        await message.answer("Этот платёж уже был обработан. Тариф остаётся активным.", reply_markup=main_keyboard())


@router.callback_query(F.data == "guide")
async def cb_guide(query: CallbackQuery):
    if not allowed(query.from_user.id):
        await query.answer()
        return
    await show_section(
        query,
        "🎬 <b>СОЗДАТЬ ДВА КЛИПА</b>\n\n"
        "Отправь ссылку на общедоступное видео с Rutube или VK Видео.\n"
        "Я выберу два интересных момента, смонтирую вертикальные ролики и пришлю их сюда.\n\n"
        "Настройки длины и оформления можно изменить в разделе «Настройки».",
    )
    await query.answer()


@router.callback_query(F.data == "gifts")
async def cb_gifts(query: CallbackQuery):
    if not allowed(query.from_user.id):
        await query.answer()
        return
    user = await database.get_user(query.from_user.id)
    if user["premium_tier"] >= 3:
        status = "👑 Активен Premium MAX — безлимит."
    elif user["premium_tier"] == 2:
        status = f"💎 Активен Premium PRO — осталось сегодня: {user['premium_remaining']} из 10."
    elif user["premium_tier"] == 1:
        status = f"💎 Активен Premium START — осталось сегодня: {user['premium_remaining']} из 3."
    else:
        status = (
            f"🎁 Бесплатный запрос сегодня: {'ещё доступен' if user['daily_available'] else 'уже использован'}\n"
            f"✨ Бонусных запросов: {user['bonus_requests']}"
        )
    await show_section(
        query,
        "🎁 <b>ТВОИ БОНУСЫ</b>\n\n"
        f"{status}\n\n"
        "🦌 Пригласи друга — получишь +1 запрос, когда он впервые запустит бота по твоей ссылке.\n"
        "Никаких заданий и скрытых условий.",
    )
    await query.answer()


@router.callback_query(F.data.in_({"premium", "buy"}))
async def cb_premium(query: CallbackQuery):
    if not allowed(query.from_user.id):
        await query.answer()
        return
    user = await database.get_user(query.from_user.id)
    tier = user["premium_tier"]
    current = (
        "👑 Сейчас активен MAX — безлимит."
        if tier >= 3 else
        f"💎 Сейчас активен {('START' if tier == 1 else 'PRO')}."
        if tier else
        "Сейчас активен бесплатный тариф."
    )
    premium_text = (
        "💎 <b>WERTHYCAP PREMIUM</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"{current}\n\n"
        "🟦 <b>START · 50 ⭐</b>\n"
        "• 3 обработки каждый день\n"
        "• 2 клипа в каждой обработке\n"
        "• Длина каждого клипа до 30 секунд\n\n"
        "🟪 <b>PRO · 100 ⭐</b>\n"
        "• 10 обработок каждый день\n"
        "• 2 клипа в каждой обработке\n"
        "• Длина каждого клипа до 45 секунд\n\n"
        "🟨 <b>MAX · 200 ⭐</b>\n"
        "• Безлимит обработок\n"
        "• 2 клипа в каждой обработке\n"
        "• Длина каждого клипа до 60 секунд\n\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "Покупка навсегда. Можно повысить тариф в любой момент. "
        "Оплата — Telegram Stars."
    )
    await show_section(query, premium_text, premium_keyboard())
    await query.answer()


@router.callback_query(F.data.startswith("buy_tier:"))
async def cb_buy_tier(query: CallbackQuery, bot: Bot):
    if not allowed(query.from_user.id):
        await query.answer()
        return
    try:
        amount = int(query.data.split(":", 1)[1])
    except ValueError:
        await query.answer("Неизвестный тариф.", show_alert=True)
        return
    if amount not in PREMIUM_TIERS:
        await query.answer("Неизвестный тариф.", show_alert=True)
        return
    await send_invoice(bot, query.message.chat.id, query.from_user.id, amount)
    await query.answer()


def fortune_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎡 Крутить ещё раз", callback_data="fortune")],
        [InlineKeyboardButton(text="🏠 В главное меню", callback_data="home")],
    ])

@router.callback_query(F.data == "fortune")
async def cb_fortune(query: CallbackQuery):
    if not allowed(query.from_user.id):
        await query.answer()
        return
    symbols = ["🍀", "❄️", "⭐", "🎁", "💎", "7️⃣", "🔥", "🪙"]
    won = random.randrange(216) == 0
    result = ["7️⃣", "7️⃣", "7️⃣"] if won else [random.choice(symbols) for _ in range(3)]
    if not won and result[0] == result[1] == result[2]:
        result[2] = symbols[(symbols.index(result[2]) + 1) % len(symbols)]
    spin_message = query.message
    await spin_message.edit_text(
        "🎡 <b>КОЛЕСО ФОРТУНЫ WERTHYCAP</b>\n\n"
        "✨ <b>Запускаю барабан удачи…</b>\n"
        "🎰　❄️　🍀　⭐\n\n"
        "Лови момент — сейчас остановится!"
    )
    await query.answer("Колесо крутится!")
    for frame in range(12):
        reel = [random.choice(symbols) for _ in range(3)]
        if frame >= 9:
            reel[2] = result[2]
        if frame >= 10:
            reel[1] = result[1]
        if frame >= 11:
            reel[0] = result[0]
        try:
            await spin_message.edit_text(
                "🎡 <b>КОЛЕСО ФОРТУНЫ WERTHYCAP</b>\n\n"
                f"🎰　{'　'.join(reel)}\n\n"
                f"{'✨ Крутится…' if frame < 11 else '🔔 Барабан остановился!'}"
            )
        except Exception:
            pass
        await asyncio.sleep(0.35)
    if won:
        await database.add_bonus_requests(query.from_user.id, 1)
        final_text = (
            "🎡 <b>КОЛЕСО ФОРТУНЫ WERTHYCAP</b>\n\n"
            "🎰　7️⃣　7️⃣　7️⃣\n\n"
            "🎉 <b>ДЖЕКПОТ!</b> Тебе начислена 1 бонусная нарезка!"
        )
    else:
        final_text = (
            "🎡 <b>КОЛЕСО ФОРТУНЫ WERTHYCAP</b>\n\n"
            f"🎰　{'　'.join(result)}\n\n"
            "Почти повезло! Три одинаковых символа дают бонусную нарезку.\n"
            "🍀 Попробуй ещё раз!"
        )
    await spin_message.edit_text(final_text, reply_markup=fortune_keyboard())


@router.callback_query(F.data == "surprise")
async def cb_surprise(query: CallbackQuery, bot: Bot):
    if not allowed(query.from_user.id):
        await query.answer()
        return
    await query.answer("Лови зимний сюрприз!")
    await send_winter_sticker(bot, query.message.chat.id, "happy")


@router.callback_query(F.data == "about")
async def cb_about(query: CallbackQuery):
    if not allowed(query.from_user.id):
        await query.answer()
        return
    await show_section(
        query,
        "❄️ <b>WERTHYCAP — ВИДЕОМАСТЕРСКАЯ</b>\n\n"
        "Превращаю длинные видео в два коротких вертикальных клипа для TikTok, Shorts и Reels.\n"
        "Показываю этапы обработки, поддерживаю собственную залипалку и тарифы Premium.",
    )
    await query.answer()


@router.callback_query(F.data == "balance")
async def cb_balance(query: CallbackQuery):
    if not allowed(query.from_user.id):
        await query.answer()
        return
    await show_section(query, "💎 <b>ТВОЙ БАЛАНС</b>\n\n" + await balance_text(query.from_user.id))
    await query.answer()


@router.callback_query(F.data == "ref")
async def cb_ref(query: CallbackQuery, bot: Bot):
    if not allowed(query.from_user.id):
        await query.answer()
        return
    me = await bot.get_me()
    link = f"https://t.me/{me.username}?start=ref_{query.from_user.id}"
    await show_section(query, "🦌 <b>ПРИГЛАСИ ДРУГА</b>\n\nТвоя ссылка:\n<code>" + html.escape(link) + "</code>\n\nЗа каждого нового приглашённого друга начисляется +1 бонусный запрос.")
    await query.answer()


@router.callback_query(F.data == "settings")
async def cb_settings(query: CallbackQuery):
    await show_section(query, "⚙️ <b>НАСТРОЙКИ КЛИПОВ</b>\n\nВыбери параметры. Изменения сохраняются автоматически.", settings_keyboard(query.from_user.id))
    await query.answer()


@router.callback_query(F.data.startswith("format:"))
async def cb_format(query: CallbackQuery):
    value = query.data.split(":", 1)[1]
    if value in ("blur", "crop"):
        set_user_setting(query.from_user.id, "format", value)
    await show_section(query, "⚙️ <b>НАСТРОЙКИ КЛИПОВ</b>\n\nИзменения сохранены.", settings_keyboard(query.from_user.id))
    await query.answer("Сохранено")


@router.callback_query(F.data.startswith("length:"))
async def cb_length(query: CallbackQuery):
    try:
        value = int(query.data.split(":", 1)[1])
    except ValueError:
        await query.answer()
        return
    user = await database.get_user(query.from_user.id)
    tier = 3 if (user["unlimited"] or is_admin(query.from_user.id)) else int(user["premium_tier"])
    max_length = {0: 30, 1: 30, 2: 45, 3: 60}.get(tier, 30)
    if value in (15, 30, 45, 60) and value <= max_length:
        set_user_setting(query.from_user.id, "length", value)
        await query.answer("Сохранено")
    else:
        await query.answer(f"Твой тариф поддерживает клипы до {max_length} секунд. Повысить тариф можно в Premium.", show_alert=True)
    await show_section(query, "⚙️ <b>НАСТРОЙКИ КЛИПОВ</b>\n\nПараметры обновлены.", settings_keyboard(query.from_user.id))


@router.callback_query(F.data == "loop:upload")
async def cb_loop_upload(query: CallbackQuery):
    PENDING_LOOP_UPLOAD.add(query.from_user.id)
    PENDING_LOOP_MESSAGES[query.from_user.id] = (query.message.chat.id, query.message.message_id)
    await show_section(
        query,
        "🌀 <b>ЗАГРУЗКА ЗАЛИПАЛКИ</b>\n\n"
        "Отправь видео файлом или обычным видео. Оно будет без звука занимать нижнюю половину первого клипа и повторяться до конца.\n\n"
        "Ограничение: до 20 МБ.",
        section_keyboard("settings", "⬅️ Назад к настройкам"),
    )
    await query.answer("Жду видео")


@router.callback_query(F.data == "ad:upload")
async def cb_ad_upload(query: CallbackQuery):
    PENDING_AD_UPLOAD.add(query.from_user.id)
    PENDING_LOOP_UPLOAD.discard(query.from_user.id)
    await show_section(query, "📢 <b>ЗАГРУЗКА РЕКЛАМЫ</b>\\n\\nОтправь рекламное видео длиной 5 секунд. Оно будет вставлено целиком в середину каждого клипа на весь экран. На время рекламы исходный звук и залипалка отключаются; звук самого рекламного видео сохраняется, если он есть.\\n\\nОграничение: до 20 МБ.", section_keyboard("settings", "⬅️ Назад к настройкам"))
    await query.answer("Жду рекламное видео")


@router.callback_query(F.data == "ad:off")
async def cb_ad_off(query: CallbackQuery):
    PENDING_AD_UPLOAD.discard(query.from_user.id)
    set_user_setting(query.from_user.id, "ad_video_enabled", False)
    await show_section(query, "📢 Реклама выключена. Видео сохранено — повторно загружать не нужно.", settings_keyboard(query.from_user.id))
    await query.answer("Реклама выключена")


@router.callback_query(F.data == "ad:on")
async def cb_ad_on(query: CallbackQuery):
    settings = user_settings(query.from_user.id)
    if not settings.get("ad_video_file_id"):
        await query.answer("Сначала загрузи рекламное видео.", show_alert=True)
        return
    set_user_setting(query.from_user.id, "ad_video_enabled", True)
    await show_section(query, "📢 Реклама включена.", settings_keyboard(query.from_user.id))
    await query.answer("Реклама включена")


@router.callback_query(F.data == "ad:status")
async def cb_ad_status(query: CallbackQuery):
    settings = user_settings(query.from_user.id)
    state = "загружена и будет вставляться в середину обоих клипов" if settings["ad_video_file_id"] else "не загружена"
    await show_section(query, f"📢 <b>РЕКЛАМНЫЙ БАННЕР</b>\\n\\nСейчас реклама {state}.\\nВо время вставки исходный звук и залипалка отключаются.", settings_keyboard(query.from_user.id))
    await query.answer()


@router.callback_query(F.data == "loop:off")
async def cb_loop_off(query: CallbackQuery):
    PENDING_LOOP_UPLOAD.discard(query.from_user.id)
    set_user_setting(query.from_user.id, "loop_overlay_enabled", False)
    await show_section(query, "🌀 Залипалка выключена. Видео сохранено — повторно загружать не нужно.", settings_keyboard(query.from_user.id))
    await query.answer("Выключено")


@router.callback_query(F.data == "loop:on")
async def cb_loop_on(query: CallbackQuery):
    settings = user_settings(query.from_user.id)
    if not settings.get("loop_video_file_id"):
        await query.answer("Сначала загрузи залипалку.", show_alert=True)
        return
    set_user_setting(query.from_user.id, "loop_overlay_enabled", True)
    await show_section(query, "🌀 Залипалка включена для первого клипа.", settings_keyboard(query.from_user.id))
    await query.answer("Залипалка включена")


@router.callback_query(F.data == "loop:status")
async def cb_loop_status(query: CallbackQuery):
    settings = user_settings(query.from_user.id)
    state = "включена для первого клипа" if settings["loop_overlay_enabled"] and settings["loop_video_file_id"] else "выключена"
    await show_section(
        query,
        f"🌀 <b>ЗАЛИПАЛКА</b>\n\nСейчас {state}.\n"
        "Она занимает нижнюю половину первого клипа, повторяется до конца и не добавляет свой звук.",
        settings_keyboard(query.from_user.id),
    )
    await query.answer()


@router.callback_query(F.data == "subscription_continue")
async def cb_subscription_continue(query: CallbackQuery, bot: Bot):
    url = PENDING_LINKS.pop(query.from_user.id, None)
    await query.answer("Продолжаю без проверки подписки.")
    if not url:
        await query.message.answer("Отправь ссылку на видео ещё раз, чтобы начать обработку.")
        return
    await query.message.answer("🎬 Принял! Начинаю обработку видео.")
    await process_video(query.message, url, bot)


@router.callback_query(F.data == "home")
async def cb_home(query: CallbackQuery):
    await show_section(query, "🏠 <b>WERTHYCAP · ГЛАВНОЕ МЕНЮ</b>\n\nВыбери раздел или просто отправь ссылку на видео:", main_keyboard())
    await query.answer()


class WinterProgress:
    """Динамичный экран ожидания с мини-играми и живым прогрессом."""

    TIPS = {
        "connect": [
            "🔌 Подключаюсь к источнику видео…",
            "🌐 Проверяю, как лучше забрать видео…",
            "🧭 Ищу короткую дорогу к ролику…",
        ],
        "prepare": [
            "🔎 Разглядываю ролик и его характеристики…",
            "🎞️ Выбираю подходящий формат загрузки…",
            "🧰 Проверяю инструменты видеомонтажа…",
        ],
        "download": [
            "⬇️ Скачиваю только выбранные фрагменты №1 и №2…",
            "🎯 Загружаю два выбранных момента, а не весь ролик…",
            "✂️ Получаю только нужные секунды исходного видео…",
            "📦 Сохраняю два коротких фрагмента отдельно…",
            "🎧 Подготавливаю звук только для выбранных клипов…",
        ],
        "analyze": [
            "🕵️ Ищу моменты, которые могут залететь в рекомендации…",
            "🔊 Слушаю аудио и выискиваю самые яркие фрагменты…",
            "✨ Отбираю моменты, достойные отдельного клипа…",
            "🎯 Настраиваю таймкоды для будущих роликов…",
        ],
        "render": [
            "🎬 Собираю вертикальный ролик…",
            "🎨 Навожу красоту и подгоняю кадр под Shorts…",
            "✂️ Оттачиваю монтаж — ещё немного!",
            "🚀 Готовлю клип к отправке…",
        ],
        "upload": [
            "📦 Отправляю готовый клип в Telegram…",
            "🦌 Курьер уже несёт твой ролик!",
            "🎁 Почти доставлено — проверяю отправку…",
        ],
    }

    FUN_CARDS = [
        "🔮 <b>ФОРТУНА:</b> сегодня тебе выпадет клип с неожиданным моментом. Запомни это предсказание!",
        "🎡 <b>КОЛЕСО УДАЧИ:</b> мысленно выбери число от 1 до 5. Столько ярких моментов я ищу в этом видео!",
        "✨ <b>ПРЕДСКАЗАНИЕ:</b> один из фрагментов может стать самым просматриваемым. Скоро узнаешь какой!",
        "🍀 <b>ТВОЙ ЗНАК УДАЧИ:</b> удача любит сильное начало — я проверяю каждый момент на цепляющий старт.",
        "🃏 <b>КАРТА ДНЯ:</b> «Вирусный момент». Она обещает динамичный фрагмент и хороший повод нажать «Опубликовать».",
        "🌙 <b>ВОПРОС ФОРТУНЫ:</b> какой клип залетит первым — №1, №2 или №3? Сделай ставку про себя!",
        "💎 <b>СЕКРЕТ ФОРТУНЫ:</b> короткие ролики часто выигрывают за счёт одного яркого момента. Именно его я ищу.",
        "🎯 <b>ПРОГНОЗ:</b> монтаж почти готов. Пусть следующий кадр принесёт тебе удачу!",
    ]

    STAGE_ORDER = ("connect", "prepare", "download", "analyze", "render")

    def __init__(self, message: Message):
        self.message = message
        self.loop = asyncio.get_running_loop()
        self.stage = "download"
        self.percent = 0.0
        self.detail = "Подключаюсь к источнику видео…"
        self.tip_index = 0
        self.last_text = ""
        self.last_edit = 0.0
        self.task = None

    @staticmethod
    def bar(value: float) -> str:
        value = max(0.0, min(1.0, value))
        filled = int(value * 10)
        return "🟩" * filled + "⬜" * (10 - filled) + f"  <b>{int(value * 100)}%</b>"

    def animated_bar(self) -> str:
        cells = ["▫️"] * 10
        pos = self.tip_index % 10
        cells[pos] = "🟦"
        if pos > 0:
            cells[pos - 1] = "🔹"
        return "".join(cells)

    def render(self) -> str:
        tips = self.TIPS.get(self.stage, self.TIPS["download"])
        tip = tips[self.tip_index % len(tips)]
        stage_names = {
            "connect": "ЭТАП 1/5 · ПОДКЛЮЧЕНИЕ",
            "prepare": "ЭТАП 2/5 · ПОДГОТОВКА",
            "download": "ЭТАП 3/5 · ЗАГРУЗКА 2 ФРАГМЕНТОВ",
            "analyze": "ЭТАП 4/5 · ПОИСК ЛУЧШИХ МОМЕНТОВ",
            "render": "ЭТАП 5/5 · МОНТАЖ КЛИПОВ",
            "upload": "ФИНАЛ · ДОСТАВКА В TELEGRAM",
        }
        active_index = self.STAGE_ORDER.index(self.stage) if self.stage in self.STAGE_ORDER else 4
        stage_track = "  ".join(
            ("🟢" if i < active_index else "🔵" if i == active_index else "⚪")
            for i in range(len(self.STAGE_ORDER))
        )

        # Когда источник не сообщает проценты, показываем бегущую анимацию,
        # а не выдумываем числовой прогресс.
        if self.stage in ("download", "analyze", "render") and self.percent > 0:
            progress = self.bar(self.percent)
        else:
            progress = self.animated_bar()

        card = self.FUN_CARDS[(self.tip_index // 3) % len(self.FUN_CARDS)]
        spinner = ("🎬", "🍿", "✨", "🎞️", "🚀", "🎥", "🌟", "✂️")[self.tip_index % 8]
        return (
            "❄️ <b>WERTHYCAP · LIVE STUDIO</b> ❄️\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"{stage_track}\n\n"
            f"{spinner} <b>{stage_names.get(self.stage, 'ОБРАБОТКА')}</b>\n"
            f"{tip}\n\n"
            f"{progress}\n"
            f"<i>{html.escape(self.detail)}</i>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"🎮 <b>ПОКА ТЫ ЖДЁШЬ</b>\n{card}\n\n"
            "☕ Можешь не закрывать чат — я сам пришлю клипы сюда!\n"
            '<a href="https://t.me/WerthyCapVideos">📢 Смотреть готовые видео в WerthyCapVideos</a>'
        )

    def set(self, stage: str, detail: str = "", percent: float | None = None):
        self.stage = stage
        self.detail = detail
        if percent is not None:
            self.percent = max(0.0, min(1.0, percent))

    def download_callback(self, value: float, stage: str):
        # yt-dlp вызывает callback из рабочего потока.
        self.loop.call_soon_threadsafe(self._set_from_thread, value, stage)

    def _set_from_thread(self, value: float, stage: str):
        self.stage = stage
        self.percent = max(0.0, min(1.0, value))
        self.detail = {
            "connect": "Подключаюсь к сайту.",
            "prepare": "Получаю данные о видео и доступных форматах.",
            "download": "Скачиваю только два выбранных фрагмента, не весь ролик.",
            "analyze": "Анализирую аудио и выбираю лучшие моменты.",
        }.get(stage, "Обрабатываю видео.")

    async def start(self):
        self.task = asyncio.create_task(self._animate())

    async def _animate(self):
        while True:
            text = self.render()
            now = asyncio.get_running_loop().time()
            if text != self.last_text and now - self.last_edit >= 2.0:
                try:
                    await self.message.edit_text(text)
                    self.last_text = text
                    self.last_edit = now
                except Exception as exc:
                    if "message is not modified" not in str(exc).lower():
                        log.debug("Не удалось обновить прогресс: %s", exc)
            self.tip_index += 1
            await asyncio.sleep(2.4)

    async def stop(self, final_text: str):
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
            self.task = None
        try:
            await self.message.edit_text(final_text)
        except Exception:
            log.exception("Не удалось отправить финальный статус")

async def process_video(message: Message, url: str, bot: Bot):
    user_id = message.from_user.id
    # Владелец всегда имеет безлимит, даже если SQLite сбросилась после сна/перезапуска.
    if is_admin(user_id):
        await database.set_unlimited(user_id, True)
        credit = "unlimited"
    else:
        credit = await database.consume_request(user_id)
    if not credit:
        user = await database.get_user(user_id)
        if user["premium_tier"] == 1:
            limit_text = "Сегодня закончились 3 обработки тарифа START."
        elif user["premium_tier"] == 2:
            limit_text = "Сегодня закончились 10 обработок тарифа PRO."
        else:
            limit_text = "Бесплатная обработка на сегодня уже использована."
        await message.answer(
            f"🥶 {limit_text}\n"
            "Лимит обновится завтра. Бонусные запросы можно получить за приглашения.",
            reply_markup=main_keyboard(),
        )
        return

    status = await message.answer(
        "❄️☃️ <b>WERTHYCAP · WINTER STUDIO</b> ☃️❄️\n\n"
        "🛷 Проверяю видео и готовлю лучшие моменты…\n\n"
        "▫️▫️▫️▫️▫️▫️▫️▫️▫️▫️\n"
        "<i>Зимняя монтажная фабрика запускается!</i>\n"
        '<a href="https://t.me/WerthyCapVideos">📢 Наш канал с готовыми видео</a>'
    )
    progress = WinterProgress(status)
    await progress.start()

    job_dir = WORK / f"{user_id}_{uuid.uuid4().hex[:10]}"
    job_dir.mkdir(parents=True, exist_ok=True)
    settings = user_settings(user_id)
    proxies = list(PROXIES)
    if not proxies:
        proxies = [None]
    elif TRY_DIRECT and None not in proxies:
        proxies.append(None)

    cookies_path = Path(COOKIES_FILE)
    if not cookies_path.is_absolute():
        cookies_path = BASE / cookies_path
    cookies = str(cookies_path) if cookies_path.is_file() else None
    stage_started = time.perf_counter()
    timings: dict[str, float] = {}

    try:
        async with job_semaphore:
            full_source: Path | None = None
            progress.set("connect", "Получаю данные о видео без загрузки полного файла.", 0.0)
            try:
                info = await clipper.get_video_info(
                    url, proxies=proxies, cookies=cookies,
                    max_duration=MAX_VIDEO_MINUTES * 60,
                    progress=progress.download_callback,
                )
                duration = float(info.get("duration") or 0)
                if duration <= 0:
                    raise RuntimeError("Источник не сообщил длительность видео.")
            except DownloadError as metadata_error:
                # Не скачиваем исходник целиком: если сайт не отдаёт метаданные,
                # просим другую ссылку вместо долгой полной загрузки.
                raise metadata_error
            timings["metadata"] = time.perf_counter() - stage_started

            user = await database.get_user(user_id)
            premium_tier = 3 if (user["unlimited"] or is_admin(user_id)) else int(user["premium_tier"])
            max_length = {0: 30, 1: 30, 2: 45, 3: 60}.get(premium_tier, 30)
            requested_clips = CLIPS_COUNT
            clip_length = min(settings["length"], max_length)

            # First pass: use the platform's replay heatmap without downloading media.
            moments = clipper.moments_from_heatmap(
                info.get("heatmap") or [], duration, clip_length, requested_clips, []
            )
            if len(moments) < requested_clips:
                # Быстрый резерв без скачивания всей аудиодорожки.
                # Если у видео нет heatmap, добираем два непересекающихся окна.
                progress.set("analyze", "Подбираю ещё один фрагмент без загрузки исходника.", 0.0)
                moments += clipper.moments_even(
                    duration, clip_length, requested_clips, moments
                )
            if not moments:
                raise RuntimeError("Не удалось найти подходящие фрагменты.")

            title = safe_name(info.get("title") or "video")
            section_files: list[Path] = []
            stage_started = time.perf_counter()
            progress.set("download", "Скачиваю только два выбранных фрагмента.", 0.0)

            async def fetch_section(index: int, moment):
                return await clipper.download_video_section(
                    url, job_dir, moment.start, moment.end, index,
                    proxies=proxies, cookies=cookies,
                    progress=progress.download_callback,
                )

            # Скачиваем фрагменты строго по одному: на бесплатном Render лимит RAM 512 МБ.
            try:
                for index, moment in enumerate(moments, start=1):
                    progress.set(
                        "download",
                        f"Загружаю фрагмент {index}/2 ({fmt_time(moment.start)}–{fmt_time(moment.end)}).",
                        0.0,
                    )
                    log.info(
                        "Загрузка фрагмента %d/2: %.1f–%.1f сек.",
                        index, moment.start, moment.end,
                    )
                    section_path = await fetch_section(index, moment)
                    section_files.append(section_path)
                    log.info(
                        "Фрагмент %d/2 готов: %.1f МБ.",
                        index, section_path.stat().st_size / 1024 / 1024,
                    )
            except Exception as section_error:
                log.warning("Не удалось получить выбранные диапазоны: %s", str(section_error)[:350])
                raise DownloadError(
                    "Источник не поддержал скачивание выбранных фрагментов. "
                    "Полное видео не скачивалось — попробуй другую ссылку."
                ) from section_error
            timings["section_download"] = time.perf_counter() - stage_started

            # Перечитываем настройки прямо перед рендером: пользователь мог загрузить
            # рекламу/залипалку уже после запуска обработки и скачивания фрагментов.
            settings = user_settings(user_id)
            log.info(
                "Настройки монтажа перед рендером: user_id=%s ad=%s loop_enabled=%s loop_file=%s clips=%s",
                user_id,
                bool(settings.get("ad_video_file_id")),
                bool(settings.get("loop_overlay_enabled")),
                bool(settings.get("loop_video_file_id")),
                len(moments),
            )

            ad_video_path: Path | None = None
            ad_enabled = bool(settings.get("ad_video_enabled"))
            ad_file_id = settings.get("ad_video_file_id") if ad_enabled else None
            if ad_enabled and not ad_file_id:
                raise RuntimeError(
                    "Реклама включена, но сохранённый файл не найден. "
                    "Загрузи рекламное видео повторно в настройках — клипы без рекламы создаваться не будут."
                )
            if ad_file_id:
                try:
                    ad_file = await bot.get_file(ad_file_id)
                    if not ad_file.file_path:
                        raise RuntimeError("Telegram не вернул путь к рекламному видео.")
                    ad_video_path = job_dir / "ad_video_source"
                    await bot.download_file(ad_file.file_path, destination=ad_video_path)
                    if not ad_video_path.is_file() or ad_video_path.stat().st_size == 0:
                        raise RuntimeError("Telegram вернул пустой рекламный файл.")
                    ad_duration = await clipper.probe_duration(ad_video_path)
                    if not 4.5 <= ad_duration <= 5.5:
                        raise RuntimeError(f"Рекламное видео должно длиться 5 секунд (сейчас {ad_duration:.2f} сек.). Загрузи подходящее видео в настройках.")
                    log.info("Рекламное видео загружено: user_id=%s size=%.2fMB duration=%.2fs", user_id, ad_video_path.stat().st_size / 1024 / 1024, ad_duration)
                except Exception as ad_error:
                    log.exception("Не удалось подготовить рекламное видео user_id=%s", user_id)
                    raise RuntimeError("Не удалось подготовить рекламный баннер. Проверь файл и загрузи его заново в настройках.") from ad_error

            loop_overlay_path: Path | None = None
            overlay_enabled = bool(settings.get("loop_overlay_enabled"))
            overlay_file_id = settings.get("loop_video_file_id")
            if overlay_enabled:
                if not overlay_file_id:
                    log.error("Залипалка включена, но Telegram file_id отсутствует; user_id=%s", user_id)
                    raise RuntimeError("Залипалка включена, но файл не сохранён. Загрузи её заново в настройках.")
                try:
                    telegram_file = await bot.get_file(overlay_file_id)
                    if not telegram_file.file_path:
                        raise RuntimeError("Telegram не вернул путь к файлу залипалки.")
                    loop_overlay_path = job_dir / "loop_overlay_source"
                    await bot.download_file(telegram_file.file_path, destination=loop_overlay_path)
                    if not loop_overlay_path.is_file() or loop_overlay_path.stat().st_size == 0:
                        raise RuntimeError("Telegram вернул пустой файл залипалки.")
                    overlay_duration = await clipper.probe_duration(loop_overlay_path)
                    if overlay_duration <= 0:
                        raise RuntimeError("В загруженном файле не найден видеопоток.")
                    log.info(
                        "Залипалка загружена перед рендером: user_id=%s size=%.2fMB duration=%.2fs",
                        user_id, loop_overlay_path.stat().st_size / 1024 / 1024, overlay_duration,
                    )
                except Exception as overlay_error:
                    log.exception("Не удалось подготовить залипалку user_id=%s", user_id)
                    raise RuntimeError(
                        "Не удалось загрузить твою залипалку. Нарезку без неё не отправляю — загрузи видео заново в настройках."
                    ) from overlay_error

            # Render/upload one by one to keep RAM and disk usage predictable.
            for index, moment in enumerate(moments, start=1):
                progress.set("render", f"✂️ Создаю клип {index} из {len(moments)}.", (index - 1) / len(moments))
                output = job_dir / f"{title}_{index}.mp4"
                clip_source = section_files[index - 1]
                section_duration = await clipper.probe_duration(clip_source)
                if section_duration <= 0:
                    raise RuntimeError(f"Не удалось определить длительность фрагмента {index}.")
                local_moment = clipper.Moment(0.0, section_duration, moment.score, moment.source)

                render_started = time.perf_counter()
                await clipper.render_clip(
                    clip_source, output, local_moment, settings["format"], MAX_FILE_MB,
                    overlay_path=loop_overlay_path if index == 1 else None,
                    ad_path=ad_video_path,
                )
                timings[f"render_{index}"] = time.perf_counter() - render_started

                progress.set("upload", f"📨 Отправляю клип {index}/{len(moments)} в Telegram.", (index - 1) / len(moments))
                upload_started = time.perf_counter()
                sent_video = await message.answer_video(
                    video=FSInputFile(output),
                    caption=(
                        f"🎁 <b>Зимний клип {index}/{len(moments)}</b>\n"
                        f"⏱ {fmt_time(moment.start)} – {fmt_time(moment.end)}\n"
                        f"🎯 Источник момента: {html.escape(moment.source)}\n"
                        "❄️ Готов к Shorts / Reels / TikTok!\n"                        '<a href="https://t.me/WerthyCapVideos">📢 Больше видео — в нашей группе</a>'
                    ),
                    supports_streaming=True,
                    request_timeout=900,
                )
                timings[f"upload_{index}"] = time.perf_counter() - upload_started
                asyncio.create_task(delete_video_later(bot, sent_video.chat.id, sent_video.message_id))
                output.unlink(missing_ok=True)
                progress.set("render", f"✅ Отправлено {index} из {len(moments)} клипов.", index / len(moments))

            log.info("WERTHYCAP_TIMINGS user_id=%s duration=%.1fs mode=%s timings=%s",
                     user_id, duration, "selected_ranges",
                     json.dumps(timings, ensure_ascii=False))
            await progress.stop(
                f"🎉 <b>Готово! Все {len(moments)} клипов отправлены!</b>\n\n"
                "☃️ Сохраняй, публикуй и собирай просмотры!\n"
                "🎄 Хорошего настроения и залётов в рекомендации!\n\n"
                '<a href="https://t.me/WerthyCapVideos">📢 Подписывайся на WerthyCapVideos</a>'
            )
            await send_winter_sticker(bot, message.chat.id, "happy")
    except DownloadError as exc:
        log.warning("Скачивание не удалось для user_id=%s: %s", user_id, exc)
        await database.refund_request(user_id, credit)
        await progress.stop(
            "🥶 <b>Не удалось получить видео</b>\n\n"
            f"{html.escape(str(exc)[:700])}\n\n"
            "🎁 Запрос возвращён на баланс. Попробуй другую ссылку."
        )
        await send_winter_sticker(bot, message.chat.id, "sad")
    except Exception as exc:
        log.exception("Ошибка обработки видео для user_id=%s", user_id)
        await database.refund_request(user_id, credit)
        await progress.stop(
            "🌨 <b>На зимней фабрике случилась ошибка</b>\n\n"
            f"<code>{html.escape(str(exc)[:500])}</code>\n\n"
            "🎁 Запрос возвращён. Попробуй ещё раз."
        )
        await send_winter_sticker(bot, message.chat.id, "sad")
    finally:
        if progress.task:
            progress.task.cancel()
        shutil.rmtree(job_dir, ignore_errors=True)


@router.message(F.text)
async def on_link(message: Message, bot: Bot):
    if not message.from_user or not allowed(message.from_user.id):
        return
    url = extract_url(message.text or message.caption or "")
    if not url:
        await message.answer("Пришли ссылку на видео, и я подготовлю клипы.")
        return
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        await message.answer("Это некорректная ссылка. Пришли полную ссылку, начинающуюся с https://")
        return
    host = (parsed.hostname or "").lower()
    PENDING_LINKS[message.from_user.id] = url
    await message.answer(
        "🔒 <b>Перед скачиванием подпишись на нашу группу.</b>\n\n"
        "После подписки нажми «Продолжить». Проверка подписки отключена — бот не требует прав администратора.",
        reply_markup=subscription_keyboard(),
    )
    return


@router.message(F.video | F.document)
async def on_loop_video(message: Message, bot: Bot):
    if not message.from_user or not allowed(message.from_user.id):
        return
    user_id = message.from_user.id
    if user_id in PENDING_AD_UPLOAD:
        media = message.video or message.document
        if not media:
            return
        if message.document and not (message.document.mime_type or "").startswith("video/"):
            await message.answer("Это не видео. Отправь рекламный ролик обычным способом или как файл.")
            return
        if media.file_size and media.file_size > 20 * 1024 * 1024:
            await message.answer("Рекламное видео слишком большое. Максимум 20 МБ.")
            return
        PENDING_AD_UPLOAD.discard(user_id)
        set_user_setting(user_id, "ad_video_file_id", media.file_id)
        set_user_setting(user_id, "ad_video_enabled", True)
        log.info("Рекламное видео сохранено для user_id=%s; size=%s", user_id, media.file_size)
        await message.answer("📢 <b>РЕКЛАМНОЕ ВИДЕО СОХРАНЕНО</b>\\n\\nОно будет вставляться целиком в середину каждого клипа. Во время рекламы исходный звук и залипалка отключаются.", reply_markup=settings_keyboard(user_id))
        return

    if user_id not in PENDING_LOOP_UPLOAD:
        await message.answer("Чтобы установить видео, сначала нажми «Загрузить залипалку» или «Загрузить рекламу» в настройках.")
        return

    # Telegram may send an uploaded video as either Video or Document.
    media = message.video or message.document
    if not media:
        return
    if message.document and not (message.document.mime_type or "").startswith("video/"):
        await message.answer("Это не видео. Отправь видео обычным способом или как файл.")
        return
    if media.file_size and media.file_size > 20 * 1024 * 1024:
        await message.answer("Видео слишком большое. Отправь файл размером до 20 МБ.")
        return

    set_user_setting(user_id, "loop_video_file_id", media.file_id)
    set_user_setting(user_id, "loop_overlay_enabled", True)
    PENDING_LOOP_UPLOAD.discard(user_id)
    target = PENDING_LOOP_MESSAGES.pop(user_id, None)
    log.info("Залипалка сохранена для user_id=%s; upload_type=%s; size=%s",
             user_id, "document" if message.document else "video", media.file_size)
    confirmation = (
        "🌀 <b>ЗАЛИПАЛКА СОХРАНЕНА</b>\\n\\n"
        "Она включена: будет без звука в нижней половине первого клипа. "
        "Второй клип останется обычным."
    )
    if target:
        try:
            await bot.edit_message_text(
                confirmation, chat_id=target[0], message_id=target[1],
                reply_markup=settings_keyboard(user_id),
            )
            return
        except Exception:
            log.exception("Не удалось обновить экран настроек после загрузки залипалки")
    await message.answer(confirmation, reply_markup=settings_keyboard(user_id))


@router.message(F.sticker)
async def on_sticker(message: Message):
    if not message.from_user or not allowed(message.from_user.id):
        return
    file_id = message.sticker.file_id
    if file_id not in STICKERS:
        STICKERS.append(file_id)
        STICKERS_FILE.write_text(json.dumps(STICKERS, ensure_ascii=False, indent=2), encoding="utf-8")
        await message.answer("🎁 Добавил стикер в зимнюю коллекцию! Теперь буду отправлять его тебе.")
    else:
        await message.answer("☃️ Этот стикер уже есть в моей зимней коллекции!")


async def webhook_handler(request: web.Request) -> web.Response:
    log.info("Получен запрос Telegram webhook")
    bot: Bot = request.app["bot"]
    if WEBHOOK_SECRET:
        received = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if received != WEBHOOK_SECRET:
            return web.Response(status=403, text="forbidden")
    try:
        data = await request.json()
        update_id = int(data.get("update_id", 0))
        seen = request.app["seen_updates"]
        if update_id in seen:
            return web.Response(text="duplicate")
        seen.add(update_id)
        if len(seen) > 2000:
            seen.clear()
            seen.add(update_id)
        update = Update.model_validate(data, context={"bot": bot})
        task = asyncio.create_task(request.app["dp"].feed_update(bot, update))
        request.app["background_tasks"].add(task)
        def on_task_done(done_task):
            request.app["background_tasks"].discard(done_task)
            try:
                done_task.result()
            except asyncio.CancelledError:
                pass
            except Exception:
                log.exception("Фоновая обработка Telegram update завершилась ошибкой")
        task.add_done_callback(on_task_done)
    except Exception:
        log.exception("Ошибка принятия Telegram update")
        return web.Response(status=500, text="update failed")
    return web.Response(text="ok")


async def health_handler(_request: web.Request) -> web.Response:
    return web.json_response({"status": "ok", "service": "WerthyCap"})


async def run_webhook(bot: Bot, dp: Dispatcher):
    app = web.Application()
    app["bot"] = bot
    app["dp"] = dp
    app["seen_updates"] = set()
    app["background_tasks"] = set()
    app.router.add_get("/", health_handler)
    app.router.add_get("/health", health_handler)
    app.router.add_post("/webhook", webhook_handler)

    runner = web.AppRunner(app, access_log=log)
    await runner.setup()
    port = int(os.getenv("PORT", "10000"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()

    webhook_target = f"{WEBHOOK_URL}/webhook"
    await bot.set_webhook(
        webhook_target,
        secret_token=WEBHOOK_SECRET or None,
        allowed_updates=dp.resolve_used_update_types(),
        drop_pending_updates=False,
    )
    info = await bot.get_webhook_info()
    log.info("Webhook запущен: %s, port=%s", webhook_target, port)
    log.info("Webhook status: url=%s, pending=%s, last_error=%s, allowed_updates=%s", info.url, info.pending_update_count, info.last_error_message, info.allowed_updates)
    try:
        await asyncio.Event().wait()
    finally:
        await bot.delete_webhook()
        await runner.cleanup()


async def main():
    if not BOT_TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN в переменных окружения Render.")
    await database.init_db()
    session = AiohttpSession(proxy=TG_PROXY) if TG_PROXY else AiohttpSession()
    bot = Bot(
        token=BOT_TOKEN,
        session=session,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher()
    dp.include_router(router)
    await bot.set_my_commands([
        BotCommand(command="start", description="Запустить бота"),
        BotCommand(command="help", description="Помощь"),
        BotCommand(command="balance", description="Баланс запросов"),
        BotCommand(command="buy", description="Купить вечный безлимит"),
        BotCommand(command="ref", description="Пригласить друга"),
        BotCommand(command="settings", description="Настройки клипов"),
        BotCommand(command="admin", description="Админ-панель"),
        BotCommand(command="dop", description="Выдать безлимит"),
        BotCommand(command="users", description="Количество пользователей"),
        BotCommand(command="stats", description="Статистика бота"),
    ])
    log.info("Бот авторизован: @%s", (await bot.get_me()).username)
    try:
        if WEBHOOK_URL:
            await run_webhook(bot, dp)
        else:
            # Render Web Service должен слушать PORT даже при Telegram polling.
            # HTTP используется только для health-check; Telegram продолжает работать через polling.
            app = web.Application()
            app.router.add_get("/", health_handler)
            app.router.add_get("/health", health_handler)
            runner = web.AppRunner(app, access_log=log)
            await runner.setup()
            port = int(os.getenv("PORT", "10000"))
            site = web.TCPSite(runner, "0.0.0.0", port)
            await site.start()
            log.info("Health server запущен на порту %s; Telegram polling включён.", port)
            try:
                await dp.start_polling(bot)
            finally:
                await runner.cleanup()
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
