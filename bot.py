import os
import logging
import sqlite3
import pytz

from datetime import datetime, date, timedelta, time as dtime
from logging.handlers import RotatingFileHandler
from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MessageEntity
)
from telegram.error import TimedOut, NetworkError, TelegramError, BadRequest
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    JobQueue,
    Defaults,
    MessageHandler,
    CallbackQueryHandler,
    filters,
)
from dotenv import load_dotenv

# Загружаем переменные окружения из .env
load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
DB_PATH = os.getenv("DB_PATH") or "reminders.db"
ADMIN_IDS_RAW = os.getenv("ADMIN_IDS", "").strip()
ADMIN_IDS = {s.strip() for s in ADMIN_IDS_RAW.split(",") if s.strip()}

# --- ЛОГИРОВАНИЕ ---

LOG_FILE = os.getenv("LOG_FILE", "bot.log")
LOG_MAX_BYTES = int(os.getenv("LOG_MAX_BYTES", 5 * 1024 * 1024))  # 5 МБ по умолчанию
LOG_BACKUP_COUNT = int(os.getenv("LOG_BACKUP_COUNT", 5))  # до 5 файлов: bot.log.1 и т.д.

formatter = logging.Formatter(
    "%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)

# Ротация файла логов
file_handler = RotatingFileHandler(
    LOG_FILE,
    maxBytes=LOG_MAX_BYTES,
    backupCount=LOG_BACKUP_COUNT,
    encoding="utf-8",
)
file_handler.setFormatter(formatter)
file_handler.setLevel(logging.INFO)

# Корневой логгер: WARNING+ (для сторонних библиотек)
root_logger = logging.getLogger()
root_logger.setLevel(logging.WARNING)
root_logger.addHandler(file_handler)

# Наш логгер бота
logger = logging.getLogger("homework_bot")
logger.setLevel(logging.INFO)
logger.propagate = False  # чтобы не дублировать записи через root
logger.addHandler(file_handler)


def short_text(text: str, max_len: int = 120) -> str:
    """Урезаем текст для логов, убираем переносы строк."""
    if not text:
        return ""
    one_line = " ".join(text.split())
    return one_line if len(one_line) <= max_len else one_line[: max_len - 3] + "..."


TEST_INTERVAL_MINUTES = 3

WEEKDAYS_MAP = {
    "sun": 0,
    "mon": 1,
    "tue": 2,
    "wed": 3,
    "thu": 4,
    "fri": 5,
    "sat": 6,
}

# --- Состояния для "ручного" FSM в админке ---
STATE_ADD_TIME = "add_time"
STATE_ADD_MESSAGE = "add_message"
STATE_ADD_END_DATE = "add_end_date"


# ====================== БАЗА ДАННЫХ ======================

def init_db():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute(
        """
        CREATE TABLE IF NOT EXISTS tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER NOT NULL,
            time TEXT NOT NULL,
            period TEXT NOT NULL,
            end_date TEXT NOT NULL,
            message TEXT NOT NULL,
            active INTEGER NOT NULL DEFAULT 1
        )
        """
    )
    c.execute(
        """
        CREATE TABLE IF NOT EXISTS chats (
            chat_id INTEGER PRIMARY KEY,
            title TEXT,
            type TEXT,
            username TEXT
        )
        """
    )
    conn.commit()
    conn.close()


def get_db_connection():
    return sqlite3.connect(DB_PATH)


def save_chat_info(chat) -> None:
    """Сохраняем/обновляем информацию о чате в БД."""
    if chat is None:
        return

    chat_id = chat.id
    chat_type = getattr(chat, "type", None)

    if chat_type == "private":
        first_name = getattr(chat, "first_name", "") or ""
        last_name = getattr(chat, "last_name", "") or ""
        title = (first_name + " " + last_name).strip() or getattr(chat, "username", "") or "Private"
    else:
        title = getattr(chat, "title", None) or getattr(chat, "username", "") or str(chat_id)

    username = getattr(chat, "username", None)

    conn = get_db_connection()
    c = conn.cursor()
    c.execute(
        """
        INSERT OR REPLACE INTO chats (chat_id, title, type, username)
        VALUES (?, ?, ?, ?)
        """,
        (chat_id, title, chat_type, username),
    )
    conn.commit()
    conn.close()


# ====================== УТИЛИТЫ ======================

def is_admin_chat(update: Update) -> bool:
    chat = update.effective_chat
    return chat is not None and chat.type == "private"


def check_admin(update: Update) -> bool:
    """
    Если ADMIN_IDS не заданы — админкой может пользоваться любой (для простоты).
    Если заданы — только пользователи с id из ADMIN_IDS.
    """
    if not ADMIN_IDS:
        # Нет ограничений — любой может быть "админом"
        return True

    user = update.effective_user
    if not user:
        return False

    return str(user.id) in ADMIN_IDS


def period_to_human(period: str) -> str:
    mapping = {
        "daily": "Каждый день",
        "test3m": "Каждые 3 минуты (тест)",
        "mon": "Пн",
        "tue": "Вт",
        "wed": "Ср",
        "thu": "Чт",
        "fri": "Пт",
        "sat": "Сб",
        "sun": "Вс",
    }
    return mapping.get(period, period)


def get_chat_title(chat_id: int) -> str:
    conn = get_db_connection()
    c = conn.cursor()
    c.execute("SELECT title, type, username FROM chats WHERE chat_id = ?", (chat_id,))
    row = c.fetchone()
    conn.close()
    if not row:
        return str(chat_id)
    title, chat_type, username = row
    if title:
        return title
    if username:
        return f"@{username}"
    return str(chat_id)


# ====================== РАСПИСАНИЕ ======================

def schedule_task_from_row(application: Application, row: tuple) -> None:
    task_id, chat_id, time_str, period, end_date_str, message, active = row
    if not active:
        return

    try:
        hh, mm = map(int, time_str.split(":"))
        send_time = dtime(hour=hh, minute=mm)
    except Exception as e:
        logger.error("Invalid time in DB for task %s: %s", task_id, e)
        return

    job_queue: JobQueue = application.job_queue
    if job_queue is None:
        logger.error("JobQueue is None — cannot schedule task %s", task_id)
        return

    # Тестовый режим: каждые 3 минуты
    if period == "test3m":
        job_queue.run_repeating(
            callback=send_scheduled_message,
            interval=timedelta(minutes=TEST_INTERVAL_MINUTES),
            first=0,
            chat_id=chat_id,
            data={"message": message, "task_id": task_id},
            name=f"task_{task_id}",
        )
        return

    # Обычные режимы (daily и дни недели)
    if period == "daily":
        job_queue.run_daily(
            callback=send_scheduled_message,
            time=send_time,
            chat_id=chat_id,
            data={"message": message, "task_id": task_id},
            name=f"task_{task_id}",
        )
    else:
        weekday = WEEKDAYS_MAP.get(period.lower())
        if weekday is None:
            logger.error("Invalid period in DB for task %s: %s", task_id, period)
            return
        job_queue.run_daily(
            callback=send_scheduled_message,
            time=send_time,
            days=(weekday,),
            chat_id=chat_id,
            data={"message": message, "task_id": task_id},
            name=f"task_{task_id}",
        )

    logger.info("Scheduled task %s for chat %s", task_id, chat_id)


async def send_scheduled_message(context: ContextTypes.DEFAULT_TYPE) -> None:
    job = context.job
    data = job.data or {}
    message = data.get("message")
    task_id = data.get("task_id")
    chat_id = job.chat_id

    if not message or not task_id:
        return

    conn = get_db_connection()
    c = conn.cursor()
    c.execute("SELECT end_date, active FROM tasks WHERE id = ?", (task_id,))
    row = c.fetchone()
    conn.close()

    if not row:
        job.schedule_removal()
        return

    end_date_str, active = row
    if not active:
        job.schedule_removal()
        return

    try:
        end_date_dt = datetime.strptime(end_date_str, "%Y-%m-%d").date()
    except Exception as e:
        logger.error("Invalid end_date for task %s: %s", task_id, e)
        end_date_dt = date.today()

    today = date.today()
    if today > end_date_dt:
        conn = get_db_connection()
        c = conn.cursor()
        c.execute("UPDATE tasks SET active = 0 WHERE id = ?", (task_id,))
        conn.commit()
        conn.close()
        job.schedule_removal()
        return

    # Пытаемся отправить основное сообщение по расписанию
    try:
        await context.bot.send_message(chat_id=chat_id, text=message)

        chat_name = get_chat_title(chat_id)
        logger.info(
            "Message sent | task_id=%s | chat_id=%s | chat=%s | text=%s",
            task_id,
            chat_id,
            chat_name,
            short_text(message),
        )
    except (TimedOut, NetworkError) as e:
        logger.warning(
            "TimedOut/NetworkError for task %s to chat %s: %s. Will schedule retries "
            "every 1 minute until success.",
            task_id,
            chat_id,
            e,
        )

        # Планируем ретраи, если ещё не запланированы
        retry_name = f"retry_{task_id}"
        jq = context.application.job_queue
        existing = jq.get_jobs_by_name(retry_name)
        if not existing:
            jq.run_repeating(
                callback=retry_send_message,
                interval=timedelta(minutes=1),
                first=timedelta(minutes=1),
                chat_id=chat_id,
                data={"message": message, "task_id": task_id},
                name=retry_name,
            )
            logger.info(
                "Scheduled retry job %s for task %s (chat %s) every 1 minute.",
                retry_name,
                task_id,
                chat_id,
            )

    except TelegramError as e:
        # Фатальная ошибка от Telegram — отключаем задачу, чтобы не долбиться бесконечно
        logger.error(
            "Fatal TelegramError for task %s to chat %s: %s. Disabling task.",
            task_id,
            chat_id,
            e,
        )
        conn = get_db_connection()
        c = conn.cursor()
        c.execute("UPDATE tasks SET active = 0 WHERE id = ?", (task_id,))
        conn.commit()
        conn.close()
        job.schedule_removal()
    except Exception as e:
        # Любая другая неожиданная ошибка
        logger.exception(
            "Unexpected error when sending task %s to chat %s: %s",
            task_id,
            chat_id,
            e,
        )


async def retry_send_message(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Повторные попытки отправки сообщения каждые N минут, пока не получится или задача не истечёт."""
    job = context.job
    data = job.data or {}
    message = data.get("message")
    task_id = data.get("task_id")
    chat_id = job.chat_id

    if not message or not task_id:
        job.schedule_removal()
        return

    # Проверяем, что задача ещё актуальна
    conn = get_db_connection()
    c = conn.cursor()
    c.execute("SELECT end_date, active FROM tasks WHERE id = ?", (task_id,))
    row = c.fetchone()
    conn.close()

    if not row:
        job.schedule_removal()
        return

    end_date_str, active = row
    if not active:
        job.schedule_removal()
        return

    try:
        end_date_dt = datetime.strptime(end_date_str, "%Y-%m-%d").date()
    except Exception as e:
        logger.error("Invalid end_date for task %s in retry: %s", task_id, e)
        end_date_dt = date.today()

    if date.today() > end_date_dt:
        # Гасим задачу в БД и останавливаем ретрай
        conn = get_db_connection()
        c = conn.cursor()
        c.execute("UPDATE tasks SET active = 0 WHERE id = ?", (task_id,))
        conn.commit()
        conn.close()
        job.schedule_removal()
        return

    # Пытаемся отправить ещё раз
    try:
        await context.bot.send_message(chat_id=chat_id, text=message)

        chat_name = get_chat_title(chat_id)
        logger.info(
            "Retry message sent | task_id=%s | chat_id=%s | chat=%s | text=%s",
            task_id,
            chat_id,
            chat_name,
            short_text(message),
        )

        # Успешно отправили — больше не ретраим
        job.schedule_removal()
    except (TimedOut, NetworkError) as e:
        # Всё ещё проблемы с сетью — просто ждём следующую минуту
        logger.warning(
            "Retry failed (network) for task %s to chat %s: %s. Will retry again.",
            task_id,
            chat_id,
            e,
        )
    except TelegramError as e:
        # Фатальная телеграм-ошибка (бот заблокирован, чат недоступен и т.п.) — выключаем задачу
        logger.error(
            "Fatal TelegramError on retry for task %s to chat %s: %s. Disabling task.",
            task_id,
            chat_id,
            e,
        )
        conn = get_db_connection()
        c = conn.cursor()
        c.execute("UPDATE tasks SET active = 0 WHERE id = ?", (task_id,))
        conn.commit()
        conn.close()
        job.schedule_removal()
        # Отключим и основной job, если ещё есть
        main_jobs = context.application.job_queue.get_jobs_by_name(f"task_{task_id}")
        for j in main_jobs:
            j.schedule_removal()


def remove_task_from_jobs(application: Application, task_id: int):
    jobs = application.job_queue.get_jobs_by_name(f"task_{task_id}")
    for j in jobs:
        j.schedule_removal()


# ====================== АДМИН-МЕНЮ (КНОПКИ) ======================

def admin_main_keyboard() -> InlineKeyboardMarkup:
    keyboard = [
        [InlineKeyboardButton("➕ Добавить задачу", callback_data="admin:add")],
        [InlineKeyboardButton("📋 Список задач", callback_data="admin:list")],
        [InlineKeyboardButton("🗑 Удалить задачу", callback_data="admin:delete")],
    ]
    return InlineKeyboardMarkup(keyboard)


async def send_admin_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Показать главное меню админки в личке."""
    if isinstance(update, Update) and update.callback_query:
        query = update.callback_query
        await query.answer()
        await query.edit_message_text(
            "Админ-меню:", reply_markup=admin_main_keyboard()
        )
    else:
        await update.message.reply_text(
            "Админ-меню:", reply_markup=admin_main_keyboard()
        )


async def safe_edit_message_text(query, text: str, **kwargs):
    """
    Безопасно редактируем сообщение.
    Игнорируем ошибку 'Message is not modified', остальные пробрасываем.
    """
    try:
        await query.edit_message_text(text, **kwargs)
    except BadRequest as e:
        if "Message is not modified" in str(e):
            # Просто игнорируем — ничего менять не нужно
            return
        raise


# ====================== /start ======================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    save_chat_info(update.effective_chat)

    if is_admin_chat(update) and check_admin(update):
        text = (
            "Привет! Это админка бота-напоминалки по ДЗ.\n\n"
            "Используй кнопки ниже:\n"
            "➕ Добавить задачу\n"
            "📋 Список задач\n"
            "🗑 Удалить задачу\n"
        )
        await update.message.reply_text(text, reply_markup=admin_main_keyboard())
    else:
        text = (
            "🔴 Привет! Я бот-напоминалка\n\n"
            "Я буду напоминать когда нужно сдать ДЗ и прийти на урок⏱"
        )
        placeholder = "🔴"  # тот самый emoji в тексте
        idx = text.index(placeholder)

        # Определяем позицию эмодзи (последний символ)
        prefix = text[:idx]
        offset = len(prefix.encode("utf-16-le")) // 2
        length = len(placeholder.encode("utf-16-le")) // 2

        # Используем твой кастомный emoji_id
        custom_emoji_id = "5226856585120207143"

        entity = MessageEntity(
            type="custom_emoji",
            offset=offset,
            length=length,
            custom_emoji_id=custom_emoji_id,
        )

        # Отправляем с entity
        await update.message.reply_text(text=text, entities=[entity])


# ====================== АДМИН: ДОБАВЛЕНИЕ ЗАДАЧИ ЧЕРЕЗ КНОПКИ ======================

async def admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Обработчик всех callback'ов admin:..."""
    query = update.callback_query
    await query.answer()
    data = query.data or ""

    if not is_admin_chat(update) or not check_admin(update):
        await query.edit_message_text("Админка доступна только авторизованному админу в личке.")
        return

    if data == "admin:add":
        # Шаг 1: выбор чата
        conn = get_db_connection()
        c = conn.cursor()
        c.execute(
            "SELECT chat_id, title, type FROM chats "
            "WHERE type IN ('group', 'supergroup', 'channel') "
            "ORDER BY title, chat_id"
        )
        rows = c.fetchall()
        conn.close()

        if not rows:
            await query.edit_message_text(
                "Бот пока не знает ни одной группы/канала.\n"
                "Добавь его в чат и отправь там /start или любую команду."
            )
            return

        keyboard = []
        for chat_id, title, chat_type in rows:
            title_display = title or str(chat_id)
            keyboard.append(
                [InlineKeyboardButton(title_display, callback_data=f"admin:add_chat:{chat_id}")]
            )

        keyboard.append(
            [InlineKeyboardButton("⬅️ Назад", callback_data="admin:menu")]
        )

        await safe_edit_message_text(
            query,
            "Выбери чат, для которого создать задачу:",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )

    elif data.startswith("admin:add_chat:"):
        # Шаг 2: выбрали чат -> спрашиваем время
        try:
            chat_id = int(data.split(":")[2])
        except ValueError:
            await query.edit_message_text("Ошибка: не удалось распознать chat_id.")
            return

        context.user_data["new_task"] = {"chat_id": chat_id}
        context.user_data["state"] = STATE_ADD_TIME

        chat_title = get_chat_title(chat_id)
        await query.edit_message_text(
            f"Чат: {chat_title}\n\n"
            "Во сколько отправлять сообщение? (формат HH:MM, по Москве)"
        )

    elif data.startswith("admin:add_period:"):
        # Шаг 4: выбрали период -> запрос текста сообщения
        period = data.split(":")[2]
        new_task = context.user_data.get("new_task", {})
        if not new_task:
            await query.edit_message_text("Сессия добавления задачи потеряна. Попробуй ещё раз.")
            return

        new_task["period"] = period
        context.user_data["new_task"] = new_task
        context.user_data["state"] = STATE_ADD_MESSAGE

        await query.edit_message_text(
            "Введите текст сообщения, которое будет отправляться:"
        )


    elif data == "admin:list":

        # Показать список всех задач, отсортированных по названию чата (без учёта регистра)
        conn = get_db_connection()
        c = conn.cursor()
        c.execute(
            """
            SELECT t.id, t.chat_id, t.time, t.period, t.end_date, t.message, t.active,
                   c.title
            FROM tasks t
            LEFT JOIN chats c ON t.chat_id = c.chat_id
            ORDER BY LOWER(COALESCE(c.title, '')), t.chat_id, t.id
            """
        )
        rows = c.fetchall()
        conn.close()

        if not rows:
            await safe_edit_message_text(
                query,
                "Задач пока нет.",
                reply_markup=admin_main_keyboard(),
            )
            return

        # Группируем задачи по чатам
        lines = []
        current_chat_id = None
        current_chat_name = None

        for task_id, chat_id, time_str, period, end_date_str, message, active, title in rows:
            chat_name = title or str(chat_id)
            status = "🟢" if active else "⚪️"
            period_h = period_to_human(period)
            short_msg = message if len(message) <= 60 else message[:57] + "..."

            # Новый чат — добавляем заголовок
            if chat_id != current_chat_id:
                current_chat_id = chat_id
                current_chat_name = chat_name
                lines.append(f"💬 Чат: {current_chat_name}\n")

            # Строка с задачей
            lines.append(

                f"  {status} ID {task_id}\n"
                f"    Время: {time_str}\n"
                f"    Дни: {period_h}\n"
                f"    До: {end_date_str}\n"
                f"    Сообщение: {short_msg}\n"
            )

        # Склеиваем и, если нужно, режем на части до лимита TG
        header = "📋 Все задачи по чатам:\n\n"
        text_full = header + "\n".join(lines)
        if len(text_full) <= 4000:
            await safe_edit_message_text(
                query,
                text_full,
                reply_markup=admin_main_keyboard(),
            )

        else:
            # Грубый сплит по чатьям / строкам
            chunks = []
            current = header
            for line in lines:
                if len(current) + len(line) + 1 > 3800:
                    chunks.append(current)
                    current = ""
                current += line + "\n"

            if current:
                chunks.append(current)

            # Первую часть редактируем в это же сообщение
            await safe_edit_message_text(
                query,
                chunks[0],
                reply_markup=admin_main_keyboard(),
            )

            # Остальные — отдельными сообщениями
            for i, chunk in enumerate(chunks[1:], start=2):
                await query.message.reply_text(
                    f"📋 Все задачи (часть {i}):\n\n{chunk}"
                )

    elif data == "admin:delete":
        # Показать список задач в виде кнопок для удаления
        conn = get_db_connection()
        c = conn.cursor()
        c.execute(
            """
            SELECT t.id, t.chat_id, t.message, c.title
            FROM tasks t
            LEFT JOIN chats c ON t.chat_id = c.chat_id
            ORDER BY t.chat_id, t.id
            """
        )
        rows = c.fetchall()
        conn.close()

        if not rows:
            await safe_edit_message_text(
                query,
                "Удалять нечего — задач нет.",
                reply_markup=admin_main_keyboard()
            )
            return

        keyboard = []
        for task_id, chat_id, message, title in rows:
            chat_name = title or str(chat_id)
            short_msg = message if len(message) <= 20 else message[:17] + "..."
            btn_text = f"{chat_name}: {short_msg}"
            keyboard.append(
                [InlineKeyboardButton(btn_text, callback_data=f"admin:del_select:{task_id}")]
            )

        keyboard.append([InlineKeyboardButton("⬅️ Назад", callback_data="admin:menu")])

        await safe_edit_message_text(
            query,
            "Выбери задачу, которую хочешь удалить:",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )

    elif data.startswith("admin:del_select:"):
        # Подтверждение удаления
        try:
            task_id = int(data.split(":")[2])
        except ValueError:
            await query.edit_message_text("Ошибка: некорректный ID задачи.")
            return

        conn = get_db_connection()
        c = conn.cursor()
        c.execute(
            """
            SELECT t.id, t.chat_id, t.time, t.period, t.end_date, t.message, c.title
            FROM tasks t
            LEFT JOIN chats c ON t.chat_id = c.chat_id
            WHERE t.id = ?
            """,
            (task_id,),
        )
        row = c.fetchone()
        conn.close()

        if not row:
            await query.edit_message_text("Эта задача уже удалена.")
            return

        _tid, chat_id, time_str, period, end_date_str, message, title = row
        chat_name = title or str(chat_id)
        period_h = period_to_human(period)

        text = (
            f"Ты уверен, что хочешь удалить эту задачу?\n\n"
            f"Чат: {chat_name}\n"
            f"Сообщение: {message}\n"
            f"Время: {time_str}\n"
            f"Дни: {period_h}\n"
            f"До: {end_date_str}\n"
            f"ID задачи: {task_id}"
        )

        keyboard = [
            [
                InlineKeyboardButton("✅ Да, удалить", callback_data=f"admin:del_confirm:{task_id}"),
                InlineKeyboardButton("❌ Нет", callback_data="admin:del_cancel"),
            ]
        ]

        await safe_edit_message_text(
            query,
            text,
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
    elif data.startswith("admin:del_confirm:"):
        try:
            task_id = int(data.split(":")[2])
        except ValueError:
            await query.edit_message_text("Ошибка: некорректный ID задачи.")
            return

        conn = get_db_connection()
        c = conn.cursor()
        c.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        deleted = c.rowcount
        conn.commit()
        conn.close()

        remove_task_from_jobs(context.application, task_id)

        if deleted:
            await safe_edit_message_text(
                query,
                f"🗑 Задача {task_id} удалена.",
                reply_markup=admin_main_keyboard(),
            )
        else:
            await safe_edit_message_text(
                query,
                f"Задача не найдена или уже удалена.",
                reply_markup=admin_main_keyboard(),
            )

    elif data == "admin:del_cancel":
        await safe_edit_message_text(
            query,
            f"Удаление отменено.",
            reply_markup=admin_main_keyboard(),
        )

    elif data == "admin:menu":
        await send_admin_menu(update, context)

    else:
        await safe_edit_message_text(
            query,
            f"Неизвестное действие.",
            reply_markup=admin_main_keyboard(),
        )


# ====================== АДМИН: ТЕКСТОВЫЕ ШАГИ (TIME / MESSAGE / END_DATE) ======================

async def admin_text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Обработка текстовых сообщений в админке (шаги диалога добавления задачи)."""
    if not is_admin_chat(update) or not check_admin(update):
        return  # игнорируем обычные лички/не-админов

    save_chat_info(update.effective_chat)

    state = context.user_data.get("state")
    if not state:
        # Не в режиме диалога — можно, например, показать меню
        return

    new_task = context.user_data.get("new_task", {})
    if not new_task:
        context.user_data["state"] = None
        return

    text = (update.message.text or "").strip()

    if state == STATE_ADD_TIME:
        # Ожидаем время HH:MM
        try:
            hh, mm = map(int, text.split(":"))
            _ = dtime(hour=hh, minute=mm)
        except Exception:
            await update.message.reply_text(
                "Время должно быть в формате HH:MM, например 20:30.\n"
                "Попробуй ещё раз:"
            )
            return

        new_task["time_str"] = text
        context.user_data["new_task"] = new_task
        context.user_data["state"] = None  # дальше будет выбор через кнопки

        # Показать выбор периода (дней)
        keyboard = [
            [InlineKeyboardButton("Каждый день", callback_data="admin:add_period:daily")],
            [
                InlineKeyboardButton("Пн", callback_data="admin:add_period:mon"),
                InlineKeyboardButton("Вт", callback_data="admin:add_period:tue"),
                InlineKeyboardButton("Ср", callback_data="admin:add_period:wed"),
            ],
            [
                InlineKeyboardButton("Чт", callback_data="admin:add_period:thu"),
                InlineKeyboardButton("Пт", callback_data="admin:add_period:fri"),
            ],
            [
                InlineKeyboardButton("Сб", callback_data="admin:add_period:sat"),
                InlineKeyboardButton("Вс", callback_data="admin:add_period:sun"),
            ],
            [InlineKeyboardButton("Тест каждые 3 минуты", callback_data="admin:add_period:test3m")],
        ]

        await update.message.reply_text(
            "В какие дни отправлять сообщение?",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )

    elif state == STATE_ADD_MESSAGE:
        if not text:
            await update.message.reply_text("Текст сообщения не может быть пустым. Введи ещё раз:")
            return

        new_task["message"] = text
        context.user_data["new_task"] = new_task
        context.user_data["state"] = STATE_ADD_END_DATE

        await update.message.reply_text(
            "Введите дату окончания рассылки в формате YYYY-MM-DD (например 2025-12-31):"
        )

    elif state == STATE_ADD_END_DATE:
        try:
            end_date_dt = datetime.strptime(text, "%Y-%m-%d").date()
        except Exception:
            await update.message.reply_text(
                "Дата должна быть в формате YYYY-MM-DD, например 2025-12-31.\n"
                "Попробуй ещё раз:"
            )
            return

        if end_date_dt < date.today():
            await update.message.reply_text(
                "Дата окончания уже в прошлом. Введи другую дату:"
            )
            return

        new_task["end_date_str"] = text

        # Теперь у нас есть всё: chat_id, time_str, period, message, end_date_str
        chat_id = new_task["chat_id"]
        time_str = new_task["time_str"]
        period = new_task["period"]
        end_date_str = new_task["end_date_str"]
        message = new_task["message"]

        # Записываем в БД
        conn = get_db_connection()
        c = conn.cursor()
        c.execute(
            "INSERT INTO tasks (chat_id, time, period, end_date, message, active) "
            "VALUES (?, ?, ?, ?, ?, 1)",
            (chat_id, time_str, period, end_date_str, message),
        )
        task_id = c.lastrowid
        conn.commit()
        conn.close()

        # Планируем задачу
        schedule_task_from_row(
            context.application,
            (task_id, chat_id, time_str, period, end_date_str, message, 1),
        )

        chat_title = get_chat_title(chat_id)
        period_h = period_to_human(period)

        logger.info(
            "New task created | id=%s | chat_id=%s | chat=%s | time=%s | period=%s | end_date=%s | text=%s",
            task_id,
            chat_id,
            chat_title,
            time_str,
            period_h,
            end_date_str,
            short_text(message),
        )

        await update.message.reply_text(
            "✅ Задача создана.\n\n"
            f"Чат: {chat_title}\n"
            f"ID задачи: {task_id}\n"
            f"Время: {time_str}\n"
            f"Дни: {period_h}\n"
            f"До: {end_date_str}\n"
            f"Текст: {message}",
            reply_markup=admin_main_keyboard(),
        )

        # Чистим состояние
        context.user_data["new_task"] = {}
        context.user_data["state"] = None


# ====================== СТАРЫЕ ТЕКСТОВЫЕ КОМАНДЫ ДЛЯ ЧАТОВ ======================

async def add_task_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Старый формат /add_task для чата (без админки)."""
    # Разрешаем только в ЛИЧКЕ с админом
    if not is_admin_chat(update) or not check_admin(update):
        await update.message.reply_text("Эта команда доступна только админу в личном чате с ботом.")
        return

    save_chat_info(update.effective_chat)

    if len(context.args) < 4:
        await update.message.reply_text(
            "Неверный формат.\n"
            "Использование:\n"
            "/add_task HH:MM PERIOD YYYY-MM-DD текст\n"
            "PERIOD: daily, test3m или mon,tue,wed,thu,fri,sat,sun"
        )
        return

    time_str = context.args[0]
    period = context.args[1].lower()
    end_date_str = context.args[2]
    message = " ".join(context.args[3:])
    chat_id = update.effective_chat.id

    try:
        hh, mm = map(int, time_str.split(":"))
        _ = dtime(hour=hh, minute=mm)
    except Exception:
        await update.message.reply_text("Время должно быть в формате HH:MM, напр. 20:30.")
        return

    if period not in ["daily", "test3m"] and period not in WEEKDAYS_MAP:
        await update.message.reply_text(
            "PERIOD должен быть 'daily', 'test3m' (каждые 3 минуты) "
            "или одним из: mon,tue,wed,thu,fri,sat,sun"
        )
        return

    try:
        end_date_dt = datetime.strptime(end_date_str, "%Y-%m-%d").date()
    except Exception:
        await update.message.reply_text("Дата окончания должна быть YYYY-MM-DD.")
        return

    if end_date_dt < date.today():
        await update.message.reply_text("Дата окончания уже в прошлом.")
        return

    conn = get_db_connection()
    c = conn.cursor()
    c.execute(
        "INSERT INTO tasks (chat_id, time, period, end_date, message, active) "
        "VALUES (?, ?, ?, ?, ?, 1)",
        (chat_id, time_str, period, end_date_str, message),
    )
    task_id = c.lastrowid
    conn.commit()
    conn.close()

    schedule_task_from_row(
        context.application,
        (task_id, chat_id, time_str, period, end_date_str, message, 1),
    )

    chat_title = get_chat_title(chat_id)
    period_h = period_to_human(period)

    logger.info(
        "New task created via /add_task | id=%s | chat_id=%s | chat=%s | time=%s | period=%s | end_date=%s | text=%s",
        task_id,
        chat_id,
        chat_title,
        time_str,
        period_h,
        end_date_str,
        short_text(message),
    )

    await update.message.reply_text(
        f"✅ Задача добавлена.\n"
        f"ID: {task_id}\n"
        f"Время: {time_str}\n"
        f"Период: {period_to_human(period)}\n"
        f"До: {end_date_str}\n"
        f"Текст: {message}"
    )


async def list_tasks_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    # Только личка + админ
    if not is_admin_chat(update) or not check_admin(update):
        await update.message.reply_text("Эта команда доступна только админу в личном чате с ботом.")
        return

    save_chat_info(update.effective_chat)

    chat_id = update.effective_chat.id
    conn = get_db_connection()
    c = conn.cursor()
    c.execute(
        "SELECT id, time, period, end_date, message, active "
        "FROM tasks WHERE chat_id = ? ORDER BY id",
        (chat_id,),
    )
    rows = c.fetchall()
    conn.close()

    if not rows:
        await update.message.reply_text("Для этого чата задач нет.")
        return

    text = "📋 Задачи этого чата:\n\n"
    for task_id, time_str, period, end_date_str, message, active in rows:
        status = "🟢" if active else "⚪️"
        text += (
            f"{status} ID {task_id}: {time_str}, {period_to_human(period)}, до {end_date_str}\n"
            f"{message}\n\n"
        )

    await update.message.reply_text(text)


async def delete_task_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    # Только личка + админ
    if not is_admin_chat(update) or not check_admin(update):
        await update.message.reply_text("Эта команда доступна только админу в личном чате с ботом.")
        return

    save_chat_info(update.effective_chat)

    if not context.args:
        await update.message.reply_text("Укажи ID задачи: /delete_task 3")
        return

    try:
        task_id = int(context.args[0])
    except ValueError:
        await update.message.reply_text("ID должен быть числом.")
        return

    chat_id = update.effective_chat.id
    conn = get_db_connection()
    c = conn.cursor()
    c.execute("DELETE FROM tasks WHERE id = ? AND chat_id = ?", (task_id, chat_id))
    deleted = c.rowcount
    conn.commit()
    conn.close()

    remove_task_from_jobs(context.application, task_id)

    if deleted:
        await update.message.reply_text(f"🗑 Задача {task_id} удалена.")
    else:
        await update.message.reply_text("Задача не найдена.")


# async def log_entities(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
#     """Команда для вывода информации о кастомных эмодзи."""
#     msg = update.message
#     if not msg or not msg.reply_to_message:
#         await msg.reply_text("Сделай /log_entities ответом на сообщение с кастомными эмодзи.")
#         return
#
#     target = msg.reply_to_message
#     entities = target.entities or target.caption_entities or []
#
#     if not entities:
#         await msg.reply_text("В этом сообщении нет кастомных эмодзи.")
#         return
#
#     result = []
#     for e in entities:
#         if e.type == "custom_emoji":
#             part = target.text[e.offset:e.offset + e.length]
#             result.append(f"Эмодзи: '{part}' → custom_emoji_id: {e.custom_emoji_id}")
#
#     if not result:
#         await msg.reply_text("Кастомных эмодзи не найдено.")
#         return
#
#     await msg.reply_text("\n".join(result))


# ====================== MAIN ======================

def main() -> None:
    init_db()

    if not BOT_TOKEN:
        raise RuntimeError("В .env не найден BOT_TOKEN")

    tz = pytz.timezone("Europe/Moscow")
    defaults = Defaults(tzinfo=tz)

    application = (
        Application.builder()
        .token(BOT_TOKEN)
        .defaults(defaults)
        .build()
    )

    logger.info("Бот запущен.")

    # Команды
    # /start — доступен везде (и в чатах, и в личке)
    application.add_handler(CommandHandler("start", start))

    # /help — только в личке (админ увидит админку, обычный юзер просто текст)
    application.add_handler(CommandHandler("help", start, filters=filters.ChatType.PRIVATE))

    # Текстовые команды: только в ЛИЧКЕ, чаты их вообще не увидят
    application.add_handler(CommandHandler("add_task", add_task_command, filters=filters.ChatType.PRIVATE))
    application.add_handler(CommandHandler("list_tasks", list_tasks_command, filters=filters.ChatType.PRIVATE))
    application.add_handler(CommandHandler("delete_task", delete_task_command, filters=filters.ChatType.PRIVATE))
    # application.add_handler(CommandHandler("log_entities", log_entities, filters=filters.ChatType.PRIVATE))

    # Callback'и админки
    application.add_handler(CallbackQueryHandler(admin_callback, pattern=r"^admin:"))

    # Текстовые шаги в админке (личка)
    application.add_handler(
        MessageHandler(
            filters.TEXT & filters.ChatType.PRIVATE,
            admin_text_handler,
        )
    )

    # Восстанавливаем задачи из БД
    conn = get_db_connection()
    c = conn.cursor()
    c.execute(
        "SELECT id, chat_id, time, period, end_date, message, active "
        "FROM tasks WHERE active = 1"
    )
    rows = c.fetchall()
    conn.close()

    for row in rows:
        schedule_task_from_row(application, row)

    application.run_polling()


if __name__ == "__main__":
    main()
