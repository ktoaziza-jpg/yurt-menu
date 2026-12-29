import asyncio
import hashlib
import hmac
import html
import os
import logging
import json
import sqlite3
from datetime import datetime, timedelta
from aiohttp import web
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import CommandStart, Command
from aiogram.utils.web_app import safe_parse_webapp_init_data
from aiogram.types import WebAppInfo, BotCommand, BotCommandScopeAllPrivateChats, InlineKeyboardMarkup, InlineKeyboardButton, ReplyKeyboardMarkup, KeyboardButton

# ─── НАСТРОЙКИ ────────────────────────────────────────────────────────────────
TOKEN           = os.environ["BOT_TOKEN"]   # токен хранится только на сервере: /etc/yurt-bot.env
ORDERS_GROUP_ID = -1004407668447
BASE_WEBAPP_URL = "https://ktoaziza-jpg.github.io/yurt-menu/"
MANAGER_SUPPORT_URL   = "https://t.me/+966552853176"
GOOGLE_REVIEW_URL     = "https://g.page/r/CWmNiDeBoWUwEBM/review"
RESTAURANT_MAPS_URL   = "https://maps.google.com/?q=24.461623,39.611146"
RESTAURANT_ADDRESS    = "📍 As Safiyyah Museum and Park, 4th floor"
WELCOME_IMAGE         = "https://ktoaziza-jpg.github.io/yurt-menu/assets/welcome.jpg"
MENU_VERSION          = 90   # увеличить, если у клиентов открывается старое меню
API_PORT        = 8080          # порт API-сервера
CASHBACK_PCT    = 0.05          # 5% кэшбэк с каждого заказа
# ──────────────────────────────────────────────────────────────────────────────

def profile_key(user_id: int) -> str:
    """Подписанный ключ клиента: меню открывает по нему только его кабинет."""
    secret = hashlib.sha256(b"yurt-profile:" + TOKEN.encode()).digest()
    return f"{user_id}.{hmac.new(secret, str(user_id).encode(), hashlib.sha256).hexdigest()[:32]}"

def check_profile_key(key: str):
    try:
        user_id = int(key.split(".")[0])
    except ValueError:
        return None
    return user_id if hmac.compare_digest(profile_key(user_id).encode(), key.encode()) else None

def money(v: float) -> str:
    return f"{v:.2f}".rstrip("0").rstrip(".")

bot = Bot(token=TOKEN)
dp  = Dispatcher()

MENU_NAMES_RU = {
    's1':'Соленые огурцы','s2':'Витаминный салат','s3':'Огурцы по-корейски',
    's4':'Салат Бахор','s5':'Салат Ачичук',
    'sn1':'Ассорти самсы','sn2':'Чебурек','sn3':'Долма из говядины',
    'k1':'Ассорти кебабов (2 шт)','k2':'Сет ассорти кебабов (20 шт)',
    'g1':'Шаурма с говядиной на гриле','g2':'Шаурма с курицей на гриле',
    'sp1':'Шурпа','sp2':'Суп Пельмени','sp3':'Мастава','sp4':'Окрошка с говядиной',
    'm1':'Плов','m2':'Ганфан','m3':'Курица Табака','m4':'Бешбармак',
    'm5':'Манты (4 шт)','m6':'Лагман','m7':'Казан Кебаб с курицей','m8':'Жареные пельмени',
    'sd1':'Рис Басмати','sd2':'Рис с овощами','sd3':'Картофель Фри',
    'br1':'Лепешка Кулча','br2':'Баурсак',
    'l1':'Розовая Матча','l2':'Голубая Матча Анчан','l3':'Матча Манго Кокос',
    'l4':'Свежий Апельсин','l5':'Ягодный лимонад','l6':'Цитрусовый лимонад',
    'ds1':'Сан-Себастьян Классический','ds2':'Сан-Себастьян с Нутеллой',
    'ds3':'Фисташковый чизкейк','ds4':'Баурсак в шоколаде','ds5':'Баурсак фисташковый',
    'ds6':'Баурсак со сгущенкой','ds7':'Шоколад Kazakhstan','ds8':'Бельгийские вафли',
    'ds9':'Арбузная нарезка',
    'dr1':'Coca Cola 245 ml','dr2':'Pepsi 245 ml','dr3':'7Up 250 ml',
    'dr4':'Mirinda 250 ml','dr5':'Kinza 250ml',
    'j1':'Айс-ти','j2':'Свежий морковный сок','j3':'Айран',
    'j4':'Апельсиновый сок','j5':'Свежий яблочный сок',
    'j6':'Концентрированное молоко','j7':'Вода',
    'cf1':'Эспрессо кофе','cf2':'Эспрессо Лонг','cf3':'Американо кофе',
    'cf4':'Капучино кофе','cf5':'Латте кофе','cf6':'Колд Брю','cf7':'Айс Американо',
    't1':'Чай с мятой','t2':'Чай с лимоном','t3':'Чай Карак',
    't4':'Ташкентский чай','t5':'Марокканский чай','t6':'Молочный Оолонго',
    't7':'Имбирный чай','t8':'Малиновый чай',
    't9':'Чайник черного чая','t10':'Чайник зеленого чая',
    'sc1':'Соус Нутелла','sc2':'Бельгийский шоколад','sc3':'Сгущенное молоко',
    'sc4':'Чесночный соус','sc5':'Йогурт','sc6':'Томатный соус',
}

# ─── БАЗА ДАННЫХ ──────────────────────────────────────────────────────────────
def get_conn():
    return sqlite3.connect(os.environ.get("DB_PATH", "yurt_orders.db"))

def init_db():
    conn = get_conn()
    c = conn.cursor()
    # Таблица заказов
    c.execute("""
        CREATE TABLE IF NOT EXISTS orders (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id          INTEGER,
            username         TEXT,
            full_name        TEXT,
            timestamp        TEXT,
            total_price      REAL,
            fulfillment_type TEXT,
            items_json       TEXT
        )
    """)
    # Таблица пользователей — баллы и история
    c.execute("""
        CREATE TABLE IF NOT EXISTS users (
            telegram_id   INTEGER PRIMARY KEY,
            username      TEXT,
            full_name     TEXT,
            points        REAL    DEFAULT 0,
            orders_count  INTEGER DEFAULT 0,
            first_seen    TEXT,
            last_seen     TEXT
        )
    """)
    have = {row[1] for row in c.execute("PRAGMA table_info(orders)")}
    for col, decl in (("bonus_spent", "REAL DEFAULT 0"), ("earned", "REAL DEFAULT 0"), ("credited", "INTEGER DEFAULT 1"),
                      ("status", "TEXT DEFAULT 'new'")):
        if col not in have:
            c.execute(f"ALTER TABLE orders ADD COLUMN {col} {decl}")
            if col == "status":     # заказы, сделанные до появления статусов
                c.execute("UPDATE orders SET status = 'old' WHERE credited = 1")
    if "lang" not in {row[1] for row in c.execute("PRAGMA table_info(users)")}:
        c.execute("ALTER TABLE users ADD COLUMN lang TEXT")
    conn.commit()
    conn.close()
    logging.info("БД инициализирована.")

def upsert_user(telegram_id: int, username: str, full_name: str):
    """Создаём или обновляем запись пользователя."""
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = get_conn()
    c = conn.cursor()
    c.execute("""
        INSERT INTO users (telegram_id, username, full_name, points, orders_count, first_seen, last_seen)
        VALUES (?, ?, ?, 0, 0, ?, ?)
        ON CONFLICT(telegram_id) DO UPDATE SET
            username  = excluded.username,
            full_name = excluded.full_name,
            last_seen = excluded.last_seen
    """, (telegram_id, username, full_name, now, now))
    conn.commit()
    conn.close()

def create_order(telegram_id: int, subtotal: float, delivery: float, bonus_wanted: float, sadaqa_sum: float,
                 fulfillment_type: str, items_json: str, username: str, full_name: str):
    """Сохраняет заказ и списывает бонусы (не больше реального баланса).
    Кэшбэк начисляется позже, когда заказ передан курьеру или готов к выдаче."""
    upsert_user(telegram_id, username, full_name)
    now  = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = get_conn()
    conn.isolation_level = None
    c = conn.cursor()
    try:
        c.execute("BEGIN IMMEDIATE")
        balance = c.execute("SELECT points FROM users WHERE telegram_id = ?", (telegram_id,)).fetchone()[0]
        food    = max(0.0, subtotal - sadaqa_sum)          # садаку бонусами не оплачиваем
        spent   = round(max(0.0, min(bonus_wanted, balance, food)), 2)
        total   = round(subtotal + delivery - spent, 2)
        earned  = round(max(0.0, total - sadaqa_sum) * CASHBACK_PCT, 2)
        c.execute("""
            INSERT INTO orders (user_id, username, full_name, timestamp, total_price, fulfillment_type, items_json,
                                bonus_spent, earned, credited)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
        """, (telegram_id, username, full_name, now, total, fulfillment_type, items_json, spent, earned))
        order_id = c.lastrowid
        c.execute("UPDATE users SET points = ROUND(points - ?, 2), orders_count = orders_count + 1 WHERE telegram_id = ?",
                  (spent, telegram_id))
        c.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            c.execute("ROLLBACK")
        raise
    finally:
        conn.close()
    return order_id, total, spent, earned

def drop_order(order_id: int):
    """Заказ не дошёл до группы: удаляем его и возвращаем бонусы."""
    conn = get_conn()
    c = conn.cursor()
    row = c.execute("SELECT user_id, bonus_spent FROM orders WHERE id = ?", (order_id,)).fetchone()
    if row:
        c.execute("DELETE FROM orders WHERE id = ?", (order_id,))
        c.execute("UPDATE users SET points = ROUND(points + ?, 2), orders_count = orders_count - 1 WHERE telegram_id = ?",
                  (row[1], row[0]))
    conn.commit()
    conn.close()

def set_status(order_id: int, new: str, allowed: tuple) -> bool:
    """Меняет статус, только если переход допустим (защита от двойных нажатий)."""
    conn = get_conn()
    c = conn.cursor()
    c.execute(f"UPDATE orders SET status = ? WHERE id = ? AND status IN ({','.join('?' * len(allowed))})",
              (new, order_id, *allowed))
    ok = c.rowcount == 1
    if ok and new == "cancelled":       # возвращаем списанные бонусы
        user_id, spent = c.execute("SELECT user_id, bonus_spent FROM orders WHERE id = ?", (order_id,)).fetchone()
        c.execute("UPDATE users SET points = ROUND(points + ?, 2), orders_count = MAX(0, orders_count - 1) WHERE telegram_id = ?",
                  (spent or 0, user_id))
    conn.commit()
    conn.close()
    return ok

def get_order(order_id: int):
    conn = get_conn()
    row = conn.execute("SELECT status, bonus_spent FROM orders WHERE id = ?", (order_id,)).fetchone()
    conn.close()
    return row

def get_user_orders(telegram_id: int, limit: int = 20):
    conn = get_conn()
    rows = conn.execute("""SELECT id, timestamp, total_price, fulfillment_type, items_json, status, bonus_spent
                           FROM orders WHERE user_id = ? ORDER BY id DESC LIMIT ?""", (telegram_id, limit)).fetchall()
    conn.close()
    result = []
    for oid, ts, total, kind, items, status, spent in rows:
        try:    items = json.loads(items)
        except (TypeError, ValueError): items = {}
        result.append({"id": oid, "time": ts, "total": total, "type": kind, "items": items,
                       "status": status or "new", "bonus": spent or 0})
    return result

def user_lang_of(user: types.User) -> str:
    conn = get_conn()
    row = conn.execute("SELECT lang FROM users WHERE telegram_id = ?", (user.id,)).fetchone()
    conn.close()
    if row and row[0]:
        return row[0]
    return "ru" if (user.language_code or "") in ("ru", "uz", "kk", "ky", "tg", "uk", "be") else "en"

def save_lang(user_id: int, lang: str):
    conn = get_conn()
    conn.execute("UPDATE users SET lang = ? WHERE telegram_id = ?", (lang, user_id))
    conn.commit()
    conn.close()

def credit_order(order_id: int) -> float:
    """Начисляет кэшбэк за выполненный заказ, один раз. Возвращает сумму."""
    conn = get_conn()
    c = conn.cursor()
    c.execute("UPDATE orders SET credited = 1 WHERE id = ? AND credited = 0", (order_id,))
    earned = 0.0
    if c.rowcount:
        user_id, earned = c.execute("SELECT user_id, earned FROM orders WHERE id = ?", (order_id,)).fetchone()
        c.execute("UPDATE users SET points = ROUND(points + ?, 2) WHERE telegram_id = ?", (earned, user_id))
    conn.commit()
    conn.close()
    return earned

def get_user_data(telegram_id: int):
    conn = get_conn()
    c    = conn.cursor()
    c.execute("SELECT points, orders_count, full_name, username FROM users WHERE telegram_id = ?", (telegram_id,))
    row = c.fetchone()
    conn.close()
    if row:
        return {"points": round(row[0], 2), "orders_count": row[1],
                "full_name": row[2], "username": row[3]}
    return {"points": 0, "orders_count": 0, "full_name": "", "username": ""}

# ─── REST API (aiohttp) ────────────────────────────────────────────────────────
def identify(request: web.Request):
    """Кто открыл меню: по подписи Telegram или по ключу из кнопки. -> (id, пользователь Telegram | None)"""
    kind, _, value = request.headers.get("Authorization", "").partition(" ")
    if kind == "tma":
        try:
            data = safe_parse_webapp_init_data(TOKEN, value)
        except ValueError:
            return None, None
        return (data.user.id, data.user) if data.user else (None, None)
    if kind == "key":
        return check_profile_key(value), None
    return None, None

async def api_me(request: web.Request):
    """GET /api/me — имя и бонусы того, кто открыл меню"""
    tg_id, tg_user = identify(request)
    if not tg_id:
        return web.json_response({"error": "unauthorized"}, status=401)
    d = get_user_data(tg_id)
    name = d["full_name"] or (tg_user.first_name if tg_user else "")
    return web.json_response({"id": tg_id, "name": name, "points": d["points"], "orders_count": d["orders_count"]})

async def api_orders(request: web.Request):
    """GET /api/orders — история заказов того, кто открыл меню"""
    tg_id, _ = identify(request)
    if not tg_id:
        return web.json_response({"error": "unauthorized"}, status=401)
    return web.json_response({"orders": get_user_orders(tg_id)})

async def api_order(request: web.Request):
    """POST /api/order — заказ, если меню открыто не кнопкой под чатом"""
    tg_id, u = identify(request)
    if not tg_id or u is None:
        return web.json_response({"error": "unauthorized"}, status=401)
    try:
        data = await request.json()
        user = types.User(id=u.id, is_bot=False, first_name=u.first_name, last_name=u.last_name, username=u.username)
        async def answer(text, **kw):
            try:
                await bot.send_message(u.id, text, **kw)
            except Exception as e:      # клиент мог не запускать бота, заказ при этом принят
                logging.error(f"Не удалось написать клиенту: {e}")
        await process_order(data, user, answer)
    except Exception as e:
        logging.error(f"Ошибка заказа через API: {e}", exc_info=True)
        return web.json_response({"error": "failed"}, status=500)
    return web.json_response({"ok": True})

async def api_health(request: web.Request):
    """GET /api/health  — проверка что сервер живой"""
    return web.json_response({"status": "ok", "time": datetime.now().isoformat()})

def make_api_app():
    app = web.Application(client_max_size=64 * 1024)
    # CORS — разрешаем запросы с GitHub Pages
    @web.middleware
    async def cors_middleware(request, handler):
        if request.method == 'OPTIONS':
            resp = web.Response(status=200)
        else:
            try:
                resp = await handler(request)
            except web.HTTPException as ex:
                resp = ex
        resp.headers['Access-Control-Allow-Origin']  = '*'
        resp.headers['Access-Control-Allow-Methods'] = 'GET, POST, OPTIONS'
        resp.headers['Access-Control-Allow-Headers'] = 'Content-Type, Accept, Authorization'
        return resp
    app.middlewares.append(cors_middleware)
    app.router.add_get('/api/health',              api_health)
    app.router.add_get('/api/me',     api_me)
    app.router.add_get('/api/orders', api_orders)
    app.router.add_post('/api/order', api_order)
    app.router.add_options('/api/orders', lambda r: web.Response(status=200))
    app.router.add_options('/api/me',    lambda r: web.Response(status=200))
    app.router.add_options('/api/order', lambda r: web.Response(status=200))
    app.router.add_options('/api/health',             lambda r: web.Response(status=200))
    return app

# ─── TELEGRAM HANDLERS ────────────────────────────────────────────────────────
def menu_keyboard(user_id: int, lang: str):
    """Кнопка «Открыть меню» под чатом: в ней личный ключ клиента."""
    url = f"{BASE_WEBAPP_URL}?lang={lang}&v={MENU_VERSION}&u={profile_key(user_id)}"
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="🍽 Open Menu" if lang == "en" else "🍽 Открыть меню",
                                  web_app=WebAppInfo(url=url))]],
        resize_keyboard=True, is_persistent=True
    )

LANG_BUTTONS = InlineKeyboardMarkup(inline_keyboard=[[
    InlineKeyboardButton(text="🇷🇺 Русский", callback_data="lang_ru"),
    InlineKeyboardButton(text="🇬🇧 English", callback_data="lang_en"),
]])

@dp.message(CommandStart(), F.chat.type == "private")
async def start_cmd(message: types.Message):
    u = message.from_user
    upsert_user(u.id, u.username or "", u.full_name)
    text = (
        f"<b>Добро пожаловать в YURT, {html.escape(u.first_name)}!</b>\n"
        "Кухня Центральной Азии: плов из казана, лагманы ручной вытяжки, кебабы на углях.\n\n"
        "<b>Welcome to YURT!</b>\n"
        "Central Asian cuisine: qazan plov, hand-pulled lagman, charcoal kebabs.\n\n"
        "Выберите язык · Choose your language"
    )
    try:
        await message.answer_photo(WELCOME_IMAGE, caption=text, parse_mode="HTML", reply_markup=LANG_BUTTONS)
    except Exception as e:
        logging.warning(f"Картинка приветствия не отправилась: {e}")
        await message.answer(text, parse_mode="HTML", reply_markup=LANG_BUTTONS)

@dp.message(Command("language"), F.chat.type == "private")
async def language_cmd(message: types.Message):
    await message.answer("Выберите язык · Choose your language", reply_markup=LANG_BUTTONS)

@dp.callback_query(F.data.startswith("lang_"))
async def process_language(callback: types.CallbackQuery):
    lang = "en" if callback.data == "lang_en" else "ru"
    u = callback.from_user
    upsert_user(u.id, u.username or "", u.full_name)
    save_lang(u.id, lang)
    text = (
        "Tap <b>Open Menu</b> below 👇\n\n"
        "🛵 Delivery or pickup\n"
        "⭐ 5% of every order comes back as bonuses\n"
        "📦 Order status arrives right here in the chat"
        if lang == "en" else
        "Нажмите <b>«Открыть меню»</b> внизу 👇\n\n"
        "🛵 Доставка или самовывоз\n"
        "⭐ 5% с каждого заказа возвращаются бонусами\n"
        "📦 Статус заказа придёт сюда, в чат"
    )
    await callback.answer()
    await bot.send_message(u.id, text, parse_mode="HTML", reply_markup=menu_keyboard(u.id, lang))

@dp.message(Command("menu"), F.chat.type == "private")
async def menu_cmd(message: types.Message):
    u = message.from_user
    upsert_user(u.id, u.username or "", u.full_name)
    lang = user_lang_of(u)
    await message.answer("Tap “Open Menu” below 👇" if lang == "en" else "Нажмите «Открыть меню» внизу 👇",
                         reply_markup=menu_keyboard(u.id, lang))

STATUS_TEXT = {
    "ru": {"new": "🕐 Ждёт подтверждения", "accepted": "👨‍🍳 Готовится", "delivering": "🛵 Передан курьеру",
           "ready": "🛍️ Готов к выдаче", "cancelled": "❌ Отменён"},
    "en": {"new": "🕐 Awaiting confirmation", "accepted": "👨‍🍳 Being prepared", "delivering": "🛵 With the courier",
           "ready": "🛍️ Ready for pickup", "cancelled": "❌ Cancelled"},
}

@dp.message(Command("orders"), F.chat.type == "private")
async def orders_cmd(message: types.Message):
    u = message.from_user
    lang = user_lang_of(u)
    orders = get_user_orders(u.id, 5)
    if not orders:
        await message.answer("You have no orders yet." if lang == "en" else "У вас пока нет заказов.",
                             reply_markup=menu_keyboard(u.id, lang))
        return
    points = get_user_data(u.id)["points"]
    lines = ["<b>Your recent orders</b>" if lang == "en" else "<b>Ваши последние заказы</b>"]
    for o in orders:
        status = ("🤲 " + ("Accepted" if lang == "en" else "Принята")
                  if o["type"] == "sadaqa" and o["status"] == "accepted" else STATUS_TEXT[lang].get(o["status"], ""))
        lines.append(f"№{o['id']} · {o['time'][8:10]}.{o['time'][5:7]} · <b>{money(o['total'])} SAR</b>\n{status}")
    lines.append(f"⭐ {'Bonus balance' if lang == 'en' else 'Баланс бонусов'}: <b>{money(points)} SAR</b>")
    await message.answer("\n\n".join(lines), parse_mode="HTML", reply_markup=menu_keyboard(u.id, lang))

@dp.message(Command("help"), F.chat.type == "private")
async def help_cmd(message: types.Message):
    en = user_lang_of(message.from_user) == "en"
    await message.answer(
        f"{RESTAURANT_ADDRESS}\n🕒 11:00 — 23:00\n📞 +966 55 285 3176\n\n"
        + ("Questions about an order? Message us." if en else "Вопрос по заказу? Напишите нам."),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="💬 Contact Support" if en else "💬 Связаться с поддержкой", url=MANAGER_SUPPORT_URL)],
            [InlineKeyboardButton(text="📍 Open route" if en else "📍 Открыть маршрут", url=RESTAURANT_MAPS_URL)],
            [InlineKeyboardButton(text="⭐ Review us on Google" if en else "⭐ Оставить отзыв в Google", url=GOOGLE_REVIEW_URL)],
        ])
    )

@dp.message(F.web_app_data)
async def handle_webapp_data(message: types.Message):
    try:
        await process_order(json.loads(message.web_app_data.data), message.from_user, message.answer)
    except Exception as e:
        logging.error(f"Ошибка обработки заказа: {e}", exc_info=True)
        await message.answer("Произошла ошибка. Пожалуйста, попробуйте снова.\nSomething went wrong. Please try again.")

async def process_order(data: dict, tg_user: types.User, answer):
        # ── Клиент ──────────────────────────────────────────────────────────
        tg_id        = tg_user.id
        full_name    = tg_user.full_name
        username_str = f"@{tg_user.username}" if tg_user.username else "—"
        tg_link      = f"<a href='tg://user?id={tg_id}'>{html.escape(full_name)}</a>"

        # ── Данные заказа ───────────────────────────────────────────────────
        customer_name  = (data.get('customer_name') or data.get('name') or full_name).strip()
        customer_name  = html.escape(customer_name)
        customer_phone = (data.get('phone_number') or data.get('phone') or '—').strip()
        customer_phone = html.escape(customer_phone)
        customer_addr  = data.get('location')      or data.get('address', '—')
        customer_time  = data.get('pickup_time')   or data.get('time',   'Как можно скорее')
        customer_time  = html.escape(str(customer_time))
        customer_comment = html.escape((data.get('comment') or '').strip())
        fulfillment    = data.get('order_type') or data.get('fulfillment', 'delivery')
        if fulfillment not in ('delivery', 'pickup', 'sadaqa'): fulfillment = 'delivery'
        payment        = data.get('payment', 'cash')
        user_lang      = 'en' if data.get('lang') == 'en' else 'ru'

        subtotal_raw   = data.get('subtotal', 0)
        bonus_spent    = data.get('bonus_spent', 0)
        delivery_fee   = data.get('delivery_fee', 0)
        total_raw      = data.get('total_pay') or data.get('total', 0)

        try:    subtotal_val  = float(str(subtotal_raw).replace(' SAR',''))
        except: subtotal_val  = 0.0
        try:    delivery_val  = float(str(delivery_fee))
        except: delivery_val  = 0.0
        try:    total_val     = float(str(total_raw).replace(' SAR',''))
        except: total_val     = 0.0

        # ── Корзина (приоритет: id-ключи → имена через словарь) ────────────
        cart_by_id  = data.get('cart', {})
        items_list  = data.get('items', [])
        display_cart = {}   # {название: qty}

        if cart_by_id and isinstance(cart_by_id, dict):
            for iid, qty in cart_by_id.items():
                name_ru = MENU_NAMES_RU.get(iid, iid)
                display_cart[name_ru] = qty
        elif items_list:
            for item in items_list:
                display_cart[item.get('name','Блюдо')] = item.get('qty', 1)

        # ── Сохраняем в БД + списываем бонусы ───────────────────────────────
        items_for_db = cart_by_id if cart_by_id else {i.get('name',''): i.get('qty',1) for i in items_list}
        try:    bonus_wanted = float(bonus_spent or 0)
        except (TypeError, ValueError): bonus_wanted = 0.0
        sadaqa_sum = sum(float(i.get('price', 0)) * int(i.get('qty', 1)) for i in items_list
                         if str(i.get('name', '')).startswith('Садака'))
        order_id, total_val, bonus_spent, earned_points = create_order(
            tg_id, subtotal_val, delivery_val, bonus_wanted, sadaqa_sum, fulfillment,
            json.dumps(items_for_db, ensure_ascii=False), tg_user.username or "", full_name
        )

        # ── Формируем сообщение в группу ───────────────────────────────────
        total_qty = sum(display_cart.values())
        prices     = {i.get('name'): i.get('price') for i in items_list}
        if 'k2' in (cart_by_id or {}):      # набор кебабов приходит кодом
            display_cart = {('Набор кебабов · 20 шт' if nm == MENU_NAMES_RU['k2'] else nm): q for nm, q in display_cart.items()}
        def item_line(nm, qty):
            price = prices.get(nm)
            tail  = f" — {money(float(price) * qty)}" if price else ""
            return f"▫️ {html.escape(str(nm))} × <b>{qty}</b>{tail}\n"
        items_text = "".join(item_line(nm, qty) for nm, qty in display_cart.items())

        prep_time = "15-20" if total_qty <= 2 else ("25-30" if total_qty <= 5 else "40-45")
        heavy = any(k in cart_by_id for k in ['k2','sn3','m4']) if cart_by_id else False
        if heavy and total_qty <= 5: prep_time = "35-40"
        load_warn = "⚠️ <b>ВЫСОКАЯ НАГРУЗКА КУХНИ!</b>\n" if (total_qty > 5 or heavy) else ""

        if fulfillment == 'sadaqa':
            pay_label  = "💵 Наличными" if payment == "cash" else "💳 Картой"
            fulf_label = "🤲 САДАКА"
        elif fulfillment == 'pickup':
            pay_label  = "💵 Наличными на кассе" if payment == "cash" else "💳 Картой (Терминал)"
            fulf_label = "🛍️ САМОВЫВОЗ"
        else:
            pay_label  = "💵 Наличными курьеру" if payment == "cash" else "💳 Картой курьеру"
            fulf_label = "🛵 ДОСТАВКА"

        comment_block = f"💬 <b>Комментарий:</b> <u>{customer_comment}</u>\n\n" if customer_comment else ""
        bonus_block    = f"🎁 Списано бонусов: −{money(bonus_spent)} SAR\n" if bonus_spent else ""
        delivery_block = f"Доставка: {money(delivery_val)} SAR\n" if delivery_val > 0 else ""

        kitchen_block = "" if fulfillment == 'sadaqa' else f"👨‍🍳 <b>Время готовки:</b> <b>{prep_time} мин</b>\n{load_warn}\n"
        where_block = ""
        if fulfillment == 'delivery':
            where_block = f"📍 {html.escape(str(customer_addr))}\n"
        elif fulfillment == 'pickup':
            where_block = f"⏱ Заберёт: <b>{customer_time}</b>\n"
        report = (
            f"🔔 <b>ЗАКАЗ №{order_id}</b> · <b>{fulf_label}</b>\n\n"
            f"👤 {customer_name} · {tg_link} ({username_str})\n"
            f"📞 <code>{customer_phone}</code>\n"
            f"{where_block}"
            f"{pay_label}\n"
            f"🌐 Язык клиента: {user_lang.upper()}\n\n"
            f"{comment_block}"
            f"<b>Состав</b>\n{items_text}\n"
            f"{kitchen_block}"
            f"───────────────\n"
            f"Сумма: {money(subtotal_val)} SAR\n"
            f"{delivery_block}"
            f"{bonus_block}"
            f"💰 <b>К ОПЛАТЕ: {money(total_val)} SAR</b>\n"
            + (f"⭐ Бонусы клиенту после выполнения: +{money(earned_points)} SAR" if earned_points else "")
        )

        btns = [[InlineKeyboardButton(
            text="👨‍🍳 Принять в работу",
            callback_data=f"status_accept_{tg_id}_{user_lang}_{fulfillment}_{order_id}"
        )], [InlineKeyboardButton(
            text="❌ Отменить", callback_data=f"status_askcancel_{tg_id}_{user_lang}_{fulfillment}_{order_id}"
        )]]
        if fulfillment == 'delivery' and customer_addr and "http" in customer_addr:
            btns.insert(0, [InlineKeyboardButton(text="📍 Маршрут в картах", url=customer_addr)])

        try:
            await bot.send_message(
                chat_id=ORDERS_GROUP_ID, text=report,
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=btns)
            )
        except Exception:
            drop_order(order_id)
            raise

        # ── Садака: своё подтверждение ──────────────────────────────────────
        if fulfillment == 'sadaqa':
            en = user_lang == 'en'
            await answer(
                f"🤲 <b>Thank you, {customer_name}!</b>\n\nYour sadaqa request ({total_val:.0f} SAR) has been received. Our team will contact you with the details."
                if en else
                f"🤲 <b>Спасибо, {customer_name}!</b>\n\nВаша заявка на садаку ({total_val:.0f} SAR) принята. Наш сотрудник свяжется с вами и уточнит детали.",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
                    text="💬 Contact Support" if en else "💬 Связаться с поддержкой", url=MANAGER_SUPPORT_URL)]])
            )
            return

        # ── Подтверждение клиенту ───────────────────────────────────────────
        en_bonus = f"🎁 Bonus points used: <b>{money(bonus_spent)} SAR</b>\n" if bonus_spent else ""
        ru_bonus = f"🎁 Списано бонусов: <b>{money(bonus_spent)} SAR</b>\n" if bonus_spent else ""
        if user_lang == 'en':
            ok_text = (
                f"✨ <b>Thank you, {customer_name}!</b>\n\n"
                f"Order <b>№{order_id}</b> has been received.\n"
                f"{'🛍️ Pickup' if fulfillment == 'pickup' else '🛵 Delivery'} · <b>{money(total_val)} SAR</b>\n"
                f"We will message you here when it is accepted.\n\n"
                f"{en_bonus}⭐ You will earn <b>{money(earned_points)} SAR</b> in bonus points once the order is completed."
            )
            sup_btn = "💬 Contact Support"
        else:
            ok_text = (
                f"✨ <b>Спасибо, {customer_name}!</b>\n\n"
                f"Заказ <b>№{order_id}</b> получен.\n"
                f"{'🛍️ Самовывоз' if fulfillment == 'pickup' else '🛵 Доставка'} · <b>{money(total_val)} SAR</b>\n"
                f"Напишем сюда, как только его примут.\n\n"
                f"{ru_bonus}⭐ После выполнения заказа вам начислится <b>{money(earned_points)} SAR</b> бонусов."
            )
            sup_btn = "💬 Связаться с поддержкой"

        await answer(
            ok_text, parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=sup_btn, url=MANAGER_SUPPORT_URL)
            ]])
        )


@dp.callback_query(F.data.startswith("status_"))
async def handle_status(callback: types.CallbackQuery):
    # status_{действие}_{клиент}_{язык}_{тип}_{номер заказа}
    parts       = callback.data.split("_")
    action      = parts[1]
    client_id   = int(parts[2])
    en          = len(parts) > 3 and parts[3] == 'en'
    fulfillment = parts[4] if len(parts) > 4 else 'delivery'
    order_id    = int(parts[5]) if len(parts) > 5 else None
    manager     = html.escape(callback.from_user.first_name)
    msg         = callback.message
    text        = msg.html_text
    tail        = "_".join(parts[2:])
    num         = f" №{order_id}" if order_id else ""

    def btn(label, act): return InlineKeyboardButton(text=label, callback_data=f"status_{act}_{tail}")

    maps_row = []
    for row in (msg.reply_markup.inline_keyboard if msg.reply_markup else []):
        maps_row += [[b] for b in row if b.url and "maps" in b.url]

    def keyboard(status):
        """Кнопки под заказом для его текущего статуса."""
        rows = list(maps_row)
        if status == "new":
            rows.append([btn("👨‍🍳 Принять в работу", "accept")])
        elif status == "accepted" and fulfillment != 'sadaqa':
            rows.append([btn("🛍️ Готов к выдаче", "ready") if fulfillment == 'pickup' else btn("🛵 Передать курьеру", "delivery")])
        if order_id and status in ("new", "accepted"):
            rows.append([btn("❌ Отменить", "askcancel")])
        return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None

    async def edit(note, status):
        stamp = datetime.now().strftime("%H:%M")
        await msg.edit_text(f"{text}\n\n{note} · {stamp}", parse_mode="HTML", reply_markup=keyboard(status))

    async def tell_client(message_text, rows=None):
        try:
            await bot.send_message(client_id, message_text, parse_mode="HTML",
                                   reply_markup=InlineKeyboardMarkup(inline_keyboard=rows) if rows else None)
        except Exception as e:
            logging.error(f"Не удалось уведомить клиента: {e}")

    # Отмена спрашивает подтверждение: промахнуться легко, а клиент сразу получит сообщение
    if action in ("askcancel", "keep"):
        current = (get_order(order_id) or ("new",))[0]
        if action == "askcancel" and current in ("new", "accepted"):
            markup = InlineKeyboardMarkup(inline_keyboard=[*maps_row, [btn("Да, отменить заказ", "cancel")], [btn("← Назад", "keep")]])
        else:
            markup = keyboard(current)
        await msg.edit_reply_markup(reply_markup=markup)
        await callback.answer()
        return

    steps = {"accept": ("accepted", ("new",)), "delivery": ("delivering", ("accepted",)),
             "ready": ("ready", ("accepted",)), "cancel": ("cancelled", ("new", "accepted"))}
    if action not in steps:
        await callback.answer()
        return
    new_status, allowed = steps[action]
    if order_id and not set_status(order_id, new_status, allowed):
        order = get_order(order_id)
        await callback.answer("Статус уже изменён: " + STATUS_TEXT["ru"].get(order[0] if order else "", "заказ не найден"),
                              show_alert=True)
        return

    review_row = [InlineKeyboardButton(text="⭐ Review us on Google" if en else "⭐ Оставить отзыв в Google", url=GOOGLE_REVIEW_URL)]
    support_row = [InlineKeyboardButton(text="💬 Contact Support" if en else "💬 Связаться с поддержкой", url=MANAGER_SUPPORT_URL)]
    credit_line = ""
    if action in ("delivery", "ready") and order_id:
        earned = credit_order(order_id)
        if earned:
            credit_line = (f"\n\n⭐ You earned <b>{money(earned)} SAR</b> in bonuses." if en
                           else f"\n\n⭐ Вам начислено <b>{money(earned)} SAR</b> бонусов.")

    await callback.answer()
    if action == "accept" and fulfillment == 'sadaqa':
        await edit(f"🤲 <b>Заявку принял(а) {manager}</b>", new_status)
        await tell_client(f"🤲 <b>Your sadaqa request{num} has been accepted.</b>\nWe will contact you shortly." if en else
                          f"🤲 <b>Ваша заявка на садаку{num} принята.</b>\nМы скоро свяжемся с вами.")
    elif action == "accept":
        await edit(f"👨‍🍳 <b>Принял(а) {manager}</b>", new_status)
        await tell_client(f"👨‍🍳 <b>Order{num} accepted</b>\nThe kitchen is already cooking it." if en else
                          f"👨‍🍳 <b>Заказ{num} принят</b>\nУже готовим его на кухне.")
    elif action == "delivery":
        await edit(f"🛵 <b>Передан курьеру</b>, {manager}", new_status)
        await tell_client((f"🛵 <b>Order{num} is on its way</b>\nThe courier is heading to your address." if en else
                           f"🛵 <b>Заказ{num} в пути</b>\nКурьер уже едет к вам.") + credit_line, [review_row])
    elif action == "ready":
        await edit(f"✅ <b>Готов к выдаче</b>, {manager}", new_status)
        await tell_client((f"🛍️ <b>Order{num} is ready for pickup</b>\n{RESTAURANT_ADDRESS}" if en else
                           f"🛍️ <b>Заказ{num} готов, можно забирать</b>\n{RESTAURANT_ADDRESS}") + credit_line,
                          [[InlineKeyboardButton(text="📍 Open route" if en else "📍 Открыть маршрут", url=RESTAURANT_MAPS_URL)], review_row])
    elif action == "cancel":
        spent = (get_order(order_id) or (None, 0))[1] or 0
        await edit(f"❌ <b>ОТМЕНЁН</b>, {manager}" + (f"\n🎁 Клиенту возвращено бонусов: {money(spent)} SAR" if spent else ""), new_status)
        back = ""
        if spent:
            back = (f"\n🎁 {money(spent)} SAR in bonuses returned to your balance." if en
                    else f"\n🎁 Бонусы вернулись на баланс: {money(spent)} SAR.")
        await tell_client((f"❌ <b>Order{num} has been cancelled</b>\nIf you have questions, message us." if en else
                           f"❌ <b>Заказ{num} отменён</b>\nЕсли есть вопросы, напишите нам.") + back, [support_row])

@dp.message(Command("stats"))
async def show_stats(message: types.Message):
    if message.chat.id != ORDERS_GROUP_ID:
        return

    args   = message.text.split()
    period = "week" if len(args) > 1 and args[1].lower() in ["week","неделя"] else "day"

    try:
        conn = get_conn(); c = conn.cursor(); now = datetime.now()
        if period == "day":
            filt   = f"{now.strftime('%Y-%m-%d')}%"
            title  = "за сегодня"
            c.execute("SELECT COUNT(*), SUM(total_price), MAX(timestamp) FROM orders WHERE status != 'cancelled' AND timestamp LIKE ?", (filt,))
        else:
            since  = (now - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
            title  = "за последние 7 дней"
            c.execute("SELECT COUNT(*), SUM(total_price), MAX(timestamp) FROM orders WHERE status != 'cancelled' AND timestamp >= ?", (since,))

        count, total_sum, last_ts = c.fetchone()
        if not count:
            await message.reply(f"📊 <b>Статистика {title}</b>\n\nЗаказов пока нет.", parse_mode="HTML")
            conn.close(); return

        total_sum = total_sum or 0
        avg       = total_sum / count

        # Последний заказ
        last_str = "—"
        if last_ts:
            diff = now - datetime.strptime(last_ts, "%Y-%m-%d %H:%M:%S")
            m    = int(diff.total_seconds() // 60)
            last_str = f"{m} мин назад" if m < 60 else f"{m//60} ч {m%60} мин назад"

        # Топ блюд
        if period == "day":
            c.execute("SELECT items_json FROM orders WHERE status != 'cancelled' AND timestamp LIKE ?", (filt,))
        else:
            c.execute("SELECT items_json FROM orders WHERE status != 'cancelled' AND timestamp >= ?", (since,))

        dish_counts = {}
        for (ij,) in c.fetchall():
            try:
                for iid, qty in json.loads(ij).items():
                    nm = MENU_NAMES_RU.get(iid, iid)
                    dish_counts[nm] = dish_counts.get(nm, 0) + qty
            except: pass

        top = sorted(dish_counts.items(), key=lambda x: x[1], reverse=True)[:3]
        top_text = "".join(f"{i+1}. {nm} — {qty} шт\n" for i,(nm,qty) in enumerate(top)) or "Нет данных\n"

        # Топ клиентов
        c.execute("""
            SELECT full_name, COUNT(*) as cnt, SUM(total_price) as rev
            FROM orders WHERE status != 'cancelled' AND """ + ("timestamp LIKE ?" if period=="day" else "timestamp >= ?") + """
            GROUP BY user_id ORDER BY cnt DESC LIMIT 3
        """, (filt if period=="day" else since,))
        top_clients = c.fetchall()
        clients_text = "".join(f"• {fn or '—'}: {cnt} заказ(ов) / {rev:.0f} SAR\n"
                               for fn,cnt,rev in top_clients) or "Нет данных\n"
        conn.close()

        report = (
            f"📊 <b>Статистика {title}</b>\n\n"
            f"🛒 <b>Заказов:</b> {count}\n"
            f"💰 <b>Выручка:</b> {total_sum:.0f} SAR\n"
            f"🧾 <b>Средний чек:</b> {avg:.0f} SAR\n"
            f"⏳ <b>Последний заказ:</b> {last_str}\n\n"
            f"🏆 <b>Топ блюд:</b>\n{top_text}\n"
            f"👥 <b>Активные клиенты:</b>\n{clients_text}"
        )
        await message.reply(report, parse_mode="HTML")

    except Exception as e:
        logging.error(f"Ошибка статистики: {e}", exc_info=True)
        await message.reply("Не удалось загрузить статистику.")

@dp.message(F.chat.type == "private")
async def any_message(message: types.Message):
    """Клиент просто написал боту: не молчим, а подсказываем, куда идти."""
    u = message.from_user
    upsert_user(u.id, u.username or "", u.full_name)
    lang = user_lang_of(u)
    en = lang == "en"
    await message.answer("To order, tap “Open Menu” below 👇" if en else "Чтобы сделать заказ, нажмите «Открыть меню» внизу 👇",
                         reply_markup=menu_keyboard(u.id, lang))
    await message.answer("For questions, message our team:" if en else "По вопросам напишите нашему сотруднику:",
                         reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
                             text="💬 Contact Support" if en else "💬 Связаться с поддержкой", url=MANAGER_SUPPORT_URL)]]))

async def setup_commands():
    scope = BotCommandScopeAllPrivateChats()
    en = [("menu", "Open the menu"), ("orders", "My orders and bonuses"), ("help", "Address, hours, contacts"), ("language", "Change language")]
    ru = [("menu", "Открыть меню"), ("orders", "Мои заказы и бонусы"), ("help", "Адрес, часы, контакты"), ("language", "Сменить язык")]
    try:
        await bot.set_my_commands([BotCommand(command=c, description=d) for c, d in en], scope=scope)
        await bot.set_my_commands([BotCommand(command=c, description=d) for c, d in ru], scope=scope, language_code="ru")
    except Exception as e:
        logging.warning(f"Команды не обновились: {e}")

# ─── ЗАПУСК ───────────────────────────────────────────────────────────────────
async def main():
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s [%(levelname)s] %(message)s")
    init_db()

    # Запускаем API-сервер параллельно с ботом
    api_app    = make_api_app()
    runner     = web.AppRunner(api_app)
    await runner.setup()
    site       = web.TCPSite(runner, '127.0.0.1', API_PORT)
    await site.start()
    logging.info(f"API-сервер запущен на порту {API_PORT}")

    await setup_commands()

    while True:
        try:
            logging.info("Бот запускается...")
            await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
            break   # штатная остановка (перезапуск службы), а не сбой
        except Exception as e:
            logging.error(f"Сбой: {e}. Рестарт через 5 сек...")
            await asyncio.sleep(5)

if __name__ == "__main__":
    asyncio.run(main())