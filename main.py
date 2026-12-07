"""Точка входа: запуск бота."""
import asyncio
import logging
import uuid

from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import ErrorEvent

import database
import ratelimit
import scheduler
from handlers import router
from config import BOT_TOKEN

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


async def main() -> None:
    database.init_db()

    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)

    @dp.error()
    async def global_error_handler(event: ErrorEvent) -> None:
        """
        Сеть безопасности: если в какой-то команде есть необработанная ошибка
        (как было с .владелец на вводе "85%" - падало полностью молча), человек
        увидит понятное сообщение вместо тишины, а полная трассировка всё равно
        уйдёт в логи Railway для разбора.
        """
        logger.exception("Необработанная ошибка при обработке апдейта", exc_info=event.exception)
        try:
            update = event.update
            chat_id = None
            if update.message:
                chat_id = update.message.chat.id
            elif update.callback_query and update.callback_query.message:
                chat_id = update.callback_query.message.chat.id
            if chat_id:
                await bot.send_message(
                    chat_id,
                    "⚠️ Не получилось выполнить команду - что-то в формате не подошло. "
                    "Проверьте написанное и попробуйте ещё раз.",
                )
        except Exception:
            pass

    asyncio.create_task(ratelimit.worker())
    asyncio.create_task(scheduler.expiry_loop(bot))
    asyncio.create_task(scheduler.refresh_loop(bot))
    asyncio.create_task(scheduler.showcase_list_loop(bot))
    asyncio.create_task(scheduler.daily_summary_loop(bot))

    instance_id = uuid.uuid4().hex[:8]
    logger.info(f"Бот запущен (instance={instance_id}), начинаю polling...")
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
