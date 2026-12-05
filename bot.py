import asyncio
import hashlib
import hmac
import html
import json
import os
import sqlite3
import time
from urllib.parse import parse_qsl

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import MenuButtonWebApp, Message, WebAppInfo
from aiohttp import web

BASE = os.path.dirname(os.path.abspath(__file__))
TOKEN = os.environ["BOT_TOKEN"]
APP_URL = os.getenv("APP_URL", "").rstrip("/")
PORT = int(os.getenv("PORT", "8080"))
DB_PATH = os.getenv("DB_PATH", os.path.join(BASE, "tasks.db"))

db = sqlite3.connect(DB_PATH)
db.executescript(
    """
CREATE TABLE IF NOT EXISTS users(tg_id INTEGER PRIMARY KEY, role TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS tasks(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    due INTEGER,
    status TEXT NOT NULL DEFAULT 'open',
    reminded INTEGER NOT NULL DEFAULT 0,
    overdue INTEGER NOT NULL DEFAULT 0);
"""
)
db.commit()

bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()

# ---------- кастомные эмодзи ----------
# (id кастомного эмодзи, обычный эмодзи на случай, если Telegram не покажет кастомный)
EMOJI = {
    "new": ("5445128296276718145", "📝"),
    "done": ("5447242579827523388", "✅"),
    "confirm": ("5444887644964159628", "🎉"),
    "redo": ("5445365692004071819", "↩️"),
    "soon": ("5445350406215465190", "⏰"),
    "overdue": ("5474338373151781669", "⌛"),
}


def e(name):
    eid, fallback = EMOJI[name]
    return f'<tg-emoji emoji-id="{eid}">{fallback}</tg-emoji>'


def q(text):
    """Экранирует пользовательский текст для HTML-разметки."""
    return html.escape(str(text))


# ---------- helpers ----------
def verify(init_data):
    """Проверяет данные Mini App по подписи Telegram, возвращает id пользователя."""
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
        got = pairs.pop("hash")
        check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
        secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
        calc = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc, got):
            return None
        if time.time() - int(pairs.get("auth_date", "0")) > 7 * 86400:
            return None
        return json.loads(pairs["user"])["id"]
    except Exception:
        return None


def user_of(role):
    row = db.execute("SELECT tg_id FROM users WHERE role=?", (role,)).fetchone()
    return row[0] if row else None


async def notify(role, text):
    uid = user_of(role)
    if uid:
        try:
            await bot.send_message(uid, text)
        except Exception as ex:
            print("notify error:", ex)


def all_tasks():
    rows = db.execute("SELECT id, title, due, status FROM tasks ORDER BY due IS NULL, due").fetchall()
    return [{"id": i, "title": t, "due": d, "status": s} for i, t, d, s in rows]


def fail(text, status=400, code=None):
    return web.json_response({"error": text, "code": code}, status=status)


# ---------- web ----------
async def index(request):
    return web.FileResponse(os.path.join(BASE, "index.html"))


async def api(request):
    uid = verify(request.headers.get("X-Init-Data", ""))
    if uid is None:
        return fail("Открой приложение из Telegram", 401)
    row = db.execute("SELECT role FROM users WHERE tg_id=?", (uid,)).fetchone()
    if not row:
        return fail("Сначала отправь боту /me или /her", 403, "NO_ROLE")
    role = row[0]
    try:
        body = await request.json()
    except Exception:
        body = {}
    action = body.get("action")

    if action == "add":
        if role != "her":
            return fail("Задачи ставит только Лера", 403)
        title = str(body.get("title", "")).strip()[:120]
        if not title:
            return fail("Пустая задача")
        due = body.get("due")
        due = int(due) if isinstance(due, (int, float)) else None
        db.execute("INSERT INTO tasks(title, due) VALUES(?, ?)", (title, due))
        db.commit()
        await notify("me", f"{e('new')} Новая задача: {q(title)}")

    elif action in ("done", "confirm", "redo", "remove"):
        t = db.execute("SELECT id, title, status FROM tasks WHERE id=?", (body.get("id"),)).fetchone()
        if not t:
            return fail("Задача не найдена", 404)
        tid, title, status = t
        if action == "done":
            if role != "me" or status != "open":
                return fail("Так нельзя", 403)
            db.execute("UPDATE tasks SET status='done' WHERE id=?", (tid,))
            await notify("her", f"{e('done')} Тёма сделал: {q(title)}. Подтверди в приложении")
        elif action == "confirm":
            if role != "her" or status != "done":
                return fail("Так нельзя", 403)
            db.execute("UPDATE tasks SET status='confirmed' WHERE id=?", (tid,))
            await notify("me", f"{e('confirm')} Лера подтвердила: {q(title)}")
        elif action == "redo":
            if role != "her" or status != "done":
                return fail("Так нельзя", 403)
            db.execute("UPDATE tasks SET status='open', reminded=0 WHERE id=?", (tid,))
            await notify("me", f"{e('redo')} Лера не засчитала: {q(title)}")
        else:
            if role != "her":
                return fail("Удаляет только Лера", 403)
            db.execute("DELETE FROM tasks WHERE id=?", (tid,))
        db.commit()

    return web.json_response({"role": role, "tasks": all_tasks()})


# ---------- bot ----------
HELP = "Тёма, отправь /me\nЛера, отправь /her\nПотом открой приложение кнопкой «Задачи» рядом с полем ввода."


@dp.message(CommandStart())
async def start(m: Message):
    await m.answer(HELP)


@dp.message(Command("me", "her"))
async def set_role(m: Message):
    role = "me" if m.text.startswith("/me") else "her"
    taken = user_of(role)
    if taken and taken != m.from_user.id:
        return await m.answer("Эта роль уже занята")
    db.execute("DELETE FROM users WHERE tg_id=?", (m.from_user.id,))
    db.execute("INSERT INTO users(tg_id, role) VALUES(?, ?)", (m.from_user.id, role))
    db.commit()
    await m.answer("Готово: ты исполнитель" if role == "me" else "Готово: ты ставишь задачи")


async def reminders():
    while True:
        try:
            now = int(time.time())
            rows = db.execute("SELECT id, title, due, reminded, overdue FROM tasks WHERE status='open' AND due IS NOT NULL").fetchall()
            for tid, title, due, rem, ovr in rows:
                if not rem and 0 < due - now <= 1800:
                    await notify("me", f"{e('soon')} Меньше 30 минут: {q(title)}")
                    db.execute("UPDATE tasks SET reminded=1 WHERE id=?", (tid,))
                if not ovr and due < now:
                    await notify("me", f"{e('overdue')} Просрочено: {q(title)}")
                    await notify("her", f"{e('overdue')} Просрочено: {q(title)}")
                    db.execute("UPDATE tasks SET overdue=1 WHERE id=?", (tid,))
            db.commit()
        except Exception as ex:
            print("reminder error:", ex)
        await asyncio.sleep(60)


async def main():
    app = web.Application()
    app.router.add_get("/", index)
    app.router.add_post("/api", api)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    print("web server on port", PORT)

    await bot.delete_webhook()
    if APP_URL:
        try:
            await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(text="Задачи", web_app=WebAppInfo(url=APP_URL)))
        except Exception as ex:
            print("menu button error:", ex)
    asyncio.create_task(reminders())
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
