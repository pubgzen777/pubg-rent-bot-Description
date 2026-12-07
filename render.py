"""
Сборка текста карточки аккаунта из данных в базе.

С этой версии карточки отправляются в режиме parse_mode="HTML" (нужно для
спойлера с логином/паролем), поэтому весь пользовательский текст обязательно
экранируется через html.escape - иначе спецсимволы в тексте/пароле могли бы
сломать разметку сообщения.
"""
import html

import database
import timeutils

STATUS_TEXT = {
    "inactive": "⚪ Неактивен",
    "free": "🟢 Свободен",
    "busy": "🔴 Занят",
}


def build_caption(account_row, include_spoiler: bool = True) -> str:
    """Собирает подпись карточки.

    Для основной группы include_spoiler остаётся True. Канал-витрина вызывает
    функцию с False, поэтому получает те же статусы, таймеры и описание, но
    никогда не получает данные для входа.
    """
    number = account_row["account_number"]
    status = account_row["status"]
    lines = [f"Аккаунт {number}", "", STATUS_TEXT.get(status, status)]

    if status == "busy" and account_row["busy_until"]:
        end = database.parse_dt(account_row["busy_until"])
        lines.append(f"Осталось: {timeutils.format_remaining(end)}")

    state = database.get_account_state(number)
    if state and status == "free" and database.is_zatonirovan(state["state_type"], state["expires_at"]):
        # Бан без таймера на свободном аккаунте - вместо "Свободен" показываем
        # "Затонирован" прямо в основной строке статуса, без отдельной строки.
        lines[2] = database.ZATONIROVAN_LABEL
    elif state:
        lines.append(database.STATE_LABELS.get(state["state_type"], state["state_type"]))
        if state["expires_at"]:
            end = database.parse_dt(state["expires_at"])
            lines.append(f"Осталось: {timeutils.format_days_hours(end)}")

    spoiler = (account_row["spoiler_text"] or "").strip() if "spoiler_text" in account_row.keys() else ""
    if include_spoiler and spoiler:
        escaped_spoiler = html.escape(spoiler).replace("\n", "\n")
        lines.append(f"<tg-spoiler>{escaped_spoiler}</tg-spoiler>")

    free_text = (account_row["free_text"] or "").strip()
    if free_text:
        lines.append("")
        lines.append(html.escape(free_text))

    return "\n".join(lines)
