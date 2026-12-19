#!/usr/bin/env python3
"""Telegram yearly date-reminder bot. Hinglish, tap-buttons only (typing only for names/notes)."""
import calendar
import csv
import html
import io
import logging
import os
import re
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx
from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup as KB, Update
from telegram.error import BadRequest
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, filters)

def B(text, cb=None, url=None):
    """Button helper: B("text", "callback") or B("text", url="https://...")"""
    return InlineKeyboardButton(text, callback_data=cb, url=url)


load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx INFO logs would print the bot token
log = logging.getLogger("datebot")

TOKEN = os.getenv("BOT_TOKEN", "")
ALLOWED = {int(x) for x in os.getenv("ALLOWED_IDS", "").replace(" ", "").split(",") if x}

# ---------------------------------------------------------------- database
# DATABASE_URL set  -> Supabase/Postgres (permanent, use this when hosting)
# DATABASE_URL empty -> local SQLite file (fine on your own PC)
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
PG = bool(DATABASE_URL)
if PG:
    import psycopg2
    import psycopg2.extras

    def _connect():
        c = psycopg2.connect(DATABASE_URL, cursor_factory=psycopg2.extras.RealDictCursor,
                             connect_timeout=15, keepalives=1, keepalives_idle=30)
        c.autocommit = True
        return c
    ID_COL, BIG, REAL = "BIGSERIAL PRIMARY KEY", "BIGINT", "DOUBLE PRECISION"
else:
    def _connect():
        c = sqlite3.connect(os.getenv("DB_PATH", "reminders.db"), check_same_thread=False)
        c.row_factory = sqlite3.Row
        return c
    ID_COL, BIG, REAL = "INTEGER PRIMARY KEY AUTOINCREMENT", "INTEGER", "REAL"

DB = _connect()


def _exec(sql, a):
    global DB
    if not PG:
        return DB.execute(sql, a)
    sql = sql.replace("?", "%s")
    for attempt in (0, 1):
        try:
            cur = DB.cursor()
            cur.execute(sql, a)
            return cur
        except (psycopg2.OperationalError, psycopg2.InterfaceError):
            if attempt:
                raise
            log.warning("DB connection lost, reconnecting")
            DB = _connect()


def q(sql, *a):
    cur = _exec(sql, a)
    if not PG:
        DB.commit()
    return cur


def one(sql, *a):
    return _exec(sql, a).fetchone()


def rows(sql, *a):
    return _exec(sql, a).fetchall()


def ins(sql, *a):
    """INSERT ... RETURNING id -> new id"""
    cur = _exec(sql, a)
    r = cur.fetchone()
    if not PG:
        DB.commit()
    return r["id"]


for _stmt in [
    f"CREATE TABLE IF NOT EXISTS users(chat_id {BIG} PRIMARY KEY, tz TEXT DEFAULT 'Asia/Kolkata', "
    "wish_lang TEXT DEFAULT 'hing', digest_on INTEGER DEFAULT 1, digest_hour INTEGER DEFAULT 8, "
    "def_hour INTEGER DEFAULT 9, quiet_on INTEGER DEFAULT 0, last_digest TEXT, last_backup TEXT)",
    f"CREATE TABLE IF NOT EXISTS events(id {ID_COL}, chat_id {BIG}, name TEXT, type TEXT, "
    "month INTEGER, day INTEGER, year INTEGER, yearly INTEGER DEFAULT 1, hour INTEGER DEFAULT 9, "
    "offsets TEXT DEFAULT '0,1', tag TEXT DEFAULT 'Other', notes TEXT DEFAULT '', "
    f"pinned INTEGER DEFAULT 0, deleted INTEGER DEFAULT 0, deleted_at {REAL})",
    f"CREATE TABLE IF NOT EXISTS pings(event_id {BIG}, occ TEXT, ofs INTEGER, cnt INTEGER DEFAULT 0, "
    f"last_ts {REAL} DEFAULT 0, done INTEGER DEFAULT 0, PRIMARY KEY(event_id, occ, ofs))",
    f"CREATE TABLE IF NOT EXISTS snoozes(id {ID_COL}, chat_id {BIG}, event_id {BIG}, due {REAL}, occ TEXT)",
]:
    q(_stmt)
if PG:  # Supabase: lock the public web API out of these tables (the bot connects directly, unaffected)
    for _t in ("users", "events", "pings", "snoozes"):
        q(f"ALTER TABLE {_t} ENABLE ROW LEVEL SECURITY")


# ---------------------------------------------------------------- constants
TYPES = {"bday": ("🎂", "Birthday"), "anniv": ("💍", "Anniversary"), "special": ("⭐", "Special Day"),
         "fest": ("🪔", "Festival"), "bill": ("💳", "Payment/Bill"), "custom": ("📌", "Custom")}
TYPE_ALIASES = {"birthday": "bday", "bday": "bday", "anniversary": "anniv", "anniv": "anniv",
                "special": "special", "festival": "fest", "fest": "fest", "bill": "bill",
                "payment": "bill", "custom": "custom"}
TAGS = ["Family", "Friends", "Clients", "Staff", "Other"]
RELS = ["Friend", "Family", "Partner", "Boss", "Client", "Colleague"]
MON = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
MDAYS = [31, 29, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]
OFFS = [0, 1, 3, 7]
OFF_LABEL = {0: "Same day", 1: "1 din pehle", 3: "3 din pehle", 7: "1 hafta pehle"}
TZS = ["Asia/Kolkata", "Asia/Dubai", "Europe/London", "America/New_York"]
LANGS = {"hing": "Hinglish", "en": "English", "hi": "Hindi"}

TEMPLATES = {
    "hing": {
        "bday": ["Happy Birthday {name}! 🎂 Rab kare tumhara har din khushiyon se bhara ho. Party pakki! 🥳",
                 "Janamdin mubarak ho {name}! 🎉 Bahut saara pyaar, sehat aur success tumhe mile. 🌟",
                 "Many many happy returns of the day {name}! 🎈 Ye saal tumhare liye sabse best ho!"],
        "anniv": ["Anniversary mubarak {name}! 💍 Aap dono ka saath hamesha aise hi bana rahe. ❤️",
                  "Happy Anniversary {name}! 🥂 Pyaar aur khushiyan hamesha aapke saath rahein."],
        "gen": ["{name}, aapko dher saari shubhkamnayein! 🌟",
                "Best wishes {name}! 🎉 Ye din aapke liye khaas ho."],
    },
    "en": {
        "bday": ["Happy Birthday {name}! 🎂 Wishing you a year full of joy, health and success.",
                 "Many happy returns of the day, {name}! 🎉 Have a fantastic one!",
                 "Wishing you the happiest birthday, {name}! 🎈 Enjoy every moment."],
        "anniv": ["Happy Anniversary {name}! 💍 Wishing you both endless love and happiness.",
                  "Congratulations on another year together, {name}! 🥂"],
        "gen": ["Best wishes to you, {name}! 🌟", "Warm wishes {name}! 🎉 Hope today is special."],
    },
    "hi": {
        "bday": ["जन्मदिन की हार्दिक शुभकामनाएँ {name}! 🎂 आपका हर दिन खुशियों से भरा हो।",
                 "{name}, जन्मदिन मुबारक हो! 🎉 ईश्वर आपको स्वस्थ और सफल रखे।",
                 "जन्मदिन की ढेरों बधाइयाँ {name}! 🎈"],
        "anniv": ["विवाह वर्षगाँठ की हार्दिक शुभकामनाएँ {name}! 💍",
                  "{name}, वर्षगाँठ मुबारक हो! 🥂 आपका साथ सदा बना रहे।"],
        "gen": ["{name}, आपको हार्दिक शुभकामनाएँ! 🌟", "{name}, आपका दिन मंगलमय हो! 🎉"],
    },
}

# ---------------------------------------------------------------- helpers
esc = lambda s: html.escape(str(s))


def fmt_hour(h):
    return f"{h % 12 or 12}:00 {'AM' if h < 12 else 'PM'}"


def user(cid):
    u = one("SELECT * FROM users WHERE chat_id=?", cid)
    if not u:
        q("INSERT INTO users(chat_id) VALUES(?)", cid)
        u = one("SELECT * FROM users WHERE chat_id=?", cid)
    return u


def utoday(u):
    return datetime.now(ZoneInfo(u["tz"])).date()


def occurrence(ev, y):
    if not ev["yearly"] and y != ev["year"]:
        return None
    m, d = ev["month"], ev["day"]
    if m == 2 and d == 29 and not calendar.isleap(y):
        d = 28
    return date(y, m, d)


def next_occ(ev, today):
    if ev["yearly"]:
        o = occurrence(ev, today.year)
        return o if o >= today else occurrence(ev, today.year + 1)
    o = occurrence(ev, ev["year"]) if ev["year"] else None
    return o if o and o >= today else None


def user_events(cid):
    return rows("SELECT * FROM events WHERE chat_id=? AND deleted=0", cid)


def get_ev(cid, eid):
    return one("SELECT * FROM events WHERE id=? AND chat_id=? AND deleted=0", eid, cid)


def add_event(cid, name, typ, m, d, year, yearly, hour, tag="Other", notes=""):
    offs = "0,1,3" if typ == "bill" else "0,1"
    return ins("INSERT INTO events(chat_id,name,type,month,day,year,yearly,hour,offsets,tag,notes) "
               "VALUES(?,?,?,?,?,?,?,?,?,?,?) RETURNING id", cid, name, typ, m, d, year, yearly, hour, offs, tag, notes)


def offsets_of(ev):
    return [int(x) for x in ev["offsets"].split(",") if x != ""]


def grid(btns, cols):
    return [btns[i:i + cols] for i in range(0, len(btns), cols)]


def hours_kb(prefix, back):
    btns = [B(fmt_hour(h).replace(":00", ""), f"{prefix}:{h}") for h in range(5, 24)]
    return KB(grid(btns, 4) + [[B("⬅️ Back", back)]])


async def show(update, text, kb=None):
    cq = update.callback_query
    if cq:
        try:
            await cq.edit_message_text(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
        except BadRequest as e:
            if "not modified" not in str(e).lower():
                raise
    else:
        await update.effective_message.reply_text(text, parse_mode="HTML", reply_markup=kb,
                                                  disable_web_page_preview=True)


async def gate(update):
    uid = update.effective_user.id
    if ALLOWED and uid not in ALLOWED:
        msg = f"⛔ Access nahi hai. Tumhari Telegram ID: {uid}"
        if update.callback_query:
            await update.callback_query.answer(msg, show_alert=True)
        else:
            await update.effective_message.reply_text(msg)
        return False
    return True


# ---------------------------------------------------------------- screens
HOME_KB = KB([
    [B("🔔 Aaj", "m:today"), B("📅 Aane wale", "m:up")],
    [B("🗓 Month view", "m:months"), B("🔍 Search", "m:search")],
    [B("➕ Naya event", "m:add"), B("⭐ Pinned", "m:pins")],
    [B("📥 Import", "m:import"), B("📤 Export/Backup", "m:export")],
    [B("🎁 Wish", "m:wish"), B("⚙️ Settings", "m:set")],
])


async def home(update, u):
    today = utoday(u)
    n = sum(1 for e in user_events(u["chat_id"]) if occurrence(e, today.year) == today)
    t = "🎉 <b>Date Reminder Bot</b>\nKya karna hai? Neeche se tap karo 👇"
    if n:
        t += f"\n\n🔔 Aaj <b>{n}</b> event hai!"
    await show(update, t, HOME_KB)


def list_screen(title, evs, u, empty="Kuch nahi mila 🙂"):
    today = utoday(u)
    if not evs:
        return f"{title}\n\n{empty}", KB([[B("🏠 Menu", "m:home")]])
    lines, btns = [title, ""], []
    for ev in evs[:40]:
        n = next_occ(ev, today)
        dl = (n - today).days if n else None
        when = "Aaj 🎉" if dl == 0 else (f"{dl} din" if dl is not None else "—")
        e = TYPES[ev["type"]][0]
        lines.append(f"{'📌 ' if ev['pinned'] else ''}{e} <b>{esc(ev['name'])}</b> — {ev['day']} {MON[ev['month'] - 1]} · {when}")
        btns.append([B(f"{e} {ev['name'][:28]}", f"ev:{ev['id']}")])
    return "\n".join(lines), KB(btns + [[B("🏠 Menu", "m:home")]])


def sort_events(evs, today):
    def key(e):
        n = next_occ(e, today)
        return ((n - today).days if n else 9999, -e["pinned"], e["name"].lower())
    return sorted(evs, key=key)


def card(ev, u):
    today = utoday(u)
    e, tn = TYPES[ev["type"]]
    n = next_occ(ev, today)
    L = [f"{e} <b>{esc(ev['name'])}</b>  ({tn})"]
    L.append(f"📆 {ev['day']} {MON[ev['month'] - 1]}" + (f" {ev['year']}" if ev["year"] and not ev["yearly"] else "")
             + (" · har saal 🔁" if ev["yearly"] else " · sirf ek baar"))
    if n:
        dl = (n - today).days
        L.append("⏳ Aaj hai! 🎉" if dl == 0 else f"⏳ {dl} din baad")
        if ev["yearly"] and ev["year"]:
            age = n.year - ev["year"]
            L.append(f"🎈 {age} saal" if ev["type"] != "anniv" else f"💞 {age}th anniversary")
    else:
        L.append("⌛ Ye date nikal chuki hai")
    L.append("🔔 " + ", ".join(OFF_LABEL[o] for o in offsets_of(ev)) + f" · ⏰ {fmt_hour(ev['hour'])}")
    L.append(f"🏷 {ev['tag']}" + ("  📌 Pinned" if ev["pinned"] else ""))
    if ev["notes"]:
        L.append(f"📝 {esc(ev['notes'])}")
    nn = n or today
    cal = (f"https://calendar.google.com/calendar/render?action=TEMPLATE&text={quote(e + ' ' + ev['name'])}"
           f"&dates={nn:%Y%m%d}/{nn + timedelta(days=1):%Y%m%d}" + ("&recur=RRULE:FREQ=YEARLY" if ev["yearly"] else ""))
    i = ev["id"]
    kb = KB([
        [B("✏️ Naam", f"rn:{i}"), B("📝 Notes", f"nt:{i}"), B("🏷 Tag", f"tgm:{i}")],
        [B("⏰ Time", f"ehm:{i}"), B("🔔 Alerts", f"alm:{i}"), B("📌 Pin" if not ev["pinned"] else "📍 Unpin", f"pn:{i}")],
        [B("🎁 Wish", f"wm:{i}"), B("📆 Google Calendar", url=cal)],
        [B("🗑 Delete", f"dl:{i}"), B("🏠 Menu", "m:home")],
    ])
    return "\n".join(L), kb


def settings_screen(u):
    t = ("⚙️ <b>Settings</b>\n\n"
         f"🌅 Morning digest: <b>{'ON' if u['digest_on'] else 'OFF'}</b> ({fmt_hour(u['digest_hour'])})\n"
         f"⏰ Naye events ka default time: <b>{fmt_hour(u['def_hour'])}</b>\n"
         f"🌙 Quiet hours (11 PM–7 AM): <b>{'ON' if u['quiet_on'] else 'OFF'}</b>\n"
         f"🌐 Timezone: <b>{u['tz']}</b>\n"
         f"✍️ Wish language: <b>{LANGS[u['wish_lang']]}</b>")
    kb = KB([
        [B("🌅 Digest ON/OFF", "st:dg"), B("🕗 Digest time", "st:dgm")],
        [B("⏰ Default time", "st:dfm"), B("🌙 Quiet hours", "st:qt")],
        [B("🌐 Timezone", "st:tzm"), B("✍️ Wish language", "st:wlm")],
        [B("🏠 Menu", "m:home")],
    ])
    return t, kb


# ---------------------------------------------------------------- import / export
def csv_bytes(evs):
    s = io.StringIO()
    w = csv.writer(s)
    w.writerow(["name", "date", "type", "tag", "notes", "repeat"])
    for e in evs:
        ds = f"{e['day']:02d}-{e['month']:02d}" + (f"-{e['year']}" if e["year"] else "")
        w.writerow([e["name"], ds, e["type"], e["tag"], e["notes"], "yearly" if e["yearly"] else "once"])
    return s.getvalue().encode("utf-8-sig")


def ics_text(evs, u):
    today = utoday(u)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    t = lambda s: str(s).replace("\\", "\\\\").replace(",", "\\,").replace(";", "\\;").replace("\n", "\\n")
    L = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//DateReminderBot//EN"]
    for e in evs:
        n = next_occ(e, today)
        if not n:
            continue
        L += ["BEGIN:VEVENT", f"UID:evt{e['id']}@datebot", f"DTSTAMP:{stamp}",
              f"DTSTART;VALUE=DATE:{n:%Y%m%d}", f"DTEND;VALUE=DATE:{n + timedelta(days=1):%Y%m%d}",
              f"SUMMARY:{t(TYPES[e['type']][0] + ' ' + e['name'])}"]
        if e["yearly"]:
            L.append("RRULE:FREQ=YEARLY")
        if e["notes"]:
            L.append(f"DESCRIPTION:{t(e['notes'])}")
        L.append("END:VEVENT")
    L.append("END:VCALENDAR")
    return "\r\n".join(L).encode()


def import_text(cid, text, hour):
    delim = "\t" if "\t" in text else ","
    added = skipped = 0
    for r in csv.reader(io.StringIO(text), delimiter=delim):
        r = [c.strip() for c in r]
        if len(r) < 2 or not r[0] or r[0].lower() == "name":
            continue
        m = re.match(r"^(\d{1,2})[-/.](\d{1,2})(?:[-/.](\d{2,4}))?$", r[1])
        if not m:
            skipped += 1
            continue
        d, mo = int(m.group(1)), int(m.group(2))
        yr = int(m.group(3)) if m.group(3) else None
        if yr is not None and yr < 100:
            yr += 2000 if yr < 30 else 1900
        try:
            date(2000, mo, d)
        except ValueError:
            skipped += 1
            continue
        typ = TYPE_ALIASES.get(r[2].lower(), "bday") if len(r) > 2 and r[2] else "bday"
        tag = next((t for t in TAGS if len(r) > 3 and t.lower() == r[3].lower()), "Other")
        notes = r[4] if len(r) > 4 else ""
        once = len(r) > 5 and r[5].lower() == "once" and yr is not None
        if one("SELECT 1 FROM events WHERE chat_id=? AND deleted=0 AND lower(name)=? AND month=? AND day=?",
               cid, r[0].lower(), mo, d):
            skipped += 1
            continue
        add_event(cid, r[0][:60], typ, mo, d, yr, 0 if once else 1, hour, tag, notes)
        added += 1
    return added, skipped


# ---------------------------------------------------------------- AI wishes
async def ai_wish(ev, rel, u, age):
    key = os.getenv("GEMINI_API_KEY")
    if not key:
        return None
    model = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
    occasion = TYPES[ev["type"]][1].lower()
    prompt = (f"Write ONE warm, short (max 3 lines) {occasion} wish message for {ev['name']}, who is my {rel}. "
              + (f"They are turning {age}. " if age and ev["type"] == "bday" else "")
              + f"Language: {LANGS[u['wish_lang']]}. Add 1-2 emojis. Output only the message, no quotes, no explanation.")
    try:
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                             headers={"x-goog-api-key": key},
                             json={"contents": [{"parts": [{"text": prompt}]}]})
            r.raise_for_status()
            return r.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
    except Exception:
        log.exception("gemini failed")
        return None


# ---------------------------------------------------------------- reminders
def reminder_msg(ev, off, occ):
    e = TYPES[ev["type"]][0]
    when = "Aaj" if off <= 0 else ("Kal" if off == 1 else f"{off} din baad")
    t = f"{e} <b>{when}: {esc(ev['name'])}</b> ({occ.day} {MON[occ.month - 1]})"
    if ev["yearly"] and ev["year"]:
        age = occ.year - ev["year"]
        t += (f"\n🎈 {age} saal ke ho rahe hain" if ev["type"] == "bday"
              else f"\n💞 {age}th anniversary" if ev["type"] == "anniv" else f"\n🔢 {age} saal")
    if ev["notes"]:
        t += f"\n📝 {esc(ev['notes'])}"
    i = ev["id"]
    kb = KB([[B("✅ Done / Wish kar diya", f"dn:{i}:{occ:%Y%m%d}")],
             [B("😴 1 ghanta", f"sz:{i}:h:{occ:%Y%m%d}"), B("😴 Kal", f"sz:{i}:t:{occ:%Y%m%d}")],
             [B("🎁 Wish bhejo", f"wm:{i}"), B("📋 Open", f"ev:{i}")]])
    return t, kb


async def process_user(bot, u, now_utc):
    cid = u["chat_id"]
    now = now_utc.astimezone(ZoneInfo(u["tz"]))
    today, ts = now.date(), now_utc.timestamp()
    if u["quiet_on"] and (now.hour >= 23 or now.hour < 7):
        return
    evs = user_events(cid)
    byid = {e["id"]: e for e in evs}

    for s in rows("SELECT * FROM snoozes WHERE chat_id=? AND due<=?", cid, ts):
        q("DELETE FROM snoozes WHERE id=?", s["id"])
        ev = byid.get(s["event_id"])
        if ev:
            occ = datetime.strptime(s["occ"], "%Y%m%d").date()
            t, kb = reminder_msg(ev, max((occ - today).days, 0), occ)
            await bot.send_message(cid, "😴 Snooze reminder\n" + t, parse_mode="HTML", reply_markup=kb)

    if u["digest_on"] and now.hour >= u["digest_hour"] and u["last_digest"] != today.isoformat():
        q("UPDATE users SET last_digest=? WHERE chat_id=?", today.isoformat(), cid)
        todays = [e for e in evs if occurrence(e, today.year) == today]
        if todays:
            L = ["🌅 <b>Good morning! Aaj ke events:</b>", ""]
            for e in todays:
                L.append(f"{TYPES[e['type']][0]} <b>{esc(e['name'])}</b>"
                         + (f" — {today.year - e['year']} saal" if e["yearly"] and e["year"] else ""))
            await bot.send_message(cid, "\n".join(L), parse_mode="HTML", reply_markup=KB([[B("🔔 Open", "m:today")]]))

    if now.weekday() == 6 and now.hour >= 10 and u["last_backup"] != today.isoformat():
        q("UPDATE users SET last_backup=? WHERE chat_id=?", today.isoformat(), cid)
        if evs:
            await bot.send_document(cid, document=io.BytesIO(csv_bytes(evs)), filename="backup.csv",
                                    caption="🗂 Weekly backup. Zaroorat pade to Import se wapas daal sakte ho.")

    cur = now.hour * 60 + now.minute
    for ev in evs:
        for off in offsets_of(ev):
            target = today + timedelta(days=off)
            occ = occurrence(ev, target.year)
            if occ != target or cur < ev["hour"] * 60:
                continue
            key = (ev["id"], occ.strftime("%Y%m%d"), off)
            q("INSERT INTO pings(event_id,occ,ofs) VALUES(?,?,?) ON CONFLICT DO NOTHING", *key)
            p = one("SELECT * FROM pings WHERE event_id=? AND occ=? AND ofs=?", *key)
            if p["done"]:
                continue
            if p["cnt"] == 0 or (off == 0 and p["cnt"] < 3 and ts - p["last_ts"] >= 3 * 3600):
                t, kb = reminder_msg(ev, off, occ)
                if p["cnt"]:
                    t = "🔁 Yaad dila raha hoon\n" + t
                await bot.send_message(cid, t, parse_mode="HTML", reply_markup=kb)
                q("UPDATE pings SET cnt=cnt+1,last_ts=? WHERE event_id=? AND occ=? AND ofs=?", ts, *key)


async def tick(ctx: ContextTypes.DEFAULT_TYPE):
    now_utc = datetime.now(timezone.utc)
    q("DELETE FROM events WHERE deleted=1 AND deleted_at<?", time.time() - 3600)
    for u in rows("SELECT * FROM users"):
        try:
            await process_user(ctx.bot, u, now_utc)
        except Exception:
            log.exception("tick failed for %s", u["chat_id"])


# ---------------------------------------------------------------- handlers
async def cmd_id(update: Update, ctx):
    await update.message.reply_text(f"Tumhari Telegram ID: {update.effective_user.id}")


async def cmd_start(update: Update, ctx):
    if not await gate(update):
        return
    ctx.user_data.clear()
    await home(update, user(update.effective_chat.id))


async def on_text(update: Update, ctx):
    if not await gate(update):
        return
    cid = update.effective_chat.id
    u = user(cid)
    aw = ctx.user_data.pop("await", None)
    text = (update.message.text or "").strip()
    if not aw:
        await home(update, u)
        return
    kind, arg = aw
    if kind == "addname":
        a = ctx.user_data.pop("add", None)
        if not a or not text:
            await home(update, u)
            return
        eid = add_event(cid, text[:60], a["type"], a["month"], a["day"], a.get("year"),
                        a.get("yearly", 1), u["def_hour"], a.get("tag", "Other"))
        t, kb = card(get_ev(cid, eid), u)
        await update.message.reply_text("✅ Save ho gaya!\n\n" + t, parse_mode="HTML", reply_markup=kb,
                                        disable_web_page_preview=True)
    elif kind in ("rn", "nt"):
        col = "name" if kind == "rn" else "notes"
        q(f"UPDATE events SET {col}=? WHERE id=? AND chat_id=?", text[:200 if kind == "nt" else 60], arg, cid)
        ev = get_ev(cid, arg)
        if ev:
            t, kb = card(ev, u)
            await update.message.reply_text("✅ Update ho gaya\n\n" + t, parse_mode="HTML", reply_markup=kb,
                                            disable_web_page_preview=True)
    elif kind == "search":
        found = [e for e in user_events(cid) if text.lower() in e["name"].lower()]
        t, kb = list_screen(f"🔍 <b>“{esc(text)}”</b>", sort_events(found, utoday(u)), u, "Koi match nahi mila")
        await update.message.reply_text(t, parse_mode="HTML", reply_markup=kb)
    elif kind == "imp":
        a, s = import_text(cid, text, u["def_hour"])
        await update.message.reply_text(f"📥 {a} add hue, {s} skip (duplicate ya galat date).", reply_markup=HOME_KB)


async def on_doc(update: Update, ctx):
    if not await gate(update):
        return
    cid = update.effective_chat.id
    u = user(cid)
    if not ctx.user_data.get("await") or ctx.user_data["await"][0] != "imp":
        await update.message.reply_text("File import ke liye pehle menu me 📥 Import dabao.", reply_markup=HOME_KB)
        return
    ctx.user_data.pop("await")
    f = await update.message.document.get_file()
    text = bytes(await f.download_as_bytearray()).decode("utf-8-sig", errors="replace")
    a, s = import_text(cid, text, u["def_hour"])
    await update.message.reply_text(f"📥 {a} add hue, {s} skip (duplicate ya galat date).", reply_markup=HOME_KB)


async def on_cb(update: Update, ctx):
    if not await gate(update):
        return
    cq = update.callback_query
    await cq.answer()
    cid = update.effective_chat.id
    u = user(cid)
    today = utoday(u)
    p = cq.data.split(":")
    k = p[0]
    ctx.user_data.pop("await", None)
    back_home = KB([[B("🏠 Menu", "m:home")]])

    # ---- main menu
    if k == "m":
        s = p[1]
        if s == "home":
            ctx.user_data.pop("add", None)
            await home(update, u)
        elif s == "today":
            evs = [e for e in user_events(cid) if occurrence(e, today.year) == today]
            t, kb = list_screen("🔔 <b>Aaj ke events</b>", evs, u, "Aaj koi event nahi 🙂")
            await show(update, t, kb)
        elif s == "up":
            await show(update, "📅 Kitne din aage dekhna hai?", KB([
                [B("7 din", "up:7"), B("30 din", "up:30"), B("90 din", "up:90")], [B("🏠 Menu", "m:home")]]))
        elif s == "months":
            btns = [B(m, f"mv:{i + 1}") for i, m in enumerate(MON)]
            await show(update, "🗓 Kaun sa month?", KB(grid(btns, 4) + [[B("🏠 Menu", "m:home")]]))
        elif s == "search":
            ctx.user_data["await"] = ("search", None)
            await show(update, "🔍 Naam ka koi hissa likho:", back_home)
        elif s == "pins":
            evs = [e for e in user_events(cid) if e["pinned"]]
            t, kb = list_screen("⭐ <b>Pinned</b>", sort_events(evs, today), u, "Abhi kuch pin nahi hai")
            await show(update, t, kb)
        elif s == "add":
            ctx.user_data["add"] = {}
            btns = [B(f"{e} {n}", f"at:{key}") for key, (e, n) in TYPES.items()]
            await show(update, "➕ <b>Naya event</b>\nKis type ka hai?", KB(grid(btns, 2) + [[B("🏠 Menu", "m:home")]]))
        elif s == "import":
            ctx.user_data["await"] = ("imp", None)
            await show(update, "📥 <b>Import</b>\nCSV file bhejo, ya aise lines paste karo:\n"
                       "<code>Rahul, 12-03-1998, bday, Friends\nMom, 05-11</code>\n"
                       "(name, date DD-MM ya DD-MM-YYYY, type, tag)", back_home)
        elif s == "export":
            await show(update, "📤 Kya chahiye?", KB([[B("📄 CSV backup", "ex:csv"), B("📆 Calendar file (.ics)", "ex:ics")],
                                                    [B("🏠 Menu", "m:home")]]))
        elif s == "wish":
            evs = sort_events(user_events(cid), today)[:30]
            if not evs:
                await show(update, "Pehle koi event add karo 🙂", back_home)
            else:
                btns = [[B(f"{TYPES[e['type']][0]} {e['name'][:28]}", f"wm:{e['id']}")] for e in evs]
                await show(update, "🎁 Kiske liye wish chahiye?", KB(btns + [[B("🏠 Menu", "m:home")]]))
        elif s == "set":
            t, kb = settings_screen(u)
            await show(update, t, kb)

    elif k == "up":
        n = int(p[1])
        evs = [e for e in user_events(cid) if next_occ(e, today) and (next_occ(e, today) - today).days <= n]
        t, kb = list_screen(f"📅 <b>Agle {n} din</b>", sort_events(evs, today), u, f"Agle {n} din me kuch nahi")
        await show(update, t, kb)

    elif k == "mv":
        mo = int(p[1])
        evs = sorted([e for e in user_events(cid) if e["month"] == mo], key=lambda e: (e["day"], e["name"].lower()))
        t, kb = list_screen(f"🗓 <b>{MON[mo - 1]}</b>", evs, u, "Is month me kuch nahi")
        await show(update, t, kb)

    elif k == "ev":
        ev = get_ev(cid, int(p[1]))
        if not ev:
            await show(update, "Ye event nahi mila.", back_home)
        else:
            t, kb = card(ev, u)
            await show(update, t, kb)

    # ---- add flow
    elif k == "at":
        ctx.user_data["add"] = {"type": p[1]}
        btns = [B(m, f"am:{i + 1}") for i, m in enumerate(MON)]
        await show(update, "📆 Kaun sa month?", KB(grid(btns, 4) + [[B("❌ Cancel", "m:home")]]))
    elif k == "am":
        a = ctx.user_data.setdefault("add", {})
        a["month"] = int(p[1])
        btns = [B(str(d), f"ad:{d}") for d in range(1, MDAYS[a["month"] - 1] + 1)]
        await show(update, f"📆 {MON[a['month'] - 1]} — kaun si date?", KB(grid(btns, 7) + [[B("❌ Cancel", "m:home")]]))
    elif k == "ad":
        a = ctx.user_data.setdefault("add", {})
        a["day"] = int(p[1])
        if a.get("type") in ("bday", "anniv"):
            decs = [B(f"{y}s", f"ayd:{y}") for y in range(1940, 2030, 10)]
            await show(update, "📅 Saal pata hai? (age/years dikhane ke liye)",
                       KB([[B("🤷 Nahi pata / skip", "ay:skip")]] + grid(decs, 3) + [[B("❌ Cancel", "m:home")]]))
        else:
            await show(update, "🔁 Repeat?", KB([[B("🔁 Har saal", "ar:1"), B("1️⃣ Sirf ek baar", "ar:0")],
                                                [B("❌ Cancel", "m:home")]]))
    elif k == "ayd":
        y0 = int(p[1])
        btns = [B(str(y), f"ay:{y}") for y in range(y0, min(y0 + 10, today.year + 1))]
        await show(update, "📅 Kaun sa saal?", KB(grid(btns, 5) + [[B("❌ Cancel", "m:home")]]))
    elif k in ("ay", "ar", "ao"):
        a = ctx.user_data.setdefault("add", {})
        if k == "ay":
            a["year"] = None if p[1] == "skip" else int(p[1])
            a["yearly"] = 1
        elif k == "ar" and p[1] == "0":
            await show(update, "1️⃣ Kaun sa saal?", KB([[B(str(today.year), f"ao:{today.year}"),
                                                       B(str(today.year + 1), f"ao:{today.year + 1}")],
                                                      [B("❌ Cancel", "m:home")]]))
            return
        elif k == "ar":
            a["year"], a["yearly"] = None, 1
        else:
            a["year"], a["yearly"] = int(p[1]), 0
        btns = [B(t, f"ag:{i}") for i, t in enumerate(TAGS)]
        await show(update, "🏷 Kis category me?", KB(grid(btns, 3) + [[B("❌ Cancel", "m:home")]]))
    elif k == "ag":
        ctx.user_data.setdefault("add", {})["tag"] = TAGS[int(p[1])]
        ctx.user_data["await"] = ("addname", None)
        await show(update, "✍️ Ab <b>naam</b> likho (jaise: Rahul, Mom, Electricity bill):",
                   KB([[B("❌ Cancel", "m:home")]]))

    # ---- event editing
    elif k in ("rn", "nt"):
        ctx.user_data["await"] = (k, int(p[1]))
        await show(update, "✍️ Naya naam likho:" if k == "rn" else "📝 Notes likho (jaise: likes watches):",
                   KB([[B("⬅️ Back", f"ev:{p[1]}")]]))
    elif k == "tgm":
        btns = [B(t, f"tg:{p[1]}:{i}") for i, t in enumerate(TAGS)]
        await show(update, "🏷 Category chuno:", KB(grid(btns, 3) + [[B("⬅️ Back", f"ev:{p[1]}")]]))
    elif k == "tg":
        q("UPDATE events SET tag=? WHERE id=? AND chat_id=?", TAGS[int(p[2])], int(p[1]), cid)
        await show_card(update, cid, int(p[1]), u)
    elif k == "ehm":
        await show(update, "⏰ Reminder kis time bhejun?", hours_kb(f"eh:{p[1]}", f"ev:{p[1]}"))
    elif k == "eh":
        q("UPDATE events SET hour=? WHERE id=? AND chat_id=?", int(p[2]), int(p[1]), cid)
        await show_card(update, cid, int(p[1]), u)
    elif k in ("alm", "al"):
        ev = get_ev(cid, int(p[1]))
        if not ev:
            return
        offs = offsets_of(ev)
        if k == "al":
            o = int(p[2])
            new = [x for x in offs if x != o] if o in offs else sorted(offs + [o])
            if new:
                q("UPDATE events SET offsets=? WHERE id=?", ",".join(map(str, new)), ev["id"])
                offs = new
        btns = [[B(("✅ " if o in offs else "☐ ") + OFF_LABEL[o], f"al:{ev['id']}:{o}")] for o in OFFS]
        await show(update, "🔔 Kab kab reminder chahiye? (tap to on/off)", KB(btns + [[B("⬅️ Done", f"ev:{ev['id']}")]]))
    elif k == "pn":
        q("UPDATE events SET pinned=1-pinned WHERE id=? AND chat_id=?", int(p[1]), cid)
        await show_card(update, cid, int(p[1]), u)
    elif k == "dl":
        q("UPDATE events SET deleted=1, deleted_at=? WHERE id=? AND chat_id=?", time.time(), int(p[1]), cid)
        await show(update, "🗑 Delete ho gaya.", KB([[B("↩️ Undo (10 min)", f"ud:{p[1]}")], [B("🏠 Menu", "m:home")]]))
    elif k == "ud":
        ev = one("SELECT * FROM events WHERE id=? AND chat_id=? AND deleted=1 AND deleted_at>?",
                 int(p[1]), cid, time.time() - 600)
        if ev:
            q("UPDATE events SET deleted=0, deleted_at=NULL WHERE id=?", ev["id"])
            await show_card(update, cid, ev["id"], u)
        else:
            await show(update, "Undo ka time nikal gaya.", back_home)

    # ---- wishes
    elif k == "wm":
        ev = get_ev(cid, int(p[1]))
        if not ev:
            return
        i = ev["id"]
        L = [B("🤖 AI wish: " + r, f"ai:{i}:{j}") for j, r in enumerate(RELS)]
        kind = ev["type"] if ev["type"] in ("bday", "anniv") else "gen"
        tp = [B(f"📝 Template {j + 1}", f"tp:{i}:{j}") for j in range(len(TEMPLATES[u["wish_lang"]][kind]))]
        await show(update, f"🎁 <b>{esc(ev['name'])}</b> ke liye wish ({LANGS[u['wish_lang']]})\nKya chahiye?",
                   KB(grid(tp, 3) + grid(L, 2) + [[B("⬅️ Back", f"ev:{i}")]]))
    elif k == "tp":
        ev = get_ev(cid, int(p[1]))
        if ev:
            kind = ev["type"] if ev["type"] in ("bday", "anniv") else "gen"
            msg = TEMPLATES[u["wish_lang"]][kind][int(p[2])].format(name=ev["name"])
            await show(update, f"Tap karke copy karo 👇\n\n<code>{esc(msg)}</code>",
                       KB([[B("⬅️ Back", f"wm:{ev['id']}")]]))
    elif k == "ai":
        ev = get_ev(cid, int(p[1]))
        if ev:
            await show(update, "🤖 Likh raha hoon...")
            n = next_occ(ev, today)
            age = (n.year - ev["year"]) if n and ev["year"] and ev["yearly"] else None
            msg = await ai_wish(ev, RELS[int(p[2])], u, age)
            body = f"Tap karke copy karo 👇\n\n<code>{esc(msg)}</code>" if msg else "😕 AI abhi kaam nahi kar raha. Template try karo."
            await show(update, body, KB([[B("🔄 Dobara", f"ai:{ev['id']}:{p[2]}")], [B("⬅️ Back", f"wm:{ev['id']}")]]))

    # ---- reminder buttons
    elif k == "dn":
        for o in OFFS:
            q("INSERT INTO pings(event_id,occ,ofs,cnt,last_ts,done) VALUES(?,?,?,1,0,1) "
              "ON CONFLICT(event_id,occ,ofs) DO UPDATE SET done=1", int(p[1]), p[2], o)
        try:
            await cq.edit_message_text(cq.message.text_html + "\n\n✅ <b>Done!</b>", parse_mode="HTML")
        except BadRequest:
            pass
    elif k == "sz":
        tz = ZoneInfo(u["tz"])
        if p[2] == "h":
            due = time.time() + 3600
        else:
            n = datetime.now(tz) + timedelta(days=1)
            due = n.replace(hour=u["def_hour"], minute=0, second=0, microsecond=0).timestamp()
        q("INSERT INTO snoozes(chat_id,event_id,due,occ) VALUES(?,?,?,?)", cid, int(p[1]), due, p[3])
        try:
            await cq.edit_message_text(cq.message.text_html + "\n\n😴 <b>Snoozed</b>", parse_mode="HTML")
        except BadRequest:
            pass

    # ---- export
    elif k == "ex":
        evs = user_events(cid)
        if not evs:
            await show(update, "Abhi koi event nahi hai.", back_home)
            return
        if p[1] == "csv":
            await cq.message.reply_document(io.BytesIO(csv_bytes(evs)), filename="events.csv")
        else:
            await cq.message.reply_document(io.BytesIO(ics_text(evs, u)), filename="events.ics",
                                            caption="Google Calendar me: Settings → Import & export → Import")

    # ---- settings
    elif k == "st":
        s = p[1]
        if s == "dg":
            q("UPDATE users SET digest_on=1-digest_on WHERE chat_id=?", cid)
        elif s == "dgm":
            await show(update, "🌅 Morning digest kis time?", hours_kb("st:dgh", "m:set"))
            return
        elif s == "dgh":
            q("UPDATE users SET digest_hour=?,digest_on=1 WHERE chat_id=?", int(p[2]), cid)
        elif s == "dfm":
            await show(update, "⏰ Naye events ka default time?", hours_kb("st:df", "m:set"))
            return
        elif s == "df":
            q("UPDATE users SET def_hour=? WHERE chat_id=?", int(p[2]), cid)
        elif s == "qt":
            q("UPDATE users SET quiet_on=1-quiet_on WHERE chat_id=?", cid)
        elif s == "tzm":
            btns = [[B(z, f"st:tz:{i}")] for i, z in enumerate(TZS)]
            await show(update, "🌐 Timezone chuno:", KB(btns + [[B("⬅️ Back", "m:set")]]))
            return
        elif s == "tz":
            q("UPDATE users SET tz=? WHERE chat_id=?", TZS[int(p[2])], cid)
        elif s == "wlm":
            btns = [[B(n, f"st:wl:{c}")] for c, n in LANGS.items()]
            await show(update, "✍️ Wish ki language:", KB(btns + [[B("⬅️ Back", "m:set")]]))
            return
        elif s == "wl":
            q("UPDATE users SET wish_lang=? WHERE chat_id=?", p[2], cid)
        t, kb = settings_screen(user(cid))
        await show(update, t, kb)


async def show_card(update, cid, eid, u):
    ev = get_ev(cid, eid)
    if ev:
        t, kb = card(ev, u)
        await show(update, t, kb)


# ---------------------------------------------------------------- startup
def keepalive():
    port = os.getenv("PORT")
    if not port:
        return

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        do_HEAD = do_GET

        def log_message(self, *a):
            pass

    threading.Thread(target=HTTPServer(("0.0.0.0", int(port)), H).serve_forever, daemon=True).start()


def main():
    if not TOKEN:
        raise SystemExit("BOT_TOKEN missing. Put it in the .env file.")
    keepalive()
    app = (Application.builder().token(TOKEN)
           .connect_timeout(30).read_timeout(30).write_timeout(30).pool_timeout(30)
           .get_updates_connect_timeout(30).get_updates_read_timeout(30)
           .get_updates_write_timeout(30).get_updates_pool_timeout(30)
           .build())
    app.add_handler(CommandHandler(["start", "menu"], cmd_start))
    app.add_handler(CommandHandler("id", cmd_id))
    app.add_handler(CallbackQueryHandler(on_cb))
    app.add_handler(MessageHandler(filters.Document.ALL, on_doc))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.job_queue.run_repeating(tick, interval=60, first=15)
    log.info("Bot started")
    app.run_polling(bootstrap_retries=-1)  # keep retrying if Telegram is slow at startup


if __name__ == "__main__":
    main()
