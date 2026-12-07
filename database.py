"""
Слой работы с базой данных (SQLite).

Таблицы:
- accounts         - текущее состояние каждой карточки (статус, таймер, владелец,
                      спойлер с данными для входа, описание)
- rentals          - лог всех сдач в аренду (для статистики, отмены/коррекции)
- admins           - кто является админом
- known_users      - все, от кого бот когда-либо получал сообщения (для поиска по @username)
- known_chats      - все чаты, куда бот был добавлен
- settings         - единственная строка глобальных настроек
- withdrawal_points- история точек отсчёта ("выводов")
- nicknames        - псевдонимы людей + их личный процент за сдачу (агентский)
- account_states   - состояния аккаунтов (бан / бан метро / бан микро), отдельно от статуса
- planned_bookings - "запланированные" брони-напоминания
- showcase_accounts — сохранённые ссылки на вручную ведущиеся карточки канала

ВАЖНО про проценты: это не бухгалтерия, а учёт. Проценты (за сдачу у человека,
за конкретный аккаунт у его владельца) хранятся как ТЕКУЩИЕ настройки, а не
"замораживаются" на момент сдачи. Расчёт зарплаты всегда берёт сумму сдач за
период и текущий процент - значит смена процента влияет и на уже прошедшие
периоды тоже. Это осознанное решение, не баг.

Все временные метки хранятся в UTC в формате ISO 8601.
Намеренное упрощение: используется обычный синхронный sqlite3, без отдельного
потока/aiosqlite - при таком объёме сообщений это не создаёт заметных задержек,
а код при этом остаётся простым и понятным.
"""
import json
import os
import sqlite3
from datetime import datetime, timezone
from typing import Optional

from config import DB_PATH, OWNER_ID

_db_dir = os.path.dirname(DB_PATH)
if _db_dir:
    os.makedirs(_db_dir, exist_ok=True)

_conn = sqlite3.connect(DB_PATH, check_same_thread=False)
_conn.row_factory = sqlite3.Row


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def parse_dt(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    return datetime.fromisoformat(value)


def _table_columns(table: str) -> set:
    cur = _conn.execute(f"PRAGMA table_info({table})")
    return {row[1] for row in cur.fetchall()}


def _migrate() -> None:
    """
    Безопасно добавляет недостающие таблицы/столбцы при обновлении бота на уже
    работающей базе - ничего из существующих данных не трогает и не пересоздаёт.
    """
    cols = _table_columns("accounts")
    if "owner_user_id" not in cols:
        _conn.execute("ALTER TABLE accounts ADD COLUMN owner_user_id INTEGER")
    if "owner_pct" not in cols:
        _conn.execute("ALTER TABLE accounts ADD COLUMN owner_pct REAL")
    if "spoiler_text" not in cols:
        _conn.execute("ALTER TABLE accounts ADD COLUMN spoiler_text TEXT NOT NULL DEFAULT ''")
    if "extra_photo_message_ids" not in cols:
        # Доп. фото аккаунта (сверх основного, которое на самой карточке) -
        # список id сообщений с альбомом, храним как JSON-массив чисел.
        _conn.execute("ALTER TABLE accounts ADD COLUMN extra_photo_message_ids TEXT NOT NULL DEFAULT '[]'")

    cols = _table_columns("settings")
    if "exchange_rate" not in cols:
        _conn.execute("ALTER TABLE settings ADD COLUMN exchange_rate REAL DEFAULT 83")
    if "default_agent_pct" not in cols:
        _conn.execute("ALTER TABLE settings ADD COLUMN default_agent_pct REAL DEFAULT 25")
    if "default_owner_pct" not in cols:
        _conn.execute("ALTER TABLE settings ADD COLUMN default_owner_pct REAL DEFAULT 75")
    if "summaries_enabled" not in cols:
        _conn.execute("ALTER TABLE settings ADD COLUMN summaries_enabled INTEGER DEFAULT 0")
    if "weekly_summary_count" not in cols:
        _conn.execute("ALTER TABLE settings ADD COLUMN weekly_summary_count INTEGER DEFAULT 0")
    if "last_summary_date" not in cols:
        _conn.execute("ALTER TABLE settings ADD COLUMN last_summary_date TEXT")
    if "showcase_channel_id" not in cols:
        _conn.execute("ALTER TABLE settings ADD COLUMN showcase_channel_id INTEGER")
    if "showcase_enabled" not in cols:
        _conn.execute("ALTER TABLE settings ADD COLUMN showcase_enabled INTEGER NOT NULL DEFAULT 0")
    if "showcase_list_channel_id" not in cols:
        _conn.execute("ALTER TABLE settings ADD COLUMN showcase_list_channel_id INTEGER")
    if "showcase_list_message_id" not in cols:
        _conn.execute("ALTER TABLE settings ADD COLUMN showcase_list_message_id INTEGER")

    # Перенос старых данных "один владелец на аккаунт" в новую таблицу
    # account_owners (несколько владельцев с разными процентами на один аккаунт).
    # INSERT OR IGNORE безопасно повторять при каждом запуске - уже перенесённые
    # строки просто пропускаются по первичному ключу.
    _conn.execute(
        "INSERT OR IGNORE INTO account_owners (account_number, owner_user_id, owner_pct) "
        "SELECT account_number, owner_user_id, owner_pct FROM accounts WHERE owner_user_id IS NOT NULL"
    )

    _conn.commit()


def init_db() -> None:
    cur = _conn.cursor()
    cur.executescript(
        """
        CREATE TABLE IF NOT EXISTS accounts (
            account_number INTEGER PRIMARY KEY,
            chat_id INTEGER,
            message_id INTEGER,
            status TEXT NOT NULL DEFAULT 'inactive',
            busy_until TEXT,
            current_rental_id INTEGER,
            free_text TEXT NOT NULL DEFAULT '',
            photo_file_id TEXT,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS rentals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_number INTEGER NOT NULL,
            chat_id INTEGER NOT NULL,
            renter_user_id INTEGER NOT NULL,
            renter_username TEXT,
            price REAL,
            hours REAL,
            until_morning INTEGER NOT NULL DEFAULT 0,
            booking_message_id INTEGER,
            booking_time TEXT NOT NULL,
            end_time TEXT,
            status TEXT NOT NULL DEFAULT 'active',
            cancelled_by INTEGER,
            cancelled_at TEXT
        );

        CREATE TABLE IF NOT EXISTS admins (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            is_owner INTEGER NOT NULL DEFAULT 0,
            added_by INTEGER,
            added_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS known_users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            last_seen TEXT
        );

        CREATE TABLE IF NOT EXISTS known_chats (
            chat_id INTEGER PRIMARY KEY,
            title TEXT,
            added_at TEXT
        );

        CREATE TABLE IF NOT EXISTS settings (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            active_chat_id INTEGER,
            is_paused INTEGER NOT NULL DEFAULT 0,
            is_stopped INTEGER NOT NULL DEFAULT 0,
            reference_point TEXT,
            showcase_channel_id INTEGER,
            showcase_enabled INTEGER NOT NULL DEFAULT 0,
            showcase_list_channel_id INTEGER,
            showcase_list_message_id INTEGER
        );

        CREATE TABLE IF NOT EXISTS withdrawal_points (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_by INTEGER NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS nicknames (
            user_id INTEGER PRIMARY KEY,
            nickname TEXT NOT NULL UNIQUE,
            agent_pct REAL,
            set_by INTEGER,
            set_at TEXT
        );

        CREATE TABLE IF NOT EXISTS account_states (
            account_number INTEGER PRIMARY KEY,
            state_type TEXT NOT NULL,
            expires_at TEXT,
            set_by INTEGER,
            set_at TEXT
        );

        CREATE TABLE IF NOT EXISTS account_owners (
            account_number INTEGER NOT NULL,
            owner_user_id INTEGER NOT NULL,
            owner_pct REAL,
            PRIMARY KEY (account_number, owner_user_id)
        );

        CREATE TABLE IF NOT EXISTS planned_bookings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_number INTEGER NOT NULL,
            chat_id INTEGER NOT NULL,
            nickname TEXT,
            fire_at TEXT NOT NULL,
            created_by INTEGER,
            created_at TEXT,
            status TEXT NOT NULL DEFAULT 'pending'
        );

        CREATE TABLE IF NOT EXISTS showcase_accounts (
            account_number INTEGER PRIMARY KEY,
            channel_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            message_kind TEXT NOT NULL DEFAULT 'photo',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        """
    )
    cur.execute("INSERT OR IGNORE INTO settings (id) VALUES (1)")
    cur.execute(
        "INSERT OR IGNORE INTO admins (user_id, is_owner, added_by, added_at) VALUES (?, 1, ?, ?)",
        (OWNER_ID, OWNER_ID, now_iso()),
    )
    _conn.commit()
    _migrate()


# ---------- accounts ----------

def account_numbers_in_range_exist(start: int, end: int) -> bool:
    cur = _conn.execute(
        "SELECT COUNT(*) AS c FROM accounts WHERE account_number BETWEEN ? AND ?",
        (start, end),
    )
    return cur.fetchone()["c"] > 0


def create_account(number: int, chat_id: int) -> None:
    _conn.execute(
        "INSERT INTO accounts (account_number, chat_id, status, free_text, created_at) "
        "VALUES (?, ?, 'inactive', '', ?)",
        (number, chat_id, now_iso()),
    )
    _conn.commit()


def get_account(number: int) -> Optional[sqlite3.Row]:
    cur = _conn.execute("SELECT * FROM accounts WHERE account_number = ?", (number,))
    return cur.fetchone()


def get_account_by_message(chat_id: int, message_id: int) -> Optional[sqlite3.Row]:
    cur = _conn.execute(
        "SELECT * FROM accounts WHERE chat_id = ? AND message_id = ?",
        (chat_id, message_id),
    )
    return cur.fetchone()


def get_accounts_by_chat(chat_id: int) -> list:
    cur = _conn.execute(
        "SELECT * FROM accounts WHERE chat_id = ? ORDER BY account_number", (chat_id,)
    )
    return cur.fetchall()


def expire_account_if_still_due(number: int, expected_rental_id) -> bool:
    """
    Атомарно освобождает аккаунт по истечении таймера - но ТОЛЬКО если он всё ещё
    занят ИМЕННО той конкретной брони (current_rental_id), которую фоновая проверка
    только что прочитала. Если за то же самое время появилась новая бронь (или
    аккаунт уже освободили вручную) - current_rental_id изменится, WHERE не совпадёт,
    ничего не случится и свежие данные не затрутся.

    Без этой защиты был возможен редкий сценарий гонки: фоновая проверка читает
    "аккаунт занят, до такого-то времени", в этот же момент приходит новая бронь
    и меняет данные, а проверка, уже не глядя на них заново, слепо пишет "свободен" -
    из-за чего свежая бронь выглядела как "аккаунт сам себя странно перезанял".
    """
    cur = _conn.execute(
        "UPDATE accounts SET status = 'free', busy_until = NULL, current_rental_id = NULL "
        "WHERE account_number = ? AND status = 'busy' AND current_rental_id = ?",
        (number, expected_rental_id),
    )
    _conn.commit()
    return cur.rowcount > 0


def get_busy_accounts(chat_id: int) -> list:
    cur = _conn.execute(
        "SELECT * FROM accounts WHERE chat_id = ? AND status = 'busy'", (chat_id,)
    )
    return cur.fetchall()


def set_account_message(number: int, message_id: int, photo_file_id: str) -> None:
    _conn.execute(
        "UPDATE accounts SET message_id = ?, photo_file_id = ? WHERE account_number = ?",
        (message_id, photo_file_id, number),
    )
    _conn.commit()


def set_account_status(
    number: int,
    status: str,
    busy_until: Optional[str] = None,
    current_rental_id: Optional[int] = None,
    clear_rental: bool = False,
) -> None:
    if clear_rental:
        _conn.execute(
            "UPDATE accounts SET status = ?, busy_until = NULL, current_rental_id = NULL "
            "WHERE account_number = ?",
            (status, number),
        )
    else:
        _conn.execute(
            "UPDATE accounts SET status = ?, busy_until = ?, current_rental_id = ? "
            "WHERE account_number = ?",
            (status, busy_until, current_rental_id, number),
        )
    _conn.commit()


def set_account_text(number: int, text: str) -> None:
    """Заменяет описание аккаунта (free_text) целиком - не дописывает поверх
    старого. Данные под спойлером (spoiler_text) эта функция не трогает."""
    _conn.execute(
        "UPDATE accounts SET free_text = ? WHERE account_number = ?", (text, number)
    )
    _conn.commit()


def set_account_spoiler(number: int, text: str) -> None:
    _conn.execute(
        "UPDATE accounts SET spoiler_text = ? WHERE account_number = ?", (text, number)
    )
    _conn.commit()


def set_account_photo(number: int, file_id: str) -> None:
    _conn.execute(
        "UPDATE accounts SET photo_file_id = ? WHERE account_number = ?", (file_id, number)
    )
    _conn.commit()


def get_account_extra_photos(number: int) -> list:
    """Id сообщений с "лишними" фото аккаунта (сверх основного на карточке) -
    нужны только чтобы потом их удалить, когда фото заменяют новыми."""
    account = get_account(number)
    if not account:
        return []
    raw = account["extra_photo_message_ids"] or "[]"
    try:
        return [int(x) for x in json.loads(raw)]
    except (ValueError, TypeError):
        return []


def set_account_extra_photos(number: int, message_ids: list) -> None:
    _conn.execute(
        "UPDATE accounts SET extra_photo_message_ids = ? WHERE account_number = ?",
        (json.dumps(list(message_ids)), number),
    )
    _conn.commit()


def upsert_account_owner(number: int, owner_user_id: int, owner_pct: Optional[float]) -> None:
    """Добавляет человека владельцем аккаунта, либо обновляет его процент, если он уже
    был владельцем. НЕ трогает остальных владельцев этого же аккаунта - теперь их
    может быть несколько, каждый со своим процентом."""
    _conn.execute(
        "INSERT INTO account_owners (account_number, owner_user_id, owner_pct) VALUES (?, ?, ?) "
        "ON CONFLICT(account_number, owner_user_id) DO UPDATE SET owner_pct = excluded.owner_pct",
        (number, owner_user_id, owner_pct),
    )
    _conn.commit()


def remove_account_owner(number: int, owner_user_id: int) -> bool:
    """True, если такой владелец был и его убрали; False, если его и не было."""
    cur = _conn.execute(
        "DELETE FROM account_owners WHERE account_number = ? AND owner_user_id = ?",
        (number, owner_user_id),
    )
    _conn.commit()
    return cur.rowcount > 0


def get_account_owners(number: int) -> list:
    """Все владельцы ОДНОГО аккаунта с их процентами и никами, от большего процента к меньшему."""
    cur = _conn.execute(
        "SELECT ao.*, n.nickname FROM account_owners ao "
        "LEFT JOIN nicknames n ON n.user_id = ao.owner_user_id "
        "WHERE ao.account_number = ? ORDER BY ao.owner_pct DESC",
        (number,),
    )
    return cur.fetchall()


def get_owned_accounts(owner_user_id: int, chat_id: int) -> list:
    """Аккаунты, где ЭТОТ человек - один из (возможно нескольких) владельцев, с ЕГО
    процентом на каждом - поле my_owner_pct."""
    cur = _conn.execute(
        "SELECT a.*, ao.owner_pct AS my_owner_pct FROM account_owners ao "
        "JOIN accounts a ON a.account_number = ao.account_number "
        "WHERE ao.owner_user_id = ? AND a.chat_id = ? ORDER BY a.account_number",
        (owner_user_id, chat_id),
    )
    return cur.fetchall()


def set_range(start: int, end: int) -> list:
    """Список номеров существующих аккаунтов внутри диапазона (для .активировать 1-50 и т.п.)."""
    cur = _conn.execute(
        "SELECT account_number FROM accounts WHERE account_number BETWEEN ? AND ? ORDER BY account_number",
        (start, end),
    )
    return [row["account_number"] for row in cur.fetchall()]


# ---------- rentals ----------

def create_rental(
    account_number: int,
    chat_id: int,
    renter_user_id: int,
    renter_username: Optional[str],
    price: Optional[float],
    hours: Optional[float],
    until_morning: bool,
    booking_message_id: Optional[int],
    end_time: Optional[str],
) -> int:
    cur = _conn.execute(
        "INSERT INTO rentals (account_number, chat_id, renter_user_id, renter_username, "
        "price, hours, until_morning, booking_message_id, booking_time, end_time, status) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active')",
        (
            account_number, chat_id, renter_user_id, renter_username, price, hours,
            1 if until_morning else 0, booking_message_id, now_iso(), end_time,
        ),
    )
    _conn.commit()
    return cur.lastrowid


def get_rental(rental_id: int) -> Optional[sqlite3.Row]:
    cur = _conn.execute("SELECT * FROM rentals WHERE id = ?", (rental_id,))
    return cur.fetchone()


def get_rental_by_booking_message(chat_id: int, message_id: int) -> Optional[sqlite3.Row]:
    cur = _conn.execute(
        "SELECT * FROM rentals WHERE chat_id = ? AND booking_message_id = ? ORDER BY id DESC LIMIT 1",
        (chat_id, message_id),
    )
    return cur.fetchone()


def cancel_rental(rental_id: int, cancelled_by: int) -> None:
    _conn.execute(
        "UPDATE rentals SET status = 'cancelled', cancelled_by = ?, cancelled_at = ? WHERE id = ?",
        (cancelled_by, now_iso(), rental_id),
    )
    _conn.commit()


def admin_remove_rental(rental_id: int, removed_by: int) -> None:
    _conn.execute(
        "UPDATE rentals SET status = 'admin_removed', cancelled_by = ?, cancelled_at = ? WHERE id = ?",
        (removed_by, now_iso(), rental_id),
    )
    _conn.commit()


def get_active_rentals_for_user(chat_id: int, user_id: int, limit: int = 5) -> list:
    """Последние учитываемые в статистике сдачи пользователя.

    Брони без цены остаются в базе только как технические записи для таймера и
    отмены по сообщению, поэтому в административные списки статистики не входят.
    """
    cur = _conn.execute(
        "SELECT * FROM rentals WHERE chat_id = ? AND renter_user_id = ? AND status = 'active' "
        "AND price IS NOT NULL "
        "ORDER BY id DESC LIMIT ?",
        (chat_id, user_id, limit),
    )
    return cur.fetchall()


def get_priced_rentals_for_user(chat_id: int, user_id: int, since: Optional[str], until: Optional[str] = None) -> list:
    """Сдачи КОНКРЕТНОГО человека (как агента) за период - только те, где есть и цена, и время. Новые сверху."""
    query = (
        "SELECT * FROM rentals WHERE chat_id = ? AND renter_user_id = ? AND status = 'active' "
        "AND price IS NOT NULL"
    )
    params = [chat_id, user_id]
    if since:
        query += " AND booking_time >= ?"
        params.append(since)
    if until:
        query += " AND booking_time <= ?"
        params.append(until)
    query += " ORDER BY booking_time DESC"
    cur = _conn.execute(query, params)
    return cur.fetchall()


def get_priced_rentals_for_account(chat_id: int, account_number: int, since: Optional[str], until: Optional[str] = None) -> list:
    """Сдачи КОНКРЕТНОГО аккаунта (любым агентом) за период - для расчёта дохода владельца."""
    query = (
        "SELECT * FROM rentals WHERE chat_id = ? AND account_number = ? AND status = 'active' "
        "AND price IS NOT NULL"
    )
    params = [chat_id, account_number]
    if since:
        query += " AND booking_time >= ?"
        params.append(since)
    if until:
        query += " AND booking_time <= ?"
        params.append(until)
    query += " ORDER BY booking_time DESC"
    cur = _conn.execute(query, params)
    return cur.fetchall()


def get_all_priced_rentals(chat_id: int, since: Optional[str], until: Optional[str] = None) -> list:
    """Все сдачи всех людей за период - для общей сводки/просмотра базы."""
    query = "SELECT * FROM rentals WHERE chat_id = ? AND status = 'active' AND price IS NOT NULL"
    params = [chat_id]
    if since:
        query += " AND booking_time >= ?"
        params.append(since)
    if until:
        query += " AND booking_time <= ?"
        params.append(until)
    query += " ORDER BY booking_time DESC"
    cur = _conn.execute(query, params)
    return cur.fetchall()


def get_period_totals(chat_id: int, since: Optional[str], until: Optional[str] = None) -> dict:
    """Для .выплаты: сколько было сдач и на какую сумму всего за период
    (учитываются только сдачи с указанной ценой). since=None -
    без нижней границы (с самого начала)."""
    query = (
        "SELECT COUNT(*) AS rentals_count, "
        "COALESCE(SUM(price), 0) AS total_sum "
        "FROM rentals WHERE chat_id = ? AND status = 'active' AND price IS NOT NULL"
    )
    params = [chat_id]
    if since:
        query += " AND booking_time >= ?"
        params.append(since)
    if until:
        query += " AND booking_time <= ?"
        params.append(until)
    cur = _conn.execute(query, params)
    row = cur.fetchone()
    return {"rentals_count": row["rentals_count"], "total_sum": row["total_sum"] or 0.0}


def count_rentals_since(chat_id: int, since: str, until: Optional[str] = None) -> list:
    """Для сводок: число сдач с ценой по агентам, от большего к меньшему."""
    query = (
        "SELECT renter_user_id, COUNT(*) AS cnt FROM rentals "
        "WHERE chat_id = ? AND status = 'active' AND price IS NOT NULL AND booking_time >= ?"
    )
    params = [chat_id, since]
    if until:
        query += " AND booking_time <= ?"
        params.append(until)
    query += " GROUP BY renter_user_id ORDER BY cnt DESC"
    cur = _conn.execute(query, params)
    return cur.fetchall()


def count_priced_rentals_by_account(chat_id: int, since: Optional[str], until: Optional[str] = None) -> list:
    """Для команды 'статистика аккаунтов': сколько раз сдавали каждый аккаунт за
    период (учитываются только сдачи с указанной ценой). Деактивированные
    аккаунты (status='inactive') в статистику не попадают вообще - их же ещё
    не сдают. Включает активные аккаунты без сдач за период (0 раз) - от
    самого популярного к самому непопулярному.
    Условия периода стоят в ON, а не в WHERE - иначе LEFT JOIN "потерял" бы
    аккаунты без сдач за период."""
    join_conds = [
        "r.account_number = a.account_number",
        "r.chat_id = a.chat_id",
        "r.status = 'active'",
        "r.price IS NOT NULL",
    ]
    params = []
    if since:
        join_conds.append("r.booking_time >= ?")
        params.append(since)
    if until:
        join_conds.append("r.booking_time <= ?")
        params.append(until)
    query = (
        "SELECT a.account_number AS account_number, COUNT(r.id) AS cnt "
        "FROM accounts a LEFT JOIN rentals r ON " + " AND ".join(join_conds) + " "
        "WHERE a.chat_id = ? AND a.status != 'inactive' "
        "GROUP BY a.account_number ORDER BY cnt DESC, a.account_number ASC"
    )
    params.append(chat_id)
    cur = _conn.execute(query, params)
    return cur.fetchall()


# ---------- admins ----------

def is_owner(user_id: int) -> bool:
    return user_id == OWNER_ID


def is_admin(user_id: int) -> bool:
    if is_owner(user_id):
        return True
    cur = _conn.execute("SELECT 1 FROM admins WHERE user_id = ?", (user_id,))
    return cur.fetchone() is not None


def add_admin(user_id: int, username: Optional[str], added_by: int) -> None:
    _conn.execute(
        "INSERT OR REPLACE INTO admins (user_id, username, is_owner, added_by, added_at) "
        "VALUES (?, ?, 0, ?, ?)",
        (user_id, username, added_by, now_iso()),
    )
    _conn.commit()


# ---------- known users / chats ----------

def upsert_known_user(user_id: int, username: Optional[str]) -> None:
    _conn.execute(
        "INSERT INTO known_users (user_id, username, last_seen) VALUES (?, ?, ?) "
        "ON CONFLICT(user_id) DO UPDATE SET username = excluded.username, last_seen = excluded.last_seen",
        (user_id, username, now_iso()),
    )
    _conn.commit()


def find_user_by_username(username: str) -> Optional[sqlite3.Row]:
    clean = username.lstrip("@").lower()
    cur = _conn.execute("SELECT * FROM known_users WHERE LOWER(username) = ?", (clean,))
    return cur.fetchone()


def upsert_known_chat(chat_id: int, title: str) -> None:
    _conn.execute(
        "INSERT INTO known_chats (chat_id, title, added_at) VALUES (?, ?, ?) "
        "ON CONFLICT(chat_id) DO UPDATE SET title = excluded.title",
        (chat_id, title, now_iso()),
    )
    _conn.commit()


def remove_known_chat(chat_id: int) -> None:
    _conn.execute("DELETE FROM known_chats WHERE chat_id = ?", (chat_id,))
    _conn.commit()


def get_known_chats() -> list:
    cur = _conn.execute("SELECT * FROM known_chats ORDER BY added_at")
    return cur.fetchall()


# ---------- settings ----------

def get_settings() -> sqlite3.Row:
    cur = _conn.execute("SELECT * FROM settings WHERE id = 1")
    return cur.fetchone()


def set_active_chat(chat_id: Optional[int]) -> None:
    _conn.execute("UPDATE settings SET active_chat_id = ? WHERE id = 1", (chat_id,))
    _conn.commit()


def set_paused(value: bool) -> None:
    _conn.execute("UPDATE settings SET is_paused = ? WHERE id = 1", (1 if value else 0,))
    _conn.commit()


def set_stopped(value: bool) -> None:
    _conn.execute("UPDATE settings SET is_stopped = ? WHERE id = 1", (1 if value else 0,))
    _conn.commit()


def set_reference_point(value: Optional[str]) -> None:
    _conn.execute("UPDATE settings SET reference_point = ? WHERE id = 1", (value,))
    _conn.commit()


def set_exchange_rate(value: float) -> None:
    _conn.execute("UPDATE settings SET exchange_rate = ? WHERE id = 1", (value,))
    _conn.commit()


def set_default_agent_pct(value: float) -> None:
    _conn.execute("UPDATE settings SET default_agent_pct = ? WHERE id = 1", (value,))
    _conn.commit()


def set_agent_pct_for_all(pct: float) -> int:
    """Проставляет ставку pct абсолютно всем зарегистрированным агентам разом
    (перезаписывает и те индивидуальные ставки, что были заданы раньше через
    .ставка). Возвращает, скольким агентам обновили."""
    cur = _conn.execute("UPDATE nicknames SET agent_pct = ?", (pct,))
    _conn.commit()
    return cur.rowcount


def set_default_owner_pct(value: float) -> None:
    _conn.execute("UPDATE settings SET default_owner_pct = ? WHERE id = 1", (value,))
    _conn.commit()


def set_owner_pct_for_user(owner_user_id: int, pct: float) -> int:
    """Проставляет pct владельцу на ВСЕХ аккаунтах, где он сейчас числится
    совладельцем (по всем чатам сразу - владение не привязано к чату).
    Возвращает число обновлённых аккаунтов (0, если человек нигде не значится
    владельцем)."""
    cur = _conn.execute(
        "UPDATE account_owners SET owner_pct = ? WHERE owner_user_id = ?", (pct, owner_user_id)
    )
    _conn.commit()
    return cur.rowcount


def set_owner_pct_for_all(pct: float) -> int:
    """Проставляет pct вообще всем существующим записям владелец-аккаунт разом."""
    cur = _conn.execute("UPDATE account_owners SET owner_pct = ?", (pct,))
    _conn.commit()
    return cur.rowcount


def set_summaries_enabled(value: bool) -> None:
    _conn.execute("UPDATE settings SET summaries_enabled = ? WHERE id = 1", (1 if value else 0,))
    _conn.commit()


def increment_weekly_summary_count() -> int:
    s = get_settings()
    new_val = (s["weekly_summary_count"] or 0) + 1
    _conn.execute("UPDATE settings SET weekly_summary_count = ? WHERE id = 1", (new_val,))
    _conn.commit()
    return new_val


def set_last_summary_date(date_str: str) -> None:
    _conn.execute("UPDATE settings SET last_summary_date = ? WHERE id = 1", (date_str,))
    _conn.commit()


# ---------- withdrawal points (точки отсчёта / "выводы") ----------

def add_withdrawal_point(created_by: int) -> str:
    ts = now_iso()
    _conn.execute(
        "INSERT INTO withdrawal_points (created_by, created_at) VALUES (?, ?)",
        (created_by, ts),
    )
    set_reference_point(ts)
    _conn.commit()
    return ts


def get_withdrawal_points(limit: int = 20) -> list:
    cur = _conn.execute("SELECT * FROM withdrawal_points ORDER BY id DESC LIMIT ?", (limit,))
    return cur.fetchall()


def cancel_last_withdrawal_point() -> Optional[sqlite3.Row]:
    """Удаляет последнюю точку отсчёта и возвращает settings.reference_point к предыдущей
    (или к NULL, если выводов больше не осталось). Возвращает удалённую точку либо None."""
    points = get_withdrawal_points(limit=2)
    if not points:
        return None
    last = points[0]
    _conn.execute("DELETE FROM withdrawal_points WHERE id = ?", (last["id"],))
    new_reference = points[1]["created_at"] if len(points) > 1 else None
    set_reference_point(new_reference)
    _conn.commit()
    return last


# ---------- nicknames ----------

def set_nickname(user_id: int, nickname: str, set_by: int) -> str:
    """
    Возвращает: 'created', 'renamed' (у этого же человека уже был другой ник) или
    'taken' (ник уже занят ДРУГИМ человеком - тогда ничего не меняется).
    """
    existing_owner = get_user_by_nickname(nickname)
    if existing_owner and existing_owner["user_id"] != user_id:
        return "taken"
    existing_own = get_nickname(user_id)
    _conn.execute(
        "INSERT INTO nicknames (user_id, nickname, set_by, set_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(user_id) DO UPDATE SET nickname = excluded.nickname, set_by = excluded.set_by, "
        "set_at = excluded.set_at",
        (user_id, nickname, set_by, now_iso()),
    )
    _conn.commit()
    return "renamed" if existing_own else "created"


def get_nickname(user_id: int) -> Optional[sqlite3.Row]:
    cur = _conn.execute("SELECT * FROM nicknames WHERE user_id = ?", (user_id,))
    return cur.fetchone()


def get_user_by_nickname(nickname: str) -> Optional[sqlite3.Row]:
    cur = _conn.execute("SELECT * FROM nicknames WHERE LOWER(nickname) = LOWER(?)", (nickname,))
    return cur.fetchone()


def set_agent_pct(user_id: int, pct: Optional[float]) -> bool:
    """True, если у человека уже есть ник (без ника личную ставку задать нельзя)."""
    if not get_nickname(user_id):
        return False
    _conn.execute("UPDATE nicknames SET agent_pct = ? WHERE user_id = ?", (pct, user_id))
    _conn.commit()
    return True


def get_all_owned_accounts(chat_id: int) -> list:
    """Одна строка на каждую связь аккаунт-владелец (у аккаунта их может быть
    несколько) - для команды .список владельцев, группировать по номеру уже на
    стороне обработчика."""
    cur = _conn.execute(
        "SELECT ao.account_number, ao.owner_user_id, ao.owner_pct, n.nickname "
        "FROM account_owners ao JOIN accounts a ON a.account_number = ao.account_number "
        "LEFT JOIN nicknames n ON n.user_id = ao.owner_user_id "
        "WHERE a.chat_id = ? ORDER BY ao.account_number, ao.owner_pct DESC",
        (chat_id,),
    )
    return cur.fetchall()


def delete_account(number: int) -> Optional[sqlite3.Row]:
    """
    Удаляет аккаунт целиком: карточку, владельцев, состояние. История сдач (rentals)
    НЕ трогается - остаётся в статистике, просто больше не привязана к живой карточке.
    Возвращает удалённую строку, либо None, если такого номера не было.
    """
    account = get_account(number)
    if not account:
        return None
    _conn.execute("DELETE FROM accounts WHERE account_number = ?", (number,))
    _conn.execute("DELETE FROM account_owners WHERE account_number = ?", (number,))
    _conn.execute("DELETE FROM account_states WHERE account_number = ?", (number,))
    _conn.commit()
    return account


def get_all_nicknames() -> list:
    cur = _conn.execute(
        "SELECT n.*, u.username AS known_username FROM nicknames n "
        "LEFT JOIN known_users u ON u.user_id = n.user_id ORDER BY n.nickname COLLATE NOCASE"
    )
    return cur.fetchall()


def get_accounts_with_spoiler(chat_id: int) -> list:
    cur = _conn.execute(
        "SELECT * FROM accounts WHERE chat_id = ? AND spoiler_text != '' ORDER BY account_number",
        (chat_id,),
    )
    return cur.fetchall()


def get_accounts_with_timed_state(chat_id: int) -> list:
    """Аккаунты с состоянием и таймером — для обновления оставшегося времени."""
    cur = _conn.execute(
        "SELECT a.* FROM accounts a JOIN account_states s "
        "ON s.account_number = a.account_number "
        "WHERE a.chat_id = ? AND s.expires_at IS NOT NULL ORDER BY a.account_number",
        (chat_id,),
    )
    return cur.fetchall()


# ---------- Telegram-канал-витрина ----------

def set_showcase_enabled(channel_id: Optional[int], enabled: bool) -> None:
    _conn.execute(
        "UPDATE settings SET showcase_channel_id = ?, showcase_enabled = ? WHERE id = 1",
        (channel_id, 1 if enabled else 0),
    )
    _conn.commit()


def get_showcase_account(number: int) -> Optional[sqlite3.Row]:
    cur = _conn.execute(
        "SELECT * FROM showcase_accounts WHERE account_number = ?", (number,)
    )
    return cur.fetchone()


def get_showcase_accounts() -> list:
    cur = _conn.execute("SELECT * FROM showcase_accounts ORDER BY account_number")
    return cur.fetchall()


def upsert_showcase_account(number: int, channel_id: int, message_id: int, message_kind: str) -> None:
    timestamp = now_iso()
    _conn.execute(
        "INSERT INTO showcase_accounts "
        "(account_number, channel_id, message_id, message_kind, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(account_number) DO UPDATE SET "
        "channel_id = excluded.channel_id, message_id = excluded.message_id, "
        "message_kind = excluded.message_kind, updated_at = excluded.updated_at",
        (number, channel_id, message_id, message_kind, timestamp, timestamp),
    )
    _conn.commit()


def touch_showcase_account(number: int) -> None:
    _conn.execute(
        "UPDATE showcase_accounts SET updated_at = ? WHERE account_number = ?",
        (now_iso(), number),
    )
    _conn.commit()


def delete_showcase_account(number: int) -> None:
    _conn.execute("DELETE FROM showcase_accounts WHERE account_number = ?", (number,))
    _conn.commit()


def set_showcase_list_message(channel_id: int, message_id: int) -> None:
    _conn.execute(
        "UPDATE settings SET showcase_list_channel_id = ?, "
        "showcase_list_message_id = ? WHERE id = 1",
        (channel_id, message_id),
    )
    _conn.commit()


def clear_showcase_list_message() -> None:
    _conn.execute(
        "UPDATE settings SET showcase_list_channel_id = NULL, "
        "showcase_list_message_id = NULL WHERE id = 1"
    )
    _conn.commit()


def display_name(user_id: int, fallback_username: Optional[str] = None) -> str:
    nick = get_nickname(user_id)
    if nick:
        return nick["nickname"]
    return f"@{fallback_username}" if fallback_username else f"id{user_id}"


# ---------- account states (бан / бан метро / бан микро) ----------

STATE_LABELS = {
    "ban": "⚫ Бан",
    "ban_metro": "🟡 Бан метро",
    "ban_micro": "🔵 Бан микро",
}
STATE_END_LABELS = {
    "ban": "закончился бан",
    "ban_metro": "закончился бан метро",
    "ban_micro": "закончился бан микро",
}
STATE_COMMANDS = {
    "ban": "бан",
    "ban_metro": "бан метро",
    "ban_micro": "бан микро",
}
STATE_BOARD_LABELS = {
    "ban": "БАН",
    "ban_metro": "БАН МЕТРО",
    "ban_micro": "БАН МИКРО",
}

# "Затонирован" - это НЕ отдельный тип состояния в базе (его нельзя поставить
# никакой отдельной командой), а особое отображение обычного "ban" без таймера
# (expires_at IS NULL). Как только на аккаунт ставят таймер бана или снимают
# бан совсем - показ автоматически возвращается к обычному "Бан"/"Свободен".
ZATONIROVAN_LABEL = "🟣 Затонирован"


def is_zatonirovan(state_type: Optional[str], expires_at: Optional[str]) -> bool:
    return state_type == "ban" and not expires_at


def state_display_label(state_type: str, expires_at: Optional[str] = None) -> str:
    """Текст состояния для показа человеку - с поправкой на "Затонирован"."""
    if is_zatonirovan(state_type, expires_at):
        return ZATONIROVAN_LABEL
    return STATE_LABELS.get(state_type, state_type)


def set_account_state(number: int, state_type: str, expires_at: Optional[str], set_by: int) -> None:
    _conn.execute(
        "INSERT INTO account_states (account_number, state_type, expires_at, set_by, set_at) "
        "VALUES (?, ?, ?, ?, ?) ON CONFLICT(account_number) DO UPDATE SET "
        "state_type = excluded.state_type, expires_at = excluded.expires_at, "
        "set_by = excluded.set_by, set_at = excluded.set_at",
        (number, state_type, expires_at, set_by, now_iso()),
    )
    _conn.commit()


def get_account_state(number: int) -> Optional[sqlite3.Row]:
    cur = _conn.execute("SELECT * FROM account_states WHERE account_number = ?", (number,))
    return cur.fetchone()


def clear_account_state_if_still_due(number: int, expected_state_type: str, expected_set_at) -> bool:
    """Та же защита от гонки, что и у обычного таймера занятости - снимает состояние,
    только если оно всё ещё то самое, что проверялось (по типу и времени установки)."""
    cur = _conn.execute(
        "DELETE FROM account_states WHERE account_number = ? AND state_type = ? AND set_at = ?",
        (number, expected_state_type, expected_set_at),
    )
    _conn.commit()
    return cur.rowcount > 0


def clear_account_state(number: int) -> None:
    _conn.execute("DELETE FROM account_states WHERE account_number = ?", (number,))
    _conn.commit()


def get_expired_states(chat_id: int) -> list:
    cur = _conn.execute(
        "SELECT s.* FROM account_states s JOIN accounts a ON a.account_number = s.account_number "
        "WHERE a.chat_id = ? AND s.expires_at IS NOT NULL",
        (chat_id,),
    )
    return cur.fetchall()


# ---------- planned bookings ("бронь через N для ник") ----------

def create_planned_booking(account_number: int, chat_id: int, nickname: Optional[str], fire_at: str, created_by: int) -> int:
    cur = _conn.execute(
        "INSERT INTO planned_bookings (account_number, chat_id, nickname, fire_at, created_by, created_at, status) "
        "VALUES (?, ?, ?, ?, ?, ?, 'pending')",
        (account_number, chat_id, nickname, fire_at, created_by, now_iso()),
    )
    _conn.commit()
    return cur.lastrowid


def get_pending_planned_booking(account_number: int, chat_id: int) -> Optional[sqlite3.Row]:
    cur = _conn.execute(
        "SELECT * FROM planned_bookings WHERE account_number = ? AND chat_id = ? AND status = 'pending' "
        "ORDER BY id DESC LIMIT 1",
        (account_number, chat_id),
    )
    return cur.fetchone()


def get_due_planned_bookings(chat_id: int, now_iso_value: str) -> list:
    cur = _conn.execute(
        "SELECT * FROM planned_bookings WHERE chat_id = ? AND status = 'pending' AND fire_at <= ?",
        (chat_id, now_iso_value),
    )
    return cur.fetchall()


def mark_planned_booking(planned_id: int, status: str) -> None:
    _conn.execute("UPDATE planned_bookings SET status = ? WHERE id = ?", (status, planned_id))
    _conn.commit()
