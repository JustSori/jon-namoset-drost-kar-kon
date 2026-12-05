import asyncio
import os
import sqlite3
import time
import threading
import csv
from datetime import datetime
from aiogram import Bot, Dispatcher, types, F
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, FSInputFile, BotCommand
from aiogram.filters import CommandStart, Command
from aiohttp import web

TOKEN = os.getenv("BOT_TOKEN")
if not TOKEN:
    raise ValueError("BOT_TOKEN تنظیم نشده است.")

ADMIN_IDS = [int(x) for x in os.getenv("ADMIN_ID", "0").split(",") if x.strip().isdigit()]
DAILY_LIMIT = int(os.getenv("DAILY_LIMIT", "20"))
MAX_FILE_SIZE = int(os.getenv("MAX_FILE_SIZE", str(30*1024*1024)))
MAX_DURATION = int(os.getenv("MAX_DURATION", "900"))

TMP_DIR = "tmp"
os.makedirs(TMP_DIR, exist_ok=True)

def is_admin(uid: int):
    return uid in ADMIN_IDS

MAINTENANCE = False

DB_LOCK = threading.Lock()
FFMPEG_SEM = asyncio.Semaphore(2)
ffmpeg_procs = {}
broadcast_tasks = {}
broadcast_cancel = set()

bot = Bot(token=TOKEN)
dp = Dispatcher()
user_files = {}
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
    cur.execute("CREATE TABLE IF NOT EXISTS bans (user_id INTEGER PRIMARY KEY, reason TEXT, created INTEGER)")
    cur.execute("CREATE TABLE IF NOT EXISTS user_settings (user_id INTEGER PRIMARY KEY, quality TEXT DEFAULT '192')")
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

SUFFIX = {"slowed":"(slowed)","slowed_reverb":"(slowed + reverb)","speedup":"(sped up)","nightcore":"(nightcore)","bass":"(bass boosted)","reverb":"(reverb)","8d":"(8d audio)"}
EFFECT_EMOJI = {"slowed":"🐌","slowed_reverb":"🎧","speedup":"⚡️","nightcore":"🌃","bass":"🔊","reverb":"🌊","8d":"🎩"}
EFFECT_FA = {"slowed":"Slowed","slowed_reverb":"Slowed + Reverb","speedup":"Speed Up","nightcore":"Nightcore","bass":"Bass Boost","reverb":"Reverb","8d":"8D"}
FILTERS = {
    "slowed": "asetrate=44100*0.85,aresample=44100,volume=6dB,alimiter=limit=0.95",
    "slowed_reverb": "asetrate=44100*0.85,aresample=44100,aecho=0.8:0.7:60:0.3,volume=6dB,alimiter=limit=0.95,aresample=44100",
    "speedup": "asetrate=44100*1.25,aresample=44100,volume=3dB,alimiter=limit=0.95",
    "nightcore": "asetrate=44100*1.30,aresample=44100,treble=g=4:f=12000,volume=2dB,alimiter=limit=0.95",
    "bass": "bass=g=12:f=110:w=0.6,aresample=44100,volume=4dB,alimiter=limit=0.95",
    "reverb": "aecho=0.8:0.9:1000:0.3,aresample=44100,volume=5dB,alimiter=limit=0.95",
    "8d": "aformat=channel_layouts=stereo,apulsator=hz=0.125,volume=3dB,alimiter=limit=0.95"
}
DURATION_FACTOR = {"slowed":1/0.85,"slowed_reverb":1/0.85,"speedup":1/1.25,"nightcore":1/1.30,"bass":1.0,"reverb":1.0,"8d":1.0}

def box(stage, body, footer=""):
    t = f"{stage}\n\n<blockquote>{body}</blockquote>"
    if footer:
        t += f"\n\n{footer}"
    return t

def day_start_ts():
    d = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    return int(d.timestamp())

def touch_user(uid):
    try:
        with DB_LOCK:
            cur.execute("UPDATE users SET last_seen=? WHERE user_id=?", (int(time.time()), uid))
            con.commit()
    except:
        pass

def add_user(u: types.User):
    now = int(time.time())
    with DB_LOCK:
        cur.execute("INSERT OR IGNORE INTO users (user_id, username, name, start_count, joined_at, last_seen) VALUES (?,?,?,?,?,?)", (u.id, u.username or "", u.first_name or "", 0, now, now))
        cur.execute("UPDATE users SET username=?, name=?, start_count=start_count+1, last_seen=? WHERE user_id=?", (u.username or "", u.first_name or "", now, u.id))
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
        cur.execute("SELECT COUNT(*) FROM history WHERE user_id=? AND created>=? AND effect!=''", (uid, ds))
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
        cur.execute("SELECT COUNT(*) FROM history WHERE created>=? AND effect!=''", (ds,))
        made_today = cur.fetchone()[0] or 0
        cur.execute("SELECT COUNT(DISTINCT user_id) FROM history WHERE created>=?", (ds,))
        active = cur.fetchone()[0] or 0
        cur.execute("SELECT effect, COUNT(*) c FROM history WHERE created>=? AND effect!='' GROUP BY effect ORDER BY c DESC LIMIT 3", (ds,))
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

def inc_usage(effect: str):
    with DB_LOCK:
        cur.execute("UPDATE stats SET value=value+1 WHERE key='processed'")
        cur.execute("INSERT OR IGNORE INTO effect_stats (effect, count) VALUES (?,0)", (effect,))
        cur.execute("UPDATE effect_stats SET count=count+1 WHERE effect=?", (effect,))
        con.commit()

def add_history(user_id, info):
    with DB_LOCK:
        cur.execute("INSERT INTO history (user_id, file_id, track, performer, file_name, thumb_id, duration, effect, created) VALUES (?,?,?,?,?,?,?,?,?)",
            (user_id, info["file_id"],
             info.get("title") or os.path.splitext(info.get("file_name","music"))[0],
             info.get("performer") or "نامشخص",
             info.get("file_name") or "", info.get("thumb_id") or "",
             info.get("duration") or 0, "", int(time.time())))
        con.commit()
        cur.execute("DELETE FROM history WHERE user_id=? AND id NOT IN (SELECT id FROM history WHERE user_id=? ORDER BY created DESC LIMIT 10)", (user_id, user_id))
        con.commit()

def set_last_effect(user_id, effect):
    with DB_LOCK:
        cur.execute("UPDATE history SET effect=? WHERE id = (SELECT id FROM history WHERE user_id=? ORDER BY created DESC LIMIT 1)", (effect, user_id))
        con.commit()

def get_history(user_id):
    with DB_LOCK:
        cur.execute("SELECT id, file_id, track, performer, file_name, thumb_id, duration, effect FROM history WHERE user_id=? ORDER BY created DESC", (user_id,))
        return cur.fetchall()

def get_history_row(hid):
    with DB_LOCK:
        cur.execute("SELECT file_id, track, performer, file_name, thumb_id, duration FROM history WHERE id=?", (hid,))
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

def get_user_quality(uid):
    with DB_LOCK:
        cur.execute("SELECT quality FROM user_settings WHERE user_id=?", (uid,))
        r = cur.fetchone()
    return r[0] if r else "192"

def set_user_quality(uid, q):
    with DB_LOCK:
        cur.execute("INSERT OR REPLACE INTO user_settings (user_id, quality) VALUES (?,?)", (uid, q))
        con.commit()

def get_user_profile(user_id):
    with DB_LOCK:
        cur.execute("SELECT username, name, start_count, joined_at FROM users WHERE user_id=?", (user_id,))
        row = cur.fetchone()
        if not row:
            return None
        username, name, starts, joined = row
        cur.execute("SELECT COUNT(*) FROM history WHERE user_id=?", (user_id,))
        songs = cur.fetchone()[0] or 0
        cur.execute("SELECT COUNT(*) FROM history WHERE user_id=? AND effect!=''", (user_id,))
        made = cur.fetchone()[0] or 0
        cur.execute("SELECT effect, COUNT(*) c FROM history WHERE user_id=? AND effect!='' GROUP BY effect ORDER BY c DESC LIMIT 1", (user_id,))
        top = cur.fetchone()
        top_effect = top[0] if top else ""
        cur.execute("SELECT COUNT(*) FROM favorites WHERE user_id=?", (user_id,))
        favc = cur.fetchone()[0] or 0
    try:
        jdate = datetime.fromtimestamp(joined).strftime("%Y/%m/%d") if joined else "نامشخص"
    except:
        jdate = "نامشخص"
    ok, tc = check_limit(user_id)
    left = max(DAILY_LIMIT - tc, 0) if DAILY_LIMIT > 0 else "نامحدود"
    return {"username": username or "", "name": name or "", "starts": starts or 0, "joined": jdate, "songs": songs, "made": made, "top": top_effect, "favc": favc, "left": left}

def build_profile_text(p, user_id):
    if not p:
        return "هنوز پروفایلی ثبت نشده. /start رو بزن."
    fav = f"{EFFECT_EMOJI.get(p['top'],'🎧')} {EFFECT_FA.get(p['top'], p['top'])}" if p["top"] else "—"
    uname = f"@{p['username']}" if p["username"] else "—"
    body = (f"👤 نام: <b>{p['name']}</b>\n"
            f"🆔 آیدی: <code>{user_id}</code>\n"
            f"🔗 یوزرنیم: {uname}\n"
            f"📅 عضویت: {p['joined']}\n"
            f"🎶 آهنگ‌ها: {p['songs']} | 🎧 ساخته‌ها: {p['made']}\n"
            f"❤️ علاقه‌مندی‌ها: {p['favc']}\n"
            f"⭐ محبوب‌ترین افکت: {fav}\n"
            f"📊 سهم امروز: {p['left']}")
    return box("👤 پروفایل من", body, "👇 از دکمه‌ها استفاده کن:")

def time_ago(ts):
    if not ts:
        return "نامشخص"
    diff = int(time.time()) - ts
    if diff < 60:
        return f"{diff} ثانیه پیش"
    if diff < 3600:
        return f"{diff//60} دقیقه پیش"
    if diff < 86400:
        return f"{diff//3600} ساعت پیش"
    return f"{diff//86400} روز پیش"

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
        return "کاربری نیست."
    lines = []
    for i, (uid, uname, name, last) in enumerate(rows, offset+1):
        try:
            dt = datetime.fromtimestamp(last).strftime("%Y/%m/%d %H:%M") if last else "نامشخص"
        except:
            dt = "نامشخص"
        un = f"@{uname}" if uname else "—"
        lines.append(f"{i}. <b>{name or '—'}</b> | {un}\n🆔 <code>{uid}</code>\n🕒 {dt} ({time_ago(last)})")
    return box("👥 کاربران اخیر", f"👤 کل: {total}\n\n" + "\n\n".join(lines))

async def send_recent_users(chat_id, offset=0):
    limit = 20
    with DB_LOCK:
        cur.execute("SELECT COUNT(*) FROM users")
        total = cur.fetchone()[0] or 0
    rows = get_recent_users(limit, offset)
    if not rows:
        await bot.send_message(chat_id, "کاربری ثبت نشده.")
        return
    kb = []
    nav = []
    if offset > 0:
        nav.append(InlineKeyboardButton(text="⬅️ قبلی", callback_data=f"admin_users_{max(offset-limit,0)}"))
    if offset + limit < total:
        nav.append(InlineKeyboardButton(text="بعدی ➡️", callback_data=f"admin_users_{offset+limit}"))
    if nav:
        kb.append(nav)
    kb.append([InlineKeyboardButton(text="❌ بستن", callback_data="cancel_action")])
    await bot.send_message(chat_id, format_users_text(rows, offset, total), reply_markup=InlineKeyboardMarkup(inline_keyboard=kb), parse_mode="HTML")

def get_profile_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎶 آهنگ‌های من", callback_data="show_history")],
        [InlineKeyboardButton(text="❤️ علاقه‌مندی‌ها", callback_data="show_favs")],
        [InlineKeyboardButton(text="🎧 مشاهده افکت‌ها", callback_data="show_effects")],
        [InlineKeyboardButton(text="❌ بستن", callback_data="cancel_action")],
    ])

async def send_profile(user_id, chat_id, from_cb=False, message=None):
    p = get_user_profile(user_id)
    txt = build_profile_text(p, user_id)
    if from_cb and message is not None:
        await try_delete(chat_id, message.message_id)
    await clear_nav(user_id, chat_id)
    m = await bot.send_message(chat_id, txt, reply_markup=get_profile_keyboard(), parse_mode="HTML")
    await nav_push(user_id, m.message_id)

def build_names(info, effect):
    suffix = SUFFIX.get(effect, effect)
    orig = info.get("title") or os.path.splitext(info.get("file_name", "music"))[0]
    orig = orig.strip() or "music"
    return f"{orig} {suffix}", info.get("performer") or orig, f"{orig} {suffix}.mp3"

def cleanup(*paths):
    for p in paths:
        try:
            if p and os.path.exists(p):
                os.remove(p)
        except:
            pass

def cleanup_old_tmp(hours=1):
    now = time.time()
    try:
        for f in os.listdir(TMP_DIR):
            fp = os.path.join(TMP_DIR, f)
            try:
                if os.path.isfile(fp) and now - os.path.getmtime(fp) > hours*3600:
                    os.remove(fp)
            except:
                pass
    except:
        pass

async def clear_nav(user_id, chat_id, keep_id=None):
    lst = user_nav.get(user_id, [])
    for mid in lst:
        if keep_id and mid == keep_id:
            continue
        try:
            await bot.delete_message(chat_id, mid)
        except:
            pass
    if keep_id:
        user_nav[user_id] = [keep_id]
    else:
        user_nav[user_id] = []

async def nav_push(user_id, msg_id):
    lst = user_nav.get(user_id, [])
    lst.append(msg_id)
    user_nav[user_id] = lst[-5:]

async def try_delete(chat_id, msg_id):
    try:
        await bot.delete_message(chat_id, msg_id)
    except:
        pass

def get_start_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="👤 پروفایل من", callback_data="show_profile")],
        [InlineKeyboardButton(text="🎶 آهنگ‌های من", callback_data="show_history"),
         InlineKeyboardButton(text="❤️ علاقه‌مندی‌ها", callback_data="show_favs")],
        [InlineKeyboardButton(text="📖 راهنما", callback_data="show_help")],
        [InlineKeyboardButton(text="🎧 مشاهده افکت‌ها", callback_data="show_effects")],
    ])

def get_buttons():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🐌 Slowed", callback_data="prev_slowed"),
         InlineKeyboardButton(text="🎧 Slowed + Reverb", callback_data="prev_slowed_reverb")],
        [InlineKeyboardButton(text="🌃 Nightcore", callback_data="prev_nightcore"),
         InlineKeyboardButton(text="⚡️ Speed Up", callback_data="prev_speedup")],
        [InlineKeyboardButton(text="🔊 Bass Boost", callback_data="prev_bass"),
         InlineKeyboardButton(text="🌊 Reverb", callback_data="prev_reverb")],
        [InlineKeyboardButton(text="🎩 8D Audio", callback_data="prev_8d")],
        [InlineKeyboardButton(text="❌ انصراف", callback_data="cancel_action")],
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

def get_quality_keyboard(effect, current="192"):
    def t(q, name):
        star = " ✅" if q == current else ""
        return f"{name}{star}"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t("128","🟢 کیفیت 128 | حجم کم"), callback_data=f"go_{effect}_128")],
        [InlineKeyboardButton(text=t("192","🟡 کیفیت 192 | استاندارد"), callback_data=f"go_{effect}_192")],
        [InlineKeyboardButton(text=t("320","🔴 کیفیت 320 | حداکثر"), callback_data=f"go_{effect}_320")],
        [InlineKeyboardButton(text="🔙 بازگشت", callback_data="back_effects")],
    ])

def get_quality_setting_kb(current):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"128 {'✅' if current=='128' else ''}", callback_data="qdef_128")],
        [InlineKeyboardButton(text=f"192 {'✅' if current=='192' else ''}", callback_data="qdef_192")],
        [InlineKeyboardButton(text=f"320 {'✅' if current=='320' else ''}", callback_data="qdef_320")],
        [InlineKeyboardButton(text="❌ بستن", callback_data="cancel_action")],
    ])

def get_after_full_buttons(bot_username):
    share_url = f"https://t.me/share/url?url=https://t.me/{bot_username}&text=این موزیک را با افکت گوش کنید 🎧"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="↗️ اشتراک‌گذاری", url=share_url)],
        [InlineKeyboardButton(text="🎶 اعمال افکت دیگر", callback_data="back_effects")],
        [InlineKeyboardButton(text="🎧 فایل جدید", callback_data="new_song")],
    ])

def get_cancel_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ انصراف", callback_data="cancel_broadcast")]
    ])

def build_history_keyboard(rows, uid):
    kb = []
    for (hid, fid, track, perf, fn, th, dur, eff) in rows:
        em = EFFECT_EMOJI.get(eff, "🎵") if eff else "🎵"
        heart = "❤️" if is_fav(uid, hid) else "🤍"
        kb.append([InlineKeyboardButton(text=f"{em} {track[:22]}", callback_data=f"hist_{hid}"),
                   InlineKeyboardButton(text=heart, callback_data=f"fav_{hid}")])
    kb.append([InlineKeyboardButton(text="❌ انصراف", callback_data="cancel_action")])
    return InlineKeyboardMarkup(inline_keyboard=kb)

def format_history_text(rows):
    lines = []
    for i, (hid, fid, track, perf, fn, th, dur, eff) in enumerate(rows, 1):
        if eff:
            fa = EFFECT_FA.get(eff, eff)
            em = EFFECT_EMOJI.get(eff, "🎧")
            lines.append(f"{i}. {em} <b>{track}</b>\n👤 {perf}\n🎛 افکت: {fa}")
        else:
            lines.append(f"{i}. 🎵 <b>{track}</b>\n👤 {perf}\n⏳ بدون افکت")
    return "🎶 <b>آهنگ‌های من</b>\n\nبرای انتخاب روی اسم بزن، برای علاقه‌مندی روی 🤍 بزن.\n\n" + "\n\n🤍\n\n".join(lines)

def format_fav_text(rows):
    if not rows:
        return "❤️ هنوز چیزی به علاقه‌مندی‌ها اضافه نکردی."
    lines = []
    for i, (hid, fid, track, perf, fn, th, dur, eff) in enumerate(rows, 1):
        em = EFFECT_EMOJI.get(eff, "🎵") if eff else "🎵"
        lines.append(f"{i}. {em} <b>{track}</b>\n👤 {perf}")
    return "❤️ <b>علاقه‌مندی‌ها</b>\n\n" + "\n\n".join(lines)

def format_daily_text():
    nu, songs, made, active, top = get_daily_stats()
    if top:
        t = "\n".join([f"{EFFECT_EMOJI.get(e,'🎧')} {EFFECT_FA.get(e,e)}: {c}" for e, c in top])
    else:
        t = "هنوز فعالیتی ثبت نشده."
    return box("📅 آمار امروز", f"🆕 کاربران جدید: {nu}\n🎶 آهنگ امروز: {songs}\n🎧 خروجی امروز: {made}\n🔥 کاربران فعال: {active}\n\n⭐ تاپ امروز:\n{t}")

async def extract_cover_from_input(in_path, tag):
    out = os.path.join(TMP_DIR, f"thumb_embed_{tag}.jpg")
    cmd = ["ffmpeg","-y","-i",in_path,"-map","0:v","-vframes","1","-q:v","5",out]
    p = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
    await p.communicate()
    if os.path.exists(out) and os.path.getsize(out) > 0:
        return out
    cleanup(out)
    return None

async def make_thumb(info, tag, in_path=None):
    raw = os.path.join(TMP_DIR, f"thumb_raw_{tag}.jpg")
    fixed = os.path.join(TMP_DIR, f"thumb_{tag}.jpg")
    try:
        src = None
        if info.get("thumb_id"):
            tfile = await bot.get_file(info["thumb_id"])
            await bot.download_file(tfile.file_path, raw)
            src = raw
        elif in_path and os.path.exists(in_path):
            ext = await extract_cover_from_input(in_path, tag)
            if ext:
                cmd = ["ffmpeg","-y","-i",ext,"-vf","scale=320:320:force_original_aspect_ratio=increase,crop=320:320","-q:v","9",fixed]
                p = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
                await p.communicate()
                cleanup(ext, raw)
                if os.path.exists(fixed) and 0 < os.path.getsize(fixed) < 200*1024:
                    return fixed
                return None
            else:
                return None
        if not src or not os.path.exists(src):
            return None
        cmd = ["ffmpeg","-y","-i",src,"-vf","scale=320:320:force_original_aspect_ratio=increase,crop=320:320","-q:v","9",fixed]
        p = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        await p.communicate()
        if os.path.exists(fixed) and 0 < os.path.getsize(fixed) < 200*1024:
            cleanup(raw)
            return fixed
        return None
    except:
        return None

async def animate_progress(message: types.Message, effect: str, bitrate: str, stop_event: asyncio.Event):
    emoji = EFFECT_EMOJI.get(effect, "🎧")
    fa = EFFECT_FA.get(effect, effect)
    spinners = ["⠋","⠙","⠹","⠸","⠼","⠴","⠦","⠧","⠇","⠏"]
    i = 0
    total = 12
    while not stop_event.is_set():
        pct = min(5 + i * 4, 97)
        filled = int(pct / 100 * total)
        bar = "▰" * filled + "▱" * (total - filled)
        spin = spinners[i % len(spinners)]
        txt = (f"{emoji} <b>در حال ساخت آهنگ...</b> {spin}\n\n"
               f"<blockquote>🎛 افکت: <b>{fa}</b>\n📀 کیفیت: <b>{bitrate}kbps</b></blockquote>\n\n"
               f"{bar}  <b>{pct}٪</b>\n\n🎶 لطفا صبر کنید... /cancel برای لغو")
        try:
            await message.edit_text(txt, parse_mode="HTML")
        except:
            pass
        i += 1
        await asyncio.sleep(0.6)
    try:
        full = "▰" * total
        await message.edit_text(f"✅ <b>تکمیل شد!</b> 🎉\n\n{full}  <b>۱۰۰٪</b>\n\n🎧 در حال ارسال...", parse_mode="HTML")
    except:
        pass

async def process_effect(chat_id, user_id, status_msg, info, effect, bitrate):
    if user_id in processing:
        try:
            await status_msg.edit_text("⏳ یه پردازش در حال انجامه، صبر کن تموم بشه بعد دوباره بزن.")
        except:
            pass
        return
    processing.add(user_id)
    tag = f"{user_id}_{int(time.time())}"
    in_path = os.path.join(TMP_DIR, f"in_{tag}.mp3")
    out_path = os.path.join(TMP_DIR, f"out_{tag}.mp3")
    thumb_path = None
    raw_thumb = os.path.join(TMP_DIR, f"thumb_raw_{tag}.jpg")
    embed_thumb = os.path.join(TMP_DIR, f"thumb_embed_{tag}.jpg")
    fixed_thumb = os.path.join(TMP_DIR, f"thumb_{tag}.jpg")
    stop = asyncio.Event()
    anim = asyncio.create_task(animate_progress(status_msg, effect, bitrate, stop))
    try:
        async with FFMPEG_SEM:
            f = await bot.get_file(info["file_id"])
            await bot.download_file(f.file_path, in_path)
            thumb_path = await make_thumb(info, tag, in_path)
            filt = FILTERS[effect]
            title, performer, fname = build_names(info, effect)
            safe_title = title.replace('"','')
            safe_perf = performer.replace('"','')
            if thumb_path and os.path.exists(thumb_path):
                cmd = ["ffmpeg","-y","-i",in_path,"-i",thumb_path,"-filter:a",filt,"-map","0:a","-map","1:v",
                       "-c:a","libmp3lame","-b:a",f"{bitrate}k","-c:v","mjpeg","-disposition:v","attached_pic",
                       "-id3v2_version","3","-write_id3v2","1",
                       "-metadata",f"title={safe_title}","-metadata",f"artist={safe_perf}",out_path]
            else:
                cmd = ["ffmpeg","-y","-i",in_path,"-filter:a",filt,"-c:a","libmp3lame","-b:a",f"{bitrate}k",
                       "-id3v2_version","3",
                       "-metadata",f"title={safe_title}","-metadata",f"artist={safe_perf}",out_path]
            p = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            ffmpeg_procs[user_id] = p
            await p.communicate()
            ffmpeg_procs.pop(user_id, None)
            if p.returncode != 0 or not os.path.exists(out_path) or os.path.getsize(out_path) == 0:
                stop.set()
                await anim
                await status_msg.edit_text("❌ خطا در پردازش فایل یا لغو شد. لطفا دوباره تلاش کن.")
                cleanup(in_path, out_path)
                return
            dur = int((info.get("duration") or 0) * DURATION_FACTOR.get(effect, 1.0))
            me = await bot.get_me()
            inc_usage(effect)
            set_last_effect(user_id, effect)
            stop.set()
            await anim
            await asyncio.sleep(0.5)
            try:
                await status_msg.delete()
            except:
                pass
            await clear_nav(user_id, chat_id)
            audio = FSInputFile(out_path, filename=fname)
            thumb = FSInputFile(thumb_path) if thumb_path and os.path.exists(thumb_path) else None
            await bot.send_audio(chat_id, audio=audio, title=title, performer=performer,
                duration=dur if dur > 0 else None, thumbnail=thumb,
                caption=f"{EFFECT_EMOJI.get(effect,'🎧')} {title}\n👤 {performer}",
                reply_markup=get_after_full_buttons(me.username))
    except Exception as e:
        stop.set()
        try:
            await anim
        except:
            pass
        try:
            await status_msg.edit_text(f"❌ خطا: {e}")
        except:
            pass
    finally:
        processing.discard(user_id)
        ffmpeg_procs.pop(user_id, None)
        cleanup(in_path, out_path, thumb_path, raw_thumb, embed_thumb, fixed_thumb)

async def send_history(user_id, chat_id):
    rows = get_history(user_id)
    if not rows:
        m = await bot.send_message(chat_id, "🎶 هنوز آهنگی نفرستادی. یه موزیک بفرست تا اینجا ذخیره بشه.")
        await nav_push(user_id, m.message_id)
        return
    await clear_nav(user_id, chat_id)
    m = await bot.send_message(chat_id, format_history_text(rows), reply_markup=build_history_keyboard(rows, user_id), parse_mode="HTML")
    await nav_push(user_id, m.message_id)

async def send_favs(user_id, chat_id):
    rows = get_favs(user_id)
    await clear_nav(user_id, chat_id)
    if not rows:
        m = await bot.send_message(chat_id, "❤️ هنوز علاقه‌مندی نداری. از لیست آهنگ‌ها روی 🤍 بزن.")
        await nav_push(user_id, m.message_id)
        return
    m = await bot.send_message(chat_id, format_fav_text(rows), reply_markup=build_history_keyboard(rows, user_id), parse_mode="HTML")
    await nav_push(user_id, m.message_id)

async def run_broadcast(admin_id, text=None, copy_msg=None):
    users = get_all_users()
    total = len(users)
    prog = await bot.send_message(admin_id, f"📣 شروع ارسال به {total} کاربر... 0٪")
    ok = fail = 0
    for i, uid in enumerate(users, 1):
        if admin_id in broadcast_cancel:
            break
        try:
            if text is not None:
                await bot.send_message(uid, text)
            elif copy_msg is not None:
                await copy_msg.copy_to(uid)
            ok += 1
        except Exception as e:
            msg = str(e).lower()
            if "retry after" in msg or "flood" in msg:
                try:
                    import re
                    s = int(re.findall(r"\d+", msg)[0])
                except:
                    s = 5
                await asyncio.sleep(min(s, 30))
                try:
                    if text is not None:
                        await bot.send_message(uid, text)
                    else:
                        await copy_msg.copy_to(uid)
                    ok += 1
                except:
                    fail += 1
            else:
                fail += 1
        if i % 20 == 0:
            try:
                await prog.edit_text(f"📣 در حال ارسال... {i}/{total} ({int(i/total*100)}٪)\n✅ {ok} | ❌ {fail}")
            except:
                pass
        await asyncio.sleep(0.05)
    broadcast_cancel.discard(admin_id)
    broadcast_tasks.pop(admin_id, None)
    try:
        await prog.edit_text(f"✅ تمام شد.\nموفق: {ok}\nناموفق: {fail}")
    except:
        await bot.send_message(admin_id, f"✅ تمام شد.\nموفق: {ok}\nناموفق: {fail}")

@dp.message(CommandStart())
async def cmd_start(m: types.Message):
    if is_banned(m.from_user.id):
        await m.answer("⛔ شما از استفاده از بات محروم شده‌اید.")
        return
    if MAINTENANCE and not is_admin(m.from_user.id):
        await m.answer("🛠 بات در حال تعمیر است. لطفا بعدا تلاش کن.")
        return
    add_user(m.from_user)
    await clear_nav(m.from_user.id, m.chat.id)
    limit_txt = f"{DAILY_LIMIT} عدد در روز" if DAILY_LIMIT > 0 else "بدون محدودیت"
    msg = await m.answer(box("🎧 خوش آمدید!", f"سلام {m.from_user.first_name} 👋\n\nیک فایل موزیک بفرست تا افکت بزنم.\n\n🚀 سهم روزانه: {limit_txt}", "👇 از دکمه‌ها یا کامندها استفاده کن:"),
        reply_markup=get_start_keyboard(), parse_mode="HTML")
    await nav_push(m.from_user.id, msg.message_id)

@dp.message(Command("help"))
async def cmd_help(m: types.Message):
    await clear_nav(m.from_user.id, m.chat.id)
    msg = await m.answer(box("📖 راهنما", "1️⃣ یک موزیک بفرست\n2️⃣ افکت را انتخاب کن\n3️⃣ کیفیت را انتخاب کن\n\n📌 کامندها:\n/start شروع\n/profile پروفایل\n/mysongs آهنگ‌های من\n/favs علاقه‌مندی‌ها\n/effects افکت‌ها\n/quality کیفیت پیش‌فرض\n/cancel لغو پردازش\n/help راهنما"), parse_mode="HTML")
    await nav_push(m.from_user.id, msg.message_id)

@dp.message(Command("profile"))
async def cmd_profile(m: types.Message):
    if is_banned(m.from_user.id):
        return
    add_user(m.from_user)
    touch_user(m.from_user.id)
    await send_profile(m.from_user.id, m.chat.id)

@dp.message(Command("mysongs"))
async def cmd_mysongs(m: types.Message):
    touch_user(m.from_user.id)
    await send_history(m.from_user.id, m.chat.id)

@dp.message(Command("history"))
async def cmd_history(m: types.Message):
    await send_history(m.from_user.id, m.chat.id)

@dp.message(Command("songs"))
async def cmd_songs(m: types.Message):
    await send_history(m.from_user.id, m.chat.id)

@dp.message(Command("favs"))
async def cmd_favs(m: types.Message):
    touch_user(m.from_user.id)
    await send_favs(m.from_user.id, m.chat.id)

@dp.message(Command("quality"))
async def cmd_quality(m: types.Message):
    q = get_user_quality(m.from_user.id)
    await m.answer(f"📀 کیفیت پیش‌فرض فعلی: <b>{q}</b>\nانتخاب کن:", reply_markup=get_quality_setting_kb(q), parse_mode="HTML")

@dp.message(Command("cancel"))
async def cmd_cancel(m: types.Message):
    uid = m.from_user.id
    p = ffmpeg_procs.get(uid)
    if p and p.returncode is None:
        try:
            p.terminate()
        except:
            pass
        await m.answer("❌ پردازش لغو شد.")
    else:
        if uid in processing:
            processing.discard(uid)
            await m.answer("❌ لغو شد.")
        else:
            await m.answer("پردازش فعالی نداری.")

@dp.message(Command("today"))
async def cmd_today(m: types.Message):
    if not is_admin(m.from_user.id):
        return
    await m.answer(format_daily_text(), parse_mode="HTML")

@dp.message(Command("effects"))
async def cmd_effects(m: types.Message):
    if is_banned(m.from_user.id):
        await m.answer("⛔ شما بن شده‌اید.")
        return
    if MAINTENANCE and not is_admin(m.from_user.id):
        await m.answer("🛠 بات در حال تعمیر است.")
        return
    touch_user(m.from_user.id)
    if m.from_user.id not in user_files:
        rows = get_history(m.from_user.id)
        if rows:
            hid, fid, track, perf, fn, th, dur, eff = rows[0]
            user_files[m.from_user.id] = {"file_id": fid, "title": track, "performer": perf, "file_name": fn or "music.mp3", "thumb_id": th or None, "duration": dur or 0}
        else:
            await m.answer("اول یک موزیک بفرست 🎧")
            return
    await clear_nav(m.from_user.id, m.chat.id)
    msg = await m.answer("🎛 یک افکت انتخاب کن:", reply_markup=get_buttons())
    await nav_push(m.from_user.id, msg.message_id)

@dp.message(Command("admin"))
async def cmd_admin(m: types.Message):
    if not is_admin(m.from_user.id):
        return
    await m.answer("👑 پنل مدیریت:", reply_markup=get_admin_panel())

@dp.message(Command("stats"))
async def cmd_stats(m: types.Message):
    if not is_admin(m.from_user.id):
        return
    total, starts, proc = get_stats()
    await m.answer(box("📊 آمار کلی", f"👥 کاربران: {total}\n🚀 استارت‌ها: {starts}\n🎧 پردازش‌ها: {proc}"), parse_mode="HTML")

@dp.message(Command("users"))
async def cmd_users(m: types.Message):
    if not is_admin(m.from_user.id):
        return
    await send_recent_users(m.chat.id, 0)

@dp.message(Command("active"))
async def cmd_active(m: types.Message):
    if not is_admin(m.from_user.id):
        return
    rows = get_active_today(50)
    if not rows:
        await m.answer("امروز فعالیتی نبوده.")
        return
    lines = []
    for uid, uname, name, last in rows:
        un = f"@{uname}" if uname else "—"
        lines.append(f"• <b>{name or '—'}</b> | {un} | <code>{uid}</code>")
    await m.answer(box("🔥 فعال‌های امروز", f"تعداد: {len(rows)}\n\n" + "\n".join(lines)), parse_mode="HTML")

@dp.message(Command("userinfo"))
async def cmd_userinfo(m: types.Message):
    if not is_admin(m.from_user.id):
        return
    parts = (m.text or "").split()
    if len(parts) < 2 or not parts[1].isdigit():
        await m.answer("استفاده: /userinfo آیدی")
        return
    uid = int(parts[1])
    p = get_user_profile(uid)
    if not p:
        await m.answer("کاربر پیدا نشد.")
        return
    banned = "⛔ بله" if is_banned(uid) else "✅ نه"
    txt = box("👤 اطلاعات کاربر", f"نام: <b>{p['name']}</b>\nیوزرنیم: @{p['username'] or '—'}\nآیدی: <code>{uid}</code>\nعضویت: {p['joined']}\nآهنگ‌ها: {p['songs']} | ساخته‌ها: {p['made']}\nعلاقه‌مندی: {p['favc']}\nبن: {banned}")
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⛔ بن", callback_data=f"banu_{uid}"),
         InlineKeyboardButton(text="✅ آنبن", callback_data=f"unbanu_{uid}")]
    ])
    await m.answer(txt, reply_markup=kb, parse_mode="HTML")

@dp.message(Command("search"))
async def cmd_search(m: types.Message):
    if not is_admin(m.from_user.id):
        return
    parts = (m.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await m.answer("استفاده: /search یوزرنیم یا اسم یا بخشی از آیدی")
        return
    rows = search_users_q(parts[1].lstrip("@"))
    if not rows:
        await m.answer("چیزی پیدا نشد.")
        return
    await m.answer(format_users_text(rows, 0, len(rows)), parse_mode="HTML")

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
        w.writerow(["user_id","username","name","start_count","joined_at","last_seen"])
        w.writerows(rows)
    await m.answer_document(FSInputFile(path, filename="users.csv"), caption=f"👥 خروجی کاربران: {len(rows)} نفر")

@dp.message(Command("maintenance"))
async def cmd_maint(m: types.Message):
    global MAINTENANCE
    if not is_admin(m.from_user.id):
        return
    parts = (m.text or "").split()
    if len(parts) >= 2 and parts[1].lower() in ("on","off"):
        MAINTENANCE = (parts[1].lower() == "on")
    else:
        MAINTENANCE = not MAINTENANCE
    await m.answer(f"🛠 حالت تعمیر: {'روشن' if MAINTENANCE else 'خاموش'}")

@dp.message(Command("ban"))
async def cmd_ban(m: types.Message):
    if not is_admin(m.from_user.id):
        return
    parts = (m.text or "").split()
    if len(parts) < 2 or not parts[1].isdigit():
        await m.answer("استفاده: /ban آیدی [دلیل]")
        return
    uid = int(parts[1])
    reason = " ".join(parts[2:]) if len(parts) > 2 else ""
    ban_user(uid, reason)
    processing.discard(uid)
    p = ffmpeg_procs.get(uid)
    if p and p.returncode is None:
        try:
            p.terminate()
        except:
            pass
    await m.answer(f"⛔ کاربر {uid} بن شد.\nدلیل: {reason or '—'}")

@dp.message(Command("unban"))
async def cmd_unban(m: types.Message):
    if not is_admin(m.from_user.id):
        return
    parts = (m.text or "").split()
    if len(parts) < 2 or not parts[1].isdigit():
        await m.answer("استفاده: /unban آیدی")
        return
    unban_user(int(parts[1]))
    await m.answer(f"✅ کاربر {parts[1]} آنبن شد.")

@dp.message(Command("banlist"))
async def cmd_banlist(m: types.Message):
    if not is_admin(m.from_user.id):
        return
    rows = get_bans()
    if not rows:
        await m.answer("لیست بن خالیه.")
        return
    txt = "\n".join([f"⛔ <code>{u}</code> — {r or '—'}" for u, r in rows])
    await m.answer(box("⛔ لیست بن", txt), parse_mode="HTML")

def extract_file(m: types.Message):
    if m.audio:
        f = m.audio
        thumb = f.thumbnail.file_id if f.thumbnail else None
        return f.file_id, getattr(f,"title",None), getattr(f,"performer",None), f.file_name or "music.mp3", thumb, f.duration or 0, f.file_size or 0
    if m.voice:
        f = m.voice
        return f.file_id, "ویس", None, "voice.ogg", None, f.duration or 0, f.file_size or 0
    if m.document:
        f = m.document
        thumb = f.thumbnail.file_id if getattr(f,"thumbnail",None) else None
        return f.file_id, None, None, f.file_name or "music.mp3", thumb, 0, f.file_size or 0
    return None

@dp.message(F.audio | F.voice | F.document)
async def on_music(m: types.Message):
    if is_banned(m.from_user.id):
        await m.answer("⛔ شما از استفاده از بات محروم شده‌اید.")
        return
    if m.from_user.id in broadcast_wait and is_admin(m.from_user.id):
        broadcast_wait.discard(m.from_user.id)
        t = asyncio.create_task(run_broadcast(m.from_user.id, copy_msg=m))
        broadcast_tasks[m.from_user.id] = t
        await m.answer("📣 برادکست شروع شد. برای لغو /cancel_bcast را بزن یا دکمه لغو.", reply_markup=get_cancel_keyboard())
        return
    if MAINTENANCE and not is_admin(m.from_user.id):
        await m.answer("🛠 بات در حال تعمیر است.")
        return
    add_user(m.from_user)
    touch_user(m.from_user.id)
    if m.from_user.id in processing:
        await m.answer("⏳ صبر کن پردازش قبلی تموم بشه بعد فایل جدید بفرست.")
        return
    data = extract_file(m)
    if not data:
        return
    file_id, title, performer, file_name, thumb_id, duration, fsize = data
    if m.document and not (m.document.mime_type or "").startswith("audio"):
        if not file_name.lower().endswith((".mp3",".wav",".ogg",".m4a",".flac")):
            await m.answer("⚠️ لطفا فقط فایل صوتی / موزیک بفرستید.")
            return
    if fsize and fsize > MAX_FILE_SIZE:
        await m.answer(f"⚠️ حجم فایل زیاد است. حداکثر {MAX_FILE_SIZE//1024//1024} مگابایت.")
        return
    if duration and duration > MAX_DURATION:
        await m.answer(f"⚠️ زمان فایل زیاد است. حداکثر {MAX_DURATION//60} دقیقه.")
        return
    if not title:
        title = os.path.splitext(file_name)[0]
    info = {"file_id": file_id, "title": title, "performer": performer, "file_name": file_name, "thumb_id": thumb_id, "duration": duration}
    user_files[m.from_user.id] = info
    add_history(m.from_user.id, info)
    await clear_nav(m.from_user.id, m.chat.id)
    msg = await m.answer(box("🎵 فایل دریافت شد", f"<b>{info['title']}</b>\n👤 {info['performer'] or 'نامشخص'}\n\n🎛 حالا یک افکت انتخاب کن:"), reply_markup=get_buttons(), parse_mode="HTML")
    await nav_push(m.from_user.id, msg.message_id)

@dp.message(F.text)
async def on_text(m: types.Message):
    if is_banned(m.from_user.id):
        return
    if m.from_user.id in broadcast_wait and is_admin(m.from_user.id):
        broadcast_wait.discard(m.from_user.id)
        t = asyncio.create_task(run_broadcast(m.from_user.id, text=m.text))
        broadcast_tasks[m.from_user.id] = t
        await m.answer("📣 برادکست متنی شروع شد.", reply_markup=get_cancel_keyboard())
        return
    if m.text.startswith("/"):
        return
    add_user(m.from_user)
    touch_user(m.from_user.id)
    await m.answer("🎧 یک فایل موزیک بفرست تا شروع کنیم.", reply_markup=get_start_keyboard())

@dp.callback_query(F.data == "show_help")
async def cb_help(c: types.CallbackQuery):
    await try_delete(c.message.chat.id, c.message.message_id)
    await clear_nav(c.from_user.id, c.message.chat.id)
    msg = await c.message.answer(box("📖 راهنما", "1️⃣ یک موزیک بفرست\n2️⃣ افکت را انتخاب کن\n3️⃣ کیفیت را انتخاب کن\n\n⏳ بعد چند ثانیه فایل نهایی را می‌گیری."), parse_mode="HTML")
    await nav_push(c.from_user.id, msg.message_id)
    await c.answer()

@dp.callback_query(F.data == "show_profile")
async def cb_profile(c: types.CallbackQuery):
    if is_banned(c.from_user.id):
        await c.answer("⛔ بن شده‌اید.", show_alert=True)
        return
    add_user(c.from_user)
    touch_user(c.from_user.id)
    await send_profile(c.from_user.id, c.message.chat.id, from_cb=True, message=c.message)
    await c.answer()

@dp.callback_query(F.data == "show_effects")
async def cb_show_fx(c: types.CallbackQuery):
    if is_banned(c.from_user.id):
        await c.answer("⛔ بن شده‌اید.", show_alert=True)
        return
    touch_user(c.from_user.id)
    if c.from_user.id not in user_files:
        rows = get_history(c.from_user.id)
        if rows:
            hid, fid, track, perf, fn, th, dur, eff = rows[0]
            user_files[c.from_user.id] = {"file_id": fid, "title": track, "performer": perf, "file_name": fn or "music.mp3", "thumb_id": th or None, "duration": dur or 0}
        else:
            await c.answer("اول یک موزیک بفرست 🎧", show_alert=True)
            return
    await try_delete(c.message.chat.id, c.message.message_id)
    await clear_nav(c.from_user.id, c.message.chat.id)
    msg = await c.message.answer("🎛 یک افکت انتخاب کن:", reply_markup=get_buttons())
    await nav_push(c.from_user.id, msg.message_id)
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

@dp.callback_query(F.data == "back_effects")
async def cb_back(c: types.CallbackQuery):
    await try_delete(c.message.chat.id, c.message.message_id)
    await clear_nav(c.from_user.id, c.message.chat.id)
    msg = await c.message.answer("🎛 یک افکت انتخاب کن:", reply_markup=get_buttons())
    await nav_push(c.from_user.id, msg.message_id)
    await c.answer()

@dp.callback_query(F.data == "new_song")
async def cb_new(c: types.CallbackQuery):
    await try_delete(c.message.chat.id, c.message.message_id)
    await clear_nav(c.from_user.id, c.message.chat.id)
    msg = await c.message.answer("🎧 یک فایل موزیک جدید بفرست.")
    await nav_push(c.from_user.id, msg.message_id)
    await c.answer()

@dp.callback_query(F.data == "cancel_action")
async def cb_cancel(c: types.CallbackQuery):
    try:
        await c.message.delete()
    except:
        pass
    await c.answer("انصراف داده شد ❌")

@dp.callback_query(F.data.startswith("qdef_"))
async def cb_qdef(c: types.CallbackQuery):
    q = c.data.split("_")[1]
    if q not in ("128","192","320"):
        await c.answer()
        return
    set_user_quality(c.from_user.id, q)
    try:
        await c.message.edit_reply_markup(reply_markup=get_quality_setting_kb(q))
    except:
        pass
    await c.answer(f"کیفیت پیش‌فرض {q} شد ✅")

@dp.callback_query(F.data.startswith("fav_"))
async def cb_fav(c: types.CallbackQuery):
    hid = int(c.data.split("_")[1])
    added = toggle_fav(c.from_user.id, hid)
    await c.answer("❤️ به علاقه‌مندی‌ها اضافه شد." if added else "🤍 از علاقه‌مندی‌ها حذف شد.")
    try:
        rows = get_history(c.from_user.id)
        if rows:
            await c.message.edit_reply_markup(reply_markup=build_history_keyboard(rows, c.from_user.id))
    except:
        pass

@dp.callback_query(F.data.startswith("prev_"))
async def cb_prev(c: types.CallbackQuery):
    effect = c.data.replace("prev_", "", 1)
    if effect not in FILTERS:
        await c.answer()
        return
    if is_banned(c.from_user.id):
        await c.answer("⛔ بن شده‌اید.", show_alert=True)
        return
    touch_user(c.from_user.id)
    if c.from_user.id in processing:
        await c.answer("⏳ صبر کن پردازش قبلی تموم بشه.", show_alert=True)
        return
    if c.from_user.id not in user_files:
        await c.answer("فایل پیدا نشد! دوباره موزیک بفرست.", show_alert=True)
        return
    await try_delete(c.message.chat.id, c.message.message_id)
    await clear_nav(c.from_user.id, c.message.chat.id)
    dq = get_user_quality(c.from_user.id)
    msg = await c.message.answer(f"{EFFECT_EMOJI.get(effect,'🎧')} افکت <b>{EFFECT_FA.get(effect, effect)}</b>\n\nکیفیت خروجی را انتخاب کن:", reply_markup=get_quality_keyboard(effect, dq), parse_mode="HTML")
    await nav_push(c.from_user.id, msg.message_id)
    await c.answer()

@dp.callback_query(F.data.startswith("go_"))
async def cb_go(c: types.CallbackQuery):
    parts = c.data.split("_")
    bitrate = parts[-1]
    effect = "_".join(parts[1:-1])
    if effect not in FILTERS or bitrate not in ("128", "192", "320"):
        await c.answer()
        return
    if is_banned(c.from_user.id):
        await c.answer("⛔ بن شده‌اید.", show_alert=True)
        return
    if MAINTENANCE and not is_admin(c.from_user.id):
        await c.answer("🛠 بات در حال تعمیر است.", show_alert=True)
        return
    touch_user(c.from_user.id)
    if c.from_user.id in processing:
        await c.answer("⏳ یه پردازش در حال انجامه، صبر کن.", show_alert=True)
        return
    ok, tc = check_limit(c.from_user.id)
    if not ok:
        await c.answer(f"⚠️ سقف روزانه‌ات تموم شد ({DAILY_LIMIT} تا در روز). فردا دوباره بیا.", show_alert=True)
        return
    if c.from_user.id not in user_files:
        await c.answer("فایل پیدا نشد! دوباره بفرست.", show_alert=True)
        return
    info = user_files[c.from_user.id]
    await try_delete(c.message.chat.id, c.message.message_id)
    await clear_nav(c.from_user.id, c.message.chat.id)
    status = await c.message.answer(f"{EFFECT_EMOJI.get(effect,'🎧')} در حال شروع پردازش...", parse_mode="HTML")
    await c.answer()
    await process_effect(c.message.chat.id, c.from_user.id, status, info, effect, bitrate)

@dp.callback_query(F.data.startswith("hist_"))
async def cb_hist(c: types.CallbackQuery):
    hid = int(c.data.split("_")[1])
    row = get_history_row(hid)
    if not row:
        await c.answer()
        return
    fid, track, perf, fn, th, dur = row
    user_files[c.from_user.id] = {"file_id": fid, "title": track, "performer": perf, "file_name": fn or "music.mp3", "thumb_id": th or None, "duration": dur or 0}
    await try_delete(c.message.chat.id, c.message.message_id)
    await clear_nav(c.from_user.id, c.message.chat.id)
    msg = await c.message.answer(f"🎵 <b>{track}</b>\n👤 {perf}\n\nحالا افکت انتخاب کن:", reply_markup=get_buttons(), parse_mode="HTML")
    await nav_push(c.from_user.id, msg.message_id)
    await c.answer()

@dp.callback_query(F.data == "admin_stats")
async def cb_astats(c: types.CallbackQuery):
    if not is_admin(c.from_user.id):
        return
    total, starts, proc = get_stats()
    await c.message.answer(box("📊 آمار کلی", f"👥 کاربران: {total}\n🚀 استارت‌ها: {starts}\n🎧 پردازش‌ها: {proc}"), parse_mode="HTML")
    await c.answer()

@dp.callback_query(F.data == "admin_daily")
async def cb_adaily(c: types.CallbackQuery):
    if not is_admin(c.from_user.id):
        return
    await c.message.answer(format_daily_text(), parse_mode="HTML")
    await c.answer()

@dp.callback_query(F.data == "admin_effects")
async def cb_aeffects(c: types.CallbackQuery):
    if not is_admin(c.from_user.id):
        return
    rows = get_effect_stats()
    if not rows:
        await c.message.answer("هنوز افکتی استفاده نشده.")
    else:
        txt = "\n".join([f"{EFFECT_EMOJI.get(e,'🎧')} {EFFECT_FA.get(e,e)}: {cnt}" for e, cnt in rows])
        await c.message.answer(box("🎯 تحلیل افکت‌ها", txt), parse_mode="HTML")
    await c.answer()

@dp.callback_query(F.data == "admin_bans")
async def cb_abans(c: types.CallbackQuery):
    if not is_admin(c.from_user.id):
        return
    rows = get_bans()
    if not rows:
        await c.message.answer("لیست بن خالیه.")
    else:
        txt = "\n".join([f"⛔ <code>{u}</code> — {r or '—'}" for u, r in rows])
        await c.message.answer(box("⛔ لیست بن", txt + "\n\nبرای آنبن: /unban آیدی"), parse_mode="HTML")
    await c.answer()

@dp.callback_query(F.data == "admin_broadcast")
async def cb_abroad(c: types.CallbackQuery):
    if not is_admin(c.from_user.id):
        return
    broadcast_wait.add(c.from_user.id)
    await c.message.answer("📣 پیام همگانی را بفرست (متن یا فایل):", reply_markup=get_cancel_keyboard())
    await c.answer()

@dp.callback_query(F.data == "cancel_broadcast")
async def cb_cancelb(c: types.CallbackQuery):
    broadcast_wait.discard(c.from_user.id)
    broadcast_cancel.add(c.from_user.id)
    t = broadcast_tasks.get(c.from_user.id)
    if t and not t.done():
        t.cancel()
    await c.message.answer("❌ برادکست لغو شد.")
    await c.answer()

@dp.callback_query(F.data.startswith("admin_users_"))
async def cb_ausers(c: types.CallbackQuery):
    if not is_admin(c.from_user.id):
        await c.answer()
        return
    try:
        offset = int(c.data.split("_")[-1])
    except:
        offset = 0
    await send_recent_users(c.message.chat.id, offset)
    await c.answer()

@dp.callback_query(F.data == "admin_active")
async def cb_aactive(c: types.CallbackQuery):
    if not is_admin(c.from_user.id):
        return
    rows = get_active_today(50)
    if not rows:
        await c.message.answer("امروز فعالیتی نبوده.")
    else:
        lines = [f"• <b>{n or '—'}</b> | @{u or '—'} | <code>{uid}</code>" for uid, u, n, l in rows]
        await c.message.answer(box("🔥 فعال‌های امروز", f"تعداد: {len(rows)}\n\n" + "\n".join(lines)), parse_mode="HTML")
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

async def setup_commands():
    await bot.set_my_commands([
        BotCommand(command="start", description="🎧 شروع"),
        BotCommand(command="profile", description="👤 پروفایل من"),
        BotCommand(command="mysongs", description="🎶 آهنگ‌های من"),
        BotCommand(command="favs", description="❤️ علاقه‌مندی‌ها"),
        BotCommand(command="effects", description="🎛 افکت‌ها"),
        BotCommand(command="quality", description="📀 کیفیت پیش‌فرض"),
        BotCommand(command="cancel", description="❌ لغو پردازش"),
        BotCommand(command="help", description="📖 راهنما"),
    ])

async def main():
    cleanup_old_tmp(1)
    try:
        await start_web()
    except:
        pass
    try:
        await setup_commands()
    except:
        pass
    print("Bot started...")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
