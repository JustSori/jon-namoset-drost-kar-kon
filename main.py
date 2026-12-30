import asyncio
import csv
import os
import re
import sqlite3
import threading
import time
from datetime import datetime
from html import escape

from aiogram import Bot, Dispatcher, F, types
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BotCommand,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQueryResultCachedAudio,
    InlineQueryResultsButton,
)
from aiohttp import web

TOKEN = os.getenv("BOT_TOKEN")
if not TOKEN:
    raise ValueError("BOT_TOKEN تنظیم نشده است.")

ADMIN_IDS = [
    int(x) for x in os.getenv("ADMIN_ID", "0").split(",")
    if x.strip().lstrip("-").isdigit()
]
DAILY_LIMIT = int(os.getenv("DAILY_LIMIT", "20"))
MAX_FILE_SIZE = int(os.getenv("MAX_FILE_SIZE", str(20 * 1024 * 1024)))
MAX_DURATION = int(os.getenv("MAX_DURATION", "900"))
OUT_BITRATE = os.getenv("OUT_BITRATE", "192")
GROUP_AUTO = os.getenv("GROUP_AUTO", "1") == "1"

TMP_DIR = "tmp"
os.makedirs(TMP_DIR, exist_ok=True)

BOT_USERNAME = ""
MAINTENANCE_KEY = "maintenance"

DB = "bot.db"
DB_LOCK = threading.RLock()  # اصلاح: RLock برای جلوگیری از deadlock در فراخوانی‌های تو‌در‌تو
con = sqlite3.connect(DB, check_same_thread=False, timeout=30)
cur = con.cursor()

FFMPEG_SEM = asyncio.Semaphore(2)
ffmpeg_procs = {}
processing = {}          # user_id -> asyncio.Event برای لغو
broadcast_tasks = {}
broadcast_cancel = set()
broadcast_wait = set()

user_files = {}
channel_files = {}
user_nav = {}

try:
    from aiogram.client.default import DefaultBotProperties
    bot = Bot(token=TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
except ImportError:
    bot = Bot(token=TOKEN, parse_mode="HTML")

dp = Dispatcher()


def q_one(sql, params=()):
    with DB_LOCK:
        cur.execute(sql, params)
        return cur.fetchone()


def q_all(sql, params=()):
    with DB_LOCK:
        cur.execute(sql, params)
        return cur.fetchall()


def q_exec(sql, params=()):
    with DB_LOCK:
        cur.execute(sql, params)
        rowid = cur.lastrowid
        con.commit()
        return rowid


def init_db():
    with DB_LOCK:
        con.execute("PRAGMA journal_mode=WAL;")
        con.execute("PRAGMA synchronous=NORMAL;")
        cur.executescript("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                name TEXT,
                start_count INTEGER DEFAULT 0,
                joined_at INTEGER DEFAULT 0,
                last_seen INTEGER DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS stats (
                key TEXT PRIMARY KEY,
                value INTEGER DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS effect_stats (
                effect TEXT PRIMARY KEY,
                count INTEGER DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                file_id TEXT,
                track TEXT,
                performer TEXT,
                file_name TEXT,
                thumb_id TEXT,
                duration INTEGER,
                effect TEXT DEFAULT '',
                created INTEGER
            );
            CREATE TABLE IF NOT EXISTS favorites (
                user_id INTEGER,
                hist_id INTEGER,
                created INTEGER,
                PRIMARY KEY (user_id, hist_id)
            );
            CREATE TABLE IF NOT EXISTS outputs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                file_id TEXT,
                track TEXT,
                performer TEXT,
                effect TEXT,
                duration INTEGER,
                created INTEGER
            );
            CREATE TABLE IF NOT EXISTS bans (
                user_id INTEGER PRIMARY KEY,
                reason TEXT,
                created INTEGER
            );
            CREATE INDEX IF NOT EXISTS idx_out_user ON outputs(user_id, id);
            INSERT OR IGNORE INTO stats VALUES ('processed', 0);
            INSERT OR IGNORE INTO stats VALUES ('maintenance', 0);
        """)
        con.commit()

        cols = {r[1] for r in cur.execute("PRAGMA table_info(users)").fetchall()}
        if "joined_at" not in cols:
            cur.execute("ALTER TABLE users ADD COLUMN joined_at INTEGER DEFAULT 0")
        if "last_seen" not in cols:
            cur.execute("ALTER TABLE users ADD COLUMN last_seen INTEGER DEFAULT 0")
        con.commit()


init_db()

ORDER = [
    "slowed", "slowed_reverb", "speedup", "nightcore", "daycore",
    "phonk", "bass", "reverb", "vapor", "lofi", "8d", "demon",
]

EFFECT_EMOJI = {
    "slowed": "🐌", "slowed_reverb": "🎧", "speedup": "⚡️",
    "nightcore": "🌃", "daycore": "☀️", "phonk": "🚗",
    "bass": "🔊", "reverb": "🌊", "vapor": "💜",
    "lofi": "☕", "8d": "🎩", "demon": "😈",
}

EFFECT_FA = {
    "slowed": "Slowed", "slowed_reverb": "Slowed + Reverb",
    "speedup": "Speed Up", "nightcore": "Nightcore",
    "daycore": "Daycore", "phonk": "Phonk", "bass": "Bass Boost",
    "reverb": "Reverb", "vapor": "Vaporwave", "lofi": "Lofi",
    "8d": "8D", "demon": "Demon",
}

SUFFIX = {
    "slowed": "slowed", "slowed_reverb": "slowed + reverb",
    "speedup": "sped up", "nightcore": "nightcore",
    "daycore": "daycore", "phonk": "phonk", "bass": "bass boosted",
    "reverb": "reverb", "vapor": "vaporwave", "lofi": "lofi",
    "8d": "8d audio", "demon": "demon",
}

PARTS = {
    "slowed": "asetrate=44100*0.85,aresample=44100",
    "slowed_reverb": "asetrate=44100*0.85,aresample=44100,aecho=0.8:0.9:1000:0.3",
    "speedup": "asetrate=44100*1.25,aresample=44100",
    "nightcore": "asetrate=44100*1.30,aresample=44100,treble=g=4:f=12000",
    "daycore": "asetrate=44100*0.75,aresample=44100,lowpass=f=10000",
    "phonk": "asetrate=44100*0.9,aresample=44100,bass=g=12:f=110:w=0.6,treble=g=5:f=8000",
    "bass": "bass=g=14:f=110:w=0.6,acompressor=threshold=-18dB:ratio=3:attack=20:release=200",
    "reverb": "aecho=0.8:0.9:1000:0.3,aecho=0.8:0.9:500:0.2",
    "vapor": "asetrate=44100*0.7,aresample=44100,lowpass=f=3200,vibrato=f=5:d=0.6",
    "lofi": "lowpass=f=3500,aecho=0.7:0.5:40:0.3",
    "8d": "aformat=channel_layouts=stereo,apulsator=hz=0.12",
    "demon": "asetrate=44100*0.65,aresample=44100,bass=g=10:f=100:w=0.8",
}

SPEED_FACTOR = {
    "slowed": 1 / 0.85, "slowed_reverb": 1 / 0.85,
    "speedup": 1 / 1.25, "nightcore": 1 / 1.30,
    "daycore": 1 / 0.75, "phonk": 1 / 0.9,
    "vapor": 1 / 0.7, "demon": 1 / 0.65,
}

ALLOWED_EXTS = (".mp3", ".wav", ".ogg", ".m4a", ".flac")


def is_admin(uid: int) -> bool:
    return uid in ADMIN_IDS


def is_maintenance() -> bool:
    # اصلاح: حالت تعمیر در دیتابیس ذخیره می‌شود و با ری‌استارت از بین نمی‌رود
    row = q_one("SELECT value FROM stats WHERE key=?", (MAINTENANCE_KEY,))
    return bool(row and row[0])


def set_maintenance(value: bool):
    q_exec(
        "INSERT INTO stats(key,value) VALUES(?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (MAINTENANCE_KEY, 1 if value else 0),
    )


def eff_list(key):
    return [e for e in (key or "").split("+") if e]


def eff_fa(key):
    return " + ".join(EFFECT_FA.get(e, e) for e in eff_list(key)) or "—"


def eff_em(key, default="🎧"):
    return "".join(EFFECT_EMOJI.get(e, "") for e in eff_list(key)) or default


def build_filter(effect):
    return ",".join(["aresample=44100", PARTS[effect], "volume=3dB", "alimiter=limit=0.95"])


def duration_factor(effect):
    return SPEED_FACTOR.get(effect, 1.0)


def esc(s):
    return escape(str(s or ""))


def clean_meta(s):
    # اصلاح: حذف خط جدید و کاراکترهای مشکل‌ساز از متادیتای FFmpeg
    return re.sub(r'[\r\n"]+', " ", str(s or "")).strip()


def box(stage, body, footer=""):
    t = f"{stage}\n\n<blockquote>{body}</blockquote>"
    if footer:
        t += f"\n\n<blockquote>{footer}</blockquote>"
    return t


def day_start_ts():
    d = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    return int(d.timestamp())


def touch_user(uid):
    try:
        q_exec("UPDATE users SET last_seen=? WHERE user_id=?", (int(time.time()), uid))
    except Exception:
        pass


def add_user(u: types.User, start=False):
    now = int(time.time())
    q_exec(
        "INSERT OR IGNORE INTO users (user_id, username, name, start_count, joined_at, last_seen) "
        "VALUES (?,?,?,?,?,?)",
        (u.id, u.username or "", u.first_name or "", 0, now, now),
    )
    q_exec(
        "UPDATE users SET username=?, name=?, start_count=start_count+?, last_seen=? WHERE user_id=?",
        (u.username or "", u.first_name or "", 1 if start else 0, now, u.id),
    )
    q_exec(
        "UPDATE users SET joined_at=? WHERE user_id=? AND (joined_at IS NULL OR joined_at=0)",
        (now, u.id),
    )


def is_banned(uid):
    return q_one("SELECT 1 FROM bans WHERE user_id=?", (uid,)) is not None


def ban_user(uid, reason=""):
    q_exec(
        "INSERT OR REPLACE INTO bans (user_id, reason, created) VALUES (?,?,?)",
        (uid, reason, int(time.time())),
    )


def unban_user(uid):
    q_exec("DELETE FROM bans WHERE user_id=?", (uid,))


def get_bans():
    return q_all("SELECT user_id, reason FROM bans ORDER BY created DESC")


def today_count(uid):
    row = q_one(
        "SELECT COUNT(*) FROM outputs WHERE user_id=? AND created>=?",
        (uid, day_start_ts()),
    )
    return (row[0] or 0) if row else 0


def check_limit(uid):
    if DAILY_LIMIT <= 0:
        return True, 0
    c = today_count(uid)
    return c < DAILY_LIMIT, c


def get_stats():
    total = q_one("SELECT COUNT(*) FROM users")[0] or 0
    starts = q_one("SELECT COALESCE(SUM(start_count),0) FROM users")[0] or 0
    row = q_one("SELECT value FROM stats WHERE key='processed'")
    proc = row[0] if row else 0
    return total, starts, proc


def get_daily_stats():
    ds = day_start_ts()
    new_users = q_one("SELECT COUNT(*) FROM users WHERE joined_at>=?", (ds,))[0] or 0
    songs_today = q_one("SELECT COUNT(*) FROM history WHERE created>=?", (ds,))[0] or 0
    made_today = q_one("SELECT COUNT(*) FROM outputs WHERE created>=?", (ds,))[0] or 0
    active = q_one("SELECT COUNT(DISTINCT user_id) FROM history WHERE created>=?", (ds,))[0] or 0
    top = q_all(
        "SELECT effect, COUNT(*) c FROM outputs WHERE created>=? "
        "GROUP BY effect ORDER BY c DESC LIMIT 3",
        (ds,),
    )
    return new_users, songs_today, made_today, active, top


def get_all_users():
    return [r[0] for r in q_all("SELECT user_id FROM users")]


def get_effect_stats():
    return q_all("SELECT effect, count FROM effect_stats ORDER BY count DESC")


def inc_usage(effect):
    with DB_LOCK:
        cur.execute("UPDATE stats SET value=value+1 WHERE key='processed'")
        cur.execute("INSERT OR IGNORE INTO effect_stats (effect, count) VALUES (?,0)", (effect,))
        cur.execute("UPDATE effect_stats SET count=count+1 WHERE effect=?", (effect,))
        con.commit()


def add_history(user_id, info):
    hid = q_exec(
        "INSERT INTO history (user_id, file_id, track, performer, file_name, thumb_id, duration, effect, created) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (
            user_id,
            info["file_id"],
            info.get("title") or os.path.splitext(info.get("file_name", "music"))[0],
            info.get("performer") or "نامشخص",
            info.get("file_name") or "",
            info.get("thumb_id") or "",
            info.get("duration") or 0,
            "",
            int(time.time()),
        ),
    )
    with DB_LOCK:
        cur.execute(
            """DELETE FROM history WHERE user_id=? AND id NOT IN
               (SELECT id FROM history WHERE user_id=? ORDER BY created DESC, id DESC LIMIT 10)
               AND id NOT IN (SELECT hist_id FROM favorites WHERE user_id=?)""",
            (user_id, user_id, user_id),
        )
        con.commit()
    return hid


def set_hist_effect(hid, effect):
    if hid:
        q_exec("UPDATE history SET effect=? WHERE id=?", (effect, hid))


def add_output(user_id, file_id, track, performer, effect, duration):
    q_exec(
        "INSERT INTO outputs (user_id, file_id, track, performer, effect, duration, created) VALUES (?,?,?,?,?,?,?)",
        (user_id, file_id, track, performer, effect, duration or 0, int(time.time())),
    )
    with DB_LOCK:
        cur.execute(
            "DELETE FROM outputs WHERE user_id=? AND id NOT IN "
            "(SELECT id FROM outputs WHERE user_id=? ORDER BY id DESC LIMIT 50)",
            (user_id, user_id),
        )
        con.commit()


def get_outputs(user_id, query="", limit=30):
    like = f"%{query}%"
    return q_all(
        "SELECT id, file_id, track, performer, effect FROM outputs "
        "WHERE user_id=? AND (track LIKE ? OR performer LIKE ?) ORDER BY id DESC LIMIT ?",
        (user_id, like, like, limit),
    )


def get_history(user_id):
    return q_all(
        "SELECT id, file_id, track, performer, file_name, thumb_id, duration, effect "
        "FROM history WHERE user_id=? ORDER BY created DESC, id DESC",
        (user_id,),
    )


def get_history_row(hid, uid):
    return q_one(
        "SELECT file_id, track, performer, file_name, thumb_id, duration FROM history WHERE id=? AND user_id=?",
        (hid, uid),
    )


def is_fav(uid, hid):
    return q_one("SELECT 1 FROM favorites WHERE user_id=? AND hist_id=?", (uid, hid)) is not None


def toggle_fav(uid, hid):
    if is_fav(uid, hid):
        q_exec("DELETE FROM favorites WHERE user_id=? AND hist_id=?", (uid, hid))
        return False
    q_exec(
        "INSERT OR IGNORE INTO favorites (user_id, hist_id, created) VALUES (?,?,?)",
        (uid, hid, int(time.time())),
    )
    return True


def get_favs(uid):
    return q_all(
        """SELECT h.id, h.file_id, h.track, h.performer, h.file_name, h.thumb_id, h.duration, h.effect
           FROM favorites f JOIN history h ON h.id=f.hist_id
           WHERE f.user_id=? ORDER BY f.created DESC""",
        (uid,),
    )


def get_user_profile(user_id):
    row = q_one(
        "SELECT username, name, start_count, joined_at FROM users WHERE user_id=?",
        (user_id,),
    )
    if not row:
        return None
    username, name, starts, joined = row
    songs = q_one("SELECT COUNT(*) FROM history WHERE user_id=?", (user_id,))[0] or 0
    made = q_one("SELECT COUNT(*) FROM outputs WHERE user_id=?", (user_id,))[0] or 0
    top_row = q_one(
        "SELECT effect, COUNT(*) c FROM outputs WHERE user_id=? GROUP BY effect ORDER BY c DESC LIMIT 1",
        (user_id,),
    )
    top_effect = top_row[0] if top_row else ""
    favc = q_one("SELECT COUNT(*) FROM favorites WHERE user_id=?", (user_id,))[0] or 0

    try:
        jdate = datetime.fromtimestamp(joined).strftime("%Y/%m/%d") if joined else "نامشخص"
    except Exception:
        jdate = "نامشخص"

    _, tc = check_limit(user_id)
    left = max(DAILY_LIMIT - tc, 0) if DAILY_LIMIT > 0 else "نامحدود"
    return {
        "username": username or "", "name": name or "", "starts": starts or 0,
        "joined": jdate, "songs": songs, "made": made,
        "top": top_effect, "favc": favc, "left": left,
    }


def build_profile_text(p, user_id):
    if not p:
        return box("👤 پروفایل من", "هنوز پروفایلی ثبت نشده. /start رو بزن.")
    fav = f"{eff_em(p['top'])} {eff_fa(p['top'])}" if p["top"] else "—"
    uname = f"@{esc(p['username'])}" if p["username"] else "—"
    body = (
        f"👤 نام: <b>{esc(p['name'])}</b>\n"
        f"🆔 آیدی: <code>{user_id}</code>\n"
        f"🔗 یوزرنیم: {uname}\n"
        f"📅 عضویت: {p['joined']}\n"
        f"🎶 آهنگ‌ها: {p['songs']} | 🎧 ساخته‌ها: {p['made']}\n"
        f"❤️ علاقه‌مندی‌ها: {p['favc']}\n"
        f"⭐ محبوب‌ترین افکت: {fav}\n"
        f"📊 سهم امروز: {p['left']}"
    )
    return box("👤 پروفایل من", body, "👇 از دکمه‌ها استفاده کن")


def time_ago(ts):
    if not ts:
        return "نامشخص"
    diff = int(time.time()) - ts
    if diff < 60:
        return f"{diff} ثانیه پیش"
    if diff < 3600:
        return f"{diff // 60} دقیقه پیش"
    if diff < 86400:
        return f"{diff // 3600} ساعت پیش"
    return f"{diff // 86400} روز پیش"


def get_recent_users(limit=20, offset=0):
    return q_all(
        "SELECT user_id, username, name, last_seen FROM users ORDER BY last_seen DESC LIMIT ? OFFSET ?",
        (limit, offset),
    )


def get_active_today(limit=50):
    ds = day_start_ts()
    ids = [r[0] for r in q_all(
        "SELECT DISTINCT user_id FROM history WHERE created>=? ORDER BY created DESC LIMIT ?",
        (ds, limit),
    )]
    out = []
    for uid in ids:
        r = q_one("SELECT username, name, last_seen FROM users WHERE user_id=?", (uid,))
        out.append((uid, r[0], r[1], r[2]) if r else (uid, "", "", 0))
    return out


def search_users_q(q, limit=20):
    like = f"%{q}%"
    return q_all(
        "SELECT user_id, username, name, last_seen FROM users "
        "WHERE CAST(user_id AS TEXT) LIKE ? OR username LIKE ? OR name LIKE ? "
        "ORDER BY last_seen DESC LIMIT ?",
        (like, like, like, limit),
    )


def format_users_text(rows, offset, total):
    if not rows:
        return box("👥 کاربران", "کاربری نیست.")
    lines = []
    for i, (uid, uname, name, last) in enumerate(rows, offset + 1):
        try:
            dt = datetime.fromtimestamp(last).strftime("%Y/%m/%d %H:%M") if last else "نامشخص"
        except Exception:
            dt = "نامشخص"
        un = f"@{esc(uname)}" if uname else "—"
        lines.append(
            f"{i}. <b>{esc(name) or '—'}</b> | {un}\n"
            f"🆔 <code>{uid}</code>\n🕒 {dt} ({time_ago(last)})"
        )
    return box("👥 کاربران اخیر", f"👤 کل: {total}\n\n" + "\n\n".join(lines))


def is_private(m):
    return m.chat.type == "private"


async def clear_nav(chat_id, user_id, keep_id=None):
    if chat_id < 0:
        return
    for mid in user_nav.get((chat_id, user_id), []):
        if keep_id and mid == keep_id:
            continue
        try:
            await bot.delete_message(chat_id, mid)
        except Exception:
            pass
    user_nav[(chat_id, user_id)] = [keep_id] if keep_id else []


async def nav_push(chat_id, user_id, msg_id):
    if chat_id < 0:
        return
    lst = user_nav.get((chat_id, user_id), [])
    lst.append(msg_id)
    user_nav[(chat_id, user_id)] = lst[-5:]


async def try_delete(chat_id, msg_id):
    try:
        await bot.delete_message(chat_id, msg_id)
    except Exception:
        pass


async def show(c: types.CallbackQuery, text, kb=None):
    if c.message is None:
        return None
    try:
        await c.message.edit_text(text, reply_markup=kb)
        return c.message
    except TelegramBadRequest as e:
        if "not modified" in str(e).lower():
            return c.message
    except Exception:
        pass
    return await c.message.answer(text, reply_markup=kb)


def cleanup(*paths):
    for p in paths:
        try:
            if p and os.path.exists(p):
                os.remove(p)
        except Exception:
            pass


def cleanup_old_tmp(hours=1):
    now = time.time()
    try:
        for f in os.listdir(TMP_DIR):
            fp = os.path.join(TMP_DIR, f)
            try:
                if os.path.isfile(fp) and now - os.path.getmtime(fp) > hours * 3600:
                    os.remove(fp)
            except Exception:
                pass
    except Exception:
        pass


async def periodic_cleanup():
    while True:
        await asyncio.sleep(3600)
        cleanup_old_tmp(1)


def ensure_file(uid):
    if uid in user_files:
        return user_files[uid]
    rows = get_history(uid)
    if not rows:
        return None
    hid, fid, track, perf, fn, th, dur, eff = rows[0]
    user_files[uid] = {
        "file_id": fid, "title": track, "performer": perf,
        "file_name": fn or "music.mp3", "thumb_id": th or None,
        "duration": dur or 0, "hid": hid,
    }
    return user_files[uid]


def build_names(info, effect):
    suffix = f"({SUFFIX.get(effect, effect)})"
    orig = info.get("title") or os.path.splitext(info.get("file_name", "music"))[0]
    orig = (orig or "").strip() or "music"
    safe = re.sub(r'[\\/:*?"<>|]', "", orig) or "music"
    return f"{orig} {suffix}", info.get("performer") or orig, f"{safe} {suffix}.mp3"


def get_start_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="👤 پروفایل من", callback_data="show_profile")],
        [
            InlineKeyboardButton(text="🎶 آهنگ‌های من", callback_data="show_history"),
            InlineKeyboardButton(text="❤️ علاقه‌مندی‌ها", callback_data="show_favs"),
        ],
        [InlineKeyboardButton(text="📖 راهنما", callback_data="show_help")],
        [InlineKeyboardButton(text="🎧 مشاهده افکت‌ها", callback_data="show_effects")],
    ])


def get_profile_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎶 آهنگ‌های من", callback_data="show_history")],
        [InlineKeyboardButton(text="❤️ علاقه‌مندی‌ها", callback_data="show_favs")],
        [InlineKeyboardButton(text="🎧 مشاهده افکت‌ها", callback_data="show_effects")],
        [InlineKeyboardButton(text="❌ بستن", callback_data="cancel_action")],
    ])


def effects_kb_personal(uid):
    rows, row = [], []
    for e in ORDER:
        row.append(InlineKeyboardButton(text=f"{EFFECT_EMOJI[e]} {EFFECT_FA[e]}", callback_data=f"fx:{e}:{uid}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton(text="❌ انصراف", callback_data=f"cx:{uid}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def effects_kb_channel(chat_id, msg_id):
    rows, row = [], []
    for e in ORDER:
        row.append(InlineKeyboardButton(text=f"{EFFECT_EMOJI[e]} {EFFECT_FA[e]}", callback_data=f"ch:{e}:{chat_id}:{msg_id}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def menu_payload_personal(uid):
    info = user_files.get(uid) or {}
    body = (
        f"🎵 <b>{esc(info.get('title'))}</b>\n"
        f"👤 {esc(info.get('performer')) or 'نامشخص'}\n\n"
        "👇 فقط روی <b>یکی</b> بزن تا ساخته بشه:"
    )
    return box("🎛 انتخاب افکت", body), effects_kb_personal(uid)


def menu_payload_channel(chat_id, msg_id):
    info = channel_files.get((chat_id, msg_id)) or {}
    body = f"🎵 <b>{esc(info.get('title'))}</b>\n👇 روی یکی بزن:"
    return box("🎛 انتخاب افکت", body), effects_kb_channel(chat_id, msg_id)


def back_kb_personal(uid):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎛 بازگشت به افکت‌ها", callback_data=f"menu:{uid}")]
    ])


def get_admin_panel():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📊 آمار کلی", callback_data="admin_stats")],
        [InlineKeyboardButton(text="📅 آمار امروز", callback_data="admin_daily")],
        [InlineKeyboardButton(text="👥 کاربران اخیر", callback_data="admin_users_0")],
        [InlineKeyboardButton(text="🔥 فعال‌های امروز", callback_data="admin_active")],
        [InlineKeyboardButton(text="🎯 تحلیل افکت‌ها", callback_data="admin_effects")],
        [InlineKeyboardButton(text="⛔ لیست بن", callback_data="admin_bans")],
        [InlineKeyboardButton(text="📣 ارسال همگانی", callback_data="admin_broadcast")],
    ])


def get_cancel_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ انصراف", callback_data="cancel_broadcast")]
    ])


def build_history_keyboard(rows, uid):
    kb = []
    for (hid, fid, track, perf, fn, th, dur, eff) in rows:
        em = eff_em(eff, "🎵") if eff else "🎵"
        heart = "❤️" if is_fav(uid, hid) else "🤍"
        kb.append([
            InlineKeyboardButton(text=f"{em} {track[:22]}", callback_data=f"hist_{hid}"),
            InlineKeyboardButton(text=heart, callback_data=f"fav_{hid}"),
        ])
    kb.append([InlineKeyboardButton(text="❌ انصراف", callback_data="cancel_action")])
    return InlineKeyboardMarkup(inline_keyboard=kb)


def format_history_text(rows):
    lines = []
    for i, (hid, fid, track, perf, fn, th, dur, eff) in enumerate(rows, 1):
        if eff:
            lines.append(
                f"{i}. {eff_em(eff)} <b>{esc(track)}</b>\n👤 {esc(perf)}\n🎛 آخرین افکت: {eff_fa(eff)}"
            )
        else:
            lines.append(f"{i}. 🎵 <b>{esc(track)}</b>\n👤 {esc(perf)}\n⏳ بدون افکت")
    return box("🎶 آهنگ‌های من", "\n\n".join(lines), "برای انتخاب روی اسم بزن، برای علاقه‌مندی روی 🤍 بزن")


def format_fav_text(rows):
    if not rows:
        return box("❤️ علاقه‌مندی‌ها", "هنوز چیزی به علاقه‌مندی‌ها اضافه نکردی.")
    lines = []
    for i, (hid, fid, track, perf, fn, th, dur, eff) in enumerate(rows, 1):
        em = eff_em(eff, "🎵") if eff else "🎵"
        lines.append(f"{i}. {em} <b>{esc(track)}</b>\n👤 {esc(perf)}")
    return box("❤️ علاقه‌مندی‌ها", "\n\n".join(lines))


def format_daily_text():
    nu, songs, made, active, top = get_daily_stats()
    t = (
        "\n".join([f"{eff_em(e)} {eff_fa(e)}: {c}" for e, c in top])
        if top else "هنوز فعالیتی ثبت نشده."
    )
    return box(
        "📅 آمار امروز",
        f"🆕 کاربران جدید: {nu}\n🎶 آهنگ امروز: {songs}\n🎧 خروجی امروز: {made}\n🔥 کاربران فعال: {active}",
        f"⭐ تاپ امروز:\n{t}",
    )


def ok_file(p):
    return bool(p) and os.path.exists(p) and os.path.getsize(p) > 0


async def run_ff(user_id, cmd):
    # اصلاح: خطای FFmpeg در فایل لاگ ذخیره می‌شود تا قابل پیگیری باشد
    log_path = os.path.join(TMP_DIR, f"ffmpeg_{user_id}_{int(time.time()*1000)}.log")
    log_file = open(log_path, "wb")
    p = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.DEVNULL, stderr=log_file
    )
    ffmpeg_procs[user_id] = p
    try:
        await p.wait()
        return p.returncode
    finally:
        ffmpeg_procs.pop(user_id, None)
        try:
            log_file.close()
        except Exception:
            pass
        # لاگ را فقط وقتی خطا رخ داده نگه می‌داریم؛ در موفقیت حذف می‌شود
        if p.returncode == 0:
            cleanup(log_path)
        else:
            print(f"FFmpeg error log: {log_path}", flush=True)


async def extract_cover_from_input(in_path, tag):
    out = os.path.join(TMP_DIR, f"thumb_embed_{tag}.jpg")
    cmd = ["ffmpeg", "-y", "-i", in_path, "-map", "0:v", "-vframes", "1", "-q:v", "5", out]
    p = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.DEVNULL, stderr=asyncio.DEVNULL
    )
    await p.wait()
    if ok_file(out):
        return out
    cleanup(out)
    return None


async def _square_thumb(src, fixed):
    cmd = [
        "ffmpeg", "-y", "-i", src,
        "-vf", "scale=320:320:force_original_aspect_ratio=increase,crop=320:320",
        "-q:v", "9", fixed,
    ]
    p = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.DEVNULL, stderr=asyncio.DEVNULL
    )
    await p.wait()
    return os.path.exists(fixed) and 0 < os.path.getsize(fixed) < 200 * 1024


async def make_thumb(info, tag, in_path=None):
    raw = os.path.join(TMP_DIR, f"thumb_raw_{tag}.jpg")
    fixed = os.path.join(TMP_DIR, f"thumb_{tag}.jpg")
    try:
        if info.get("thumb_id"):
            tfile = await bot.get_file(info["thumb_id"])
            await bot.download_file(tfile.file_path, destination=raw)
            ok = await _square_thumb(raw, fixed)
            cleanup(raw)
            return fixed if ok else None
        if in_path and os.path.exists(in_path):
            ext = await extract_cover_from_input(in_path, tag)
            if not ext:
                return None
            ok = await _square_thumb(ext, fixed)
            cleanup(ext)
            return fixed if ok else None
        return None
    except Exception:
        return None


async def animate_progress(message, effect, stop_event, state):
    emoji = EFFECT_EMOJI.get(effect, "🎧")
    fa = EFFECT_FA.get(effect, effect)
    spinners = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]
    i = 0
    total = 12
    start = time.time()
    while not stop_event.is_set():
        elapsed = time.time() - start
        pct = min(5 + int(elapsed * 2), 97)
        filled = int(pct / 100 * total)
        bar = "▰" * filled + "▱" * (total - filled)
        spin = spinners[i % len(spinners)]
        txt = (
            f"{emoji} <b>در حال ساخت...</b> {spin}\n\n"
            f"<blockquote>🎛 افکت: <b>{fa}</b>\n📀 کیفیت: <b>{OUT_BITRATE}kbps</b></blockquote>\n\n"
            f"{bar}  <b>{pct}٪</b>\n\n<blockquote>🎶 لطفا صبر کن... /cancel برای لغو</blockquote>"
        )
        try:
            await message.edit_text(txt)
        except Exception:
            pass
        i += 1
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=1.0)
        except asyncio.TimeoutError:
            pass

    # اصلاح: پیام «تکمیل شد» فقط در موفقیت واقعی نمایش داده می‌شود
    if state.get("ok"):
        try:
            await message.edit_text(
                f"✅ <b>تکمیل شد!</b> 🎉\n\n{'▰' * total}  <b>۱۰۰٪</b>\n\n<blockquote>🎧 در حال ارسال...</blockquote>"
            )
        except Exception:
            pass


async def run_effect_full(chat_id, clicker_id, status_msg, info, effect, who="", hist_id=None, after_kb=None):
    if clicker_id in processing:
        try:
            await status_msg.edit_text(box("⏳ صبر کن", "یه پردازش در حال انجامه، تموم شد دوباره بزن."))
        except Exception:
            pass
        return

    cancel_event = asyncio.Event()
    processing[clicker_id] = cancel_event

    tag = f"{clicker_id}_{int(time.time() * 1000)}"
    in_path = os.path.join(TMP_DIR, f"in_{tag}.mp3")
    out_path = os.path.join(TMP_DIR, f"out_{tag}.mp3")
    thumb_path = None
    stop = asyncio.Event()
    state = {"ok": False}
    anim = asyncio.create_task(animate_progress(status_msg, effect, stop, state))

    try:
        async with FFMPEG_SEM:
            if cancel_event.is_set():
                raise asyncio.CancelledError()

            title, performer, fname = build_names(info, effect)
            meta = [
                "-metadata", f"title={clean_meta(title)}",
                "-metadata", f"artist={clean_meta(performer)}",
            ]
            f = await bot.get_file(info["file_id"])
            await bot.download_file(f.file_path, destination=in_path)
            thumb_path = await make_thumb(info, tag, in_path)
            filt = build_filter(effect)

            if thumb_path and os.path.exists(thumb_path):
                cmd = (
                    ["ffmpeg", "-y", "-nostdin", "-loglevel", "error", "-i", in_path, "-i", thumb_path,
                     "-filter:a", filt, "-map", "0:a", "-map", "1:v",
                     "-c:a", "libmp3lame", "-b:a", f"{OUT_BITRATE}k",
                     "-c:v", "mjpeg", "-disposition:v", "attached_pic",
                     "-id3v2_version", "3", "-write_id3v2", "1"]
                    + meta + [out_path]
                )
            else:
                cmd = (
                    ["ffmpeg", "-y", "-nostdin", "-loglevel", "error", "-i", in_path,
                     "-filter:a", filt, "-c:a", "libmp3lame", "-b:a", f"{OUT_BITRATE}k",
                     "-id3v2_version", "3"]
                    + meta + [out_path]
                )

            rc = await run_ff(clicker_id, cmd)

            if cancel_event.is_set() or rc != 0 or not ok_file(out_path):
                await status_msg.edit_text(
                    box("❌ خطا", "پردازش ناموفق بود یا لغو شد. دوباره تلاش کن."),
                    reply_markup=after_kb,
                )
                return

            factor = duration_factor(effect)
            who_line = f"\n🙋 {who}" if who else ""
            thumb = FSInputFile(thumb_path) if thumb_path and os.path.exists(thumb_path) else None
            dur = int((info.get("duration") or 0) * factor)

            inc_usage(effect)
            if hist_id:
                set_hist_effect(hist_id, effect)

            state["ok"] = True
            stop.set()
            await anim
            await asyncio.sleep(0.4)
            try:
                await status_msg.delete()
            except Exception:
                pass

            emoji = EFFECT_EMOJI.get(effect, "🎧")
            fa = EFFECT_FA.get(effect, effect)
            sent = await bot.send_audio(
                chat_id,
                audio=FSInputFile(out_path, filename=fname),
                title=title,
                performer=performer,
                duration=dur if dur > 0 else None,
                thumbnail=thumb,
                caption=box(f"{emoji} {esc(title)}", f"👤 {esc(performer)}\n🎛 {fa}{who_line}"),
                reply_markup=after_kb,
            )
            if sent.audio:
                add_output(clicker_id, sent.audio.file_id, title, performer, effect, dur)

    except asyncio.CancelledError:
        try:
            await status_msg.edit_text(
                box("❌ لغو", "پردازش لغو شد."),
                reply_markup=after_kb,
            )
        except Exception:
            pass
    except Exception as e:
        print(f"run_effect_full error: {e!r}", flush=True)
        try:
            await status_msg.edit_text(box("❌ خطا", esc(e)), reply_markup=after_kb)
        except Exception:
            pass
    finally:
        stop.set()
        try:
            await asyncio.wait_for(asyncio.shield(anim), timeout=5)
        except Exception:
            anim.cancel()
        processing.pop(clicker_id, None)
        ffmpeg_procs.pop(clicker_id, None)
        cleanup(
            in_path, out_path, thumb_path,
            os.path.join(TMP_DIR, f"thumb_raw_{tag}.jpg"),
            os.path.join(TMP_DIR, f"thumb_embed_{tag}.jpg"),
            os.path.join(TMP_DIR, f"thumb_{tag}.jpg"),
        )


async def send_profile(user_id, chat_id):
    txt = build_profile_text(get_user_profile(user_id), user_id)
    await clear_nav(chat_id, user_id)
    m = await bot.send_message(chat_id, txt, reply_markup=get_profile_keyboard())
    await nav_push(chat_id, user_id, m.message_id)


async def send_history(user_id, chat_id):
    rows = get_history(user_id)
    await clear_nav(chat_id, user_id)
    if not rows:
        m = await bot.send_message(
            chat_id,
            box("🎶 آهنگ‌های من", "هنوز آهنگی نفرستادی. یه موزیک بفرست تا اینجا ذخیره بشه."),
        )
    else:
        m = await bot.send_message(chat_id, format_history_text(rows), reply_markup=build_history_keyboard(rows, user_id))
    await nav_push(chat_id, user_id, m.message_id)


async def send_favs(user_id, chat_id):
    rows = get_favs(user_id)
    await clear_nav(chat_id, user_id)
    if not rows:
        m = await bot.send_message(
            chat_id,
            box("❤️ علاقه‌مندی‌ها", "هنوز علاقه‌مندی نداری. از لیست آهنگ‌ها روی 🤍 بزن."),
        )
    else:
        m = await bot.send_message(chat_id, format_fav_text(rows), reply_markup=build_history_keyboard(rows, user_id))
    await nav_push(chat_id, user_id, m.message_id)


async def send_recent_users(chat_id, offset=0):
    limit = 20
    total = q_one("SELECT COUNT(*) FROM users")[0] or 0
    rows = get_recent_users(limit, offset)
    if not rows:
        await bot.send_message(chat_id, box("👥 کاربران", "کاربری ثبت نشده."))
        return

    kb, nav = [], []
    if offset > 0:
        nav.append(InlineKeyboardButton(text="⬅️ قبلی", callback_data=f"admin_users_{max(offset-limit, 0)}"))
    if offset + limit < total:
        nav.append(InlineKeyboardButton(text="بعدی ➡️", callback_data=f"admin_users_{offset+limit}"))
    if nav:
        kb.append(nav)
    kb.append([InlineKeyboardButton(text="❌ بستن", callback_data="cancel_action")])
    await bot.send_message(
        chat_id,
        format_users_text(rows, offset, total),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=kb),
    )


async def run_broadcast(admin_id, text=None, copy_msg=None):
    users = get_all_users()
    total = len(users)
    ok = fail = 0
    prog = await bot.send_message(admin_id, f"📣 شروع ارسال به {total} کاربر... 0٪", parse_mode=None)

    try:
        for i, uid in enumerate(users, 1):
            if admin_id in broadcast_cancel:
                break
            try:
                if text is not None:
                    await bot.send_message(uid, text, parse_mode=None)
                elif copy_msg is not None:
                    await copy_msg.copy_to(uid)
                ok += 1
            except TelegramRetryAfter as e:
                await asyncio.sleep(min(int(getattr(e, "retry_after", 5)), 30))
                try:
                    if text is not None:
                        await bot.send_message(uid, text, parse_mode=None)
                    else:
                        await copy_msg.copy_to(uid)
                    ok += 1
                except Exception:
                    fail += 1
            except Exception as e:
                msg = str(e).lower()
                if "retry after" in msg or "flood" in msg:
                    nums = re.findall(r"\d+", msg)
                    await asyncio.sleep(min(int(nums[0]) if nums else 5, 30))
                    try:
                        if text is not None:
                            await bot.send_message(uid, text, parse_mode=None)
                        else:
                            await copy_msg.copy_to(uid)
                        ok += 1
                    except Exception:
                        fail += 1
                else:
                    fail += 1

            if i % 20 == 0:
                try:
                    await prog.edit_text(
                        f"📣 در حال ارسال... {i}/{total} ({int(i/total*100)}٪)\n✅ {ok} | ❌ {fail}",
                        parse_mode=None,
                    )
                except Exception:
                    pass
            await asyncio.sleep(0.05)
    finally:
        # اصلاح: وضعیت برادکست حتی در صورت خطا/لغو هم پاک می‌شود
        broadcast_cancel.discard(admin_id)
        broadcast_tasks.pop(admin_id, None)

    done = f"✅ تمام شد.\nموفق: {ok}\nناموفق: {fail}"
    try:
        await prog.edit_text(done, parse_mode=None)
    except Exception:
        await bot.send_message(admin_id, done, parse_mode=None)


async def group_redirect(m: types.Message, text=None):
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎧 باز کردن بات در پی‌وی", url=f"https://t.me/{BOT_USERNAME}?start=1")]
    ])
    body = text or "این بخش فقط در پی‌وی بات کار می‌کند."
    await m.answer(box("👋 بات افکت موزیک", body), reply_markup=kb)


@dp.message(CommandStart())
async def cmd_start(m: types.Message):
    if m.from_user and is_banned(m.from_user.id):
        await m.answer(box("⛔ محروم", "شما از استفاده از بات محروم شده‌اید."))
        return
    if is_maintenance() and m.from_user and not is_admin(m.from_user.id):
        await m.answer(box("🛠 تعمیر", "بات در حال تعمیر است. لطفا بعدا تلاش کن."))
        return
    if not is_private(m):
        await group_redirect(m, "یک آهنگ بفرست (یا روی آهنگ ریپلای کن و <code>/fx</code> بزن) تا افکت بزنم 🎧")
        return

    add_user(m.from_user, start=True)
    await clear_nav(m.chat.id, m.from_user.id)
    limit_txt = f"{DAILY_LIMIT} عدد در روز" if DAILY_LIMIT > 0 else "بدون محدودیت"
    msg = await m.answer(
        box(
            "🎧 خوش آمدید!",
            f"سلام {esc(m.from_user.first_name)} 👋\n\nیک فایل موزیک بفرست، بعد فقط روی یکی از افکت‌ها بزن تا ساخته بشه.\n\n🚀 سهم روزانه: {limit_txt}",
            "👇 از دکمه‌ها یا کامندها استفاده کن",
        ),
        reply_markup=get_start_keyboard(),
    )
    await nav_push(m.chat.id, m.from_user.id, msg.message_id)


HELP_TEXT = box(
    "📖 راهنما",
    "1️⃣ یک موزیک بفرست (پی‌وی، گروه یا کانال)\n2️⃣ روی یکی از افکت‌ها بزن (تکی)\n3️⃣ نسخه کامل را تحویل بگیر",
    "📌 کامندها:\n/start شروع\n/profile پروفایل\n/mysongs آهنگ‌های من\n/favs علاقه‌مندی‌ها\n/effects افکت‌ها\n/fx (ریپلای روی آهنگ) در گروه\n/cancel لغو پردازش\n/help راهنما",
)


@dp.message(Command("help"))
async def cmd_help(m: types.Message):
    if not is_private(m):
        return
    await clear_nav(m.chat.id, m.from_user.id)
    msg = await m.answer(HELP_TEXT)
    await nav_push(m.chat.id, m.from_user.id, msg.message_id)


@dp.message(Command("profile"))
async def cmd_profile(m: types.Message):
    if m.from_user and is_banned(m.from_user.id):
        return
    if not is_private(m):
        await group_redirect(m)
        return
    add_user(m.from_user)
    await send_profile(m.from_user.id, m.chat.id)


@dp.message(Command("mysongs", "history", "songs"))
async def cmd_mysongs(m: types.Message):
    if not is_private(m):
        await group_redirect(m)
        return
    touch_user(m.from_user.id)
    await send_history(m.from_user.id, m.chat.id)


@dp.message(Command("favs"))
async def cmd_favs(m: types.Message):
    if not is_private(m):
        await group_redirect(m)
        return
    touch_user(m.from_user.id)
    await send_favs(m.from_user.id, m.chat.id)


@dp.message(Command("cancel"))
async def cmd_cancel(m: types.Message):
    uid = m.from_user.id if m.from_user else 0
    ev = processing.get(uid)
    p = ffmpeg_procs.get(uid)

    if ev:
        ev.set()
    if p and p.returncode is None:
        try:
            p.terminate()
        except Exception:
            pass

    if ev or (p and p.returncode is None):
        await m.answer(box("❌ لغو", "پردازش لغو شد."))
    else:
        await m.answer(box("ℹ️", "پردازش فعالی نداری."))


@dp.message(Command("cancel_bcast"))
async def cmd_cancel_bcast(m: types.Message):
    if not m.from_user or not is_admin(m.from_user.id):
        return
    broadcast_wait.discard(m.from_user.id)
    broadcast_cancel.add(m.from_user.id)
    await m.answer(box("❌ برادکست", "لغو شد."))


@dp.message(Command("effects"))
async def cmd_effects(m: types.Message):
    uid = m.from_user.id
    if is_banned(uid):
        await m.answer(box("⛔ محروم", "شما بن شده‌اید."))
        return
    if is_maintenance() and not is_admin(uid):
        await m.answer(box("🛠 تعمیر", "بات در حال تعمیر است."))
        return
    if not is_private(m):
        await group_redirect(m, "در گروه روی آهنگ ریپلای کن و <code>/fx</code> بزن.")
        return
    touch_user(uid)
    if not ensure_file(uid):
        await m.answer(box("🎧", "اول یک موزیک بفرست."))
        return
    await clear_nav(m.chat.id, uid)
    text, kb = menu_payload_personal(uid)
    msg = await m.answer(text, reply_markup=kb)
    await nav_push(m.chat.id, uid, msg.message_id)


@dp.message(Command("fx"))
async def cmd_fx(m: types.Message):
    src = m.reply_to_message
    if not src or not (src.audio or src.voice or src.document):
        await m.answer(box("🎧", "روی یک آهنگ ریپلای کن و <code>/fx</code> بزن."))
        return
    await handle_music(m, src, quiet=False)


@dp.message(Command("today"))
async def cmd_today(m: types.Message):
    if m.from_user and is_admin(m.from_user.id):
        await m.answer(format_daily_text())


@dp.message(Command("admin"))
async def cmd_admin(m: types.Message):
    if m.from_user and is_admin(m.from_user.id):
        await m.answer(box("👑 پنل مدیریت", "یک گزینه انتخاب کن:"), reply_markup=get_admin_panel())


@dp.message(Command("stats"))
async def cmd_stats(m: types.Message):
    if not m.from_user or not is_admin(m.from_user.id):
        return
    total, starts, proc = get_stats()
    await m.answer(box("📊 آمار کلی", f"👥 کاربران: {total}\n🚀 استارت‌ها: {starts}\n🎧 پردازش‌ها: {proc}"))


@dp.message(Command("users"))
async def cmd_users(m: types.Message):
    if m.from_user and is_admin(m.from_user.id):
        await send_recent_users(m.chat.id, 0)


@dp.message(Command("active"))
async def cmd_active(m: types.Message):
    if not m.from_user or not is_admin(m.from_user.id):
        return
    rows = get_active_today(50)
    if not rows:
        await m.answer(box("🔥 فعال‌های امروز", "امروز فعالیتی نبوده."))
        return
    lines = [
        f"• <b>{esc(name) or '—'}</b> | {('@'+esc(uname)) if uname else '—'} | <code>{uid}</code>"
        for uid, uname, name, last in rows
    ]
    await m.answer(box("🔥 فعال‌های امروز", f"تعداد: {len(rows)}\n\n" + "\n".join(lines)))


@dp.message(Command("userinfo"))
async def cmd_userinfo(m: types.Message):
    if not m.from_user or not is_admin(m.from_user.id):
        return
    parts = (m.text or "").split()
    if len(parts) < 2 or not parts[1].isdigit():
        await m.answer(box("ℹ️", "استفاده: <code>/userinfo آیدی</code>"))
        return
    uid = int(parts[1])
    p = get_user_profile(uid)
    if not p:
        await m.answer(box("ℹ️", "کاربر پیدا نشد."))
        return
    banned = "⛔ بله" if is_banned(uid) else "✅ نه"
    txt = box(
        "👤 اطلاعات کاربر",
        f"نام: <b>{esc(p['name'])}</b>\nیوزرنیم: @{esc(p['username']) or '—'}\nآیدی: <code>{uid}</code>\nعضویت: {p['joined']}\n"
        f"آهنگ‌ها: {p['songs']} | ساخته‌ها: {p['made']}\nعلاقه‌مندی: {p['favc']}\nبن: {banned}",
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="⛔ بن", callback_data=f"banu_{uid}"),
        InlineKeyboardButton(text="✅ آنبن", callback_data=f"unbanu_{uid}"),
    ]])
    await m.answer(txt, reply_markup=kb)


@dp.message(Command("search"))
async def cmd_search(m: types.Message):
    if not m.from_user or not is_admin(m.from_user.id):
        return
    parts = (m.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await m.answer(box("ℹ️", "استفاده: <code>/search یوزرنیم یا اسم یا بخشی از آیدی</code>"))
        return
    rows = search_users_q(parts[1].lstrip("@"))
    if not rows:
        await m.answer(box("🔎", "چیزی پیدا نشد."))
        return
    await m.answer(format_users_text(rows, 0, len(rows)))


@dp.message(Command("export"))
async def cmd_export(m: types.Message):
    if not m.from_user or not is_admin(m.from_user.id):
        return
    path = os.path.join(TMP_DIR, f"users_{int(time.time())}.csv")
    try:
        rows = q_all(
            "SELECT user_id, username, name, start_count, joined_at, last_seen "
            "FROM users ORDER BY last_seen DESC"
        )
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["user_id", "username", "name", "start_count", "joined_at", "last_seen"])
            w.writerows(rows)
        await m.answer_document(
            FSInputFile(path, filename="users.csv"),
            caption=f"👥 خروجی کاربران: {len(rows)} نفر",
        )
    finally:
        cleanup(path)


@dp.message(Command("maintenance"))
async def cmd_maint(m: types.Message):
    if not m.from_user or not is_admin(m.from_user.id):
        return
    parts = (m.text or "").split()
    if len(parts) >= 2 and parts[1].lower() in ("on", "off"):
        value = parts[1].lower() == "on"
    else:
        value = not is_maintenance()
    set_maintenance(value)
    await m.answer(box("🛠 حالت تعمیر", "روشن" if value else "خاموش"))


@dp.message(Command("ban"))
async def cmd_ban(m: types.Message):
    if not m.from_user or not is_admin(m.from_user.id):
        return
    parts = (m.text or "").split()
    if len(parts) < 2 or not parts[1].isdigit():
        await m.answer(box("ℹ️", "استفاده: <code>/ban آیدی [دلیل]</code>"))
        return
    uid = int(parts[1])
    reason = " ".join(parts[2:]) if len(parts) > 2 else ""
    ban_user(uid, reason)

    ev = processing.get(uid)
    if ev:
        ev.set()
    p = ffmpeg_procs.get(uid)
    if p and p.returncode is None:
        try:
            p.terminate()
        except Exception:
            pass

    await m.answer(box("⛔ بن شد", f"کاربر <code>{uid}</code>\nدلیل: {esc(reason) or '—'}"))


@dp.message(Command("unban"))
async def cmd_unban(m: types.Message):
    if not m.from_user or not is_admin(m.from_user.id):
        return
    parts = (m.text or "").split()
    if len(parts) < 2 or not parts[1].isdigit():
        await m.answer(box("ℹ️", "استفاده: <code>/unban آیدی</code>"))
        return
    unban_user(int(parts[1]))
    await m.answer(box("✅ آنبن شد", f"کاربر <code>{parts[1]}</code>"))


@dp.message(Command("banlist"))
async def cmd_banlist(m: types.Message):
    if not m.from_user or not is_admin(m.from_user.id):
        return
    rows = get_bans()
    if not rows:
        await m.answer(box("⛔ لیست بن", "خالیه."))
        return
    txt = "\n".join([f"⛔ <code>{u}</code> — {esc(r) or '—'}" for u, r in rows])
    await m.answer(box("⛔ لیست بن", txt))


def extract_file(m: types.Message):
    if m.audio:
        f = m.audio
        thumb = f.thumbnail.file_id if f.thumbnail else None
        return (
            f.file_id, getattr(f, "title", None), getattr(f, "performer", None),
            f.file_name or "music.mp3", thumb, f.duration or 0, f.file_size or 0,
        )
    if m.voice:
        f = m.voice
        return f.file_id, "پیام صوتی", None, "voice.ogg", None, f.duration or 0, f.file_size or 0
    if m.document:
        f = m.document
        thumb = f.thumbnail.file_id if getattr(f, "thumbnail", None) else None
        return f.file_id, None, None, f.file_name or "music.mp3", thumb, 0, f.file_size or 0
    return None


def is_valid_document(file_name, mime_type):
    mime_type = (mime_type or "").lower()
    if mime_type.startswith("audio/"):
        return True
    return (file_name or "").lower().endswith(ALLOWED_EXTS)


async def handle_music(m: types.Message, src: types.Message, quiet: bool):
    uid = m.from_user.id if m.from_user else 0
    if not uid:
        return

    private = is_private(m)

    async def warn(text):
        if not quiet:
            await m.answer(box("⚠️ توجه", text))

    if is_banned(uid):
        await warn("شما از استفاده از بات محروم شده‌اید.")
        return
    if is_maintenance() and not is_admin(uid):
        await warn("بات در حال تعمیر است.")
        return

    if m.from_user and not m.from_user.is_bot:
        add_user(m.from_user)
        touch_user(uid)

    if uid in processing:
        await warn("صبر کن پردازش قبلی تموم بشه بعد فایل جدید بفرست.")
        return

    data = extract_file(src)
    if not data:
        return
    file_id, title, performer, file_name, thumb_id, duration, fsize = data

    if src.document and not is_valid_document(file_name, src.document.mime_type):
        if private or not quiet:
            await warn("لطفا فقط فایل صوتی / موزیک بفرستید.")
        return

    if fsize and fsize > MAX_FILE_SIZE:
        await warn(f"حجم فایل زیاد است. حداکثر {MAX_FILE_SIZE // 1024 // 1024} مگابایت.")
        return
    if duration and duration > MAX_DURATION:
        await warn(f"زمان فایل زیاد است. حداکثر {MAX_DURATION // 60} دقیقه.")
        return

    if not title:
        title = os.path.splitext(file_name)[0]

    info = {
        "file_id": file_id, "title": title, "performer": performer,
        "file_name": file_name, "thumb_id": thumb_id, "duration": duration,
    }
    info["hid"] = add_history(uid, info)
    user_files[uid] = info

    await clear_nav(m.chat.id, uid)
    text, kb = menu_payload_personal(uid)
    msg = await (m.answer(text, reply_markup=kb) if private else src.reply(text, reply_markup=kb))
    await nav_push(m.chat.id, uid, msg.message_id)


async def handle_channel_music(post: types.Message):
    data = extract_file(post)
    if not data:
        return
    file_id, title, performer, file_name, thumb_id, duration, fsize = data

    if post.document and not is_valid_document(file_name, post.document.mime_type):
        return
    if fsize and fsize > MAX_FILE_SIZE:
        return
    if duration and duration > MAX_DURATION:
        return
    if not title:
        title = os.path.splitext(file_name)[0]

    info = {
        "file_id": file_id, "title": title, "performer": performer,
        "file_name": file_name, "thumb_id": thumb_id,
        "duration": duration, "hid": None,
    }
    channel_files[(post.chat.id, post.message_id)] = info
    if len(channel_files) > 200:
        try:
            channel_files.pop(next(iter(channel_files)), None)
        except Exception:
            pass

    text, kb = menu_payload_channel(post.chat.id, post.message_id)
    try:
        await post.reply(text, reply_markup=kb)
    except Exception:
        try:
            await bot.send_message(post.chat.id, text, reply_markup=kb)
        except Exception:
            pass


@dp.message(F.audio | F.voice | F.document)
async def on_music(m: types.Message):
    if m.from_user is None or m.from_user.is_bot:
        return

    if is_private(m) and m.from_user.id in broadcast_wait and is_admin(m.from_user.id):
        broadcast_wait.discard(m.from_user.id)
        t = asyncio.create_task(run_broadcast(m.from_user.id, copy_msg=m))
        broadcast_tasks[m.from_user.id] = t
        await m.answer(
            box("📣 برادکست", "شروع شد. برای لغو /cancel_bcast را بزن."),
            reply_markup=get_cancel_keyboard(),
        )
        return

    private = is_private(m)
    if not private and not GROUP_AUTO:
        return
    await handle_music(m, m, quiet=not private)


@dp.channel_post(F.audio | F.voice | F.document)
async def on_channel_post(post: types.Message):
    try:
        await handle_channel_music(post)
    except Exception as e:
        print(f"channel post error: {e!r}", flush=True)


@dp.message(F.text)
async def on_text(m: types.Message):
    if m.from_user is None or not is_private(m):
        return
    if is_banned(m.from_user.id):
        return

    if m.from_user.id in broadcast_wait and is_admin(m.from_user.id):
        broadcast_wait.discard(m.from_user.id)
        t = asyncio.create_task(run_broadcast(m.from_user.id, text=m.text))
        broadcast_tasks[m.from_user.id] = t
        await m.answer(box("📣 برادکست", "متنی شروع شد."), reply_markup=get_cancel_keyboard())
        return

    if m.text.startswith("/"):
        return

    add_user(m.from_user)
    touch_user(m.from_user.id)
    await m.answer(box("🎧", "یک فایل موزیک بفرست تا شروع کنیم."), reply_markup=get_start_keyboard())


@dp.inline_query()
async def on_inline(q: types.InlineQuery):
    uid = q.from_user.id
    if is_banned(uid):
        await q.answer([], cache_time=1, is_personal=True)
        return

    rows = get_outputs(uid, q.query.strip(), 30)
    button = None
    if BOT_USERNAME:
        button = InlineQueryResultsButton(
            text="🎧 اول یک آهنگ با افکت بساز",
            start_parameter="start",
        )

    if not rows:
        await q.answer([], cache_time=1, is_personal=True, button=button)
        return

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎧 ساخت افکت با این بات", url=f"https://t.me/{BOT_USERNAME}")]
    ]) if BOT_USERNAME else None

    results = []
    for oid, out_id, track, perf, eff in rows:
        results.append(InlineQueryResultCachedAudio(
            id=str(oid),
            audio_file_id=out_id,
            caption=f"{eff_em(eff)} {esc(track)[:1000]}\n👤 {esc(perf)}",
            parse_mode="HTML",
            reply_markup=kb,
        ))
    await q.answer(results, cache_time=0, is_personal=True)


async def check_user_personal(c: types.CallbackQuery, owner):
    uid = c.from_user.id
    if uid != owner:
        await c.answer("🚫 این منو برای شخص دیگری است.", show_alert=True)
        return False
    if is_banned(uid):
        await c.answer("⛔ بن شده‌اید.", show_alert=True)
        return False
    if is_maintenance() and not is_admin(uid):
        await c.answer("🛠 بات در حال تعمیر است.", show_alert=True)
        return False
    touch_user(uid)
    return True


@dp.callback_query(F.data.startswith("fx:"))
async def cb_fx_single(c: types.CallbackQuery):
    try:
        _, eff, owner_s = c.data.split(":")
        owner = int(owner_s)
    except Exception:
        await c.answer()
        return
    if eff not in PARTS:
        await c.answer()
        return
    if not await check_user_personal(c, owner):
        return
    if owner in processing:
        await c.answer("⏳ یه پردازش در حال انجامه، صبر کن.", show_alert=True)
        return

    ok, _ = check_limit(owner)
    if not ok:
        await c.answer(f"⚠️ سقف روزانه‌ات تموم شد ({DAILY_LIMIT} تا در روز). فردا دوباره بیا.", show_alert=True)
        return

    info = ensure_file(owner)
    if not info:
        await c.answer("فایل پیدا نشد! دوباره موزیک بفرست.", show_alert=True)
        return

    await c.answer("⏳ دارم می‌سازم...")
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass

    status = await show(c, box(f"{EFFECT_EMOJI[eff]} شروع پردازش", f"🎛 {EFFECT_FA[eff]}"))
    if status is None:
        return

    who = esc(c.from_user.first_name) if c.message.chat.type != "private" else ""
    await run_effect_full(
        c.message.chat.id, owner, status, info, eff,
        who=who, hist_id=info.get("hid"), after_kb=back_kb_personal(owner),
    )
    # اصلاح: دیگر بعد از ساخت افکت یک منوی تکراری جدا ارسال نمی‌شود


@dp.callback_query(F.data.startswith("ch:"))
async def cb_channel_fx(c: types.CallbackQuery):
    try:
        _, eff, chat_s, msg_s = c.data.split(":")
        chat_id = int(chat_s)
        msg_id = int(msg_s)
    except Exception:
        await c.answer()
        return
    if eff not in PARTS:
        await c.answer()
        return

    clicker = c.from_user.id
    if is_banned(clicker):
        await c.answer("⛔ بن شده‌اید.", show_alert=True)
        return
    if is_maintenance() and not is_admin(clicker):
        await c.answer("🛠 در حال تعمیر است.", show_alert=True)
        return

    ok, _ = check_limit(clicker)
    if not ok:
        await c.answer(f"⚠️ سقف روزانه‌ات تموم شد ({DAILY_LIMIT}).", show_alert=True)
        return

    info = channel_files.get((chat_id, msg_id))
    if not info:
        await c.answer("فایل اصلی پیدا نشد.", show_alert=True)
        return
    if clicker in processing:
        await c.answer("⏳ صبر کن پردازش قبلی‌ات تموم بشه.", show_alert=True)
        return

    try:
        if c.from_user and not c.from_user.is_bot:
            add_user(c.from_user)
            touch_user(clicker)
    except Exception:
        pass

    await c.answer("⏳ دارم می‌سازم...")
    try:
        status = await bot.send_message(
            chat_id,
            box(f"{EFFECT_EMOJI[eff]} شروع پردازش", f"🎛 {EFFECT_FA[eff]}"),
        )
    except Exception:
        status = await c.message.answer(box(f"{EFFECT_EMOJI[eff]} شروع پردازش", f"🎛 {EFFECT_FA[eff]}"))

    who = esc(c.from_user.first_name) if c.from_user else ""
    after_kb = effects_kb_channel(chat_id, msg_id)
    await run_effect_full(chat_id, clicker, status, info, eff, who=who, hist_id=None, after_kb=after_kb)


@dp.callback_query(F.data.startswith("cx:"))
async def cb_cx(c: types.CallbackQuery):
    try:
        owner = int(c.data.split(":")[1])
    except Exception:
        await c.answer()
        return
    if c.from_user.id != owner:
        await c.answer("🚫 برای شما نیست.", show_alert=True)
        return
    await try_delete(c.message.chat.id, c.message.message_id)
    await c.answer("انصراف داده شد ❌")


@dp.callback_query(F.data.startswith("menu:"))
async def cb_menu(c: types.CallbackQuery):
    try:
        owner = int(c.data.split(":")[1])
    except Exception:
        await c.answer()
        return
    if not await check_user_personal(c, owner):
        return
    if not ensure_file(owner):
        await c.answer("اول یک موزیک بفرست 🎧", show_alert=True)
        return
    await show(c, *menu_payload_personal(owner))
    await c.answer()


@dp.callback_query(F.data.startswith("new:"))
async def cb_new(c: types.CallbackQuery):
    try:
        owner = int(c.data.split(":")[1])
    except Exception:
        await c.answer()
        return
    if c.from_user.id != owner:
        await c.answer("🚫 برای شما نیست.", show_alert=True)
        return
    hint = (
        "یک فایل موزیک جدید بفرست."
        if c.message.chat.type == "private"
        else "یک آهنگ جدید بفرست یا روی آهنگ ریپلای کن و <code>/fx</code> بزن."
    )
    await show(c, box("🎧 فایل جدید", hint))
    await c.answer()


@dp.callback_query(F.data == "show_help")
async def cb_help(c: types.CallbackQuery):
    await show(c, HELP_TEXT)
    await c.answer()


@dp.callback_query(F.data == "show_profile")
async def cb_profile(c: types.CallbackQuery):
    if is_banned(c.from_user.id):
        await c.answer("⛔ بن شده‌اید.", show_alert=True)
        return
    add_user(c.from_user)
    await try_delete(c.message.chat.id, c.message.message_id)
    await send_profile(c.from_user.id, c.message.chat.id)
    await c.answer()


@dp.callback_query(F.data == "show_effects")
async def cb_show_fx(c: types.CallbackQuery):
    if is_banned(c.from_user.id):
        await c.answer("⛔ بن شده‌اید.", show_alert=True)
        return
    uid = c.from_user.id
    if not ensure_file(uid):
        await c.answer("اول یک موزیک بفرست 🎧", show_alert=True)
        return
    await show(c, *menu_payload_personal(uid))
    await c.answer()


@dp.callback_query(F.data == "show_history")
async def cb_history(c: types.CallbackQuery):
    await try_delete(c.message.chat.id, c.message.message_id)
    await send_history(c.from_user.id, c.message.chat.id)
    await c.answer()


@dp.callback_query(F.data == "show_favs")
async def cb_favs(c: types.CallbackQuery):
    await try_delete(c.message.chat.id, c.message.message_id)
    await send_favs(c.from_user.id, c.message.chat.id)
    await c.answer()


@dp.callback_query(F.data == "cancel_action")
async def cb_cancel(c: types.CallbackQuery):
    try:
        await c.message.delete()
    except Exception:
        pass
    await c.answer("انصراف داده شد ❌")


@dp.callback_query(F.data.startswith("fav_"))
async def cb_fav(c: types.CallbackQuery):
    try:
        hid = int(c.data.split("_")[1])
    except Exception:
        await c.answer()
        return
    if not get_history_row(hid, c.from_user.id):
        await c.answer()
        return
    added = toggle_fav(c.from_user.id, hid)
    await c.answer("❤️ به علاقه‌مندی‌ها اضافه شد." if added else "🤍 از علاقه‌مندی‌ها حذف شد.")
    try:
        rows = get_history(c.from_user.id)
        if rows:
            await c.message.edit_reply_markup(reply_markup=build_history_keyboard(rows, c.from_user.id))
    except Exception:
        pass


@dp.callback_query(F.data.startswith("hist_"))
async def cb_hist(c: types.CallbackQuery):
    if is_banned(c.from_user.id):
        await c.answer("⛔ بن شده‌اید.", show_alert=True)
        return
    try:
        hid = int(c.data.split("_")[1])
    except Exception:
        await c.answer()
        return

    uid = c.from_user.id
    touch_user(uid)
    row = get_history_row(hid, uid)
    if not row:
        await c.answer()
        return

    fid, track, perf, fn, th, dur = row
    user_files[uid] = {
        "file_id": fid, "title": track, "performer": perf,
        "file_name": fn or "music.mp3", "thumb_id": th or None,
        "duration": dur or 0, "hid": hid,
    }
    await show(c, *menu_payload_personal(uid))
    await c.answer()


@dp.callback_query(F.data == "admin_stats")
async def cb_astats(c: types.CallbackQuery):
    if not is_admin(c.from_user.id):
        return
    total, starts, proc = get_stats()
    await c.message.answer(box("📊 آمار کلی", f"👥 کاربران: {total}\n🚀 استارت‌ها: {starts}\n🎧 پردازش‌ها: {proc}"))
    await c.answer()


@dp.callback_query(F.data == "admin_daily")
async def cb_adaily(c: types.CallbackQuery):
    if not is_admin(c.from_user.id):
        return
    await c.message.answer(format_daily_text())
    await c.answer()


@dp.callback_query(F.data == "admin_effects")
async def cb_aeffects(c: types.CallbackQuery):
    if not is_admin(c.from_user.id):
        return
    rows = get_effect_stats()
    if not rows:
        await c.message.answer(box("🎯 تحلیل افکت‌ها", "هنوز افکتی استفاده نشده."))
    else:
        txt = "\n".join([f"{EFFECT_EMOJI.get(e, '🎧')} {EFFECT_FA.get(e, e)}: {cnt}" for e, cnt in rows])
        await c.message.answer(box("🎯 تحلیل افکت‌ها", txt))
    await c.answer()


@dp.callback_query(F.data == "admin_bans")
async def cb_abans(c: types.CallbackQuery):
    if not is_admin(c.from_user.id):
        return
    rows = get_bans()
    if not rows:
        await c.message.answer(box("⛔ لیست بن", "خالیه."))
    else:
        txt = "\n".join([f"⛔ <code>{u}</code> — {esc(r) or '—'}" for u, r in rows])
        await c.message.answer(box("⛔ لیست بن", txt, "برای آنبن: <code>/unban آیدی</code>"))
    await c.answer()


@dp.callback_query(F.data == "admin_broadcast")
async def cb_abroad(c: types.CallbackQuery):
    if not is_admin(c.from_user.id):
        return
    broadcast_wait.add(c.from_user.id)
    await c.message.answer(box("📣 پیام همگانی", "پیام را بفرست (متن یا فایل):"), reply_markup=get_cancel_keyboard())
    await c.answer()


@dp.callback_query(F.data == "cancel_broadcast")
async def cb_cancelb(c: types.CallbackQuery):
    if not is_admin(c.from_user.id):
        await c.answer()
        return
    broadcast_wait.discard(c.from_user.id)
    broadcast_cancel.add(c.from_user.id)
    await c.message.answer(box("❌ برادکست", "لغو شد."))
    await c.answer()


@dp.callback_query(F.data.startswith("admin_users_"))
async def cb_ausers(c: types.CallbackQuery):
    if not is_admin(c.from_user.id):
        await c.answer()
        return
    try:
        offset = int(c.data.split("_")[-1])
    except Exception:
        offset = 0
    await send_recent_users(c.message.chat.id, offset)
    await c.answer()


@dp.callback_query(F.data == "admin_active")
async def cb_aactive(c: types.CallbackQuery):
    if not is_admin(c.from_user.id):
        return
    rows = get_active_today(50)
    if not rows:
        await c.message.answer(box("🔥 فعال‌های امروز", "امروز فعالیتی نبوده."))
    else:
        lines = [f"• <b>{esc(n) or '—'}</b> | @{esc(u) or '—'} | <code>{uid}</code>" for uid, u, n, l in rows]
        await c.message.answer(box("🔥 فعال‌های امروز", f"تعداد: {len(rows)}\n\n" + "\n".join(lines)))
    await c.answer()


@dp.callback_query(F.data.startswith("banu_"))
async def cb_banu(c: types.CallbackQuery):
    if not is_admin(c.from_user.id):
        return
    uid = int(c.data.split("_")[1])
    ban_user(uid, "بن از لیست")
    await c.answer(f"کاربر {uid} بن شد ⛔")


@dp.callback_query(F.data.startswith("unbanu_"))
async def cb_unbanu(c: types.CallbackQuery):
    if not is_admin(c.from_user.id):
        return
    uid = int(c.data.split("_")[1])
    unban_user(uid)
    await c.answer(f"کاربر {uid} آنبن شد ✅")


async def handle_health(request):
    return web.Response(text="OK")


async def start_web():
    port = int(os.getenv("PORT", "8080"))
    app = web.Application()
    app.router.add_get("/", handle_health)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    return runner


async def setup_commands():
    await bot.set_my_commands([
        BotCommand(command="start", description="🎧 شروع"),
        BotCommand(command="fx", description="🎛 افکت روی آهنگ (ریپلای)"),
        BotCommand(command="profile", description="👤 پروفایل من"),
        BotCommand(command="mysongs", description="🎶 آهنگ‌های من"),
        BotCommand(command="favs", description="❤️ علاقه‌مندی‌ها"),
        BotCommand(command="effects", description="🎚 افکت‌ها"),
        BotCommand(command="cancel", description="❌ لغو پردازش"),
        BotCommand(command="help", description="📖 راهنما"),
    ])


async def on_error(event):
    print(f"Unhandled error: {event!r}", flush=True)
    return True


try:
    dp.errors.register(on_error)
except Exception:
    pass


async def main():
    global BOT_USERNAME

    # اصلاح: اول یوزرنیم بات گرفته می‌شود، بعد دستورها و وب‌سرور راه می‌افتند
    me = await bot.get_me()
    BOT_USERNAME = me.username or ""

    cleanup_old_tmp(1)

    web_runner = None
    try:
        web_runner = await start_web()
    except Exception as e:
        print(f"Web server failed: {e!r}", flush=True)

    try:
        await setup_commands()
    except Exception as e:
        print(f"set_my_commands failed: {e!r}", flush=True)

    cleanup_task = asyncio.create_task(periodic_cleanup())
    print("Bot started...", flush=True)

    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        cleanup_task.cancel()
        if web_runner is not None:
            try:
                await web_runner.cleanup()
            except Exception:
                pass


if __name__ == "__main__":
    asyncio.run(main())
