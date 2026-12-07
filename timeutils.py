"""
Работа со временем: часовой пояс МСК, "до утра", таймеры в часах/минутах и в
днях/часах (для состояний), границы суток/недели/месяца по МСК для сводок.
Все моменты времени внутри бота хранятся в UTC - в МСК переводим только для
показа человеку и для расчёта границ ("до утра", 7:00, начало недели).
"""
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

MOSCOW = ZoneInfo("Europe/Moscow")
MORNING_HOUR = 10
SUMMARY_HOUR = 7


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def until_morning_utc(from_time: datetime = None) -> datetime:
    if from_time is None:
        from_time = now_utc()
    msk_now = from_time.astimezone(MOSCOW)
    target = msk_now.replace(hour=MORNING_HOUR, minute=0, second=0, microsecond=0)
    if msk_now >= target:
        target += timedelta(days=1)
    return target.astimezone(timezone.utc)


def format_remaining(end_time: datetime) -> str:
    """"2ч 52м" - если меньше часа, просто "52м"."""
    delta = end_time - now_utc()
    total_seconds = max(0, int(delta.total_seconds()))
    hours, remainder = divmod(total_seconds, 3600)
    minutes = remainder // 60
    if hours > 0:
        return f"{hours}ч {minutes}м"
    return f"{minutes}м"


def format_days_hours(end_time: datetime) -> str:
    """"6д 23ч" - для таймеров состояний (бан/бан метро/бан микро)."""
    delta = end_time - now_utc()
    total_seconds = max(0, int(delta.total_seconds()))
    days, remainder = divmod(total_seconds, 86400)
    hours = remainder // 3600
    if days > 0:
        return f"{days}д {hours}ч"
    return f"{hours}ч"


def format_msk(dt: datetime) -> str:
    return dt.astimezone(MOSCOW).strftime("%d.%m.%Y %H:%M")


_DURATION_HOURS_RE = re.compile(r"^(\d+)\s*ч$", re.IGNORECASE)
_DURATION_DAYS_RE = re.compile(r"^(\d+)\s*д$", re.IGNORECASE)
_DURATION_COMBINED_RE = re.compile(r"^(\d+)\s*д\s*(\d+)\s*ч$", re.IGNORECASE)


def parse_day_hour_duration(token: str) -> "timedelta | None":
    """Парсит "7д", "5ч" или "7д5ч" -> timedelta. None, если не подошло ни под один формат."""
    token = token.strip()
    m = _DURATION_COMBINED_RE.match(token)
    if m:
        return timedelta(days=int(m.group(1)), hours=int(m.group(2)))
    m = _DURATION_DAYS_RE.match(token)
    if m:
        return timedelta(days=int(m.group(1)))
    m = _DURATION_HOURS_RE.match(token)
    if m:
        return timedelta(hours=int(m.group(1)))
    return None


def msk_day_start(dt: datetime = None) -> datetime:
    """Начало текущих суток по МСК (00:00), возвращается в UTC."""
    if dt is None:
        dt = now_utc()
    msk = dt.astimezone(MOSCOW)
    start = msk.replace(hour=0, minute=0, second=0, microsecond=0)
    return start.astimezone(timezone.utc)


def msk_week_start(dt: datetime = None) -> datetime:
    """Начало текущей недели (понедельник, 00:00 МСК), возвращается в UTC."""
    if dt is None:
        dt = now_utc()
    msk = dt.astimezone(MOSCOW)
    monday = msk - timedelta(days=msk.weekday())
    start = monday.replace(hour=0, minute=0, second=0, microsecond=0)
    return start.astimezone(timezone.utc)


def msk_today_str(dt: datetime = None) -> str:
    if dt is None:
        dt = now_utc()
    return dt.astimezone(MOSCOW).strftime("%Y-%m-%d")


def msk_month_start(dt: datetime = None) -> datetime:
    """Начало текущего месяца (1-е число, 00:00 МСК), возвращается в UTC."""
    if dt is None:
        dt = now_utc()
    msk = dt.astimezone(MOSCOW)
    start = msk.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return start.astimezone(timezone.utc)


def msk_is_monday(dt: datetime = None) -> bool:
    if dt is None:
        dt = now_utc()
    return dt.astimezone(MOSCOW).weekday() == 0
