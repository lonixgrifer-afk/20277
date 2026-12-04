import asyncio
from html import escape
import os
import logging
import re
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from aiogram.types import BotCommand, CallbackQuery
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery
from aiogram.utils.keyboard import InlineKeyboardBuilder

# =================================================================
# [ КОНФИГУРАЦИЯ ]
# =================================================================
# Создайте TELEGRAM_BOT_TOKEN в переменных окружения.
TOKEN = "9158432858:AAGIwyEyLGQXaO82TislyugDKPeuoWyWHCc"
ADMIN_ID = 8865049832
CHANNEL_ID = "@cartierrepa"
CHANNEL_URL = "https://t.me/cartierrepa"
PRICE_PER_NUMBER = 6
PRIORITY_PRICE_PER_NUMBER = 5
HOLD_MINUTES = 25
QUEUE_TTL_HOURS = 8
PRODUCERS_PAGE_SIZE = 10
REPORTS_PAGE_SIZE = 12
DB_NAME = "titan_v40_final.db"
BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / DB_NAME
MENU_PHOTO = "https://imgur.gg/f/13QL8TA"
KZ_TZ = ZoneInfo("Asia/Almaty")
NIGHTLY_CLEANUP_HOUR = 0
NIGHTLY_CLEANUP_MINUTE = 0
REPORT_TIME_SHIFT_HOURS = 5

logging.basicConfig(level=logging.INFO)
bot = Bot(token=TOKEN)
dp = Dispatcher(storage=MemoryStorage())


# =================================================================
# [ БАЗА ДАННЫХ ]
# =================================================================
class Database:
    def __init__(self, db_file):
        self.conn = sqlite3.connect(db_file, check_same_thread=False)
        self.create_tables()
        self.ensure_columns()

    def create_tables(self):
        with self.conn:
            self.conn.execute(
                "CREATE TABLE IF NOT EXISTS users (user_id INTEGER PRIMARY KEY, username TEXT, banned INTEGER DEFAULT 0)"
            )
            self.conn.execute(
                "CREATE TABLE IF NOT EXISTS queue (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, number TEXT, status TEXT DEFAULT 'waiting')"
            )
            self.conn.execute(
                "CREATE TABLE IF NOT EXISTS sessions (id INTEGER PRIMARY KEY AUTOINCREMENT, number TEXT, user_id INTEGER, start_time TIMESTAMP, status TEXT, paid INTEGER DEFAULT 0)"
            )
            self.conn.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")
            self.conn.execute(
                "CREATE TABLE IF NOT EXISTS submissions (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, number TEXT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
            )

    def query(self, sql, params=(), fetch="all"):
        with self.conn:
            cur = self.conn.execute(sql, params)
            if fetch == "one":
                return cur.fetchone()
            return cur.fetchall()

    def ensure_columns(self):
        existing = {row[1] for row in self.query("PRAGMA table_info(sessions)")}
        if "group_id" not in existing:
            self.query("ALTER TABLE sessions ADD COLUMN group_id INTEGER")
        if "end_time" not in existing:
            self.query("ALTER TABLE sessions ADD COLUMN end_time TIMESTAMP")
        if "price" not in existing:
            self.query("ALTER TABLE sessions ADD COLUMN price REAL")
            self.query("UPDATE sessions SET price=? WHERE price IS NULL", (PRICE_PER_NUMBER,))
        if "hold_minutes" not in existing:
            self.query("ALTER TABLE sessions ADD COLUMN hold_minutes INTEGER")
            self.query("UPDATE sessions SET hold_minutes=? WHERE hold_minutes IS NULL", (HOLD_MINUTES,))

        self.query(
            "CREATE TABLE IF NOT EXISTS breaks ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "group_id INTEGER, "
            "start_time TIMESTAMP, "
            "end_time TIMESTAMP"
            ")"
        )
        user_columns = {row[1] for row in self.query("PRAGMA table_info(users)")}
        if "priority" not in user_columns:
            self.query("ALTER TABLE users ADD COLUMN priority INTEGER DEFAULT 0")
        if "is_admin" not in user_columns:
            self.query("ALTER TABLE users ADD COLUMN is_admin INTEGER DEFAULT 0")
        queue_columns = {row[1] for row in self.query("PRAGMA table_info(queue)")}
        if "created_at" not in queue_columns:
            self.query("ALTER TABLE queue ADD COLUMN created_at TIMESTAMP")
            self.query("UPDATE queue SET created_at=CURRENT_TIMESTAMP WHERE created_at IS NULL")
        if "price" not in queue_columns:
            self.query("ALTER TABLE queue ADD COLUMN price REAL")
        if "hold_minutes" not in queue_columns:
            self.query("ALTER TABLE queue ADD COLUMN hold_minutes INTEGER")


def get_users_count(db_path: Path) -> int:
    try:
        conn = sqlite3.connect(str(db_path))
        try:
            table = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='users'"
            ).fetchone()
            if not table:
                return 0
            row = conn.execute("SELECT COUNT(*) FROM users").fetchone()
            return int(row[0]) if row else 0
        finally:
            conn.close()
    except Exception:
        return 0


def resolve_db_path() -> Path:
    env_path = os.getenv("TITAN_DB_PATH")
    target = Path(env_path).expanduser().resolve() if env_path else DB_PATH.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


RESOLVED_DB_PATH = resolve_db_path()
logging.info("Using database file: %s", RESOLVED_DB_PATH)

db = Database(str(RESOLVED_DB_PATH))


class Form(StatesGroup):
    num = State()


class AdminForm(StatesGroup):
    priority_add = State()
    priority_remove = State()
    message_user = State()
    breaks_group = State()
    broadcast = State()
    admin_add = State()
    admin_remove = State()
    direct_message = State()
    tariff_add = State()


# =================================================================
# [ ФУНКЦИИ И МЕНЮ ]
# =================================================================
async def check_sub(user_id: int):
    if is_user_admin(user_id):
        return True
    try:
        member = await bot.get_chat_member(chat_id=CHANNEL_ID, user_id=user_id)
        return member.status in ["member", "administrator", "creator"] or (
            member.status == "restricted" and getattr(member, "is_member", False)
        )
    except Exception:
        return False


def parse_numbers(text: str):
    numbers = re.findall(r"\d{11,12}", text or "")
    return [f"+{n}" for n in numbers]


def unique_numbers(numbers: list[str]) -> list[str]:
    seen = set()
    unique = []
    for num in numbers:
        if num not in seen:
            seen.add(num)
            unique.append(num)
    return unique


def parse_dt(value):
    if isinstance(value, datetime):
        return value
    if value is None:
        return now_kz_naive()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f"):
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return now_kz_naive()


def get_break_minutes(group_id: int | None, start_time: datetime, end_time: datetime) -> int:
    if not group_id:
        return 0
    rows = db.query(
        "SELECT start_time, end_time FROM breaks "
        "WHERE group_id=? AND end_time > ? AND start_time < ?",
        (group_id, start_time.strftime("%Y-%m-%d %H:%M:%S"), end_time.strftime("%Y-%m-%d %H:%M:%S")),
    )

    # В базе могли накопиться дубли одинаковых перерывов.
    # Если не дедуплицировать, минуты перерыва вычитаются несколько раз,
    # из-за этого в отчете "пропадают" сессии (worked < HOLD_MINUTES).
    unique_rows = []
    seen = set()
    for b_start, b_end in rows:
        key = (parse_dt(b_start), parse_dt(b_end))
        if key in seen:
            continue
        seen.add(key)
        unique_rows.append((b_start, b_end))

    minutes = 0
    for b_start, b_end in unique_rows:
        b_start_dt = parse_dt(b_start)
        b_end_dt = parse_dt(b_end)
        overlap_start = max(start_time, b_start_dt)
        overlap_end = min(end_time, b_end_dt)
        if overlap_end > overlap_start:
            minutes += int((overlap_end - overlap_start).total_seconds() // 60)
    return minutes


def effective_minutes(group_id: int | None, start_time: datetime, end_time: datetime) -> int:
    total = int((end_time - start_time).total_seconds() // 60)
    return max(0, total - get_break_minutes(group_id, start_time, end_time))


def mark_overdue_paid():
    # По требованию: автозакрытие запрещено. Закрытие только по кнопке "Слет".
    return []


def get_user_balance(user_id: int):
    rows = db.query(
        "SELECT id, status, paid, price, start_time, end_time, group_id, hold_minutes "
        "FROM sessions WHERE user_id=? AND status IN ('vstal','slet')",
        (user_id,),
    )
    total = 0.0
    for sid, status, paid, price, start_time, end_time, group_id, hold_minutes in rows:
        amount = price if price is not None else PRICE_PER_NUMBER
        if paid:
            total += amount
            continue

        # Учитываем старые закрытые сессии, где отметка paid ещё не выставлена.
        if status == "slet" and start_time and end_time:
            worked = effective_minutes(
                group_id,
                parse_dt(start_time),
                parse_dt(end_time),
            )
            if worked >= (hold_minutes or HOLD_MINUTES):
                db.query("UPDATE sessions SET paid=1 WHERE id=? AND paid=0", (sid,))
                total += amount
    return total


def format_status(status: str | None) -> str:
    status_map = {
        "waiting": "в очереди",
        "proc": "в работе",
        "vstal": "стоит",
        "paid": "отстоял",
        "slet": "слетел",
        "error": "ошибка",
    }
    return status_map.get(status or "", status or "в очереди")


def now_kz_naive() -> datetime:
    return datetime.now(KZ_TZ).replace(tzinfo=None)


def format_work_status(status: str, worked: int, paid: int, hold_minutes: int = HOLD_MINUTES) -> str:
    if status == "slet" and (paid or worked >= hold_minutes):
        return "отстоял / слетел"
    return format_status(status)


def to_report_display_time(dt: datetime) -> datetime:
    return dt + timedelta(hours=REPORT_TIME_SHIFT_HOURS)


def get_group_binding_key(chat_id: int, thread_id: int | None) -> str:
    return f"gid:{chat_id}:{thread_id or 0}"


def get_linked_groups():
    rows = db.query("SELECT key, value FROM settings WHERE key LIKE 'gid:%'")
    groups = []
    for key, value in rows:
        parts = key.split(":")
        if len(parts) < 3:
            continue
        try:
            gid = int(parts[1])
            thread_id = int(parts[2])
        except ValueError:
            continue
        groups.append((gid, thread_id, value or ""))
    groups.sort(key=lambda item: (item[0], item[1]))
    return groups


def is_group_linked(chat_id: int, thread_id: int | None) -> bool:
    if not thread_id:
        return False
    key = get_group_binding_key(chat_id, thread_id)
    return bool(db.query("SELECT 1 FROM settings WHERE key=?", (key,), fetch="one"))


def is_user_admin(user_id: int) -> bool:
    if user_id == ADMIN_ID:
        return True
    row = db.query("SELECT is_admin FROM users WHERE user_id=?", (user_id,), fetch="one")
    return bool(row and row[0])


def is_user_banned(user_id: int) -> bool:
    row = db.query("SELECT banned FROM users WHERE user_id=?", (user_id,), fetch="one")
    return bool(row and row[0])


def is_user_priority(user_id: int) -> bool:
    row = db.query("SELECT priority FROM users WHERE user_id=?", (user_id,), fetch="one")
    return bool(row and row[0])


def get_user_price(user_id: int) -> float:
    return PRIORITY_PRICE_PER_NUMBER if is_user_priority(user_id) else PRICE_PER_NUMBER


def get_tariff_price(user_id: int, amount: float) -> float:
    return max(0.0, amount - 1.0) if is_user_priority(user_id) else amount


def is_work_stopped():
    row = db.query(
        "SELECT value FROM settings WHERE key='work_stopped'",
        fetch="one",
    )
    return bool(row and row[0] == "1")


def get_tariffs():
    rows = db.query("SELECT key, value FROM settings WHERE key LIKE 'tariff:%' ORDER BY key")
    tariffs = []
    for key, value in rows:
        try:
            tariff_id = int(key.split(":", 1)[1])
            tariff_parts = (value or "").rsplit("|", 2)
            if len(tariff_parts) == 2:
                name, raw_price = tariff_parts
                minutes = HOLD_MINUTES
            else:
                name, raw_minutes, raw_price = tariff_parts
                minutes = int(raw_minutes)
            price = float(raw_price)
        except (ValueError, IndexError):
            continue
        if name.strip() and minutes > 0 and price > 0:
            tariffs.append((tariff_id, name.strip(), minutes, price))
    return tariffs


def build_tariffs_admin_view():
    tariffs = get_tariffs()
    lines = ["<b>Тарифы</b>", ""]
    kb = InlineKeyboardBuilder()
    if not tariffs:
        lines.append("Тарифы не добавлены. Пока используется стандартная цена.")
    else:
        for tariff_id, name, minutes, price in tariffs:
            safe_name = escape(name)
            lines.append(f"• <b>{price:g}$ {minutes}мин {safe_name}</b>")
            kb.row(inline_button(f"Удалить {name[:35]}", f"adm_tariff_del_{tariff_id}"))
    kb.row(inline_button("Добавить тариф", "adm_tariff_add", "5872980989705196227"))
    kb.row(inline_button("Назад", "adm_main", "5870657884844462243"))
    return "\n".join(lines), kb.as_markup()


def get_menu_caption(is_subscribed: bool) -> str:
    if not is_subscribed:
        return f"{tg_emoji('5873146865637133757', '📣')} <b>Подпишись на канал!</b>"
    return f"{tg_emoji('5873146865637133757', '⌚')} <b>Главное меню:</b>"


def tg_emoji(emoji_id: str, fallback: str = "▫️") -> str:
    """HTML для Premium Emoji в сообщениях Telegram."""
    return f'<tg-emoji emoji-id="{emoji_id}">{fallback}</tg-emoji>'


def inline_button(text: str, callback_data: str, emoji_id: str | None = None):
    kwargs = {"text": text, "callback_data": callback_data}
    if emoji_id:
        kwargs["icon_custom_emoji_id"] = emoji_id
    return types.InlineKeyboardButton(**kwargs)


def cleanup_queue_expired():
    cutoff = (now_kz_naive() - timedelta(hours=QUEUE_TTL_HOURS)).strftime("%Y-%m-%d %H:%M:%S")
    db.query("DELETE FROM queue WHERE created_at IS NOT NULL AND created_at < ?", (cutoff,))


def cleanup_paid_reports():
    db.query("DELETE FROM sessions WHERE paid=1 AND status='slet'")


def cleanup_archives():
    db.query("DELETE FROM submissions")


def cleanup_processed_queue():
    db.query("DELETE FROM queue WHERE status!='waiting'")


def build_producers_page(page: int):
    total = db.query("SELECT COUNT(*) FROM users", fetch="one")[0]
    max_page = max(1, (total + PRODUCERS_PAGE_SIZE - 1) // PRODUCERS_PAGE_SIZE)
    page = max(1, min(page, max_page))
    offset = (page - 1) * PRODUCERS_PAGE_SIZE
    rows = db.query(
        "SELECT user_id, username, banned FROM users ORDER BY user_id DESC LIMIT ? OFFSET ?",
        (PRODUCERS_PAGE_SIZE, offset),
    )
    return rows, page, max_page


def parse_break_lines(text: str):
    entries = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if "-" not in line:
            continue
        start_str, end_str = [part.strip() for part in line.split("-", 1)]
        try:
            start_time = datetime.strptime(start_str, "%H:%M")
            end_time = datetime.strptime(end_str, "%H:%M")
        except ValueError:
            continue
        entries.append((start_time, end_time))
    return entries


def unique_break_rows(rows):
    seen = set()
    unique = []
    for start_time, end_time in rows:
        start_label = parse_dt(start_time).strftime("%H:%M")
        end_label = parse_dt(end_time).strftime("%H:%M")
        key = (start_label, end_label)
        if key in seen:
            continue
        seen.add(key)
        unique.append((start_label, end_label))
    return unique


async def get_main_menu_kb(user_id: int, subscribed: bool | None = None):
    kb = InlineKeyboardBuilder()

    emoji_ids = {
        "subscribe": "",
        "subscribed": "",
        "yield": "5872980989705196227",
        "queue": "5870450390679425417",
        "archive": "5870563425628721113",
        "breaks": "5872734321143450885",
        "support": "5870531058755178453",
        "admin": "",
    }

    def button(text: str, emoji_key: str, **kwargs):
        emoji_id = emoji_ids[emoji_key]
        if emoji_id:
            kwargs["icon_custom_emoji_id"] = emoji_id
        return types.InlineKeyboardButton(text=text, **kwargs)

    if subscribed is None:
        subscribed = await check_sub(user_id)

    if not subscribed:
        kb.row(button("Подписаться", "subscribe", url=CHANNEL_URL))
        kb.row(button("Проверить подписку", "subscribed", callback_data="refresh_menu"))
    else:
        kb.row(
            button("Сдать номер", "yield", callback_data="u_yield"),
            button("Очередь", "queue", callback_data="u_q"),
        )
        kb.row(
            button("Архив", "archive", callback_data="u_my_numbers"),
            button("Перерывы", "breaks", callback_data="u_breaks"),
        )
        kb.row(button("Техподдержка", "support", url="https://t.me/cartierwrk"))

        if is_user_admin(user_id):
            kb.row(button("Админка", "admin", callback_data="adm_main"))

    return kb.as_markup()


async def require_subscription(message: types.Message) -> bool:
    if is_user_admin(message.from_user.id) or await check_sub(message.from_user.id):
        return True
    await message.answer(
        get_menu_caption(False),
        reply_markup=await get_main_menu_kb(message.from_user.id, subscribed=False),
        parse_mode="HTML",
    )
    return False


def build_user_queue_view(uid: int):
    rows = db.query(
        "SELECT id, number FROM queue WHERE user_id=? AND status='waiting' ORDER BY id ASC",
        (uid,),
    )
    total_waiting = db.query("SELECT COUNT(*) FROM queue WHERE status='waiting'", fetch="one")[0]
    user_priority = 1 if is_user_priority(uid) else 0
    kb = InlineKeyboardBuilder()

    lines = [
        f"{tg_emoji('5870563425628721113', '📋')} <b>Ваши номера в очереди</b>",
        f"{tg_emoji('5870450390679425417', '👥')} Всего номеров в общей очереди: <b>{total_waiting}</b>",
        "",
    ]
    if not rows:
        lines.append("Номеров в очереди нет.")
    else:
        for q_id, number in rows:
            q_pos = db.query(
                "SELECT COUNT(*) FROM queue q "
                "JOIN users u ON q.user_id=u.user_id "
                "WHERE q.status='waiting' "
                "AND (u.priority > ? OR (u.priority = ? AND q.id <= ?))",
                (user_priority, user_priority, q_id),
                fetch="one",
            )[0]
            lines.append(f"{tg_emoji('5873022839866527761', '🔢')} <code>{number}</code> — очередь: <b>{q_pos}</b>")
            kb.row(inline_button(f"{number} • очередь {q_pos}", f"u_q_del_{q_id}", "5870657884844462243"))

    kb.row(inline_button("Назад", "u_back", "5870657884844462243"))
    return "\n".join(lines), kb.as_markup()


def build_admin_reports_view(page: int):
    today_str = now_kz_naive().strftime("%Y-%m-%d")
    source_rows = db.query(
        "SELECT u.username, s.user_id, s.number, s.start_time, s.end_time, s.group_id, s.price, s.status, s.hold_minutes "
        "FROM sessions s LEFT JOIN users u ON s.user_id=u.user_id "
        "WHERE date(COALESCE(s.end_time, s.start_time))=? AND s.status='slet' "
        "ORDER BY s.id DESC",
        (today_str,),
    )
    total_paid = db.query("SELECT COALESCE(SUM(price),0) FROM sessions WHERE status='slet' AND paid=1", fetch="one")[0]

    rows = []
    now = now_kz_naive()
    for row in source_rows:
        _name, _u_id, _number, start_time, end_time, group_id, _price, _rep_status, hold_minutes = row
        start_dt = parse_dt(start_time)
        end_dt = parse_dt(end_time) if end_time else now
        worked = effective_minutes(group_id, start_dt, end_dt)
        if worked >= (hold_minutes or HOLD_MINUTES):
            rows.append(row)

    total_today = sum((row[6] if row[6] is not None else PRICE_PER_NUMBER) for row in rows)

    total_rows = len(rows)
    max_page = max(1, (total_rows + REPORTS_PAGE_SIZE - 1) // REPORTS_PAGE_SIZE)
    page = max(1, min(page, max_page))
    start = (page - 1) * REPORTS_PAGE_SIZE
    end = start + REPORTS_PAGE_SIZE
    page_rows = rows[start:end]

    header_lines = [
        f"<b> Автоотчёт за сегодня (KZ) • страница {page}/{max_page}</b>",
        f"<b>Баланс (всё время):</b> {total_paid}$",
        f"<b>За сегодня:</b> {total_today}$",
        "",
        "Номинатор | Номер | Минуты | Сумма | Встал/Ушёл",
        "",
    ]
    lines = list(header_lines)
    total = 0.0
    if not page_rows:
        lines.append("Пока пусто")
    else:
        for name, u_id, number, start_time, end_time, group_id, price, rep_status, hold_minutes in page_rows:
            label = f"@{name}" if name else f"ID:{u_id}"
            start_dt = parse_dt(start_time)
            end_dt = parse_dt(end_time) if end_time else now_kz_naive()
            worked = effective_minutes(group_id, start_dt, end_dt)
            start_label = to_report_display_time(start_dt).strftime('%H:%M')
            end_label = to_report_display_time(end_dt).strftime('%H:%M')
            amount = price if price is not None else PRICE_PER_NUMBER
            total += amount
            row_line = (
                f"• {label} | <code>{number}</code> | {worked}/{hold_minutes or HOLD_MINUTES} мин | {amount}$ | "
                f"{start_label}→{end_label} | {format_status(rep_status)}"
            )
            lines.append(row_line)
        lines.append("")
        lines.append(f"<b>ИТОГО ПО СТРАНИЦЕ: {total}$</b>")

    caption_text = "\n".join(lines)

    kb = InlineKeyboardBuilder()
    nav = []
    if page > 1:
        nav.append(types.InlineKeyboardButton(text="⬅", callback_data=f"adm_reports_page_{page - 1}"))
    if page < max_page:
        nav.append(types.InlineKeyboardButton(text="", callback_data=f"adm_reports_page_{page + 1}"))
    if nav:
        kb.row(*nav)
    kb.row(inline_button("Назад", "adm_main", "5870657884844462243"))
    return caption_text, kb.as_markup()


async def render_report_message(call: CallbackQuery, caption_text: str, markup):
    try:
        await call.message.edit_caption(
            caption=caption_text,
            reply_markup=markup,
            parse_mode="HTML",
        )
        return
    except Exception:
        pass

    try:
        await call.message.edit_text(
            text=caption_text,
            reply_markup=markup,
            parse_mode="HTML",
        )
        return
    except Exception:
        pass

    await call.message.answer(
        caption_text,
        reply_markup=markup,
        parse_mode="HTML",
    )


def back_kb(target: str = "u_back"):
    kb = InlineKeyboardBuilder()
    kb.row(inline_button("Назад", target, "5870657884844462243"))
    return kb.as_markup()


# =================================================================
# [ CALLBACK HANDLER ]
# =================================================================
@dp.callback_query()
async def cb_handler(call: CallbackQuery, state: FSMContext):
    uid, data = call.from_user.id, call.data

    if data not in {"refresh_menu", "u_back", "u_menu"} and not await check_sub(uid):
        await call.answer("Сначала подпишитесь на канал и нажмите «Проверить подписку».", show_alert=True)
        return
    if data != "u_yield_confirm" and not data.startswith("u_tariff_"):
        await call.answer()

    if data in {"refresh_menu", "u_back", "u_menu"}:
        await state.clear()
        cap = get_menu_caption(await check_sub(uid))
        try:
            await call.message.edit_caption(
                caption=cap,
                reply_markup=await get_main_menu_kb(uid),
                parse_mode="HTML",
            )
        except Exception:
            await call.message.answer_photo(
                photo=MENU_PHOTO,
                caption=cap,
                reply_markup=await get_main_menu_kb(uid),
                parse_mode="HTML",
            )

    elif data == "u_yield":
        kb = InlineKeyboardBuilder()
        tariffs = get_tariffs()

        if tariffs:
            for tariff_id, name, minutes, base_price in tariffs:
                price = get_tariff_price(uid, base_price)
                kb.row(inline_button(
                    f"{price:g}$ {minutes}мин {name}",
                    f"u_tariff_{tariff_id}",
                    "5872980989705196227",
                ))
        else:
            user_price = get_user_price(uid)
            kb.row(inline_button(
                f"{user_price:g}$ {HOLD_MINUTES}мин Стандартный",
                "u_yield_confirm",
                "5872980989705196227",
            ))

        kb.row(inline_button("Назад", "u_menu", "5870657884844462243"))
        tariff_text = (
            f"{tg_emoji('5873146865637133757', '🧾')} <b>Выберите тариф:</b>\n\n"
            f"{tg_emoji('5872980989705196227', '📱')} <b>Введите номер в формате +7, 7, 8.</b>\n"
            f"{tg_emoji('5870931487146119264', '⚠️')} <b>ОТВЯЗ — ВЫПЛАТА.</b>"
        )
        try:
            await call.message.edit_caption(
                caption=tariff_text,
                reply_markup=kb.as_markup(),
                parse_mode="HTML",
            )
        except Exception:
            await call.message.edit_text(
                text=tariff_text,
                reply_markup=kb.as_markup(),
                parse_mode="HTML",
            )

    elif data == "u_yield_confirm":
        if is_work_stopped():
            await call.answer("Стоп ворк, старт завтра с утра!", show_alert=True)
            return
        await call.answer()
        await state.set_state(Form.num)
        await state.update_data(
            selected_price=get_user_price(uid),
            selected_hold_minutes=HOLD_MINUTES,
        )
        await call.message.answer(
            f"{tg_emoji('5334998226636390258', '📱')} "
            "<b>Введите номера (каждый с новой строки или через пробел):</b>",
            reply_markup=back_kb("u_menu"),
            parse_mode="HTML",
        )

    elif data.startswith("u_tariff_"):
        if is_work_stopped():
            await call.answer("Стоп ворк, старт завтра с утра!", show_alert=True)
            return
        await call.answer()
        try:
            tariff_id = int(data.rsplit("_", 1)[1])
        except ValueError:
            return

        tariff = next((item for item in get_tariffs() if item[0] == tariff_id), None)
        if not tariff:
            await call.answer(
                "Этот тариф уже удалён. Откройте список тарифов заново.",
                show_alert=True,
            )
            return

        await state.set_state(Form.num)
        effective_price = get_tariff_price(uid, tariff[3])
        await state.update_data(
            selected_price=effective_price,
            selected_hold_minutes=tariff[2],
        )
        await call.message.answer(
            f"{tg_emoji('5334998226636390258', '📱')} "
            "<b>Введите номера (каждый с новой строки или через пробел):</b>",
            reply_markup=back_kb("u_menu"),
            parse_mode="HTML",
        )

    elif data == "u_q":
        caption, markup = build_user_queue_view(uid)
        await call.message.edit_caption(caption=caption, reply_markup=markup, parse_mode="HTML")

    elif data.startswith("u_q_del_"):
        q_id = int(data.replace("u_q_del_", ""))
        db.query(
            "DELETE FROM queue WHERE id=? AND user_id=? AND status='waiting'",
            (q_id, uid),
        )
        caption, markup = build_user_queue_view(uid)
    
        try:
            await call.message.edit_caption(
                caption=caption,
                reply_markup=markup,
                parse_mode="HTML",
            )
        except Exception:
            await call.message.edit_text(
                text=caption,
                reply_markup=markup,
                parse_mode="HTML",
            )

    if data == "u_my_numbers":
        balance = get_user_balance(uid)
        rows = db.query(
            "SELECT number, status, paid, start_time, end_time, group_id, hold_minutes "
            "FROM sessions "
            "WHERE user_id=? AND status IN ('vstal','slet') "
            "ORDER BY id DESC LIMIT 300",
            (uid,),
        )
        lines = [
            f"{tg_emoji('5870478797593120516', '💰')} <b>Баланс: {balance}$</b>",
            "",
            f"{tg_emoji('5872980989705196227', '📋')} <b>Мои номера:</b>",
            "",
        ]
        if not rows:
            lines.append("Номеров пока нет")
        else:
            now = now_kz_naive()
            for number, status, paid, start_time, end_time, group_id, hold_minutes in rows:
                worked = 0
                if start_time:
                    start_dt = parse_dt(start_time)
                    end_dt = parse_dt(end_time) if end_time else now
                    worked = effective_minutes(group_id, start_dt, end_dt)
                status_icon = "5870657884844462243" if status == "slet" else "5870633910337015697"
                lines.append(f"{tg_emoji('5873022839866527761', '🔢')} <code>{number}</code> — {tg_emoji(status_icon, '📌')} <b>{format_work_status(status, worked, paid, hold_minutes or HOLD_MINUTES)}</b> • {worked} мин")
        await call.message.edit_caption(caption="\n".join(lines), reply_markup=back_kb(), parse_mode="HTML")

    elif data == "u_breaks":
        today_label = now_kz_naive().strftime("%Y-%m-%d")
        linked_groups = sorted({gid for gid, _thread, _title in get_linked_groups()})
        lines = [f"{tg_emoji('5872734321143450885', '☕')} <b>Перерывы</b>", ""]
        if not linked_groups:
            lines.append(f"{tg_emoji('5870609858520158157', 'ℹ️')} <b>Активных перерывов нет.</b>")
        else:
            placeholders = ",".join("?" for _ in linked_groups)
            rows = db.query(
                f"SELECT group_id, start_time, end_time FROM breaks "
                f"WHERE group_id IN ({placeholders}) AND date(start_time)=? "
                f"ORDER BY group_id ASC, start_time DESC LIMIT 200",
                tuple(linked_groups) + (today_label,),
            )
            if not rows:
                lines.append(f"{tg_emoji('5870609858520158157', 'ℹ️')} <b>Активных перерывов нет.</b>")
            else:
                office_by_gid = {gid: f"Офис {idx}" for idx, gid in enumerate(linked_groups, 1)}
                grouped = {}
                for group_id, start_time, end_time in rows:
                    label = office_by_gid.get(group_id, "Офис 1")
                    grouped.setdefault(label, []).append((start_time, end_time))

                for label, entries in grouped.items():
                    lines.append(f"{tg_emoji('5870896281299193767', '🏢')} <b>{label}</b>")
                    for start_label, end_label in unique_break_rows(entries):
                        lines.append(f"• {start_label}–{end_label}")
                    lines.append("")
        await call.message.edit_caption(caption="\n".join(lines), reply_markup=back_kb(), parse_mode="HTML")

    elif data == "adm_main":
        if not is_user_admin(uid):
            return
        kb = InlineKeyboardBuilder()
        kb.row(
            types.InlineKeyboardButton(text="Сообщение по пользователю", callback_data="adm_sms"))
        kb.row(
            types.InlineKeyboardButton(text=" Топ сданных", callback_data="adm_top_all"),
            types.InlineKeyboardButton(text=" Топ встал", callback_data="adm_top_vstal"),
        )
        kb.row(
            types.InlineKeyboardButton(text=" Статистика", callback_data="adm_stats"),
            types.InlineKeyboardButton(text=" Автоотчёт", callback_data="adm_reports"),
        )
        kb.row(types.InlineKeyboardButton(text=" Рассылка", callback_data="adm_broadcast"))
        kb.row(types.InlineKeyboardButton(text=" Очистка очереди", callback_data="adm_clear"))
        kb.row(
            types.InlineKeyboardButton(text=" Группы", callback_data="adm_groups"),
            types.InlineKeyboardButton(text=" Производители", callback_data="adm_users"),
        )
        kb.row(types.InlineKeyboardButton(text="Приоритеты", callback_data="adm_priorities"))
        kb.row(types.InlineKeyboardButton(text=" Админы", callback_data="adm_admins"))
        kb.row(types.InlineKeyboardButton(text=" Перерывы", callback_data="adm_breaks"))
        kb.row(
            inline_button("Старт ворк", "adm_work_start"),
            inline_button("Стоп ворк", "adm_work_stop"),
        )
        kb.row(inline_button("Тарифы", "adm_prices", ""))
        kb.row(inline_button("Назад", "u_back", "5870657884844462243"))
        await call.message.edit_caption(
            caption=" <b>Админ-панель</b>",
            reply_markup=kb.as_markup(),
            parse_mode="HTML",
        )
    elif data == "adm_work_stop":
        if not is_user_admin(uid):
            return
        db.query(
            "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
            ("work_stopped", "1"),
        )
        await call.message.answer("Стоп ворк, старт завтра с утра!")

    elif data == "adm_work_start":
        if not is_user_admin(uid):
            return
        db.query(
            "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
            ("work_stopped", "0"),
        )
        await call.message.answer("Старт ворк! Можно сдавать номера.")
    elif data == "adm_prices":
        if not is_user_admin(uid):
            return
        caption, markup = build_tariffs_admin_view()
        await call.message.edit_caption(caption=caption, reply_markup=markup, parse_mode="HTML")

    elif data == "adm_tariff_add":
        if not is_user_admin(uid):
            return
        await state.set_state(AdminForm.tariff_add)
        await call.message.answer("Введите тариф: сумма минуты название (например: 5 20 Пав)")

    elif data.startswith("adm_tariff_del_"):
        if not is_user_admin(uid):
            return
        try:
            tariff_id = int(data.rsplit("_", 1)[1])
        except ValueError:
            return
        db.query("DELETE FROM settings WHERE key=?", (f"tariff:{tariff_id}",))
        caption, markup = build_tariffs_admin_view()
        await call.message.edit_caption(caption=caption, reply_markup=markup, parse_mode="HTML")

    elif data == "adm_clear":
        if not is_user_admin(uid):
            return
        db.query("DELETE FROM queue")
        await call.answer(" Очередь очищена", show_alert=True)

    elif data == "adm_stats":
        if not is_user_admin(uid):
            return
        users = db.query("SELECT COUNT(*) FROM users", fetch="one")[0]
        paid = db.query("SELECT COUNT(*) FROM sessions WHERE status='slet' AND paid=1", fetch="one")[0]
        paid_amount = db.query("SELECT COALESCE(SUM(price),0) FROM sessions WHERE status='slet' AND paid=1", fetch="one")[0]
        active = db.query("SELECT COUNT(*) FROM sessions WHERE status='vstal' AND paid=0", fetch="one")[0]
        submitted = db.query("SELECT COUNT(*) FROM submissions", fetch="one")[0]
        txt = (
            "<b> Статистика</b>\n\n"
            f"Пользователей: <b>{users}</b>\n"
            f"Сдано номеров: <b>{submitted}</b>\n"
            f"В холде сейчас: <b>{active}</b>\n"
            f"Сумма выплат: <b>{paid_amount}$</b>"
        )
        await call.message.edit_caption(caption=txt, reply_markup=back_kb("adm_main"), parse_mode="HTML")

    elif data == "adm_top_all":
        if not is_user_admin(uid):
            return

        tops = db.query(
            "SELECT u.username, u.user_id, COUNT(sb.id) "
            "FROM submissions sb JOIN users u ON sb.user_id=u.user_id "
            "GROUP BY u.user_id ORDER BY COUNT(sb.id) DESC LIMIT 30",
        )

        lines = ["<b> Топ сданных номеров (ТОП-30)</b>", ""]
        if not tops:
            lines.append("Пока пусто")
        else:
            for i, (name, u_id, cnt) in enumerate(tops, 1):
                label = f"@{name}" if name else f"ID:{u_id}"
                lines.append(f"{i}. {label} — {cnt} шт.")
        await call.message.edit_caption(
            caption="\n".join(lines),
            reply_markup=back_kb("adm_main"),
            parse_mode="HTML",
        )
    elif data == "adm_top_vstal":
        if not is_user_admin(uid):
            return

        tops = db.query(
            "SELECT u.username, u.user_id, COUNT(s.id) "
            "FROM sessions s JOIN users u ON s.user_id=u.user_id "
            "WHERE s.status IN ('vstal','paid','slet') "
            "GROUP BY u.user_id ORDER BY COUNT(s.id) DESC LIMIT 30",
        )

        lines = ["<b> Топ встал номеров (ТОП-30)</b>", ""]
        if not tops:
            lines.append("Пока пусто")
        else:
            for i, (name, u_id, cnt) in enumerate(tops, 1):
                label = f"@{name}" if name else f"ID:{u_id}"
                lines.append(f"{i}. {label} — {cnt} шт.")
        await call.message.edit_caption(
            caption="\n".join(lines),
            reply_markup=back_kb("adm_main"),
            parse_mode="HTML",
        )

    elif data == "adm_reports" or data.startswith("adm_reports_page_"):
        if not is_user_admin(uid):
            return
        page = 1
        if data.startswith("adm_reports_page_"):
            try:
                page = int(data.rsplit("_", 1)[1])
            except ValueError:
                page = 1
        caption_text, markup = build_admin_reports_view(page)
        await render_report_message(call, caption_text, markup)
    
    elif data == "adm_sms":
        if not is_user_admin(uid):
            return
        await state.set_state(AdminForm.direct_message)
        await call.message.answer(
            "Введите получателя и текст одним сообщением:\n"
            "@username текст сообщения\n"
            "или\n"
            "ID текст сообщения"
        )

    elif data == "adm_broadcast":
        if not is_user_admin(uid):
            return
        await state.set_state(AdminForm.broadcast)
        await call.message.answer("Введите текст рассылки для всех пользователей:")

    elif data == "adm_groups":
        if not is_user_admin(uid):
            return
        groups = get_linked_groups()
        kb = InlineKeyboardBuilder()
        lines = ["<b> Привязанные топики</b>", ""]
        if not groups:
            lines.append("Топики не привязаны.")
        else:
            for gid, thread_id, title in groups:
                label = title or f"Группа {gid}"
                kb.row(
                    types.InlineKeyboardButton(
                        text=f" {label} • топик {thread_id}",
                        callback_data=f"adm_group_unlink_{gid}_{thread_id}",
                    )
                )
        kb.row(inline_button("Назад", "adm_main", "5870657884844462243"))
        await call.message.edit_caption(
            caption="\n".join(lines),
            reply_markup=kb.as_markup(),
            parse_mode="HTML",
        )

    elif data == "adm_breaks":
        if not is_user_admin(uid):
            return
        groups = get_linked_groups()
        kb = InlineKeyboardBuilder()
        lines = ["<b> Перерывы по группам</b>", ""]
        if not groups:
            lines.append("Топики не привязаны.")
        else:
            for gid, thread_id, title in groups:
                label = title or f"Группа {gid}"
                kb.row(
                    types.InlineKeyboardButton(
                        text=label,
                        callback_data=f"adm_breaks_group_{gid}",
                    )
                )
        kb.row(inline_button("Назад", "adm_main", "5870657884844462243"))
        await call.message.edit_caption(
            caption="\n".join(lines),
            reply_markup=kb.as_markup(),
            parse_mode="HTML",
        )

    elif data.startswith("adm_breaks_group_"):
        if not is_user_admin(uid):
            return
        payload = data.replace("adm_breaks_group_", "")
        gid = int(payload)
        await state.set_state(AdminForm.breaks_group)
        await state.update_data(break_group_id=gid)
        today_label = now_kz_naive().strftime("%Y-%m-%d")
        rows = db.query(
            "SELECT start_time, end_time FROM breaks WHERE group_id=? AND date(start_time)=? ORDER BY start_time ASC",
            (gid, today_label),
        )
        group_title = db.query("SELECT value FROM settings WHERE key LIKE ? LIMIT 1", (f"gid:{gid}:%",), fetch="one")
        group_name = group_title[0] if group_title and group_title[0] else f"Группа {gid}"
        lines = [
            f"<b> Перерывы {group_name}</b>",
            "Вводите время строками, например:",
            "11:00 - 12:00",
            "14:00 - 14:30",
            "15:00 - 15:15",
            "",
        ]
        if not rows:
            lines.append("Перерывов нет.")
        else:
            for start_time, end_time in rows:
                start_dt = parse_dt(start_time)
                end_dt = parse_dt(end_time)
                lines.append(f"• {start_dt.strftime('%H:%M')}–{end_dt.strftime('%H:%M')}")
        kb = InlineKeyboardBuilder()
        kb.row(inline_button("Назад", "adm_breaks", "5870657884844462243"))
        await call.message.edit_caption(
            caption="\n".join(lines),
            reply_markup=kb.as_markup(),
            parse_mode="HTML",
        )

    elif data.startswith("adm_group_unlink_"):
        if not is_user_admin(uid):
            return
        payload = data.replace("adm_group_unlink_", "")
        gid_part, thread_part = payload.split("_", 1)
        gid = int(gid_part)
        thread_id = int(thread_part)
        db.query("DELETE FROM settings WHERE key=?", (get_group_binding_key(gid, thread_id),))
        await call.answer(" Топик отвязан", show_alert=True)

    elif data == "adm_users" or data.startswith("adm_users_page_"):
        if not is_user_admin(uid):
            return
        page = 1
        if data.startswith("adm_users_page_"):
            page = int(data.replace("adm_users_page_", ""))
        rows, page, max_page = build_producers_page(page)
        kb = InlineKeyboardBuilder()
        lines = [
            f"<b> Пользователи (страница {page}/{max_page})</b>",
            "Нажмите на пользователя, чтобы открыть действия.",
            "",
        ]
        if not rows:
            lines.append("Пока пусто.")
        else:
            for user_id, username, banned in rows:
                label = f"@{username}" if username else f"ID:{user_id}"
                status = "" if banned else ""
                lines.append(f"{status} {label}")
                kb.row(
                    types.InlineKeyboardButton(
                        text=label,
                        callback_data=f"adm_user_menu_{user_id}_{page}",
                    )
                )
        nav = []
        if page > 1:
            nav.append(inline_button("⬅ Назад", f"adm_users_page_{page - 1}", "5870657884844462243"))
        if page < max_page:
            nav.append(types.InlineKeyboardButton(text="Вперёд ", callback_data=f"adm_users_page_{page + 1}"))
        if nav:
            kb.row(*nav)
        kb.row(inline_button("Назад", "adm_main", "5870657884844462243"))
        await call.message.edit_caption(
            caption="\n".join(lines),
            reply_markup=kb.as_markup(),
            parse_mode="HTML",
        )

    elif data.startswith("adm_user_menu_"):
        if not is_user_admin(uid):
            return
        parts = data.replace("adm_user_menu_", "").split("_")
        target_id = int(parts[0])
        page = int(parts[1]) if len(parts) > 1 else 1
        row = db.query("SELECT username, banned FROM users WHERE user_id=?", (target_id,), fetch="one")
        if row is None:
            return
        username, banned = row
        label = f"@{username}" if username else f"ID:{target_id}"
        kb = InlineKeyboardBuilder()
        kb.row(
            types.InlineKeyboardButton(text=" Бан", callback_data=f"adm_user_ban_{target_id}"),
            types.InlineKeyboardButton(text=" Разбан", callback_data=f"adm_user_unban_{target_id}"),
        )
        kb.row(inline_button("Назад", f"adm_users_page_{page}", "5870657884844462243"))
        status = "" if banned else ""
        await call.message.edit_caption(
            caption=f"<b>Пользователь:</b> {label}\nСтатус: {status}",
            reply_markup=kb.as_markup(),
            parse_mode="HTML",
        )

    elif data == "adm_priorities":
        if not is_user_admin(uid):
            return
        rows = db.query("SELECT user_id, username, priority FROM users WHERE priority=1 ORDER BY user_id DESC LIMIT 20")
        kb = InlineKeyboardBuilder()
        lines = ["<b>⭐ Приоритеты</b>", "Список приоритетных пользователей:", ""]
        if not rows:
            lines.append("Пока пусто.")
        else:
            for user_id, username, priority in rows:
                label = f"@{username}" if username else f"ID:{user_id}"
                status = "⭐" if priority else "•"
                lines.append(f"{status} {label}")
        kb.row(
            types.InlineKeyboardButton(text="Выдать приоритет", callback_data="adm_priority_add"),
            types.InlineKeyboardButton(text="Снять приоритет", callback_data="adm_priority_remove"),
        )
        kb.row(inline_button("Назад", "adm_main", "5870657884844462243"))
        await call.message.edit_caption(
            caption="\n".join(lines),
            reply_markup=kb.as_markup(),
            parse_mode="HTML",
        )

    elif data.startswith("adm_user_toggle_"):
        if not is_user_admin(uid):
            return
        target_id = int(data.replace("adm_user_toggle_", ""))
        row = db.query("SELECT banned FROM users WHERE user_id=?", (target_id,), fetch="one")
        if row is None:
            return
        new_value = 0 if row[0] else 1
        db.query("UPDATE users SET banned=? WHERE user_id=?", (new_value, target_id))
        await call.answer(" Обновлено", show_alert=True)
    elif data.startswith("adm_user_ban_"):
        if not is_user_admin(uid):
            return
        target_id = int(data.replace("adm_user_ban_", ""))
        db.query("UPDATE users SET banned=1 WHERE user_id=?", (target_id,))
        await call.answer(" Забанен", show_alert=True)
    elif data.startswith("adm_user_unban_"):
        if not is_user_admin(uid):
            return
        target_id = int(data.replace("adm_user_unban_", ""))
        db.query("UPDATE users SET banned=0 WHERE user_id=?", (target_id,))
        await call.answer(" Разбанен", show_alert=True)
    elif data == "adm_priority_add":
        if not is_user_admin(uid):
            return
        await state.set_state(AdminForm.priority_add)
        await call.message.answer("Введите @username или ID для выдачи приоритета:")

    elif data == "adm_priority_remove":
        if not is_user_admin(uid):
            return
        await state.set_state(AdminForm.priority_remove)
        await call.message.answer("Введите @username или ID для снятия приоритета:")

    elif data == "adm_admins":
        if not is_user_admin(uid):
            return
        rows = db.query("SELECT user_id, username FROM users WHERE is_admin=1 ORDER BY user_id DESC LIMIT 30")
        lines = ["<b> Админы бота</b>", ""]
        if not rows:
            lines.append("Список пуст")
        else:
            for user_id, username in rows:
                label = f"@{username}" if username else f"ID:{user_id}"
                lines.append(f"• {label}")
        kb = InlineKeyboardBuilder()
        kb.row(
            types.InlineKeyboardButton(text=" Добавить", callback_data="adm_admin_add"),
            types.InlineKeyboardButton(text=" Удалить", callback_data="adm_admin_remove"),
        )
        kb.row(inline_button("Назад", "adm_main", "5870657884844462243"))
        await call.message.edit_caption(caption="\n".join(lines), reply_markup=kb.as_markup(), parse_mode="HTML")

    elif data == "adm_admin_add":
        if not is_user_admin(uid):
            return
        await state.set_state(AdminForm.admin_add)
        await call.message.answer("Введите @username или ID для добавления администратора:")

    elif data == "adm_admin_remove":
        if not is_user_admin(uid):
            return
        await state.set_state(AdminForm.admin_remove)
        await call.message.answer("Введите @username или ID для удаления администратора:")

    elif data.startswith(("rr_", "qr_")):
        parts = data.split("_", 4)
        if len(parts) < 5:
            return

        action, chat_id, thread_id, worker_uid, number = parts
        chat_id = int(chat_id)
        thread_id = int(thread_id)

        if action == "rr":
            group_text = (
                f"{tg_emoji('5870892901159932239', '🔁')} "
                f"<b>По номеру {number} запросили повторный код.</b>"
            )
            user_text = (
                f"{tg_emoji('5870892901159932239', '🔁')} "
                "<b>Повторный код запрошен.</b>"
            )
        else:
            group_text = (
                f"{tg_emoji('5870931487146119264', '🔳')} "
                f"<b>По номеру {number} запросили QR-код.</b>"
            )
            user_text = (
                f"{tg_emoji('5870931487146119264', '🔳')} "
                "<b>QR-код запрошен.</b>"
            )

        try:
            if thread_id:
                await bot.send_message(
                    chat_id, group_text,
                    message_thread_id=thread_id,
                    parse_mode="HTML",
                )
            else:
                await bot.send_message(chat_id, group_text, parse_mode="HTML")

            await bot.send_message(uid, user_text, parse_mode="HTML")
        except Exception:
            await bot.send_message(
                uid,
                f"{tg_emoji('5870931487146119264', '⚠️')} "
                "<b>Не удалось отправить запрос.</b>",
                parse_mode="HTML",
            )

    elif data.startswith(("v_", "s_", "e_", "m_")):
        act, v_uid, v_num = data.split("_", 2)
        v_uid = int(v_uid)

        if act == "v":
            group_id = call.message.chat.id if call.message and call.message.chat else None
            queued_price = db.query(
                "SELECT price, hold_minutes FROM queue WHERE number=? AND user_id=? ORDER BY id DESC LIMIT 1",
                (v_num, v_uid),
                fetch="one",
            )
            price = queued_price[0] if queued_price and queued_price[0] is not None else get_user_price(v_uid)
            hold_minutes = queued_price[1] if queued_price and queued_price[1] else HOLD_MINUTES
            db.query(
                "INSERT INTO sessions (number, user_id, start_time, status, paid, group_id, price, hold_minutes) "
                "VALUES (?, ?, ?, 'vstal', 0, ?, ?, ?)",
                (v_num, v_uid, now_kz_naive().strftime("%Y-%m-%d %H:%M:%S"), group_id, price, hold_minutes),
            )
            db.query("DELETE FROM queue WHERE number=?", (v_num,))
            await call.message.edit_caption(
            caption=f"{tg_emoji('5870633910337015697', '✅')} <b>{v_num} — Принят</b>",
                reply_markup=InlineKeyboardBuilder()
                .row(
                    inline_button("Слет", f"s_{v_uid}_{v_num}", "5870657884844462243"),
                    inline_button("Сообщение", f"m_{v_uid}_{v_num}", "5870984130560266604"),
                )
                .as_markup(),
                parse_mode="HTML",
            )
            await call.message.answer(
                f"{tg_emoji('5870931487146119264', 'ℹ️')} Если номер слетел — нажмите кнопку «Слет».",
                parse_mode="HTML",
            )
            try:
                await bot.send_message(
                    v_uid,
                    f"{tg_emoji('5870633910337015697', '✅')} <b>Ваш номер {v_num} встал.</b>",
                    parse_mode="HTML",
                )
            except Exception:
                pass

        elif act == "s":
            now = now_kz_naive()
            active = db.query(
                "SELECT id, start_time, group_id, hold_minutes FROM sessions "
                "WHERE number=? AND user_id=? AND status='vstal' ORDER BY id DESC LIMIT 1",
                (v_num, v_uid),
                fetch="one",
            )
            paid = 0
            if active:
                sid, start_time, group_id, hold_minutes = active
                worked = effective_minutes(group_id, parse_dt(start_time), now)
                paid = 1 if worked >= (hold_minutes or HOLD_MINUTES) else 0
                db.query(
                    "UPDATE sessions SET status='slet', paid=?, end_time=? WHERE id=?",
                    (paid, now.strftime("%Y-%m-%d %H:%M:%S"), sid),
                )
            else:
                await call.answer(" Активная сессия уже закрыта", show_alert=False)
                return
            await call.message.edit_caption(
                caption=f"{tg_emoji('5870657884844462243', '❌')} <b>{v_num} — Слетел</b>",
                parse_mode="HTML",
            )
            try:
                if paid:
                    await bot.send_message(v_uid, f"{tg_emoji('5870657884844462243', '❌')} <b>Ваш номер {v_num} слетел.</b>", parse_mode="HTML")
                else:
                    await bot.send_message(v_uid, f"{tg_emoji('5870657884844462243', '❌')} <b>Ваш номер {v_num} слетел.</b>", parse_mode="HTML")
            except Exception:
                pass

        elif act == "m":
            await state.set_state(AdminForm.message_user)
            await state.update_data(target_user_id=v_uid, target_number=v_num)
            await call.message.answer("Введите сообщение пользователю по номеру:")

        elif act == "e":
            db.query("UPDATE queue SET status='error' WHERE number=?", (v_num,))
            await call.message.edit_caption(
                caption=f"{tg_emoji('5870931487146119264', '⚠️')} <b>{v_num} — Ошибка</b>",
                parse_mode="HTML",
            )
            try:
                await bot.send_message(
                    v_uid,
                    f"{tg_emoji('5870931487146119264', '⚠️')} <b>По вашему номеру {v_num} отмечена ошибка.</b>",
                    parse_mode="HTML",
                )
            except Exception:
                pass

    await call.answer()


@dp.message(CommandStart())
async def start(message: types.Message, state: FSMContext):
    await state.clear()

    db.query(
        "INSERT OR IGNORE INTO users (user_id, username) VALUES (?, ?)",
        (message.from_user.id, message.from_user.username),
    )

    subscribed = await check_sub(message.from_user.id)
    caption = get_menu_caption(subscribed)
    keyboard = await get_main_menu_kb(message.from_user.id, subscribed)

    if MENU_PHOTO:
        await message.answer_photo(
            photo=MENU_PHOTO,
            caption=caption,
            reply_markup=keyboard,
            parse_mode="HTML",
        )
    else:
        await message.answer(
            caption,
            reply_markup=keyboard,
            parse_mode="HTML",
        )


@dp.message(Command("set"))
async def set_group(message: types.Message):
    if not is_user_admin(message.from_user.id):
        return
    if message.chat.type == "private":
        return await message.answer(" Введите это в группе!")
    if not message.is_topic_message:
        return await message.answer(" Используйте /set именно в нужной теме (топике).")

    thread_id = message.message_thread_id if message.is_topic_message else 0
    if not thread_id:
        return await message.answer(" Не удалось определить ID темы. Повторите команду в топике.")
    key = get_group_binding_key(message.chat.id, thread_id)
    gid = db.query("SELECT value FROM settings WHERE key=?", (key,), fetch="one")
    if gid:
        db.query("DELETE FROM settings WHERE key=?", (key,))
        await message.answer(" Топик отвязан (только эта тема).")
    else:
        group_title = message.chat.title or "Группа"
        db.query("DELETE FROM settings WHERE key=?", (get_group_binding_key(message.chat.id, 0),))
        db.query("INSERT OR REPLACE INTO settings VALUES (?, ?)", (key, group_title))
        await message.answer(" Топик привязан (работает только в этой теме).")


@dp.message(Command("dbinfo"))
async def db_info(message: types.Message):
    if not is_user_admin(message.from_user.id):
        return
    users_count = db.query("SELECT COUNT(*) FROM users", fetch="one")[0]
    await message.answer(
        " <b>DB INFO</b>\n"
        f"Путь: <code>{RESOLVED_DB_PATH}</code>\n"
        f"Пользователей: <b>{users_count}</b>",
        parse_mode="HTML",
    )

@dp.message(Command("break"))
async def set_break(message: types.Message):
    if not is_user_admin(message.from_user.id):
        return
    if message.chat.type == "private":
        return await message.answer(" Введите это в группе!")
    parts = message.text.split(maxsplit=2)
    if len(parts) < 2:
        return await message.answer(" Используйте: /break 30, /break 0 или /break 12:00 12:30")
    start = None
    end = None
    if len(parts) == 2 and re.fullmatch(r"-?\d+", parts[1]):
        minutes = int(parts[1])
        if minutes <= 0:
            db.query("DELETE FROM breaks WHERE group_id=?", (message.chat.id,))
            return await message.answer(" Перерывы для группы очищены.")
        start = now_kz_naive()
        end = start + timedelta(minutes=minutes)
    elif len(parts) == 3:
        try:
            now = now_kz_naive()
            start = datetime.strptime(parts[1], "%H:%M").replace(year=now.year, month=now.month, day=now.day)
            end = datetime.strptime(parts[2], "%H:%M").replace(year=now.year, month=now.month, day=now.day)
        except ValueError:
            return await message.answer(" Формат времени: /break 12:00 12:30")
        if end <= start:
            return await message.answer(" Конец перерыва должен быть позже начала.")
    else:
        return await message.answer(" Используйте: /break 30, /break 0 или /break 12:00 12:30")
    start_db = start.strftime("%Y-%m-%d %H:%M:%S")
    end_db = end.strftime("%Y-%m-%d %H:%M:%S")
    existing = db.query(
        "SELECT 1 FROM breaks WHERE group_id=? AND start_time=? AND end_time=?",
        (message.chat.id, start_db, end_db),
        fetch="one",
    )
    if existing:
        return await message.answer(f"ℹ Такой перерыв уже есть ({start.strftime('%H:%M')}–{end.strftime('%H:%M')}).")
    db.query(
        "INSERT INTO breaks (group_id, start_time, end_time) VALUES (?, ?, ?)",
        (message.chat.id, start_db, end_db),
    )
    await message.answer(f" Перерыв добавлен. ({start.strftime('%H:%M')}–{end.strftime('%H:%M')})")


def resolve_user_id(text: str) -> int | None:
    if not text:
        return None
    value = text.strip()
    if value.startswith("@"):
        username = value[1:]
        row = db.query("SELECT user_id FROM users WHERE username=?", (username,), fetch="one")
        return row[0] if row else None
    if value.isdigit():
        return int(value)
    return None


@dp.message(AdminForm.direct_message)
async def admin_direct_message(message: types.Message, state: FSMContext):
    if not is_user_admin(message.from_user.id):
        await state.clear()
        return

    parts = (message.text or "").strip().split(maxsplit=1)
    if len(parts) < 2:
        return await message.answer(
            "Укажите получателя и текст. Например:\n"
            "@username Привет!\n"
            "или\n"
            "123456789 Привет!"
        )

    target_id = resolve_user_id(parts[0])
    if not target_id:
        return await message.answer(
            "Пользователь не найден. Введите зарегистрированный @username или ID."
        )

    try:
        await bot.send_message(target_id, parts[1])
    except Exception:
        logging.exception("Не удалось отправить личное сообщение пользователю %s", target_id)
        await state.clear()
        return await message.answer(
            "Не удалось отправить сообщение. Проверьте, что пользователь запускал бота и не заблокировал его."
        )

    await state.clear()
    await message.answer(f"{tg_emoji('5870633910337015697', '✅')} <b>Сообщение отправлено.</b>", parse_mode="HTML")


@dp.message(AdminForm.tariff_add)
async def admin_tariff_add(message: types.Message, state: FSMContext):
    if not is_user_admin(message.from_user.id):
        await state.clear()
        return
    parts = (message.text or "").strip().split(maxsplit=2)
    if len(parts) != 3 or not parts[2].strip():
        return await message.answer("Формат: сумма минуты название (например: 5 20 Пав)")
    try:
        price = float(parts[0].strip().replace(",", "."))
        minutes = int(parts[1].strip())
    except ValueError:
        return await message.answer("Сначала укажите сумму, затем целые минуты и название. Пример: 5 20 Пав")
    name = parts[2].strip()[:40]
    if minutes <= 0 or minutes > 1440:
        return await message.answer("Время должно быть от 1 до 1440 минут.")
    if price < 1 or price > 100000:
        return await message.answer("Сумма должна быть не меньше 1$ и не больше 100000$.")
    used_ids = [item[0] for item in get_tariffs()]
    tariff_id = max(used_ids, default=0) + 1
    db.query(
        "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
        (f"tariff:{tariff_id}", f"{name}|{minutes}|{price:g}"),
    )
    await state.clear()
    await message.answer(f"Тариф «{escape(name)} — {minutes} мин — {price:g}$» добавлен.")

@dp.message(AdminForm.priority_add)
async def admin_priority_add(message: types.Message, state: FSMContext):
    if not is_user_admin(message.from_user.id):
        return
    target_id = resolve_user_id(message.text)
    if not target_id:
        return await message.answer(" Пользователь не найден. Введите @username или ID.")
    db.query("UPDATE users SET priority=1 WHERE user_id=?", (target_id,))
    await state.clear()
    await message.answer(" Приоритет выдан.")


@dp.message(AdminForm.priority_remove)
async def admin_priority_remove(message: types.Message, state: FSMContext):
    if not is_user_admin(message.from_user.id):
        return
    target_id = resolve_user_id(message.text)
    if not target_id:
        return await message.answer(" Пользователь не найден. Введите @username или ID.")
    db.query("UPDATE users SET priority=0 WHERE user_id=?", (target_id,))
    await state.clear()
    await message.answer(" Приоритет снят.")


@dp.message(AdminForm.admin_add)
async def admin_add_handler(message: types.Message, state: FSMContext):
    if not is_user_admin(message.from_user.id):
        return
    target_id = resolve_user_id(message.text)
    if not target_id:
        return await message.answer(" Пользователь не найден. Введите @username или ID.")
    db.query("UPDATE users SET is_admin=1 WHERE user_id=?", (target_id,))
    await state.clear()
    await message.answer(" Администратор добавлен.")


@dp.message(AdminForm.admin_remove)
async def admin_remove_handler(message: types.Message, state: FSMContext):
    if not is_user_admin(message.from_user.id):
        return
    target_id = resolve_user_id(message.text)
    if not target_id:
        return await message.answer(" Пользователь не найден. Введите @username или ID.")
    db.query("UPDATE users SET is_admin=0 WHERE user_id=?", (target_id,))
    await state.clear()
    await message.answer(" Администратор удален.")


@dp.message(AdminForm.message_user)
async def admin_message_user(message: types.Message, state: FSMContext):
    data = await state.get_data()
    target_id = data.get("target_user_id")
    number = data.get("target_number")
    if not target_id:
        await state.clear()
        return
    try:
        safe_text = escape(message.text or "")
        await bot.send_message(
            target_id,
            f"{tg_emoji('5870984130560266604', '✉️')} <b>Сообщение по номеру {number}:</b> {safe_text}",
            parse_mode="HTML",
        )
        await message.answer(f"{tg_emoji('5870633910337015697', '✅')} <b>Сообщение отправлено.</b>", parse_mode="HTML")
    except Exception:
        await message.answer(" Не удалось отправить сообщение.")
    await state.clear()


@dp.message(AdminForm.broadcast)
async def admin_broadcast(message: types.Message, state: FSMContext):
    if not is_user_admin(message.from_user.id):
        return
    users = db.query("SELECT user_id FROM users")
    sent = 0
    for (target_uid,) in users:
        try:
            await bot.send_message(target_uid, message.text)
            sent += 1
        except Exception:
            pass
    await state.clear()
    await message.answer(f" Рассылка завершена. Отправлено: {sent}")


@dp.message(AdminForm.breaks_group)
async def admin_breaks_group(message: types.Message, state: FSMContext):
    data = await state.get_data()
    gid = data.get("break_group_id")
    if not gid:
        await state.clear()
        return

    raw = (message.text or "").strip()
    if re.fullmatch(r"-?\d+", raw) and int(raw) <= 0:
        db.query("DELETE FROM breaks WHERE group_id=?", (gid,))
        await state.clear()
        return await message.answer(" Перерывы для группы очищены.")

    entries = parse_break_lines(message.text)
    if not entries:
        return await message.answer(" Формат: 11:00 - 12:00 (каждая строка) или 0/минус для очистки.")
    now = now_kz_naive()
    added = 0
    skipped = 0
    for start_time, end_time in entries:
        start_dt = start_time.replace(year=now.year, month=now.month, day=now.day)
        end_dt = end_time.replace(year=now.year, month=now.month, day=now.day)
        if end_dt <= start_dt:
            skipped += 1
            continue
        start_db = start_dt.strftime("%Y-%m-%d %H:%M:%S")
        end_db = end_dt.strftime("%Y-%m-%d %H:%M:%S")
        exists = db.query(
            "SELECT 1 FROM breaks WHERE group_id=? AND start_time=? AND end_time=?",
            (gid, start_db, end_db),
            fetch="one",
        )
        if exists:
            skipped += 1
            continue
        db.query(
            "INSERT INTO breaks (group_id, start_time, end_time) VALUES (?, ?, ?)",
            (gid, start_db, end_db),
        )
        added += 1
    await state.clear()
    await message.answer(f" Перерывы обработаны. Добавлено: {added}, пропущено: {skipped}.")


@dp.message(Command("breaks"))
async def list_breaks(message: types.Message):
    if not is_user_admin(message.from_user.id):
        return
    if message.chat.type == "private":
        return await message.answer(" Введите это в группе!")
    today_label = now_kz_naive().strftime("%Y-%m-%d")
    rows = db.query(
        "SELECT start_time, end_time FROM breaks WHERE group_id=? AND date(start_time)=? ORDER BY start_time ASC",
        (message.chat.id, today_label),
    )
    if not rows:
        return await message.answer(" Активных перерывов нет.")
    lines = [" Активные перерывы:"]
    for start_label, end_label in unique_break_rows(rows):
        lines.append(f"• {start_label}–{end_label}")
    await message.answer("\n".join(lines))


@dp.message(F.text.lower() == "номер")
async def get_num(message: types.Message):
    thread_id = message.message_thread_id if message.is_topic_message else 0
    if not is_group_linked(message.chat.id, thread_id):
        return
    cleanup_queue_expired()

    res = db.query(
        "SELECT q.id, q.user_id, q.number, u.username "
        "FROM queue q LEFT JOIN users u ON q.user_id=u.user_id "
        "WHERE q.status='waiting' ORDER BY u.priority DESC, q.id ASC LIMIT 1",
        fetch="one",
    )
    if not res:
        return await message.answer(f"{tg_emoji('5870931487146119264', '📭')} <b>Очередь пуста.</b>", parse_mode="HTML")

    q_id, user_id, number, username = res
    db.query("UPDATE queue SET status='proc' WHERE id=?", (q_id,))
    await message.answer(
        f"{tg_emoji('5872980989705196227', '📱')} <b>Номер:</b> <code>{number}</code>\n"
        "<b>Отправьте фото в ответ на это сообщение.</b>",
        parse_mode="HTML",
    )
    try:
        await bot.send_message(
            user_id,
            f"{tg_emoji('5870633910337015697', '✅')} "
            f"<b>Ваш номер {number} взяли. Ожидайте код.</b>",
            parse_mode="HTML",
        )
    except Exception:
        pass

@dp.message(F.photo)
async def handle_photo(message: types.Message):
    if not message.reply_to_message:
        return

    thread_id = message.message_thread_id if message.is_topic_message else 0
    if not is_group_linked(message.chat.id, thread_id):
        return

    source_text = message.reply_to_message.text or message.reply_to_message.caption or ""
    match = re.search(r"\+\d{10,15}", source_text)
    if not match:
        return

    num = match.group()
    worker = db.query("SELECT user_id FROM queue WHERE number=?", (num,), fetch="one")
    if not worker:
        return await message.answer(" Номер не найден в очереди.")

    kb = InlineKeyboardBuilder()
    kb.row(
        inline_button("Встал", f"v_{worker[0]}_{num}", "5870633910337015697"),
    )
    kb.row(
        inline_button("Ошибка", f"e_{worker[0]}_{num}", "5870931487146119264"),
        inline_button("Сообщение", f"m_{worker[0]}_{num}", "5870984130560266604"),
    )
    await message.answer_photo(
        message.photo[-1].file_id,
        caption=f"{tg_emoji('5872980989705196227', '📱')} <b>Работа: {num}</b>",
        reply_markup=kb.as_markup(),
        parse_mode="HTML",
    )

    try:
        req_kb = InlineKeyboardBuilder()
        req_kb.row(
            types.InlineKeyboardButton(
                text="Запросить повторно",
                callback_data=f"rr_{message.chat.id}_{thread_id}_{worker[0]}_{num}",
                icon_custom_emoji_id="5870892901159932239",
            ),
            types.InlineKeyboardButton(
                text="Запросить QR",
                callback_data=f"qr_{message.chat.id}_{thread_id}_{worker[0]}_{num}",
                icon_custom_emoji_id="5870931487146119264",
            ),
        )
        await bot.send_photo(
            worker[0],
            message.photo[-1].file_id,
            caption=(
                f"{tg_emoji('5873225338984599714', '📩')} "
                f"<b>По вашему номеру {num} пришел код.</b>"
            ),
            reply_markup=req_kb.as_markup(),
            parse_mode="HTML",
        )
    except Exception:
        pass


@dp.message(Form.num)
async def num_input(message: types.Message, state: FSMContext):
    if not await require_subscription(message):
        await state.clear()
        return
    if is_user_banned(message.from_user.id):
        return await message.answer(" Вы забанены и не можете сдавать номера.")
    if is_work_stopped():
        await state.clear()
        return await message.answer("Стоп ворк, старт завтра с утра!")
    numbers = unique_numbers(parse_numbers(message.text))
    if numbers:
        form_data = await state.get_data()
        selected_price = float(form_data.get("selected_price", get_user_price(message.from_user.id)))
        selected_hold_minutes = int(form_data.get("selected_hold_minutes", HOLD_MINUTES))
        user_priority = 1 if is_user_priority(message.from_user.id) else 0
        for num in numbers:
            db.query(
                "INSERT INTO queue (user_id, number, status, created_at, price, hold_minutes) VALUES (?, ?, 'waiting', ?, ?, ?)",
                (message.from_user.id, num, now_kz_naive().strftime("%Y-%m-%d %H:%M:%S"), selected_price, selected_hold_minutes),
            )
            db.query(
                "INSERT INTO submissions (user_id, number, created_at) VALUES (?, ?, ?)",
                (message.from_user.id, num, now_kz_naive().strftime("%Y-%m-%d %H:%M:%S")),
            )
        last_id = db.query(
            "SELECT MAX(id) FROM queue WHERE user_id=?",
            (message.from_user.id,),
            fetch="one",
        )[0]
        q_pos = db.query(
            "SELECT COUNT(*) FROM queue q "
            "JOIN users u ON q.user_id=u.user_id "
            "WHERE q.status='waiting' AND (u.priority > ? OR (u.priority = ? AND q.id <= ?))",
            (user_priority, user_priority, last_id),
            fetch="one",
        )[0]
        total_waiting = db.query("SELECT COUNT(*) FROM queue WHERE status='waiting'", fetch="one")[0]
        await state.clear()
        kb = InlineKeyboardBuilder()
        kb.row(inline_button("Назад", "u_menu", "5870657884844462243"))
        await message.answer(
            f"{tg_emoji('5872980989705196227', '✅')} <b>Номер(а) добавлены: {len(numbers)}</b>\n"
            f"{tg_emoji('5870450390679425417', '📋')} <b>Ваша позиция в очереди: {q_pos}</b>\n"
            f"{tg_emoji('5870563425628721113', '📋')} <b>Всего в очереди: {total_waiting}</b>",
            parse_mode="HTML",
            reply_markup=kb.as_markup(),
        )
    else:
        await message.answer(" Ошибка! Введите 11 цифр в каждой строке или через пробел.")


@dp.message(Command(commands=["submit", "sumbit", "sumbut"]))
async def submit_cmd(message: types.Message, state: FSMContext):
    if not await require_subscription(message):
        return
    if is_user_banned(message.from_user.id):
        return await message.answer(" Вы забанены и не можете сдавать номера.")

    uid = message.from_user.id
    kb = InlineKeyboardBuilder()
    tariffs = get_tariffs()

    if tariffs:
        for tariff_id, name, minutes, base_price in tariffs:
            price = get_tariff_price(uid, base_price)
            kb.row(inline_button(
                f"{price:g}$ {minutes}мин {name}",
                f"u_tariff_{tariff_id}",
                "5872980989705196227",
            ))
    else:
        user_price = get_user_price(uid)
        kb.row(inline_button(
            f"{user_price:g}$ {HOLD_MINUTES}мин Стандартный",
            "u_yield_confirm",
            "5872980989705196227",
        ))

    kb.row(inline_button("Назад", "u_menu", "5870657884844462243"))
    await message.answer(
        f"{tg_emoji('5873146865637133757', '🧾')} <b>Выберите тариф:</b>\n\n"
        f"{tg_emoji('5872980989705196227', '📱')} <b>Введите номер в формате +7, 7, 8.</b>\n"
        f"{tg_emoji('5870931487146119264', '⚠️')} <b>ОТВЯЗ — ВЫПЛАТА.</b>",
        reply_markup=kb.as_markup(),
        parse_mode="HTML",
    )


@dp.message(Command("queue"))
async def queue_cmd(message: types.Message):
    if not await require_subscription(message):
        return
    caption, markup = build_user_queue_view(message.from_user.id)
    await message.answer(caption, reply_markup=markup, parse_mode="HTML")


@dp.message(Command("archive"))
async def archive_cmd(message: types.Message):
    if not await require_subscription(message):
        return
    uid = message.from_user.id
    balance = get_user_balance(uid)
    rows = db.query(
        "SELECT number, status, paid, start_time, end_time, group_id, hold_minutes "
        "FROM sessions "
        "WHERE user_id=? AND status IN ('vstal','slet') "
        "ORDER BY id DESC LIMIT 300",
        (uid,),
    )
    lines = [
        f"{tg_emoji('5870478797593120516', '💰')} <b>Баланс: {balance}$</b>",
        "",
        f"{tg_emoji('5872980989705196227', '📋')} <b>Мои номера:</b>",
        "",
    ]
    if not rows:
        lines.append("Номеров пока нет")
    else:
        now = now_kz_naive()
        for number, status, paid, start_time, end_time, group_id, hold_minutes in rows:
            worked = 0
            if start_time:
                start_dt = parse_dt(start_time)
                end_dt = parse_dt(end_time) if end_time else now
                worked = effective_minutes(group_id, start_dt, end_dt)
            status_icon = "5870657884844462243" if status == "slet" else "5870633910337015697"
            lines.append(f"{tg_emoji('5873022839866527761', '🔢')} <code>{number}</code> — {tg_emoji(status_icon, '📌')} <b>{format_work_status(status, worked, paid)}</b> • {worked} мин")
            lines.append(f"{tg_emoji('5873022839866527761', '🔢')} <code>{number}</code> — {tg_emoji(status_icon, '📌')} <b>{format_work_status(status, worked, paid, hold_minutes or HOLD_MINUTES)}</b> • {worked} мин")
    await message.answer(
        "\n".join(lines),
        reply_markup=back_kb("u_menu"),
        parse_mode="HTML",
    )


# =================================================================
# [ HOLD & REPORT ]
# =================================================================
async def hold_checker():
    while True:
        try:
            now = now_kz_naive()
            rows = db.query(
                "SELECT id, start_time, group_id, hold_minutes FROM sessions "
                "WHERE status='vstal' AND paid=0"
            )
            for sid, start_time, group_id, hold_minutes in rows:
                if not start_time:
                    continue

                worked = effective_minutes(group_id, parse_dt(start_time), now)
                if worked >= (hold_minutes or HOLD_MINUTES):
                    # paid отмечает, что сумма уже начислена.
                    db.query(
                        "UPDATE sessions SET paid=1 "
                        "WHERE id=? AND status='vstal' AND paid=0",
                        (sid,),
                    )
        except Exception:
            logging.exception("Ошибка проверки начисления активных сессий")

        await asyncio.sleep(60)


async def nightly_cleanup():
    while True:
        now = datetime.now(KZ_TZ)
        next_cleanup = now.replace(
            hour=NIGHTLY_CLEANUP_HOUR,
            minute=NIGHTLY_CLEANUP_MINUTE,
            second=0,
            microsecond=0,
        )
        if next_cleanup <= now:
            next_cleanup += timedelta(days=1)
        await asyncio.sleep((next_cleanup - now).total_seconds())
        try:
            cleanup_paid_reports()
            cleanup_archives()
        except Exception:
            pass


async def main():
    asyncio.create_task(hold_checker())
    asyncio.create_task(nightly_cleanup())
    await bot.set_my_commands([
        BotCommand(command="start", description="Главное меню"),
        BotCommand(command="submit", description="Сдать номер"),
        BotCommand(command="queue", description="Моя очередь"),
        BotCommand(command="archive", description="Мои номера и баланс"),
    ])
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
    #текст
