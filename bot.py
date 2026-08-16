import asyncio
import logging
import os
from datetime import datetime, date, time, timedelta
from typing import Optional, List

import aiosqlite
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.enums import ParseMode
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise ValueError("BOT_TOKEN не установлен!")

DB_PATH = "birthday_bot.db"
REMINDER_HOUR = 10  # Во сколько присылать напоминания (по UTC+3 можно потом настроить)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

bot = Bot(token=BOT_TOKEN)
storage = MemoryStorage()
dp = Dispatcher(storage=storage)
router = Router()
dp.include_router(router)

scheduler = AsyncIOScheduler()


# ================== FSM ==================
class AddBirthday(StatesGroup):
    waiting_name = State()
    waiting_date = State()
    waiting_year = State()
    waiting_reminders = State()


# ================== DATABASE ==================
async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                full_name TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS birthdays (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                day INTEGER NOT NULL,
                month INTEGER NOT NULL,
                year INTEGER,
                remind_every_day INTEGER DEFAULT 0,
                remind_30 INTEGER DEFAULT 1,
                remind_14 INTEGER DEFAULT 0,
                remind_10 INTEGER DEFAULT 1,
                remind_7 INTEGER DEFAULT 1,
                remind_3 INTEGER DEFAULT 1,
                remind_1 INTEGER DEFAULT 1,
                remind_on_day INTEGER DEFAULT 1,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(user_id)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS sent_reminders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                birthday_id INTEGER,
                remind_type TEXT,
                sent_date TEXT,
                UNIQUE(birthday_id, remind_type, sent_date)
            )
        """)
        await db.commit()


async def get_or_create_user(user_id: int, username: Optional[str], full_name: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT OR IGNORE INTO users (user_id, username, full_name) VALUES (?, ?, ?)",
            (user_id, username, full_name)
        )
        await db.execute(
            "UPDATE users SET username = ?, full_name = ? WHERE user_id = ?",
            (username, full_name, user_id)
        )
        await db.commit()


async def add_birthday(user_id: int, name: str, day: int, month: int, year: Optional[int],
                       reminders: dict) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("""
            INSERT INTO birthdays 
            (user_id, name, day, month, year, 
             remind_every_day, remind_30, remind_14, remind_10, remind_7, remind_3, remind_1, remind_on_day)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            user_id, name, day, month, year,
            reminders.get("every_day", 0),
            reminders.get("30", 1),
            reminders.get("14", 0),
            reminders.get("10", 1),
            reminders.get("7", 1),
            reminders.get("3", 1),
            reminders.get("1", 1),
            reminders.get("on_day", 1),
        ))
        await db.commit()
        return cur.lastrowid


async def get_user_birthdays(user_id: int) -> List[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT * FROM birthdays WHERE user_id = ? ORDER BY month, day",
            (user_id,)
        )
        rows = await cur.fetchall()
        return [dict(r) for r in rows]


async def get_birthday(bday_id: int) -> Optional[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM birthdays WHERE id = ?", (bday_id,))
        row = await cur.fetchone()
        return dict(row) if row else None


async def delete_birthday(bday_id: int, user_id: int) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "DELETE FROM birthdays WHERE id = ? AND user_id = ?",
            (bday_id, user_id)
        )
        await db.commit()
        return cur.rowcount > 0


async def get_all_birthdays() -> List[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM birthdays")
        rows = await cur.fetchall()
        return [dict(r) for r in rows]


async def was_reminder_sent(bday_id: int, remind_type: str, sent_date: str) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT 1 FROM sent_reminders WHERE birthday_id = ? AND remind_type = ? AND sent_date = ?",
            (bday_id, remind_type, sent_date)
        )
        return bool(await cur.fetchone())


async def mark_reminder_sent(bday_id: int, remind_type: str, sent_date: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT OR IGNORE INTO sent_reminders (birthday_id, remind_type, sent_date) VALUES (?, ?, ?)",
            (bday_id, remind_type, sent_date)
        )
        await db.commit()


# ================== DATE HELPERS ==================
def days_until_birthday(day: int, month: int, today: Optional[date] = None) -> int:
    today = today or date.today()
    this_year = date(today.year, month, day)
    if this_year < today:
        next_bday = date(today.year + 1, month, day)
    else:
        next_bday = this_year
    return (next_bday - today).days


def days_since_birthday(day: int, month: int, today: Optional[date] = None) -> int:
    today = today or date.today()
    this_year = date(today.year, month, day)
    if this_year > today:
        last_bday = date(today.year - 1, month, day)
    else:
        last_bday = this_year
    return (today - last_bday).days


def age_in_days(day: int, month: int, year: int, today: Optional[date] = None) -> int:
    today = today or date.today()
    born = date(year, month, day)
    return (today - born).days


def format_birthday_info(b: dict) -> str:
    today = date.today()
    left = days_until_birthday(b["day"], b["month"], today)
    passed = days_since_birthday(b["day"], b["month"], today)

    year_str = f", {b['year']} г." if b.get("year") else ""
    text = f"🎂 <b>{b['name']}</b>\n"
    text += f"📅 {b['day']:02d}.{b['month']:02d}{year_str}\n\n"

    if left == 0:
        text += "🎉 <b>Сегодня день рождения!</b>\n"
    else:
        text += f"⏳ Осталось: <b>{left}</b> дн.\n"
        text += f"📆 Прошло с прошлого: <b>{passed}</b> дн.\n"

    if b.get("year"):
        total_days = age_in_days(b["day"], b["month"], b["year"], today)
        years = today.year - b["year"]
        if (today.month, today.day) < (b["month"], b["day"]):
            years -= 1
        text += f"🕰 Возраст: <b>{years}</b> лет ({total_days} дней)\n"

    return text


# ================== KEYBOARDS ==================
def main_kb() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text="➕ Добавить день рождения", callback_data="add_bday"))
    builder.row(InlineKeyboardButton(text="📋 Мои дни рождения", callback_data="list_bdays"))
    builder.row(InlineKeyboardButton(text="ℹ️ Помощь", callback_data="help"))
    return builder.as_markup()


def reminders_kb(selected: dict) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    options = [
        ("every_day", "Каждый день"),
        ("30", "За 30 дней"),
        ("14", "За 14 дней"),
        ("10", "За 10 дней"),
        ("7", "За 7 дней"),
        ("3", "За 3 дня"),
        ("1", "За 1 день"),
        ("on_day", "В день рождения"),
    ]
    for key, label in options:
        mark = "✅ " if selected.get(key) else "⬜ "
        builder.row(InlineKeyboardButton(text=f"{mark}{label}", callback_data=f"rem:{key}"))
    builder.row(InlineKeyboardButton(text="💾 Сохранить", callback_data="rem:save"))
    return builder.as_markup()


def bday_actions_kb(bday_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="📊 Подробнее", callback_data=f"info:{bday_id}"),
        InlineKeyboardButton(text="🗑 Удалить", callback_data=f"del:{bday_id}"),
    )
    return builder.as_markup()


# ================== HANDLERS ==================
@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    user = message.from_user
    await get_or_create_user(user.id, user.username, user.full_name)

    text = (
        f"Привет, <b>{user.first_name}</b>! 🎂\n\n"
        "Я бот <b>«До Дня»</b>.\n"
        "Помогаю не забывать о днях рождения и считать дни до них.\n\n"
        "Ты можешь добавлять сколько угодно дней рождения и настраивать, "
        "когда я буду тебе напоминать."
    )
    await message.answer(text, parse_mode=ParseMode.HTML, reply_markup=main_kb())


@router.callback_query(F.data == "help")
async def cb_help(callback: CallbackQuery):
    text = (
        "ℹ️ <b>Как пользоваться</b>\n\n"
        "1. Нажми «Добавить день рождения»\n"
        "2. Укажи имя (например: Я, Мама, Катя)\n"
        "3. Напиши дату в формате ДД.ММ или ДД.ММ.ГГГГ\n"
        "4. Выбери, когда присылать напоминания\n\n"
        "Бот сам будет писать тебе в нужные дни."
    )
    await callback.message.answer(text, parse_mode=ParseMode.HTML)
    await callback.answer()


@router.callback_query(F.data == "list_bdays")
async def cb_list(callback: CallbackQuery):
    bdays = await get_user_birthdays(callback.from_user.id)
    if not bdays:
        await callback.message.answer("У тебя пока нет дней рождения.\nДобавь первый!")
        await callback.answer()
        return

    await callback.message.answer("📋 <b>Твои дни рождения:</b>", parse_mode=ParseMode.HTML)
    for b in bdays:
        text = format_birthday_info(b)
        await callback.message.answer(text, parse_mode=ParseMode.HTML, reply_markup=bday_actions_kb(b["id"]))
    await callback.answer()


@router.callback_query(F.data.startswith("info:"))
async def cb_info(callback: CallbackQuery):
    bday_id = int(callback.data.split(":")[1])
    b = await get_birthday(bday_id)
    if not b or b["user_id"] != callback.from_user.id:
        await callback.answer("Не найдено", show_alert=True)
        return
    text = format_birthday_info(b)
    await callback.message.answer(text, parse_mode=ParseMode.HTML)
    await callback.answer()


@router.callback_query(F.data.startswith("del:"))
async def cb_del(callback: CallbackQuery):
    bday_id = int(callback.data.split(":")[1])
    ok = await delete_birthday(bday_id, callback.from_user.id)
    if ok:
        await callback.message.edit_text("🗑 День рождения удалён.")
    else:
        await callback.answer("Не удалось удалить", show_alert=True)
    await callback.answer()


@router.callback_query(F.data == "add_bday")
async def cb_add(callback: CallbackQuery, state: FSMContext):
    await state.set_state(AddBirthday.waiting_name)
    await callback.message.answer(
        "Как назвать этот день рождения?\n"
        "Например: <i>Я</i>, <i>Мама</i>, <i>Катя</i>, <i>Лучший друг</i>",
        parse_mode=ParseMode.HTML
    )
    await callback.answer()


@router.message(AddBirthday.waiting_name)
async def process_name(message: Message, state: FSMContext):
    name = message.text.strip()[:50]
    if not name:
        await message.answer("Имя не может быть пустым. Попробуй ещё раз.")
        return
    await state.update_data(name=name)
    await state.set_state(AddBirthday.waiting_date)
    await message.answer(
        f"Имя: <b>{name}</b>\n\n"
        "Теперь напиши дату рождения в формате:\n"
        "<code>ДД.ММ</code> или <code>ДД.ММ.ГГГГ</code>\n\n"
        "Примеры: <code>15.03</code> или <code>15.03.1998</code>",
        parse_mode=ParseMode.HTML
    )


@router.message(AddBirthday.waiting_date)
async def process_date(message: Message, state: FSMContext):
    text = message.text.strip()
    year = None
    try:
        parts = text.replace("/", ".").replace("-", ".").split(".")
        if len(parts) == 2:
            day, month = int(parts[0]), int(parts[1])
        elif len(parts) == 3:
            day, month, year = int(parts[0]), int(parts[1]), int(parts[2])
            if year < 1900 or year > date.today().year:
                raise ValueError("Некорректный год")
        else:
            raise ValueError("Неверный формат")

        # Проверка даты
        date(2000, month, day)  # високосный год для 29 февраля
        if year:
            date(year, month, day)
    except Exception:
        await message.answer(
            "Не понял дату 😕\n"
            "Напиши в формате <code>ДД.ММ</code> или <code>ДД.ММ.ГГГГ</code>\n"
            "Пример: <code>25.12</code> или <code>25.12.2001</code>",
            parse_mode=ParseMode.HTML
        )
        return

    await state.update_data(day=day, month=month, year=year)

    # Переходим к выбору напоминаний
    default_reminders = {
        "every_day": False,
        "30": True,
        "14": False,
        "10": True,
        "7": True,
        "3": True,
        "1": True,
        "on_day": True,
    }
    await state.update_data(reminders=default_reminders)
    await state.set_state(AddBirthday.waiting_reminders)

    await message.answer(
        "Выбери, когда присылать напоминания:\n"
        "(нажимай, чтобы включить/выключить)",
        reply_markup=reminders_kb(default_reminders)
    )


@router.callback_query(AddBirthday.waiting_reminders, F.data.startswith("rem:"))
async def process_reminders(callback: CallbackQuery, state: FSMContext):
    action = callback.data.split(":")[1]
    data = await state.get_data()
    reminders = data.get("reminders", {})

    if action == "save":
        # Сохраняем
        bday_id = await add_birthday(
            user_id=callback.from_user.id,
            name=data["name"],
            day=data["day"],
            month=data["month"],
            year=data.get("year"),
            reminders={k: (1 if v else 0) for k, v in reminders.items()}
        )
        await state.clear()

        b = await get_birthday(bday_id)
        text = "✅ <b>День рождения добавлен!</b>\n\n" + format_birthday_info(b)
        await callback.message.edit_text(text, parse_mode=ParseMode.HTML)
        await callback.message.answer("Главное меню:", reply_markup=main_kb())
        await callback.answer()
        return

    # Переключаем
    reminders[action] = not reminders.get(action, False)
    await state.update_data(reminders=reminders)
    await callback.message.edit_reply_markup(reply_markup=reminders_kb(reminders))
    await callback.answer()


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Отменено.", reply_markup=main_kb())


# ================== REMINDER JOB ==================
async def check_and_send_reminders():
    """Проверяет все дни рождения и отправляет нужные напоминания"""
    today = date.today()
    today_str = today.isoformat()
    bdays = await get_all_birthdays()

    for b in bdays:
        left = days_until_birthday(b["day"], b["month"], today)
        user_id = b["user_id"]
        name = b["name"]

        messages_to_send = []

        # Каждый день
        if b.get("remind_every_day") and left > 0:
            if not await was_reminder_sent(b["id"], "every_day", today_str):
                messages_to_send.append(
                    (f"📅 До дня рождения <b>{name}</b> осталось <b>{left}</b> дн.", "every_day")
                )

        # Конкретные дни
        checks = [
            (30, "remind_30", "30"),
            (14, "remind_14", "14"),
            (10, "remind_10", "10"),
            (7, "remind_7", "7"),
            (3, "remind_3", "3"),
            (1, "remind_1", "1"),
        ]
        for days_left, field, rtype in checks:
            if b.get(field) and left == days_left:
                if not await was_reminder_sent(b["id"], rtype, today_str):
                    if days_left == 7:
                        msg = f"🔔 Через неделю день рождения у <b>{name}</b>! Готовься 🎂"
                    elif days_left == 3:
                        msg = f"🔔 Через 3 дня день рождения у <b>{name}</b>!"
                    elif days_left == 1:
                        msg = f"🔔 Завтра день рождения у <b>{name}</b>! 🎉"
                    else:
                        msg = f"🔔 До дня рождения <b>{name}</b> осталось <b>{days_left}</b> дн."
                    messages_to_send.append((msg, rtype))

        # В сам день
        if b.get("remind_on_day") and left == 0:
            if not await was_reminder_sent(b["id"], "on_day", today_str):
                msg = f"🎉🎉🎉 <b>С Днём Рождения, {name}!</b> 🎉🎉🎉\n\nПусть этот день будет особенным!"
                messages_to_send.append((msg, "on_day"))

        # Отправляем
        for msg, rtype in messages_to_send:
            try:
                await bot.send_message(user_id, msg, parse_mode=ParseMode.HTML)
                await mark_reminder_sent(b["id"], rtype, today_str)
                logger.info(f"Sent reminder {rtype} for bday {b['id']} to {user_id}")
            except Exception as e:
                logger.error(f"Failed to send to {user_id}: {e}")


# ================== MAIN ==================
async def main():
    await init_db()

    # Запускаем планировщик (каждый день в 10:00 UTC)
    scheduler.add_job(
        check_and_send_reminders,
        CronTrigger(hour=7, minute=0),  # 10:00 по Москве (UTC+3)
        id="daily_reminders",
        replace_existing=True,
    )
    scheduler.start()
    logger.info("Scheduler started")

    # На всякий случай проверяем при старте
    await check_and_send_reminders()

    logger.info("Bot starting...")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
