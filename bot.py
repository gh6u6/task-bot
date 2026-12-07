import asyncio
import base64
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import sqlite3
import time
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlparse

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BotCommandScopeChat,
    BotCommandScopeDefault,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    MenuButtonWebApp,
    Message,
    ReplyKeyboardMarkup,
    WebAppInfo,
)
from aiohttp import web
from dotenv import load_dotenv

BASE = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE, ".env"))
TOKEN = os.environ["BOT_TOKEN"]
APP_URL = os.getenv("APP_URL", "").rstrip("/")
PORT = int(os.getenv("PORT", "8080"))
DB_PATH = os.getenv("DB_PATH", os.path.join(BASE, "tasks.db"))
IMG_DIR = os.path.join(os.path.dirname(os.path.abspath(DB_PATH)), "wish_img")
os.makedirs(IMG_DIR, exist_ok=True)
TOKEN_RE = re.compile(r"^[0-9a-f]{32}$")
GIFT_EMOJI_ID = "5805298713211447980"
GIFT = {"url": "", "kind": ""}
TZ_HOURS = int(os.getenv("TZ_HOURS", "3"))  # часовой пояс для времени в уведомлениях (по умолчанию Москва)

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
CREATE TABLE IF NOT EXISTS task_items(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    got INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS suggest(
    kind TEXT NOT NULL,
    key TEXT NOT NULL,
    text TEXT NOT NULL,
    uses INTEGER NOT NULL DEFAULT 1,
    last INTEGER NOT NULL,
    PRIMARY KEY(kind, key));
CREATE TABLE IF NOT EXISTS mood(
    id INTEGER PRIMARY KEY CHECK(id = 1),
    value TEXT NOT NULL,
    ts INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS ratings(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER,
    title TEXT NOT NULL,
    stars INTEGER NOT NULL,
    ts INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS wishes(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    url TEXT,
    image TEXT,
    ts INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS notes(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL DEFAULT '',
    ts INTEGER NOT NULL,
    upd INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS sessions(
    token TEXT PRIMARY KEY,
    tg_id INTEGER NOT NULL,
    ts INTEGER NOT NULL,
    last INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS recipes(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    ts INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS recipe_items(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recipe_id INTEGER NOT NULL,
    name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS rating_adj(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    delta INTEGER NOT NULL,
    note TEXT,
    ts INTEGER NOT NULL);
"""
)
# миграция старой базы: новые столбцы в tasks
_have = {r[1] for r in db.execute("PRAGMA table_info(tasks)")}
for _name, _ddl in (
    ("kind", "TEXT NOT NULL DEFAULT 'task'"),
    ("rating", "INTEGER"),
    ("edited_at", "INTEGER"),
    ("descr", "TEXT"),
    ("priority", "INTEGER NOT NULL DEFAULT 0"),
    ("image", "TEXT"),
):
    if _name not in _have:
        db.execute(f"ALTER TABLE tasks ADD COLUMN {_name} {_ddl}")
# режим просмотра за Леру (скрытая команда /herview)
if "preview" not in {r[1] for r in db.execute("PRAGMA table_info(users)")}:
    db.execute("ALTER TABLE users ADD COLUMN preview INTEGER NOT NULL DEFAULT 0")
_wh = {r[1] for r in db.execute("PRAGMA table_info(wishes)")}
for _name, _ddl in (("descr", "TEXT"), ("owner", "TEXT NOT NULL DEFAULT 'her'")):
    if _name not in _wh:
        db.execute(f"ALTER TABLE wishes ADD COLUMN {_name} {_ddl}")
_nt = {r[1] for r in db.execute("PRAGMA table_info(notes)")}
for _name, _ddl in (("kind", "TEXT NOT NULL DEFAULT 'text'"), ("done", "INTEGER NOT NULL DEFAULT 0"), ("done_ts", "INTEGER"), ("todo", "INTEGER NOT NULL DEFAULT 1")):
    if _name not in _nt:
        db.execute(f"ALTER TABLE notes ADD COLUMN {_name} {_ddl}")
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
    "edit": ("5839380580080293813", "✏️"),
    "star": ("5208968969750330825", "⭐"),
    "cart": ("5447319442562251569", "🛒"),
    "warn": ("5350734660391432462", "⚠️"),
    "rate": ("5994378914636500516", "📈"),
    "ask": ("5445140257760639304", "💬"),
    "wish": ("5805298713211447980", "🎁"),
    "prio": ("", "❤️"),
}

MOODS = {
    "great": ("😄", "Отлично", "5276387058510742847"),
    "good": ("🙂", "Хорошо", "5278547375521023642"),
    "meh": ("😐", "Так себе", "5278575567686353635"),
    "tired": ("😴", "Устала", "5278583401706702664"),
    "sad": ("😔", "Грустно", "5278395282139135897"),
}

ASK = {"ts": 0}  # когда Тёма в последний раз спрашивал настроение

MONTHS = ["янв", "фев", "мар", "апр", "мая", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"]


def e(name):
    eid, fallback = EMOJI[name]
    if not eid:
        return fallback
    return f'<tg-emoji emoji-id="{eid}">{fallback}</tg-emoji>'


def q(text):
    """Экранирует пользовательский текст для HTML-разметки."""
    return html.escape(str(text))


def fmt_due(ts):
    if not ts:
        return "без срока"
    d = datetime.fromtimestamp(ts, timezone(timedelta(hours=TZ_HOURS)))
    return f"{d.day} {MONTHS[d.month - 1]}, {d:%H:%M}"


def fmt_r(v):
    return f"{v:.1f}".replace(".", ",")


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


# ---------- вход на сайте по коду ----------
SESSION_TTL = 90 * 86400  # сессия живёт 90 дней с последнего захода
CODE_TTL = 300  # код действует 5 минут и подходит один раз
LOGIN_CODES = {}  # код -> (tg_id, срок)
LOGIN_FAILS = {}  # ip -> моменты неудачных попыток


def issue_code(uid):
    """Код для входа на сайте. Пока прежний код жив, отдаём его же."""
    now = time.time()
    for c in [c for c, (_, exp) in LOGIN_CODES.items() if exp < now]:
        del LOGIN_CODES[c]
    for c, (u, exp) in LOGIN_CODES.items():
        if u == uid:
            return c, int(exp - now)
    while True:
        c = f"{secrets.randbelow(10**6):06d}"
        if c not in LOGIN_CODES:
            break
    LOGIN_CODES[c] = (uid, now + CODE_TTL)
    return c, CODE_TTL


def session_uid(token):
    if not isinstance(token, str) or not TOKEN_RE.match(token):
        return None
    row = db.execute("SELECT tg_id, last FROM sessions WHERE token=?", (token,)).fetchone()
    if not row:
        return None
    now = int(time.time())
    if now - row[1] > SESSION_TTL:
        db.execute("DELETE FROM sessions WHERE token=?", (token,))
        db.commit()
        return None
    if now - row[1] > 3600:
        db.execute("UPDATE sessions SET last=? WHERE token=?", (now, token))
        db.commit()
    return row[0]


def auth(request):
    """Пользователь из Telegram (подпись Mini App) или с сайта (сессия после входа по коду)."""
    uid = verify(request.headers.get("X-Init-Data", ""))
    if uid is None:
        uid = session_uid(request.headers.get("X-Session", ""))
    return uid


def user_of(role):
    row = db.execute("SELECT tg_id FROM users WHERE role=?", (role,)).fetchone()
    return row[0] if row else None


async def notify(role, text, app=False):
    uid = user_of(role)
    if uid:
        try:
            kb = None
            if app and APP_URL:
                kb = InlineKeyboardMarkup(
                    inline_keyboard=[[InlineKeyboardButton(text="Открыть приложение", web_app=WebAppInfo(url=APP_URL))]]
                )
            await bot.send_message(uid, text, reply_markup=kb)
        except Exception as ex:
            print("notify error:", ex)


def learn(kind, text):
    """Запоминает текст для подсказок: чем чаще используется, тем выше в списке."""
    text = " ".join(str(text).split())
    if not text:
        return
    db.execute(
        "INSERT INTO suggest(kind, key, text, uses, last) VALUES(?, ?, ?, 1, ?) "
        "ON CONFLICT(kind, key) DO UPDATE SET uses = uses + 1, last = excluded.last, text = excluded.text",
        (kind, text.lower(), text, int(time.time())),
    )


def clean_items(raw):
    out, seen = [], set()
    if not isinstance(raw, list):
        return out
    for x in raw:
        n = " ".join(str(x).split())[:60]
        k = n.lower()
        if n and k not in seen:
            seen.add(k)
            out.append(n)
        if len(out) >= 50:
            break
    return out


# сколько десятых даёт оценка задачи: пятёрка перекрывает одну корректировку -0,1
STAR_DELTA = {5: 1, 4: 0, 3: -1, 2: -2, 1: -3}


def rating_info():
    """Рейтинг идёт от 5,0: оценки задач и корректировки Леры по очереди двигают его, границы 1,0 и 5,0."""
    ev = [(ts, 0, i, STAR_DELTA.get(st, 0)) for i, st, ts in db.execute("SELECT id, stars, ts FROM ratings")]
    ev += [(ts, 1, i, d) for i, d, ts in db.execute("SELECT id, delta, ts FROM rating_adj")]
    cnt = db.execute("SELECT COUNT(*) FROM ratings").fetchone()[0]
    adj = db.execute("SELECT COALESCE(SUM(delta), 0) FROM rating_adj").fetchone()[0]
    if not ev:
        return {"value": None, "count": cnt, "adj": adj}
    v = 50
    for _ts, _k, _i, d in sorted(ev):
        v = min(50, max(10, v + d))
    return {"value": round(v / 10, 1), "count": cnt, "adj": adj}


def history():
    items = [
        {"type": "star", "stars": s, "title": t, "ts": ts}
        for s, t, ts in db.execute("SELECT stars, title, ts FROM ratings ORDER BY ts DESC LIMIT 20")
    ]
    items += [
        {"type": "adj", "delta": d, "note": n or "", "ts": ts}
        for d, n, ts in db.execute("SELECT delta, note, ts FROM rating_adj ORDER BY ts DESC LIMIT 20")
    ]
    items.sort(key=lambda x: -x["ts"])
    return items[:20]


def mood_info():
    row = db.execute("SELECT value, ts FROM mood WHERE id=1").fetchone()
    return {"value": row[0], "ts": row[1]} if row else None


def suggestions():
    def top(kind, n):
        return [t for (t,) in db.execute("SELECT text FROM suggest WHERE kind=? ORDER BY uses DESC, last DESC LIMIT ?", (kind, n))]

    return {"task": top("task", 40), "product": top("product", 100)}


def all_wishes():
    return [
        {
            "id": i,
            "title": t,
            "url": u or "",
            "image": f"/wimg/{im}" if im and TOKEN_RE.match(im) else "",
            "desc": d or "",
            "owner": o,
        }
        for i, t, u, im, d, o in db.execute("SELECT id, title, url, image, descr, owner FROM wishes ORDER BY id DESC")
    ]


def parse_items(raw):
    try:
        data = json.loads(raw or "[]")
    except Exception:
        return []
    return clean_note_items(data)


def clean_note_items(raw):
    out = []
    if not isinstance(raw, list):
        return out
    for x in raw:
        ct = 0
        if isinstance(x, dict):
            t, c = x.get("t"), bool(x.get("c"))
            v = x.get("ct")
            if c and isinstance(v, int) and not isinstance(v, bool) and v > 0:
                ct = v
        else:
            t, c = x, False
        t = " ".join(t.split())[:500] if isinstance(t, str) else ""
        if t:
            out.append({"t": t, "c": c, "ct": ct})
        if len(out) >= 100:
            break
    return out


def clean_blocks(raw):
    """Заметка = последовательность блоков: текст и списки в любом порядке."""
    out = []
    if not isinstance(raw, list):
        return out
    for x in raw:
        if not isinstance(x, dict):
            continue
        if x.get("type") == "list":
            its = clean_note_items(x.get("items"))
            if its:
                out.append({"type": "list", "items": its})
        elif x.get("type") == "nlist":
            its = clean_note_items(x.get("items"))
            if its:
                out.append({"type": "nlist", "style": "a" if x.get("style") == "a" else "d", "items": its})
        else:
            t = x.get("t")
            t = t.strip()[:5000] if isinstance(t, str) else ""
            if t:
                out.append({"type": "text", "t": t})
        if len(out) >= 60:
            break
    return out


def load_blocks(kind, bd):
    """Читает заметку любой версии (text, list, blocks) как список блоков."""
    if kind == "blocks":
        try:
            data = json.loads(bd or "[]")
        except Exception:
            data = []
        return clean_blocks(data)
    if kind == "list":
        its = parse_items(bd)
        return [{"type": "list", "items": its}] if its else []
    return [{"type": "text", "t": bd}] if (bd or "").strip() else []


def own_notes(role):
    """Заметки личные: каждый видит только свои. Сделанные уходят вниз."""
    rows = db.execute(
        "SELECT id, title, body, ts, upd, kind, done, todo FROM notes WHERE owner=? "
        "ORDER BY done, CASE WHEN done=1 THEN COALESCE(done_ts, upd) ELSE upd END DESC, id DESC",
        (role,),
    )
    return [
        {"id": i, "title": t, "blocks": load_blocks(k, bd), "done": bool(dn), "todo": bool(td), "ts": ts, "upd": up}
        for i, t, bd, ts, up, k, dn, td in rows
    ]


def clean_url(raw):
    u = str(raw or "").strip()[:500]
    if not u:
        return ""
    if "://" not in u:
        u = "https://" + u
    p = urlparse(u)
    if p.scheme not in ("http", "https") or not p.hostname:
        return ""
    return u


def save_image(raw):
    """Принимает сжатое фото (JPEG в base64), сохраняет файлом, возвращает имя."""
    m = re.match(r"^data:image/jpeg;base64,([A-Za-z0-9+/=]+)$", str(raw or ""))
    if not m:
        return None
    try:
        data = base64.b64decode(m.group(1), validate=True)
    except Exception:
        return None
    if len(data) > 1_500_000 or data[:3] != b"\xff\xd8\xff":
        return None
    token = uuid.uuid4().hex
    with open(os.path.join(IMG_DIR, token + ".jpg"), "wb") as f:
        f.write(data)
    return token


def drop_image(token):
    if token and TOKEN_RE.match(token):
        try:
            os.remove(os.path.join(IMG_DIR, token + ".jpg"))
        except OSError:
            pass


def all_tasks():
    rows = db.execute("SELECT id, title, due, status, kind, rating, edited_at, descr, priority, image FROM tasks ORDER BY due IS NULL, due").fetchall()
    conf = {tid: ts for tid, ts in db.execute("SELECT task_id, MAX(ts) FROM ratings GROUP BY task_id")}
    items = {}
    for i, tid, n, g in db.execute("SELECT id, task_id, name, got FROM task_items ORDER BY id"):
        items.setdefault(tid, []).append({"id": i, "name": n, "got": bool(g)})
    return [
        {"id": i, "title": t, "due": d, "status": s, "kind": k, "rating": r, "edited_at": ea, "desc": ds or "", "priority": bool(pr), "conf_at": conf.get(i), "image": f"/wimg/{im}" if im and TOKEN_RE.match(im) else "", "items": items.get(i, [])}
        for i, t, d, s, k, r, ea, ds, pr, im in rows
    ]


def all_recipes():
    items = {}
    for rid, n in db.execute("SELECT recipe_id, name FROM recipe_items ORDER BY id"):
        items.setdefault(rid, []).append(n)
    return [
        {"id": i, "title": t, "items": items.get(i, [])}
        for i, t in db.execute("SELECT id, title FROM recipes ORDER BY ts DESC, id DESC")
    ]


def state(role, preview=False):
    view = "her" if (preview and role == "me") else role
    st = {
        "role": view,
        "preview": view != role,
        "tasks": all_tasks(),
        "rating": rating_info(),
        "history": history(),
        "mood": mood_info(),
        "wishes": all_wishes(),
        "notes": [] if view != role else own_notes(role),
        "gift": GIFT if GIFT["url"] else None,
    }
    if view == "her":
        st["suggest"] = suggestions()
        st["recipes"] = all_recipes()
    return st


def fail(text, status=400, code=None, **extra):
    return web.json_response({"error": text, "code": code, **extra}, status=status)


async def ask_mood():
    """Тёма спрашивает у Леры, как она. False, если спрашивал совсем недавно."""
    now = int(time.time())
    if now - ASK["ts"] < 600:
        return False
    ASK["ts"] = now
    await notify("her", f"{e('ask')} Тёма спрашивает, как ты. Отметь настроение в приложении", app=True)
    return True


# ---------- web ----------
async def login(request):
    """Вход на сайте: код из бота -> сессия. Неверные попытки ограничены."""
    now = time.time()
    ip = request.headers.get("X-Forwarded-For", "").split(",")[0].strip() or request.remote or "?"
    if len(LOGIN_FAILS) > 2000:
        LOGIN_FAILS.clear()
    mine = [t for t in LOGIN_FAILS.get(ip, []) if now - t < 600]
    total = [t for t in LOGIN_FAILS.get("*", []) if now - t < 600]
    if len(mine) >= 5 or len(total) >= 40:
        return fail("Слишком много попыток, подожди несколько минут", 429)
    try:
        body = await request.json()
    except Exception:
        body = {}
    code = str(body.get("code", "")).strip().replace(" ", "") if isinstance(body, dict) else ""
    hit = LOGIN_CODES.get(code) if re.fullmatch(r"\d{6}", code) else None
    if not hit or hit[1] < now:
        LOGIN_FAILS[ip] = mine + [now]
        LOGIN_FAILS["*"] = total + [now]
        return fail("Неверный или просроченный код", 400)
    del LOGIN_CODES[code]
    uid = hit[0]
    role = role_of(uid)
    if role is None:
        return fail("Сначала отправь боту /me или /her", 403, "NO_ROLE")
    token = secrets.token_hex(16)
    t = int(now)
    db.execute("INSERT INTO sessions(token, tg_id, ts, last) VALUES(?, ?, ?, ?)", (token, uid, t, t))
    db.execute(
        "DELETE FROM sessions WHERE tg_id=? AND token NOT IN "
        "(SELECT token FROM sessions WHERE tg_id=? ORDER BY last DESC LIMIT 5)",
        (uid, uid),
    )
    db.commit()
    await notify(role, "Выполнен вход на сайте")
    return web.json_response({"token": token, "role": role})


async def index(request):
    return web.FileResponse(os.path.join(BASE, "index.html"))


async def icon(request):
    name = "icon-512.png" if request.path.endswith("512.png") else "icon.png"
    return web.FileResponse(os.path.join(BASE, name))


async def wimg(request):
    name = request.match_info["name"]
    path = os.path.join(IMG_DIR, name + ".jpg")
    if not TOKEN_RE.match(name) or not os.path.isfile(path):
        raise web.HTTPNotFound()
    return web.FileResponse(path, headers={"Cache-Control": "public, max-age=31536000, immutable"})


async def emoji_file(request):
    name = request.match_info["name"]
    path = os.path.join(IMG_DIR, name)
    if name not in ("gift.webm", "gift.webp") or not os.path.isfile(path):
        raise web.HTTPNotFound()
    return web.FileResponse(path, headers={"Cache-Control": "public, max-age=86400"})


async def load_gift():
    """Скачивает кастомный эмодзи-подарок, чтобы показывать его в приложении."""
    try:
        st = (await bot.get_custom_emoji_stickers([GIFT_EMOJI_ID]))[0]
        if st.is_video:
            fid, ext, kind = st.file_id, "webm", "video"
        elif st.is_animated:
            fid, ext, kind = (st.thumbnail.file_id if st.thumbnail else None), "webp", "img"
        else:
            fid, ext, kind = st.file_id, "webp", "img"
        if not fid:
            return
        await bot.download(fid, destination=os.path.join(IMG_DIR, f"gift.{ext}"))
        GIFT.update(url=f"/emoji/gift.{ext}?v={int(time.time())}", kind=kind)
    except Exception as ex:
        print("gift emoji error:", ex)


async def api(request):
    uid = auth(request)
    if uid is None:
        return fail("Войди по коду или открой приложение из Telegram", 401, "NO_AUTH")
    row = db.execute("SELECT role, preview FROM users WHERE tg_id=?", (uid,)).fetchone()
    if not row:
        return fail("Сначала отправь боту /me или /her", 403, "NO_ROLE")
    role, preview = row[0], bool(row[1])
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    action = body.get("action")
    now = int(time.time())
    new_note_id = None

    if action == "add":
        if role != "her":
            return fail("Задачи ставит только Лера", 403)
        kind = "shopping" if body.get("kind") == "shopping" else "task"
        due = body.get("due")
        due = int(due) if isinstance(due, (int, float)) else None
        desc = str(body.get("desc", "")).strip()[:300] if kind == "task" else ""
        if kind == "shopping":
            items = clean_items(body.get("items"))
            if not items:
                return fail("Добавь хотя бы один продукт")
            title = "Продукты"
        else:
            title = str(body.get("title", "")).strip()[:120]
            if not title:
                return fail("Пустая задача")
        tid = db.execute("INSERT INTO tasks(title, due, kind, descr) VALUES(?, ?, ?, ?)", (title, due, kind, desc)).lastrowid
        if kind == "shopping":
            db.executemany("INSERT INTO task_items(task_id, name) VALUES(?, ?)", [(tid, n) for n in items])
            for n in items:
                learn("product", n)
        else:
            learn("task", title)
        db.commit()
        if kind == "shopping":
            await notify("me", f"{e('cart')} Новый список продуктов ({len(items)}): {q(', '.join(items))}")
        else:
            await notify("me", f"{e('new')} Новая задача: {q(title)}" + (f"\n{q(desc)}" if desc else ""))

    elif action in ("done", "confirm", "redo", "undo", "prio", "remove", "toggle", "edit"):
        t = db.execute("SELECT id, title, status, kind FROM tasks WHERE id=?", (body.get("id"),)).fetchone()
        if not t:
            return fail("Задача не найдена", 404)
        tid, title, status, kind = t

        if action == "done":
            if role != "me" or status != "open":
                return fail("Так нельзя", 403)
            missing = []
            if kind == "shopping":
                missing = [n for (n,) in db.execute("SELECT name FROM task_items WHERE task_id=? AND got=0 ORDER BY id", (tid,))]
                if missing and not body.get("force"):
                    return fail("Отмечено не всё", 409, "NOT_ALL", missing=missing)
            db.execute("UPDATE tasks SET status='done' WHERE id=?", (tid,))
            db.commit()
            if missing:
                await notify("her", f"{e('warn')} Тёма выполнил: {q(title)}, но не взял: {q(', '.join(missing))}. Подтверди в приложении")
            else:
                await notify("her", f"{e('done')} Тёма сделал: {q(title)}. Подтверди в приложении")

        elif action == "toggle":
            if role != "me" or status != "open" or kind != "shopping":
                return fail("Так нельзя", 403)
            got = 1 if body.get("got") else 0
            db.execute("UPDATE task_items SET got=? WHERE id=? AND task_id=?", (got, body.get("item_id"), tid))
            db.commit()

        elif action == "confirm":
            if role != "her" or status != "done":
                return fail("Так нельзя", 403)
            stars = body.get("rating")
            if isinstance(stars, bool) or not isinstance(stars, int) or not 1 <= stars <= 5:
                return fail("Поставь оценку от 1 до 5")
            db.execute("UPDATE tasks SET status='confirmed', rating=? WHERE id=?", (stars, tid))
            db.execute("INSERT INTO ratings(task_id, title, stars, ts) VALUES(?, ?, ?, ?)", (tid, title, stars, now))
            db.commit()
            await notify("me", f"{e('confirm')} Лера подтвердила: {q(title)}\n{e('star')} Оценка: {stars} из 5")

        elif action == "redo":
            if role != "her" or status != "done":
                return fail("Так нельзя", 403)
            db.execute("UPDATE tasks SET status='open', reminded=0 WHERE id=?", (tid,))
            db.commit()
            await notify("me", f"{e('redo')} Лера не засчитала: {q(title)}")

        elif action == "prio":
            if role != "her" or status != "open":
                return fail("Так нельзя", 403)
            cur = db.execute("SELECT priority FROM tasks WHERE id=?", (tid,)).fetchone()[0]
            new = 0 if cur else 1
            db.execute("UPDATE tasks SET priority=? WHERE id=?", (new, tid))
            db.commit()
            if new:
                await notify("me", f"{e('prio')} Лера отметила приоритетной: {q(title)}")

        elif action == "undo":
            if role != "me" or status != "done":
                return fail("Так нельзя", 403)
            db.execute("UPDATE tasks SET status='open', reminded=0 WHERE id=?", (tid,))
            db.commit()
            await notify("her", f"{e('redo')} Тёма вернул задачу в работу: {q(title)}")

        elif action == "edit":
            if role != "her":
                return fail("Изменяет только Лера", 403)
            if status != "open":
                return fail("Изменить можно, пока Тёма не отметил выполнение", 403)
            changes = []
            shown = title
            if kind == "task":
                new_title = str(body.get("title", "")).strip()[:120]
                if not new_title:
                    return fail("Пустая задача")
                if new_title != title:
                    changes.append(f"название: {q(title)} → {q(new_title)}")
                    db.execute("UPDATE tasks SET title=? WHERE id=?", (new_title, tid))
                    learn("task", new_title)
                    shown = new_title
                new_desc = str(body.get("desc", "")).strip()[:300]
                old_desc = db.execute("SELECT descr FROM tasks WHERE id=?", (tid,)).fetchone()[0] or ""
                if new_desc != old_desc:
                    changes.append("описание: " + (q(new_desc) if new_desc else "убрано"))
                    db.execute("UPDATE tasks SET descr=? WHERE id=?", (new_desc, tid))
            else:
                new_items = clean_items(body.get("items"))
                if not new_items:
                    return fail("В списке должен остаться хотя бы один продукт")
                old = db.execute("SELECT id, name FROM task_items WHERE task_id=? ORDER BY id", (tid,)).fetchall()
                old_map = {n.lower(): (i, n) for i, n in old}
                new_map = {n.lower(): n for n in new_items}
                removed = [(k, v) for k, v in old_map.items() if k not in new_map]
                added = [n for k, n in new_map.items() if k not in old_map]
                for _, (i, _n) in removed:
                    db.execute("DELETE FROM task_items WHERE id=?", (i,))
                for n in added:
                    db.execute("INSERT INTO task_items(task_id, name) VALUES(?, ?)", (tid, n))
                    learn("product", n)
                if added:
                    changes.append("добавлено: " + q(", ".join(added)))
                if removed:
                    changes.append("убрано: " + q(", ".join(v[1] for _, v in removed)))
            new_due = body.get("due")
            new_due = int(new_due) if isinstance(new_due, (int, float)) else None
            old_due = db.execute("SELECT due FROM tasks WHERE id=?", (tid,)).fetchone()[0]
            if new_due != old_due:
                changes.append(f"срок: {fmt_due(old_due)} → {fmt_due(new_due)}")
                db.execute("UPDATE tasks SET due=?, reminded=0, overdue=0 WHERE id=?", (new_due, tid))
            if changes:
                db.execute("UPDATE tasks SET edited_at=? WHERE id=?", (now, tid))
                db.commit()
                what = "список продуктов" if kind == "shopping" else "задачу"
                await notify("me", f"{e('edit')} Лера изменила {what} «{q(shown)}»:\n" + "\n".join("• " + c for c in changes))
            else:
                db.commit()

        else:  # remove
            if role != "her":
                return fail("Удаляет только Лера", 403)
            img = db.execute("SELECT image FROM tasks WHERE id=?", (tid,)).fetchone()[0]
            db.execute("DELETE FROM task_items WHERE task_id=?", (tid,))
            db.execute("DELETE FROM tasks WHERE id=?", (tid,))
            db.commit()
            drop_image(img)

    elif action in ("wish_add", "wish_edit", "wish_remove"):
        title = " ".join(str(body.get("title", "")).split())[:120]
        desc = str(body.get("desc", "")).strip()[:300]
        url = clean_url(body.get("url"))
        photo = body.get("photo")
        if action == "wish_add":
            if not title:
                return fail("Впиши название")
            token = None
            if photo:
                token = save_image(photo)
                if not token:
                    return fail("Не удалось сохранить фото")
            db.execute(
                "INSERT INTO wishes(title, url, image, ts, descr, owner) VALUES(?, ?, ?, ?, ?, ?)",
                (title, url or None, token, now, desc or None, role),
            )
            db.commit()
            who = "Тёма добавил" if role == "me" else "Лера добавила"
            await notify("her" if role == "me" else "me", f"{e('wish')} {who} хотелку: {q(title)}")
        else:
            w = db.execute("SELECT image, owner FROM wishes WHERE id=?", (body.get("id"),)).fetchone()
            if not w:
                return fail("Хотелка не найдена", 404)
            if w[1] != role:
                return fail("Менять можно только свои хотелки", 403)
            image = w[0]
            if action == "wish_remove":
                drop_image(image)
                db.execute("DELETE FROM wishes WHERE id=?", (body.get("id"),))
                db.commit()
            else:
                if not title:
                    return fail("Впиши название")
                if photo:
                    token = save_image(photo)
                    if not token:
                        return fail("Не удалось сохранить фото")
                    drop_image(image)
                    image = token
                elif body.get("remove_photo"):
                    drop_image(image)
                    image = None
                db.execute(
                    "UPDATE wishes SET title=?, url=?, image=?, descr=? WHERE id=?",
                    (title, url or None, image, desc or None, body.get("id")),
                )
                db.commit()

    elif action in ("recipe_add", "recipe_edit", "recipe_remove"):
        if role != "her":
            return fail("Рецепты ведёт только Лера", 403)
        if action == "recipe_remove":
            rid = body.get("id")
            db.execute("DELETE FROM recipe_items WHERE recipe_id=?", (rid,))
            db.execute("DELETE FROM recipes WHERE id=?", (rid,))
            db.commit()
        else:
            title = " ".join(str(body.get("title", "")).split())[:80]
            items = clean_items(body.get("items"))
            if not title:
                return fail("Впиши название рецепта")
            if not items:
                return fail("Добавь хотя бы один продукт")
            if action == "recipe_add":
                rid = db.execute("INSERT INTO recipes(title, ts) VALUES(?, ?)", (title, now)).lastrowid
            else:
                rid = body.get("id")
                if not db.execute("SELECT 1 FROM recipes WHERE id=?", (rid,)).fetchone():
                    return fail("Рецепт не найден", 404)
                db.execute("UPDATE recipes SET title=? WHERE id=?", (title, rid))
                db.execute("DELETE FROM recipe_items WHERE recipe_id=?", (rid,))
            db.executemany("INSERT INTO recipe_items(recipe_id, name) VALUES(?, ?)", [(rid, n) for n in items])
            for n in items:
                learn("product", n)
            db.commit()

    elif action in ("note_add", "note_edit", "note_remove", "note_done", "note_toggle"):
        if preview:
            return fail("Режим просмотра: действия отключены", 403)
        title = body.get("title")
        title = " ".join(title.split())[:120] if isinstance(title, str) else ""
        blocks = clean_blocks(body.get("blocks"))
        text = json.dumps(blocks, ensure_ascii=False)
        todo = 1 if body.get("todo") else 0
        if action == "note_add":
            if not title and not blocks:
                return fail("Пустая заметка")
            new_note_id = db.execute(
                "INSERT INTO notes(owner, title, body, ts, upd, kind, todo) VALUES(?, ?, ?, ?, ?, 'blocks', ?)",
                (role, title, text, now, now, todo),
            ).lastrowid
            db.commit()
        else:
            n = db.execute("SELECT owner, kind, body FROM notes WHERE id=?", (body.get("id"),)).fetchone()
            if not n or n[0] != role:
                return fail("Заметка не найдена", 404)
            nid = body.get("id")
            if action == "note_remove":
                db.execute("DELETE FROM notes WHERE id=?", (nid,))
            elif action == "note_done":
                val = 1 if body.get("value") else 0
                db.execute("UPDATE notes SET done=?, done_ts=? WHERE id=?", (val, now if val else None, nid))
            elif action == "note_toggle":
                cur = load_blocks(n[1], n[2])
                bi, idx = body.get("block"), body.get("idx")
                if any(isinstance(v, bool) or not isinstance(v, int) for v in (bi, idx)):
                    return fail("Пункт не найден", 404)
                if not 0 <= bi < len(cur) or cur[bi]["type"] != "list" or not 0 <= idx < len(cur[bi]["items"]):
                    return fail("Пункт не найден", 404)
                chk = bool(body.get("checked"))
                cur[bi]["items"][idx]["c"] = chk
                cur[bi]["items"][idx]["ct"] = int(time.time() * 1000) if chk else 0
                db.execute("UPDATE notes SET body=?, kind='blocks' WHERE id=?", (json.dumps(cur, ensure_ascii=False), nid))
            else:
                if not title and not blocks:
                    return fail("Пустая заметка")
                db.execute("UPDATE notes SET title=?, body=?, kind='blocks', upd=?, todo=? WHERE id=?", (title, text, now, todo, nid))
            db.commit()

    elif action == "mood":
        if role != "her":
            return fail("Настроение ставит только Лера", 403)
        v = body.get("value")
        if v not in MOODS:
            return fail("Неизвестное настроение")
        prev = mood_info()
        db.execute(
            "INSERT INTO mood(id, value, ts) VALUES(1, ?, ?) ON CONFLICT(id) DO UPDATE SET value=excluded.value, ts=excluded.ts",
            (v, now),
        )
        db.commit()
        if not prev or prev["value"] != v:
            emoji, label, eid = MOODS[v]
            await notify("me", f'<tg-emoji emoji-id="{eid}">{emoji}</tg-emoji> Настроение Леры: {label.lower()}')

    elif action == "adjust":
        if role != "her":
            return fail("Рейтинг меняет только Лера", 403)
        delta = body.get("delta")
        if delta not in (1, -1) or isinstance(delta, bool):
            return fail("Неверное изменение")
        note = " ".join(str(body.get("note", "")).split())[:120]
        cur = rating_info()["value"]
        before = cur if cur is not None else 5.0
        rid = db.execute("INSERT INTO rating_adj(delta, note, ts) VALUES(?, ?, ?)", (delta, note, now)).lastrowid
        after = rating_info()["value"]
        if after == before:
            db.execute("DELETE FROM rating_adj WHERE id=?", (rid,))
            db.commit()
            return fail("Рейтинг уже на пределе")
        db.commit()
        word = "повысила" if delta > 0 else "понизила"
        text = f"{e('rate')} Лера {word} рейтинг: {fmt_r(before)} → {fmt_r(after)}"
        if note:
            text += f"\nПричина: {q(note)}"
        await notify("me", text)

    elif action == "unsuggest":
        if role != "her":
            return fail("Подсказки удаляет только Лера", 403)
        kind = "product" if body.get("kind") == "product" else "task"
        text = " ".join(str(body.get("text", "")).split())
        db.execute("DELETE FROM suggest WHERE kind=? AND key=?", (kind, text.lower()))
        db.commit()

    elif action == "askmood":
        if role != "me":
            return fail("Спрашивает только Тёма", 403)
        if not await ask_mood():
            return fail("Ты уже спрашивал недавно, подожди немного", 429)

    elif action == "preview":
        if role != "me":
            return fail("Нет доступа", 403)
        val = 1 if body.get("value") else 0
        db.execute("UPDATE users SET preview=? WHERE tg_id=?", (val, uid))
        db.commit()
        was, preview = preview, bool(val)
        if was and not preview:
            await notify("me", "Режим просмотра выключен")

    st = state(role, preview)
    if new_note_id:
        st["note_id"] = new_note_id
    return web.json_response(st)


# ---------- bot ----------
HELP = "Тёма, отправь /me\nЛера, отправь /her\nПотом открой приложение кнопкой «Задачи» рядом с полем ввода."


def role_of(uid):
    row = db.execute("SELECT role FROM users WHERE tg_id=?", (uid,)).fetchone()
    return row[0] if row else None


def kb_for(role):
    """Кнопки под полем ввода: у Тёмы «Как она», «Просмотр», «Код для входа», «Очистить»; у Леры «Код для входа», «Очистить»."""
    if role == "me":
        rows = [
            [KeyboardButton(text="Как она"), KeyboardButton(text="Просмотр")],
            [KeyboardButton(text="Код для входа"), KeyboardButton(text="Очистить")],
        ]
    elif role == "her":
        rows = [[KeyboardButton(text="Код для входа"), KeyboardButton(text="Очистить")]]
    else:
        return None
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True, is_persistent=True)


async def clear_old_commands():
    """Убирает меню команд, добавленное раньше: управление теперь кнопками."""
    try:
        await bot.delete_my_commands(scope=BotCommandScopeDefault())
    except Exception as ex:
        print("commands error:", ex)
    for (uid,) in db.execute("SELECT tg_id FROM users").fetchall():
        try:
            await bot.delete_my_commands(scope=BotCommandScopeChat(chat_id=uid))
        except Exception as ex:
            print("commands error:", ex)


async def set_menu(chat_id=None):
    """Кнопка приложения слева от поля ввода (для конкретного чата или по умолчанию)."""
    if not APP_URL:
        print("APP_URL не задан: кнопка приложения не появится")
        return
    try:
        await bot.set_chat_menu_button(
            chat_id=chat_id,
            menu_button=MenuButtonWebApp(text="Задачи", web_app=WebAppInfo(url=APP_URL)),
        )
    except Exception as ex:
        print("menu button error:", ex)


@dp.message(CommandStart())
async def start(m: Message):
    await set_menu(m.chat.id)
    await m.answer(HELP, reply_markup=kb_for(role_of(m.from_user.id)))


@dp.message(Command("me", "her"))
async def set_role(m: Message):
    role = "me" if m.text.startswith("/me") else "her"
    taken = user_of(role)
    if taken and taken != m.from_user.id:
        return await m.answer("Эта роль уже занята")
    db.execute("DELETE FROM users WHERE tg_id=?", (m.from_user.id,))
    db.execute("INSERT INTO users(tg_id, role) VALUES(?, ?)", (m.from_user.id, role))
    db.commit()
    await set_menu(m.chat.id)
    await m.answer("Готово: ты исполнитель" if role == "me" else "Готово: ты ставишь задачи", reply_markup=kb_for(role))


@dp.message(Command("code"))
@dp.message(F.text == "Код для входа")
async def login_code(m: Message):
    """Одноразовый код, чтобы войти в приложение на сайте, не из Telegram."""
    uid = m.from_user.id
    if role_of(uid) is None:
        await m.answer("Сначала отправь /me или /her")
        return
    code, ttl = issue_code(uid)
    await m.answer(f"Код для входа на сайте: <code>{code}</code>\nДействует {(ttl + 59) // 60} мин, подходит один раз.")


@dp.message(Command("how"))
@dp.message(F.text == "Как она")
async def how_she(m: Message):
    """Быстрая команда Тёмы: спросить у Леры, как она."""
    if role_of(m.from_user.id) != "me":
        return
    ok = await ask_mood()
    await m.answer("Спросил, Лера увидит сообщение" if ok else "Ты уже спрашивал недавно, подожди немного")


@dp.message(Command("view", "herview"))
@dp.message(F.text == "Просмотр")
async def her_view(m: Message):
    """Быстрая команда Тёмы: посмотреть приложение глазами Леры, только просмотр."""
    row = db.execute("SELECT role, preview FROM users WHERE tg_id=?", (m.from_user.id,)).fetchone()
    if not row or row[0] != "me":
        return
    new = 0 if row[1] else 1
    db.execute("UPDATE users SET preview=? WHERE tg_id=?", (new, m.from_user.id))
    db.commit()
    await m.answer(
        "Режим просмотра включён: открой приложение. Выйти можно кнопкой «Просмотр» или зажав плашку «Лера · просмотр»"
        if new
        else "Режим просмотра выключен"
    )


async def purge(chat_id, ids):
    try:
        await bot.delete_messages(chat_id, ids)
    except AttributeError:  # старый aiogram без deleteMessages
        for i in ids[-100:]:
            try:
                await bot.delete_message(chat_id, i)
            except Exception:
                pass
    except Exception as ex:
        print("clear error:", ex)


@dp.message(Command("clear"))
@dp.message(F.text == "Очистить")
async def clear_chat(m: Message):
    """Чистит чат (сообщения бота и твои команды), бот продолжает работать."""
    cur = m.message_id
    ids = list(range(max(1, cur - 2000), cur + 1))
    for i in range(0, len(ids), 100):
        await purge(m.chat.id, ids[i : i + 100])
    # это сообщение остаётся: на нём держатся кнопки под полем ввода
    await bot.send_message(m.chat.id, "Чат очищен", reply_markup=kb_for(role_of(m.from_user.id)))


# ---------- штрихкод Ozon: картинка и текст от Ozon превращаются в задачу ----------
OZON_PENDING = {}  # tg_id -> {"photo": file_id или None, "text": bool, "ts": время}
OZON_WAIT = 180  # картинка и текст должны прийти друг за другом в течение 3 минут


def is_ozon_text(text):
    t = (text or "").lower()
    return "штрихкод" in t and ("ozon" in t or "озон" in t)


async def make_ozon_task(m, file_id):
    token = uuid.uuid4().hex
    try:
        await bot.download(file_id, destination=os.path.join(IMG_DIR, token + ".jpg"))
    except Exception as ex:
        print("ozon download error:", ex)
        await m.answer("Не получилось скачать картинку, отправь ещё раз")
        return
    due = int(time.time()) + 86400  # штрихкод действует один день
    db.execute(
        "INSERT INTO tasks(title, due, kind, descr, image) VALUES(?, ?, 'task', ?, ?)",
        ("Забрать Ozon", due, "Штрихкод действует один день", token),
    )
    db.commit()
    await m.answer(f"{e('new')} Создал задачу: забрать Ozon, срок {fmt_due(due)}")
    me = user_of("me")
    if me and me != m.from_user.id:
        try:
            await bot.send_photo(me, file_id, caption=f"{e('new')} Новая задача: забрать Ozon\nСрок: {fmt_due(due)}")
        except Exception as ex:
            print("notify error:", ex)


@dp.message(F.photo)
async def ozon_photo(m: Message):
    uid = m.from_user.id
    if role_of(uid) is None:
        return
    fid = m.photo[-1].file_id
    if is_ozon_text(m.caption):
        OZON_PENDING.pop(uid, None)
        await make_ozon_task(m, fid)
        return
    now = time.time()
    st = OZON_PENDING.get(uid)
    if st and st["text"] and now - st["ts"] < OZON_WAIT:
        OZON_PENDING.pop(uid, None)
        await make_ozon_task(m, fid)
        return
    OZON_PENDING[uid] = {"photo": fid, "text": False, "ts": now}


@dp.message(F.text)
async def ozon_text(m: Message):
    uid = m.from_user.id
    if role_of(uid) is None or not is_ozon_text(m.text):
        return
    now = time.time()
    st = OZON_PENDING.get(uid)
    if st and st["photo"] and now - st["ts"] < OZON_WAIT:
        OZON_PENDING.pop(uid, None)
        await make_ozon_task(m, st["photo"])
        return
    OZON_PENDING[uid] = {"photo": None, "text": True, "ts": now}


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
    app = web.Application(client_max_size=4 * 1024 * 1024)
    app.router.add_get("/", index)
    app.router.add_get("/icon.png", icon)
    app.router.add_get("/icon-512.png", icon)
    app.router.add_post("/api", api)
    app.router.add_post("/login", login)
    app.router.add_get("/wimg/{name}", wimg)
    app.router.add_get("/emoji/{name}", emoji_file)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    print("web server on port", PORT)

    await bot.delete_webhook()
    await set_menu()
    await clear_old_commands()
    await load_gift()
    for (uid,) in db.execute("SELECT tg_id FROM users").fetchall():
        await set_menu(uid)
    asyncio.create_task(reminders())
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
