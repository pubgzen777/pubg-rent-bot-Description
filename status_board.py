"""Сводная доска статусов, встроенная прямо в PADRE RENT BOT."""
import asyncio
import binascii
import io
import logging
import struct
import zlib

from aiogram import Bot, Router
from aiogram.filters import Command
from aiogram.types import BufferedInputFile, Message
from aiogram.exceptions import TelegramBadRequest

import database
import timeutils
from config import CONTROL_CHAT_ID, TARGET_CHAT_ID

router = Router(name="status_board")
logger = logging.getLogger(__name__)
FIRST_PART = 30
DEFAULT_TEXT = "🟢 СТАТУС АРЕНДЫ 🟢"
_lock = asyncio.Lock()


def _chunk(kind: bytes, data: bytes) -> bytes:
    body = kind + data
    return struct.pack(">I", len(data)) + body + struct.pack(">I", binascii.crc32(body) & 0xFFFFFFFF)


def _black_png() -> BufferedInputFile:
    width, height = 1280, 720
    raw = (b"\x00" + b"\x00\x00\x00" * width) * height
    png = (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + _chunk(b"IDAT", zlib.compress(raw, 9))
        + _chunk(b"IEND", b"")
    )
    return BufferedInputFile(png, filename="status.png")


def _target_id():
    saved = database.get_status_board()
    return saved["target_chat_id"] or TARGET_CHAT_ID


def _status(number: int, account) -> str:
    if account:
        special = database.get_account_state(number)
        if special:
            label = database.STATE_BOARD_LABELS.get(special["state_type"], "БАН")
            value = f"🔴 НЕ ДОСТУПЕН — {label}"
            if special["expires_at"]:
                value += f" {timeutils.format_days_hours(database.parse_dt(special['expires_at']))}"
            return value
        if account["status"] == "busy":
            value = "🔴 ЗАНЯТ"
            if account["busy_until"]:
                value += f" {timeutils.format_remaining(database.parse_dt(account['busy_until']))}"
            return value
        if account["status"] == "inactive":
            return "⚪ НЕАКТИВЕН"
    return "🟢 СВОБОДЕН"


def _messages() -> tuple[str, str | None]:
    settings = database.get_settings()
    accounts = {}
    if settings["active_chat_id"]:
        accounts = {row["account_number"]: row for row in database.get_accounts_by_chat(settings["active_chat_id"])}

    board = database.get_status_board()
    custom = (board["custom_text"] or DEFAULT_TEXT).strip()
    numbers = sorted(accounts)
    lines = [f"ACCOUNT {n} — {_status(n, accounts[n])}" for n in numbers]
    if not lines:
        raise ValueError("В базе пока нет аккаунтов.")
    first = custom + "\n\n" + "\n".join(lines[:FIRST_PART])
    second = "\n".join(lines[FIRST_PART:]) or None
    if len(first) > 1024:
        raise ValueError(f"Первая часть занимает {len(first)} символов при лимите 1024. Сократи /set_caption.")
    if second and len(second) > 4096:
        raise ValueError("Вторая часть не помещается в одно сообщение Telegram.")
    return first, second


async def _create_unlocked(bot: Bot) -> None:
    target = _target_id()
    if not target:
        raise ValueError("Не задан TARGET_CHAT_ID. Используй /set_target.")
    first, second = _messages()
    photo = await bot.send_photo(target, _black_png(), caption=first)
    text = await bot.send_message(target, second) if second else None
    database.set_status_board_target(photo.chat.id)
    database.set_status_board_messages(photo.message_id, text.message_id if text else None)


async def refresh(bot: Bot) -> None:
    async with _lock:
        board = database.get_status_board()
        target = _target_id()
        if not target or not board["photo_message_id"]:
            return
        first, second = _messages()
        try:
            await bot.edit_message_caption(
                chat_id=target, message_id=board["photo_message_id"], caption=first
            )
        except TelegramBadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                raise
        if second:
            if board["text_message_id"]:
                try:
                    await bot.edit_message_text(
                        text=second, chat_id=target, message_id=board["text_message_id"]
                    )
                except TelegramBadRequest as exc:
                    if "message is not modified" not in str(exc).lower():
                        raise
            else:
                sent = await bot.send_message(target, second)
                database.set_status_board_messages(board["photo_message_id"], sent.message_id)


def _allowed(message: Message) -> bool:
    return bool(CONTROL_CHAT_ID and message.chat.id == CONTROL_CHAT_ID)


@router.message(Command("status_new"))
async def status_new(message: Message, bot: Bot) -> None:
    if not _allowed(message):
        return
    try:
        async with _lock:
            await _create_unlocked(bot)
        await message.answer("✅ Два сообщения опубликованы.")
    except Exception as exc:
        await message.answer(f"Ошибка: {exc}")


@router.message(Command("status_refresh"))
async def status_refresh(message: Message, bot: Bot) -> None:
    if not _allowed(message):
        return
    try:
        await refresh(bot)
        await message.answer("✅ Таблица обновлена.")
    except Exception as exc:
        await message.answer(f"Ошибка: {exc}")


@router.message(Command("set_caption"))
async def set_caption(message: Message, bot: Bot) -> None:
    if not _allowed(message):
        return
    text = ""
    if message.reply_to_message:
        text = message.reply_to_message.text or message.reply_to_message.caption or ""
    elif message.text:
        text = message.text.split(maxsplit=1)[1] if len(message.text.split(maxsplit=1)) == 2 else ""
    text = text.strip()
    if not text:
        await message.answer("Напиши текст после /set_caption или ответь командой на готовое сообщение.")
        return
    old = database.get_status_board()["custom_text"]
    database.set_status_board_text(text)
    try:
        _messages()
        await refresh(bot)
        await message.answer("✅ Текст и ссылки сохранены.")
    except Exception as exc:
        database.set_status_board_text(old)
        await message.answer(f"Ошибка: {exc}")


@router.message(Command("set_target"))
async def set_target(message: Message, bot: Bot) -> None:
    if not _allowed(message):
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) != 2:
        await message.answer("Использование: /set_target -100123456789")
        return
    raw = parts[1].strip()
    target = int(raw) if raw.lstrip("-").isdigit() else raw
    try:
        chat = await bot.get_chat(target)
        database.set_status_board_target(chat.id)
        await message.answer(f"✅ Выбрано: {chat.title or chat.id}. Теперь /status_new")
    except Exception as exc:
        await message.answer(f"Ошибка: {exc}")


@router.message(Command("status_info"))
async def status_info(message: Message) -> None:
    if not _allowed(message):
        return
    board = database.get_status_board()
    await message.answer(
        f"Аккаунтов в базе: {len(database.get_accounts_by_chat(database.get_settings()['active_chat_id'])) if database.get_settings()['active_chat_id'] else 0}\n"
        f"TARGET: {_target_id() or 'не выбран'}\n"
        f"Сообщение 1: {board['photo_message_id'] or 'нет'}\n"
        f"Сообщение 2: {board['text_message_id'] or 'нет'}"
    )


async def refresh_loop(bot: Bot) -> None:
    while True:
        await asyncio.sleep(60)
        try:
            await refresh(bot)
        except Exception:
            logger.exception("[status_board] ошибка обновления")
