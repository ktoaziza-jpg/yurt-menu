"""Отчётность, база гостей и рассылки. Доступ: только люди из REPORT_USERS (/etc/yurt-bot.env)."""
import asyncio
import html
import io
import json
import logging
import os
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta

from aiogram import F, Router, types
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (BotCommand, BotCommandScopeChat, BufferedInputFile, InlineKeyboardButton as Btn,
                           InlineKeyboardMarkup as Kb, WebAppInfo)
from aiohttp import web

REPORT_START  = "2027-01-01"    # с этого дня заказы попадают в отчёт
REPORT_PAGE   = "report.html?v=1"
SLEEP_DAYS    = 30              # «давно не заказывали»
REGULAR_FROM  = 3               # «постоянные»: от стольких заказов
WEEKDAYS      = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
KIND          = {"delivery": "Доставка", "pickup": "Самовывоз", "sadaqa": "Садака"}
STATUS        = {"new": "Ждёт", "accepted": "Готовится", "delivering": "Передан курьеру", "ready": "Готов", "cancelled": "Отменён"}
LANG          = {"ru": "Русский", "en": "English", "ar": "العربية"}

router = Router()
B = None                        # модуль bot.py: база, бот, настройки

# ─── БАЗА ─────────────────────────────────────────────────────────────────────
def migrate():
    conn = B.get_conn()
    def add(table, cols):
        have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        for col, decl in cols:
            if col not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
    add("orders", [("contact_name", "TEXT"), ("phone", "TEXT"), ("payment", "TEXT"), ("subtotal", "REAL"),
                   ("delivery_fee", "REAL"), ("details", "TEXT"), ("is_test", "INTEGER DEFAULT 0"), ("order_lang", "TEXT")])
    add("users", [("is_test", "INTEGER DEFAULT 0"), ("news", "TEXT"), ("news_at", "TEXT"),
                  ("news_asked", "INTEGER DEFAULT 0"), ("blocked", "INTEGER DEFAULT 0")])
    conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("""CREATE TABLE IF NOT EXISTS broadcasts (id INTEGER PRIMARY KEY AUTOINCREMENT, created TEXT, author INTEGER,
                    audience TEXT, total INTEGER, sent INTEGER DEFAULT 0, failed INTEGER DEFAULT 0)""")
    conn.execute("CREATE INDEX IF NOT EXISTS orders_time ON orders (timestamp)")
    conn.commit()
    conn.close()

def run(sql, args=()):
    conn = B.get_conn()
    try:
        cur = conn.execute(sql, args)
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()

def rows(sql, args=()):
    conn = B.get_conn()
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()

def is_test_user(user_id: int) -> bool:
    r = rows("SELECT is_test FROM users WHERE telegram_id = ?", (user_id,))
    return bool(r and r[0][0])

def save_details(order_id, name, phone, payment, subtotal, delivery, items, lang, test):
    run("""UPDATE orders SET contact_name=?, phone=?, payment=?, subtotal=?, delivery_fee=?, details=?, order_lang=?, is_test=? WHERE id=?""",
        (name, phone, payment, subtotal, delivery, json.dumps(items, ensure_ascii=False), lang, int(test), order_id))

# ─── ДОСТУП ───────────────────────────────────────────────────────────────────
def allowed():
    """REPORT_USERS=123456,username1,username2 -> (номера Telegram, имена). Пусто — доступа нет ни у кого."""
    items = [x.strip().lstrip("@").lower() for x in os.environ.get("REPORT_USERS", "").split(",") if x.strip()]
    return {int(x) for x in items if x.isdigit()}, {x for x in items if not x.isdigit()}

def staff_ids() -> set:
    """Кто уже подтверждён: заданные номером и те, чьё имя привязано к номеру."""
    ids, names = allowed()
    return ids | {int(v) for k, v in rows("SELECT key, value FROM meta WHERE key LIKE 'staff:%'") if k[6:] in names}

async def is_admin(user) -> bool:
    """Имя в Telegram можно сменить и отдать другому, поэтому при первом входе привязываем его к номеру."""
    if user.id in staff_ids():
        return True
    name = (user.username or "").lower()
    if name not in allowed()[1] or not run("INSERT OR IGNORE INTO meta VALUES (?, ?)", (f"staff:{name}", str(user.id))):
        return False
    logging.info(f"Доступ к отчёту привязан: {name}")
    await set_staff_commands(user.id)
    return True

async def deny(message):
    await message.answer("Этот раздел открыт только руководству ресторана.")

# ─── РАСЧЁТ ОТЧЁТА (один на всё: страница, Excel и сообщения) ──────────────────
def dish_name(key: str) -> str:
    if key == "k2":
        return "Набор кебабов · 20 шт"
    key = B.MENU_NAMES_RU.get(key, key)
    return key[:key.rindex(" (")] if key.endswith(")") and " (" in key and not key.startswith("Карак") else key

def order_items(items_json, details):
    """[(блюдо, количество, сумма)] — вариант начинки или соуса не делит блюдо на два."""
    try:
        found = json.loads(details) if details else []
        if found:
            return [(dish_name(str(i["name"])), int(i["qty"]), float(i.get("price") or 0) * int(i["qty"])) for i in found]
        return [(dish_name(k), int(q), 0.0) for k, q in json.loads(items_json or "{}").items()]
    except (TypeError, ValueError, KeyError, AttributeError):
        return []

def clamp(d_from: str, d_to: str):
    a, b = date.fromisoformat(d_from), date.fromisoformat(d_to)
    return max(a.isoformat(), REPORT_START), b.isoformat()

def _orders(d_from, d_to):
    return rows("""SELECT o.id, o.user_id, o.timestamp, o.total_price, o.fulfillment_type, o.items_json, o.details,
                          COALESCE(o.status,'new'), COALESCE(o.bonus_spent,0), COALESCE(o.payment,''), COALESCE(o.order_lang,''),
                          COALESCE(o.contact_name, o.full_name, ''), COALESCE(o.phone,'')
                   FROM orders o WHERE o.is_test = 0 AND o.timestamp >= ? AND o.timestamp < ? ORDER BY o.timestamp, o.id""",
                (d_from, (date.fromisoformat(d_to) + timedelta(days=1)).isoformat()))

def kpis(orders, first_order):
    done   = [o for o in orders if o[7] != "cancelled"]
    food   = [o for o in done if o[4] != "sadaqa"]
    sadaqa = [o for o in done if o[4] == "sadaqa"]
    people = {o[1] for o in food}
    ids    = {o[0] for o in food}
    new    = {u for u in people if first_order.get(u) in ids}
    total  = sum(o[3] or 0 for o in food)
    return {"orders": len(food), "revenue": round(total, 2), "avg": round(total / len(food), 2) if food else 0,
            "customers": len(people), "new": len(new), "returning": len(people - new),
            "cancelled": len(orders) - len(done), "bonus": round(sum(o[8] for o in food), 2),
            "delivery": sum(o[4] == "delivery" for o in food), "pickup": sum(o[4] == "pickup" for o in food),
            "cash": sum(o[9] == "cash" for o in food), "card": sum(o[9] == "card" for o in food),
            "sadaqa": len(sadaqa), "sadaqa_sum": round(sum(o[3] or 0 for o in sadaqa), 2)}

def customers():
    """База гостей: все, кто запускал бота, кроме тестовых."""
    stats = defaultdict(lambda: {"n": 0, "sum": 0.0, "first": "", "last": "", "phone": "", "name": "", "dish": Counter(), "hour": Counter()})
    for o in _orders(REPORT_START, "2999-01-01"):
        if o[7] == "cancelled":
            continue
        s = stats[o[1]]
        s["phone"], s["name"] = o[12] or s["phone"], o[11] or s["name"]
        if o[4] == "sadaqa":
            continue
        s["n"] += 1; s["sum"] += o[3] or 0
        s["first"], s["last"] = s["first"] or o[2], o[2]
        s["hour"][int(o[2][11:13])] += 1
        for name, qty, _ in order_items(o[5], o[6]):
            s["dish"][name] += qty
    today, result = datetime.now(), []
    for uid, username, full_name, lang, seen, news, blocked, points in rows(
            "SELECT telegram_id, username, full_name, lang, first_seen, news, blocked, points FROM users WHERE COALESCE(is_test,0) = 0"):
        s = stats[uid]
        ago = (today - datetime.strptime(s["last"], "%Y-%m-%d %H:%M:%S")).days if s["last"] else None
        group = ("start" if not s["n"] else "sleep" if ago >= SLEEP_DAYS else "regular" if s["n"] >= REGULAR_FROM
                 else "repeat" if s["n"] > 1 else "one")
        result.append({"id": uid, "name": html.unescape(s["name"]) or full_name or "Без имени", "username": username or "",
                       "phone": html.unescape(s["phone"]), "lang": lang or "", "orders": s["n"], "sum": round(s["sum"], 2),
                       "avg": round(s["sum"] / s["n"], 2) if s["n"] else 0, "first": s["first"][:10], "last": s["last"][:16],
                       "ago": ago, "dish": s["dish"].most_common(1)[0][0] if s["dish"] else "",
                       "hour": s["hour"].most_common(1)[0][0] if s["hour"] else None, "since": (seen or "")[:10],
                       "news": news or "", "blocked": bool(blocked), "points": points or 0, "group": group})
    return sorted(result, key=lambda c: (-c["sum"], -c["orders"], c["name"]))

def build_report(d_from: str, d_to: str, people=True):
    d_from, d_to = clamp(d_from, d_to)
    if d_to < d_from:
        return {"from": d_from, "to": d_to, "start": REPORT_START, "empty": True,
                "customers": customers() if people else [], "kpi": kpis([], {}), "prev": None}
    first = dict(rows("""SELECT user_id, MIN(id) FROM orders WHERE is_test = 0 AND COALESCE(status,'') != 'cancelled'
                         AND fulfillment_type != 'sadaqa' AND timestamp >= ? GROUP BY user_id""", (REPORT_START,)))
    orders = _orders(d_from, d_to)
    span   = (date.fromisoformat(d_to) - date.fromisoformat(d_from)).days + 1
    p_to   = (date.fromisoformat(d_from) - timedelta(days=1)).isoformat()
    p_from = (date.fromisoformat(d_from) - timedelta(days=span)).isoformat()
    prev   = kpis(_orders(p_from, p_to), first) if p_from >= REPORT_START else None   # сравнение только с полным периодом

    food = [o for o in orders if o[7] != "cancelled" and o[4] != "sadaqa"]
    days = {(date.fromisoformat(d_from) + timedelta(days=i)).isoformat(): [0, 0.0] for i in range(span)}
    heat, dishes, langs = [[0] * 24 for _ in range(7)], {}, Counter()
    for o in food:
        d = days[o[2][:10]]; d[0] += 1; d[1] += o[3] or 0
        heat[date.fromisoformat(o[2][:10]).weekday()][int(o[2][11:13])] += 1
        langs[o[10] or "ru"] += 1
        for name, qty, total in order_items(o[5], o[6]):
            x = dishes.setdefault(name, [0, 0.0, 0]); x[0] += qty; x[1] += total; x[2] += 1
    return {
        "from": d_from, "to": d_to, "start": REPORT_START, "empty": False, "kpi": kpis(orders, first), "prev": prev,
        "days": [{"d": d, "orders": n, "sum": round(s, 2)} for d, (n, s) in days.items()], "heat": heat,
        "dishes": [{"name": k, "qty": v[0], "sum": round(v[1], 2), "orders": v[2]} for k, v in sorted(dishes.items(), key=lambda x: (-x[1][0], -x[1][1]))],
        "langs": dict(langs), "customers": customers() if people else [],
        "orders": [{"id": o[0], "uid": o[1], "time": o[2][:16], "sum": o[3], "kind": o[4], "status": o[7], "name": html.unescape(o[11]),
                    "items": [[n, q] for n, q, _ in order_items(o[5], o[6])]} for o in reversed(orders)][:300],
    }

def peak(heat):
    """Самые частые день и час: [(день, час, заказов)]"""
    cells = sorted(((heat[d][h], d, h) for d in range(7) for h in range(24) if heat[d][h]), key=lambda x: (-x[0], x[1], x[2]))
    return [(WEEKDAYS[d], h, n) for n, d, h in cells[:3]]

def peak_hours(heat):
    hours = sorted(((sum(heat[d][h] for d in range(7)), h) for h in range(24)), key=lambda x: (-x[0], x[1]))
    return [(h, n) for n, h in hours if n][:3]

def sar(v): return f"{v:,.0f}".replace(",", " ") + " SAR"

def delta(now, before):
    if not before:
        return ""
    pct = round((now - before) / before * 100)
    return f" ({'+' if pct > 0 else ''}{pct}% к прошлому)" if pct else " (как раньше)"

def text_report(title, r):
    k, p = r["kpi"], r["prev"] or {}
    if not k["orders"]:
        return f"📊 <b>{title}</b>\n\nЗаказов не было."
    lines = [f"📊 <b>{title}</b>", "",
             f"🛒 Заказов: <b>{k['orders']}</b>{delta(k['orders'], p.get('orders'))}",
             f"💰 Сумма: <b>{sar(k['revenue'])}</b>{delta(k['revenue'], p.get('revenue'))}",
             f"🧾 Средний чек: <b>{sar(k['avg'])}</b>",
             f"👥 Гостей: <b>{k['customers']}</b>, из них новых: <b>{k['new']}</b>",
             f"🛵 Доставка: {k['delivery']} · 🛍️ Самовывоз: {k['pickup']}"]
    if k["cancelled"]:
        lines.append(f"❌ Отменено: {k['cancelled']}")
    if k["sadaqa"]:
        lines.append(f"🤲 Садака: {k['sadaqa']} на {sar(k['sadaqa_sum'])}")
    if r["dishes"]:
        lines += ["", "<b>Чаще всего заказывали</b>"] + [f"{i}. {html.escape(d['name'])} — {d['qty']} шт" for i, d in enumerate(r["dishes"][:5], 1)]
    hours = peak_hours(r["heat"])
    if hours:
        lines += ["", "🕒 Самые частые часы: " + ", ".join(f"{h}:00–{(h + 1) % 24}:00 ({n})" for h, n in hours)]
    return "\n".join(lines)

# ─── EXCEL ────────────────────────────────────────────────────────────────────
GROUPS = {"start": "Ещё не заказывал", "one": "1 заказ", "repeat": "Повторный", "regular": "Постоянный", "sleep": f"Не заказывал {SLEEP_DAYS}+ дней"}
NEWS   = {"yes": "Да", "no": "Нет", "": "Не ответил"}

def build_xlsx(r) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    wb = Workbook(); wb.remove(wb.active)
    def safe(v):        # имя вида «=СУММ()» не должно стать формулой
        return "'" + v if isinstance(v, str) and v.startswith("=") else v
    def sheet(title, head, data, widths, formats=None):
        ws = wb.create_sheet(title); ws.append(head)
        for row in data: ws.append([safe(v) for v in row])
        for i, w in enumerate(widths, 1): ws.column_dimensions[get_column_letter(i)].width = w
        for c in ws[1]:
            c.font = Font(bold=True, color="FFFFFF"); c.fill = PatternFill("solid", fgColor="6A1B29"); c.alignment = Alignment(vertical="center", wrap_text=True)
        for col, f in (formats or {}).items():
            for c in ws[get_column_letter(col)][1:]: c.number_format = f
        ws.freeze_panes = "A2"
        if data: ws.auto_filter.ref = ws.dimensions
        return ws
    k = r["kpi"]
    sheet("Сводка", ["Показатель", "Значение"], [
        ["Период", f"{r['from']} — {r['to']}"], ["Заказов", k["orders"]], ["Сумма, SAR", k["revenue"]], ["Средний чек, SAR", k["avg"]],
        ["Гостей", k["customers"]], ["Новых гостей", k["new"]], ["Вернувшихся гостей", k["returning"]], ["Доставка", k["delivery"]],
        ["Самовывоз", k["pickup"]], ["Наличные", k["cash"]], ["Карта", k["card"]], ["Отменено", k["cancelled"]],
        ["Списано бонусов, SAR", k["bonus"]], ["Садака, заявок", k["sadaqa"]], ["Садака, SAR", k["sadaqa_sum"]]], [28, 26])
    sheet("По дням", ["Дата", "День", "Заказов", "Сумма, SAR"],
          [[date.fromisoformat(d["d"]), WEEKDAYS[date.fromisoformat(d["d"]).weekday()], d["orders"], d["sum"]] for d in r.get("days", [])], [13, 8, 11, 14], {1: "DD.MM.YYYY", 4: "#,##0.00"})
    heat = r.get("heat") or [[0] * 24 for _ in range(7)]
    sheet("По часам", ["Час"] + WEEKDAYS + ["Всего"], [[f"{h:02d}:00"] + [heat[d][h] for d in range(7)] + [sum(heat[d][h] for d in range(7))] for h in range(24)], [9] + [7] * 7 + [9])
    sheet("Блюда", ["Блюдо", "Штук", "В заказах", "Сумма, SAR"], [[d["name"], d["qty"], d["orders"], d["sum"]] for d in r.get("dishes", [])], [38, 9, 12, 14], {4: "#,##0.00"})
    sheet("Гости", ["Имя", "Телефон", "Telegram", "Язык", "Группа", "Заказов", "Сумма, SAR", "Средний чек", "Первый заказ", "Последний заказ", "Любимое блюдо", "Обычно в", "Рассылка", "Бонусы"],
          [[c["name"], c["phone"], "@" + c["username"] if c["username"] else "", LANG.get(c["lang"], ""), GROUPS[c["group"]], c["orders"], c["sum"], c["avg"],
            c["first"], c["last"], c["dish"], f"{c['hour']}:00" if c["hour"] is not None else "", "Заблокировал бота" if c["blocked"] else NEWS[c["news"]], c["points"]] for c in r["customers"]],
          [22, 19, 18, 11, 22, 10, 13, 13, 14, 17, 28, 10, 18, 10], {7: "#,##0.00", 8: "#,##0.00"})
    sheet("Заказы", ["№", "Дата и время", "Гость", "Тип", "Статус", "Сумма, SAR", "Состав"],
          [[o["id"], o["time"], o["name"], KIND.get(o["kind"], o["kind"]), STATUS.get(o["status"], o["status"]), o["sum"], ", ".join(f"{n} × {q}" for n, q in o["items"])] for o in r.get("orders", [])],
          [7, 17, 22, 12, 17, 13, 70], {6: "#,##0.00"})
    out = io.BytesIO(); wb.save(out)
    return out.getvalue()

# ─── API СТРАНИЦЫ ОТЧЁТА ──────────────────────────────────────────────────────
async def api_guard(request):
    """Только подпись самого Telegram (ключ из кнопки меню сюда не подходит) и только свежая."""
    tg_id, user = B.identify(request)
    if not tg_id or user is None:
        return None
    try:
        auth = B.safe_parse_webapp_init_data(B.TOKEN, request.headers["Authorization"].partition(" ")[2]).auth_date
        if time.time() - auth.timestamp() > 86400:
            return None
    except Exception:
        return None
    return tg_id if await is_admin(user) else None

def period(request):
    today = date.today().isoformat()
    a, b = request.query.get("from") or REPORT_START, request.query.get("to") or today
    date.fromisoformat(a); date.fromisoformat(b)
    return a, min(b, today) if today >= REPORT_START else b

async def api_report(request):
    if not await api_guard(request):
        return web.json_response({"error": "forbidden"}, status=403)
    try:
        a, b = period(request)
    except ValueError:
        return web.json_response({"error": "bad period"}, status=400)
    return web.json_response(await asyncio.to_thread(build_report, a, b))

async def api_export(request):
    admin = await api_guard(request)
    if not admin:
        return web.json_response({"error": "forbidden"}, status=403)
    try:
        a, b = period(request)
        r = await asyncio.to_thread(build_report, a, b)
        data = await asyncio.to_thread(build_xlsx, r)
        await B.bot.send_document(admin, BufferedInputFile(data, f"YURT_{r['from']}_{r['to']}.xlsx"),
                                  caption="Отчёт с телефонами гостей. Не пересылайте его посторонним.")
    except Exception as e:
        logging.error(f"Excel не отправился: {e}", exc_info=True)
        return web.json_response({"error": "failed"}, status=500)
    return web.json_response({"ok": True})

# ─── КОМАНДЫ ──────────────────────────────────────────────────────────────────
def admin_menu():
    return Kb(inline_keyboard=[[Btn(text="📊 Открыть отчёт", web_app=WebAppInfo(url=B.BASE_WEBAPP_URL + REPORT_PAGE))],
                               [Btn(text="📣 Сделать рассылку", callback_data="bc_start")]])

@router.message(Command("report"), F.chat.type == "private")
async def report_cmd(message: types.Message):
    if not await is_admin(message.from_user):
        return await deny(message)
    note = "\n\nОтчёт начнёт собираться с 1 января 2027." if date.today().isoformat() < REPORT_START else ""
    await message.answer("<b>Кабинет ресторана</b>\nЗаказы, гости, популярные блюда и часы." + note, parse_mode="HTML", reply_markup=admin_menu())

@router.message(Command("test"), F.chat.type == "private")
async def test_cmd(message: types.Message):
    uid = message.from_user.id
    if not await is_admin(message.from_user):
        return await deny(message)
    B.upsert_user(uid, message.from_user.username or "", message.from_user.full_name)
    on = not is_test_user(uid)
    run("UPDATE users SET is_test = ? WHERE telegram_id = ?", (int(on), uid))
    if on:
        run("UPDATE orders SET is_test = 1 WHERE user_id = ?", (uid,))
    await message.answer(
        "🧪 <b>Тестовый режим включён</b>\nВаши заказы приходят в группу с пометкой «ТЕСТ» и не попадают в отчёт. Прошлые ваши заказы тоже исключены.\n\nВыключить: /test"
        if on else "✅ <b>Тестовый режим выключен</b>\nНовые ваши заказы считаются настоящими.\n\nВключить: /test", parse_mode="HTML")

@router.message(Command("stats"))
async def stats_cmd(message: types.Message):
    if message.chat.id != B.ORDERS_GROUP_ID:
        return
    await message.reply("Отчёт открывается в личном чате с ботом.", reply_markup=await report_link())

async def report_link():
    me = await B.bot.me()       # в группе страницу открыть нельзя, поэтому ссылка ведёт в личный чат с ботом
    return Kb(inline_keyboard=[[Btn(text="📊 Подробный отчёт", url=f"https://t.me/{me.username}?start=report")]])

# ─── СОГЛАСИЕ НА НОВОСТИ ──────────────────────────────────────────────────────
def news_question(lang):
    t = B.tr
    return (t(lang, "🎁 Хотите получать акции и новинки YURT здесь, в чате? Отписаться можно в любой момент.",
              "🎁 Would you like to get YURT offers and news here in the chat? You can unsubscribe at any time.",
              "🎁 هل ترغب في تلقي عروض وجديد YURT هنا في المحادثة؟ يمكنك إلغاء الاشتراك في أي وقت."),
            Kb(inline_keyboard=[[Btn(text=t(lang, "Да, присылайте", "Yes, please", "نعم، أرسلوا لي"), callback_data="news_yes"),
                                 Btn(text=t(lang, "Нет, спасибо", "No, thanks", "لا، شكراً"), callback_data="news_no")]]))

async def ask_news(user_id: int, lang: str):
    """Спрашиваем не больше двух раз: при знакомстве и после заказа. Ответившим не повторяем."""
    if not run("UPDATE users SET news_asked = news_asked + 1 WHERE telegram_id = ? AND news IS NULL AND news_asked < 2", (user_id,)):
        return
    text, kb = news_question(lang)
    try:
        await B.bot.send_message(user_id, text, reply_markup=kb)
    except Exception as e:
        logging.warning(f"Вопрос о новостях не отправился: {e}")

@router.callback_query(F.data.in_({"news_yes", "news_no", "news_stop"}))
async def news_answer(callback: types.CallbackQuery):
    u, yes = callback.from_user, callback.data == "news_yes"
    B.upsert_user(u.id, u.username or "", u.full_name)
    run("UPDATE users SET news = ?, news_at = ?, blocked = 0 WHERE telegram_id = ?",
        ("yes" if yes else "no", datetime.now().strftime("%Y-%m-%d %H:%M:%S"), u.id))
    lang = B.user_lang_of(u)
    text = (B.tr(lang, "Готово! Будем присылать акции и новинки. Отписаться: /news", "Done! We will send you offers and news. Unsubscribe: /news",
                 "تم! سنرسل لك العروض والجديد. لإلغاء الاشتراك: /news") if yes else
            B.tr(lang, "Хорошо, рассылок не будет. Статусы заказов приходят как обычно. Передумаете: /news",
                 "OK, no news messages. Order updates still arrive as usual. Changed your mind: /news",
                 "حسناً، لن نرسل رسائل ترويجية. ستصلك حالة طلباتك كالمعتاد. إذا غيرت رأيك: /news"))
    await callback.answer()
    try:
        if callback.data == "news_stop":
            await callback.message.edit_reply_markup(reply_markup=None)
            await B.bot.send_message(u.id, text)
        else:
            await callback.message.edit_text(text)
    except TelegramBadRequest:
        pass

@router.message(Command("news"), F.chat.type == "private")
async def news_cmd(message: types.Message):
    u = message.from_user
    B.upsert_user(u.id, u.username or "", u.full_name)
    text, kb = news_question(B.user_lang_of(u))
    await message.answer(text, reply_markup=kb)

# ─── РАССЫЛКА ─────────────────────────────────────────────────────────────────
class Broadcast(StatesGroup):
    content = State()
    confirm = State()

AUDIENCE = {"all": "Все подписчики", "never": "Ещё не заказывали", "one": "Заказали 1 раз", "regular": f"Постоянные ({REGULAR_FROM}+ заказа)",
            "sleep": f"Не заказывали {SLEEP_DAYS}+ дней"}
_sending = asyncio.Lock()

def recipients(who: str, lang: str):
    """Только те, кто сам согласился, не заблокировал бота и не тестовый."""
    def fits(c):
        g = c["group"]
        return (who == "all" or who == "never" and g == "start" or who == "one" and c["orders"] == 1 or who == "sleep" and g == "sleep"
                or who == "regular" and c["orders"] >= REGULAR_FROM)
    return [c["id"] for c in customers() if c["news"] == "yes" and not c["blocked"] and fits(c) and (lang == "any" or (c["lang"] or "ru") == lang)]

async def broadcast_cmd(chat_id: int, user_id: int, state: FSMContext):
    await state.clear()
    kb = []
    for k, name in AUDIENCE.items():
        n = len(await asyncio.to_thread(recipients, k, "any"))
        kb.append([Btn(text=f"{name} · {n}", callback_data=f"bc_who_{k}")])
    await B.bot.send_message(chat_id, "📣 <b>Рассылка</b>\nКому отправить? Рядом число гостей, которые согласились получать новости.",
                             parse_mode="HTML", reply_markup=Kb(inline_keyboard=kb + [[Btn(text="Отмена", callback_data="bc_cancel")]]))

@router.message(Command("broadcast"), F.chat.type == "private")
async def broadcast_msg(message: types.Message, state: FSMContext):
    if not await is_admin(message.from_user):
        return await deny(message)
    await broadcast_cmd(message.chat.id, message.from_user.id, state)

@router.callback_query(F.data.startswith("bc_"))
async def broadcast_step(callback: types.CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user):
        return await callback.answer("Доступ только у руководства", show_alert=True)
    data, chat = callback.data, callback.message.chat.id
    if data == "bc_start":
        await callback.answer()
        return await broadcast_cmd(chat, callback.from_user.id, state)
    if data == "bc_cancel":
        await state.clear(); await callback.answer("Отменено")
        return await callback.message.edit_text("Рассылка отменена.")
    if data.startswith("bc_who_"):
        who = data[7:]
        if who not in AUDIENCE:
            return await callback.answer()
        await callback.answer()
        kb = []
        for code, name in (("any", "Все языки"), *LANG.items()):
            n = len(await asyncio.to_thread(recipients, who, code))
            if n or code == "any":
                kb.append([Btn(text=f"{name} · {n}", callback_data=f"bc_lang_{who}_{code}")])
        return await callback.message.edit_text(f"📣 <b>{AUDIENCE[who]}</b>\nНа каком языке говорят гости?", parse_mode="HTML",
                                                reply_markup=Kb(inline_keyboard=kb + [[Btn(text="Отмена", callback_data="bc_cancel")]]))
    if data.startswith("bc_lang_"):
        _, _, who, lang = data.split("_")
        await callback.answer()
        if not await asyncio.to_thread(recipients, who, lang):
            return await callback.message.edit_text("В этой группе пока никого нет. Гости появятся здесь, когда согласятся получать новости.")
        await state.set_state(Broadcast.content)
        await state.update_data(who=who, lang=lang)
        return await callback.message.edit_text("Пришлите сообщение для гостей: текст, фото или видео с подписью.\nСначала покажу, как оно выглядит. Сразу ничего не отправится.",
                                                reply_markup=Kb(inline_keyboard=[[Btn(text="Отмена", callback_data="bc_cancel")]]))
    if data == "bc_send":
        d = await state.get_data()
        if await state.get_state() != Broadcast.confirm.state or not d.get("msg"):
            return await callback.answer("Эта рассылка уже отправлена или отменена", show_alert=True)
        await state.clear()                     # второе нажатие не отправит ещё раз
        await callback.answer()
        await callback.message.edit_text("⏳ Отправляю…")
        task = asyncio.create_task(send_broadcast(chat, callback.message.message_id, callback.from_user.id, d))
        _tasks.add(task); task.add_done_callback(_tasks.discard)
_tasks = set()

def news_buttons(user_id, lang):
    url = f"{B.BASE_WEBAPP_URL}?lang={lang}&v={B.MENU_VERSION}&u={B.profile_key(user_id)}"
    return Kb(inline_keyboard=[[Btn(text=B.tr(lang, "🍽 Открыть меню", "🍽 Open Menu", "🍽 افتح القائمة"), web_app=WebAppInfo(url=url))],
                               [Btn(text=B.tr(lang, "Отписаться", "Unsubscribe", "إلغاء الاشتراك"), callback_data="news_stop")]])

@router.message(StateFilter(Broadcast.content), F.chat.type == "private")
async def broadcast_content(message: types.Message, state: FSMContext):
    if not await is_admin(message.from_user):
        return await state.clear()
    if not (message.text or message.photo or message.video or message.animation):
        return await message.answer("Подойдёт текст, фото или видео. Пришлите ещё раз.")
    if message.media_group_id:
        return await message.answer("Альбом отправить нельзя. Пришлите одно фото или видео с подписью.")
    d = await state.get_data()
    n = len(await asyncio.to_thread(recipients, d["who"], d["lang"]))
    lang = d["lang"] if d["lang"] in LANG else "ru"
    await B.bot.copy_message(message.chat.id, message.chat.id, message.message_id, reply_markup=news_buttons(message.from_user.id, lang))
    await state.set_state(Broadcast.confirm)
    await state.update_data(msg=message.message_id)
    await message.answer(f"👆 Так увидят гости.\n\nКому: <b>{AUDIENCE[d['who']]}</b>, {LANG.get(d['lang'], 'все языки')}\nПолучателей: <b>{n}</b>", parse_mode="HTML",
                         reply_markup=Kb(inline_keyboard=[[Btn(text=f"✅ Отправить · {n}", callback_data="bc_send")],
                                                          [Btn(text="✏️ Другое сообщение", callback_data=f"bc_lang_{d['who']}_{d['lang']}")],
                                                          [Btn(text="Отмена", callback_data="bc_cancel")]]))

async def send_broadcast(chat, status_id, author, d):
    async with _sending:
        ids = await asyncio.to_thread(recipients, d["who"], d["lang"])
        langs = {uid: l for uid, l in rows("SELECT telegram_id, COALESCE(lang,'ru') FROM users")}
        sent = blocked = failed = 0
        for uid in ids:
            # Отписался, пока шла рассылка: не отправляем
            if not rows("SELECT 1 FROM users WHERE telegram_id = ? AND news = 'yes'", (uid,)):
                continue
            for attempt in (1, 2, 3):
                try:
                    await B.bot.copy_message(uid, chat, d["msg"], reply_markup=news_buttons(uid, langs.get(uid, "ru")))
                    sent += 1
                    break
                except TelegramRetryAfter as e:
                    await asyncio.sleep(e.retry_after + 1)
                except TelegramForbiddenError:
                    run("UPDATE users SET blocked = 1 WHERE telegram_id = ?", (uid,)); blocked += 1
                    break
                except Exception as e:
                    logging.error(f"Рассылка, гость {uid}: {e}"); failed += 1
                    break
            else:
                failed += 1
            await asyncio.sleep(0.06)           # около 16 сообщений в секунду, лимит Telegram — 30
        run("INSERT INTO broadcasts (created, author, audience, total, sent, failed) VALUES (?,?,?,?,?,?)",
            (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), author, f"{d['who']}/{d['lang']}", len(ids), sent, blocked + failed))
        text = f"✅ <b>Рассылка завершена</b>\nДоставлено: <b>{sent}</b> из {len(ids)}"
        if blocked: text += f"\nЗаблокировали бота: {blocked}"
        if failed:  text += f"\nНе доставлено из-за ошибок: {failed}"
        try:
            await B.bot.edit_message_text(text, chat_id=chat, message_id=status_id, parse_mode="HTML")
        except Exception:
            await B.bot.send_message(chat, text, parse_mode="HTML")

# ─── АВТОМАТИЧЕСКИЕ ОТЧЁТЫ (в личные чаты, не в группу) ───────────────────────────────────────────
MONTHS = ["январь", "февраль", "март", "апрель", "май", "июнь", "июль", "август", "сентябрь", "октябрь", "ноябрь", "декабрь"]

def due_reports(now: datetime):
    """[(ключ, заголовок, с, по)] — что пора отправить. Ключ не даёт отправить дважды."""
    today, out = now.date(), []
    if now.strftime("%H:%M") >= "23:20":
        out.append((f"day:{today}", f"Итоги дня, {today:%d.%m}", today, today))
    if now.hour >= 11 and today.weekday() == 0:
        a, b = today - timedelta(days=7), today - timedelta(days=1)
        out.append((f"week:{today}", f"Итоги недели, {max(a, date.fromisoformat(REPORT_START)):%d.%m}–{b:%d.%m}", a, b))
    if now.hour >= 11 and today.day == 1:
        b = today - timedelta(days=1)
        out.append((f"month:{today}", f"Итоги месяца, {MONTHS[b.month - 1]}", b.replace(day=1), b))
    return [x for x in out if x[3].isoformat() >= REPORT_START]

async def send_due_reports(now=None):
    for key, title, a, b in due_reports(now or datetime.now()):
        if rows("SELECT 1 FROM meta WHERE key = ?", (key,)):
            continue
        r = await asyncio.to_thread(build_report, a.isoformat(), b.isoformat(), False)
        if r["kpi"]["orders"] or r["kpi"]["sadaqa"] or not key.startswith("day:"):      # пустой день не присылаем
            for uid in staff_ids():
                try:
                    await B.bot.send_message(uid, text_report(title, r), parse_mode="HTML", reply_markup=admin_menu())
                except Exception as e:      # человек ещё не запускал бота
                    logging.warning(f"Автоотчёт не дошёл до {uid}: {e}")
        run("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, datetime.now().isoformat()))

async def reports_loop():
    while True:
        try:
            await send_due_reports()
        except Exception as e:
            logging.error(f"Автоотчёт не отправился: {e}", exc_info=True)
        await asyncio.sleep(60)

STAFF_COMMANDS = [BotCommand(command="report", description="📊 Отчёт и база гостей"), BotCommand(command="broadcast", description="📣 Рассылка"),
                  BotCommand(command="test", description="🧪 Мои заказы: тест или настоящие")]
_base_commands = []

async def set_staff_commands(user_id: int):
    """Команды отчёта в меню бота видят только те, у кого есть доступ."""
    try:
        await B.bot.set_my_commands(STAFF_COMMANDS + _base_commands, scope=BotCommandScopeChat(chat_id=user_id))
    except Exception as e:
        logging.warning(f"Команды для {user_id} не обновились: {e}")

async def setup_admin_commands(base):
    _base_commands[:] = base
    for uid in staff_ids():
        await set_staff_commands(uid)

def setup(bot_module, app=None):
    global B
    B = bot_module
    if app is not None:
        app.router.add_get("/api/report", api_report)
        app.router.add_post("/api/report/export", api_export)
        for p in ("/api/report", "/api/report/export"):
            app.router.add_options(p, lambda r: web.Response(status=200))
