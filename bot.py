import asyncio
import json
import logging
import math
import os
import re
import time
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import httpx
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
GRAM_COIN_ID = os.getenv("GRAM_COIN_ID", "gram")
DB_PATH = Path(os.getenv("DB_PATH", "users.json"))

COINGECKO_URL = "https://api.coingecko.com/api/v3/simple/price"
CACHE_TTL = 60
HISTORY_LIMIT = 10

# Шаг кнопок подстройки на карточке результата (фиксированный, не в процентах)
LOT_STEP = 0.01
RATE_STEP = 0.1
STEPS = {"lot": LOT_STEP, "rate": RATE_STEP}

_cache = {"price": None, "ts": 0.0}

dp = Dispatcher()


# ───────────────────────── Поля и настройки ─────────────────────────

@dataclass(frozen=True)
class Field:
    key: str
    emoji: str
    title: str
    short: str
    unit: str
    default: float | None = None
    max: float | None = None
    allow_zero: bool = False


# Данные, которые вводит пользователь для каждого расчёта
VALUE_FIELDS = {
    f.key: f
    for f in (
        Field("rub", "💰", "Баланс", "Баланс", "₽"),
        Field("gram_price", "🪙", "Цена 1 GRAM", "Цена GRAM", "₽"),
        Field("lot", "🏷", "Цена лота на FunPay", "Цена лота", "₽/R$"),
        Field("rate", "📈", "MaxRate на RBX", "MaxRate", ""),
    )
}

# Раньше были зашиты в коде, теперь настраиваются кнопками
SETTING_FIELDS = {
    f.key: f
    for f in (
        Field("commission", "🏦", "Комиссия обмена", "Комиссия", "%", 5.0, 100, True),
        Field("gram_fee", "➖", "Вычет GRAM (сетевая комиссия)", "Вычет GRAM", "GRAM", 0.15, None, True),
        Field("roblox_share", "🎮", "Доля после налога Roblox", "Доля Roblox", "%", 70.0, 100, False),
        Field("withdraw_fee", "💸", "Комиссия вывода FunPay", "Вывод FP", "%", 3.0, 100, True),
        # Насколько цена у покупателя выше, чем та, что получает продавец
        # (комиссия FunPay + платёжной системы). Сверьте с реальным лотом.
        Field("buyer_markup", "🛒", "Наценка для покупателя (FunPay + платёжка)", "Наценка покупателю", "%", 9.0, 100, True),
    )
}


# ───────────────────────── Хранилище ─────────────────────────

db: dict[str, dict] = {}
sessions: dict[int, dict] = {}  # в памяти: id панели, режим ввода


def load_db() -> None:
    global db
    if DB_PATH.exists():
        try:
            db = json.loads(DB_PATH.read_text("utf-8"))
        except Exception:
            logging.exception("Не удалось прочитать %s, начинаю с чистой базы", DB_PATH)
            db = {}


def save_db() -> None:
    tmp = DB_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(db, ensure_ascii=False, indent=2), "utf-8")
    tmp.replace(DB_PATH)


def get_user(uid: int) -> dict:
    u = db.setdefault(str(uid), {})
    values = u.setdefault("values", {})
    for k in VALUE_FIELDS:
        values.setdefault(k, None)
    settings = u.setdefault("settings", {})
    for k, f in SETTING_FIELDS.items():
        settings.setdefault(k, f.default)
    u.setdefault("history", [])
    # Как трактуется введённая цена лота: "seller" — вы получаете, "buyer" — видит покупатель
    u.setdefault("lot_basis", "seller")
    return u


# ───────────────────────── Утилиты ─────────────────────────

def fmt(x: float, d: int = 2, sign: bool = False) -> str:
    """12345.678 -> '12 345.68' (с пробелом как разделителем тысяч)."""
    flag = "+" if sign else ""
    return f"{x:{flag},.{d}f}".replace(",", " ")


def fmt_in(x: float) -> str:
    """Значение без хвоста нулей: 0.600000 -> '0.6'."""
    s = f"{x:.8f}".rstrip("0").rstrip(".")
    return s or "0"


def show(val: float | None, unit: str = "") -> str:
    if val is None:
        return "—"
    return f"{fmt_in(val)} {unit}".strip()


def parse_number(raw: str) -> float | None:
    s = raw.strip().replace(",", ".").replace(" ", "")
    try:
        x = float(s)
    except ValueError:
        return None
    return x if math.isfinite(x) else None


def validate(field: Field, x: float) -> str | None:
    if x < 0 or (x == 0 and not field.allow_zero):
        return "Значение должно быть больше нуля." if not field.allow_zero else "Значение не может быть отрицательным."
    if field.max is not None and x > field.max:
        return f"Максимум — {fmt_in(field.max)}."
    return None


def btn(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def missing_fields(u: dict) -> list[str]:
    return [f.short for f in VALUE_FIELDS.values() if u["values"][f.key] is None]


def basis_label(u: dict) -> str:
    return "цена покупателя" if u["lot_basis"] == "buyer" else "вы получаете"


def toggle_basis(u: dict) -> None:
    """Переключает, чем считается введённая цена лота.
    Число пересчитывается так, чтобы экономика расчёта не менялась."""
    markup = 1 + u["settings"]["buyer_markup"] / 100
    lot = u["values"]["lot"]
    if u["lot_basis"] == "seller":
        u["lot_basis"] = "buyer"
        if lot is not None:
            u["values"]["lot"] = round(lot * markup, 6)
    else:
        u["lot_basis"] = "seller"
        if lot is not None:
            u["values"]["lot"] = round(lot / markup, 6)
    save_db()


# ───────────────────────── Курс и расчёт ─────────────────────────

async def get_gram_usd_price(force: bool = False) -> tuple[float, float]:
    """Курс GRAM к доллару с CoinGecko. Возвращает (цена, время получения)."""
    now = time.time()
    if not force and _cache["price"] is not None and now - _cache["ts"] < CACHE_TTL:
        return _cache["price"], _cache["ts"]

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(COINGECKO_URL, params={"ids": GRAM_COIN_ID, "vs_currencies": "usd"})
            resp.raise_for_status()
            price = float(resp.json()[GRAM_COIN_ID]["usd"])
    except Exception:
        if _cache["price"] is not None:  # CoinGecko лёг — отдаём последний известный курс
            return _cache["price"], _cache["ts"]
        raise

    _cache.update(price=price, ts=now)
    return price, now


def calculate(v: dict, s: dict, gram_usd: float, basis: str = "seller") -> dict:
    """Та же формула, что была в исходном боте, но параметры берутся из настроек.
    basis: "seller" — введённая цена лота это то, что вы получаете,
           "buyer"  — это цена, которую видит покупатель."""
    gram_amount = v["rub"] / v["gram_price"] - s["gram_fee"]
    if gram_amount <= 0:
        raise ValueError("Баланса не хватает даже на сетевую комиссию GRAM.")

    usd_gross = gram_amount * gram_usd
    usd_net = usd_gross * (1 - s["commission"] / 100)
    robux = usd_net / v["rate"] * (s["roblox_share"] / 100) * 1000
    markup = 1 + s["buyer_markup"] / 100
    seller_lot = v["lot"] / markup if basis == "buyer" else v["lot"]
    buyer_lot = seller_lot * markup
    revenue = robux * seller_lot
    margin = revenue - v["rub"]
    payout = margin * (1 - s["withdraw_fee"] / 100)

    return {
        "gram_usd": gram_usd,
        "gram_amount": gram_amount,
        "usd_net": usd_net,
        "robux": robux,
        "revenue": revenue,
        "margin": margin,
        "roi": margin / v["rub"] * 100,
        "payout": payout,
        "seller_lot": seller_lot,
        "buyer_lot": buyer_lot,
        "buyer_total": robux * buyer_lot,
        "breakeven": v["rub"] / robux,
        "breakeven_buyer": v["rub"] / robux * markup,
    }


# ───────────────────────── Экраны ─────────────────────────

def panel_view(u: dict) -> tuple[str, InlineKeyboardMarkup]:
    v = u["values"]
    lines = ["🧮 <b>GRAM → RBX → FunPay</b>", ""]
    for f in VALUE_FIELDS.values():
        tag = f" <i>({basis_label(u)})</i>" if f.key == "lot" else ""
        lines.append(f"{f.emoji} {f.title}: <b>{show(v[f.key], f.unit)}</b>{tag}")
    lines.append("")
    miss = missing_fields(u)
    if miss:
        lines.append("Нажмите на параметр ниже, чтобы задать значение.")
    else:
        lines.append("✅ Всё заполнено — жмите «Рассчитать».")

    rows = []
    pair = []
    for f in VALUE_FIELDS.values():
        pair.append(btn(f"{f.emoji} {f.short}: {show(v[f.key])}", f"e:v:{f.key}"))
        if len(pair) == 2:
            rows.append(pair)
            pair = []
    rows += [
        [btn(f"🔀 Лот = {basis_label(u)}", "basis")],
        [btn("▶️ Рассчитать", "calc")],
        [btn("⚙️ Настройки", "nav:settings"), btn("📜 История", "nav:history")],
        [btn("🧹 Сбросить данные", "reset")],
    ]
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


def settings_view(u: dict) -> tuple[str, InlineKeyboardMarkup]:
    s = u["settings"]
    lines = ["⚙️ <b>Настройки расчёта</b>", ""]
    rows = []
    for f in SETTING_FIELDS.values():
        lines.append(f"{f.emoji} {f.title}: <b>{show(s[f.key], f.unit)}</b>")
        rows.append([btn(f"{f.emoji} {f.short}: {show(s[f.key], f.unit)}", f"e:s:{f.key}")])
    lines += ["", "Нажмите на параметр, чтобы изменить."]
    rows.append([btn("↩️ По умолчанию", "reset_s")])
    rows.append([btn("⬅️ Назад", "nav:panel")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


def history_view(u: dict) -> tuple[str, InlineKeyboardMarkup]:
    hist = u["history"]
    lines = ["📜 <b>История расчётов</b>", ""]
    if not hist:
        lines.append("Пока пусто.")
    for h in hist:
        icon = "🟢" if h["margin"] >= 0 else "🔴"
        lines.append(
            f"{icon} <code>{h['t']}</code> · {fmt(h['rub'], 0)} ₽ → "
            f"<b>{fmt(h['margin'], 2, True)} ₽</b> ({fmt(h['roi'], 1, True)}%)"
        )
    rows = []
    if hist:
        rows.append([btn("🗑 Очистить историю", "hist_clear")])
    rows.append([btn("⬅️ Назад", "nav:panel")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


def keypad_view(u: dict, edit: dict, error: str | None = None) -> tuple[str, InlineKeyboardMarkup]:
    fields = VALUE_FIELDS if edit["kind"] == "v" else SETTING_FIELDS
    store = u["values"] if edit["kind"] == "v" else u["settings"]
    f = fields[edit["key"]]

    text = (
        f"{f.emoji} <b>{f.title}</b>\n\n"
        f"Сейчас: <b>{show(store[f.key], f.unit)}</b>\n"
        f"Ввод: <code>{edit['buf'] or '…'}</code> {f.unit}"
    )
    if f.key == "lot":
        text += f"\nТип цены: <b>{basis_label(u)}</b>"
    if error:
        text += f"\n\n⚠️ {error}"
    text += "\n\n<i>Жмите цифры или просто отправьте число сообщением.</i>"

    rows = [
        [btn("7", "k:7"), btn("8", "k:8"), btn("9", "k:9")],
        [btn("4", "k:4"), btn("5", "k:5"), btn("6", "k:6")],
        [btn("1", "k:1"), btn("2", "k:2"), btn("3", "k:3")],
        [btn(".", "k:."), btn("0", "k:0"), btn("⌫", "k:b")],
        [btn("🗑 Очистить", "k:c"), btn("✅ Готово", "kok")],
        [btn("⬅️ Отмена", "kcancel")],
    ]
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def result_view(u: dict, res: dict, rate_ts: float) -> tuple[str, InlineKeyboardMarkup]:
    v = u["values"]
    icon = "🟢" if res["margin"] >= 0 else "🔴"
    when = datetime.fromtimestamp(rate_ts).strftime("%H:%M:%S")

    text = (
        "📊 <b>Результат расчёта</b>\n"
        f"<i>💰 {fmt_in(v['rub'])} ₽ · 🪙 {fmt_in(v['gram_price'])} ₽ · "
        f"🏷 {fmt_in(v['lot'])} ({basis_label(u)}) · 📈 {fmt_in(v['rate'])}</i>\n\n"
        "<b>1️⃣ Покупка GRAM</b>\n"
        f"Курс GRAM: <b>{fmt(res['gram_usd'], 4)} $</b>\n"
        f"Купить: <b>{fmt(res['gram_amount'], 4)} GRAM</b>\n\n"
        "<b>2️⃣ Обмен на RBX</b>\n"
        f"Баланс RBX: <b>{fmt(res['usd_net'])} $</b>\n"
        f"Робуксы к продаже: <b>{fmt(res['robux'])} R$</b>\n\n"
        "<b>3️⃣ Продажа на FunPay</b>\n"
        f"👤 Вы получаете: <b>{fmt(res['seller_lot'], 4)} ₽/R$</b> → <b>{fmt(res['revenue'])} ₽</b>\n"
        f"🛒 Покупатель видит: <b>{fmt(res['buyer_lot'], 4)} ₽/R$</b> "
        f"(<b>{fmt(res['buyer_lot'] * 1000)} ₽</b> за 1000 R$)\n"
        f"🛒 Покупатель заплатит за всё: <b>{fmt(res['buyer_total'])} ₽</b>\n"
        f"{icon} Маржа: <b>{fmt(res['margin'], 2, True)} ₽</b> ({fmt(res['roi'], 1, True)}%)\n"
        f"💸 Вывод: <b>{fmt(res['payout'], 2, True)} ₽</b>\n\n"
        f"⚖️ Безубыток: вы получаете от <b>{fmt(res['breakeven'], 4)}</b>, "
        f"в лоте у покупателя от <b>{fmt(res['breakeven_buyer'], 4)} ₽/R$</b> "
        f"({fmt(res['breakeven_buyer'] * 1000)} ₽ за 1000 R$)\n"
        f"🕒 Курс GRAM обновлён в {when}"
    )
    rows = [
        [
            btn(f"🏷 Лот −{fmt_in(LOT_STEP)}", "r:adj:lot:-1"),
            btn(f"🏷 Лот +{fmt_in(LOT_STEP)}", "r:adj:lot:1"),
        ],
        [
            btn(f"📈 Rate −{fmt_in(RATE_STEP)}", "r:adj:rate:-1"),
            btn(f"📈 Rate +{fmt_in(RATE_STEP)}", "r:adj:rate:1"),
        ],
        [btn(f"🔀 Лот = {basis_label(u)}", "r:basis")],
        [btn("🔄 Обновить курс", "r:refresh"), btn("✏️ Изменить данные", "r:edit")],
    ]
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


# ───────────────────────── Работа с панелью ─────────────────────────

def touch(uid: int, msg: Message) -> dict:
    """Запоминаем, какое сообщение сейчас является панелью."""
    sess = sessions.setdefault(uid, {"edit": None})
    sess["chat_id"] = msg.chat.id
    sess["panel_id"] = msg.message_id
    return sess


async def show_in_panel(bot: Bot, uid: int, view: tuple[str, InlineKeyboardMarkup]) -> None:
    sess = sessions[uid]
    text, kb = view
    try:
        await bot.edit_message_text(
            text, chat_id=sess["chat_id"], message_id=sess["panel_id"], reply_markup=kb
        )
    except TelegramBadRequest as e:
        if "message is not modified" in str(e):
            return
        # Панель удалили — отправим новую
        m = await bot.send_message(sess["chat_id"], text, reply_markup=kb)
        sess["panel_id"] = m.message_id


async def send_panel(bot: Bot, uid: int, chat_id: int) -> None:
    """Свежая панель внизу чата (старая удаляется, чтобы не копились)."""
    sess = sessions.setdefault(uid, {"edit": None})
    old = sess.get("panel_id")
    if old:
        with suppress(Exception):
            await bot.delete_message(chat_id, old)
    sess["edit"] = None
    text, kb = panel_view(get_user(uid))
    m = await bot.send_message(chat_id, text, reply_markup=kb)
    sess.update(chat_id=chat_id, panel_id=m.message_id)


def back_view(uid: int, kind: str) -> tuple[str, InlineKeyboardMarkup]:
    u = get_user(uid)
    return settings_view(u) if kind == "s" else panel_view(u)


def commit_edit(uid: int, raw: str) -> str | None:
    """Применяет введённое значение. Возвращает текст ошибки или None."""
    edit = sessions[uid]["edit"]
    fields = VALUE_FIELDS if edit["kind"] == "v" else SETTING_FIELDS
    f = fields[edit["key"]]

    x = parse_number(raw)
    if x is None:
        return "Это не похоже на число."
    err = validate(f, x)
    if err:
        return err

    u = get_user(uid)
    (u["values"] if edit["kind"] == "v" else u["settings"])[f.key] = x
    save_db()
    sessions[uid]["edit"] = None
    return None


# ───────────────────────── Команды ─────────────────────────

@dp.message(CommandStart())
@dp.message(Command("menu"))
async def cmd_start(message: Message):
    with suppress(Exception):
        await message.delete()
    await send_panel(message.bot, message.from_user.id, message.chat.id)


# ───────────────────────── Навигация ─────────────────────────

@dp.callback_query(F.data.startswith("nav:"))
async def on_nav(cb: CallbackQuery):
    uid = cb.from_user.id
    sess = touch(uid, cb.message)
    sess["edit"] = None
    u = get_user(uid)
    views = {"panel": panel_view, "settings": settings_view, "history": history_view}
    await cb.answer()
    await show_in_panel(cb.bot, uid, views[cb.data[4:]](u))


# ───────────────────────── Ввод значений (кнопки-клавиатура) ─────────────────────────

@dp.callback_query(F.data.startswith("e:"))
async def on_edit_start(cb: CallbackQuery):
    uid = cb.from_user.id
    _, kind, key = cb.data.split(":")
    sess = touch(uid, cb.message)
    sess["edit"] = {"kind": kind, "key": key, "buf": ""}
    await cb.answer()
    await show_in_panel(cb.bot, uid, keypad_view(get_user(uid), sess["edit"]))


@dp.callback_query(F.data.startswith("k:"))
async def on_key(cb: CallbackQuery):
    uid = cb.from_user.id
    sess = touch(uid, cb.message)
    edit = sess.get("edit")
    if not edit:  # например, бот перезапускали
        await cb.answer("Сессия ввода устарела")
        await show_in_panel(cb.bot, uid, panel_view(get_user(uid)))
        return

    key = cb.data[2:]
    buf = edit["buf"]
    if key.isdigit():
        if buf == "0":
            buf = "" if key == "0" else key
            buf = buf or "0"
        elif len(buf) < 12:
            buf += key
    elif key == ".":
        if "." not in buf:
            buf = (buf or "0") + "."
    elif key == "b":
        buf = buf[:-1]
    elif key == "c":
        buf = ""
    edit["buf"] = buf

    await cb.answer()
    await show_in_panel(cb.bot, uid, keypad_view(get_user(uid), edit))


@dp.callback_query(F.data == "kok")
async def on_key_ok(cb: CallbackQuery):
    uid = cb.from_user.id
    sess = touch(uid, cb.message)
    edit = sess.get("edit")
    if not edit:
        await cb.answer("Сессия ввода устарела")
        await show_in_panel(cb.bot, uid, panel_view(get_user(uid)))
        return
    if not edit["buf"]:
        await cb.answer("Сначала введите число", show_alert=True)
        return

    kind = edit["kind"]
    err = commit_edit(uid, edit["buf"])
    if err:
        await cb.answer(err, show_alert=True)
        return
    await cb.answer("Сохранено ✅")
    await show_in_panel(cb.bot, uid, back_view(uid, kind))


@dp.callback_query(F.data == "kcancel")
async def on_key_cancel(cb: CallbackQuery):
    uid = cb.from_user.id
    sess = touch(uid, cb.message)
    kind = (sess.get("edit") or {}).get("kind", "v")
    sess["edit"] = None
    await cb.answer()
    await show_in_panel(cb.bot, uid, back_view(uid, kind))


# ───────────────────────── Сбросы ─────────────────────────

@dp.callback_query(F.data == "reset")
async def on_reset(cb: CallbackQuery):
    uid = cb.from_user.id
    touch(uid, cb.message)
    u = get_user(uid)
    for k in VALUE_FIELDS:
        u["values"][k] = None
    save_db()
    await cb.answer("Данные сброшены")
    await show_in_panel(cb.bot, uid, panel_view(u))


@dp.callback_query(F.data == "reset_s")
async def on_reset_settings(cb: CallbackQuery):
    uid = cb.from_user.id
    touch(uid, cb.message)
    u = get_user(uid)
    for k, f in SETTING_FIELDS.items():
        u["settings"][k] = f.default
    save_db()
    await cb.answer("Настройки по умолчанию")
    await show_in_panel(cb.bot, uid, settings_view(u))


@dp.callback_query(F.data == "hist_clear")
async def on_hist_clear(cb: CallbackQuery):
    uid = cb.from_user.id
    touch(uid, cb.message)
    u = get_user(uid)
    u["history"].clear()
    save_db()
    await cb.answer("История очищена")
    await show_in_panel(cb.bot, uid, history_view(u))


# ───────────────────────── Расчёт ─────────────────────────

@dp.callback_query(F.data == "calc")
async def on_calc(cb: CallbackQuery):
    uid = cb.from_user.id
    touch(uid, cb.message)
    u = get_user(uid)

    miss = missing_fields(u)
    if miss:
        await cb.answer("Не заполнено: " + ", ".join(miss), show_alert=True)
        return

    await cb.answer("Считаю…")
    try:
        gram_usd, ts = await get_gram_usd_price()
    except Exception:
        await cb.message.answer("⚠️ Не удалось получить курс с CoinGecko. Попробуйте позже.")
        return

    try:
        res = calculate(u["values"], u["settings"], gram_usd, u["lot_basis"])
    except ValueError as e:
        await cb.message.answer(f"⚠️ {e}")
        return

    u["history"].insert(0, {
        "t": datetime.now().strftime("%d.%m %H:%M"),
        "rub": u["values"]["rub"],
        "margin": res["margin"],
        "roi": res["roi"],
    })
    del u["history"][HISTORY_LIMIT:]
    save_db()

    # Результат — отдельным сообщением, панель остаётся на месте
    text, kb = result_view(u, res, ts)
    await cb.message.answer(text, reply_markup=kb)


async def refresh_result(cb: CallbackQuery, force: bool = False) -> None:
    u = get_user(cb.from_user.id)
    if missing_fields(u):
        await cb.answer("Данные сброшены — заполните их заново", show_alert=True)
        return
    try:
        gram_usd, ts = await get_gram_usd_price(force=force)
        res = calculate(u["values"], u["settings"], gram_usd, u["lot_basis"])
    except ValueError as e:
        await cb.answer(str(e), show_alert=True)
        return
    except Exception:
        await cb.answer("Не удалось получить курс с CoinGecko", show_alert=True)
        return

    await cb.answer()
    text, kb = result_view(u, res, ts)
    with suppress(TelegramBadRequest):
        await cb.message.edit_text(text, reply_markup=kb)


@dp.callback_query(F.data.startswith("r:adj:"))
async def on_adjust(cb: CallbackQuery):
    """Быстрая подстройка лота / MaxRate на фиксированный шаг прямо на карточке результата."""
    _, _, key, direction = cb.data.split(":")
    u = get_user(cb.from_user.id)
    old = u["values"].get(key)
    if old is None:
        await cb.answer("Данные сброшены — заполните их заново", show_alert=True)
        return
    new = round(old + int(direction) * STEPS[key], 8)
    if new <= 0:
        await cb.answer("Значение не может быть меньше или равно нулю", show_alert=True)
        return
    u["values"][key] = new
    save_db()
    await refresh_result(cb)


@dp.callback_query(F.data == "r:refresh")
async def on_refresh(cb: CallbackQuery):
    await refresh_result(cb, force=True)


@dp.callback_query(F.data == "r:basis")
async def on_basis_result(cb: CallbackQuery):
    """Переключение «вы получаете / цена покупателя» прямо на карточке результата."""
    toggle_basis(get_user(cb.from_user.id))
    await refresh_result(cb)


@dp.callback_query(F.data == "basis")
async def on_basis_panel(cb: CallbackQuery):
    uid = cb.from_user.id
    touch(uid, cb.message)
    u = get_user(uid)
    toggle_basis(u)
    await cb.answer(f"Лот теперь: {basis_label(u)}")
    await show_in_panel(cb.bot, uid, panel_view(u))


@dp.callback_query(F.data == "r:edit")
async def on_result_edit(cb: CallbackQuery):
    await cb.answer()
    await send_panel(cb.bot, cb.from_user.id, cb.message.chat.id)


# ───────────────────────── Текстовый ввод ─────────────────────────

@dp.message(F.text)
async def on_text(message: Message):
    uid = message.from_user.id
    sess = sessions.get(uid)
    with suppress(Exception):
        await message.delete()  # держим чат чистым

    # 1) Идёт ввод через экранную клавиатуру — принимаем число текстом
    if sess and sess.get("edit"):
        kind = sess["edit"]["kind"]
        err = commit_edit(uid, message.text)
        if err:
            await show_in_panel(message.bot, uid, keypad_view(get_user(uid), sess["edit"], error=err))
        else:
            await show_in_panel(message.bot, uid, back_view(uid, kind))
        return

    # 2) Совместимость со старым форматом: 4 строки одним сообщением
    parts = [p for p in re.split(r"[\n;]+", message.text) if p.strip()]
    if len(parts) == 4:
        nums = [parse_number(p) for p in parts]
        fields = list(VALUE_FIELDS.values())
        if all(n is not None for n in nums) and all(validate(f, n) is None for f, n in zip(fields, nums)):
            u = get_user(uid)
            for f, n in zip(fields, nums):
                u["values"][f.key] = n
            save_db()

    # 3) В остальных случаях просто возвращаем панель вниз
    await send_panel(message.bot, uid, message.chat.id)


# ───────────────────────── Запуск ─────────────────────────

async def main():
    if not BOT_TOKEN:
        raise RuntimeError("Задайте переменную окружения BOT_TOKEN")
    logging.basicConfig(level=logging.INFO)
    load_db()

    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    await bot.set_my_commands([
        BotCommand(command="start", description="Открыть панель"),
        BotCommand(command="menu", description="Показать панель внизу чата"),
    ])
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
