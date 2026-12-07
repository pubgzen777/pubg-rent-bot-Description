"""
Общая логика подсчёта и форматирования статистики/зарплат - используется и из
группы (команды "сдачи", "сколько" и т.д.), и из планового фонового цикла сводок.

Три варианта расчёта зарплаты:
- "получу" (в процессе, открытый период) - от точки отсчёта (или период/N) до сейчас.
- "получил" (закрытый период) - между двумя конкретными выводами: финальный расчёт
  за период, который уже закрылся выводом средств с сайта.
- Оба варианта также принимают день/неделя/месяц как обычный расчёт по времени.
"""
import html
import re
from datetime import timedelta

import database
import messages as msg
import timeutils

PERIOD_MAP = {"день": timedelta(days=1), "неделя": timedelta(days=7), "месяц": timedelta(days=30)}

# То же самое, что PERIOD_MAP выше, но по каждому падежу/числу слова отдельно -
# чтобы "3 дня", "2 недели", "6 месяцев" тоже парсились, без полноценной морфологии.
_PERIOD_UNIT_DAYS = {
    "день": 1, "дня": 1, "дней": 1,
    "неделя": 7, "недели": 7, "недель": 7,
    "месяц": 30, "месяца": 30, "месяцев": 30,
}
_PERIOD_WORD_RE = re.compile(
    r"^(\d*)\s*(день|дня|дней|неделя|недели|недель|месяц|месяца|месяцев)$", re.IGNORECASE
)


def h(value) -> str:
    return html.escape(str(value))


def fmt_money(v: float) -> str:
    v = float(v)
    return f"{v:.0f}" if v.is_integer() else f"{v:.2f}"


def fmt_pct(v: float) -> str:
    v = float(v)
    return f"{v:.0f}" if v.is_integer() else f"{v:.1f}"


def parse_period_arg(word: str):
    w = (word or "").strip().lower()
    if w in PERIOD_MAP:
        return (timeutils.now_utc() - PERIOD_MAP[w]).isoformat()
    return None


def _period_delta_from_text(text: str):
    """"день" / "3 дня" / "неделя" / "2 недели" / "месяц" / "6 месяцев" -> timedelta | None."""
    m = _PERIOD_WORD_RE.match((text or "").strip().lower())
    if not m:
        return None
    n = int(m.group(1)) if m.group(1) else 1
    if n <= 0:
        return None
    return timedelta(days=_PERIOD_UNIT_DAYS[m.group(2)] * n)


def parse_days_count(text: str):
    """Для .сводка по дням: "неделя" / "3 дня" / "2 недели" / "месяц" / "6 месяцев"
    -> число дней (7 / 3 / 14 / 30 / 180). None, если формат не подошёл."""
    delta = _period_delta_from_text(text)
    return delta.days if delta is not None else None


def extract_period(tokens: list):
    """
    Ищет период в ХВОСТЕ списка слов команды: старое "день"/"неделя"/"месяц"
    (как раньше, число подразумевается 1), или новое "3 дня"/"2 недели"/
    "6 месяцев" - число и слово. Возвращает (since_iso, оставшиеся_токены).
    Если периода в хвосте нет - (None, tokens) без изменений, ничего не отрезано.
    """
    if not tokens:
        return None, tokens
    if len(tokens) >= 2:
        delta = _period_delta_from_text(f"{tokens[-2]} {tokens[-1]}")
        if delta is not None:
            return (timeutils.now_utc() - delta).isoformat(), tokens[:-2]
    delta = _period_delta_from_text(tokens[-1])
    if delta is not None:
        return (timeutils.now_utc() - delta).isoformat(), tokens[:-1]
    return None, tokens


def resolve_by_nick_or_username(token: str):
    token = (token or "").strip()
    if not token:
        return None, None
    if token.startswith("@"):
        found = database.find_user_by_username(token)
        if found:
            return found["user_id"], database.display_name(found["user_id"], found["username"])
        return None, None
    nick_row = database.get_user_by_nickname(token)
    if nick_row:
        return nick_row["user_id"], nick_row["nickname"]
    return None, None


def resolve_ongoing_period(period_arg: str, settings):
    """'получу'/'получит': открытый период - (since, until=None), либо (None, None, ok=False)."""
    period_arg = (period_arg or "").strip()
    if not period_arg:
        return settings["reference_point"], None, True
    since, remaining = extract_period(period_arg.split())
    if since is not None and not remaining:
        return since, None, True
    if period_arg.isdigit():
        n = int(period_arg)
        points = database.get_withdrawal_points(limit=n)
        if len(points) >= n:
            return points[n - 1]["created_at"], None, True
        return None, None, False
    return settings["reference_point"], None, True


def resolve_closed_period(n_arg: str):
    """'получил'/'получил у': закрытый период между двумя выводами. (since, until, ok)."""
    n = int(n_arg) if (n_arg or "").strip().isdigit() else 1
    if n < 1:
        n = 1
    points = database.get_withdrawal_points(limit=n + 1)
    if len(points) < n + 1:
        return None, None, False
    until = points[n - 1]["created_at"]
    since = points[n]["created_at"]
    return since, until, True


def _rental_line(r, show_who: bool = False) -> str:
    when = timeutils.format_msk(database.parse_dt(r["booking_time"]))
    price = int(r["price"])
    prefix = f"{h(database.display_name(r['renter_user_id'], r['renter_username']))} · " if show_who else ""
    return f"{prefix}№{r['account_number']} · {price}₽ · {when} МСК · id{r['id']}"


def rentals_lines(rentals, show_who: bool = False) -> list:
    return [_rental_line(r, show_who) for r in rentals]


def format_rentals_list(label: str, rentals, show_who: bool = False) -> str:
    lines = [f"<b>{h(label)}</b>, сдач: {len(rentals)}", "<blockquote expandable>"]
    lines.extend(rentals_lines(rentals, show_who))
    lines.append("</blockquote>")
    return "\n".join(lines)


def calc_earn_breakdown(chat_id: int, target_id: int, since, until, settings) -> dict:
    """Общий расчёт заработка человека за период: агентские (за свои сдачи) +
    владельческие (за все аккаунты, где он владелец), сложенные вместе.
    Используется и в calc_salary_text, и в отчёте .выплаты - чтобы не считать
    одно и то же дважды по-разному."""
    agent_rentals = database.get_priced_rentals_for_user(chat_id, target_id, since, until)
    agent_sum = sum(r["price"] for r in agent_rentals)
    nick_row = database.get_nickname(target_id)
    agent_pct = nick_row["agent_pct"] if (nick_row and nick_row["agent_pct"] is not None) else settings["default_agent_pct"]
    agent_earn = agent_sum * agent_pct / 100

    owned = database.get_owned_accounts(target_id, chat_id)
    groups = {}
    for acc in owned:
        # ВАЖНО: acc["owner_pct"] - это старое неиспользуемое поле из таблицы
        # accounts (осталось с тех времён, когда у аккаунта был только один
        # владелец), в него никто и никогда не пишет. Реальный процент ЭТОГО
        # владельца на ЭТОМ аккаунте - my_owner_pct (из account_owners), его и
        # нужно брать, иначе индивидуальный процент молча игнорируется, и
        # всегда подставляется общий процент по умолчанию.
        pct = acc["my_owner_pct"] if acc["my_owner_pct"] is not None else settings["default_owner_pct"]
        rentals = database.get_priced_rentals_for_account(chat_id, acc["account_number"], since, until)
        acc_sum = sum(r["price"] for r in rentals)
        if acc_sum <= 0:
            continue
        groups.setdefault(pct, {"sum": 0.0, "numbers": []})
        groups[pct]["sum"] += acc_sum
        groups[pct]["numbers"].append(acc["account_number"])

    owner_total = sum(data["sum"] * pct / 100 for pct, data in groups.items())

    return {
        "agent_rentals": agent_rentals,
        "agent_sum": agent_sum,
        "agent_pct": agent_pct,
        "agent_earn": agent_earn,
        "owned": owned,
        "groups": groups,
        "owner_total": owner_total,
        "total": agent_earn + owner_total,
    }


def calc_salary_text(chat_id: int, target_id: int, target_label: str, since, until, settings, period_label: str = ""):
    """Возвращает (текст_сводки, priced_rentals). Список сдач в сам текст не
    включается - слишком много сдач (сотни) превышают лимит Telegram на
    сообщение и раньше ломали команду. Список отправляется отдельно, только
    по запросу ('+ сдачи'), через send_list_message с нарезкой по 80 штук."""
    b = calc_earn_breakdown(chat_id, target_id, since, until, settings)
    agent_rentals, agent_sum, agent_pct, agent_earn = b["agent_rentals"], b["agent_sum"], b["agent_pct"], b["agent_earn"]
    owned, groups = b["owned"], b["groups"]
    owner_lines = []
    if len(groups) == 1:
        pct, data = next(iter(groups.items()))
        earn = data["sum"] * pct / 100
        owner_lines.append(
            msg.SALARY_FOR_OWNED_COMBINED.format(pct=fmt_pct(pct), sum=fmt_money(data["sum"]), earn=fmt_money(earn))
        )
    elif groups:
        owner_lines.append(msg.SALARY_FOR_OWNED_HEADER)
        for pct, data in sorted(groups.items(), key=lambda kv: -kv[1]["sum"]):
            earn = data["sum"] * pct / 100
            nums = ",".join(str(n) for n in data["numbers"])
            owner_lines.append(
                msg.SALARY_FOR_OWNED_LINE.format(number=nums, pct=fmt_pct(pct), sum=fmt_money(data["sum"]), earn=fmt_money(earn))
            )

    total = b["total"]
    rate = settings["exchange_rate"] or 83
    usd = total / rate if rate else 0

    lines = [msg.SALARY_HEADER.format(nick=h(target_label))]
    if period_label:
        lines.append(f"<i>{h(period_label)}</i>")
    lines.append(msg.SALARY_FOR_RENTALS.format(sum=fmt_money(agent_sum), pct=fmt_pct(agent_pct), earn=fmt_money(agent_earn)))
    lines.extend(owner_lines)
    lines.append(msg.SALARY_TOTAL.format(total=fmt_money(total), rate=fmt_pct(rate), usd=f"{usd:.2f}"))
    lines.append("")
    lines.append(msg.SALARY_COUNT.format(nick=h(target_label), count=len(agent_rentals)))

    if not agent_rentals and not owned:
        lines.append(msg.SALARY_NO_DATA_NOTE)

    return "\n".join(lines), agent_rentals


def build_daily_summary_text(chat_id: int, since: str) -> str:
    counts = database.count_rentals_since(chat_id, since)
    total = sum(c["cnt"] for c in counts)
    if total == 0:
        return msg.DAILY_SUMMARY_EMPTY
    top_label = h(database.display_name(counts[0]["renter_user_id"]))
    return msg.DAILY_SUMMARY_HEADER.format(count=total, top=top_label)


def build_period_summary_text(chat_id: int, since: str, header: str) -> str:
    counts = database.count_rentals_since(chat_id, since)
    if not counts:
        return "\n".join([header, "", msg.DAILY_SUMMARY_EMPTY])
    top5 = counts[:5]
    lines = [header, "", msg.SUMMARY_TOP_LABEL]
    for i, c in enumerate(top5, 1):
        lines.append(f"{i}. {h(database.display_name(c['renter_user_id']))} {c['cnt']}")

    # Антитоп: 3 самых неактивных из тех, кто ещё не попал в топ-5 выше (чтобы
    # один и тот же человек не оказался сразу в обоих списках).
    rest = counts[5:]
    if rest:
        worst3 = list(reversed(rest[-3:]))
        lines.append("")
        lines.append(msg.SUMMARY_WORST_LABEL)
        for i, c in enumerate(worst3, 1):
            lines.append(f"{i}. {h(database.display_name(c['renter_user_id']))} {c['cnt']}")
    return "\n".join(lines)


_WEEKDAY_SHORT = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]


def _top_names(chat_id: int, since: str, until: str, limit: int) -> str:
    counts = database.count_rentals_since(chat_id, since, until)[:limit]
    if not counts:
        return "нет"
    return ",".join(h(database.display_name(c["renter_user_id"])) for c in counts)


def build_days_summary_text(chat_id: int, days_count: int) -> str:
    """.сводка по дням (период): по одной строке на каждый из последних
    days_count дней (сегодняшний день не учитывается), от вчера назад."""
    today_start = timeutils.msk_day_start()
    lines = [f"Сводка по дням ({days_count})", ""]
    for i in range(1, days_count + 1):
        day_start = today_start - timedelta(days=i)
        day_end = day_start + timedelta(days=1)
        since, until = day_start.isoformat(), day_end.isoformat()
        totals = database.get_period_totals(chat_id, since, until)
        top = _top_names(chat_id, since, until, limit=1)
        msk_day = day_start.astimezone(timeutils.MOSCOW)
        lines.append(
            f"{_WEEKDAY_SHORT[msk_day.weekday()]} {msk_day.strftime('%d.%m')}: "
            f"сдач-{totals['rentals_count']}, зароботок-{fmt_money(totals['total_sum'])}р, топ-{top}"
        )
    return "\n".join(lines)


def build_weeks_summary_text(chat_id: int, weeks_count: int) -> str:
    """.сводка по неделям (количество): weeks_count последних ПОЛНЫХ недель
    (пн-вс), не считая текущую, ещё не закончившуюся неделю. 1. - самая
    свежая из уже прошедших недель."""
    this_week_start = timeutils.msk_week_start()
    lines = [f"Сводка по неделям ({weeks_count})", ""]
    for i in range(1, weeks_count + 1):
        week_start = this_week_start - timedelta(days=7 * i)
        week_end = week_start + timedelta(days=7)
        since, until = week_start.isoformat(), week_end.isoformat()
        totals = database.get_period_totals(chat_id, since, until)
        top = _top_names(chat_id, since, until, limit=3)
        msk_start = week_start.astimezone(timeutils.MOSCOW)
        msk_end = week_end.astimezone(timeutils.MOSCOW)
        lines.append(
            f"{i}. {msk_start.strftime('%d.%m')}-{msk_end.strftime('%d.%m')} "
            f"сдач-{totals['rentals_count']}, зароботок-{fmt_money(totals['total_sum'])}р, топ 3-{top}"
        )
    return "\n".join(lines)


def build_months_summary_text(chat_id: int, months_count: int) -> str:
    """.сводка по месяцам (количество): months_count последних ПОЛНЫХ
    календарных месяцев (от 1-го до последнего числа), не считая текущий,
    ещё не закончившийся месяц. 1. - самый свежий из уже прошедших месяцев."""
    cursor = timeutils.msk_month_start()
    lines = [f"Сводка по месяцам ({months_count})", ""]
    for i in range(1, months_count + 1):
        month_end = cursor
        last_day = cursor - timedelta(days=1)
        month_start = timeutils.msk_month_start(last_day)
        since, until = month_start.isoformat(), month_end.isoformat()
        totals = database.get_period_totals(chat_id, since, until)
        top = _top_names(chat_id, since, until, limit=3)
        msk_start = month_start.astimezone(timeutils.MOSCOW)
        msk_last_day = last_day.astimezone(timeutils.MOSCOW)
        lines.append(
            f"{i}. {msk_start.strftime('%d.%m')}-{msk_last_day.strftime('%d.%m')} "
            f"сдач-{totals['rentals_count']}, зароботок-{fmt_money(totals['total_sum'])}р, топ 3-{top}"
        )
        cursor = month_start
    return "\n".join(lines)


def calc_payouts_breakdown(chat_id: int, since: str, until, settings) -> list:
    """.выплаты: (ник, общий заработок в рублях за сдачи + свои аккаунты)
    для каждого зарегистрированного (по нику) человека за период, от
    наибольшего заработка к наименьшему."""
    rows = []
    for n in database.get_all_nicknames():
        b = calc_earn_breakdown(chat_id, n["user_id"], since, until, settings)
        rows.append((n["nickname"], b["total"]))
    rows.sort(key=lambda p: -p[1])
    return rows


def build_payouts_text(chat_id: int, since: str, until, period_label: str, settings) -> str:
    """.выплаты: одно обычное сообщение (без цитаты - агентов немного, лимит
    Telegram тут не грозит) - сколько было сдач и на какую сумму за период,
    и сколько в рублях заработал каждый зарегистрированный человек (сдачи +
    свои аккаунты вместе), и сколько всего причитается всем работникам."""
    totals = database.get_period_totals(chat_id, since, until)
    breakdown = calc_payouts_breakdown(chat_id, since, until, settings)
    workers_total = sum(total for _, total in breakdown)

    lines = [msg.PAYOUTS_HEADER]
    if period_label:
        lines.append(f"<i>{h(period_label)}</i>")
    lines.append("")
    lines.append(msg.PAYOUTS_RENTALS_COUNT.format(count=totals["rentals_count"]))
    lines.append(msg.PAYOUTS_TOTAL_SUM.format(sum=fmt_money(totals["total_sum"])))
    lines.append("")
    lines.append(msg.PAYOUTS_PEOPLE_HEADER)
    if breakdown:
        for nick, total in breakdown:
            lines.append(f"{h(nick)} — {fmt_money(total)}₽")
    else:
        lines.append(msg.PAYOUTS_PEOPLE_EMPTY)
    lines.append("")
    lines.append(msg.PAYOUTS_WORKERS_TOTAL.format(sum=fmt_money(workers_total)))
    return "\n".join(lines)
