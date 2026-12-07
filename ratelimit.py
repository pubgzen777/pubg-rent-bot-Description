"""
Очередь с ограничением скорости для правок/отправок сообщений в группу.

Приоритет: 0 - действие живого человека или срочный статус-апдейт (бронь, заполнение,
отмена, истечение таймера, создание карточек), 1 - фоновое обновление отображаемого
времени у ещё занятых аккаунтов. При заполненной очереди приоритет 0 обрабатывается
первым.
"""
import asyncio
import itertools
from typing import Callable, Awaitable

from aiogram.exceptions import TelegramRetryAfter, TelegramBadRequest

from config import EDIT_PACING_DELAY

_queue: "asyncio.PriorityQueue" = asyncio.PriorityQueue()
_counter = itertools.count()

CoroFactory = Callable[[], Awaitable]


async def enqueue(coro_factory: CoroFactory, priority: int = 0) -> None:
    """
    coro_factory - функция БЕЗ аргументов, возвращающая корутину (не саму корутину),
    чтобы при повторной попытке после flood-control можно было вызвать её заново.
    """
    await _queue.put((priority, next(_counter), coro_factory))


async def worker() -> None:
    while True:
        priority, _, coro_factory = await _queue.get()
        try:
            await coro_factory()
        except TelegramRetryAfter as e:
            # Telegram сам просит подождать - уважаем и кладём задачу обратно в очередь
            await asyncio.sleep(e.retry_after + 1)
            await _queue.put((priority, next(_counter), coro_factory))
        except TelegramBadRequest:
            # Например, сообщение удалили руками - просто пропускаем эту правку.
            pass
        except Exception:
            # Не роняем весь фоновый воркер из-за одной неудачной правки.
            pass
        finally:
            _queue.task_done()
        await asyncio.sleep(EDIT_PACING_DELAY)
