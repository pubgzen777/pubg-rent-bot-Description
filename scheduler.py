"""
Фоновые циклы:

- expiry_loop (раз в минуту) - три лёгкие проверки, каждая трогает только то,
  что истекло именно сейчас: обычный таймер занятости, таймер состояния
  (бан/бан метро/бан микро) и запланированные брони-напоминания.
- refresh_loop (раз в 3 минуты) - обновляет отображаемое "Осталось: ..." у всех
  занятых аккаунтов. Единственное место, которое реально упирается в лимит
  Telegram при большом числе занятых аккаунтов одновременно.
- daily_summary_loop (проверка раз в минуту, срабатывает раз в сутки в 7:00 МСК)
  - плановые сводки дня/недели/месяца, если включены командой .сводки_вкл.
- showcase_list_loop (раз в минуту) - обновляет единый навигационный список
  активных аккаунтов в канале-витрине, если он был опубликован администратором.

Досчёт после простоя бота работает сам собой везде, потому что все таймеры
хранятся как абсолютные отметки времени в базе, а не как счётчики.
"""
import asyncio
import logging
from datetime import timedelta

from aiogram import Bot

import database
import render
import ratelimit
import showcase
import timeutils
import stats
import messages as msg
from config import EXPIRY_CHECK_INTERVAL, DISPLAY_REFRESH_INTERVAL

logger = logging.getLogger(__name__)


def _make_edit_caption(bot: Bot, chat_id: int, account_number: int, message_id: int):
    """
    ВАЖНО: текст карточки берётся из базы В МОМЕНТ ФАКТИЧЕСКОГО РЕДАКТИРОВАНИЯ
    (когда очередь дошла до этой правки), а не в момент постановки в очередь.

    Это чинит "зависание" таймера на 0м: refresh_loop раз в 3 минуты ставит в
    очередь правки для ВСЕХ занятых аккаунтов и аккаунтов со спойлером сразу,
    а правки идут с паузой EDIT_PACING_DELAY между собой - при большом числе
    аккаунтов очередь может идти дольше, чем сам таймер до истечения. Если
    правка "осталось 0м" (приоритет 1, поставлена раньше) в этот момент ещё
    ждёт своей очереди, а таймер аккаунта уже истёк и expiry_loop успел
    поставить свою правку "свободен" (приоритет 0, идёт вперёд по очереди) -
    старая правка с "0м" всё равно рано или поздно выполнится и затрёт свежую
    надпись "Свободен" обратно на "Занят... Осталось: 0м", пока её не перебьёт
    следующее обновление. Раньше текст готовился заранее и такая старая правка
    несла с собой уже неактуальную картинку. Теперь же, к какому моменту очередь
    до неё ни дойдёт, она подтянет из базы то, что там лежит СЕЙЧАС - таймер,
    статус, спойлер и т.д. не тронуты, просто картинка всегда актуальная.
    """
    async def _do():
        acc = database.get_account(account_number)
        if not acc:
            return
        text = render.build_caption(acc)
        try:
            await bot.edit_message_caption(
                chat_id=chat_id, message_id=message_id, caption=text, parse_mode="HTML"
            )
        except Exception:
            logger.exception(
                "Не удалось обновить карточку аккаунта %s в рабочем чате",
                account_number,
            )
    return _do


def _make_send_text(bot: Bot, chat_id: int, text: str):
    async def _do():
        await bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML")
    return _do


async def expiry_loop(bot: Bot) -> None:
    while True:
        try:
            settings = database.get_settings()
            if not settings["is_stopped"] and settings["active_chat_id"]:
                chat_id = settings["active_chat_id"]
                now = timeutils.now_utc()

                # 1) обычные таймеры занятости
                busy_list = database.get_busy_accounts(chat_id)
                logger.info(f"[expiry_loop] now={now.isoformat()} проверяю занятых: {len(busy_list)}")
                for acc in busy_list:
                    raw_busy_until = acc["busy_until"]
                    end = database.parse_dt(raw_busy_until)
                    is_expired = bool(end and end <= now)
                    logger.info(
                        f"[expiry_loop] акк.{acc['account_number']} rental_id={acc['current_rental_id']} "
                        f"busy_until={raw_busy_until!r} parsed={end} expired={is_expired}"
                    )
                    if is_expired:
                        freed = database.expire_account_if_still_due(
                            acc["account_number"], acc["current_rental_id"]
                        )
                        logger.info(f"[expiry_loop] акк.{acc['account_number']} freed={freed}")
                        if not freed:
                            # За то время, пока читали и проверяли, аккаунт уже
                            # изменился (новая бронь/ручное освобождение) - не трогаем.
                            continue
                        await ratelimit.enqueue(
                            _make_edit_caption(bot, chat_id, acc["account_number"], acc["message_id"]),
                            priority=0,
                        )

                # 2) таймеры состояний (бан / бан метро / бан микро)
                for state in database.get_expired_states(chat_id):
                    end = database.parse_dt(state["expires_at"])
                    if end and end <= now:
                        cleared = database.clear_account_state_if_still_due(
                            state["account_number"], state["state_type"], state["set_at"]
                        )
                        if not cleared:
                            continue
                        acc = database.get_account(state["account_number"])
                        if acc:
                            await ratelimit.enqueue(
                                _make_edit_caption(bot, chat_id, acc["account_number"], acc["message_id"]),
                                priority=0,
                            )
                            ended = database.STATE_END_LABELS.get(state["state_type"], "закончилось состояние")
                            notice = msg.STATE_EXPIRED_NOTICE.format(number=state["account_number"], ended=ended)
                            await ratelimit.enqueue(_make_send_text(bot, chat_id, notice), priority=0)

                # 3) запланированные брони-напоминания
                for planned in database.get_due_planned_bookings(chat_id, now.isoformat()):
                    database.mark_planned_booking(planned["id"], "fired")
                    for_nick = f" для {planned['nickname']}" if planned["nickname"] else ""
                    text = msg.PLANNED_BOOKING_FIRED.format(number=planned["account_number"], for_nick=for_nick)
                    await ratelimit.enqueue(_make_send_text(bot, chat_id, text), priority=0)
        except Exception:
            logger.exception("[expiry_loop] ошибка в цикле")
        await asyncio.sleep(EXPIRY_CHECK_INTERVAL)


async def refresh_loop(bot: Bot) -> None:
    """
    Раз в DISPLAY_REFRESH_INTERVAL (по умолчанию 3 минуты): обновляет отображаемое
    время у занятых аккаунтов, и заодно переотправляет карточку тем аккаунтам, где
    есть спойлер с данными для входа - в надежде, что это "перепрячет" уже открытый
    спойлер (Telegram не документирует явно, что редактирование сообщения сбрасывает
    открытый спойлер - официально описан только сброс через выход и повторный вход в
    чат, так что гарантии тут нет, но хуже точно не будет).
    """
    while True:
        await asyncio.sleep(DISPLAY_REFRESH_INTERVAL)
        try:
            settings = database.get_settings()
            if settings["is_stopped"] or not settings["active_chat_id"]:
                continue
            chat_id = settings["active_chat_id"]

            to_refresh = {}
            for acc in database.get_busy_accounts(chat_id):
                to_refresh[acc["account_number"]] = acc
            for acc in database.get_accounts_with_spoiler(chat_id):
                to_refresh.setdefault(acc["account_number"], acc)
            for acc in database.get_accounts_with_timed_state(chat_id):
                to_refresh.setdefault(acc["account_number"], acc)

            logger.info(f"[refresh_loop] обновляю: {sorted(to_refresh.keys())}")
            for acc in to_refresh.values():
                logger.info(f"[refresh_loop] акк.{acc['account_number']} status={acc['status']} поставлен в очередь")
                await ratelimit.enqueue(
                    _make_edit_caption(bot, chat_id, acc["account_number"], acc["message_id"]), priority=1
                )
        except Exception:
            logger.exception("[refresh_loop] ошибка в цикле")


async def showcase_list_loop(bot: Bot) -> None:
    """Раз в минуту обновляет свободен/занят и остаток времени в списке."""
    while True:
        await asyncio.sleep(60)
        try:
            settings = database.get_settings()
            if (
                settings["is_stopped"]
                or not settings["showcase_list_message_id"]
            ):
                continue

            async def _refresh_list():
                await showcase.refresh_account_list_safely(bot)

            # Один короткий edit важнее массового трёхминутного обновления
            # десятков карточек: иначе при большой витрине список мог бы ждать
            # в общей очереди несколько минут вместо обещанной одной.
            await ratelimit.enqueue(_refresh_list, priority=0)
        except Exception:
            logger.exception("[showcase_list_loop] ошибка постановки обновления списка")


async def daily_summary_loop(bot: Bot) -> None:
    while True:
        await asyncio.sleep(60)
        try:
            settings = database.get_settings()
            if not settings["summaries_enabled"] or settings["is_stopped"] or not settings["active_chat_id"]:
                continue
            now = timeutils.now_utc()
            if now.astimezone(timeutils.MOSCOW).hour != timeutils.SUMMARY_HOUR:
                continue
            today = timeutils.msk_today_str(now)
            if settings["last_summary_date"] == today:
                continue

            chat_id = settings["active_chat_id"]
            if timeutils.msk_is_monday(now):
                count = database.increment_weekly_summary_count()
                if count % 4 == 0:
                    since = (now - timedelta(days=28)).isoformat()
                    text = stats.build_period_summary_text(chat_id, since, msg.MONTHLY_SUMMARY_HEADER)
                else:
                    since = (now - timedelta(days=7)).isoformat()
                    text = stats.build_period_summary_text(chat_id, since, msg.WEEKLY_SUMMARY_HEADER)
            else:
                # Последние 24 часа (а не "с полуночи по МСК" - иначе сводка в
                # 7:00 покрывала бы только ~7 часов, с 00:00 до момента отправки).
                since = (now - timedelta(hours=24)).isoformat()
                text = stats.build_daily_summary_text(chat_id, since)

            await ratelimit.enqueue(_make_send_text(bot, chat_id, text), priority=0)
            database.set_last_summary_date(today)
        except Exception:
            pass
