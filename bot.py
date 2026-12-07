"""
BAZA Cyber Club - Telegram-бот "Koło fortuny".

Клиенты пишут боту на польском, админ управляет на русском.
Один спин за каждые 100 zł пополнения. Админ подтверждает пополнения,
видит и выдаёт призы, меняет шансы призов.
"""
import asyncio
import logging
import os
import random
import secrets
import sqlite3
import string
import time

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

# ---------------------------------------------------------------- настройки


def load_env(path: str = ".env") -> None:
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env()
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
ADMIN_IDS = {int(x) for x in os.environ.get("ADMIN_IDS", "").replace(" ", "").split(",") if x}
DB_PATH = os.environ.get("DB_PATH", "baza.db")
SPIN_PRICE = 100  # zł за один спин

# Редкости: ключ -> (цветной значок, название для клиента, название для админа)
RARITIES = {
    "common": ("⚪", "Zwykły", "Обычный"),
    "uncommon": ("🟢", "Niezwykły", "Необычный"),
    "rare": ("🔵", "Rzadki", "Редкий"),
    "epic": ("🟣", "Epicki", "Эпический"),
    "legendary": ("🟠", "Legendarny", "Легендарный"),
}

# (эмодзи, название для клиента, вес/шанс, особый тип, редкость)
# Шанс редкости = сумма весов призов этой редкости. Меняется командой /weight.
# Сейчас сумма весов = 100, поэтому вес равен шансу в процентах.
DEFAULT_PRIZES = [
    ("💰", "+5 zł na konto", 20, "", "common"),
    ("🥤", "Napój do wyboru", 16, "", "common"),
    ("🍫", "Baton snacks", 16, "", "common"),
    ("💵", "+10 zł na konto", 8, "", "uncommon"),
    ("🥤🍫", "Zestaw: napój + baton", 7, "", "uncommon"),
    ("⏱", "1 godzina PRO gratis", 5, "", "uncommon"),
    ("🔁", "Dodatkowy spin!", 5, "respin", "uncommon"),
    ("💸", "+20 zł na konto", 7, "", "rare"),
    ("⏱", "1 godzina VIP gratis", 4, "", "rare"),
    ("🎮", "Pakiet 3 godziny PRO", 3, "", "rare"),
    ("💎", "+50 zł na konto", 2, "", "epic"),
    ("🎮", "Pakiet 5 godzin PRO", 3, "", "epic"),
    ("🎮", "Pakiet 3 godziny VIP", 2, "", "epic"),
    ("👑", "Pakiet 5 godzin SUPER VIP", 1, "", "legendary"),
    ("🌙", "Pakiet NOC VIP (8 godzin)", 0.6, "", "legendary"),
    ("🏆", "+100 zł na konto", 0.4, "", "legendary"),
]

# ---------------------------------------------------------------- база данных

db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row
db.executescript(
    """
CREATE TABLE IF NOT EXISTS users(
    id INTEGER PRIMARY KEY, username TEXT, name TEXT,
    spins INTEGER NOT NULL DEFAULT 0, created INTEGER);
CREATE TABLE IF NOT EXISTS prizes(
    id INTEGER PRIMARY KEY AUTOINCREMENT, emoji TEXT, name TEXT,
    weight REAL, kind TEXT DEFAULT '', active INTEGER DEFAULT 1,
    rarity TEXT DEFAULT 'common');
CREATE TABLE IF NOT EXISTS wins(
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, prize_id INTEGER,
    prize TEXT, code TEXT, status TEXT DEFAULT 'pending', created INTEGER, given INTEGER,
    rarity TEXT DEFAULT 'common');
CREATE TABLE IF NOT EXISTS requests(
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER,
    status TEXT DEFAULT 'pending', created INTEGER);
CREATE TABLE IF NOT EXISTS topups(
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, amount INTEGER,
    spins INTEGER, admin_id INTEGER, created INTEGER);
"""
)
def _columns(table: str) -> list:
    return [r["name"] for r in db.execute(f"PRAGMA table_info({table})")]


# миграция со старой версии без редкостей
if "rarity" not in _columns("prizes"):
    db.execute("ALTER TABLE prizes ADD COLUMN rarity TEXT DEFAULT 'common'")
    db.execute("DELETE FROM prizes")
if "rarity" not in _columns("wins"):
    db.execute("ALTER TABLE wins ADD COLUMN rarity TEXT DEFAULT 'common'")
if db.execute("SELECT COUNT(*) FROM prizes").fetchone()[0] == 0:
    db.executemany(
        "INSERT INTO prizes(emoji,name,weight,kind,rarity) VALUES (?,?,?,?,?)", DEFAULT_PRIZES
    )
db.commit()


def now() -> int:
    return int(time.time())


def upsert_user(u) -> None:
    db.execute(
        "INSERT INTO users(id,username,name,created) VALUES (?,?,?,?) "
        "ON CONFLICT(id) DO UPDATE SET username=excluded.username, name=excluded.name",
        (u.id, (u.username or "").lower(), u.full_name, now()),
    )
    db.commit()


def find_user(ref: str):
    ref = ref.strip()
    if ref.lstrip("-").isdigit():
        return db.execute("SELECT * FROM users WHERE id=?", (int(ref),)).fetchone()
    return db.execute(
        "SELECT * FROM users WHERE username=?", (ref.lstrip("@").lower(),)
    ).fetchone()


def label(u) -> str:
    uname = f"@{u['username']}" if u["username"] else "без username"
    return f"{u['name']} ({uname}, id {u['id']})"


def new_code() -> str:
    alphabet = string.ascii_uppercase.replace("O", "").replace("I", "") + "23456789"
    while True:
        code = "".join(secrets.choice(alphabet) for _ in range(5))
        if not db.execute("SELECT 1 FROM wins WHERE code=?", (code,)).fetchone():
            return code


def add_spins(user_id: int, n: int) -> None:
    db.execute("UPDATE users SET spins=spins+? WHERE id=?", (n, user_id))
    db.commit()


def take_spin(user_id: int) -> bool:
    cur = db.execute(
        "UPDATE users SET spins=spins-1 WHERE id=? AND spins>0", (user_id,)
    )
    db.commit()
    return cur.rowcount == 1


def pick_prize():
    rows = db.execute("SELECT * FROM prizes WHERE active=1 AND weight>0").fetchall()
    if not rows:
        return None
    return random.SystemRandom().choices(rows, weights=[r["weight"] for r in rows])[0]


# ---------------------------------------------------------------- клавиатуры


def menu_kb(spins: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"🎡 Zakręć kołem ({spins})", callback_data="spin")],
            [InlineKeyboardButton(text="💳 Doładowałem 100 zł", callback_data="claim")],
            [
                InlineKeyboardButton(text="🎁 Moje nagrody", callback_data="mine"),
                InlineKeyboardButton(text="ℹ️ Zasady", callback_data="rules"),
            ],
        ]
    )


def spins_of(user_id: int) -> int:
    r = db.execute("SELECT spins FROM users WHERE id=?", (user_id,)).fetchone()
    return r["spins"] if r else 0


def rarity_chances() -> dict:
    rows = db.execute("SELECT rarity, weight FROM prizes WHERE active=1 AND weight>0").fetchall()
    total = sum(r["weight"] for r in rows)
    out = {k: 0.0 for k in RARITIES}
    for r in rows:
        out[r["rarity"]] = out.get(r["rarity"], 0) + (r["weight"] / total * 100 if total else 0)
    return out


def prizes_list_text() -> str:
    chances = rarity_chances()
    blocks = []
    for key, (icon, pl, _ru) in RARITIES.items():
        rows = db.execute(
            "SELECT emoji,name FROM prizes WHERE active=1 AND rarity=? ORDER BY id", (key,)
        ).fetchall()
        if not rows:
            continue
        head = f"{icon} <b>{pl}</b> — {chances[key]:.0f}%" if chances[key] >= 1 else f"{icon} <b>{pl}</b> — {chances[key]:.1f}%"
        blocks.append(head + "\n" + "\n".join(f"{r['emoji']} {r['name']}" for r in rows))
    return "\n\n".join(blocks)


WELCOME = (
    "🎡 <b>BAZA — Koło fortuny</b>\n\n"
    "Doładuj konto na <b>100 zł</b> i zakręć kołem. "
    "Każde 100 zł = 1 spin. Wygrywasz zawsze!\n\n"
    "<b>Nagrody według rzadkości:</b>\n\n{prizes}"
)

# ---------------------------------------------------------------- роутер

router = Router()


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


@router.message(CommandStart())
async def start(m: Message):
    upsert_user(m.from_user)
    await m.answer(
        WELCOME.format(prizes=prizes_list_text()),
        parse_mode="HTML",
        reply_markup=menu_kb(spins_of(m.from_user.id)),
    )


@router.callback_query(F.data == "rules")
async def rules(c: CallbackQuery):
    await c.message.answer(
        "ℹ️ <b>Zasady</b>\n\n"
        "• 100 zł doładowania = 1 spin.\n"
        "• Po doładowaniu naciśnij „💳 Doładowałem 100 zł”. Administrator potwierdzi wpłatę "
        "i dostaniesz spin.\n"
        "• Po wygranej dostajesz kod. Pokaż go administratorowi przy kasie.\n"
        "• Nagrody nie podlegają wymianie na gotówkę.\n"
        "• Nagrody czasowe obowiązują w strefach PRO / VIP.",
        parse_mode="HTML",
    )
    await c.answer()


@router.callback_query(F.data == "claim")
async def claim(c: CallbackQuery, bot: Bot):
    upsert_user(c.from_user)
    uid = c.from_user.id
    if db.execute(
        "SELECT 1 FROM requests WHERE user_id=? AND status='pending'", (uid,)
    ).fetchone():
        await c.answer("Zgłoszenie już czeka na potwierdzenie ⏳", show_alert=True)
        return
    cur = db.execute("INSERT INTO requests(user_id,created) VALUES (?,?)", (uid, now()))
    db.commit()
    req_id = cur.lastrowid
    u = find_user(str(uid))
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ 100 zł (+1)", callback_data=f"ok:{req_id}:100"),
                InlineKeyboardButton(text="✅ 200 zł (+2)", callback_data=f"ok:{req_id}:200"),
            ],
            [
                InlineKeyboardButton(text="✅ 300 zł (+3)", callback_data=f"ok:{req_id}:300"),
                InlineKeyboardButton(text="❌ Отклонить", callback_data=f"no:{req_id}"),
            ],
        ]
    )
    for admin in ADMIN_IDS:
        try:
            await bot.send_message(
                admin,
                f"💳 Заявка #{req_id}: {label(u)} говорит, что пополнил баланс.\n"
                "Проверь на кассе и выбери сумму:",
                reply_markup=kb,
            )
        except Exception:
            logging.exception("Не удалось написать админу %s", admin)
    await c.message.answer("Dziękujemy! Administrator sprawdzi wpłatę i doda Ci spin ⏳")
    await c.answer()


@router.callback_query(F.data.startswith("ok:"))
async def approve(c: CallbackQuery, bot: Bot):
    if not is_admin(c.from_user.id):
        return await c.answer("Нет доступа", show_alert=True)
    _, req_id, amount = c.data.split(":")
    req = db.execute("SELECT * FROM requests WHERE id=?", (int(req_id),)).fetchone()
    if not req or req["status"] != "pending":
        return await c.answer("Заявка уже обработана", show_alert=True)
    amount = int(amount)
    spins = amount // SPIN_PRICE
    db.execute("UPDATE requests SET status='approved' WHERE id=?", (req["id"],))
    db.execute(
        "INSERT INTO topups(user_id,amount,spins,admin_id,created) VALUES (?,?,?,?,?)",
        (req["user_id"], amount, spins, c.from_user.id, now()),
    )
    add_spins(req["user_id"], spins)
    db.commit()
    await c.message.edit_text(c.message.text + f"\n\n✅ Подтверждено: {amount} zł, +{spins} спин.")
    try:
        await bot.send_message(
            req["user_id"],
            f"✅ Wpłata {amount} zł potwierdzona! Masz {spins} spin(y). Kręć kołem 🎡",
            reply_markup=menu_kb(spins_of(req["user_id"])),
        )
    except Exception:
        pass
    await c.answer()


@router.callback_query(F.data.startswith("no:"))
async def reject(c: CallbackQuery, bot: Bot):
    if not is_admin(c.from_user.id):
        return await c.answer("Нет доступа", show_alert=True)
    req_id = int(c.data.split(":")[1])
    req = db.execute("SELECT * FROM requests WHERE id=?", (req_id,)).fetchone()
    if not req or req["status"] != "pending":
        return await c.answer("Заявка уже обработана", show_alert=True)
    db.execute("UPDATE requests SET status='rejected' WHERE id=?", (req_id,))
    db.commit()
    await c.message.edit_text(c.message.text + "\n\n❌ Отклонено.")
    try:
        await bot.send_message(
            req["user_id"],
            "Nie znaleźliśmy wpłaty. Zapytaj administratora przy kasie.",
        )
    except Exception:
        pass
    await c.answer()


@router.callback_query(F.data == "spin")
async def spin(c: CallbackQuery, bot: Bot):
    upsert_user(c.from_user)
    uid = c.from_user.id
    if not take_spin(uid):
        await c.answer("Nie masz spinów. Doładuj konto na 100 zł 💳", show_alert=True)
        return
    prize = pick_prize()
    if prize is None:
        add_spins(uid, 1)
        await c.answer("Koło chwilowo niedostępne.", show_alert=True)
        return
    await c.answer()

    names = [
        f"{r['emoji']} {r['name']}"
        for r in db.execute("SELECT emoji,name FROM prizes WHERE active=1").fetchall()
    ]
    strip = [v[0] for v in RARITIES.values()]
    msg = await c.message.answer("🎡 Kręcimy...")
    for i, n in enumerate(random.sample(names, k=min(7, len(names)))):
        icons = " ".join(strip[(i + j) % len(strip)] for j in range(5))
        try:
            await msg.edit_text(f"🎡 Kręcimy...\n\n{icons}\n▶️ {n} ◀️")
        except Exception:
            pass
        await asyncio.sleep(0.6)

    r_icon, r_pl, r_ru = RARITIES.get(prize["rarity"], RARITIES["common"])
    if prize["rarity"] in ("epic", "legendary"):
        try:
            await msg.edit_text(f"{r_icon} {r_icon} {r_icon}\n\n<b>{r_pl.upper()}!</b>", parse_mode="HTML")
        except Exception:
            pass
        await asyncio.sleep(1.2)

    if prize["kind"] == "respin":
        add_spins(uid, 1)
        await msg.edit_text(
            f"🎉 {r_icon} <b>{r_pl}</b>\n{prize['emoji']} <b>{prize['name']}</b>\n\nKręć jeszcze raz!",
            parse_mode="HTML",
            reply_markup=menu_kb(spins_of(uid)),
        )
        return

    code = new_code()
    cur = db.execute(
        "INSERT INTO wins(user_id,prize_id,prize,code,created,rarity) VALUES (?,?,?,?,?,?)",
        (uid, prize["id"], f"{prize['emoji']} {prize['name']}", code, now(), prize["rarity"]),
    )
    db.commit()
    win_id = cur.lastrowid
    await msg.edit_text(
        f"🎉 <b>Wygrałeś!</b>\n\n{r_icon} <i>{r_pl}</i>\n{prize['emoji']} <b>{prize['name']}</b>\n\n"
        f"Twój kod: <code>{code}</code>\nPokaż go administratorowi przy kasie.",
        parse_mode="HTML",
        reply_markup=menu_kb(spins_of(uid)),
    )
    u = find_user(str(uid))
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="✅ Выдано", callback_data=f"give:{win_id}")]]
    )
    for admin in ADMIN_IDS:
        try:
            await bot.send_message(
                admin,
                f"{'🔥 ' if prize['rarity'] in ('epic', 'legendary') else ''}🎁 Выигрыш [{r_icon} {r_ru}]: "
                f"{prize['emoji']} {prize['name']}\nКто: {label(u)}\nКод: {code}",
                reply_markup=kb,
            )
        except Exception:
            pass


@router.callback_query(F.data.startswith("give:"))
async def give(c: CallbackQuery, bot: Bot):
    if not is_admin(c.from_user.id):
        return await c.answer("Нет доступа", show_alert=True)
    win = db.execute("SELECT * FROM wins WHERE id=?", (int(c.data.split(":")[1]),)).fetchone()
    if not win or win["status"] == "given":
        return await c.answer("Уже выдано", show_alert=True)
    db.execute("UPDATE wins SET status='given', given=? WHERE id=?", (now(), win["id"]))
    db.commit()
    await c.message.edit_text(c.message.text + "\n\n✅ Выдано")
    try:
        await bot.send_message(win["user_id"], f"✅ Nagroda wydana: {win['prize']}")
    except Exception:
        pass
    await c.answer()


@router.callback_query(F.data == "mine")
async def mine(c: CallbackQuery):
    rows = db.execute(
        "SELECT * FROM wins WHERE user_id=? ORDER BY id DESC LIMIT 10", (c.from_user.id,)
    ).fetchall()
    if not rows:
        await c.message.answer("Nie masz jeszcze nagród.")
    else:
        text = "🎁 <b>Twoje nagrody</b>\n\n" + "\n".join(
            f"{'✅' if r['status'] == 'given' else '⏳'} {RARITIES.get(r['rarity'], RARITIES['common'])[0]} "
            f"{r['prize']} — <code>{r['code']}</code>"
            for r in rows
        )
        await c.message.answer(text, parse_mode="HTML")
    await c.answer()


# ---------------------------------------------------------------- команды админа

ADMIN_HELP = (
    "🛠 <b>Админ-панель BAZA</b>\n\n"
    "<code>/topup @ник 100</code> — пополнил 100 zł, +1 спин (100→1, 200→2, 300→3)\n"
    "<code>/topup 123456789 200</code> — то же по id\n"
    "<code>/addspins @ник 2</code> — выдать спины вручную\n"
    "<code>/user @ник</code> — спины и призы клиента\n"
    "<code>/pending</code> — невыданные призы\n"
    "<code>/redeem КОД</code> — проверить код и отметить выданным\n"
    "<code>/prizes</code> — призы по редкостям и шансы\n"
    "<code>/weight 3 15</code> — поставить приз №3 вес 15\n"
    "<code>/toggle 3</code> — включить/выключить приз №3\n"
    "<code>/addprize 10 rare 🍕 Pizza slice</code> — новый приз, вес 10, редкость rare "
    "(common / uncommon / rare / epic / legendary)\n"
    "<code>/stats</code> — статистика"
)


@router.message(Command("admin"))
async def admin_cmd(m: Message):
    if is_admin(m.from_user.id):
        await m.answer(ADMIN_HELP, parse_mode="HTML")


@router.message(Command("topup"))
async def topup(m: Message, command: CommandObject, bot: Bot):
    if not is_admin(m.from_user.id):
        return
    parts = (command.args or "").split()
    if len(parts) != 2 or not parts[1].isdigit():
        return await m.answer("Формат: /topup @ник 100")
    u = find_user(parts[0])
    if not u:
        return await m.answer("Клиент не найден. Он должен сначала нажать /start у бота.")
    amount = int(parts[1])
    spins = amount // SPIN_PRICE
    if spins < 1:
        return await m.answer(f"Минимум {SPIN_PRICE} zł для одного спина.")
    db.execute(
        "INSERT INTO topups(user_id,amount,spins,admin_id,created) VALUES (?,?,?,?,?)",
        (u["id"], amount, spins, m.from_user.id, now()),
    )
    add_spins(u["id"], spins)
    await m.answer(f"✅ {label(u)}: +{spins} спин. Всего: {spins_of(u['id'])}")
    try:
        await bot.send_message(
            u["id"],
            f"✅ Wpłata {amount} zł potwierdzona! Masz {spins_of(u['id'])} spin(y) 🎡",
            reply_markup=menu_kb(spins_of(u["id"])),
        )
    except Exception:
        pass


@router.message(Command("addspins"))
async def addspins(m: Message, command: CommandObject):
    if not is_admin(m.from_user.id):
        return
    parts = (command.args or "").split()
    if len(parts) != 2 or not parts[1].lstrip("-").isdigit():
        return await m.answer("Формат: /addspins @ник 2")
    u = find_user(parts[0])
    if not u:
        return await m.answer("Клиент не найден.")
    add_spins(u["id"], int(parts[1]))
    await m.answer(f"✅ {label(u)}: теперь {spins_of(u['id'])} спинов.")


@router.message(Command("user"))
async def user_cmd(m: Message, command: CommandObject):
    if not is_admin(m.from_user.id):
        return
    u = find_user(command.args or "")
    if not u:
        return await m.answer("Клиент не найден.")
    wins = db.execute(
        "SELECT * FROM wins WHERE user_id=? ORDER BY id DESC LIMIT 10", (u["id"],)
    ).fetchall()
    text = f"👤 {label(u)}\nСпинов: {u['spins']}\n\nПризы:\n" + (
        "\n".join(f"{'✅' if w['status']=='given' else '⏳'} {w['prize']} [{w['code']}]" for w in wins)
        or "—"
    )
    await m.answer(text)


@router.message(Command("pending"))
async def pending(m: Message):
    if not is_admin(m.from_user.id):
        return
    rows = db.execute(
        "SELECT w.*, u.name, u.username FROM wins w JOIN users u ON u.id=w.user_id "
        "WHERE w.status='pending' ORDER BY w.id"
    ).fetchall()
    if not rows:
        return await m.answer("Невыданных призов нет 👌")
    for r in rows:
        kb = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="✅ Выдано", callback_data=f"give:{r['id']}")]]
        )
        who = f"@{r['username']}" if r["username"] else r["name"]
        await m.answer(f"{r['prize']}\nКто: {who}\nКод: {r['code']}", reply_markup=kb)


@router.message(Command("redeem"))
async def redeem(m: Message, command: CommandObject, bot: Bot):
    if not is_admin(m.from_user.id):
        return
    code = (command.args or "").strip().upper()
    win = db.execute("SELECT * FROM wins WHERE code=?", (code,)).fetchone()
    if not win:
        return await m.answer("❌ Такого кода нет.")
    if win["status"] == "given":
        return await m.answer(f"⚠️ Код уже использован: {win['prize']}")
    db.execute("UPDATE wins SET status='given', given=? WHERE id=?", (now(), win["id"]))
    db.commit()
    await m.answer(f"✅ Код верный. Выдай: {win['prize']}")
    try:
        await bot.send_message(win["user_id"], f"✅ Nagroda wydana: {win['prize']}")
    except Exception:
        pass


@router.message(Command("prizes"))
async def prizes_cmd(m: Message):
    if not is_admin(m.from_user.id):
        return
    chances = rarity_chances()
    total = sum(r["weight"] for r in db.execute("SELECT weight FROM prizes WHERE active=1"))
    out = []
    for key, (icon, _pl, ru) in RARITIES.items():
        rows = db.execute("SELECT * FROM prizes WHERE rarity=? ORDER BY id", (key,)).fetchall()
        if not rows:
            continue
        lines = [f"{icon} <b>{ru}</b> — шанс {chances[key]:.1f}%"]
        for r in rows:
            pct = (r["weight"] / total * 100) if r["active"] and total else 0
            lines.append(
                f"  {r['id']}. {'🟢' if r['active'] else '⚫️'} {r['emoji']} {r['name']} — вес {r['weight']:g} ({pct:.1f}%)"
            )
        out.append("\n".join(lines))
    await m.answer("\n\n".join(out), parse_mode="HTML")


@router.message(Command("weight"))
async def weight(m: Message, command: CommandObject):
    if not is_admin(m.from_user.id):
        return
    p = (command.args or "").split()
    try:
        pid, w = int(p[0]), float(p[1])
    except (IndexError, ValueError):
        return await m.answer("Формат: /weight 3 15")
    db.execute("UPDATE prizes SET weight=? WHERE id=?", (w, pid))
    db.commit()
    await m.answer("Готово. Смотри /prizes")


@router.message(Command("toggle"))
async def toggle(m: Message, command: CommandObject):
    if not is_admin(m.from_user.id):
        return
    try:
        pid = int((command.args or "").strip())
    except ValueError:
        return await m.answer("Формат: /toggle 3")
    db.execute("UPDATE prizes SET active=1-active WHERE id=?", (pid,))
    db.commit()
    await m.answer("Готово. Смотри /prizes")


@router.message(Command("addprize"))
async def addprize(m: Message, command: CommandObject):
    if not is_admin(m.from_user.id):
        return
    p = (command.args or "").split(maxsplit=3)
    try:
        w, rarity, emoji, name = float(p[0]), p[1].lower(), p[2], p[3]
        if rarity not in RARITIES:
            raise ValueError
    except (IndexError, ValueError):
        return await m.answer(
            "Формат: /addprize 10 rare 🍕 Pizza slice\n"
            "Редкости: common, uncommon, rare, epic, legendary"
        )
    db.execute(
        "INSERT INTO prizes(emoji,name,weight,rarity) VALUES (?,?,?,?)", (emoji, name, w, rarity)
    )
    db.commit()
    await m.answer("Приз добавлен. Смотри /prizes")


@router.message(Command("stats"))
async def stats(m: Message):
    if not is_admin(m.from_user.id):
        return
    def one(q: str) -> int:
        return db.execute(q).fetchone()[0] or 0

    pending_q = "SELECT COUNT(*) FROM wins WHERE status='pending'"
    await m.answer(
        f"👥 Клиентов: {one('SELECT COUNT(*) FROM users')}\n"
        f"💳 Пополнений: {one('SELECT COUNT(*) FROM topups')} на {one('SELECT SUM(amount) FROM topups')} zł\n"
        f"🎡 Призов выиграно: {one('SELECT COUNT(*) FROM wins')}\n"
        f"⏳ Призов к выдаче: {one(pending_q)}"
    )


# ---------------------------------------------------------------- запуск


async def main():
    if not BOT_TOKEN or not ADMIN_IDS:
        raise SystemExit("Заполни BOT_TOKEN и ADMIN_IDS в файле .env")
    logging.basicConfig(level=logging.INFO)
    bot = Bot(BOT_TOKEN)
    dp = Dispatcher()
    dp.include_router(router)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
