"""Bali hockey bot: poll before each game, booking decision by player count,
cost split after the game. Settings: see README.md.
"""
import html
import itertools
import logging
import math
import os
import random
import sqlite3
from datetime import datetime, timedelta, time
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton as Btn, InlineKeyboardMarkup as Kb, Update
from telegram.error import BadRequest, TelegramError
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes


def _hm(s):
    h, m = s.split(":")
    return time(int(h), int(m))


# ---------- settings ----------
TOKEN = os.environ.get("BOT_TOKEN", "")
TZ = ZoneInfo(os.environ.get("TZ_NAME", "Asia/Makassar"))
# weekday (0=Mon ... 6=Sun) : rink rental price. These are also the game days.
PRICES = {int(d): int(n) for d, n in
          (x.split(":") for x in os.environ.get("PRICES", "1:1850000,3:1850000,5:2100000").split(","))}
MIN_PLAYERS = int(os.environ.get("MIN_PLAYERS", "6"))
GAME_TIME = _hm(os.environ.get("GAME_TIME", "08:30"))
POLL_HOURS_BEFORE = float(os.environ.get("POLL_HOURS_BEFORE", "48"))
DEADLINE_TIME = _hm(os.environ.get("DEADLINE_TIME", "14:00"))  # on the day before the game
SETTLE_MIN_AFTER = float(os.environ.get("SETTLE_MIN_AFTER", "60"))
TEAMS_TIME = _hm(os.environ.get("TEAMS_TIME", "19:00"))  # teams are posted at this time the day before
ROUND_TO = int(os.environ.get("ROUND_TO", "1000"))  # round each share up to
VENUE = os.environ.get("VENUE", "the rink")
BOOKING_CONTACT = os.environ.get("BOOKING_CONTACT", "Michael on WhatsApp: https://wa.me/6281339976513")
DB_PATH = os.environ.get("DB_PATH", "hockey.db")

WD = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("hockey")
for noisy in ("httpx", "apscheduler"):  # httpx logs request URLs, which contain the bot token
    logging.getLogger(noisy).setLevel(logging.WARNING)

# ---------- database ----------
db = sqlite3.connect(DB_PATH, isolation_level=None)
db.row_factory = sqlite3.Row
db.executescript("""
CREATE TABLE IF NOT EXISTS members(user_id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE IF NOT EXISTS games(date TEXT PRIMARY KEY, poll_msg INTEGER, book_sent INTEGER DEFAULT 0,
  booked INTEGER DEFAULT 0, settled INTEGER DEFAULT 0, settle_msg INTEGER, price INTEGER);
CREATE TABLE IF NOT EXISTS votes(date TEXT, user_id INTEGER, status TEXT,
  paid INTEGER DEFAULT 0, PRIMARY KEY(date, user_id));
CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT);
""")
for ddl in ("ALTER TABLE members ADD COLUMN level INTEGER DEFAULT 3",
            "ALTER TABLE members ADD COLUMN goalie INTEGER DEFAULT 0",
            "ALTER TABLE votes ADD COLUMN team TEXT",
            "ALTER TABLE games ADD COLUMN teams_msg INTEGER"):
    try:
        db.execute(ddl)
    except sqlite3.OperationalError:
        pass  # column already exists


def kv_get(key, default=None):
    r = db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    return r["value"] if r else default


def kv_set(key, value):
    db.execute("INSERT INTO kv VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (key, str(value)))


def chat_id():
    v = kv_get("chat_id")
    return int(v) if v else None


def set_booker(u):
    kv_set("booker_id", u.id)
    kv_set("booker_name", u.full_name)


def upsert_member(u):
    db.execute("INSERT INTO members(user_id,name) VALUES(?,?) "
               "ON CONFLICT(user_id) DO UPDATE SET name=excluded.name", (u.id, u.full_name))


def game(date):
    db.execute("INSERT OR IGNORE INTO games(date) VALUES(?)", (date,))
    return db.execute("SELECT * FROM games WHERE date=?", (date,)).fetchone()


def game_dt(date):
    return datetime.combine(datetime.strptime(date, "%Y-%m-%d").date(), GAME_TIME, TZ)


def deadline_dt(date):
    return datetime.combine(game_dt(date).date() - timedelta(days=1), DEADLINE_TIME, TZ)


def teams_dt(date):
    return datetime.combine(game_dt(date).date() - timedelta(days=1), TEAMS_TIME, TZ)


def game_price(date):
    """Price set for this game with /price (e.g. a public holiday), else the weekday default."""
    return game(date)["price"] or PRICES[game_dt(date).weekday()]


def votes(date, status):
    return db.execute(
        "SELECT v.*, COALESCE(m.name,'?') AS name, COALESCE(m.level,3) AS level, "
        "COALESCE(m.goalie,0) AS goalie FROM votes v LEFT JOIN members m USING(user_id) "
        "WHERE v.date=? AND v.status=? ORDER BY v.rowid", (date, status)).fetchall()


def heads(date):
    return len(votes(date, "yes"))


def share(date, n=None):
    n = n or heads(date)
    return math.ceil(game_price(date) / n / ROUND_TO) * ROUND_TO if n else 0


def next_game_date(now=None):
    now = now or datetime.now(TZ)
    for off in range(0, 8):
        d = (now + timedelta(days=off)).date()
        if d.weekday() in PRICES and datetime.combine(d, GAME_TIME, TZ) > now:
            return d.isoformat()


def last_game():
    r = db.execute("SELECT date FROM games WHERE poll_msg IS NOT NULL ORDER BY date DESC LIMIT 1").fetchone()
    return r["date"] if r else None


# ---------- teams ----------
MARK = {"W": "⚪ ", "B": "⚫ ", "G": "🥅 ", None: ""}


def balance(players):
    """players: [(user_id, level)]. Returns two id lists of equal size (±1) whose total
    levels are as close as possible; picks at random among the equally good splits."""
    n = len(players)
    if n > 18:  # too many combinations: deal sorted players in a snake order
        order = sorted(players, key=lambda p: (-p[1], random.random()))
        a = [p[0] for i, p in enumerate(order) if i % 4 in (0, 3)]
        return a, [p[0] for p in order if p[0] not in a]
    total, best, options = sum(l for _, l in players), None, []
    for combo in itertools.combinations(range(n), n // 2):
        diff = abs(total - 2 * sum(players[i][1] for i in combo))
        if best is None or diff < best:
            best, options = diff, [combo]
        elif diff == best:
            options.append(combo)
    pick = set(random.choice(options))
    return ([players[i][0] for i in pick], [players[i][0] for i in range(n) if i not in pick])


def make_teams(date):
    """(Re)split everyone who is in. Goalies are kept out of the split."""
    yes = votes(date, "yes")
    a, b = balance([(v["user_id"], v["level"]) for v in yes if not v["goalie"]])
    if random.random() < 0.5:
        a, b = b, a
    for team, ids in (("W", a), ("B", b)):
        for uid in ids:
            db.execute("UPDATE votes SET team=? WHERE date=? AND user_id=?", (team, date, uid))
    for v in yes:
        if v["goalie"]:
            db.execute("UPDATE votes SET team='G' WHERE date=? AND user_id=?", (date, v["user_id"]))


def place_late(date, uid, status):
    """After teams are posted they are not reshuffled: a late player joins the smaller
    (then the weaker) team, a player who drops out is just removed."""
    if not game(date)["teams_msg"]:
        return
    if status != "yes":
        return db.execute("UPDATE votes SET team=NULL WHERE date=? AND user_id=?", (date, uid))
    yes = votes(date, "yes")
    me = next(v for v in yes if v["user_id"] == uid)
    if me["team"]:
        return
    if me["goalie"]:
        team = "G"
    else:
        size = {t: sum(1 for v in yes if v["team"] == t) for t in "WB"}
        power = {t: sum(v["level"] for v in yes if v["team"] == t) for t in "WB"}
        team = min("WB", key=lambda t: (size[t], power[t], random.random()))
    db.execute("UPDATE votes SET team=? WHERE date=? AND user_id=?", (team, date, uid))


def teams_text(date):
    yes = votes(date, "yes")
    lines = [f"🏒 <b>Teams – {title(date)}</b>"]
    for team, label in (("W", "⚪ <b>White</b>"), ("B", "⚫ <b>Black</b>")):
        names = [html.escape(v["name"]) for v in yes if v["team"] == team]
        lines += ["", f"{label} ({len(names)}):"] + (names or ["—"])
    goalies = [html.escape(v["name"]) for v in yes if v["team"] == "G"]
    if goalies:
        lines += ["", "🥅 <b>Goalie:</b> " + ", ".join(goalies)]
    lines += ["", "Bring the right jersey. Colours stay as posted; late sign-ups join the smaller team."]
    return "\n".join(lines)


# ---------- texts ----------
def money(n):
    return f"Rp {n:,}"


def mention(uid, name):
    return f'<a href="tg://user?id={uid}">{html.escape(name)}</a>'


def booker():
    return mention(int(kv_get("booker_id")), kv_get("booker_name")) if kv_get("booker_id") else "Admins"


def title(date):
    dt = game_dt(date)
    return f"{WD[dt.weekday()]} {dt:%d %b}, {dt:%H:%M}"


def poll_text(date):
    g, yes, no = game(date), votes(date, "yes"), votes(date, "no")
    dl = deadline_dt(date)
    lines = [f"🏒 <b>Hockey – {title(date)}</b>",
             f"Who's playing? We book with {MIN_PLAYERS}+ players. Please vote by {WD[dl.weekday()]} {dl:%H:%M}.",
             f"Rink rental: {money(game_price(date))}", "",
             f"✅ <b>I'm in ({len(yes)}):</b>"]
    lines += [f"{i}. {MARK[v['team']]}{html.escape(v['name'])}" for i, v in enumerate(yes, 1)] or ["—"]
    lines += ["", f"❌ <b>I'm out ({len(no)}):</b>",
              ", ".join(html.escape(v["name"]) for v in no) or "—"]
    if g["booked"] == 1:
        lines += ["", "✅ Rink booked"]
    elif g["booked"] == -1:
        lines += ["", "🚫 Game cancelled"]
    return "\n".join(lines)


def poll_kb(date):
    return Kb([[Btn("✅ I'm in", callback_data=f"v:{date}:yes"), Btn("❌ I'm out", callback_data=f"v:{date}:no")]])


def settle_text(date):
    yes = votes(date, "yes")
    lines = [f"💰 <b>Payment for {title(date)}</b>",
             f"Rink rental {money(game_price(date))} ÷ {len(yes)} players",
             f"<b>{money(share(date))} per player</b>", ""]
    lines += [("✅ " if v["paid"] else "▫️ ") + html.escape(v["name"]) for v in yes]
    details = kv_get("pay_details")
    if details:
        lines += ["", f"Transfer to: {html.escape(details)}"]
    lines += ["", f"Paid: {sum(1 for v in yes if v['paid'])} of {len(yes)}"]
    return "\n".join(lines)


def settle_kb(date):
    return Kb([[Btn("💸 I've paid", callback_data=f"p:{date}")]])


# ---------- actions ----------
async def safe_edit(bot, chat, msg, text, kb):
    try:
        await bot.edit_message_text(text, chat, msg, parse_mode="HTML", reply_markup=kb)
    except BadRequest as e:
        if "not modified" not in str(e):
            log.warning("edit failed: %s", e)


async def refresh(bot, date):
    g, chat = game(date), chat_id()
    if g["poll_msg"]:
        closed = g["settled"] or g["booked"] == -1
        await safe_edit(bot, chat, g["poll_msg"], poll_text(date), None if closed else poll_kb(date))
    if g["teams_msg"]:
        await safe_edit(bot, chat, g["teams_msg"], teams_text(date), None)
    if g["settle_msg"]:
        await safe_edit(bot, chat, g["settle_msg"], settle_text(date), settle_kb(date))


async def post_poll(bot, date):
    chat = chat_id()
    msg = await bot.send_message(chat, poll_text(date), parse_mode="HTML", reply_markup=poll_kb(date))
    db.execute("UPDATE games SET poll_msg=? WHERE date=?", (msg.message_id, date))
    try:
        await bot.pin_chat_message(chat, msg.message_id)
    except TelegramError:
        pass  # no pin rights: not a problem


async def post_teams(bot, date):
    make_teams(date)
    msg = await bot.send_message(chat_id(), teams_text(date), parse_mode="HTML")
    db.execute("UPDATE games SET teams_msg=? WHERE date=?", (msg.message_id, date))
    await refresh(bot, date)  # team marks appear in the poll list


async def send_booking_request(bot, date):
    """Tag the person who books: either we have enough players, or the deadline came with too few."""
    db.execute("UPDATE games SET book_sent=1 WHERE date=?", (date,))
    n = heads(date)
    if n >= MIN_PLAYERS:
        text = (f"📋 {booker()}, we have {n} players for <b>{title(date)}</b> — time to book {html.escape(VENUE)}.\n"
                f"Contact {html.escape(BOOKING_CONTACT)}\nTap a button once it's settled:")
        ok = "✅ Booked"
    else:
        text = (f"⚠️ {booker()}, only {n} signed up for <b>{title(date)}</b> (minimum is {MIN_PLAYERS}).\n"
                f"With {n} players it would be {money(share(date))} each. Players, are you OK with that?\n"
                f"To book: {html.escape(BOOKING_CONTACT)}")
        ok = "✅ Booked anyway"
    await bot.send_message(chat_id(), text, parse_mode="HTML", disable_web_page_preview=True,
                           reply_markup=Kb([[Btn(ok, callback_data=f"b:{date}:ok"),
                                             Btn("🚫 Cancel game", callback_data=f"b:{date}:cancel")]]))


async def cancel_game(bot, date, reason):
    db.execute("UPDATE games SET booked=-1 WHERE date=?", (date,))
    await bot.send_message(chat_id(), f"🚫 <b>{title(date)} is cancelled</b>: {reason}", parse_mode="HTML")
    await refresh(bot, date)


async def settle(bot, date):
    db.execute("UPDATE games SET settled=1 WHERE date=?", (date,))
    msg = await bot.send_message(chat_id(), settle_text(date), parse_mode="HTML", reply_markup=settle_kb(date))
    db.execute("UPDATE games SET settle_msg=? WHERE date=?", (msg.message_id, date))
    await refresh(bot, date)  # removes the voting buttons


async def tick(ctx: ContextTypes.DEFAULT_TYPE, now=None):
    """Runs every minute: what is due for the nearest games. Idempotent, survives restarts."""
    if not chat_id():
        return
    now = now or datetime.now(TZ)
    for off in (-1, 0, 1, 2, 3):
        d = (now + timedelta(days=off)).date()
        if d.weekday() not in PRICES:
            continue
        date, gdt = d.isoformat(), datetime.combine(d, GAME_TIME, TZ)
        g = game(date)
        if g["booked"] == -1:
            continue
        try:
            if not g["poll_msg"]:
                # a game whose deadline already passed (bot started late) is skipped; use /poll to force
                if gdt - timedelta(hours=POLL_HOURS_BEFORE) <= now < deadline_dt(date):
                    await post_poll(ctx.bot, date)
            elif not g["book_sent"]:
                if deadline_dt(date) <= now < gdt:
                    if heads(date) == 0:
                        await cancel_game(ctx.bot, date, "nobody signed up.")
                    else:
                        await send_booking_request(ctx.bot, date)
            elif g["booked"] == 1 and not g["teams_msg"] and teams_dt(date) <= now < gdt:
                if heads(date) >= 2:
                    await post_teams(ctx.bot, date)
            elif not g["settled"] and g["booked"] == 1:
                t = gdt + timedelta(minutes=SETTLE_MIN_AFTER)
                if t <= now < t + timedelta(hours=12):
                    await settle(ctx.bot, date)
        except TelegramError:
            log.exception("tick failed for %s", date)


# ---------- handlers ----------
async def is_admin(bot, user_id):
    try:
        m = await bot.get_chat_member(chat_id(), user_id)
        return m.status in ("creator", "administrator")
    except TelegramError:
        return False


async def on_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q, u = update.callback_query, update.callback_query.from_user
    kind, date, *rest = q.data.split(":")
    g = game(date)
    upsert_member(u)
    row = db.execute("SELECT * FROM votes WHERE date=? AND user_id=?", (date, u.id)).fetchone()

    if kind == "v":
        if g["settled"] or g["booked"] == -1:
            return await q.answer("Voting is closed")
        status = rest[0]
        db.execute("INSERT INTO votes(date,user_id,status) VALUES(?,?,?) "
                   "ON CONFLICT(date,user_id) DO UPDATE SET status=excluded.status", (date, u.id, status))
        place_late(date, u.id, status)
        await q.answer("You're in!" if status == "yes" else "Got it, you're out")
        await refresh(ctx.bot, date)
        if not g["book_sent"] and heads(date) >= MIN_PLAYERS:
            await send_booking_request(ctx.bot, date)

    elif kind == "b":
        if str(u.id) != kv_get("booker_id") and not await is_admin(ctx.bot, u.id):
            return await q.answer("Only the organizer can use this button", show_alert=True)
        if g["booked"]:
            return await q.answer("Already handled")
        await q.answer()
        await q.edit_message_reply_markup(None)
        if rest[0] == "ok":
            db.execute("UPDATE games SET booked=1 WHERE date=?", (date,))
            await ctx.bot.send_message(chat_id(), f"✅ <b>Rink is booked</b> for {title(date)}. "
                                       f"Players: {heads(date)}. See you on the ice! 🏒", parse_mode="HTML")
            await refresh(ctx.bot, date)
        else:
            await cancel_game(ctx.bot, date, "the rink was not booked.")

    elif kind == "p":
        if not row or row["status"] != "yes":
            return await q.answer("You're not on the player list", show_alert=True)
        db.execute("UPDATE votes SET paid=? WHERE date=? AND user_id=?", (0 if row["paid"] else 1, date, u.id))
        await q.answer("Unmarked" if row["paid"] else "Thanks, marked as paid")
        await refresh(ctx.bot, date)


def admin_only(fn):
    async def wrapper(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        if not chat_id():
            return await update.effective_message.reply_text("I'm not set up yet. A chat admin should run /setup first.")
        uid = update.effective_user.id
        if str(uid) != kv_get("booker_id") and not await is_admin(ctx.bot, uid):
            return await update.effective_message.reply_text("This command is for chat admins and the organizer only.")
        return await fn(update, ctx)
    return wrapper


async def cmd_setup(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat, user = update.effective_chat, update.effective_user
    if chat.type == "private":
        return await update.message.reply_text("Add me to the hockey group and run /setup there.")
    m = await ctx.bot.get_chat_member(chat.id, user.id)
    if m.status not in ("creator", "administrator"):
        return await update.message.reply_text("Only a chat admin can set me up.")
    kv_set("chat_id", chat.id)
    if not kv_get("booker_id"):
        set_booker(user)
    await update.message.reply_text(
        f"Done, I'm running in this chat. Organizer (books the rink): {kv_get('booker_name')}.\n"
        "Next: /details <where players send money>. /status shows the settings.")


async def cmd_status(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    days = "\n".join(f"• {WD[d]} – {money(p)}" for d, p in sorted(PRICES.items()))
    await update.message.reply_text(
        f"Next game: {title(next_game_date())}\n"
        f"Games at {GAME_TIME:%H:%M}, rink rental:\n{days}\n"
        f"Poll opens {POLL_HOURS_BEFORE:g}h before. We book with {MIN_PLAYERS}+ players; "
        f"decision deadline is {DEADLINE_TIME:%H:%M} the day before.\n"
        f"Payment split {SETTLE_MIN_AFTER:g} min after the start.\n"
        f"Payment details: {kv_get('pay_details', 'not set')}\n"
        f"Organizer: {kv_get('booker_name', 'not set')}\n\n"
        "Admins: /price 2100000 (this game only, e.g. public holiday), /details text, "
        "/booker (reply to a person), /poll, /add and /del (reply to a player), /teams (post or reshuffle).\n"
        f"Teams are posted at {TEAMS_TIME:%H:%M} the day before, once the rink is booked. "
        "Player levels: /levels in a private chat with me.")


@admin_only
async def cmd_price(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Override the price for one game: the current/just played one, else the next one."""
    if not ctx.args or not ctx.args[0].isdigit():
        return await update.message.reply_text("Usage: /price 2100000")
    last = last_game()
    recent = last and game_dt(last) + timedelta(hours=12) > datetime.now(TZ)
    date = last if recent else next_game_date()
    game(date)
    db.execute("UPDATE games SET price=? WHERE date=?", (int(ctx.args[0]), date))
    await refresh(ctx.bot, date)
    await update.message.reply_text(f"Rink rental for {title(date)}: {money(game_price(date))}")


@admin_only
async def cmd_details(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    kv_set("pay_details", " ".join(ctx.args))
    await update.message.reply_text("Payment details saved.")


@admin_only
async def cmd_booker(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    reply = update.message.reply_to_message
    set_booker(reply.from_user if reply and not reply.from_user.is_bot else update.effective_user)
    await update.message.reply_text(f"Organizer: {kv_get('booker_name')}")


@admin_only
async def cmd_poll(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    # first game whose decision deadline is still ahead (otherwise it would be cancelled right away)
    now = datetime.now(TZ)
    date = next(d for d in ((now + timedelta(days=o)).date().isoformat() for o in range(1, 10))
                if game_dt(d).weekday() in PRICES and deadline_dt(d) > now)
    if game(date)["poll_msg"]:
        return await update.message.reply_text(f"The poll for {title(date)} already exists.")
    await post_poll(ctx.bot, date)


async def _fix(update: Update, ctx, status):
    date, reply = last_game(), update.message.reply_to_message
    if not date or not reply or reply.from_user.is_bot:
        return await update.message.reply_text("Reply to a player's message with this command.")
    upsert_member(reply.from_user)
    db.execute("INSERT INTO votes(date,user_id,status) VALUES(?,?,?) "
               "ON CONFLICT(date,user_id) DO UPDATE SET status=excluded.status",
               (date, reply.from_user.id, status))
    place_late(date, reply.from_user.id, status)
    await refresh(ctx.bot, date)
    await update.message.reply_text(f"{title(date)}: {reply.from_user.full_name} "
                                    + ("added" if status == "yes" else "removed") + ". Lists updated.")


@admin_only
async def cmd_add(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await _fix(update, ctx, "yes")


@admin_only
async def cmd_del(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await _fix(update, ctx, "no")


@admin_only
async def cmd_teams(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Post the teams now, or reshuffle them if already posted."""
    date = last_game()
    if not date or game(date)["settled"] or game(date)["booked"] == -1 or heads(date) < 2:
        return await update.message.reply_text("No open game with at least 2 players.")
    if game(date)["teams_msg"]:
        make_teams(date)
        await refresh(ctx.bot, date)
        return await update.message.reply_text(f"Teams for {title(date)} reshuffled, see the updated list.")
    await post_teams(ctx.bot, date)


def _roster():
    return db.execute("SELECT * FROM members ORDER BY name COLLATE NOCASE, user_id").fetchall()


def _private(fn):
    async def wrapper(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        if update.effective_chat.type != "private":
            return await update.effective_message.reply_text("Send me this command in a private chat.")
        return await fn(update, ctx)
    return admin_only(wrapper)


@_private
async def cmd_levels(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    rows = _roster()
    if not rows:
        return await update.message.reply_text("Nobody has voted yet, so I don't know any players.")
    lines = [f"{i}. {m['name']} — {m['level']}" + (" 🥅" if m["goalie"] else "") for i, m in enumerate(rows, 1)]
    await update.message.reply_text(
        "Players and levels (1 = beginner … 5 = strongest, 3 by default):\n" + "\n".join(lines)
        + "\n\n/level <number> <1-5> — set a level\n/goalie <number> — goalie on/off")


def _pick(args):
    rows = _roster()
    if args and args[0].isdigit() and 1 <= int(args[0]) <= len(rows):
        return rows[int(args[0]) - 1]


@_private
async def cmd_level(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    m = _pick(ctx.args)
    if not m or len(ctx.args) < 2 or ctx.args[1] not in "12345" or len(ctx.args[1]) != 1:
        return await update.message.reply_text("Usage: /level <number from /levels> <1-5>")
    db.execute("UPDATE members SET level=? WHERE user_id=?", (int(ctx.args[1]), m["user_id"]))
    await update.message.reply_text(f"{m['name']}: level {ctx.args[1]}")


@_private
async def cmd_goalie(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    m = _pick(ctx.args)
    if not m:
        return await update.message.reply_text("Usage: /goalie <number from /levels>")
    db.execute("UPDATE members SET goalie=? WHERE user_id=?", (0 if m["goalie"] else 1, m["user_id"]))
    await update.message.reply_text(f"{m['name']}: " + ("skater" if m["goalie"] else "goalie 🥅"))


def main():
    app = Application.builder().token(TOKEN).build()
    for name, fn in [("setup", cmd_setup), ("status", cmd_status), ("start", cmd_status), ("help", cmd_status),
                     ("price", cmd_price), ("details", cmd_details), ("booker", cmd_booker), ("poll", cmd_poll),
                     ("add", cmd_add), ("del", cmd_del),
                     ("teams", cmd_teams), ("levels", cmd_levels), ("level", cmd_level), ("goalie", cmd_goalie)]:
        app.add_handler(CommandHandler(name, fn))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.job_queue.run_repeating(tick, interval=60, first=5)
    app.run_polling()


if __name__ == "__main__":
    main()
