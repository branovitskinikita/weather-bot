import asyncio
import logging
import os
import ssl
import sqlite3
from dataclasses import dataclass
from datetime import datetime, time
from pathlib import Path
from typing import Iterable
from zoneinfo import ZoneInfo

import aiohttp
import certifi
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import BotCommand, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message


TIMEZONE = ZoneInfo("Europe/Minsk")
DATABASE_PATH = Path(os.getenv("DATABASE_PATH", "weather_bot.sqlite3"))
DEFAULT_DAILY_SEND_TIME = os.getenv("DAILY_SEND_TIME", "08:00")
DEFAULT_BOT_DESCRIPTION = (
    "☀️ Твой ежедневный прогноз погоды по Беларуси простыми словами.\n\n"
    "Я не просто показываю градусы, а подсказываю по-человечески:\n"
    "🌡 насколько будет тепло или холодно\n"
    "☔ брать ли зонт\n"
    "👕 что лучше надеть\n"
    "💨 ждать ли сильный ветер\n"
    "😄 и иногда добавляю немного настроения\n\n"
    "Выбери свой город — и каждое утро получай понятный прогноз без сложных терминов."
)
DEFAULT_BOT_SHORT_DESCRIPTION = "Погода по Беларуси человеческим языком."
ADMIN_IDS = {
    int(admin_id)
    for admin_id in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",")
    if admin_id
}

DEFAULT_TEMPLATE = (
    "{emoji} Погода в {city} на сегодня\n\n"
    "{summary}\n\n"
    "🌡 Температура: {temp_min}…{temp_max} °C\n"
    "💨 Ветер: до {wind_speed} км/ч\n"
    "☔ {umbrella}\n"
    "👕 {clothes}\n\n"
    "{joke}"
)

COMPACT_TEMPLATE = (
    "{emoji} {city}: {summary}\n"
    "🌡 {temp_min}…{temp_max} °C, 💨 до {wind_speed} км/ч\n"
    "☔ {umbrella}\n"
    "👕 {clothes}"
)

DETAILED_TEMPLATE = (
    "{emoji} Доброе утро! Погода в {city}\n\n"
    "Сегодня будет {condition}. Температура от {temp_min} до {temp_max} °C, "
    "ветер может разгоняться до {wind_speed} км/ч.\n\n"
    "☔ Зонт: {umbrella}\n"
    "👕 Одежда: {clothes}\n\n"
    "{joke}"
)

FORMAT_TEMPLATES = {
    "default": DEFAULT_TEMPLATE,
    "compact": COMPACT_TEMPLATE,
    "detailed": DETAILED_TEMPLATE,
}


def parse_daily_send_time(value: str) -> time:
    try:
        hour_text, minute_text = value.split(":", 1)
        return time(hour=int(hour_text), minute=int(minute_text))
    except ValueError as error:
        raise RuntimeError("DAILY_SEND_TIME must use HH:MM format, for example 08:00") from error


@dataclass(frozen=True)
class City:
    slug: str
    name: str
    latitude: float
    longitude: float


CITIES: tuple[City, ...] = (
    City("minsk", "Минск", 53.9006, 27.5590),
    City("gomel", "Гомель", 52.4412, 30.9878),
    City("mogilev", "Могилёв", 53.9007, 30.3314),
    City("vitebsk", "Витебск", 55.1904, 30.2049),
    City("grodno", "Гродно", 53.6694, 23.8131),
    City("brest", "Брест", 52.0976, 23.7341),
    City("bobruisk", "Бобруйск", 53.1384, 29.2214),
    City("baranovichi", "Барановичи", 53.1327, 26.0139),
    City("borisov", "Борисов", 54.2279, 28.5050),
    City("pinsk", "Пинск", 52.1229, 26.0951),
    City("orsha", "Орша", 54.5081, 30.4172),
    City("mozyr", "Мозырь", 52.0495, 29.2456),
)

CITY_BY_SLUG = {city.slug: city for city in CITIES}


def connect_db() -> sqlite3.Connection:
    connection = sqlite3.connect(DATABASE_PATH)
    connection.row_factory = sqlite3.Row
    return connection


def init_db() -> None:
    with connect_db() as db:
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                telegram_id INTEGER PRIMARY KEY,
                city_slug TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                last_daily_sent_on TEXT
            )
            """
        )
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )


def get_setting(key: str, default: str) -> str:
    with connect_db() as db:
        row = db.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    if not row:
        return default
    return row["value"]


def set_setting(key: str, value: str) -> None:
    now = datetime.now(TIMEZONE).isoformat()
    with connect_db() as db:
        db.execute(
            """
            INSERT INTO settings (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_at = excluded.updated_at
            """,
            (key, value, now),
        )


def save_user_city(telegram_id: int, city_slug: str) -> None:
    now = datetime.now(TIMEZONE).isoformat()
    with connect_db() as db:
        db.execute(
            """
            INSERT INTO users (telegram_id, city_slug, created_at, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(telegram_id) DO UPDATE SET
                city_slug = excluded.city_slug,
                updated_at = excluded.updated_at
            """,
            (telegram_id, city_slug, now, now),
        )


def get_user_city(telegram_id: int) -> City | None:
    with connect_db() as db:
        row = db.execute(
            "SELECT city_slug FROM users WHERE telegram_id = ?",
            (telegram_id,),
        ).fetchone()
    if not row:
        return None
    return CITY_BY_SLUG.get(row["city_slug"])


def iter_users_for_daily_send(today: str) -> Iterable[sqlite3.Row]:
    with connect_db() as db:
        rows = db.execute(
            """
            SELECT telegram_id, city_slug
            FROM users
            WHERE last_daily_sent_on IS NULL OR last_daily_sent_on != ?
            """,
            (today,),
        ).fetchall()
    return rows


def mark_daily_sent(telegram_id: int, today: str) -> None:
    with connect_db() as db:
        db.execute(
            "UPDATE users SET last_daily_sent_on = ?, updated_at = ? WHERE telegram_id = ?",
            (today, datetime.now(TIMEZONE).isoformat(), telegram_id),
        )


def city_keyboard() -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for index in range(0, len(CITIES), 2):
        rows.append(
            [
                InlineKeyboardButton(
                    text=city.name,
                    callback_data=f"city:{city.slug}",
                )
                for city in CITIES[index : index + 2]
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def fetch_weather(city: City) -> dict:
    params = {
        "latitude": city.latitude,
        "longitude": city.longitude,
        "timezone": "Europe/Minsk",
        "forecast_days": 1,
        "daily": ",".join(
            [
                "weather_code",
                "temperature_2m_max",
                "temperature_2m_min",
                "precipitation_probability_max",
                "rain_sum",
                "showers_sum",
                "snowfall_sum",
                "wind_speed_10m_max",
            ]
        ),
    }
    ssl_context = ssl.create_default_context(cafile=certifi.where())
    connector = aiohttp.TCPConnector(ssl=ssl_context)
    async with aiohttp.ClientSession(connector=connector) as session:
        async with session.get(
            "https://api.open-meteo.com/v1/forecast",
            params=params,
            timeout=aiohttp.ClientTimeout(total=12),
        ) as response:
            response.raise_for_status()
            return await response.json()


def weather_phrase(code: int) -> str:
    phrases = {
        0: "ясно",
        1: "в основном ясно",
        2: "переменная облачность",
        3: "пасмурно",
        45: "туманно",
        48: "туманно и сыро",
        51: "лёгкая морось",
        53: "морось",
        55: "сильная морось",
        61: "небольшой дождь",
        63: "дождь",
        65: "сильный дождь",
        71: "небольшой снег",
        73: "снег",
        75: "сильный снег",
        80: "короткие ливни",
        81: "ливни",
        82: "сильные ливни",
        95: "гроза",
        96: "гроза с градом",
        99: "сильная гроза с градом",
    }
    return phrases.get(code, "погода переменчивая")


def weather_emoji(code: int) -> str:
    if code in {0, 1}:
        return "☀️"
    if code in {2, 3}:
        return "⛅"
    if code in {45, 48}:
        return "🌫"
    if code in {51, 53, 55, 61, 63, 65, 80, 81, 82}:
        return "🌧"
    if code in {71, 73, 75}:
        return "❄️"
    if code in {95, 96, 99}:
        return "⛈"
    return "🌤"


def clothing_advice(temp_min: float, temp_max: float, wind_speed: float) -> str:
    if temp_max >= 26:
        advice = "Одевайся легко: футболка, лёгкие брюки или шорты. Сегодня без героизма в тёплой кофте."
    elif temp_max >= 18:
        advice = "Подойдёт худи или лёгкая куртка, особенно утром."
    elif temp_max >= 10:
        advice = "Лучше надеть куртку: утром и вечером может быть свежо."
    elif temp_max >= 0:
        advice = "Нужна тёплая куртка, шапка будет не лишней."
    else:
        advice = "Одевайся по-зимнему: тёплая куртка, шапка и перчатки. Красота красотой, но уши дороже."

    if temp_max - temp_min >= 10:
        advice += " Температура заметно меняется в течение дня, слой одежды пригодится."
    if wind_speed >= 35:
        advice += " Ветер бодрый, лучше выбрать что-то непродуваемое."
    return advice


def umbrella_advice(precipitation_probability: int, rain: float, showers: float, snowfall: float) -> str:
    if snowfall > 0:
        return "Зонт не главный герой дня, а вот обувь лучше тёплую и нескользкую."
    if precipitation_probability >= 60 or rain + showers >= 2:
        return "Зонт лучше взять: дождь вполне вероятен. Пусть лежит в сумке и чувствует себя нужным."
    if precipitation_probability >= 35 or rain + showers > 0:
        return "Зонт можно взять на всякий случай, особенно если будешь долго гулять."
    return "Зонт, скорее всего, не понадобится."


def day_joke(code: int, temp_max: float, wind_speed: float, precipitation_probability: int) -> str:
    if code in {95, 96, 99}:
        return "План на день: не спорить с небом. Оно сегодня громкое."
    if precipitation_probability >= 60:
        return "Если обувь промокает от одного взгляда на лужу — сегодня не её день."
    if wind_speed >= 35:
        return "Причёска может жить своей жизнью. Это нормально, у неё тоже планы."
    if temp_max >= 26:
        return "Вода с собой — хорошая идея. Организм скажет спасибо без лишней драмы."
    if temp_max <= 0:
        return "Сегодня тот день, когда шарф внезапно становится лучшим другом."
    if code in {0, 1}:
        return "Небо выглядит дружелюбно. Редкий случай, когда прогноз не строит интригу."
    return "День обычный, но одежду лучше выбрать с умом — погода любит маленькие сюрпризы."


def build_forecast_text(city: City, data: dict) -> str:
    daily = data["daily"]
    code = int(daily["weather_code"][0])
    temp_max = round(float(daily["temperature_2m_max"][0]))
    temp_min = round(float(daily["temperature_2m_min"][0]))
    precipitation_probability = int(daily["precipitation_probability_max"][0] or 0)
    rain = float(daily["rain_sum"][0] or 0)
    showers = float(daily["showers_sum"][0] or 0)
    snowfall = float(daily["snowfall_sum"][0] or 0)
    wind_speed = round(float(daily["wind_speed_10m_max"][0]))

    condition = weather_phrase(code)
    template = get_setting("message_template", DEFAULT_TEMPLATE)
    values = {
        "city": city.name,
        "emoji": weather_emoji(code),
        "condition": condition,
        "summary": f"Будет {condition}. В целом день понятный, но лучше глянуть на детали ниже.",
        "temp_min": temp_min,
        "temp_max": temp_max,
        "wind_speed": wind_speed,
        "umbrella": umbrella_advice(precipitation_probability, rain, showers, snowfall),
        "clothes": clothing_advice(temp_min, temp_max, wind_speed),
        "joke": day_joke(code, temp_max, wind_speed, precipitation_probability),
    }
    try:
        return template.format(**values)
    except KeyError as error:
        logging.exception("Bad message template")
        return f"В шаблоне прогноза неизвестная переменная: {error}. Админу нужно поправить /admin_template."


async def send_forecast(bot: Bot, chat_id: int, city: City) -> None:
    try:
        data = await fetch_weather(city)
        await bot.send_message(chat_id, build_forecast_text(city, data))
    except Exception:
        logging.exception("Failed to send forecast to %s", chat_id)
        await bot.send_message(
            chat_id,
            "Не получилось получить прогноз. Попробуй чуть позже командой /weather.",
        )


async def start(message: Message) -> None:
    city = get_user_city(message.from_user.id)
    if city:
        await message.answer(
            f"Привет! Сейчас у тебя выбран город {city.name}.\n"
            "Я буду присылать прогноз каждый день утром.\n\n"
            "Хочешь сменить город? Нажми /city."
        )
        return

    await message.answer(
        f"{DEFAULT_BOT_DESCRIPTION}\n\nДля начала выбери свой город:",
        reply_markup=city_keyboard(),
    )


async def choose_city(message: Message) -> None:
    await message.answer("Выбери город:", reply_markup=city_keyboard())


async def help_command(message: Message) -> None:
    await message.answer(
        "Я присылаю прогноз погоды по Беларуси человеческим языком ☀️\n\n"
        "/weather - прогноз на сегодня\n"
        "/city - сменить город\n"
        "/help - подсказка\n"
        "/myid - узнать свой Telegram ID"
    )


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


async def my_id(message: Message) -> None:
    await message.answer(f"Твой Telegram ID: `{message.from_user.id}`", parse_mode="Markdown")


async def admin_panel(message: Message) -> None:
    if not is_admin(message.from_user.id):
        await message.answer(
            "Админка закрыта 🔒\n\n"
            f"Твой Telegram ID: `{message.from_user.id}`\n"
            "Чтобы открыть доступ, добавь этот ID в `ADMIN_IDS` на сервере.",
            parse_mode="Markdown",
        )
        return

    daily_time = get_setting("daily_send_time", DEFAULT_DAILY_SEND_TIME)
    await message.answer(
        "Админка погоды ⚙️\n\n"
        f"Сейчас рассылка: {daily_time}\n\n"
        "Команды:\n"
        "/admin_time 08:30 - поменять время рассылки\n"
        "/admin_format default - обычный формат\n"
        "/admin_format compact - короткий формат\n"
        "/admin_format detailed - подробный формат\n"
        "/admin_template текст - свой шаблон\n"
        "/admin_template_default - вернуть стандартный шаблон\n"
        "/admin_description текст - описание бота\n"
        "/admin_preview - посмотреть пример прогноза"
    )


async def admin_time(message: Message) -> None:
    if not is_admin(message.from_user.id):
        await admin_panel(message)
        return

    parts = message.text.split(maxsplit=1)
    if len(parts) < 2:
        await message.answer("Напиши время так: /admin_time 08:30")
        return

    value = parts[1].strip()
    try:
        parse_daily_send_time(value)
    except RuntimeError:
        await message.answer("Время нужно в формате HH:MM, например /admin_time 08:30")
        return

    set_setting("daily_send_time", value)
    await message.answer(f"Готово. Теперь ежедневный прогноз будет приходить в {value} по Минску.")


async def admin_format(message: Message) -> None:
    if not is_admin(message.from_user.id):
        await admin_panel(message)
        return

    parts = message.text.split(maxsplit=1)
    if len(parts) < 2 or parts[1].strip() not in FORMAT_TEMPLATES:
        await message.answer("Выбери формат: /admin_format default, compact или detailed")
        return

    name = parts[1].strip()
    set_setting("message_template", FORMAT_TEMPLATES[name])
    await message.answer(f"Готово. Формат прогноза: {name}. Проверь через /admin_preview")


async def admin_template(message: Message) -> None:
    if not is_admin(message.from_user.id):
        await admin_panel(message)
        return

    parts = message.text.split(maxsplit=1)
    if len(parts) < 2:
        await message.answer(
            "Пришли шаблон после команды.\n\n"
            "Можно использовать переменные:\n"
            "{city}, {emoji}, {condition}, {summary}, {temp_min}, {temp_max}, "
            "{wind_speed}, {umbrella}, {clothes}, {joke}\n\n"
            "Для переносов строк пиши \\n"
        )
        return

    template = parts[1].replace("\\n", "\n")
    set_setting("message_template", template)
    await message.answer("Готово. Свой шаблон сохранён. Проверь через /admin_preview")


async def admin_template_default(message: Message) -> None:
    if not is_admin(message.from_user.id):
        await admin_panel(message)
        return

    set_setting("message_template", DEFAULT_TEMPLATE)
    await message.answer("Готово. Вернул стандартный шаблон прогноза.")


async def admin_description(message: Message, bot: Bot) -> None:
    if not is_admin(message.from_user.id):
        await admin_panel(message)
        return

    parts = message.text.split(maxsplit=1)
    if len(parts) < 2:
        await message.answer("Напиши описание так: /admin_description Текст описания бота")
        return

    description = parts[1].strip()
    set_setting("bot_description", description)
    await bot.set_my_description(description=description)
    await bot.set_my_short_description(short_description=description[:120])
    await message.answer("Готово. Описание бота обновлено.")


async def admin_preview(message: Message) -> None:
    if not is_admin(message.from_user.id):
        await admin_panel(message)
        return

    city = get_user_city(message.from_user.id) or CITY_BY_SLUG["minsk"]
    data = await fetch_weather(city)
    await message.answer(build_forecast_text(city, data))


async def current_weather(message: Message, bot: Bot) -> None:
    city = get_user_city(message.from_user.id)
    if not city:
        await message.answer("Сначала выбери город:", reply_markup=city_keyboard())
        return
    await send_forecast(bot, message.chat.id, city)


async def city_selected(callback: CallbackQuery, bot: Bot) -> None:
    slug = callback.data.split(":", 1)[1]
    city = CITY_BY_SLUG.get(slug)
    if not city:
        await callback.answer("Не знаю такой город", show_alert=True)
        return

    save_user_city(callback.from_user.id, city.slug)
    await callback.message.edit_text(f"Готово, выбран город {city.name}.")
    await callback.answer()
    await send_forecast(bot, callback.message.chat.id, city)


async def daily_weather_loop(bot: Bot) -> None:
    while True:
        now = datetime.now(TIMEZONE)
        today = now.date().isoformat()
        daily_send_time = parse_daily_send_time(get_setting("daily_send_time", DEFAULT_DAILY_SEND_TIME))
        if now.time().hour == daily_send_time.hour and now.time().minute == daily_send_time.minute:
            for row in iter_users_for_daily_send(today):
                city = CITY_BY_SLUG.get(row["city_slug"])
                if not city:
                    continue
                await send_forecast(bot, row["telegram_id"], city)
                mark_daily_sent(row["telegram_id"], today)
                await asyncio.sleep(0.2)
        await asyncio.sleep(30)


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    token = os.getenv("BOT_TOKEN")
    if not token:
        raise RuntimeError("Set BOT_TOKEN environment variable")

    init_db()
    bot = Bot(token=token)
    description = get_setting("bot_description", DEFAULT_BOT_DESCRIPTION)
    await bot.set_my_description(description=description)
    await bot.set_my_short_description(
        short_description=get_setting("bot_short_description", DEFAULT_BOT_SHORT_DESCRIPTION)
    )
    await bot.set_my_commands(
        [
            BotCommand(command="start", description="Начать и выбрать город"),
            BotCommand(command="weather", description="Прогноз на сегодня"),
            BotCommand(command="city", description="Сменить город"),
            BotCommand(command="help", description="Подсказка"),
            BotCommand(command="myid", description="Мой Telegram ID"),
            BotCommand(command="admin", description="Админка"),
        ]
    )
    dispatcher = Dispatcher()

    dispatcher.message.register(start, Command("start"))
    dispatcher.message.register(choose_city, Command("city"))
    dispatcher.message.register(help_command, Command("help"))
    dispatcher.message.register(my_id, Command("myid"))
    dispatcher.message.register(admin_panel, Command("admin"))
    dispatcher.message.register(admin_time, Command("admin_time"))
    dispatcher.message.register(admin_format, Command("admin_format"))
    dispatcher.message.register(admin_template, Command("admin_template"))
    dispatcher.message.register(admin_template_default, Command("admin_template_default"))
    dispatcher.message.register(admin_description, Command("admin_description"))
    dispatcher.message.register(admin_preview, Command("admin_preview"))
    dispatcher.message.register(current_weather, Command("weather"))
    dispatcher.callback_query.register(city_selected, F.data.startswith("city:"))

    asyncio.create_task(daily_weather_loop(bot))
    await dispatcher.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
