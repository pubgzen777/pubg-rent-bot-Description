"""Навигационный список канала со ссылками на вручную ведущиеся карточки.

Бот не создаёт, не редактирует и не удаляет сами карточки аккаунтов в канале.
Таблица showcase_accounts хранится только как неизменяемая карта старых ссылок.
"""
import logging
import re

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import LinkPreviewOptions

import database
import timeutils

logger = logging.getLogger(__name__)


def _enum_value(value):
    return getattr(value, "value", value)


async def validate_channel_access(bot, target) -> tuple[int, str]:
    """Возвращает (числовой id, название) или поднимает понятную ошибку."""
    if target is None:
        raise ValueError("Канал не сохранён в базе бота.")

    try:
        chat = await bot.get_chat(target)
    except Exception as exc:
        logger.exception("[showcase] не удалось открыть канал %r", target)
        raise ValueError(
            "Не удалось открыть канал. Проверьте его @username/ID и убедитесь, "
            "что бот уже добавлен туда администратором."
        ) from exc

    if _enum_value(chat.type) != "channel":
        raise ValueError("Указанная цель не является Telegram-каналом.")

    try:
        me = await bot.get_me()
        member = await bot.get_chat_member(chat.id, me.id)
    except Exception as exc:
        logger.exception("[showcase] не удалось проверить права в канале %s", chat.id)
        raise ValueError("Не удалось проверить права бота в канале.") from exc

    status = _enum_value(member.status)
    if status != "creator":
        if status != "administrator":
            raise ValueError("Бот должен быть администратором выбранного канала.")
        required = {
            "can_post_messages": "публиковать сообщения",
            "can_edit_messages": "редактировать сообщения",
            "can_delete_messages": "удалять сообщения",
        }
        missing = [label for attr, label in required.items() if not getattr(member, attr, False)]
        if missing:
            raise ValueError("Боту не хватает прав в канале: " + ", ".join(missing) + ".")

    return int(chat.id), (chat.title or str(chat.id))


def _message_missing(exc: TelegramBadRequest) -> bool:
    text = str(exc).lower()
    return any(part in text for part in (
        "message to edit not found",
        "message to delete not found",
        "message_id_invalid",
        "message identifier is not specified",
    ))


def _message_link(channel_id: int, message_id: int, username: str = None) -> str:
    if username:
        return f"https://t.me/{username.lstrip('@')}/{message_id}"
    raw_id = str(channel_id)
    internal_id = raw_id[4:] if raw_id.startswith("-100") else str(abs(channel_id))
    return f"https://t.me/c/{internal_id}/{message_id}"


_STYLED_DIGITS = str.maketrans({
    "0": "𝟬", "1": "𝟭", "2": "𝟮", "3": "𝟯", "4": "𝟰",
    "5": "𝟱", "6": "𝟲", "7": "𝟳", "8": "𝟴", "9": "𝟵",
})


def _styled_digits(value) -> str:
    return str(value).translate(_STYLED_DIGITS)


def _account_label(number: int) -> str:
    """ACCOUNT 𝟬𝟭 для однозначных номеров, дальше — без потери цифр."""
    return "ACCOUNT " + _styled_digits(f"{number:02d}")


def _is_hidden_from_channel(account) -> bool:
    """Неактивные, а также забаненные без таймера ("затонированные") аккаунты
    в канале не показываются вообще - как будто их нет, хотя внутри бота они
    остаются активными, просто временно в бане."""
    if account["status"] == "inactive":
        return True
    state = database.get_account_state(account["account_number"])
    return bool(state) and database.is_zatonirovan(state["state_type"], state["expires_at"])


def missing_active_links(chat_id: int, channel_id: int) -> list:
    mappings = {
        row["account_number"]: row
        for row in database.get_showcase_accounts()
        if row["channel_id"] == channel_id
    }
    return [
        account["account_number"]
        for account in database.get_accounts_by_chat(chat_id)
        if not _is_hidden_from_channel(account) and account["account_number"] not in mappings
    ]


def build_account_list_text(chat_id: int, channel_id: int, username: str = None) -> str:
    """Один оформленный HTML-список активных аккаунтов со ссылками-кнопками."""
    mappings = {
        row["account_number"]: row
        for row in database.get_showcase_accounts()
        if row["channel_id"] == channel_id
    }
    account_lines = []
    missing = []
    free_count = 0
    total_active = 0
    for account in database.get_accounts_by_chat(chat_id):
        if _is_hidden_from_channel(account):
            continue
        copy = mappings.get(account["account_number"])
        if not copy:
            missing.append(account["account_number"])
            continue

        total_active += 1
        if account["status"] == "busy":
            status = "🔴"
            if account["busy_until"]:
                status += " Осталось: " + _styled_digits(
                    timeutils.format_remaining(database.parse_dt(account["busy_until"]))
                )
        else:
            status = "🟢 СВОБОДЕН"
            free_count += 1

        label = _account_label(account["account_number"])
        link = _message_link(channel_id, copy["message_id"], username)
        account_lines.append(f'<a href="{link}">{label}</a> - {status}')

    if missing:
        numbers = ", ".join(str(number) for number in missing[:10])
        suffix = "…" if len(missing) > 10 else ""
        raise ValueError(f"Нет копий активных аккаунтов: {numbers}{suffix}")
    if account_lines:
        body = "\n".join(account_lines)
    else:
        body = "Активных аккаунтов сейчас нет."

    free_line = f"Акаунтов свободно - {free_count}/{total_active}"

    text = (
        "🔰<b>СТАТУС АРЕНДЫ</b> 🔰\n\n"
        "‼️ <b><a href=\"https://t.me/ZEN_RENT\">ЛУЧШАЯ АРЕНДА В СНГ</a></b> ‼️\n\n"
        "<b>ТАЙМЕР — ВРЕМЯ ДО ОСВОБОЖДЕНИЯ АККАУНТА.</b>\n"
        f"{body}\n\n"
        "💸Принимаем любую валюту\n\n"
        f"{free_line}\n\n"
        "Ваши отзывы - @review_ZEN\n\n"
        "Для аренды писать: "
        "<a href=\"https://t.me/ZEN_adminN1\">@ZEN_adminN𝟭</a>"
    )
    # Telegram считает лимит после разбора HTML, поэтому проверяем видимый текст.
    visible_text = re.sub(r"<[^>]+>", "", text)
    if len(visible_text) > 4096:
        raise ValueError(
            "Список активных аккаунтов не помещается в одно сообщение Telegram."
        )
    return text


async def publish_new_list(bot) -> tuple[str, bool]:
    """Публикует новый список, запоминает его и затем удаляет прежний."""
    settings = database.get_settings()
    channel_id = settings["showcase_channel_id"] or settings["showcase_list_channel_id"]
    chat_id = settings["active_chat_id"]
    if not channel_id or not chat_id:
        raise ValueError("В базе не сохранены канал или рабочая группа.")

    chat = await bot.get_chat(channel_id)
    username = getattr(chat, "username", None)
    text = build_account_list_text(chat_id, channel_id, username)
    old_channel_id = settings["showcase_list_channel_id"]
    old_message_id = settings["showcase_list_message_id"]
    sent = await bot.send_message(
        chat_id=channel_id,
        text=text,
        parse_mode="HTML",
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )
    try:
        database.set_showcase_list_message(channel_id, sent.message_id)
    except Exception:
        try:
            await bot.delete_message(chat_id=channel_id, message_id=sent.message_id)
        except Exception:
            logger.exception("[showcase] не удалось убрать список после ошибки базы")
        raise

    old_deleted = True
    if old_channel_id and old_message_id and old_message_id != sent.message_id:
        try:
            await bot.delete_message(chat_id=old_channel_id, message_id=old_message_id)
        except TelegramBadRequest as exc:
            if not _message_missing(exc):
                old_deleted = False
                logger.warning("[showcase] не удалось удалить прежний список: %s", exc)
        except Exception:
            old_deleted = False
            logger.exception("[showcase] не удалось удалить прежний список")
    return "created", old_deleted


async def refresh_account_list(bot) -> str:
    """Обновляет действующий список; вызывается фоновым циклом раз в минуту."""
    settings = database.get_settings()
    channel_id = settings["showcase_list_channel_id"]
    message_id = settings["showcase_list_message_id"]
    if not channel_id or not message_id:
        return "disabled"

    chat = await bot.get_chat(channel_id)
    text = build_account_list_text(
        settings["active_chat_id"], channel_id, getattr(chat, "username", None)
    )
    try:
        await bot.edit_message_text(
            text=text,
            chat_id=channel_id,
            message_id=message_id,
            parse_mode="HTML",
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
    except TelegramBadRequest as exc:
        if "message is not modified" in str(exc).lower():
            return "unchanged"
        if _message_missing(exc):
            database.clear_showcase_list_message()
            await publish_new_list(bot)
            return "recreated"
        raise
    return "updated"


async def refresh_account_list_safely(bot) -> str:
    try:
        return await refresh_account_list(bot)
    except Exception:
        logger.exception("[showcase] не удалось обновить список аккаунтов")
        return "failed"


async def delete_account_list(bot, detach_on_failure: bool = False) -> bool:
    settings = database.get_settings()
    channel_id = settings["showcase_list_channel_id"]
    message_id = settings["showcase_list_message_id"]
    if not channel_id or not message_id:
        database.clear_showcase_list_message()
        return True
    try:
        await bot.delete_message(chat_id=channel_id, message_id=message_id)
    except TelegramBadRequest as exc:
        if not _message_missing(exc):
            logger.warning("[showcase] Telegram отказался удалить список: %s", exc)
            if detach_on_failure:
                database.clear_showcase_list_message()
            return False
    except Exception:
        logger.exception("[showcase] не удалось удалить список")
        if detach_on_failure:
            database.clear_showcase_list_message()
        return False
    database.clear_showcase_list_message()
    return True
