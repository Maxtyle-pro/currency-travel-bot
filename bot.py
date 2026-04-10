import os
import sqlite3
import threading
import json
import re
from datetime import datetime

import telebot
from dotenv import load_dotenv
from telebot import types

from current_api import convert_currency

load_dotenv()

DB_PATH = "traveler_wallet.db"
ACCESS_KEY = os.getenv("CURRENCY_ACCESS_KEY", "").strip()
TELEGRAM_TOKEN = (
    os.getenv("TELEGRAM_TOKEN")
    or os.getenv("TG_TOKEN")
    or os.getenv("BOT_TOKEN")
    or os.getenv("TELEGRAM_BOT_TOKEN")
    or ""
).strip()

if not TELEGRAM_TOKEN:
    raise RuntimeError(
        "Не найден Telegram токен. Укажите TELEGRAM_TOKEN "
        "(или TG_TOKEN/BOT_TOKEN/TELEGRAM_BOT_TOKEN) в .env."
    )

if not ACCESS_KEY:
    raise RuntimeError("Не найден CURRENCY_ACCESS_KEY в .env.")

bot = telebot.TeleBot(TELEGRAM_TOKEN, parse_mode="HTML")
db_lock = threading.Lock()
CURRENCIES_MAP_PATH = "countries_currency_map.json"


def load_country_currency_map():
    if not os.path.exists(CURRENCIES_MAP_PATH):
        raise RuntimeError(
            f"Не найден файл справочника валют: {CURRENCIES_MAP_PATH}. "
            "Создайте файл и перезапустите бота."
        )

    with open(CURRENCIES_MAP_PATH, "r", encoding="utf-8") as f:
        data = json.load(f)

    if not isinstance(data, dict):
        raise RuntimeError(
            f"Файл {CURRENCIES_MAP_PATH} должен содержать JSON-объект вида "
            '{"country_or_alias":"CUR"}.'
        )

    normalized = {}
    for key, value in data.items():
        if not isinstance(key, str) or not isinstance(value, str):
            continue
        currency = value.strip().upper()
        if len(currency) == 3 and currency.isalpha():
            normalized[key.casefold().strip()] = currency

    if not normalized:
        raise RuntimeError(
            f"Файл {CURRENCIES_MAP_PATH} пуст или не содержит корректных пар страна->валюта."
        )
    return normalized


COUNTRY_TO_CURRENCY = load_country_currency_map()


STATE_NEWTRIP_HOME = "newtrip_home_country"
STATE_NEWTRIP_DEST = "newtrip_dest_country"
STATE_NEWTRIP_MANUAL_RATE = "newtrip_manual_rate"
STATE_NEWTRIP_INITIAL_SUM = "newtrip_initial_sum"
STATE_SETRATE_MANUAL = "setrate_manual"
STATE_CONVERTER_INPUT = "converter_input"

user_states = {}


def now_utc_iso() -> str:
    return datetime.utcnow().isoformat(timespec="seconds")


def format_amount(value: float) -> str:
    return f"{value:,.2f}".replace(",", " ")


def format_rate(value: float) -> str:
    # Show enough precision for small rates (e.g. RUB->USD).
    text = f"{value:,.6f}".replace(",", " ")
    return text.rstrip("0").rstrip(".")


def parse_number(text: str):
    normalized = text.strip().replace(" ", "").replace(",", ".")
    try:
        return float(normalized)
    except ValueError:
        return None


def resolve_currency(user_input: str):
    raw = user_input.strip()
    if len(raw) == 3 and raw.isalpha():
        return raw.upper()
    key = raw.casefold()
    return COUNTRY_TO_CURRENCY.get(key)


def parse_converter_input(text: str):
    cleaned = text.strip()
    match = re.match(r"^([0-9]+(?:[.,][0-9]+)?)\s+(.+?)\s+(?:to|в|->)\s+(.+)$", cleaned, re.IGNORECASE)
    if match:
        amount_raw, from_raw, to_raw = match.groups()
        amount = parse_number(amount_raw)
        from_cur = resolve_currency(from_raw)
        to_cur = resolve_currency(to_raw)
        if amount is None or not from_cur or not to_cur:
            return None, None, None
        return amount, from_cur, to_cur

    parts = cleaned.split()
    if len(parts) != 3:
        return None, None, None

    amount = parse_number(parts[0])
    from_cur = resolve_currency(parts[1])
    to_cur = resolve_currency(parts[2])
    if amount is None or not from_cur or not to_cur:
        return None, None, None
    return amount, from_cur, to_cur


def get_state(user_id: int):
    return user_states.get(user_id, {})


def set_state(user_id: int, **kwargs):
    state = user_states.get(user_id, {})
    state.update(kwargs)
    user_states[user_id] = state


def clear_state(user_id: int):
    user_states.pop(user_id, None)


def api_convert(amount: float, from_currency: str, to_currency: str):
    try:
        data = convert_currency(amount=amount, from_currency=from_currency, to_currency=to_currency)
    except Exception as exc:  # noqa: BLE001
        return None, f"Сервис курсов недоступен: {exc}"

    if not isinstance(data, dict):
        return None, "Некорректный ответ от сервиса курсов."

    if data.get("success") is False:
        error_info = data.get("error", {})
        api_message = error_info.get("info") or "неизвестная ошибка API"
        return None, f"API вернул ошибку: {api_message}"

    result = data.get("result")
    if result is None:
        return None, "API не вернул результат конвертации."

    try:
        return float(result), None
    except (TypeError, ValueError):
        return None, "Не удалось прочитать значение курса из ответа API."


def connect_db():
    return sqlite3.connect(DB_PATH, check_same_thread=False)


def init_db():
    with db_lock:
        conn = connect_db()
        try:
            cur = conn.cursor()
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS trips (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    home_country TEXT NOT NULL,
                    dest_country TEXT NOT NULL,
                    home_currency TEXT NOT NULL,
                    dest_currency TEXT NOT NULL,
                    rate REAL NOT NULL,
                    rate_source TEXT NOT NULL,
                    start_home REAL NOT NULL,
                    start_dest REAL NOT NULL,
                    balance_home REAL NOT NULL,
                    balance_dest REAL NOT NULL,
                    is_active INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS expenses (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    trip_id INTEGER NOT NULL,
                    amount_dest REAL NOT NULL,
                    amount_home REAL NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS pending_expenses (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    trip_id INTEGER NOT NULL,
                    amount_dest REAL NOT NULL,
                    amount_home REAL NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.commit()
        finally:
            conn.close()


def main_menu_markup():
    kb = types.InlineKeyboardMarkup(row_width=1)
    kb.add(types.InlineKeyboardButton("✈️ Создать новое путешествие", callback_data="menu:newtrip"))
    kb.add(types.InlineKeyboardButton("🧳 Мои путешествия", callback_data="menu:trips"))
    kb.add(types.InlineKeyboardButton("💱 Конвертер валют", callback_data="menu:convert"))
    kb.add(types.InlineKeyboardButton("💰 Баланс", callback_data="menu:balance"))
    kb.add(types.InlineKeyboardButton("🧾 История расходов", callback_data="menu:history"))
    kb.add(types.InlineKeyboardButton("📈 Изменить курс", callback_data="menu:setrate"))
    return kb


def send_main_menu(chat_id: int, text: str = "Главное меню:"):
    bot.send_message(chat_id, text, reply_markup=main_menu_markup())


def set_active_trip(user_id: int, trip_id: int):
    with db_lock:
        conn = connect_db()
        try:
            cur = conn.cursor()
            cur.execute("UPDATE trips SET is_active = 0 WHERE user_id = ?", (user_id,))
            cur.execute("UPDATE trips SET is_active = 1 WHERE user_id = ? AND id = ?", (user_id, trip_id))
            conn.commit()
        finally:
            conn.close()


def get_active_trip(user_id: int):
    with db_lock:
        conn = connect_db()
        try:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT id, home_country, dest_country, home_currency, dest_currency, rate, rate_source,
                       balance_home, balance_dest
                FROM trips
                WHERE user_id = ? AND is_active = 1
                ORDER BY id DESC
                LIMIT 1
                """,
                (user_id,),
            )
            row = cur.fetchone()
            return row
        finally:
            conn.close()


def list_user_trips(user_id: int):
    with db_lock:
        conn = connect_db()
        try:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT id, home_country, dest_country, home_currency, dest_currency,
                       rate, rate_source, balance_home, balance_dest, is_active
                FROM trips
                WHERE user_id = ?
                ORDER BY created_at DESC
                """,
                (user_id,),
            )
            return cur.fetchall()
        finally:
            conn.close()


def create_trip(
    user_id: int,
    home_country: str,
    dest_country: str,
    home_currency: str,
    dest_currency: str,
    selected_rate: float,
    rate_source: str,
    start_home: float,
    start_dest: float,
):
    with db_lock:
        conn = connect_db()
        try:
            cur = conn.cursor()
            cur.execute("UPDATE trips SET is_active = 0 WHERE user_id = ?", (user_id,))
            cur.execute(
                """
                INSERT INTO trips (
                    user_id, home_country, dest_country, home_currency, dest_currency,
                    rate, rate_source, start_home, start_dest, balance_home, balance_dest,
                    is_active, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                """,
                (
                    user_id,
                    home_country,
                    dest_country,
                    home_currency,
                    dest_currency,
                    selected_rate,
                    rate_source,
                    start_home,
                    start_dest,
                    start_home,
                    start_dest,
                    now_utc_iso(),
                ),
            )
            conn.commit()
        finally:
            conn.close()


def save_pending_expense(user_id: int, trip_id: int, amount_dest: float, amount_home: float):
    with db_lock:
        conn = connect_db()
        try:
            cur = conn.cursor()
            cur.execute(
                """
                INSERT INTO pending_expenses (user_id, trip_id, amount_dest, amount_home, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (user_id, trip_id, amount_dest, amount_home, now_utc_iso()),
            )
            pending_id = cur.lastrowid
            conn.commit()
            return pending_id
        finally:
            conn.close()


def fetch_pending_expense(pending_id: int, user_id: int):
    with db_lock:
        conn = connect_db()
        try:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT id, trip_id, amount_dest, amount_home
                FROM pending_expenses
                WHERE id = ? AND user_id = ?
                """,
                (pending_id, user_id),
            )
            return cur.fetchone()
        finally:
            conn.close()


def delete_pending_expense(pending_id: int, user_id: int):
    with db_lock:
        conn = connect_db()
        try:
            cur = conn.cursor()
            cur.execute("DELETE FROM pending_expenses WHERE id = ? AND user_id = ?", (pending_id, user_id))
            conn.commit()
        finally:
            conn.close()


def apply_expense(user_id: int, trip_id: int, amount_dest: float, amount_home: float):
    with db_lock:
        conn = connect_db()
        try:
            cur = conn.cursor()
            cur.execute(
                """
                INSERT INTO expenses (user_id, trip_id, amount_dest, amount_home, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (user_id, trip_id, amount_dest, amount_home, now_utc_iso()),
            )
            cur.execute(
                """
                UPDATE trips
                SET balance_dest = balance_dest - ?, balance_home = balance_home - ?
                WHERE id = ? AND user_id = ?
                """,
                (amount_dest, amount_home, trip_id, user_id),
            )
            conn.commit()
        finally:
            conn.close()


def get_trip_by_id(user_id: int, trip_id: int):
    with db_lock:
        conn = connect_db()
        try:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT id, home_country, dest_country, home_currency, dest_currency, rate, rate_source,
                       balance_home, balance_dest
                FROM trips
                WHERE id = ? AND user_id = ?
                """,
                (trip_id, user_id),
            )
            return cur.fetchone()
        finally:
            conn.close()


def update_trip_rate(user_id: int, trip_id: int, new_rate: float, source: str):
    with db_lock:
        conn = connect_db()
        try:
            cur = conn.cursor()
            cur.execute(
                """
                UPDATE trips
                SET rate = ?, rate_source = ?
                WHERE id = ? AND user_id = ?
                """,
                (new_rate, source, trip_id, user_id),
            )
            conn.commit()
        finally:
            conn.close()


def get_expense_history(user_id: int, trip_id: int, limit: int = 20):
    with db_lock:
        conn = connect_db()
        try:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT amount_dest, amount_home, created_at
                FROM expenses
                WHERE user_id = ? AND trip_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (user_id, trip_id, limit),
            )
            return cur.fetchall()
        finally:
            conn.close()


def start_new_trip(chat_id: int, user_id: int):
    set_state(user_id, state=STATE_NEWTRIP_HOME)
    bot.send_message(
        chat_id,
        "Создаём новое путешествие.\nВведите страну отправления (или код валюты, например RUB):",
    )


def show_trips(chat_id: int, user_id: int):
    trips = list_user_trips(user_id)
    if not trips:
        send_main_menu(chat_id, "Пока нет путешествий. Создайте первое путешествие.")
        return

    kb = types.InlineKeyboardMarkup(row_width=1)
    for trip in trips:
        trip_id, home_country, dest_country, home_cur, dest_cur, rate, src, bal_home, bal_dest, is_active = trip
        marker = "🟢 " if is_active else ""
        label = f"{marker}🗺️ {home_country} -> {dest_country} ({home_cur}/{dest_cur})"
        kb.add(types.InlineKeyboardButton(label, callback_data=f"switch:{trip_id}"))

    bot.send_message(chat_id, "Ваши путешествия (выберите активное):", reply_markup=kb)


def show_balance(chat_id: int, user_id: int):
    active = get_active_trip(user_id)
    if not active:
        send_main_menu(chat_id, "Нет активного путешествия. Создайте новое или переключитесь.")
        return

    _, home_country, dest_country, home_cur, dest_cur, rate, rate_source, balance_home, balance_dest = active
    bot.send_message(
        chat_id,
        (
            f"Активное путешествие: <b>{home_country} -> {dest_country}</b>\n"
            f"Курс: 1 {home_cur} = {format_rate(rate)} {dest_cur} ({rate_source})\n"
            f"Обратный курс: 1 {dest_cur} = {format_rate(1 / rate)} {home_cur}\n"
            f"Остаток: {format_amount(balance_dest)} {dest_cur} = {format_amount(balance_home)} {home_cur}"
        ),
    )


def show_history(chat_id: int, user_id: int):
    active = get_active_trip(user_id)
    if not active:
        send_main_menu(chat_id, "Нет активного путешествия. Сначала выберите или создайте его.")
        return

    trip_id, _, _, home_cur, dest_cur, _, _, _, _ = active
    history = get_expense_history(user_id, trip_id, 20)
    if not history:
        bot.send_message(chat_id, "История расходов пока пустая.")
        return

    lines = ["Последние расходы:"]
    for amount_dest, amount_home, created_at in history:
        lines.append(
            f"• {format_amount(amount_dest)} {dest_cur} = {format_amount(amount_home)} {home_cur} ({created_at})"
        )
    bot.send_message(chat_id, "\n".join(lines))


def start_set_rate(chat_id: int, user_id: int):
    active = get_active_trip(user_id)
    if not active:
        send_main_menu(chat_id, "Нет активного путешествия. Сначала создайте его.")
        return

    trip_id, _, _, home_cur, dest_cur, _, _, _, _ = active
    current_api_rate, err = api_convert(1.0, home_cur, dest_cur)
    if err:
        bot.send_message(chat_id, f"Не удалось получить курс из API: {err}\nМожно ввести курс вручную.")
    else:
        bot.send_message(
            chat_id,
            (
                f"Текущий API-курс: 1 {home_cur} = {format_rate(current_api_rate)} {dest_cur}\n"
                f"Обратный курс: 1 {dest_cur} = {format_rate(1 / current_api_rate)} {home_cur}"
            ),
        )

    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        types.InlineKeyboardButton("🌐 Использовать API-курс", callback_data=f"rateapi:{trip_id}"),
        types.InlineKeyboardButton("✍️ Ввести вручную", callback_data=f"ratemanual:{trip_id}"),
    )
    bot.send_message(chat_id, "Как обновить курс?", reply_markup=kb)


def start_converter(chat_id: int, user_id: int):
    set_state(user_id, state=STATE_CONVERTER_INPUT)
    bot.send_message(
        chat_id,
        (
            "Режим конвертера валют.\n"
            "Введите в одном из форматов:\n"
            "• 100 USD RUB\n"
            "• 100 usd to rub\n"
            "• 100 доллар в рубль"
        ),
    )


@bot.message_handler(commands=["start"])
def cmd_start(message):
    clear_state(message.from_user.id)
    send_main_menu(
        message.chat.id,
        (
            "Привет! Это миникошелёк путешественника.\n"
            "Создайте путешествие и учитывайте расходы в валюте страны пребывания."
        ),
    )


@bot.message_handler(commands=["newtrip"])
def cmd_newtrip(message):
    start_new_trip(message.chat.id, message.from_user.id)


@bot.message_handler(commands=["switch"])
def cmd_switch(message):
    show_trips(message.chat.id, message.from_user.id)


@bot.message_handler(commands=["balance"])
def cmd_balance(message):
    show_balance(message.chat.id, message.from_user.id)


@bot.message_handler(commands=["history"])
def cmd_history(message):
    show_history(message.chat.id, message.from_user.id)


@bot.message_handler(commands=["setrate"])
def cmd_setrate(message):
    start_set_rate(message.chat.id, message.from_user.id)


@bot.message_handler(commands=["convert"])
def cmd_convert(message):
    start_converter(message.chat.id, message.from_user.id)


@bot.callback_query_handler(func=lambda call: True)
def callback_router(call):
    user_id = call.from_user.id
    chat_id = call.message.chat.id
    data = call.data

    if data == "menu:newtrip":
        bot.answer_callback_query(call.id)
        start_new_trip(chat_id, user_id)
        return
    if data == "menu:trips":
        bot.answer_callback_query(call.id)
        show_trips(chat_id, user_id)
        return
    if data == "menu:convert":
        bot.answer_callback_query(call.id)
        start_converter(chat_id, user_id)
        return
    if data == "menu:balance":
        bot.answer_callback_query(call.id)
        show_balance(chat_id, user_id)
        return
    if data == "menu:history":
        bot.answer_callback_query(call.id)
        show_history(chat_id, user_id)
        return
    if data == "menu:setrate":
        bot.answer_callback_query(call.id)
        start_set_rate(chat_id, user_id)
        return

    if data.startswith("switch:"):
        trip_id = int(data.split(":")[1])
        trip = get_trip_by_id(user_id, trip_id)
        if not trip:
            bot.answer_callback_query(call.id, "Путешествие не найдено.")
            return
        set_active_trip(user_id, trip_id)
        bot.answer_callback_query(call.id, "Активное путешествие изменено.")
        show_balance(chat_id, user_id)
        return

    if data == "newtrip:rate_ok":
        state = get_state(user_id)
        if state.get("state") not in {STATE_NEWTRIP_DEST, STATE_NEWTRIP_INITIAL_SUM}:
            bot.answer_callback_query(call.id, "Сессия создания устарела. Начните заново.")
            return
        set_state(
            user_id,
            selected_rate=state.get("api_rate"),
            rate_source="api",
            state=STATE_NEWTRIP_INITIAL_SUM,
        )
        bot.answer_callback_query(call.id)
        bot.send_message(chat_id, f"Введите начальную сумму в {state['home_currency']}:")
        return

    if data == "newtrip:rate_manual":
        state = get_state(user_id)
        if state.get("state") not in {STATE_NEWTRIP_DEST, STATE_NEWTRIP_INITIAL_SUM}:
            bot.answer_callback_query(call.id, "Сессия создания устарела. Начните заново.")
            return
        set_state(user_id, state=STATE_NEWTRIP_MANUAL_RATE)
        bot.answer_callback_query(call.id)
        bot.send_message(
            chat_id,
            (
                f"Введите курс вручную: сколько {state['dest_currency']} дают за 1 {state['home_currency']}.\n"
                "Например: 12.8"
            ),
        )
        return

    if data.startswith("expenseyes:"):
        pending_id = int(data.split(":")[1])
        pending = fetch_pending_expense(pending_id, user_id)
        if not pending:
            bot.answer_callback_query(call.id, "Запись уже обработана или не найдена.")
            return
        _, trip_id, amount_dest, amount_home = pending
        trip = get_trip_by_id(user_id, trip_id)
        if not trip:
            delete_pending_expense(pending_id, user_id)
            bot.answer_callback_query(call.id, "Путешествие не найдено.")
            return
        apply_expense(user_id, trip_id, amount_dest, amount_home)
        delete_pending_expense(pending_id, user_id)
        bot.answer_callback_query(call.id, "Расход учтён.")
        show_balance(chat_id, user_id)
        return

    if data.startswith("expenseno:"):
        pending_id = int(data.split(":")[1])
        delete_pending_expense(pending_id, user_id)
        bot.answer_callback_query(call.id, "Не учитываю расход.")
        return

    if data.startswith("rateapi:"):
        trip_id = int(data.split(":")[1])
        trip = get_trip_by_id(user_id, trip_id)
        if not trip:
            bot.answer_callback_query(call.id, "Путешествие не найдено.")
            return
        _, _, _, home_cur, dest_cur, _, _, _, _ = trip
        new_rate, err = api_convert(1.0, home_cur, dest_cur)
        if err:
            bot.answer_callback_query(call.id, "Не удалось получить курс.")
            bot.send_message(chat_id, f"Ошибка API: {err}")
            return
        update_trip_rate(user_id, trip_id, new_rate, "api")
        bot.answer_callback_query(call.id, "Курс обновлён из API.")
        show_balance(chat_id, user_id)
        return

    if data.startswith("ratemanual:"):
        trip_id = int(data.split(":")[1])
        trip = get_trip_by_id(user_id, trip_id)
        if not trip:
            bot.answer_callback_query(call.id, "Путешествие не найдено.")
            return
        _, _, _, home_cur, dest_cur, _, _, _, _ = trip
        set_state(user_id, state=STATE_SETRATE_MANUAL, setrate_trip_id=trip_id)
        bot.answer_callback_query(call.id)
        bot.send_message(
            chat_id,
            f"Введите новый курс: сколько {dest_cur} за 1 {home_cur}.",
        )
        return

    bot.answer_callback_query(call.id, "Команда не распознана.")


def handle_newtrip_step(message, state):
    user_id = message.from_user.id
    text = message.text.strip()

    if state["state"] == STATE_NEWTRIP_HOME:
        home_currency = resolve_currency(text)
        if not home_currency:
            bot.send_message(
                message.chat.id,
                "Не смог определить валюту страны. Введите страну понятнее или сразу код (например, RUB).",
            )
            return
        set_state(
            user_id,
            state=STATE_NEWTRIP_DEST,
            home_country=text,
            home_currency=home_currency,
        )
        bot.send_message(
            message.chat.id,
            "Введите страну назначения (или код валюты, например CNY):",
        )
        return

    if state["state"] == STATE_NEWTRIP_DEST:
        dest_currency = resolve_currency(text)
        if not dest_currency:
            bot.send_message(
                message.chat.id,
                "Не смог определить валюту страны назначения. Укажите страну иначе или код валюты (например, CNY).",
            )
            return

        home_currency = state["home_currency"]
        api_rate, err = api_convert(1.0, home_currency, dest_currency)
        if err:
            bot.send_message(
                message.chat.id,
                f"Не удалось проверить валютную пару {home_currency}/{dest_currency}: {err}",
            )
            return

        set_state(
            user_id,
            state=STATE_NEWTRIP_DEST,
            dest_country=text,
            dest_currency=dest_currency,
            api_rate=api_rate,
        )

        kb = types.InlineKeyboardMarkup(row_width=2)
        kb.add(
            types.InlineKeyboardButton("✅ Подходит", callback_data="newtrip:rate_ok"),
            types.InlineKeyboardButton("✍️ Ввести курс вручную", callback_data="newtrip:rate_manual"),
        )
        bot.send_message(
            message.chat.id,
            (
                f"Для {state['home_country']} доступна валюта {home_currency}, "
                f"для {text} — {dest_currency}.\n"
                f"Предлагаю курс из API: 1 {home_currency} = {format_rate(api_rate)} {dest_currency}\n"
                f"Обратный курс: 1 {dest_currency} = {format_rate(1 / api_rate)} {home_currency}\n"
                "Подходит курс?"
            ),
            reply_markup=kb,
        )
        return

    if state["state"] == STATE_NEWTRIP_MANUAL_RATE:
        manual_rate = parse_number(text)
        if manual_rate is None or manual_rate <= 0:
            bot.send_message(message.chat.id, "Нужен положительный числовой курс. Например: 12.8")
            return
        set_state(user_id, selected_rate=manual_rate, rate_source="manual", state=STATE_NEWTRIP_INITIAL_SUM)
        bot.send_message(message.chat.id, f"Введите начальную сумму в {state['home_currency']}:")
        return

    if state["state"] == STATE_NEWTRIP_INITIAL_SUM:
        initial_home = parse_number(text)
        if initial_home is None or initial_home <= 0:
            bot.send_message(message.chat.id, "Введите положительную числовую сумму. Например: 15000")
            return

        # Стартовый баланс в валюте назначения считаем строго через API.
        start_dest, err = api_convert(initial_home, state["home_currency"], state["dest_currency"])
        if err:
            bot.send_message(
                message.chat.id,
                (
                    "Не удалось выполнить стартовую конвертацию через API. "
                    f"Проверьте пару валют и попробуйте снова.\nОшибка: {err}"
                ),
            )
            return

        selected_rate = state.get("selected_rate", state["api_rate"])
        rate_source = state.get("rate_source", "api")
        create_trip(
            user_id=user_id,
            home_country=state["home_country"],
            dest_country=state["dest_country"],
            home_currency=state["home_currency"],
            dest_currency=state["dest_currency"],
            selected_rate=selected_rate,
            rate_source=rate_source,
            start_home=initial_home,
            start_dest=start_dest,
        )
        clear_state(user_id)
        bot.send_message(
            message.chat.id,
            (
                "Путешествие создано.\n"
                f"Стартовый баланс: {format_amount(start_dest)} {state['dest_currency']} "
                f"= {format_amount(initial_home)} {state['home_currency']}\n"
                f"Рабочий курс: 1 {state['home_currency']} = {format_rate(selected_rate)} "
                f"{state['dest_currency']} ({rate_source})\n"
                f"Обратный курс: 1 {state['dest_currency']} = "
                f"{format_rate(1 / selected_rate)} {state['home_currency']}"
            ),
        )
        show_balance(message.chat.id, user_id)
        send_main_menu(message.chat.id)
        return


def handle_expense_message(message):
    user_id = message.from_user.id
    amount_dest = parse_number(message.text)
    if amount_dest is None:
        return False
    if amount_dest <= 0:
        bot.send_message(message.chat.id, "Сумма расхода должна быть больше нуля.")
        return True

    active = get_active_trip(user_id)
    if not active:
        send_main_menu(message.chat.id, "Нет активного путешествия. Сначала создайте или выберите его.")
        return True

    trip_id, _, _, home_cur, dest_cur, rate, _, _, _ = active
    if rate <= 0:
        bot.send_message(message.chat.id, "Некорректный курс в путешествии. Обновите курс через меню.")
        return True

    amount_home = amount_dest / rate
    pending_id = save_pending_expense(user_id, trip_id, amount_dest, amount_home)
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        types.InlineKeyboardButton("✅ Да", callback_data=f"expenseyes:{pending_id}"),
        types.InlineKeyboardButton("❌ Нет", callback_data=f"expenseno:{pending_id}"),
    )
    bot.send_message(
        message.chat.id,
        (
            f"{format_amount(amount_dest)} {dest_cur} = {format_amount(amount_home)} {home_cur}\n"
            "Учесть как расход?"
        ),
        reply_markup=kb,
    )
    return True


@bot.message_handler(content_types=["text"])
def text_router(message):
    if message.text.startswith("/"):
        return

    user_id = message.from_user.id
    state = get_state(user_id)
    current_state = state.get("state")

    if current_state in {
        STATE_NEWTRIP_HOME,
        STATE_NEWTRIP_DEST,
        STATE_NEWTRIP_MANUAL_RATE,
        STATE_NEWTRIP_INITIAL_SUM,
    }:
        handle_newtrip_step(message, state)
        return

    if current_state == STATE_SETRATE_MANUAL:
        new_rate = parse_number(message.text)
        if new_rate is None or new_rate <= 0:
            bot.send_message(message.chat.id, "Введите положительное число для курса.")
            return
        trip_id = state.get("setrate_trip_id")
        if not trip_id:
            clear_state(user_id)
            bot.send_message(message.chat.id, "Сессия изменения курса устарела. Откройте раздел снова.")
            return
        update_trip_rate(user_id, trip_id, new_rate, "manual")
        clear_state(user_id)
        bot.send_message(message.chat.id, "Курс обновлён вручную.")
        show_balance(message.chat.id, user_id)
        return

    if current_state == STATE_CONVERTER_INPUT:
        amount, from_cur, to_cur = parse_converter_input(message.text)
        if amount is None or amount <= 0 or not from_cur or not to_cur:
            bot.send_message(
                message.chat.id,
                (
                    "Не удалось распознать запрос.\n"
                    "Пример: 100 USD RUB или 100 usd to rub."
                ),
            )
            return

        converted, err = api_convert(amount, from_cur, to_cur)
        if err:
            bot.send_message(message.chat.id, f"Ошибка конвертации: {err}")
            return

        clear_state(user_id)
        bot.send_message(
            message.chat.id,
            f"{format_amount(amount)} {from_cur} = {format_amount(converted)} {to_cur}",
        )
        send_main_menu(message.chat.id, "Конвертация выполнена.")
        return

    if handle_expense_message(message):
        return

    send_main_menu(
        message.chat.id,
        (
            "Не понял сообщение.\n"
            "Введите число для расхода в валюте страны пребывания или используйте кнопки меню."
        ),
    )


if __name__ == "__main__":
    init_db()
    print("Traveler wallet bot started...")
    bot.infinity_polling(skip_pending=True)
