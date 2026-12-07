"""
Загрузка настроек бота из переменных окружения.
Токен и ID владельца никогда не хранятся в коде - только в .env / переменных окружения хостинга.
"""
import os

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    # python-dotenv не обязателен на хостинге, где переменные окружения
    # задаются напрямую (например, в панели Railway) - там .env файла нет и не нужен.
    pass

BOT_TOKEN = os.getenv("BOT_TOKEN")
OWNER_ID_RAW = os.getenv("OWNER_ID")

if not BOT_TOKEN:
    raise RuntimeError(
        "Не найден BOT_TOKEN. Задайте переменную окружения BOT_TOKEN "
        "(токен от @BotFather) в .env файле или в настройках хостинга."
    )

if not OWNER_ID_RAW:
    raise RuntimeError(
        "Не найден OWNER_ID. Задайте переменную окружения OWNER_ID "
        "(ваш числовой Telegram ID) в .env файле или в настройках хостинга. "
        "Узнать свой ID можно у бота @userinfobot."
    )

try:
    OWNER_ID = int(OWNER_ID_RAW)
except ValueError:
    raise RuntimeError("OWNER_ID должен быть числом (числовой Telegram ID, не username).")

# Путь к файлу базы данных. На Railway сюда нужно подключить постоянный Volume,
# иначе база будет обнуляться при каждом передеплое.
DB_PATH = os.getenv("DB_PATH", "bot.db")

# Как часто проверять истечение таймеров (бронь, состояния, запланированная бронь)
# и сразу реагировать - в секундах
EXPIRY_CHECK_INTERVAL = 60

# Как часто обновлять отображаемое время у занятых аккаунтов и "перепрятывать"
# спойлер с данными для входа - в секундах
DISPLAY_REFRESH_INTERVAL = 180

# Пауза между отдельными правками/отправками сообщений в группе.
# Telegram официально точных цифр не публикует, ориентир из практики - около
# 20 операций в минуту на чат. 4 секунды = не больше 15/мин, с запасом на то,
# что часть лимита в любой момент могут занять живые действия людей.
EDIT_PACING_DELAY = 4.0
