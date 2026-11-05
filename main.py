import asyncio
import json
import os
import re
import sqlite3
import subprocess
from datetime import datetime
from typing import Optional

import gspread
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from google.oauth2.service_account import Credentials
from pydantic import BaseModel
import uvicorn

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
SHEET_ID = os.getenv("SHEET_ID", "")
ALLOWED_IDS = [int(x.strip()) for x in os.getenv("ALLOWED_IDS", "").split(",") if x.strip().isdigit()]
DEFAULT_ACCOUNT = os.getenv("DEFAULT_ACCOUNT", "💳 Кредитная Сбер")
DOMAIN_URL = os.getenv("DOMAIN_URL", "")

MONTH_SHEETS = {
    1: "Янв", 2: "Фев", 3: "Мар", 4: "Апр", 5: "Май", 6: "Июн",
    7: "Июл", 8: "Авг", 9: "Сен", 10: "Окт", 11: "Ноя", 12: "Дек"
}

ACCOUNT_ALIASES = {
    "сбер кред": "💳 Кредитная Сбер",
    "кред сбер": "💳 Кредитная Сбер",
    "кредитка сбер": "💳 Кредитная Сбер",
    "сбер": "💳 Сбер",
    "тбанк": "💳Т-банк",
    "т-банк": "💳Т-банк",
    "тиньк": "💳Т-банк",
    "нал": "💵 Наличные",
    "наличные": "💵 Наличные",
    "совком": "СовкомБанк накопительный",
    "альфа": "💳 Кредитная Альфа",
    "отп": "💳 Кредитная ОТП",
    "псб": "💳 Кредитная ПСБ",
}

INITIAL_RULES = {
    "спар": "Продукты", "чижик": "Продукты", "глобус": "Продукты",
    "вкусвилл": "Продукты", "пятерочка": "Продукты", "перекресток": "Продукты",
    "вода": "Продукты", "молоко": "Продукты", "фрукты": "Продукты", "хлеб": "Продукты",
    "карш": "Транспорт", "метро": "Транспорт", "такси": "Транспорт", "бензин": "Транспорт",
    "мак": "Кафе и рестораны", "караваевы": "Кафе и рестораны", "кофе": "Кафе и рестораны",
    "психолог": "Здоровье и спорт", "аптека": "Здоровье и спорт", "зал": "Здоровье и спорт",
    "парк": "Развлечения", "кино": "Развлечения",
    "гараж": "Аренда/ЖКХ", "жкх": "Аренда/ЖКХ", "квартира": "Аренда/ЖКХ",
    "связь": "Интернет и связь", "интернет": "Интернет и связь"
}

# --- БАЗА ДАННЫХ САМООБУЧЕНИЯ (SQLite) ---
DB_PATH = "dictionary.db"

def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS rules (keyword TEXT PRIMARY KEY, category TEXT)")
        conn.execute("""CREATE TABLE IF NOT EXISTS pending (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            amount REAL, note TEXT, keyword TEXT, account TEXT, day INTEGER, sheet_name TEXT
        )""")
        cur = conn.execute("SELECT COUNT(*) FROM rules")
        if cur.fetchone()[0] == 0:
            for k, v in INITIAL_RULES.items():
                conn.execute("INSERT OR IGNORE INTO rules VALUES (?, ?)", (k, v))

def find_category_by_text(text: str) -> Optional[str]:
    words = [w.lower() for w in re.findall(r"[а-яёa-z0-9-]+", text.lower())]
    with sqlite3.connect(DB_PATH) as conn:
        for w in words:
            cur = conn.execute("SELECT category FROM rules WHERE keyword = ?", (w,))
            row = cur.fetchone()
            if row:
                return row[0]
    return None

def save_rule(keyword: str, category: str):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("INSERT OR REPLACE INTO rules VALUES (?, ?)", (keyword.lower().strip(), category))

# --- РАБОТА С GOOGLE ТАБЛИЦЕЙ ---
def get_gspread_client():
    scopes = ["https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/drive"]
    creds_json = os.getenv("GOOGLE_CREDENTIALS_JSON", "")
    if creds_json.strip().startswith("{"):
        info = json.loads(creds_json)
        creds = Credentials.from_service_account_info(info, scopes=scopes)
    else:
        creds = Credentials.from_service_account_file("credentials.json", scopes=scopes)
    return gspread.authorize(creds)

def parse_num(val) -> float:
    if val is None or val == "":
        return 0.0
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).replace("\xa0", "").replace(" ", "").replace("₽", "").strip()
    if "," in s and "." in s:
        s = s.replace(",", "")
    elif "," in s:
        # Если запятая отделяет тысячи (например 40,000), убираем её
        parts = s.split(",")
        if len(parts[-1]) == 3 and len(parts) > 1:
            s = s.replace(",", "")
        else:
            s = s.replace(",", ".")
    try:
        return float(s)
    except:
        return 0.0

def get_categories_and_accounts():
    sh = get_gspread_client().open_by_key(SHEET_ID)
    ws = sh.worksheet("Настройки")
    vals = ws.get_all_values()
    accounts = []
    for r in vals[5:16]:
        if len(r) > 1 and r[1].strip():
            accounts.append(r[1].strip())
    categories = []
    for r in vals[2:]:
        for col_idx in [5, 6, 7]:  # Обязательные, Повседневные, Долги
            if len(r) > col_idx and r[col_idx].strip():
                cat = r[col_idx].strip()
                if cat not in categories:
                    categories.append(cat)
    return categories, accounts

def add_operation_to_sheet(sheet_name: str, day: int, category: str, account: str, amount: float, note: str, op_type: str = "Расход"):
    sh = get_gspread_client().open_by_key(SHEET_ID)
    ws = sh.worksheet(sheet_name)
    # Ищем первую пустую строку в блоке Операций (столбцы P:U, индексы 16..21) начиная с 12-й строки
    col_q = ws.col_values(17)  # Столбец Q (Категория)
    target_row = max(12, len(col_q) + 1)
    # Проверяем на всякий случай с 12 строки вниз
    all_vals = ws.get("P12:U200")
    target_row = 12 + len(all_vals)
    for idx, r in enumerate(all_vals):
        if not any(str(cell).strip() for cell in r):
            target_row = 12 + idx
            break
    ws.update(
        range_name=f"P{target_row}:U{target_row}",
        values=[[day, category, account, amount, note, op_type]],
        value_input_option="USER_ENTERED"
    )
    return target_row

def get_dashboard_data(sheet_name: Optional[str] = None):
    now = datetime.now()
    if not sheet_name:
        sheet_name = MONTH_SHEETS[now.month]
    sh = get_gspread_client().open_by_key(SHEET_ID)
    ws = sh.worksheet(sheet_name)
    vals = ws.get_all_values()

    def safe_get(r_idx, c_idx):
        if r_idx < len(vals) and c_idx < len(vals[r_idx]):
            return vals[r_idx][c_idx]
        return ""

    summary = {
        "sheet": sheet_name,
        "net_worth": parse_num(safe_get(1, 1)),
        "income_fact": parse_num(safe_get(1, 2)),
        "budget_plan": parse_num(safe_get(1, 3)),
        "expense_fact": parse_num(safe_get(1, 5)),
        "remaining": parse_num(safe_get(1, 6)),
    }

    # Категории (Обязательные F12:I21, Повседневные A24:D35, Долги F24:I35)
    categories_stat = []
    for r in range(11, min(21, len(vals))):
        name = safe_get(r, 6).strip()
        if name:
            categories_stat.append({
                "name": name, "group": "Обязательные",
                "plan": parse_num(safe_get(r, 7)), "fact": parse_num(safe_get(r, 8))
            })
    for r in range(23, min(35, len(vals))):
        name = safe_get(r, 1).strip()
        if name:
            categories_stat.append({
                "name": name, "group": "Повседневные",
                "plan": parse_num(safe_get(r, 2)), "fact": parse_num(safe_get(r, 3))
            })
        d_name = safe_get(r, 6).strip()
        if d_name:
            categories_stat.append({
                "name": d_name, "group": "Долги",
                "plan": parse_num(safe_get(r, 7)), "fact": parse_num(safe_get(r, 8))
            })

    # Счета (Сверка Конец — ищем строку "Сверка (Конец)" в столбце L, индекс 11)
    accounts_stat = []
    sverka_start = None
    for idx, r in enumerate(vals):
        if len(r) > 11 and "Сверка (Конец)" in r[11]:
            sverka_start = idx + 1
            break
    if sverka_start:
        for r in range(sverka_start, min(sverka_start + 12, len(vals))):
            acc_name = safe_get(r, 11).strip()
            if acc_name:
                accounts_stat.append({
                    "name": acc_name,
                    "balance": parse_num(safe_get(r, 12))
                })

    # Последние операции (P12:U...)
    operations = []
    for r in range(11, len(vals)):
        cat = safe_get(r, 16).strip()
        amt = safe_get(r, 18).strip()
        if cat or amt:
            operations.append({
                "row": r + 1,
                "day": safe_get(r, 15),
                "category": cat,
                "account": safe_get(r, 17),
                "amount": parse_num(amt),
                "note": safe_get(r, 19),
                "type": safe_get(r, 20) or "Расход"
            })
    operations.reverse()

    return {
        "summary": summary,
        "categories": categories_stat,
        "accounts": accounts_stat,
        "operations": operations[:30],
        "months": list(MONTH_SHEETS.values())
    }

# --- ПАРСЕР СООБЩЕНИЙ БОТА ---
def parse_expense_message(text: str):
    # Ищем сумму (число, возможно с точкой/запятой)
    match = re.search(r"(?<!\d)(\d+(?:[.,]\d{1,2})?)(?!\d)", text)
    if not match:
        return None
    amount = float(match.group(1).replace(",", "."))
    clean_text = (text[:match.start()] + " " + text[match.end():]).strip()

    # Проверяем, указан ли счет в тексте
    chosen_account = DEFAULT_ACCOUNT
    lower_text = clean_text.lower()
    for alias, full_acc in sorted(ACCOUNT_ALIASES.items(), key=lambda x: -len(x[0])):
        if re.search(r"\b" + re.escape(alias) + r"\b", lower_text):
            chosen_account = full_acc
            clean_text = re.sub(r"(?i)\b" + re.escape(alias) + r"\b", "", clean_text).strip()
            break

    note = re.sub(r"\s+", " ", clean_text).strip() or "Без описания"
    words = re.findall(r"[а-яёa-z0-9-]+", note.lower())
    keyword = words[0] if words else note.lower()
    return amount, note, keyword, chosen_account

# --- TELEGRAM БОТ ---
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

def is_allowed(user_id: int) -> bool:
    return not ALLOWED_IDS or user_id in ALLOWED_IDS

@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    if not is_allowed(message.from_user.id):
        return
    kb = []
    if DOMAIN_URL:
        kb.append([InlineKeyboardButton(text="📊 Открыть Дашборд", web_app=WebAppInfo(url=DOMAIN_URL))])
    markup = InlineKeyboardMarkup(inline_keyboard=kb) if kb else None
    await message.answer(
        "👋 <b>Бюджет-бот готов!</b>\n\n"
        "Просто напишите, что купили и за сколько, например:\n"
        "• <code>спар 798</code>\n"
        "• <code>метро 600 сбер</code>\n"
        "• <code>кофе 250 тбанк</code>\n\n"
        "Если слово мне незнакомо, я один раз спрошу категорию и запомню её навсегда.\n"
        "Команда /update — обновить код с GitHub.",
        parse_mode="HTML",
        reply_markup=markup
    )

@dp.message(Command("update"))
async def cmd_update(message: types.Message):
    if not is_allowed(message.from_user.id):
        return
    await message.answer("⏳ Скачиваю свежий код с GitHub...")
    res = subprocess.run(["git", "pull"], capture_output=True, text=True)
    await message.answer(f"📦 Результат git pull:\n<code>{res.stdout or res.stderr}</code>\n🔄 Перезапускаю сервер...", parse_mode="HTML")
    os._exit(0)

@dp.message(F.text)
async def handle_text(message: types.Message):
    if not is_allowed(message.from_user.id):
        return
    parsed = parse_expense_message(message.text)
    if not parsed:
        await message.answer("Не нашел сумму в сообщении. Напишите, например: <code>спар 798</code>", parse_mode="HTML")
        return

    amount, note, keyword, account = parsed
    now = datetime.now()
    sheet_name = MONTH_SHEETS[now.month]
    category = find_category_by_text(note)

    if category:
        row_num = await asyncio.to_thread(
            add_operation_to_sheet, sheet_name, now.day, category, account, amount, note, "Расход"
        )
        await message.answer(
            f"✅ <b>{amount:g} ₽</b> → {category}\n"
            f"📝 {note} | {account}\n"
            f"📅 Лист: {sheet_name} (строка {row_num})",
            parse_mode="HTML"
        )
    else:
        # Слово новое — сохраняем в ожидание и спрашиваем категорию
        cats, _ = await asyncio.to_thread(get_categories_and_accounts)
        with sqlite3.connect(DB_PATH) as conn:
            cur = conn.execute(
                "INSERT INTO pending (amount, note, keyword, account, day, sheet_name) VALUES (?, ?, ?, ?, ?, ?)",
                (amount, note, keyword, account, now.day, sheet_name)
            )
            pending_id = cur.lastrowid

        buttons = []
        row = []
        for c in cats:
            row.append(InlineKeyboardButton(text=c, callback_data=f"cat:{pending_id}:{c[:20]}"))
            if len(row) == 2:
                buttons.append(row)
                row = []
        if row:
            buttons.append(row)

        await message.answer(
            f"🤔 Новое понятие: <b>«{keyword}»</b> ({amount:g} ₽, {account}).\n"
            f"К какой категории его отнести и запомнить?",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons)
        )

@dp.callback_query(F.data.startswith("cat:"))
async def handle_category_choice(call: types.CallbackQuery):
    _, pid_str, cat_prefix = call.data.split(":", 2)
    pid = int(pid_str)
    cats, _ = await asyncio.to_thread(get_categories_and_accounts)
    chosen_cat = next((c for c in cats if c.startswith(cat_prefix)), cat_prefix)

    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute("SELECT amount, note, keyword, account, day, sheet_name FROM pending WHERE id = ?", (pid,))
        row = cur.fetchone()
        if not row:
            await call.answer("Запись уже обработана")
            return
        amount, note, keyword, account, day, sheet_name = row
        conn.execute("DELETE FROM pending WHERE id = ?", (pid,))

    save_rule(keyword, chosen_cat)
    row_num = await asyncio.to_thread(
        add_operation_to_sheet, sheet_name, day, chosen_cat, account, amount, note, "Расход"
    )
    await call.message.edit_text(
        f"✅ <b>{amount:g} ₽</b> → {chosen_cat}\n"
        f"🧠 Запомнил: <i>«{keyword}» = {chosen_cat}</i>\n"
        f"📝 {note} | {account} (строка {row_num})",
        parse_mode="HTML"
    )

# --- ВЕБ-ПРИЛОЖЕНИЕ (FastAPI) ---
app = FastAPI()

class OperationInput(BaseModel):
    sheet_name: str
    day: int
    category: str
    account: str
    amount: float
    note: str
    op_type: str = "Расход"

@app.get("/", response_class=HTMLResponse)
async def index_page():
    with open("index.html", "r", encoding="utf-8") as f:
        return f.read()

@app.get("/api/dashboard")
async def api_dashboard(sheet: Optional[str] = None):
    data = await asyncio.to_thread(get_dashboard_data, sheet)
    cats, accs = await asyncio.to_thread(get_categories_and_accounts)
    data["all_categories"] = cats
    data["all_accounts"] = accs
    return data

@app.post("/api/operation")
async def api_add_operation(op: OperationInput):
    row = await asyncio.to_thread(
        add_operation_to_sheet, op.sheet_name, op.day, op.category, op.account, op.amount, op.note, op.op_type
    )
    return {"status": "ok", "row": row}

@app.delete("/api/operation/{sheet_name}/{row}")
async def api_delete_operation(sheet_name: str, row: int):
    def _clear():
        sh = get_gspread_client().open_by_key(SHEET_ID)
        ws = sh.worksheet(sheet_name)
        ws.batch_clear([f"P{row}:U{row}"])
    await asyncio.to_thread(_clear)
    return {"status": "ok"}

@app.on_event("startup")
async def on_startup():
    init_db()
    if BOT_TOKEN:
        asyncio.create_task(dp.start_polling(bot))

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", 8000)))
