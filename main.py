
import asyncio
import os
import re
import sqlite3
import time
import threading
import csv
from datetime import datetime
from html import escape
from aiogram import Bot, Dispatcher, types, F
from aiogram.types import (InlineKeyboardMarkup, InlineKeyboardButton, FSInputFile, BotCommand,
                           InlineQueryResultCachedAudio, InlineQueryResultsButton)
from aiogram.filters import CommandStart, Command
from aiogram.exceptions import TelegramBadRequest
from aiohttp import web

TOKEN = os.getenv("BOT_TOKEN")
if not TOKEN:
    raise ValueError("BOT_TOKEN تنظیم نشده است.")

ADMIN_IDS = [int(x) for x in os.getenv("ADMIN_ID", "0").split(",") if x.strip().isdigit()]
DAILY_LIMIT = int(os.getenv("DAILY_LIMIT", "20"))
# محدودیت دانلود فایل در Bot API استاندارد ۲۰ مگابایت است
MAX_FILE_SIZE = int(os.getenv("MAX_FILE_SIZE", str(20 * 1024 * 1024)))
MAX_DURATION = int(os.getenv("MAX_DURATION", "900"))
OUT_BITRATE = os.getenv("OUT_BITRATE", "192")
PREVIEW_SECONDS = int(os.getenv("PREVIEW_SECONDS", "15"))
# اگر 0 باشد، در گروه فقط با /fx (ریپلای روی آهنگ) جواب می‌دهد
GROUP_AUTO = os.getenv("GROUP_AUTO", "1") == "1"

TMP_DIR = "tmp"
os.makedirs(TMP_DIR, exist_ok=True)


def is_admin(uid: int):
    return uid in ADMIN_IDS


MAINTENANCE = False
BOT_USERNAME = ""

DB_LOCK = threading.Lock()
FFMPEG_SEM = asyncio.Semaphore(2)
ffmpeg_procs = {}
broadcast_tasks = {}
broadcast_cancel = set()

try:
    from aiogram.client.default import DefaultBotProperties
    bot = Bot(token=TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
except ImportError:
    bot = Bot(token=TOKEN, parse_mode="HTML")
dp = Dispatcher()

user_files = {}
user_sel = {}
broadcast_wait = set()
user_nav = {}
processing = set()

DB = "bot.db"
con = sqlite3.connect(DB, check_same_thread=False, timeout=30)
cur = con.cursor()
with DB_LOCK:
    con.execute("PRAGMA journal_mode=WAL;")
    con.execute("PRAGMA synchronous=NORMAL;")
    cur.execute("CREATE TABLE IF NOT EXISTS users (user_id INTEGER PRIMARY KEY, username TEXT, name TEXT, start_count INTEGER DEFAULT 0)")
    cur.execute("CREATE TABLE IF NOT EXISTS stats (key TEXT PRIMARY KEY, value INTEGER DEFAULT 0)")
    cur.execute("INSERT OR IGNORE INTO stats VALUES ('processed', 0)")
    cur.execute("CREATE TABLE IF NOT EXISTS effect_stats (effect TEXT PRIMARY KEY, count INTEGER DEFAULT 0)")
    cur.execute("""CREATE TABLE IF NOT EXISTS history (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      user_id INTEGER, file_id TEXT, track TEXT, performer TEXT,
      file_name TEXT, thumb_id TEXT, duration INTEGER,
      effect TEXT DEFAULT '', created INTEGER
    )""")
    cur.execute("""CREATE TABLE IF NOT EXISTS favorites (
      user_id INTEGER, hist_id INTEGER, created INTEGER,
      PRIMARY KEY (user_id, hist_id)
    )""")
    # خروجی‌های ساخته‌شده؛ برای محدودیت روزانه و حالت اینلاین
    cur.execute("""CREATE TABLE IF NOT EXISTS outputs (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      user_id INTEGER, file_id TEXT, track TEXT, performer TEXT,
      effect TEXT, duration INTEGER, created INTEGER
    )""")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_out_user ON outputs(user_id, id)")
    cur.execute("CREATE TABLE IF NOT EXISTS bans (user_id INTEGER PRIMARY KEY, reason TEXT, created INTEGER)")
    con.commit()


def _migrate(col, ddl):
    try:
        cur.execute(f"SELECT {col} FROM users LIMIT 1")
    except Exception:
        try:
            cur.execute(ddl)
            con.commit()
        except Exception:
            pass


_migrate("joined_at", "ALTER TABLE users ADD COLUMN joined_at INTEGER DEFAULT 0")
_migrate("last_seen", "ALTER TABLE users ADD COLUMN last_seen INTEGER DEFAULT 0")

# ---------------------------------------------------------------- افکت‌ها
ORDER = ["slowed", "speedup", "nightcore", "bass", "reverb", "8d"]
SPEED_GROUP = {"slowed", "speedup", "nightcore"}  # فقط یکی از این‌ها همزمان
EFFECT_EMOJI = {"slowed": "🐌", "speedup": "⚡️", "nightcore": "🌃", "bass": "🔊", "reverb": "🌊", "8d": "🎩", "slowed_reverb": "🎧"}
EFFECT_FA = {"slowed": "Slowed", "speedup": "Speed Up", "nightcore": "Nightcore", "bass": "Bass Boost", "reverb": "Reverb", "8d": "8D", "slowed_reverb": "Slowed + Reverb"}
SUFFIX = {"slowed": "slowed", "speedup": "sped up", "nightcore": "nightcore", "bass": "bass boosted", "reverb": "reverb", "8d": "8d audio", "slowed_reverb": "slowed + reverb"}
# هر افکت فقط یک تکه فیلتر است؛ تکه‌ها با "," به هم زنجیر می‌شوند
PARTS = {
    "slowed": "asetrate=44100*0.85,aresample=44100",
    "speedup": "asetrate=44100*1.25,aresample=44100",
    "nightcore": "asetrate=44100*1.30,aresample=44100,treble=g=4:f=12000",
    "bass": "bass=g=12:f=110:w=0.6",
    "reverb": "aecho=0.8:0.9:1000:0.3",
    "8d": "aformat=channel_layouts=stereo,apulsator=hz=0.125",
}
SPEED_FACTOR = {"slowed": 1 / 0.85, "speedup": 1 / 1.25, "nightcore": 1 / 1.30}


def norm(sel):
    return [e for e in ORDER if e in sel]


def eff_key(effects):
    return "+".join(effects)


def eff_list(key):
    return [e for e in (key or "").split("+") if e]


def eff_fa(key):
    return " + ".join(EFFECT_FA.get(e, e) for e in eff_list(key)) or "—"


def eff_em(key, default="🎧"):
    return "".join(EFFECT_EMOJI.get(e, "") for e in eff_list(key)) or default


def build_filter(effects, preview=False):
    parts = ["aresample=44100"] + [PARTS[e] for e in effects] + ["volume=3dB", "alimiter=limit=0.95"]
    if preview:
        parts.append(f"afade=t=out:st={max(PREVIEW_SECONDS - 1, 1)}:d=1")
    return ",".join(parts)


def duration_factor(effects):
    f = 1.0
    for e in effects:
        f *= SPEED_FACTOR.get(e, 1.0)
    return f


def esc(s):
    return escape(str(s or ""))


def box(stage, body, footer="", expandable=False):
    tag = "blockquote expandable" if expandable else "blockquote"
    t = f"{stage}\n\n<{tag}>{body}</blockquote>"
    if footer:
        t += f"\n\n<blockquote>{footer}</blockquote>"
    return t


def day_start_ts():
    d = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    return int(d.timestamp())


# ---------------------------------------------------------------- دیتابیس
def touch_user(uid):
    try:
        with DB_LOCK:
            cur.execute("UPDATE users SET last_seen=? WHERE user_id=?", (int(time.time()), uid))
            con.commit()
    except Exception:
        pass


def add_user(u: types.User, start=False):
    now = int(time.time())
    with DB_LOCK:
        cur.execute("INSERT OR IGNORE INTO users (user_id, username, name, start_count, joined_at, last_seen) VALUES (?,?,?,?,?,?)",
                    (u.id, u.username or "", u.first_name or "", 0, now, now))
        cur.execute("UPDATE users SET username=?, name=?, start_count=start_count+?, last_seen=? WHERE user_id=?",
                    (u.username or "", u.first_name or "", 1 if start else 0, now, u.id))
        cur.execute("UPDATE users SET joined_at=? WHERE user_id=? AND (joined_at IS NULL OR joined_at=0)", (now, u.id))
        con.commit()


def is_banned(uid):
    with DB_LOCK:
        cur.execute("SELECT 1 FROM bans WHERE user_id=?", (uid,))
        return cur.fetchone() is not None


def ban_user(uid, reason=""):
    with DB_LOCK:
        cur.execute("INSERT OR REPLACE INTO bans (user_id, reason, created) VALUES (?,?,?)", (uid, reason, int(time.time())))
        con.commit()


def unban_user(uid):
    with DB_LOCK:
        cur.execute("DELETE FROM bans WHERE user_id=?", (uid,))
        con.commit()


def get_bans():
    with DB_LOCK:
        cur.execute("SELECT user_id, reason FROM bans ORDER BY created DESC")
        return cur.fetchall()


def today_count(uid):
    ds = day_start_ts()
    with DB_LOCK:
        cur.execute("SELECT COUNT(*) FROM outputs WHERE user_id=? AND created>=?", (uid, ds))
        return cur.fetchone()[0] or 0


def check_limit(uid):
    if DAILY_LIMIT <= 0:
        return True, 0
    c = today_count(uid)
    return (c < DAILY_LIMIT), c


def get_stats():
    with DB_LOCK:
        cur.execute("SELECT COUNT(*) FROM users")
        total = cur.fetchone()[0]
        cur.execute("SELECT SUM(start_count) FROM users")
        starts = cur.fetchone()[0] or 0
        cur.execute("SELECT value FROM stats WHERE key='processed'")
        proc = cur.fetchone()[0]
    return total, starts, proc


def get_daily_stats():
    ds = day_start_ts()
    with DB_LOCK:
        cur.execute("SELECT COUNT(*) FROM users WHERE joined_at>=?", (ds,))
        new_users = cur.fetchone()[0] or 0
        cur.execute("SELECT COUNT(*) FROM history WHERE created>=?", (ds,))
        songs_today = cur.fetchone()[0] or 0
        cur.execute("SELECT COUNT(*) FROM outputs WHERE created>=?", (ds,))
        made_today = cur.fetchone()[0] or 0
        cur.execute("SELECT COUNT(DISTINCT user_id) FROM history WHERE created>=?", (ds,))
        active = cur.fetchone()[0] or 0
        cur.execute("SELECT effect, COUNT(*) c FROM outputs WHERE created>=? GROUP BY effect ORDER BY c DESC LIMIT 3", (ds,))
        top = cur.fetchall()
    return new_users, songs_today, made_today, active, top


def get_all_users():
    with DB_LOCK:
        cur.execute("SELECT user_id FROM users")
        return [r[0] for r in cur.fetchall()]


def get_effect_stats():
    with DB_LOCK:
        cur.execute("SELECT effect, count FROM effect_stats ORDER BY count DESC")
        return cur.fetchall()


def inc_usage(effects):
    with DB_LOCK:
        cur.execute("UPDATE stats SET value=value+1 WHERE key='processed'")
        for e in effects:
            cur.execute("INSERT OR IGNORE INTO effect_stats (effect, count) VALUES (?,0)", (e,))
            cur.execute("UPDATE effect_stats SET count=count+1 WHERE effect=?", (e,))
        con.commit()


def add_history(user_id, info):
    with DB_LOCK:
        cur.execute("INSERT INTO history (user_id, file_id, track, performer, file_name, thumb_id, duration, effect, created) VALUES (?,?,?,?,?,?,?,?,?)",
                    (user_id, info["file_id"],
                     info.get("title") or os.path.splitext(info.get("file_name", "music"))[0],
                     info.get("performer") or "نامشخص",
                     info.get("file_name") or "", info.get("thumb_id") or "",
                     info.get("duration") or 0, "", int(time.time())))
        hid = cur.lastrowid
        cur.execute("""DELETE FROM history WHERE user_id=? AND id NOT IN
                       (SELECT id FROM history WHERE user_id=? ORDER BY created DESC, id DESC LIMIT 10)
                       AND id NOT IN (SELECT hist_id FROM favorites WHERE user_id=?)""", (user_id, user_id, user_id))
        con.commit()
    return hid


def set_hist_effect(hid, effect):
    if not hid:
        return
    with DB_LOCK:
        cur.execute("UPDATE history SET effect=? WHERE id=?", (effect, hid))
        con.commit()


def add_output(user_id, file_id, track, performer, effect, duration):
    with DB_LOCK:
        cur.execute("INSERT INTO outputs (user_id, file_id, track, performer, effect, duration, created) VALUES (?,?,?,?,?,?,?)",
                    (user_id, file_id, track, performer, effect, duration or 0, int(time.time())))
        cur.execute("DELETE FROM outputs WHERE user_id=? AND id NOT IN (SELECT id FROM outputs WHERE user_id=? ORDER BY id DESC LIMIT 50)", (user_id, user_id))
        con.commit()


def get_outputs(user_id, query="", limit=30):
    like = f"%{query}%"
    with DB_LOCK:
        cur.execute("SELECT id, file_id, track, performer, effect FROM outputs WHERE user_id=? AND (track LIKE ? OR performer LIKE ?) ORDER BY id DESC LIMIT ?",
                    (user_id, like, like, limit))
        return cur.fetchall()


def get_history(user_id):
    with DB_LOCK:
        cur.execute("SELECT id, file_id, track, performer, file_name, thumb_id, duration, effect FROM history WHERE user_id=? ORDER BY created DESC, id DESC", (user_id,))
        return cur.fetchall()


def get_history_row(hid, uid):
    with DB_LOCK:
        cur.execute("SELECT file_id, track, performer, file_name, thumb_id, duration FROM history WHERE id=? AND user_id=?", (hid, uid))
        return cur.fetchone()


def is_fav(uid, hid):
    with DB_LOCK:
        cur.execute("SELECT 1 FROM favorites WHERE user_id=? AND hist_id=?", (uid, hid))
        return cur.fetchone() is not None


def toggle_fav(uid, hid):
    if is_fav(uid, hid):
        with DB_LOCK:
            cur.execute("DELETE FROM favorites WHERE user_id=? AND hist_id=?", (uid, hid))
            con.commit()
        return False
    with DB_LOCK:
        cur.execute("INSERT OR IGNORE INTO favorites (user_id, hist_id, created) VALUES (?,?,?)", (uid, hid, int(time.time())))
        con.commit()
    return True


def get_favs(uid):
    with DB_LOCK:
        cur.execute("""SELECT h.id, h.file_id, h.track, h.performer, h.file_name, h.thumb_id, h.duration, h.effect
          FROM favorites f JOIN history h ON h.id=f.hist_id WHERE f.user_id=? ORDER BY f.created DESC""", (uid,))
        return cur.fetchall()


def get_user_profile(user_id):
    with DB_LOCK:
        cur.execute("SELECT username, name, start_count, joined_at FROM users WHERE user_id=?", (user_id,))
        row = cur.fetchone()
        if not row:
            return None
        username, name, starts, joined = row
        cur.execute("SELECT COUNT(*) FROM history WHERE user_id=?", (user_id,))
        songs = cur.fetchone()[0] or 0
        cur.execute("SELECT COUNT(*) FROM outputs WHERE user_id=?", (user_id,))
        made = cur.fetchone()[0] or 0
        cur.execute("SELECT effect, COUNT(*) c FROM outputs WHERE user_id=? GROUP BY effect ORDER BY c DESC LIMIT 1", (user_id,))
        top = cur.fetchone()
        top_effect = top[0] if top else ""
        cur.execute("SELECT COUNT(*) FROM favorites WHERE user_id=?", (user_id,))
        favc = cur.fetchone()[0] or 0
    try:
        jdate = datetime.fromtimestamp(joined).strftime("%Y/%m/%d") if joined else "نامشخص"
    except Exception:
        jdate = "نامشخص"
    ok, tc = check_limit(user_id)
    left = max(DAILY_LIMIT - tc, 0) if DAILY_LIMIT > 0 else "نامحدود"
    return {"username": username or "", "name": name or "", "starts": starts or 0, "joined": jdate,
            "songs": songs, "made": made, "top": top_effect, "favc": favc, "left": left}


def build_profile_text(p, user_id):
    if not p:
        return box("👤 پروفایل من", "هنوز پروفایلی ثبت نشده. /start رو بزن.")
    fav = f"{eff_em(p['top'])} {eff_fa(p['top'])}" if p["top"] else "—"
    uname = f"@{esc(p['username'])}" if p["username"] else "—"
    body = (f"👤 نام: <b>{esc(p['name'])}</b>\n"
            f"🆔 آیدی: <code>{user_id}</code>\n"
            f"🔗 یوزرنیم: {uname}\n"
            f"📅 عضویت: {p['joined']}\n"
            f"🎶 آهنگ‌ها: {p['songs']} | 🎧 ساخته‌ها: {p['made']}\n"
            f"❤️ علاقه‌مندی‌ها: {p['favc']}\n"
            f"⭐ محبوب‌ترین افکت: {fav}\n"
            f"📊 سهم امروز: {p['left']}")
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
    with DB_LOCK:
        cur.execute("SELECT user_id, username, name, last_seen FROM users ORDER BY last_seen DESC LIMIT ? OFFSET ?", (limit, offset))
        return cur.fetchall()


def get_active_today(limit=50):
    ds = day_start_ts()
    with DB_LOCK:
        cur.execute("SELECT DISTINCT user_id FROM history WHERE created>=? ORDER BY created DESC LIMIT ?", (ds, limit))
        ids = [r[0] for r in cur.fetchall()]
        out = []
        for uid in ids:
            cur.execute("SELECT username, name, last_seen FROM users WHERE user_id=?", (uid,))
            r = cur.fetchone()
            if r:
                out.append((uid, r[0], r[1], r[2]))
            else:
                out.append((uid, "", "", 0))
        return out


def search_users_q(q, limit=20):
    like = f"%{q}%"
    with DB_LOCK:
        cur.execute("SELECT user_id, username, name, last_seen FROM users WHERE CAST(user_id AS TEXT) LIKE ? OR username LIKE ? OR name LIKE ? ORDER BY last_seen DESC LIMIT ?", (like, like, like, limit))
        return cur.fetchall()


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
        lines.append(f"{i}. <b>{esc(name) or '—'}</b> | {un}\n🆔 <code>{uid}</code>\n🕒 {dt} ({time_ago(last)})")
    return box("👥 کاربران اخیر", f"👤 کل: {total}\n\n" + "\n\n".join(lines), expandable=True)


# ---------------------------------------------------------------- ناوبری و ابزارها
def is_private(m: types.Message):
    return m.chat.type == "private"


async def clear_nav(chat_id, user_id, keep_id=None):
    if chat_id < 0:  # در گروه پیام‌ها پاک نمی‌شوند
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
    """پیام فعلی را ویرایش می‌کند؛ اگر پیام متنی نبود (مثلا آهنگ) پیام جدید می‌فرستد و آهنگ را پاک نمی‌کند."""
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


def ensure_file(uid):
    if uid in user_files:
        return user_files[uid]
    rows = get_history(uid)
    if not rows:
        return None
    hid, fid, track, perf, fn, th, dur, eff = rows[0]
    user_files[uid] = {"file_id": fid, "title": track, "performer": perf, "file_name": fn or "music.mp3",
                       "thumb_id": th or None, "duration": dur or 0, "hid": hid}
    return user_files[uid]


def build_names(info, effects):
    suffix = "(" + " + ".join(SUFFIX.get(e, e) for e in effects) + ")"
    orig = info.get("title") or os.path.splitext(info.get("file_name", "music"))[0]
    orig = (orig or "").strip() or "music"
    safe = re.sub(r'[\\/:*?"<>|]', "", orig) or "music"
    return f"{orig} {suffix}", info.get("performer") or orig, f"{safe} {suffix}.mp3"


# ---------------------------------------------------------------- کیبوردها
def get_start_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="👤 پروفایل من", callback_data="show_profile")],
        [InlineKeyboardButton(text="🎶 آهنگ‌های من", callback_data="show_history"),
         InlineKeyboardButton(text="❤️ علاقه‌مندی‌ها", callback_data="show_favs")],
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


def effects_kb(uid, sel):
    rows, row = [], []
    for e in ORDER:
        mark = "✅ " if e in sel else ""
        row.append(InlineKeyboardButton(text=f"{mark}{EFFECT_EMOJI[e]} {EFFECT_FA[e]}", callback_data=f"t:{e}:{uid}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton(text=f"👂 پیش‌نمایش {PREVIEW_SECONDS} ثانیه‌ای", callback_data=f"pv:{uid}")])
    rows.append([InlineKeyboardButton(text="🚀 ساخت مستقیم نسخه کامل", callback_data=f"fl:{uid}")])
    rows.append([InlineKeyboardButton(text="🧹 پاک کردن انتخاب‌ها", callback_data=f"cl:{uid}"),
                 InlineKeyboardButton(text="❌ انصراف", callback_data=f"cx:{uid}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def menu_payload(uid):
    info = user_files.get(uid) or {}
    sel = user_sel.get(uid, [])
    chosen = eff_fa(eff_key(sel)) if sel else "هنوز چیزی انتخاب نشده"
    body = (f"🎵 <b>{esc(info.get('title'))}</b>\n👤 {esc(info.get('performer')) or 'نامشخص'}\n\n"
            f"🎚 انتخاب‌شده: <b>{chosen}</b>")
    text = box("🎛 ساخت افکت", body,
               "چندتا افکت را می‌توانی با هم ترکیب کنی؛ مثلا Slowed + Bass + Reverb 👇")
    return text, effects_kb(uid, sel)


def preview_kb(uid):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ نسخه کامل", callback_data=f"fl:{uid}"),
         InlineKeyboardButton(text="🎛 تغییر افکت", callback_data=f"menu:{uid}")],
    ])


def back_kb(uid):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎛 بازگشت به افکت‌ها", callback_data=f"menu:{uid}")]
    ])


def get_after_full_buttons(uid):
    share_url = f"https://t.me/share/url?url=https://t.me/{BOT_USERNAME}&text=این موزیک را با افکت گوش کنید 🎧"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📤 ارسال در یک چت", switch_inline_query="")],
        [InlineKeyboardButton(text="↗️ معرفی بات", url=share_url)],
        [InlineKeyboardButton(text="🎶 افکت دیگر روی همین آهنگ", callback_data=f"menu:{uid}")],
        [InlineKeyboardButton(text="🎧 فایل جدید", callback_data=f"new:{uid}")],
    ])


def get_admin_panel():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📊 آمار کلی", callback_data="admin_stats")],
        [InlineKeyboardButton(text="📅 آمار امروز", callback_data="admin_daily")],
        [InlineKeyboardButton(text="👥 کاربران اخیر", callback_data="admin_users_0")],
        [InlineKeyboardButton(text="🔥 فعال‌های امروز", callback_data="admin_active")],
        [InlineKeyboardButton(text="🎯 تحلیل افکت‌ها", callback_data="admin_effects")],
        [InlineKeyboardButton(text="⛔ لیست بن", callback_data="admin_bans")],
        [InlineKeyboardButton(text="📣 ارسال همگانی", callback_data="admin_broadcast")]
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
        kb.append([InlineKeyboardButton(text=f"{em} {track[:22]}", callback_data=f"hist_{hid}"),
                   InlineKeyboardButton(text=heart, callback_data=f"fav_{hid}")])
    kb.append([InlineKeyboardButton(text="❌ انصراف", callback_data="cancel_action")])
    return InlineKeyboardMarkup(inline_keyboard=kb)


def format_history_text(rows):
    lines = []
    for i, (hid, fid, track, perf, fn, th, dur, eff) in enumerate(rows, 1):
        if eff:
            lines.append(f"{i}. {eff_em(eff)} <b>{esc(track)}</b>\n👤 {esc(perf)}\n🎛 آخرین افکت: {eff_fa(eff)}")
        else:
            lines.append(f"{i}. 🎵 <b>{esc(track)}</b>\n👤 {esc(perf)}\n⏳ بدون افکت")
    return box("🎶 آهنگ‌های من", "\n\n".join(lines), "برای انتخاب روی اسم بزن، برای علاقه‌مندی روی 🤍 بزن", expandable=True)


def format_fav_text(rows):
    if not rows:
        return box("❤️ علاقه‌مندی‌ها", "هنوز چیزی به علاقه‌مندی‌ها اضافه نکردی.")
    lines = []
    for i, (hid, fid, track, perf, fn, th, dur, eff) in enumerate(rows, 1):
        em = eff_em(eff, "🎵") if eff else "🎵"
        lines.append(f"{i}. {em} <b>{esc(track)}</b>\n👤 {esc(perf)}")
    return box("❤️ علاقه‌مندی‌ها", "\n\n".join(lines), expandable=True)


def format_daily_text():
    nu, songs, made, active, top = get_daily_stats()
    if top:
        t = "\n".join([f"{eff_em(e)} {eff_fa(e)}: {c}" for e, c in top])
    else:
        t = "هنوز فعالیتی ثبت نشده."
    return box("📅 آمار امروز", f"🆕 کاربران جدید: {nu}\n🎶 آهنگ امروز: {songs}\n🎧 خروجی امروز: {made}\n🔥 کاربران فعال: {active}", f"⭐ تاپ امروز:\n{t}")


# ---------------------------------------------------------------- ffmpeg
def ok_file(p):
    return bool(p) and os.path.exists(p) and os.path.getsize(p) > 0


async def run_ff(user_id, cmd):
    p = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
    ffmpeg_procs[user_id] = p
    try:
        await p.communicate()
    finally:
        ffmpeg_procs.pop(user_id, None)
    return p.returncode


async def extract_cover_from_input(in_path, tag):
    out = os.path.join(TMP_DIR, f"thumb_embed_{tag}.jpg")
    cmd = ["ffmpeg", "-y", "-i", in_path, "-map", "0:v", "-vframes", "1", "-q:v", "5", out]
    p = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
    await p.communicate()
    if ok_file(out):
        return out
    cleanup(out)
    return None


async def _square_thumb(src, fixed):
    cmd = ["ffmpeg", "-y", "-i", src, "-vf", "scale=320:320:force_original_aspect_ratio=increase,crop=320:320", "-q:v", "9", fixed]
    p = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
    await p.communicate()
    return os.path.exists(fixed) and 0 < os.path.getsize(fixed) < 200 * 1024


async def make_thumb(info, tag, in_path=None):
    raw = os.path.join(TMP_DIR, f"thumb_raw_{tag}.jpg")
    fixed = os.path.join(TMP_DIR, f"thumb_{tag}.jpg")
    try:
        if info.get("thumb_id"):
            tfile = await bot.get_file(info["thumb_id"])
            await bot.download_file(tfile.file_path, raw)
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


async def animate_progress(message: types.Message, effects, stop_event: asyncio.Event, is_group: bool):
    key = eff_key(effects)
    emoji = eff_em(key)
    fa = eff_fa(key)
    spinners = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]
    i = 0
    total = 12
    interval = 3.0 if is_group else 0.7   # در گروه به‌خاطر محدودیت ادیت کندتر
    step = 12 if is_group else 4
    while not stop_event.is_set():
        pct = min(5 + i * step, 97)
        filled = int(pct / 100 * total)
        bar = "▰" * filled + "▱" * (total - filled)
        spin = spinners[i % len(spinners)]
        txt = (f"{emoji} <b>در حال ساخت نسخه کامل...</b> {spin}\n\n"
               f"<blockquote>🎛 افکت: <b>{fa}</b>\n📀 کیفیت: <b>{OUT_BITRATE}kbps</b></blockquote>\n\n"
               f"{bar}  <b>{pct}٪</b>\n\n<blockquote>🎶 لطفا صبر کن... /cancel برای لغو</blockquote>")
        try:
            await message.edit_text(txt)
        except Exception:
            pass
        i += 1
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
        except asyncio.TimeoutError:
            pass
    try:
        full = "▰" * total
        await message.edit_text(f"✅ <b>تکمیل شد!</b> 🎉\n\n{full}  <b>۱۰۰٪</b>\n\n<blockquote>🎧 در حال ارسال...</blockquote>")
    except Exception:
        pass


async def run_effect(chat_id, user_id, status_msg, info, effects, mode, who=""):
    preview = (mode == "preview")
    if user_id in processing:
        try:
            await status_msg.edit_text(box("⏳ صبر کن", "یه پردازش در حال انجامه، تموم شد دوباره بزن."))
        except Exception:
            pass
        return
    processing.add(user_id)
    tag = f"{user_id}_{int(time.time() * 1000)}"
    in_path = os.path.join(TMP_DIR, f"in_{tag}.mp3")
    out_path = os.path.join(TMP_DIR, f"out_{tag}.mp3")
    thumb_path = None
    thumb_task = None
    stop = asyncio.Event()
    anim = None
    key = eff_key(effects)
    is_group = chat_id < 0
    try:
        if not preview:
            anim = asyncio.create_task(animate_progress(status_msg, effects, stop, is_group))
        async with FFMPEG_SEM:
            title, performer, fname = build_names(info, effects)
            safe_title = title.replace('"', '')
            safe_perf = performer.replace('"', '')
            meta = ["-metadata", f"title={safe_title}", "-metadata", f"artist={safe_perf}"]
            f = await bot.get_file(info["file_id"])
            rc = 1

            if preview:
                # فقط ۱۵ ثانیه از وسط آهنگ را مستقیم از لینک تلگرام می‌خواند؛ نیازی به دانلود کامل نیست
                d0 = info.get("duration") or 0
                ss = max(0, min(int(d0 * 0.35), d0 - PREVIEW_SECONDS)) if d0 > PREVIEW_SECONDS else 0
                if info.get("thumb_id"):
                    thumb_task = asyncio.create_task(make_thumb(info, tag, None))
                filt = build_filter(effects, preview=True)

                def pcmd(src):
                    return (["ffmpeg", "-y", "-nostdin", "-loglevel", "error", "-ss", str(ss), "-i", src, "-vn",
                             "-t", str(PREVIEW_SECONDS), "-filter:a", filt, "-c:a", "libmp3lame", "-b:a", "128k",
                             "-id3v2_version", "3"] + meta + [out_path])

                rc = await run_ff(user_id, pcmd(f"https://api.telegram.org/file/bot{TOKEN}/{f.file_path}"))
                if rc is not None and rc > 0 and not ok_file(out_path):
                    # اگر خواندن مستقیم نشد، دانلود و تلاش مجدد
                    await bot.download_file(f.file_path, in_path)
                    rc = await run_ff(user_id, pcmd(in_path))
                if thumb_task:
                    thumb_path = await thumb_task
            else:
                await bot.download_file(f.file_path, in_path)
                thumb_path = await make_thumb(info, tag, in_path)
                filt = build_filter(effects)
                if thumb_path and os.path.exists(thumb_path):
                    cmd = (["ffmpeg", "-y", "-nostdin", "-loglevel", "error", "-i", in_path, "-i", thumb_path,
                            "-filter:a", filt, "-map", "0:a", "-map", "1:v",
                            "-c:a", "libmp3lame", "-b:a", f"{OUT_BITRATE}k", "-c:v", "mjpeg", "-disposition:v", "attached_pic",
                            "-id3v2_version", "3", "-write_id3v2", "1"] + meta + [out_path])
                else:
                    cmd = (["ffmpeg", "-y", "-nostdin", "-loglevel", "error", "-i", in_path, "-filter:a", filt,
                            "-c:a", "libmp3lame", "-b:a", f"{OUT_BITRATE}k", "-id3v2_version", "3"] + meta + [out_path])
                rc = await run_ff(user_id, cmd)

            if rc != 0 or not ok_file(out_path):
                stop.set()
                if anim:
                    await anim
                await status_msg.edit_text(box("❌ خطا", "پردازش فایل ناموفق بود یا لغو شد. دوباره تلاش کن."), reply_markup=back_kb(user_id))
                return

            factor = duration_factor(effects)
            who_line = f"\n🙋 {who}" if who else ""
            thumb = FSInputFile(thumb_path) if thumb_path and os.path.exists(thumb_path) else None

            if preview:
                dur = int(min(PREVIEW_SECONDS, PREVIEW_SECONDS * factor))
                await bot.send_audio(
                    chat_id, audio=FSInputFile(out_path, filename=f"preview {fname}"), title=title, performer=performer,
                    duration=dur or None, thumbnail=thumb,
                    caption=box(f"👂 پیش‌نمایش {PREVIEW_SECONDS} ثانیه‌ای",
                                f"{eff_em(key)} {eff_fa(key)}\n🎵 {esc(title)}{who_line}",
                                "اگه خوشت اومد «نسخه کامل» رو بزن 👇"),
                    reply_markup=preview_kb(user_id))
                try:
                    await status_msg.delete()
                except Exception:
                    pass
                return

            dur = int((info.get("duration") or 0) * factor)
            inc_usage(effects)
            set_hist_effect(info.get("hid"), key)
            stop.set()
            await anim
            await asyncio.sleep(0.5)
            try:
                await status_msg.delete()
            except Exception:
                pass
            sent = await bot.send_audio(
                chat_id, audio=FSInputFile(out_path, filename=fname), title=title, performer=performer,
                duration=dur if dur > 0 else None, thumbnail=thumb,
                caption=box(f"{eff_em(key)} {esc(title)}", f"👤 {esc(performer)}\n🎛 {eff_fa(key)}{who_line}"),
                reply_markup=get_after_full_buttons(user_id))
            if sent.audio:
                add_output(user_id, sent.audio.file_id, title, performer, key, dur)
    except Exception as e:
        stop.set()
        if anim:
            try:
                await anim
            except Exception:
                pass
        try:
            await status_msg.edit_text(box("❌ خطا", esc(e)), reply_markup=back_kb(user_id))
        except Exception:
            pass
    finally:
        stop.set()
        processing.discard(user_id)
        ffmpeg_procs.pop(user_id, None)
        cleanup(in_path, out_path, thumb_path,
                os.path.join(TMP_DIR, f"thumb_raw_{tag}.jpg"),
                os.path.join(TMP_DIR, f"thumb_embed_{tag}.jpg"),
                os.path.join(TMP_DIR, f"thumb_{tag}.jpg"))


# ---------------------------------------------------------------- نمایش لیست‌ها
async def send_profile(user_id, chat_id):
    txt = build_profile_text(get_user_profile(user_id), user_id)
    await clear_nav(chat_id, user_id)
    m = await bot.send_message(chat_id, txt, reply_markup=get_profile_keyboard())
    await nav_push(chat_id, user_id, m.message_id)


async def send_history(user_id, chat_id):
    rows = get_history(user_id)
    await clear_nav(chat_id, user_id)
    if not rows:
        m = await bot.send_message(chat_id, box("🎶 آهنگ‌های من", "هنوز آهنگی نفرستادی. یه موزیک بفرست تا اینجا ذخیره بشه."))
    else:
        m = await bot.send_message(chat_id, format_history_text(rows), reply_markup=build_history_keyboard(rows, user_id))
    await nav_push(chat_id, user_id, m.message_id)


async def send_favs(user_id, chat_id):
    rows = get_favs(user_id)
    await clear_nav(chat_id, user_id)
    if not rows:
        m = await bot.send_message(chat_id, box("❤️ علاقه‌مندی‌ها", "هنوز علاقه‌مندی نداری. از لیست آهنگ‌ها روی 🤍 بزن."))
    else:
        m = await bot.send_message(chat_id, format_fav_text(rows), reply_markup=build_history_keyboard(rows, user_id))
    await nav_push(chat_id, user_id, m.message_id)


async def send_recent_users(chat_id, offset=0):
    limit = 20
    with DB_LOCK:
        cur.execute("SELECT COUNT(*) FROM users")
        total = cur.fetchone()[0] or 0
    rows = get_recent_users(limit, offset)
    if not rows:
        await bot.send_message(chat_id, box("👥 کاربران", "کاربری ثبت نشده."))
        return
    kb, nav = [], []
    if offset > 0:
        nav.append(InlineKeyboardButton(text="⬅️ قبلی", callback_data=f"admin_users_{max(offset - limit, 0)}"))
    if offset + limit < total:
        nav.append(InlineKeyboardButton(text="بعدی ➡️", callback_data=f"admin_users_{offset + limit}"))
    if nav:
        kb.append(nav)
    kb.append([InlineKeyboardButton(text="❌ بستن", callback_data="cancel_action")])
    await bot.send_message(chat_id, format_users_text(rows, offset, total), reply_markup=InlineKeyboardMarkup(inline_keyboard=kb))


async def run_broadcast(admin_id, text=None, copy_msg=None):
    users = get_all_users()
    total = len(users)
    prog = await bot.send_message(admin_id, f"📣 شروع ارسال به {total} کاربر... 0٪", parse_mode=None)
    ok = fail = 0
    for i, uid in enumerate(users, 1):
        if admin_id in broadcast_cancel:
            break
        try:
            if text is not None:
                await bot.send_message(uid, text, parse_mode=None)
            elif copy_msg is not None:
                await copy_msg.copy_to(uid)
            ok += 1
        except Exception as e:
            msg = str(e).lower()
            if "retry after" in msg or "flood" in msg:
                try:
                    s = int(re.findall(r"\d+", msg)[0])
                except Exception:
                    s = 5
                await asyncio.sleep(min(s, 30))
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
                await prog.edit_text(f"📣 در حال ارسال... {i}/{total} ({int(i / total * 100)}٪)\n✅ {ok} | ❌ {fail}", parse_mode=None)
            except Exception:
                pass
        await asyncio.sleep(0.05)
    broadcast_cancel.discard(admin_id)
    broadcast_tasks.pop(admin_id, None)
    done = f"✅ تمام شد.\nموفق: {ok}\nناموفق: {fail}"
    try:
        await prog.edit_text(done, parse_mode=None)
    except Exception:
        await bot.send_message(admin_id, done, parse_mode=None)


# ---------------------------------------------------------------- کامندها
async def group_redirect(m: types.Message, text=None):
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎧 باز کردن بات در پی‌وی", url=f"https://t.me/{BOT_USERNAME}?start=1")]
    ])
    body = text or "این بخش فقط در پی‌وی بات کار می‌کند."
    await m.answer(box("👋 بات افکت موزیک", body), reply_markup=kb)


@dp.message(CommandStart())
async def cmd_start(m: types.Message):
    if is_banned(m.from_user.id):
        await m.answer(box("⛔ محروم", "شما از استفاده از بات محروم شده‌اید."))
        return
    if MAINTENANCE and not is_admin(m.from_user.id):
        await m.answer(box("🛠 تعمیر", "بات در حال تعمیر است. لطفا بعدا تلاش کن."))
        return
    if not is_private(m):
        await group_redirect(m, "یک آهنگ بفرست (یا روی آهنگ ریپلای کن و <code>/fx</code> بزن) تا افکت بزنم 🎧")
        return
    add_user(m.from_user, start=True)
    await clear_nav(m.chat.id, m.from_user.id)
    limit_txt = f"{DAILY_LIMIT} عدد در روز" if DAILY_LIMIT > 0 else "بدون محدودیت"
    msg = await m.answer(
        box("🎧 خوش آمدید!", f"سلام {esc(m.from_user.first_name)} 👋\n\nیک فایل موزیک بفرست تا افکت بزنم.\n\n🚀 سهم روزانه: {limit_txt}",
            "👇 از دکمه‌ها یا کامندها استفاده کن"),
        reply_markup=get_start_keyboard())
    await nav_push(m.chat.id, m.from_user.id, msg.message_id)


HELP_TEXT = box("📖 راهنما",
                "1️⃣ یک موزیک بفرست\n2️⃣ یک یا چند افکت انتخاب کن (قابل ترکیب)\n3️⃣ پیش‌نمایش ۱۵ ثانیه‌ای را بشنو\n4️⃣ اگر خوشت آمد «نسخه کامل» را بزن",
                "📌 کامندها:\n/start شروع\n/profile پروفایل\n/mysongs آهنگ‌های من\n/favs علاقه‌مندی‌ها\n/effects افکت‌ها\n/fx (ریپلای روی آهنگ) در گروه\n/cancel لغو پردازش\n/help راهنما\n\n"
                "💡 در هر چت <code>@" + "BOTNAME" + "</code> را تایپ کن تا آهنگ‌های ساخته‌ات را بفرستی.")


@dp.message(Command("help"))
async def cmd_help(m: types.Message):
    await clear_nav(m.chat.id, m.from_user.id)
    msg = await m.answer(HELP_TEXT.replace("BOTNAME", BOT_USERNAME))
    await nav_push(m.chat.id, m.from_user.id, msg.message_id)


@dp.message(Command("profile"))
async def cmd_profile(m: types.Message):
    if is_banned(m.from_user.id):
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
    uid = m.from_user.id
    p = ffmpeg_procs.get(uid)
    if p and p.returncode is None:
        try:
            p.terminate()
        except Exception:
            pass
        await m.answer(box("❌ لغو", "پردازش لغو شد."))
    elif uid in processing:
        processing.discard(uid)
        await m.answer(box("❌ لغو", "لغو شد."))
    else:
        await m.answer(box("ℹ️", "پردازش فعالی نداری."))


@dp.message(Command("cancel_bcast"))
async def cmd_cancel_bcast(m: types.Message):
    if not is_admin(m.from_user.id):
        return
    broadcast_wait.discard(m.from_user.id)
    broadcast_cancel.add(m.from_user.id)
    t = broadcast_tasks.get(m.from_user.id)
    if t and not t.done():
        t.cancel()
    await m.answer(box("❌ برادکست", "لغو شد."))


@dp.message(Command("effects"))
async def cmd_effects(m: types.Message):
    uid = m.from_user.id
    if is_banned(uid):
        await m.answer(box("⛔ محروم", "شما بن شده‌اید."))
        return
    if MAINTENANCE and not is_admin(uid):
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
    text, kb = menu_payload(uid)
    msg = await m.answer(text, reply_markup=kb)
    await nav_push(m.chat.id, uid, msg.message_id)


@dp.message(Command("fx"))
async def cmd_fx(m: types.Message):
    src = m.reply_to_message
    if not src or not (src.audio or src.voice or src.document):
        await m.answer(box("🎧", "روی یک آهنگ ریپلای کن و <code>/fx</code> بزن."))
        return
    await handle_music(m, src, quiet=False)


# ---------------------------------------------------------------- ادمین
@dp.message(Command("today"))
async def cmd_today(m: types.Message):
    if is_admin(m.from_user.id):
        await m.answer(format_daily_text())


@dp.message(Command("admin"))
async def cmd_admin(m: types.Message):
    if is_admin(m.from_user.id):
        await m.answer(box("👑 پنل مدیریت", "یک گزینه انتخاب کن:"), reply_markup=get_admin_panel())


@dp.message(Command("stats"))
async def cmd_stats(m: types.Message):
    if not is_admin(m.from_user.id):
        return
    total, starts, proc = get_stats()
    await m.answer(box("📊 آمار کلی", f"👥 کاربران: {total}\n🚀 استارت‌ها: {starts}\n🎧 پردازش‌ها: {proc}"))


@dp.message(Command("users"))
async def cmd_users(m: types.Message):
    if is_admin(m.from_user.id):
        await send_recent_users(m.chat.id, 0)


@dp.message(Command("active"))
async def cmd_active(m: types.Message):
    if not is_admin(m.from_user.id):
        return
    rows = get_active_today(50)
    if not rows:
        await m.answer(box("🔥 فعال‌های امروز", "امروز فعالیتی نبوده."))
        return
    lines = [f"• <b>{esc(name) or '—'}</b> | {('@' + esc(uname)) if uname else '—'} | <code>{uid}</code>" for uid, uname, name, last in rows]
    await m.answer(box("🔥 فعال‌های امروز", f"تعداد: {len(rows)}\n\n" + "\n".join(lines), expandable=True))


@dp.message(Command("userinfo"))
async def cmd_userinfo(m: types.Message):
    if not is_admin(m.from_user.id):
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
    txt = box("👤 اطلاعات کاربر",
              f"نام: <b>{esc(p['name'])}</b>\nیوزرنیم: @{esc(p['username']) or '—'}\nآیدی: <code>{uid}</code>\nعضویت: {p['joined']}\n"
              f"آهنگ‌ها: {p['songs']} | ساخته‌ها: {p['made']}\nعلاقه‌مندی: {p['favc']}\nبن: {banned}")
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⛔ بن", callback_data=f"banu_{uid}"),
         InlineKeyboardButton(text="✅ آنبن", callback_data=f"unbanu_{uid}")]
    ])
    await m.answer(txt, reply_markup=kb)


@dp.message(Command("search"))
async def cmd_search(m: types.Message):
    if not is_admin(m.from_user.id):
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
    if not is_admin(m.from_user.id):
        return
    path = os.path.join(TMP_DIR, f"users_{int(time.time())}.csv")
    with DB_LOCK:
        cur.execute("SELECT user_id, username, name, start_count, joined_at, last_seen FROM users ORDER BY last_seen DESC")
        rows = cur.fetchall()
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["user_id", "username", "name", "start_count", "joined_at", "last_seen"])
        w.writerows(rows)
    await m.answer_document(FSInputFile(path, filename="users.csv"), caption=f"👥 خروجی کاربران: {len(rows)} نفر")
    cleanup(path)


@dp.message(Command("maintenance"))
async def cmd_maint(m: types.Message):
    global MAINTENANCE
    if not is_admin(m.from_user.id):
        return
    parts = (m.text or "").split()
    if len(parts) >= 2 and parts[1].lower() in ("on", "off"):
        MAINTENANCE = (parts[1].lower() == "on")
    else:
        MAINTENANCE = not MAINTENANCE
    await m.answer(box("🛠 حالت تعمیر", "روشن" if MAINTENANCE else "خاموش"))


@dp.message(Command("ban"))
async def cmd_ban(m: types.Message):
    if not is_admin(m.from_user.id):
        return
    parts = (m.text or "").split()
    if len(parts) < 2 or not parts[1].isdigit():
        await m.answer(box("ℹ️", "استفاده: <code>/ban آیدی [دلیل]</code>"))
        return
    uid = int(parts[1])
    reason = " ".join(parts[2:]) if len(parts) > 2 else ""
    ban_user(uid, reason)
    processing.discard(uid)
    p = ffmpeg_procs.get(uid)
    if p and p.returncode is None:
        try:
            p.terminate()
        except Exception:
            pass
    await m.answer(box("⛔ بن شد", f"کاربر <code>{uid}</code>\nدلیل: {esc(reason) or '—'}"))


@dp.message(Command("unban"))
async def cmd_unban(m: types.Message):
    if not is_admin(m.from_user.id):
        return
    parts = (m.text or "").split()
    if len(parts) < 2 or not parts[1].isdigit():
        await m.answer(box("ℹ️", "استفاده: <code>/unban آیدی</code>"))
        return
    unban_user(int(parts[1]))
    await m.answer(box("✅ آنبن شد", f"کاربر <code>{parts[1]}</code>"))


@dp.message(Command("banlist"))
async def cmd_banlist(m: types.Message):
    if not is_admin(m.from_user.id):
        return
    rows = get_bans()
    if not rows:
        await m.answer(box("⛔ لیست بن", "خالیه."))
        return
    txt = "\n".join([f"⛔ <code>{u}</code> — {esc(r) or '—'}" for u, r in rows])
    await m.answer(box("⛔ لیست بن", txt, expandable=True))


# ---------------------------------------------------------------- دریافت موزیک (پی‌وی + گروه)
def extract_file(m: types.Message):
    if m.audio:
        f = m.audio
        thumb = f.thumbnail.file_id if f.thumbnail else None
        return f.file_id, getattr(f, "title", None), getattr(f, "performer", None), f.file_name or "music.mp3", thumb, f.duration or 0, f.file_size or 0
    if m.voice:
        f = m.voice
        return f.file_id, "ویس", None, "voice.ogg", None, f.duration or 0, f.file_size or 0
    if m.document:
        f = m.document
        thumb = f.thumbnail.file_id if getattr(f, "thumbnail", None) else None
        return f.file_id, None, None, f.file_name or "music.mp3", thumb, 0, f.file_size or 0
    return None


async def handle_music(m: types.Message, src: types.Message, quiet: bool):
    """m = پیام کاربر (یا کامند)، src = پیامی که فایل در آن است. quiet=True یعنی هشدار نفرست (گروه)."""
    uid = m.from_user.id
    private = is_private(m)

    async def warn(text):
        if not quiet:
            await m.answer(box("⚠️ توجه", text))

    if is_banned(uid):
        await warn("شما از استفاده از بات محروم شده‌اید.")
        return
    if MAINTENANCE and not is_admin(uid):
        await warn("بات در حال تعمیر است.")
        return
    add_user(m.from_user)
    touch_user(uid)
    if uid in processing:
        await warn("صبر کن پردازش قبلی تموم بشه بعد فایل جدید بفرست.")
        return
    data = extract_file(src)
    if not data:
        return
    file_id, title, performer, file_name, thumb_id, duration, fsize = data
    if src.document and not (src.document.mime_type or "").startswith("audio"):
        if not file_name.lower().endswith((".mp3", ".wav", ".ogg", ".m4a", ".flac")):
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
    info = {"file_id": file_id, "title": title, "performer": performer, "file_name": file_name,
            "thumb_id": thumb_id, "duration": duration}
    info["hid"] = add_history(uid, info)
    user_files[uid] = info
    user_sel[uid] = []
    await clear_nav(m.chat.id, uid)
    text, kb = menu_payload(uid)
    msg = await (m.answer(text, reply_markup=kb) if private else src.reply(text, reply_markup=kb))
    await nav_push(m.chat.id, uid, msg.message_id)


@dp.message(F.audio | F.voice | F.document)
async def on_music(m: types.Message):
    if m.from_user is None or m.from_user.is_bot:
        return
    private = is_private(m)
    if private and m.from_user.id in broadcast_wait and is_admin(m.from_user.id):
        broadcast_wait.discard(m.from_user.id)
        t = asyncio.create_task(run_broadcast(m.from_user.id, copy_msg=m))
        broadcast_tasks[m.from_user.id] = t
        await m.answer(box("📣 برادکست", "شروع شد. برای لغو /cancel_bcast را بزن یا دکمه لغو."), reply_markup=get_cancel_keyboard())
        return
    if not private and not GROUP_AUTO:
        return
    await handle_music(m, m, quiet=not private)


@dp.message(F.text)
async def on_text(m: types.Message):
    if m.from_user is None or not is_private(m):  # در گروه به متن‌ها جواب نده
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


# ---------------------------------------------------------------- اینلاین
@dp.inline_query()
async def on_inline(q: types.InlineQuery):
    uid = q.from_user.id
    if is_banned(uid):
        await q.answer([], cache_time=1, is_personal=True)
        return
    rows = get_outputs(uid, q.query.strip(), 30)
    if not rows:
        await q.answer([], cache_time=1, is_personal=True,
                       button=InlineQueryResultsButton(text="🎧 اول یک آهنگ با افکت بساز", start_parameter="start"))
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎧 ساخت افکت با این بات", url=f"https://t.me/{BOT_USERNAME}")]
    ])
    results = []
    for oid, out_id, track, perf, eff in rows:
        results.append(InlineQueryResultCachedAudio(
            id=str(oid), audio_file_id=out_id,
            caption=f"{eff_em(eff)} {esc(track)}\n👤 {esc(perf)}",
            reply_markup=kb))
    await q.answer(results, cache_time=0, is_personal=True)


# ---------------------------------------------------------------- کال‌بک‌ها
async def check_user(c: types.CallbackQuery, owner=None):
    uid = c.from_user.id
    if owner is not None and uid != owner:
        await c.answer("🚫 این منو برای شخص دیگری است.", show_alert=True)
        return False
    if is_banned(uid):
        await c.answer("⛔ بن شده‌اید.", show_alert=True)
        return False
    if MAINTENANCE and not is_admin(uid):
        await c.answer("🛠 بات در حال تعمیر است.", show_alert=True)
        return False
    touch_user(uid)
    return True


def parse_owner(data):
    try:
        return int(data.split(":")[-1])
    except Exception:
        return None


@dp.callback_query(F.data.startswith("t:"))
async def cb_toggle(c: types.CallbackQuery):
    parts = c.data.split(":")
    owner = parse_owner(c.data)
    if len(parts) != 3 or owner is None:
        await c.answer()
        return
    eff = parts[1]
    if not await check_user(c, owner):
        return
    if eff not in PARTS:
        await c.answer()
        return
    if not ensure_file(owner):
        await c.answer("فایل پیدا نشد! دوباره موزیک بفرست.", show_alert=True)
        return
    sel = list(user_sel.get(owner, []))
    if eff in sel:
        sel.remove(eff)
    else:
        if eff in SPEED_GROUP:
            sel = [x for x in sel if x not in SPEED_GROUP]
        sel.append(eff)
    user_sel[owner] = norm(sel)
    await show(c, *menu_payload(owner))
    await c.answer()


@dp.callback_query(F.data.startswith("cl:"))
async def cb_clear_sel(c: types.CallbackQuery):
    owner = parse_owner(c.data)
    if not await check_user(c, owner):
        return
    user_sel[owner] = []
    await show(c, *menu_payload(owner))
    await c.answer("انتخاب‌ها پاک شد 🧹")


@dp.callback_query(F.data.startswith("cx:"))
async def cb_cx(c: types.CallbackQuery):
    owner = parse_owner(c.data)
    if not await check_user(c, owner):
        return
    await try_delete(c.message.chat.id, c.message.message_id)
    await c.answer("انصراف داده شد ❌")


@dp.callback_query(F.data.startswith("menu:"))
async def cb_menu(c: types.CallbackQuery):
    owner = parse_owner(c.data)
    if not await check_user(c, owner):
        return
    if not ensure_file(owner):
        await c.answer("اول یک موزیک بفرست 🎧", show_alert=True)
        return
    await show(c, *menu_payload(owner))
    await c.answer()


@dp.callback_query(F.data.startswith("new:"))
async def cb_new(c: types.CallbackQuery):
    owner = parse_owner(c.data)
    if not await check_user(c, owner):
        return
    hint = "یک فایل موزیک جدید بفرست." if c.message.chat.type == "private" else "یک آهنگ جدید بفرست یا روی آهنگ ریپلای کن و <code>/fx</code> بزن."
    await show(c, box("🎧 فایل جدید", hint))
    await c.answer()


@dp.callback_query(F.data.startswith("pv:"))
async def cb_preview(c: types.CallbackQuery):
    owner = parse_owner(c.data)
    if not await check_user(c, owner):
        return
    if owner in processing:
        await c.answer("⏳ صبر کن پردازش قبلی تموم بشه.", show_alert=True)
        return
    sel = norm(user_sel.get(owner, []))
    if not sel:
        await c.answer("حداقل یک افکت انتخاب کن 🎛", show_alert=True)
        return
    info = ensure_file(owner)
    if not info:
        await c.answer("فایل پیدا نشد! دوباره موزیک بفرست.", show_alert=True)
        return
    await c.answer()
    key = eff_key(sel)
    status = await show(c, box("👂 پیش‌نمایش", f"{eff_em(key)} {eff_fa(key)}\n⚡️ چند ثانیه صبر کن..."))
    await run_effect(c.message.chat.id, owner, status, info, sel, "preview", who=esc(c.from_user.first_name) if c.message.chat.type != "private" else "")


@dp.callback_query(F.data.startswith("fl:"))
async def cb_full(c: types.CallbackQuery):
    owner = parse_owner(c.data)
    if not await check_user(c, owner):
        return
    if owner in processing:
        await c.answer("⏳ یه پردازش در حال انجامه، صبر کن.", show_alert=True)
        return
    ok, tc = check_limit(owner)
    if not ok:
        await c.answer(f"⚠️ سقف روزانه‌ات تموم شد ({DAILY_LIMIT} تا در روز). فردا دوباره بیا.", show_alert=True)
        return
    sel = norm(user_sel.get(owner, []))
    if not sel:
        await c.answer("حداقل یک افکت انتخاب کن 🎛", show_alert=True)
        return
    info = ensure_file(owner)
    if not info:
        await c.answer("فایل پیدا نشد! دوباره موزیک بفرست.", show_alert=True)
        return
    await c.answer()
    if c.message.audio:  # دکمه‌های پیش‌نمایش را بردار تا دوبار نخورد
        try:
            await c.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
    key = eff_key(sel)
    status = await show(c, box(f"{eff_em(key)} شروع پردازش", f"🎛 {eff_fa(key)}"))
    await run_effect(c.message.chat.id, owner, status, info, sel, "full", who=esc(c.from_user.first_name) if c.message.chat.type != "private" else "")


@dp.callback_query(F.data == "show_help")
async def cb_help(c: types.CallbackQuery):
    await show(c, HELP_TEXT.replace("BOTNAME", BOT_USERNAME))
    await c.answer()


@dp.callback_query(F.data == "show_profile")
async def cb_profile(c: types.CallbackQuery):
    if not await check_user(c):
        return
    add_user(c.from_user)
    await try_delete(c.message.chat.id, c.message.message_id)
    await send_profile(c.from_user.id, c.message.chat.id)
    await c.answer()


@dp.callback_query(F.data == "show_effects")
async def cb_show_fx(c: types.CallbackQuery):
    if not await check_user(c):
        return
    uid = c.from_user.id
    if not ensure_file(uid):
        await c.answer("اول یک موزیک بفرست 🎧", show_alert=True)
        return
    await show(c, *menu_payload(uid))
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
    if not await check_user(c):
        return
    try:
        hid = int(c.data.split("_")[1])
    except Exception:
        await c.answer()
        return
    uid = c.from_user.id
    row = get_history_row(hid, uid)
    if not row:
        await c.answer()
        return
    fid, track, perf, fn, th, dur = row
    user_files[uid] = {"file_id": fid, "title": track, "performer": perf, "file_name": fn or "music.mp3",
                       "thumb_id": th or None, "duration": dur or 0, "hid": hid}
    user_sel[uid] = []
    await show(c, *menu_payload(uid))
    await c.answer()


# ---------------------------------------------------------------- کال‌بک‌های ادمین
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
        await c.message.answer(box("⛔ لیست بن", txt, "برای آنبن: <code>/unban آیدی</code>", expandable=True))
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
    t = broadcast_tasks.get(c.from_user.id)
    if t and not t.done():
        t.cancel()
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
        await c.message.answer(box("🔥 فعال‌های امروز", f"تعداد: {len(rows)}\n\n" + "\n".join(lines), expandable=True))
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


# ---------------------------------------------------------------- اجرا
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


async def main():
    global BOT_USERNAME
    cleanup_old_tmp(1)
    try:
        await start_web()
    except Exception:
        pass
    try:
        await setup_commands()
    except Exception:
        pass
    BOT_USERNAME = (await bot.get_me()).username or ""
    print("Bot started...")
    await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())


if __name__ == "__main__":
    asyncio.run(main())
