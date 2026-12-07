"""
Все обработчики сообщений бота.

С этой версии почти все команды с точкой работают ОДИНАКОВО что в личном чате
с ботом, что в рабочей группе (кроме /start-панели - она осталась удобством
только для личного чата). Права те же, что были: админ или владелец, в
зависимости от команды - физическое место, откуда её написали, на права не влияет.

Реплай-специфичные команды (заполнение, бронь, отмена, состояния, запланированная
бронь) по-прежнему работают только в группе - иначе им физически не на что отвечать.

Названия многословных команд теперь через пробел (например "remove last", а не
"remove_last") - единый список таких имён в _MULTIWORD_COMMANDS.
"""
import asyncio
import html
import logging
import re
from datetime import timedelta

from aiogram import Router, F, Bot
from aiogram.filters import CommandStart
from aiogram.types import (
    Message, CallbackQuery, InputMediaPhoto,
    InlineKeyboardMarkup, InlineKeyboardButton,
)

import database
import render
import ratelimit
import showcase
import timeutils
import stats
import messages as msg
from config import EDIT_PACING_DELAY

router = Router()
logger = logging.getLogger(__name__)

# Ожидание стокового фото после .accounts - НЕ через FSM (она по умолчанию привязана
# к конкретному чату), а по user_id администратора. Так фото можно прислать в любом
# чате - хоть там же, где была команда, хоть в другом - лишь бы тем же человеком.
# Раньше это было главной причиной "бот попросил фото и завис": если .accounts
# запускали в одном чате, а фото присылали в другом, состояние не совпадало.
_pending_account_creation: dict = {}


def _has_pending_photo(message: Message) -> bool:
    return message.from_user is not None and message.from_user.id in _pending_account_creation


_MULTIWORD_COMMANDS = {
    "set admin", "list bookings", "remove last", "remove booking",
    "отмена вывода", "процент агента", "процент владельца",
    "сдачи всех", "сдачи аккаунта",
    "сводка дня", "сводка недели", "сводка месяца",
    "сводка по дням", "сводка по неделям", "сводка по месяцам",
    "сводки вкл", "сводки выкл",
    "список владельцев", "список ставок",
    "удалить аккаунт", "убрать владельца",
    "статистика аккаунтов",
    "отправить список",
}


def _split_command(raw: str):
    """Возвращает (cmd, args), выбирая самое длинное известное имя команды."""
    body = raw[1:].strip()
    words = body.split()
    if not words:
        return "", ""
    for size in (3, 2):
        if len(words) >= size:
            candidate = " ".join(word.lower() for word in words[:size])
            if candidate in _MULTIWORD_COMMANDS:
                return candidate, " ".join(words[size:])
    return words[0].lower(), " ".join(words[1:])


# ============================== ОБЩИЕ ПОМОЩНИКИ ==============================

async def _edit_account_card(bot: Bot, account, new_photo: str = None) -> None:
    number = account["account_number"]
    chat_id = account["chat_id"]
    message_id = account["message_id"]
    if new_photo:
        updated = database.get_account(number)
        text = render.build_caption(updated)

        async def _do():
            media = InputMediaPhoto(media=new_photo, caption=text, parse_mode="HTML")
            await bot.edit_message_media(chat_id=chat_id, message_id=message_id, media=media)
    else:
        async def _do():
            # Текст берём из базы в момент реального выполнения правки, а не
            # заранее - см. подробное объяснение в scheduler._make_edit_caption.
            updated = database.get_account(number)
            if not updated:
                return
            text = render.build_caption(updated)
            await bot.edit_message_caption(chat_id=chat_id, message_id=message_id, caption=text, parse_mode="HTML")
    await ratelimit.enqueue(_do, priority=0)


_BOOKING_RE = re.compile(r"^(?:(\d+)|до\s*утра)(?:\s+(\d+))?", re.IGNORECASE)


def parse_booking(text: str):
    text = (text or "").strip()
    if not text:
        return None
    if text == "0":
        return {"type": "free"}
    m = _BOOKING_RE.match(text)
    if not m:
        return None
    hours_str, price_str = m.group(1), m.group(2)
    price = int(price_str) if price_str else None
    if hours_str is None:
        return {"type": "book", "until_morning": True, "hours": None, "price": price}
    hours = int(hours_str)
    if hours == 0:
        return {"type": "free"}
    return {"type": "book", "until_morning": False, "hours": hours, "price": price}


_STATE_HEAD_RE = re.compile(r"^бан(?:\s+(метро|микро))?(?:\s+(.+))?$", re.IGNORECASE)


def parse_state(text: str):
    """Новый порядок: сначала название состояния, потом (необязательно) таймер.
    "бан", "бан метро", "бан микро", "бан 7д", "бан метро 7д",
    "бан микро 5ч", "бан 120" (число без буквы = часы)."""
    text = (text or "").strip()
    m = _STATE_HEAD_RE.match(text)
    if not m:
        return None
    state_type = {
        "метро": "ban_metro",
        "микро": "ban_micro",
    }.get((m.group(1) or "").lower(), "ban")
    dur_token = (m.group(2) or "").strip()
    if not dur_token:
        return {"state_type": state_type, "duration": None}
    dur = timeutils.parse_day_hour_duration(dur_token)
    if dur is None and dur_token.isdigit():
        dur = timedelta(hours=int(dur_token))
    if dur is None:
        return None
    return {"state_type": state_type, "duration": dur}


def parse_state_removal(text: str):
    low = (text or "").strip().lower()
    if low == "снять бан":
        return "ban"
    if low == "снять бан метро":
        return "ban_metro"
    if low == "снять бан микро":
        return "ban_micro"
    return None


_PLANNED_RE = re.compile(r"^бронь\s+через\s+(\d+)(?:\s+для\s+(\S+))?", re.IGNORECASE)


def parse_planned_booking(text: str):
    m = _PLANNED_RE.match((text or "").strip())
    if not m:
        return None
    return {"hours": int(m.group(1)), "nickname": m.group(2)}


def _parse_number(text: str):
    """
    Безопасный разбор числа от пользователя: убирает %, если он есть, меняет
    запятую на точку. Возвращает None вместо необработанного исключения, если
    разобрать не получилось - именно отсутствие этой защиты уронило обработку
    команды .владелец на "85%" (float('85%') кидает ValueError без перехвата).
    """
    text = (text or "").strip().rstrip("%").strip().replace(",", ".")
    try:
        return float(text)
    except ValueError:
        return None


def _parse_number_or_range(args: str):
    args = args.strip()
    if args.isdigit():
        return [int(args)]
    m = re.match(r"^(\d+)-(\d+)$", args)
    if m:
        start, end = int(m.group(1)), int(m.group(2))
        if end >= start:
            return list(range(start, end + 1))
    return None


def _resolve_target_person(message: Message, args_after_command: str):
    """
    Определяет человека для команд типа reg/владелец/set admin/remove last/list bookings:
    приоритет - ответ на сообщение человека (работает только в группе, там есть на что
    отвечать), иначе - @username из справочника known_users (работает и в группе, и в личке).
    Возвращает (user_id, username_или_None, остаток_текста_после_цели).
    """
    if message.reply_to_message and message.reply_to_message.from_user:
        u = message.reply_to_message.from_user
        return u.id, u.username, args_after_command.strip()
    parts = args_after_command.split(maxsplit=1)
    if parts and parts[0].startswith("@"):
        found = database.find_user_by_username(parts[0])
        rest = parts[1] if len(parts) > 1 else ""
        if found:
            return found["user_id"], found["username"], rest
        return None, None, rest
    return None, None, args_after_command.strip()


# ============================== ГРУППА: ОТВЕТЫ НА СООБЩЕНИЯ ==============================

# Буфер для альбомов (несколько фото одним действием): Telegram присылает каждое
# фото альбома отдельным сообщением с одинаковым media_group_id, и заранее
# неизвестно, на каком именно из них окажется подпись "+..." и/или reply_to_message
# (зависит от клиента отправителя) - поэтому копим все части и обрабатываем
# пачкой сразу после того, как они перестали приходить (короткая пауза тишины).
_MEDIA_GROUP_FLUSH_DELAY = 0.7
_media_group_buffer: dict = {}


@router.message(F.chat.type.in_({"group", "supergroup"}), F.reply_to_message, ~F.text.startswith("."), ~F.media_group_id)
async def group_reply_handler(message: Message, bot: Bot) -> None:
    settings = database.get_settings()
    if settings["is_stopped"]:
        return
    if message.chat.id != settings["active_chat_id"]:
        return

    if message.from_user:
        database.upsert_known_user(message.from_user.id, message.from_user.username)

    replied_id = message.reply_to_message.message_id
    text = message.text or message.caption or ""

    account = database.get_account_by_message(message.chat.id, replied_id)
    if account:
        await _handle_account_reply(message, bot, account, text, settings)
        return

    if text.strip().lower() == "отмена":
        rental = database.get_rental_by_booking_message(message.chat.id, replied_id)
        if rental:
            await _handle_cancel(message, bot, rental)


@router.message(F.chat.type.in_({"group", "supergroup"}), F.media_group_id)
async def group_album_handler(message: Message, bot: Bot) -> None:
    """
    Ловит каждую часть альбома (несколько фото, отправленных одним действием
    в ответ на карточку) - без требования reply_to_message на КАЖДОМ сообщении,
    т.к. Telegram не гарантирует, на какой именно части альбома он окажется.
    Просто копит части по media_group_id и передаёт всё разом в _flush_media_group
    после короткой паузы, когда новые части перестали приходить.
    """
    settings = database.get_settings()
    if settings["is_stopped"]:
        return
    if message.chat.id != settings["active_chat_id"]:
        return
    if message.from_user:
        database.upsert_known_user(message.from_user.id, message.from_user.username)

    group_id = message.media_group_id
    entry = _media_group_buffer.setdefault(group_id, {"messages": []})
    entry["messages"].append(message)
    old_task = entry.get("task")
    if old_task:
        old_task.cancel()
    entry["task"] = asyncio.create_task(_flush_media_group(group_id, bot))


async def _flush_media_group(group_id: str, bot: Bot) -> None:
    try:
        await asyncio.sleep(_MEDIA_GROUP_FLUSH_DELAY)
    except asyncio.CancelledError:
        return  # пришла ещё одна часть альбома - таймер перезапущен, эта задача не нужна
    entry = _media_group_buffer.pop(group_id, None)
    if not entry or not entry["messages"]:
        return
    messages = sorted(entry["messages"], key=lambda m: m.message_id)

    account = None
    for m in messages:
        if m.reply_to_message:
            acc = database.get_account_by_message(m.chat.id, m.reply_to_message.message_id)
            if acc:
                account = acc
                break
    if not account:
        return  # альбом не является ответом на карточку аккаунта - не наше дело

    caption_text = ""
    for m in messages:
        t = (m.text or m.caption or "")
        if t.startswith("+"):
            caption_text = t[1:]
            break

    photo_ids = [m.photo[-1].file_id for m in messages if m.photo]
    if not photo_ids:
        return

    await _fill_account_multi(messages[0], bot, account, caption_text, photo_ids)


async def _handle_account_reply(message: Message, bot: Bot, account, text: str, settings) -> None:
    if text.startswith("+"):
        await _fill_account(message, bot, account, text[1:])
        return

    if text.strip().lower() == "-описание":
        await _clear_account_description(message, bot, account)
        return

    removal = parse_state_removal(text)
    if removal:
        await _remove_state(message, bot, account, removal)
        return

    planned = parse_planned_booking(text)
    if planned:
        await _set_planned_booking(message, account, planned)
        return

    state = parse_state(text)
    if state:
        await _set_state(message, bot, account, state)
        return

    parsed = parse_booking(text)
    if not parsed:
        return

    if settings["is_paused"]:
        await message.answer(msg.PAUSED_NOTICE)
        return

    await _apply_booking(message, bot, account, parsed)


def _apply_fill_text(number: int, remaining_text: str) -> None:
    """Общая часть разбора текста для _fill_account/_fill_account_multi:
    '+данные\\n+\\nописание' меняет и спойлер, и описание; '+только текст'
    (без строки-разделителя "+") меняет только описание, спойлер не трогает."""
    lines = remaining_text.split("\n")
    split_index = next((i for i, ln in enumerate(lines) if ln.strip() == "+"), None)
    if split_index is not None:
        spoiler_part = "\n".join(lines[:split_index]).strip()
        description_part = "\n".join(lines[split_index + 1:]).strip()
        database.set_account_spoiler(number, spoiler_part)
    else:
        description_part = remaining_text.strip()

    if description_part:
        # Каждый раз - замена описания целиком, а не дописывание к старому.
        database.set_account_text(number, description_part)


async def _replace_extra_photos(bot: Bot, chat_id: int, number: int, new_file_ids: list) -> None:
    """Удаляет прошлые "лишние" фото аккаунта (сверх основного на карточке),
    если они были, и присылает новые вместо них - набор доп.фото каждый раз
    полностью заменяется, а не копится поверх старого."""
    old_ids = database.get_account_extra_photos(number)
    for mid in old_ids:
        try:
            await bot.delete_message(chat_id=chat_id, message_id=mid)
        except Exception:
            pass  # сообщение могли и руками удалить раньше - не страшно

    if not new_file_ids:
        if old_ids:
            database.set_account_extra_photos(number, [])
        return

    if len(new_file_ids) == 1:
        sent = await bot.send_photo(chat_id=chat_id, photo=new_file_ids[0])
        new_ids = [sent.message_id]
    else:
        # Лимит альбома в Telegram - 10 фото; одно уже ушло на саму карточку,
        # так что здесь с запасом ограничиваемся 9.
        media = [InputMediaPhoto(media=fid) for fid in new_file_ids[:9]]
        sent_list = await bot.send_media_group(chat_id=chat_id, media=media)
        new_ids = [m.message_id for m in sent_list]

    database.set_account_extra_photos(number, new_ids)


async def _fill_account(message: Message, bot: Bot, account, remaining_text: str) -> None:
    number = account["account_number"]
    photo = message.photo[-1].file_id if message.photo else None

    _apply_fill_text(number, remaining_text)

    just_activated = False
    if photo:
        database.set_account_photo(number, photo)
        # Одиночное фото полностью заменяет набор фото аккаунта - если раньше
        # были "лишние" фото из альбома, они больше не должны оставаться.
        await _replace_extra_photos(bot, account["chat_id"], number, [])
        if account["status"] == "inactive":
            database.set_account_status(number, "free", clear_rental=True)
            just_activated = True

    await _edit_account_card(bot, account, new_photo=photo)
    if just_activated:
        await message.answer(f"✅ Аккаунт {number} активирован.")


async def _fill_account_multi(message: Message, bot: Bot, account, remaining_text: str, photo_ids: list) -> None:
    """Как _fill_account, но фото несколько (альбом): первое становится фото
    самой карточки (как обычно), остальные уходят отдельным альбомом-сообщением
    сразу под карточкой. Новый набор фото каждый раз полностью заменяет старый."""
    number = account["account_number"]

    _apply_fill_text(number, remaining_text)

    photo = photo_ids[0] if photo_ids else None
    extra_photos = photo_ids[1:] if len(photo_ids) > 1 else []

    just_activated = False
    if photo:
        database.set_account_photo(number, photo)
        if account["status"] == "inactive":
            database.set_account_status(number, "free", clear_rental=True)
            just_activated = True

    await _replace_extra_photos(bot, account["chat_id"], number, extra_photos)
    await _edit_account_card(bot, account, new_photo=photo)
    if just_activated:
        await message.answer(f"✅ Аккаунт {number} активирован.")


async def _clear_account_description(message: Message, bot: Bot, account) -> None:
    """Ответ '-описание' на карточку аккаунта: убирает только описание
    (free_text). Данные под спойлером и всё остальное (фото, статус, таймер)
    не трогает вообще."""
    number = account["account_number"]
    if not (account["free_text"] or "").strip():
        await message.answer(msg.NO_DESCRIPTION_TO_REMOVE.format(number=number))
        return
    database.set_account_text(number, "")
    await _edit_account_card(bot, account)
    await message.answer(msg.DESCRIPTION_REMOVED.format(number=number))


async def _apply_booking(message: Message, bot: Bot, account, parsed: dict) -> None:
    number = account["account_number"]

    if parsed["type"] == "free":
        database.set_account_status(number, "free", clear_rental=True)
        await _edit_account_card(bot, account)
        return

    if account["status"] == "inactive":
        await message.answer(msg.ACCOUNT_INACTIVE)
        return

    now = timeutils.now_utc()
    end = timeutils.until_morning_utc(now) if parsed["until_morning"] else now + timedelta(hours=parsed["hours"])

    database.create_rental(
        account_number=number, chat_id=account["chat_id"], renter_user_id=message.from_user.id,
        renter_username=message.from_user.username, price=parsed.get("price"), hours=parsed.get("hours"),
        until_morning=parsed["until_morning"], booking_message_id=message.message_id, end_time=end.isoformat(),
    )
    rental_id = database.get_rental_by_booking_message(account["chat_id"], message.message_id)["id"]
    database.set_account_status(number, "busy", busy_until=end.isoformat(), current_rental_id=rental_id)
    logger.info(
        f"[booking] акк.{number} rental_id={rental_id} часов={parsed.get('hours')} "
        f"now={now.isoformat()} busy_until={end.isoformat()}"
    )
    saved = database.get_account(number)
    logger.info(f"[booking] проверка после записи: status={saved['status']} busy_until={saved['busy_until']!r}")
    await _edit_account_card(bot, account)

    planned = database.get_pending_planned_booking(number, account["chat_id"])
    if planned:
        database.mark_planned_booking(planned["id"], "consumed")
        for_nick = f" для {planned['nickname']}" if planned["nickname"] else ""
        await message.answer(msg.PLANNED_BOOKING_WARNING.format(for_nick=for_nick))


async def _handle_cancel(message: Message, bot: Bot, rental) -> None:
    if rental["status"] != "active":
        await message.answer(msg.ALREADY_CANCELLED)
        return
    user_id = message.from_user.id
    if user_id != rental["renter_user_id"] and not database.is_admin(user_id):
        await message.answer(msg.CANCEL_NOT_ALLOWED)
        return
    database.cancel_rental(rental["id"], user_id)
    account = database.get_account(rental["account_number"])
    if account and account["current_rental_id"] == rental["id"]:
        database.set_account_status(rental["account_number"], "free", clear_rental=True)
        await _edit_account_card(bot, account)
        await message.answer(msg.CANCEL_DONE_FREED)
    else:
        await message.answer(msg.CANCEL_DONE_STILL_BUSY)


async def _set_state(message: Message, bot: Bot, account, state: dict) -> None:
    number = account["account_number"]
    expires_at = (timeutils.now_utc() + state["duration"]).isoformat() if state["duration"] else None
    database.set_account_state(number, state["state_type"], expires_at, message.from_user.id)
    await _edit_account_card(bot, account)
    label = database.state_display_label(state["state_type"], expires_at)
    timer_part = f" на {timeutils.format_days_hours(database.parse_dt(expires_at))}" if expires_at else ""
    await message.answer(msg.STATE_SET.format(number=number, label=label, timer=timer_part))


async def _remove_state(message: Message, bot: Bot, account, requested_type: str) -> None:
    number = account["account_number"]
    current = database.get_account_state(number)
    if not current:
        await message.answer(msg.STATE_NONE_TO_REMOVE)
        return
    if current["state_type"] != requested_type:
        current_cmd = database.STATE_COMMANDS.get(current["state_type"], "бан")
        await message.answer(msg.STATE_MISMATCH.format(
            current=database.state_display_label(current["state_type"], current["expires_at"]),
            current_cmd=current_cmd,
        ))
        return
    removed_label = database.state_display_label(current["state_type"], current["expires_at"])
    database.clear_account_state(number)
    await _edit_account_card(bot, account)
    await message.answer(msg.STATE_REMOVED.format(label=removed_label, number=number))


async def _set_planned_booking(message: Message, account, planned: dict) -> None:
    number = account["account_number"]
    fire_at = (timeutils.now_utc() + timedelta(hours=planned["hours"])).isoformat()
    database.create_planned_booking(number, account["chat_id"], planned["nickname"], fire_at, message.from_user.id)
    for_nick = f" для {planned['nickname']}" if planned["nickname"] else ""
    await message.answer(msg.PLANNED_BOOKING_SET.format(number=number, hours=planned["hours"], for_nick=for_nick))


@router.message(F.chat.type.in_({"group", "supergroup"}), ~F.text.startswith("."))
async def track_known_users_plain(message: Message) -> None:
    if message.from_user:
        database.upsert_known_user(message.from_user.id, message.from_user.username)


# ============================== ЕДИНЫЙ ДИСПЕТЧЕР КОМАНД С ТОЧКОЙ ==============================
# Работает и в личке, и в группе (кроме /start-панели) - права проверяются внутри
# каждой команды, а не по тому, откуда её написали.

@router.message(F.chat.type == "private", F.text.startswith("."))
async def dm_dot_command_router(message: Message, bot: Bot) -> None:
    await _dispatch_dot_command(message, bot)


@router.message(F.chat.type.in_({"group", "supergroup"}), F.text.startswith("."))
async def group_dot_command_router(message: Message, bot: Bot) -> None:
    if message.from_user:
        database.upsert_known_user(message.from_user.id, message.from_user.username)
    await _dispatch_dot_command(message, bot)


async def _dispatch_dot_command(message: Message, bot: Bot) -> None:
    raw = message.text.strip()
    cmd, args = _split_command(raw)
    if not cmd:
        return

    settings = database.get_settings()
    if settings["is_stopped"] and cmd != "resume":
        await message.answer(msg.STOPPED_NOTICE)
        return

    if cmd == "accounts":
        await _cmd_accounts(message, args)
    elif cmd == "set admin":
        await _cmd_set_admin(message, args)
    elif cmd == "pause":
        await _cmd_pause(message)
    elif cmd == "unpause":
        await _cmd_unpause(message)
    elif cmd == "stop":
        await _cmd_stop(message)
    elif cmd == "resume":
        await _cmd_resume(message)
    elif cmd in ("активировать", "activate"):
        await _cmd_activate(message, bot, args)
    elif cmd in ("деактивировать", "deactivate"):
        await _cmd_deactivate(message, bot, args)
    elif cmd == "удалить аккаунт":
        await _cmd_delete_account(message, bot, args)
    elif cmd == "вывод":
        await _cmd_vyvod(message)
    elif cmd == "отмена вывода":
        await _cmd_cancel_vyvod(message)
    elif cmd == "владелец":
        await _cmd_owner(message, args, settings)
    elif cmd == "убрать владельца":
        await _cmd_remove_owner(message, args)
    elif cmd == "reg":
        await _cmd_reg(message, args)
    elif cmd == "список":
        await _cmd_spisok(message)
    elif cmd == "список владельцев":
        await _cmd_spisok_vladeltsev(message, settings)
    elif cmd == "список ставок":
        await _cmd_spisok_stavok(message, settings)
    elif cmd == "курс":
        await _cmd_rate(message, args)
    elif cmd == "процент агента":
        await _cmd_default_agent_pct(message, args)
    elif cmd == "процент владельца":
        await _cmd_default_owner_pct(message, args)
    elif cmd == "ставка":
        await _cmd_agent_rate(message, args)
    elif cmd == "list bookings":
        await _cmd_list_bookings(message, args)
    elif cmd == "remove last":
        await _cmd_remove_last(message, args)
    elif cmd == "remove booking":
        await _cmd_remove_booking(message, args)
    elif cmd == "сдачи":
        await _cmd_sdachi(message, args, settings)
    elif cmd == "сдачи всех":
        await _cmd_sdachi_vseh(message, args, settings)
    elif cmd == "сдачи аккаунта":
        await _cmd_sdachi_accounta(message, args, settings)
    elif cmd == "сколько":
        await _cmd_skolko(message, args, settings)
    elif cmd == "выплаты":
        await _cmd_vyplaty(message, args, settings)
    elif cmd == "сводка дня":
        await _cmd_manual_summary(message, "day", settings)
    elif cmd == "сводка недели":
        await _cmd_manual_summary(message, "week", settings)
    elif cmd == "сводка месяца":
        await _cmd_manual_summary(message, "month", settings)
    elif cmd == "сводка по дням":
        await _cmd_summary_by_days(message, args, settings)
    elif cmd == "сводка по неделям":
        await _cmd_summary_by_weeks(message, args, settings)
    elif cmd == "сводка по месяцам":
        await _cmd_summary_by_months(message, args, settings)
    elif cmd == "сводка":
        await _cmd_summary_custom(message, args, settings)
    elif cmd == "статистика аккаунтов":
        await _cmd_account_stats(message, args, settings)
    elif cmd == "отправить список":
        await _cmd_send_showcase_list(message, bot, args, settings)
    elif cmd == "сводки вкл":
        if not database.is_admin(message.from_user.id):
            await message.answer(msg.NOT_ADMIN); return
        database.set_summaries_enabled(True)
        await message.answer(msg.SUMMARIES_ON)
    elif cmd == "сводки выкл":
        if not database.is_admin(message.from_user.id):
            await message.answer(msg.NOT_ADMIN); return
        database.set_summaries_enabled(False)
        await message.answer(msg.SUMMARIES_OFF)
    elif message.chat.type == "private":
        await message.answer(msg.UNKNOWN_COMMAND)
    # в группе неизвестные команды молча игнорируем - не хотим шуметь


# ============================== РЕАЛИЗАЦИИ КОМАНД ==============================

async def _cmd_accounts(message: Message, args: str) -> None:
    if not database.is_admin(message.from_user.id):
        await message.answer(msg.NOT_ADMIN)
        return
    settings = database.get_settings()
    if not settings["active_chat_id"]:
        await message.answer(msg.NO_ACTIVE_CHAT)
        return
    m = re.match(r"^(\d+)\s+(\d+)-(\d+)$", args.strip())
    if not m:
        await message.answer(msg.BAD_ACCOUNTS_ARGS)
        return
    count, start, end = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if end - start + 1 != count:
        await message.answer(msg.BAD_ACCOUNTS_RANGE)
        return
    if database.account_numbers_in_range_exist(start, end):
        await message.answer("В этом диапазоне уже есть аккаунты - выберите другие номера.")
        return

    _pending_account_creation[message.from_user.id] = {
        "start": start, "end": end, "chat_id": settings["active_chat_id"],
    }
    await message.answer(msg.ASK_STOCK_PHOTO + "\n\nФото можно прислать здесь же или в другом чате с ботом - главное, чтобы отправляли его вы.")


@router.message(F.photo, _has_pending_photo)
async def receive_stock_photo(message: Message, bot: Bot) -> None:
    data = _pending_account_creation.pop(message.from_user.id, None)
    if not data:
        return
    start, end, chat_id = data["start"], data["end"], data["chat_id"]

    file_id = message.photo[-1].file_id
    count = end - start + 1
    eta = int(count * EDIT_PACING_DELAY)
    await message.answer(msg.ACCOUNTS_CREATING.format(count=count, start=start, end=end, seconds=eta))

    for number in range(start, end + 1):
        database.create_account(number, chat_id)

        async def _send(n=number):
            acc = database.get_account(n)
            text = render.build_caption(acc)
            sent = await bot.send_photo(chat_id=chat_id, photo=file_id, caption=text, parse_mode="HTML")
            database.set_account_message(n, sent.message_id, file_id)

        await ratelimit.enqueue(_send, priority=0)

    await message.answer(msg.ACCOUNTS_CREATED.format(count=count))


async def _showcase_command_allowed(message: Message, settings) -> bool:
    if not message.from_user or not database.is_admin(message.from_user.id):
        await message.answer(msg.NOT_ADMIN)
        return False
    if (
        message.chat.type not in ("group", "supergroup")
        or not settings["active_chat_id"]
        or message.chat.id != settings["active_chat_id"]
    ):
        await message.answer(msg.SHOWCASE_GROUP_ONLY)
        return False
    return True


async def _cmd_send_showcase_list(message: Message, bot: Bot, args: str, settings) -> None:
    if not await _showcase_command_allowed(message, settings):
        return
    if args.strip():
        await message.answer(msg.SHOWCASE_LIST_USAGE)
        return
    channel_id = settings["showcase_channel_id"] or settings["showcase_list_channel_id"]
    if not channel_id:
        await message.answer(msg.SHOWCASE_LIST_NEEDS_COPIES)
        return

    try:
        await showcase.validate_channel_access(bot, channel_id)
    except ValueError as exc:
        await message.answer(f"⚠️ {exc}")
        return

    missing = showcase.missing_active_links(
        settings["active_chat_id"], channel_id
    )
    if missing:
        await message.answer(
            msg.SHOWCASE_LIST_MISSING_LINKS.format(
                numbers=", ".join(str(number) for number in missing)
            )
        )
        return
    await message.answer(msg.SHOWCASE_LIST_STARTED)

    async def _publish_list():
        try:
            _, old_deleted = await showcase.publish_new_list(bot)
            text = msg.SHOWCASE_LIST_DONE
            if not old_deleted:
                text += "\n" + msg.SHOWCASE_LIST_OLD_NOT_DELETED
        except Exception:
            logger.exception("[showcase] не удалось опубликовать список")
            text = msg.SHOWCASE_LIST_FAILED
        await bot.send_message(chat_id=message.chat.id, text=text)
    await ratelimit.enqueue(_publish_list, priority=0)


async def _cmd_set_admin(message: Message, args: str) -> None:
    if not database.is_owner(message.from_user.id):
        await message.answer(msg.NOT_OWNER)
        return
    target_id, target_username, _ = _resolve_target_person(message, args)
    if not target_id:
        if args.startswith("@"):
            await message.answer(msg.USER_NOT_FOUND)
        else:
            await message.answer(msg.USAGE_SET_ADMIN)
        return
    database.add_admin(target_id, target_username, message.from_user.id)
    mention = f"@{target_username}" if target_username else str(target_id)
    await message.answer(msg.ADMIN_ADDED.format(mention=mention))


async def _cmd_pause(message: Message) -> None:
    if not database.is_admin(message.from_user.id):
        await message.answer(msg.NOT_ADMIN); return
    if database.get_settings()["is_paused"]:
        await message.answer(msg.ALREADY_PAUSED); return
    database.set_paused(True)
    await message.answer("⏸ Пауза включена: бронирование и освобождение заблокированы, заполнение карточек и таймеры работают как обычно.")


async def _cmd_unpause(message: Message) -> None:
    if not database.is_admin(message.from_user.id):
        await message.answer(msg.NOT_ADMIN); return
    if not database.get_settings()["is_paused"]:
        await message.answer(msg.ALREADY_RESUMED); return
    database.set_paused(False)
    await message.answer("▶️ Пауза снята, бот работает в обычном режиме.")


async def _cmd_stop(message: Message) -> None:
    if not database.is_admin(message.from_user.id):
        await message.answer(msg.NOT_ADMIN); return
    if database.get_settings()["is_stopped"]:
        await message.answer(msg.ALREADY_STOPPED); return
    database.set_stopped(True)
    await message.answer("🛑 Бот полностью остановлен. Ничего не обрабатывается, кроме команды .resume.")


async def _cmd_resume(message: Message) -> None:
    if not database.is_admin(message.from_user.id):
        await message.answer(msg.NOT_ADMIN); return
    if not database.get_settings()["is_stopped"]:
        await message.answer(msg.ALREADY_RUNNING); return
    database.set_stopped(False)
    await message.answer("✅ Бот снова работает. Таймеры пересчитаны с учётом реально прошедшего времени простоя.")


async def _cmd_activate(message: Message, bot: Bot, args: str) -> None:
    if not database.is_admin(message.from_user.id):
        await message.answer(msg.NOT_ADMIN); return
    numbers = _parse_number_or_range(args)
    if not numbers:
        await message.answer(msg.BAD_NUMBER_OR_RANGE); return
    done = skipped = 0
    for number in numbers:
        account = database.get_account(number)
        if not account or account["status"] != "inactive":
            skipped += 1
            continue
        database.set_account_status(number, "free", clear_rental=True)
        await _edit_account_card(bot, account)
        done += 1
    extra = f" Пропущено: {skipped}." if skipped else ""
    await message.answer(f"✅ Активировано: {done}.{extra}")


async def _cmd_deactivate(message: Message, bot: Bot, args: str) -> None:
    if not database.is_admin(message.from_user.id):
        await message.answer(msg.NOT_ADMIN); return
    numbers = _parse_number_or_range(args)
    if not numbers:
        await message.answer(msg.BAD_NUMBER_OR_RANGE); return
    done = skipped = 0
    for number in numbers:
        account = database.get_account(number)
        if not account or account["status"] in ("busy", "inactive"):
            skipped += 1
            continue
        database.set_account_status(number, "inactive", clear_rental=True)
        await _edit_account_card(bot, account)
        done += 1
    extra = f" Пропущено (заняты/не найдены/уже неактивны): {skipped}." if skipped else ""
    await message.answer(f"⚪ Деактивировано: {done}.{extra}")


async def _cmd_vyvod(message: Message) -> None:
    if not database.is_admin(message.from_user.id):
        await message.answer(msg.NOT_ADMIN); return
    ts = database.add_withdrawal_point(message.from_user.id)
    when = timeutils.format_msk(database.parse_dt(ts))
    await message.answer(msg.WITHDRAWAL_SET.format(when=when))


async def _cmd_cancel_vyvod(message: Message) -> None:
    if not database.is_admin(message.from_user.id):
        await message.answer(msg.NOT_ADMIN); return
    removed = database.cancel_last_withdrawal_point()
    if not removed:
        await message.answer(msg.WITHDRAWAL_CANCEL_NONE); return
    when = timeutils.format_msk(database.parse_dt(removed["created_at"]))
    settings = database.get_settings()
    new_point = (
        timeutils.format_msk(database.parse_dt(settings["reference_point"]))
        if settings["reference_point"] else "начало отсчёта (выводов больше нет)"
    )
    await message.answer(msg.WITHDRAWAL_CANCELLED.format(when=when, new_point=new_point))


async def _cmd_owner(message: Message, args: str, settings) -> None:
    if not database.is_admin(message.from_user.id):
        await message.answer(msg.NOT_ADMIN); return
    parts = args.split()
    if not parts or not parts[0].isdigit():
        await message.answer(msg.USAGE_OWNER.format(default=int(settings["default_owner_pct"]))); return
    number = int(parts[0])
    account = database.get_account(number)
    if not account:
        await message.answer(msg.ACCOUNT_NOT_FOUND); return
    if len(parts) < 2:
        await message.answer(msg.USAGE_OWNER.format(default=int(settings["default_owner_pct"]))); return
    nick_token = parts[1]
    if len(parts) > 2:
        pct = _parse_number(parts[2])
        if pct is None:
            await message.answer(f"Не понял процент «{parts[2]}» - напишите просто числом, например 85."); return
    else:
        pct = settings["default_owner_pct"]
    nick_row = database.get_user_by_nickname(nick_token)
    if not nick_row:
        await message.answer(msg.OWNER_NICK_NOT_FOUND); return

    database.upsert_account_owner(number, nick_row["user_id"], pct)

    others = [o for o in database.get_account_owners(number) if o["owner_user_id"] != nick_row["user_id"]]
    extra = ""
    if others:
        names = ", ".join(
            f"{o['nickname'] or ('id' + str(o['owner_user_id']))} "
            f"({stats.fmt_pct(o['owner_pct'] if o['owner_pct'] is not None else settings['default_owner_pct'])}%)"
            for o in others
        )
        extra = f"\nОстальные владельцы этого аккаунта не изменились: {names}"
    await message.answer(
        msg.OWNER_SET.format(number=number, nick=nick_row["nickname"], pct=stats.fmt_pct(pct)) + extra
    )


async def _cmd_remove_owner(message: Message, args: str) -> None:
    if not database.is_admin(message.from_user.id):
        await message.answer(msg.NOT_ADMIN); return
    parts = args.split()
    if len(parts) < 2 or not parts[0].isdigit():
        await message.answer("Формат: .убрать владельца НОМЕР НИК"); return
    number = int(parts[0])
    nick_row = database.get_user_by_nickname(parts[1])
    if not nick_row:
        await message.answer(msg.OWNER_NICK_NOT_FOUND); return
    removed = database.remove_account_owner(number, nick_row["user_id"])
    if removed:
        await message.answer(f"✅ {nick_row['nickname']} больше не владелец аккаунта {number}.")
    else:
        await message.answer(f"{nick_row['nickname']} и не был владельцем аккаунта {number} - нечего убирать.")


async def _cmd_delete_account(message: Message, bot: Bot, args: str) -> None:
    if not database.is_admin(message.from_user.id):
        await message.answer(msg.NOT_ADMIN); return
    numbers = _parse_number_or_range(args)
    if not numbers:
        await message.answer(msg.BAD_NUMBER_OR_RANGE); return
    deleted, skipped = [], 0
    for number in numbers:
        account = database.get_account(number)
        if not account or account["status"] == "busy":
            skipped += 1
            continue
        removed = database.delete_account(number)
        if removed:
            async def _do(
                n=number,
                chat_id=removed["chat_id"],
                mid=removed["message_id"],
            ):
                try:
                    if mid:
                        await bot.delete_message(chat_id=chat_id, message_id=mid)
                except Exception:
                    logger.exception("Не удалось удалить карточку аккаунта %s из рабочего чата", n)
            await ratelimit.enqueue(_do, priority=0)
        deleted.append(number)
    text = f"🗑 Удалено аккаунтов: {len(deleted)}."
    if deleted:
        text += f" ({', '.join(str(n) for n in deleted)})"
    if skipped:
        text += f" Пропущено (заняты сейчас или не найдены): {skipped}."
    text += "\nИстория их сдач в статистике сохранена."
    await message.answer(text)


async def _cmd_reg(message: Message, args: str) -> None:
    if not database.is_admin(message.from_user.id):
        await message.answer(msg.NOT_ADMIN); return
    target_id, target_username, nickname = _resolve_target_person(message, args)
    if not target_id or not nickname:
        await message.answer(msg.USAGE_REG); return
    result = database.set_nickname(target_id, nickname, message.from_user.id)
    mention = f"@{target_username}" if target_username else f"id{target_id}"
    if result == "taken":
        await message.answer(msg.NICK_TAKEN.format(nick=nickname))
    elif result == "renamed":
        await message.answer(msg.NICK_RENAMED.format(mention=mention, nick=nickname))
    else:
        await message.answer(msg.NICK_CREATED.format(mention=mention, nick=nickname))


async def _cmd_spisok(message: Message) -> None:
    if not database.is_admin(message.from_user.id):
        await message.answer(msg.NOT_ADMIN); return
    rows = database.get_all_nicknames()
    if not rows:
        await message.answer("Пока никому не выдан псевдоним."); return
    lines = ["<b>Псевдонимы:</b>", "<blockquote expandable>"]
    for r in rows:
        uname = f"@{r['known_username']}" if r["known_username"] else f"id{r['user_id']}"
        lines.append(f"{html.escape(uname)} — {html.escape(r['nickname'])}")
    lines.append("</blockquote>")
    await message.answer("\n".join(lines), parse_mode="HTML")


async def _cmd_spisok_vladeltsev(message: Message, settings) -> None:
    if not database.is_admin(message.from_user.id):
        await message.answer(msg.NOT_ADMIN); return
    if not settings["active_chat_id"]:
        await message.answer(msg.NO_ACTIVE_CHAT); return
    rows = database.get_all_owned_accounts(settings["active_chat_id"])
    if not rows:
        await message.answer("Пока ни у одного аккаунта нет владельца."); return

    grouped = {}
    for r in rows:
        grouped.setdefault(r["account_number"], []).append(r)

    lines = ["<b>Владельцы аккаунтов:</b>", "<blockquote expandable>"]
    for number in sorted(grouped.keys()):
        parts = []
        for r in grouped[number]:
            nick = r["nickname"] if r["nickname"] else f"id{r['owner_user_id']}"
            pct = r["owner_pct"] if r["owner_pct"] is not None else settings["default_owner_pct"]
            parts.append(f"{html.escape(nick)} ({stats.fmt_pct(pct)}%)")
        lines.append(f"№{number} — " + ", ".join(parts))
    lines.append("</blockquote>")
    await message.answer("\n".join(lines), parse_mode="HTML")


async def _cmd_spisok_stavok(message: Message, settings) -> None:
    if not database.is_admin(message.from_user.id):
        await message.answer(msg.NOT_ADMIN); return
    rows = database.get_all_nicknames()
    if not rows:
        await message.answer("Пока никому не выдан псевдоним."); return
    lines = ["<b>Ставки за сдачу:</b>", "<blockquote expandable>"]
    for r in rows:
        if r["agent_pct"] is not None:
            pct_text = f"{stats.fmt_pct(r['agent_pct'])}%"
        else:
            pct_text = f"{stats.fmt_pct(settings['default_agent_pct'])}% (по умолчанию)"
        lines.append(f"{html.escape(r['nickname'])} — {pct_text}")
    lines.append("</blockquote>")
    await message.answer("\n".join(lines), parse_mode="HTML")


async def _cmd_rate(message: Message, args: str) -> None:
    if not database.is_admin(message.from_user.id):
        await message.answer(msg.NOT_ADMIN); return
    value = _parse_number(args)
    if value is None:
        await message.answer("Формат: .курс ЧИСЛО (например .курс 90)"); return
    database.set_exchange_rate(value)
    await message.answer(msg.RATE_SET.format(rate=stats.fmt_pct(value)))


async def _cmd_default_agent_pct(message: Message, args: str) -> None:
    if not database.is_admin(message.from_user.id):
        await message.answer(msg.NOT_ADMIN); return
    parts = args.split()
    usage = (
        "Формат: .процент агента ЧИСЛО - по умолчанию для новых\n"
        "или .процент агента всем ЧИСЛО - переставить сразу всем агентам"
    )

    # "всем ЧИСЛО" - обновляет и умолчание, и индивидуальные ставки всех агентов разом.
    if len(parts) >= 2 and parts[0].lower() == "всем":
        value = _parse_number(parts[1])
        if value is None:
            await message.answer(usage); return
        database.set_default_agent_pct(value)
        count = database.set_agent_pct_for_all(value)
        await message.answer(msg.AGENT_RATE_SET_ALL.format(pct=stats.fmt_pct(value), count=count))
        return

    value = _parse_number(args)
    if value is None:
        await message.answer(usage); return
    database.set_default_agent_pct(value)
    await message.answer(msg.DEFAULT_AGENT_PCT_SET.format(pct=stats.fmt_pct(value)))


async def _cmd_default_owner_pct(message: Message, args: str) -> None:
    if not database.is_admin(message.from_user.id):
        await message.answer(msg.NOT_ADMIN); return
    parts = args.split()
    usage = (
        "Формат:\n"
        ".процент владельца ЧИСЛО - по умолчанию для новых записей\n"
        ".процент владельца всем ЧИСЛО - сразу всем владельцам на всех аккаунтах\n"
        ".процент владельца НИК ЧИСЛО (или ответом на сообщение человека + ЧИСЛО) - "
        "конкретному владельцу на всех ЕГО аккаунтах"
    )

    # "всем ЧИСЛО" - вообще всем записям владелец-аккаунт разом, плюс умолчание.
    if len(parts) >= 2 and parts[0].lower() == "всем":
        value = _parse_number(parts[1])
        if value is None:
            await message.answer(usage); return
        database.set_default_owner_pct(value)
        count = database.set_owner_pct_for_all(value)
        await message.answer(msg.OWNER_PCT_SET_ALL.format(pct=stats.fmt_pct(value), count=count))
        return

    # Ответ на сообщение человека, либо первое слово - не число (значит, ник или
    # @username) - конкретному владельцу на всех ЕГО аккаунтах разом.
    if message.reply_to_message or (parts and _parse_number(parts[0]) is None):
        target_id, _, rest = _resolve_target_person(message, args)
        if not target_id and rest.split():
            nick_row = database.get_user_by_nickname(rest.split()[0])
            if nick_row:
                target_id = nick_row["user_id"]
                rest = " ".join(rest.split()[1:])
        value = _parse_number(rest.split()[-1]) if rest.split() else None
        if not target_id or value is None:
            await message.answer(usage); return
        nick_row = database.get_nickname(target_id)
        nick_label = nick_row["nickname"] if nick_row else f"id{target_id}"
        count = database.set_owner_pct_for_user(target_id, value)
        if count == 0:
            await message.answer(msg.OWNER_PCT_SET_FOR_USER_NONE.format(nick=nick_label, nick_token=nick_label))
        else:
            await message.answer(msg.OWNER_PCT_SET_FOR_USER.format(nick=nick_label, pct=stats.fmt_pct(value), count=count))
        return

    # Иначе - просто число: старое поведение, процент по умолчанию для новых записей.
    value = _parse_number(args)
    if value is None:
        await message.answer(usage); return
    database.set_default_owner_pct(value)
    await message.answer(msg.DEFAULT_OWNER_PCT_SET.format(pct=stats.fmt_pct(value)))


async def _cmd_agent_rate(message: Message, args: str) -> None:
    if not database.is_admin(message.from_user.id):
        await message.answer(msg.NOT_ADMIN); return
    target_id, _, rest = _resolve_target_person(message, args)
    pct_str = rest.split()[-1] if rest.split() else ""
    pct = _parse_number(pct_str)
    if pct is None:
        await message.answer("Формат: ответом на сообщение человека - .ставка ПРОЦЕНТ\nили .ставка НИК ПРОЦЕНТ\nили .ставка @username ПРОЦЕНТ")
        return
    if not target_id and rest.split():
        nick_row = database.get_user_by_nickname(rest.split()[0])
        if nick_row:
            target_id = nick_row["user_id"]
    if not target_id:
        await message.answer(msg.NICK_OR_USER_NOT_FOUND); return
    ok = database.set_agent_pct(target_id, pct)
    if not ok:
        await message.answer(msg.NICK_REQUIRED_FOR_RATE); return
    nick = database.get_nickname(target_id)["nickname"]
    await message.answer(msg.AGENT_RATE_SET.format(nick=nick, pct=stats.fmt_pct(pct)))


# Запас от жёсткого лимита Telegram в 4096 символов на сообщение - под HTML-теги
# заголовка/цитаты и нумерацию частей, чтобы точно ничего не обрезалось API.
_MAX_MESSAGE_CHARS = 3500
# Плюс отдельно - не больше стольки строк в одном сообщении, для предсказуемости
# (даже если по символам ещё влезло бы). Смотря что наступит раньше.
_MAX_ITEMS_PER_CHUNK = 80


async def _send_list_message(message: Message, header: str, lines: list, empty_text: str) -> None:
    """
    Отправляет заголовок + список строк одной цитатой <blockquote expandable>.
    Если список длинный - режет на несколько сообщений подряд, не больше
    _MAX_ITEMS_PER_CHUNK строк и не больше _MAX_MESSAGE_CHARS символов в каждом
    (что из двух наступит раньше) - каждое сообщение само по себе корректный
    HTML с закрытой цитатой и пометкой "(часть N/M)" в заголовке. Ничего не
    обрезается и не теряется, просто уходит несколькими сообщениями вместо одного.
    """
    if not lines:
        await message.answer(empty_text)
        return
    wrapper_len = len("<blockquote expandable>\n\n</blockquote>")
    chunks = [[]]
    cur_len = len(header) + wrapper_len
    for line in lines:
        add_len = len(line) + 1
        over_chars = cur_len + add_len > _MAX_MESSAGE_CHARS
        over_items = len(chunks[-1]) >= _MAX_ITEMS_PER_CHUNK
        if chunks[-1] and (over_chars or over_items):
            chunks.append([])
            cur_len = wrapper_len
        chunks[-1].append(line)
        cur_len += add_len

    total = len(chunks)
    for i, chunk in enumerate(chunks, 1):
        part_header = header if total == 1 else f"{header} (часть {i}/{total})"
        text = f"{part_header}\n<blockquote expandable>\n" + "\n".join(chunk) + "\n</blockquote>"
        await message.answer(text, parse_mode="HTML")


async def _cmd_list_bookings(message: Message, args: str) -> None:
    if not database.is_admin(message.from_user.id):
        await message.answer(msg.NOT_ADMIN); return
    target_id, target_username, _ = _resolve_target_person(message, args)
    if not target_id:
        await message.answer(msg.USER_NOT_FOUND); return
    settings = database.get_settings()
    if not settings["active_chat_id"]:
        await message.answer(msg.NO_ACTIVE_CHAT); return
    rentals = database.get_active_rentals_for_user(settings["active_chat_id"], target_id, limit=15)
    if not rentals:
        await message.answer(msg.ADMIN_REMOVED_NONE); return
    label = database.display_name(target_id, target_username)
    lines = []
    for r in rentals:
        when = timeutils.format_msk(database.parse_dt(r["booking_time"]))
        price = f"{int(r['price'])}₽" if r["price"] is not None else "без цены"
        lines.append(f"#{r['id']} · акк.{r['account_number']} · {when} · {price}")
    header = f"<b>Сдачи {stats.h(label)}</b>:"
    await _send_list_message(message, header, lines, msg.ADMIN_REMOVED_NONE)
    await message.answer("Удалить конкретную запись: .remove booking НОМЕР")


async def _cmd_remove_last(message: Message, args: str) -> None:
    if not database.is_admin(message.from_user.id):
        await message.answer(msg.NOT_ADMIN); return
    target_id, _, rest = _resolve_target_person(message, args)
    n_str = rest.strip() if message.reply_to_message else (args.strip().rsplit(maxsplit=1)[-1] if args.strip() else "")
    if not target_id or not n_str.isdigit():
        await message.answer(msg.BAD_REMOVE_LAST_ARGS); return
    settings = database.get_settings()
    if not settings["active_chat_id"]:
        await message.answer(msg.NO_ACTIVE_CHAT); return
    rentals = database.get_active_rentals_for_user(settings["active_chat_id"], target_id, limit=int(n_str))
    for r in rentals:
        database.admin_remove_rental(r["id"], message.from_user.id)
    if rentals:
        await message.answer(msg.ADMIN_REMOVED_LAST.format(count=len(rentals)))
    else:
        await message.answer(msg.ADMIN_REMOVED_NONE)


async def _cmd_remove_booking(message: Message, args: str) -> None:
    if not database.is_admin(message.from_user.id):
        await message.answer(msg.NOT_ADMIN); return
    if not args.strip().isdigit():
        await message.answer(msg.BAD_REMOVE_BOOKING_ARGS); return
    rental_id = int(args.strip())
    rental = database.get_rental(rental_id)
    if not rental:
        await message.answer(msg.BOOKING_NOT_FOUND); return
    if rental["status"] != "active":
        await message.answer(msg.BOOKING_ALREADY_REMOVED); return
    database.admin_remove_rental(rental_id, message.from_user.id)
    price = f"{int(rental['price'])}₽" if rental["price"] is not None else "без цены"
    await message.answer(msg.ADMIN_REMOVED_ONE.format(id=rental_id, account=rental["account_number"], price=price))


async def _cmd_sdachi(message: Message, args: str, settings) -> None:
    if not settings["active_chat_id"]:
        await message.answer(msg.NO_ACTIVE_CHAT); return
    chat_id = settings["active_chat_id"]
    parts = args.split()
    target_id = message.from_user.id
    target_label = database.display_name(target_id, message.from_user.username)
    since, remaining = stats.extract_period(parts)
    if remaining:
        if not database.is_admin(message.from_user.id):
            await message.answer(msg.NOT_ADMIN); return
        resolved_id, resolved_label = stats.resolve_by_nick_or_username(remaining[0])
        if not resolved_id:
            await message.answer(msg.NICK_OR_USER_NOT_FOUND); return
        target_id, target_label = resolved_id, resolved_label

    rentals = database.get_priced_rentals_for_user(chat_id, target_id, since)
    if not rentals:
        await message.answer(msg.NO_RENTALS_FOUND); return
    header = f"<b>{stats.h(target_label)}</b>, сдач: {len(rentals)}"
    await _send_list_message(message, header, stats.rentals_lines(rentals), msg.NO_RENTALS_FOUND)


async def _cmd_sdachi_vseh(message: Message, args: str, settings) -> None:
    if not database.is_admin(message.from_user.id):
        await message.answer(msg.NOT_ADMIN); return
    if not settings["active_chat_id"]:
        await message.answer(msg.NO_ACTIVE_CHAT); return
    since, _ = stats.extract_period(args.split()) if args.strip() else (None, [])
    rentals = database.get_all_priced_rentals(settings["active_chat_id"], since)
    if not rentals:
        await message.answer(msg.NO_RENTALS_FOUND); return
    header = f"<b>Все сдачи</b>, сдач: {len(rentals)}"
    await _send_list_message(message, header, stats.rentals_lines(rentals, show_who=True), msg.NO_RENTALS_FOUND)


async def _cmd_sdachi_accounta(message: Message, args: str, settings) -> None:
    if not settings["active_chat_id"]:
        await message.answer(msg.NO_ACTIVE_CHAT); return
    parts = args.split()
    if not parts or not parts[0].isdigit():
        await message.answer(msg.BAD_NUMBER_OR_RANGE); return
    number = int(parts[0])
    since, _ = stats.extract_period(parts[1:]) if len(parts) > 1 else (None, [])
    rentals = database.get_priced_rentals_for_account(settings["active_chat_id"], number, since)
    if not rentals:
        await message.answer(msg.NO_RENTALS_FOUND); return
    header = f"<b>Аккаунт {number}</b>, сдач: {len(rentals)}"
    await _send_list_message(message, header, stats.rentals_lines(rentals, show_who=True), msg.NO_RENTALS_FOUND)


async def _cmd_account_stats(message: Message, args: str, settings) -> None:
    if not settings["active_chat_id"]:
        await message.answer(msg.NO_ACTIVE_CHAT); return
    chat_id = settings["active_chat_id"]
    args = args.strip()
    since = None
    if args:
        since, remaining = stats.extract_period(args.split())
        if not since or remaining:
            await message.answer(msg.BAD_PERIOD_ARGS); return
    rows = database.count_priced_rentals_by_account(chat_id, since)
    if not rows:
        await message.answer(msg.NO_ACCOUNTS_FOUND); return
    period_txt = f" за {stats.h(args)}" if args else " за всё время"
    header = f"<b>Статистика аккаунтов{period_txt}</b>, аккаунтов: {len(rows)}"
    lines = [f"№{r['account_number']} · {r['cnt']} раз(а)" for r in rows]
    await _send_list_message(message, header, lines, msg.NO_ACCOUNTS_FOUND)


async def _cmd_summary_custom(message: Message, args: str, settings) -> None:
    chat_id = settings["active_chat_id"]
    if not chat_id:
        await message.answer(msg.NO_ACTIVE_CHAT); return
    since, remaining = stats.extract_period(args.split())
    if not since or remaining:
        await message.answer(msg.BAD_PERIOD_ARGS); return
    header = f"Сводка за {stats.h(args.strip())}"
    text = stats.build_period_summary_text(chat_id, since, header)
    await message.answer(text, parse_mode="HTML")


_MAX_SUMMARY_DAYS = 60
_MAX_SUMMARY_WEEKS = 26
_MAX_SUMMARY_MONTHS = 24


async def _cmd_summary_by_days(message: Message, args: str, settings) -> None:
    chat_id = settings["active_chat_id"]
    if not chat_id:
        await message.answer(msg.NO_ACTIVE_CHAT); return
    days = stats.parse_days_count(args)
    if days is None:
        await message.answer(msg.USAGE_SUMMARY_BY_DAYS); return
    if days > _MAX_SUMMARY_DAYS:
        await message.answer(msg.SUMMARY_PERIOD_TOO_LONG.format(max=f"{_MAX_SUMMARY_DAYS} дней")); return
    text = stats.build_days_summary_text(chat_id, days)
    await message.answer(text, parse_mode="HTML")


async def _cmd_summary_by_weeks(message: Message, args: str, settings) -> None:
    chat_id = settings["active_chat_id"]
    if not chat_id:
        await message.answer(msg.NO_ACTIVE_CHAT); return
    arg = args.strip()
    if not arg.isdigit() or int(arg) < 1:
        await message.answer(msg.USAGE_SUMMARY_BY_WEEKS); return
    weeks = int(arg)
    if weeks > _MAX_SUMMARY_WEEKS:
        await message.answer(msg.SUMMARY_PERIOD_TOO_LONG.format(max=f"{_MAX_SUMMARY_WEEKS} недель")); return
    text = stats.build_weeks_summary_text(chat_id, weeks)
    await message.answer(text, parse_mode="HTML")


async def _cmd_summary_by_months(message: Message, args: str, settings) -> None:
    chat_id = settings["active_chat_id"]
    if not chat_id:
        await message.answer(msg.NO_ACTIVE_CHAT); return
    arg = args.strip()
    if not arg.isdigit() or int(arg) < 1:
        await message.answer(msg.USAGE_SUMMARY_BY_MONTHS); return
    months = int(arg)
    if months > _MAX_SUMMARY_MONTHS:
        await message.answer(msg.SUMMARY_PERIOD_TOO_LONG.format(max=f"{_MAX_SUMMARY_MONTHS} месяцев")); return
    text = stats.build_months_summary_text(chat_id, months)
    await message.answer(text, parse_mode="HTML")


_SHOW_RENTALS_RE = re.compile(r"\+\s*сдачи\s*$", re.IGNORECASE)


def _strip_show_rentals_flag(text: str):
    """Убирает необязательный хвост '+ сдачи' (или '+сдачи') у команды
    .сколько ... . Если он был - вернём остаток команды и True."""
    m = _SHOW_RENTALS_RE.search(text)
    if not m:
        return text, False
    return text[:m.start()].strip(), True


async def _send_salary_rentals_list(message: Message, label: str, rentals: list) -> None:
    if not rentals:
        return
    header = f"<b>Сдачи {stats.h(label)}</b>, сдач: {len(rentals)}"
    await _send_list_message(message, header, stats.rentals_lines(rentals), msg.NO_RENTALS_FOUND)


async def _cmd_skolko(message: Message, args: str, settings) -> None:
    args = args.strip()
    args, show_rentals = _strip_show_rentals_flag(args)
    low = args.lower()
    chat_id = settings["active_chat_id"]
    if not chat_id:
        await message.answer(msg.NO_ACTIVE_CHAT); return

    if low.startswith("я получу"):
        rest = args[len("я получу"):].strip()
        since, until, ok = stats.resolve_ongoing_period(rest, settings)
        if not ok:
            await message.answer(msg.NOT_ENOUGH_WITHDRAWAL_HISTORY.format(need=rest, have=len(database.get_withdrawal_points(50))))
            return
        label = database.display_name(message.from_user.id, message.from_user.username)
        text, rentals = stats.calc_salary_text(chat_id, message.from_user.id, label, since, until, settings, "в процессе, с последнего вывода" if not rest else "")
        await message.answer(text, parse_mode="HTML")
        if show_rentals:
            await _send_salary_rentals_list(message, label, rentals)

    elif low.startswith("я получил"):
        rest = args[len("я получил"):].strip()
        since, until, ok = stats.resolve_closed_period(rest)
        if not ok:
            n = int(rest) if rest.isdigit() else 1
            await message.answer(msg.NOT_ENOUGH_WITHDRAWAL_HISTORY.format(need=n + 1, have=len(database.get_withdrawal_points(50))))
            return
        label = database.display_name(message.from_user.id, message.from_user.username)
        period_label = f"закрытый период: {timeutils.format_msk(database.parse_dt(since))} — {timeutils.format_msk(database.parse_dt(until))} МСК"
        text, rentals = stats.calc_salary_text(chat_id, message.from_user.id, label, since, until, settings, period_label)
        await message.answer(text, parse_mode="HTML")
        if show_rentals:
            await _send_salary_rentals_list(message, label, rentals)

    elif low.startswith("получит"):
        if not database.is_admin(message.from_user.id):
            await message.answer(msg.NOT_ADMIN); return
        rest = args[len("получит"):].strip()
        parts = rest.split(maxsplit=1)
        if not parts:
            await message.answer(msg.NICK_OR_USER_NOT_FOUND); return
        target_id, target_label = stats.resolve_by_nick_or_username(parts[0])
        if not target_id:
            await message.answer(msg.NICK_OR_USER_NOT_FOUND); return
        period = parts[1] if len(parts) > 1 else ""
        since, until, ok = stats.resolve_ongoing_period(period, settings)
        if not ok:
            await message.answer(msg.NOT_ENOUGH_WITHDRAWAL_HISTORY.format(need=period, have=len(database.get_withdrawal_points(50))))
            return
        text, rentals = stats.calc_salary_text(chat_id, target_id, target_label, since, until, settings, "в процессе, с последнего вывода" if not period else "")
        await message.answer(text, parse_mode="HTML")
        if show_rentals:
            await _send_salary_rentals_list(message, target_label, rentals)

    elif low.startswith("получил"):
        if not database.is_admin(message.from_user.id):
            await message.answer(msg.NOT_ADMIN); return
        rest = args[len("получил"):].strip()
        parts = rest.split(maxsplit=1)
        if not parts:
            await message.answer(msg.NICK_OR_USER_NOT_FOUND); return
        target_id, target_label = stats.resolve_by_nick_or_username(parts[0])
        if not target_id:
            await message.answer(msg.NICK_OR_USER_NOT_FOUND); return
        n_arg = parts[1] if len(parts) > 1 else ""
        since, until, ok = stats.resolve_closed_period(n_arg)
        if not ok:
            n = int(n_arg) if n_arg.isdigit() else 1
            await message.answer(msg.NOT_ENOUGH_WITHDRAWAL_HISTORY.format(need=n + 1, have=len(database.get_withdrawal_points(50))))
            return
        period_label = f"закрытый период: {timeutils.format_msk(database.parse_dt(since))} — {timeutils.format_msk(database.parse_dt(until))} МСК"
        text, rentals = stats.calc_salary_text(chat_id, target_id, target_label, since, until, settings, period_label)
        await message.answer(text, parse_mode="HTML")
        if show_rentals:
            await _send_salary_rentals_list(message, target_label, rentals)

    else:
        await message.answer(
            "Форматы:\n"
            ".сколько я получу [период] [+ сдачи] - в процессе, с последнего вывода\n"
            ".сколько я получил [N] [+ сдачи] - итог за закрытый период (между N+1-м и N-м с конца выводом)\n"
            "Админ: .сколько получит НИК [период] [+ сдачи] / .сколько получил НИК [N] [+ сдачи]\n"
            "Добавьте в конце «+ сдачи», чтобы отдельным сообщением приложить список сдач."
        )


async def _cmd_vyplaty(message: Message, args: str, settings) -> None:
    """Команда для админов, работает только в основном чате (не в личке с
    ботом): сколько было сдач и на какую сумму за период, сколько в рублях
    заработал каждый зарегистрированный человек (сдачи + свои аккаунты
    вместе), и сколько всего должны получить все работники. Одним обычным
    сообщением, без цитаты - агентов немного, лимит Telegram тут не грозит."""
    if message.chat.type == "private":
        return
    if not database.is_admin(message.from_user.id):
        await message.answer(msg.NOT_ADMIN); return
    chat_id = settings["active_chat_id"]
    if not chat_id:
        await message.answer(msg.NO_ACTIVE_CHAT); return

    args = args.strip()
    if not args:
        since, until = settings["reference_point"], None
        period_label = "с последнего вывода"
    elif args.isdigit():
        since, until, ok = stats.resolve_closed_period(args)
        if not ok:
            n = int(args)
            await message.answer(
                msg.NOT_ENOUGH_WITHDRAWAL_HISTORY.format(need=n + 1, have=len(database.get_withdrawal_points(50)))
            )
            return
        period_label = (
            f"закрытый период: {timeutils.format_msk(database.parse_dt(since))} — "
            f"{timeutils.format_msk(database.parse_dt(until))} МСК"
        )
    else:
        await message.answer(msg.PAYOUTS_USAGE)
        return

    text = stats.build_payouts_text(chat_id, since, until, period_label, settings)
    await message.answer(text, parse_mode="HTML")


async def _cmd_manual_summary(message: Message, kind: str, settings) -> None:
    chat_id = settings["active_chat_id"]
    if not chat_id:
        await message.answer(msg.NO_ACTIVE_CHAT); return
    now = timeutils.now_utc()
    if kind == "day":
        since = (now - timedelta(days=1)).isoformat()
        text = stats.build_daily_summary_text(chat_id, since)
    elif kind == "week":
        since = (now - timedelta(days=7)).isoformat()
        text = stats.build_period_summary_text(chat_id, since, msg.WEEKLY_SUMMARY_HEADER)
    else:
        since = (now - timedelta(days=30)).isoformat()
        text = stats.build_period_summary_text(chat_id, since, msg.MONTHLY_SUMMARY_HEADER)
    await message.answer(text, parse_mode="HTML")


# ============================== ЛИЧКА: ПАНЕЛЬ (осталась только здесь) ==============================

def _panel_keyboard(settings) -> InlineKeyboardMarkup:
    chats = database.get_known_chats()
    rows = []
    for c in chats:
        mark = "✅ " if c["chat_id"] == settings["active_chat_id"] else ""
        rows.append([InlineKeyboardButton(text=f"{mark}{c['title']}", callback_data=f"panel:select:{c['chat_id']}")])
    pause_label = "▶️ Снять паузу" if settings["is_paused"] else "⏸ Пауза"
    stop_label = "✅ Возобновить работу" if settings["is_stopped"] else "🛑 Полная остановка"
    rows.append([InlineKeyboardButton(text=pause_label, callback_data="panel:togglepause")])
    rows.append([InlineKeyboardButton(text=stop_label, callback_data="panel:togglestop")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    if message.chat.type != "private":
        return
    if not database.is_admin(message.from_user.id):
        await message.answer("Это приватная панель управления ботом, доступа у вас нет.")
        return
    if not database.get_known_chats():
        await message.answer(msg.NO_KNOWN_CHATS)
        return
    settings = database.get_settings()
    await message.answer("Панель управления:", reply_markup=_panel_keyboard(settings))


@router.callback_query(F.data.startswith("panel:"))
async def panel_callback(callback: CallbackQuery) -> None:
    if not database.is_admin(callback.from_user.id):
        await callback.answer("Нет прав.", show_alert=True)
        return
    parts = callback.data.split(":", 2)
    action = parts[1]
    if action == "select":
        database.set_active_chat(int(parts[2]))
    elif action == "togglepause":
        s = database.get_settings()
        database.set_paused(not s["is_paused"])
    elif action == "togglestop":
        s = database.get_settings()
        database.set_stopped(not s["is_stopped"])

    settings = database.get_settings()
    await callback.message.edit_text("Панель управления:", reply_markup=_panel_keyboard(settings))
    await callback.answer()


@router.my_chat_member()
async def on_bot_membership_changed(update) -> None:
    chat = update.chat
    if chat.type not in ("group", "supergroup"):
        return
    new_status = update.new_chat_member.status
    if new_status in ("member", "administrator"):
        database.upsert_known_chat(chat.id, chat.title or str(chat.id))
    elif new_status in ("left", "kicked"):
        database.remove_known_chat(chat.id)
