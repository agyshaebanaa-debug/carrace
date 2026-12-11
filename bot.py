"""
================================================================================
TELEGRAM CAR RACE BOT (@cars_race_1)
================================================================================
Полноценный однофайловый бот для ежечасных гонок 10 машин в Telegram:
  • Автоустановка недостающих библиотек при первом запуске.
  • Приём ставок в Telegram Stars (15–50 ⭐) через Bot API (currency="XTR").
  • Автоматический возврат Stars (refundStarPayment), если < 3 участников.
  • Генерация 15-секундной плавной анимации гонки (10 машин с @username,
    обгоны, турбо-ускорения, подиум) в MP4 без звука (отправка как GIF).
  • Публикация в @cars_race_1: анимация + через 15 сек нативная таблица
    результатов через sendRichMessage (Bot API 10.1+) + синяя кнопка (style="primary").
  • Автоматическая выдача призов топ-3 подарками Telegram (sendGift) с
    автоподбором через getAvailableGifts + внутренняя копилка для остатка < 15 ⭐.
  • Почасовой планировщик + админ-команда /test_race для мгновенного теста.
================================================================================
"""

import sys
import subprocess
import importlib


# ==============================================================================
# 1. АВТОУСТАНОВКА ЗАВИСИМОСТЕЙ ПРИ ПЕРВОМ ЗАПУСКЕ
# ==============================================================================
REQUIRED_PACKAGES = {
    "aiogram": "aiogram>=3.13.0",
    "aiosqlite": "aiosqlite>=0.20.0",
    "aiohttp": "aiohttp>=3.9.0",
    "PIL": "Pillow>=10.0.0",
    "imageio_ffmpeg": "imageio-ffmpeg>=0.5.1",
}


def ensure_dependencies() -> None:
    """Проверяет наличие всех библиотек и автоматически доустанавливает недостающие."""
    missing = []
    for module_name, pip_spec in REQUIRED_PACKAGES.items():
        try:
            importlib.import_module(module_name)
        except ImportError:
            missing.append(pip_spec)

    if missing:
        print(f"[SETUP] Устанавливаю недостающие библиотеки: {', '.join(missing)} ...")
        subprocess.check_call([sys.executable, "-m", "pip", "install", "--quiet", *missing])
        print("[SETUP] Все библиотеки успешно установлены!")


ensure_dependencies()


# ==============================================================================
# 2. ОСНОВНЫЕ ИМПОРТЫ
# ==============================================================================
from array import array
import asyncio
import json
import logging
import math
import os
import random
import sqlite3
import tempfile
import urllib.request
import wave
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import aiohttp
import aiosqlite
import imageio_ffmpeg
from PIL import Image, ImageDraw, ImageFont

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
)


# ==============================================================================
# 3. КОНФИГУРАЦИЯ БОТА
# ==============================================================================
BOT_TOKEN: str = "9272929767:AAE0NH3pZ212NYqHYAo0t05SqSVkiruspag"
ADMIN_ID: int = 5341904332
CHANNEL_ID: str = "@carracegames"
CHANNEL_URL: str = f"https://t.me/{CHANNEL_ID.lstrip('@')}"

# Параметры ставок и экономики
MIN_BET: int = 15               # Минимальная ставка (Stars)
MAX_BET: int = 50               # Максимальная ставка (Stars)
MAX_CARS: int = 10              # Количество машин (1 машина = 1 игрок)
MIN_PARTICIPANTS: int = 3       # Минимум участников, иначе автовозврат Stars
COMMISSION_RATE: float = 0.20   # 20% остаётся на балансе бота
PRIZE_SPLITS: Tuple[float, float, float] = (0.50, 0.30, 0.20)  # Доли 80% фонда для топ-3

# Параметры расписания и видео (строго по МСК — UTC+3)
MSK_TZ = timezone(timedelta(hours=3))
BET_CLOSE_MINUTE: int = 55      # В XX:55 МСК ставки закрываются и стартует рендер видео
RACE_DURATION_SEC: int = 15     # Длительность видео гонки в секундах
RACE_FPS: int = 25              # Кадров в секунду (компактно, плавно и быстро рендерится)
RESULT_DELAY_SEC: int = 15      # Задержка таблицы после видео (без спойлера!)
DB_PATH: str = "race_bot.db"
FONT_CACHE_PATH: str = "race_font_bold.ttf"


def now_msk() -> datetime:
    """Возвращает текущее московское время (UTC+3), независимо от часового пояса сервера/телефона."""
    return datetime.now(MSK_TZ)


# Настройка логирования
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("CarRaceBot")


# ==============================================================================
# 4. МОДЕЛИ ДАННЫХ И СОСТОЯНИЯ FSM
# ==============================================================================
@dataclass
class RacerEntry:
    """Участник конкретного заезда."""

    car_number: int
    user_id: int
    username: str
    full_name: str
    stars: int
    charge_id: str = ""
    is_dummy: bool = False

    @property
    def display_handle(self) -> str:
        """Короткий идентификатор для видео и таблицы (@username или имя)."""
        if self.username:
            return f"@{self.username}"
        return self.full_name or f"Игрок_{self.car_number}"

    @property
    def display_name(self) -> str:
        """Отображаемое имя для столбца «Имя» в таблице результатов."""
        return self.full_name or self.username or f"Игрок #{self.car_number}"


class BetStates(StatesGroup):
    """Состояния ввода суммы ставки вручную (15–50 ⭐)."""

    waiting_amount = State()


# ==============================================================================
# 5. ПРЯМОЙ КЛИЕНТ TELEGRAM BOT API (Bot API 10.3 Rich Blocks + Buttons Inside)
# ==============================================================================
def rich_text_bold(text: str) -> Dict[str, Any]:
    """Жирный фрагмент RichText для InputRichMessage."""
    return {"type": "bold", "text": text}


def rich_text_italic(text: str) -> Dict[str, Any]:
    """Курсивный фрагмент RichText для InputRichMessage."""
    return {"type": "italic", "text": text}


def rich_p(*parts: Any) -> Dict[str, Any]:
    """Абзац (InputRichBlockParagraph). Принимает строки и RichText-объекты."""
    if len(parts) == 1:
        return {"type": "paragraph", "text": parts[0]}
    return {"type": "paragraph", "text": list(parts)}


def rich_btn(
    text: str,
    url: Optional[str] = None,
    callback_data: Optional[str] = None,
    style: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Кнопка ВНУТРИ сообщения (RichMessageButton, Bot API 10.3).
    style: 'primary' (синяя), 'success' (зелёная), 'danger' (красная) или None (тёмно-серая капсула).
    """
    btn: Dict[str, Any] = {"text": text}
    if style:
        btn["style"] = style
    if url:
        btn["url"] = url
    elif callback_data:
        btn["callback_data"] = callback_data
    return btn


def rich_button_row(buttons: List[Dict[str, Any]], align: str = "center") -> Dict[str, Any]:
    """Строка кнопок ВНУТРИ пузыря сообщения (InputRichBlockButtons, 1–8 кнопок в ряду)."""
    return {
        "type": "buttons",
        "align": align,
        "buttons": buttons,
    }


def rich_table(
    headers: List[str],
    rows: List[List[Any]],
    alignments: Optional[List[str]] = None,
    bordered: bool = True,
    compact: bool = False,
) -> Dict[str, Any]:
    """Нативная таблица с рамками (InputRichBlockTable, Bot API 10.2+)."""
    col_count = len(headers) if headers else (len(rows[0]) if rows else 0)
    aligns = alignments or ["left"] * col_count
    cells: List[List[Dict[str, Any]]] = []

    if headers:
        header_row = []
        for idx, h in enumerate(headers):
            header_row.append(
                {
                    "text": rich_text_bold(h),
                    "is_header": True,
                    "align": aligns[idx] if idx < len(aligns) else "left",
                    "valign": "middle",
                }
            )
        cells.append(header_row)

    for row in rows:
        cell_row = []
        for idx, val in enumerate(row):
            cell_row.append(
                {
                    "text": val,
                    "align": aligns[idx] if idx < len(aligns) else "left",
                    "valign": "middle",
                }
            )
        cells.append(cell_row)

    return {
        "type": "table",
        "cells": cells,
        "is_bordered": bordered,
        "is_compact": compact,
    }


class TelegramRawAPI:
    """
    Прямой клиент Telegram Bot API 10.3+:
      - sendRichMessage / editMessageText с rich_message.blocks:
          • нативные таблицы (InputRichBlockTable)
          • капсульные кнопки прямо ВНУТРИ сообщения (InputRichBlockButtons)
      - getAvailableGifts / sendGift (подарки Telegram со звёздного баланса бота)
      - refundStarPayment (автовозврат Stars)
    """

    def __init__(self, token: str) -> None:
        self.base_url = f"https://api.telegram.org/bot{token}"
        self._session: Optional[aiohttp.ClientSession] = None

    async def get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=45)
            self._session = aiohttp.ClientSession(timeout=timeout)
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    async def call(self, method: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Выполняет POST-запрос к методу Telegram Bot API."""
        session = await self.get_session()
        url = f"{self.base_url}/{method}"
        try:
            async with session.post(url, json=payload or {}) as resp:
                data = await resp.json(content_type=None)
                if not data.get("ok"):
                    desc = str(data.get("description", ""))
                    if "message is not modified" not in desc.lower():
                        logger.warning(f"Telegram API [{method}] error: {data}")
                return data
        except Exception as exc:
            logger.error(f"Telegram API [{method}] exception: {exc}")
            return {"ok": False, "description": str(exc)}

    async def send_rich_blocks(
        self,
        chat_id: Any,
        blocks: List[Dict[str, Any]],
        fallback_html: str,
        fallback_keyboard: Optional[List[List[Dict[str, Any]]]] = None,
    ) -> Dict[str, Any]:
        """
        Отправляет Rich-сообщение (таблицы + кнопки ВНУТРИ пузыря сообщения).
        Если клиент/сервер отклонит запрос, автоматически отправляет резервное HTML-сообщение.
        """
        payload: Dict[str, Any] = {
            "chat_id": chat_id,
            "rich_message": {
                "blocks": blocks,
            },
        }
        res = await self.call("sendRichMessage", payload)
        if res.get("ok"):
            return res

        logger.warning("sendRichMessage (blocks) не прошёл, использую резервный sendMessage.")
        fb_payload: Dict[str, Any] = {
            "chat_id": chat_id,
            "text": fallback_html,
            "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True},
        }
        if fallback_keyboard:
            fb_payload["reply_markup"] = {"inline_keyboard": fallback_keyboard}
        return await self.call("sendMessage", fb_payload)

    async def edit_rich_blocks(
        self,
        chat_id: Any,
        message_id: int,
        blocks: List[Dict[str, Any]],
        fallback_html: str,
        fallback_keyboard: Optional[List[List[Dict[str, Any]]]] = None,
    ) -> Dict[str, Any]:
        """
        Редактирует существующее Rich-сообщение на месте (с сохранением таблиц и внутренних кнопок).
        """
        payload: Dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "rich_message": {
                "blocks": blocks,
            },
        }
        res = await self.call("editMessageText", payload)
        if res.get("ok") or "message is not modified" in str(res.get("description", "")).lower():
            return res

        logger.warning("editMessageText (rich_message) не прошёл, использую резервный editMessageText.")
        fb_payload: Dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": fallback_html,
            "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True},
        }
        if fallback_keyboard is not None:
            fb_payload["reply_markup"] = {"inline_keyboard": fallback_keyboard}
        return await self.call("editMessageText", fb_payload)

    async def get_available_gifts(self) -> List[Dict[str, Any]]:
        """
        Запрашивает актуальный каталог подарков Telegram (getAvailableGifts).
        Возвращает доступные к отправке подарки, отсортированные от дорогих к дешёвым.
        """
        res = await self.call("getAvailableGifts")
        if not res.get("ok"):
            return []

        gifts_raw = res.get("result", {}).get("gifts", [])
        available: List[Dict[str, Any]] = []
        for gift in gifts_raw:
            # Пропускаем распроданные лимитированные подарки
            rem = gift.get("remaining_count")
            if rem is not None and rem <= 0:
                continue
            star_count = int(gift.get("star_count", 0))
            if star_count > 0 and gift.get("id"):
                available.append(gift)

        # Сначала обычные (нелимитированные) при равной цене, сортируем по убыванию цены
        available.sort(
            key=lambda g: (int(g["star_count"]), 1 if g.get("total_count") is None else 0),
            reverse=True,
        )
        return available

    async def send_gift(self, user_id: int, gift_id: str, text: str = "") -> Dict[str, Any]:
        """Отправляет подарок пользователю со звёздного баланса бота."""
        payload: Dict[str, Any] = {
            "user_id": user_id,
            "gift_id": gift_id,
        }
        if text:
            payload["text"] = text[:128]
        return await self.call("sendGift", payload)

    async def get_my_star_balance(self) -> Optional[int]:
        """Запрашивает текущий реальный баланс Telegram Stars самого бота (getMyStarBalance)."""
        res = await self.call("getMyStarBalance")
        if res.get("ok"):
            return int(res.get("result", {}).get("amount", 0))
        return None

    async def refund_star_payment(self, user_id: int, charge_id: str) -> Dict[str, Any]:
        """Возвращает пользователю конкретный платёж в Telegram Stars."""
        return await self.call(
            "refundStarPayment",
            {"user_id": user_id, "telegram_payment_charge_id": charge_id},
        )


# ==============================================================================
# 6. БАЗА ДАННЫХ (SQLite + aiosqlite)
# ==============================================================================
class Database:
    """Асинхронная обёртка над SQLite для хранения заездов, ставок и копилки игроков."""

    def __init__(self, path: str) -> None:
        self.path = path

    async def init(self) -> None:
        """Создаёт необходимые таблицы при первом запуске."""
        async with aiosqlite.connect(self.path) as conn:
            await conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    username TEXT NOT NULL DEFAULT '',
                    full_name TEXT NOT NULL DEFAULT '',
                    piggy_balance INTEGER NOT NULL DEFAULT 0,
                    total_bets INTEGER NOT NULL DEFAULT 0,
                    total_wins INTEGER NOT NULL DEFAULT 0,
                    gifts_received INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS races (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    status TEXT NOT NULL DEFAULT 'open',
                    announced INTEGER NOT NULL DEFAULT 0,
                    total_pool INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS bets (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    race_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    username TEXT NOT NULL DEFAULT '',
                    full_name TEXT NOT NULL DEFAULT '',
                    car_number INTEGER NOT NULL,
                    stars INTEGER NOT NULL,
                    charge_id TEXT NOT NULL DEFAULT '',
                    is_dummy INTEGER NOT NULL DEFAULT 0,
                    place INTEGER,
                    prize_stars INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(race_id, car_number),
                    UNIQUE(race_id, user_id)
                );
                """
            )
            await conn.commit()

    async def upsert_user(self, user_id: int, username: str, full_name: str) -> None:
        async with aiosqlite.connect(self.path) as conn:
            await conn.execute(
                """
                INSERT INTO users (user_id, username, full_name)
                VALUES (?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    username = excluded.username,
                    full_name = excluded.full_name
                """,
                (user_id, username, full_name),
            )
            await conn.commit()

    async def get_user(self, user_id: int) -> Dict[str, Any]:
        async with aiosqlite.connect(self.path) as conn:
            conn.row_factory = aiosqlite.Row
            cur = await conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
            row = await cur.fetchone()
            if row:
                return dict(row)
            await conn.execute("INSERT OR IGNORE INTO users (user_id) VALUES (?)", (user_id,))
            await conn.commit()
            return {
                "user_id": user_id,
                "username": "",
                "full_name": "",
                "piggy_balance": 0,
                "total_bets": 0,
                "total_wins": 0,
                "gifts_received": 0,
            }

    async def add_piggy_balance(
        self,
        user_id: int,
        stars: int,
        won: bool = False,
        gifts: int = 0,
    ) -> None:
        async with aiosqlite.connect(self.path) as conn:
            await conn.execute("INSERT OR IGNORE INTO users (user_id) VALUES (?)", (user_id,))
            await conn.execute(
                """
                UPDATE users
                SET piggy_balance = piggy_balance + ?,
                    total_wins = total_wins + ?,
                    gifts_received = gifts_received + ?
                WHERE user_id = ?
                """,
                (stars, 1 if won else 0, gifts, user_id),
            )
            await conn.commit()

    async def deduct_piggy_balance(self, user_id: int, stars_spent: int, gifts_sent: int) -> None:
        async with aiosqlite.connect(self.path) as conn:
            await conn.execute(
                """
                UPDATE users
                SET piggy_balance = MAX(0, piggy_balance - ?),
                    gifts_received = gifts_received + ?
                WHERE user_id = ?
                """,
                (stars_spent, gifts_sent, user_id),
            )
            await conn.commit()

    async def create_race(self) -> Dict[str, Any]:
        created_at = now_msk().isoformat()
        async with aiosqlite.connect(self.path) as conn:
            cur = await conn.execute(
                "INSERT INTO races (status, announced, total_pool, created_at) VALUES ('open', 0, 0, ?)",
                (created_at,),
            )
            await conn.commit()
            return {
                "id": cur.lastrowid,
                "status": "open",
                "announced": 0,
                "total_pool": 0,
                "created_at": created_at,
            }

    async def get_active_race(self) -> Optional[Dict[str, Any]]:
        async with aiosqlite.connect(self.path) as conn:
            conn.row_factory = aiosqlite.Row
            cur = await conn.execute(
                "SELECT * FROM races WHERE status IN ('open', 'locked') ORDER BY id DESC LIMIT 1"
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def mark_race_announced(self, race_id: int) -> None:
        async with aiosqlite.connect(self.path) as conn:
            await conn.execute("UPDATE races SET announced = 1 WHERE id = ?", (race_id,))
            await conn.commit()

    async def set_race_status(
        self,
        race_id: int,
        status: str,
        total_pool: Optional[int] = None,
    ) -> None:
        async with aiosqlite.connect(self.path) as conn:
            if total_pool is not None:
                await conn.execute(
                    "UPDATE races SET status = ?, total_pool = ? WHERE id = ?",
                    (status, total_pool, race_id),
                )
            else:
                await conn.execute("UPDATE races SET status = ? WHERE id = ?", (status, race_id))
            await conn.commit()

    async def is_car_taken(self, race_id: int, car_number: int) -> bool:
        async with aiosqlite.connect(self.path) as conn:
            cur = await conn.execute(
                "SELECT 1 FROM bets WHERE race_id = ? AND car_number = ? LIMIT 1",
                (race_id, car_number),
            )
            return (await cur.fetchone()) is not None

    async def has_user_bet_in_race(self, race_id: int, user_id: int) -> Optional[int]:
        async with aiosqlite.connect(self.path) as conn:
            cur = await conn.execute(
                "SELECT car_number FROM bets WHERE race_id = ? AND user_id = ? LIMIT 1",
                (race_id, user_id),
            )
            row = await cur.fetchone()
            return int(row[0]) if row else None

    async def add_bet(
        self,
        race_id: int,
        user_id: int,
        username: str,
        full_name: str,
        car_number: int,
        stars: int,
        charge_id: str,
        is_dummy: bool = False,
    ) -> bool:
        async with aiosqlite.connect(self.path) as conn:
            try:
                await conn.execute(
                    """
                    INSERT INTO bets (race_id, user_id, username, full_name, car_number, stars, charge_id, is_dummy)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (race_id, user_id, username, full_name, car_number, stars, charge_id, 1 if is_dummy else 0),
                )
                if not is_dummy:
                    await conn.execute(
                        """
                        INSERT INTO users (user_id, username, full_name, total_bets)
                        VALUES (?, ?, ?, 1)
                        ON CONFLICT(user_id) DO UPDATE SET
                            username = excluded.username,
                            full_name = excluded.full_name,
                            total_bets = total_bets + 1
                        """,
                        (user_id, username, full_name),
                    )
                await conn.commit()
                return True
            except sqlite3.IntegrityError:
                return False

    async def get_race_bets(self, race_id: int) -> List[RacerEntry]:
        async with aiosqlite.connect(self.path) as conn:
            conn.row_factory = aiosqlite.Row
            cur = await conn.execute(
                "SELECT * FROM bets WHERE race_id = ? ORDER BY car_number ASC",
                (race_id,),
            )
            rows = await cur.fetchall()
            return [
                RacerEntry(
                    car_number=int(r["car_number"]),
                    user_id=int(r["user_id"]),
                    username=str(r["username"] or ""),
                    full_name=str(r["full_name"] or ""),
                    stars=int(r["stars"]),
                    charge_id=str(r["charge_id"] or ""),
                    is_dummy=bool(r["is_dummy"]),
                )
                for r in rows
            ]

    async def save_race_results(self, race_id: int, placements: List[Tuple[int, int, int]]) -> None:
        async with aiosqlite.connect(self.path) as conn:
            await conn.executemany(
                "UPDATE bets SET place = ?, prize_stars = ? WHERE race_id = ? AND car_number = ?",
                [(place, prize, race_id, car_num) for car_num, place, prize in placements],
            )
            await conn.commit()

    async def get_stats_summary(self) -> Dict[str, int]:
        async with aiosqlite.connect(self.path) as conn:
            c1 = await conn.execute("SELECT COUNT(*) FROM races WHERE status = 'finished'")
            finished_races = int((await c1.fetchone())[0])

            c2 = await conn.execute("SELECT COUNT(*) FROM users WHERE user_id > 0")
            users_count = int((await c2.fetchone())[0])

            c3 = await conn.execute("SELECT COUNT(*), COALESCE(SUM(stars), 0) FROM bets WHERE is_dummy = 0")
            row3 = await c3.fetchone()
            return {
                "finished_races": finished_races,
                "users_count": users_count,
                "real_bets": int(row3[0]),
                "real_volume": int(row3[1]),
            }


# ==============================================================================
# 7. ГЕНЕРАТОР КОМПАКТНОЙ 15-СЕКУНДНОЙ ГОНКИ С КРУПНОЙ КАМЕРОЙ, ИНТРИГОЙ И ЗВУКОМ
# ==============================================================================
class RaceVideoGenerator:
    """
    Компактный (640×420) кинематографичный генератор 15-секундной гонки со звуком:
      • Крупный план: видно ~5–6 дорожек одновременно (2–3 сверху, лидер в фокусе, 2–3 снизу).
      • Плавная 2D follow-камера следит за лидером и по горизонтали (X), и по вертикали (Y) —
        при обгоне камера эффектно перелетает на полосу нового лидера!
      • Интрига до последнего метра: плотный пелотон, 4–6 смен лидера, турбо-рывки на
        финишной прямой, индикатор догоняющего соперника за кадром (▲/▼), линии скорости
        и вспышка фотофиниша.
      • Сверху в начале гонки табло с 3 красными кругами -> зелёный СТАРТ!
      • Синтезированный звук: сигналы старта, перегазовка, рёв мотора, свист обгона/турбо и фанфара.
    """

    WIDTH = 640
    HEIGHT = 420
    HUD_HEIGHT = 54
    VIEW_H = HEIGHT - HUD_HEIGHT          # 366 px видимой высоты трассы
    CURB_HEIGHT = 12                      # Верхний и нижний поребрики всей 10-полосной трассы
    LANE_H = 62                           # 366 / 62 ≈ 5.9 полос в кадре (3 сверху, лидер, 2 снизу)
    WORLD_H = CURB_HEIGHT * 2 + MAX_CARS * LANE_H  # 644 px полная высота всех 10 полос
    WORLD_START_X = 165.0
    WORLD_FINISH_X = 3680.0
    CAR_W = 84
    CAR_H = 34

    # Тайминг гонки (15.0 секунд)
    LIGHTS_ON_TIMES = (0.45, 1.25, 2.05)  # Загорание 1-го, 2-го и 3-го красного круга
    GO_TIME = 2.85                        # Зелёный сигнал и старт машин!

    CAR_PALETTE = [
        (239, 68, 68),    # #1 Красный
        (59, 130, 246),   # #2 Синий
        (34, 197, 94),    # #3 Зелёный
        (250, 204, 21),   # #4 Жёлтый
        (168, 85, 247),   # #5 Фиолетовый
        (249, 115, 22),   # #6 Оранжевый
        (6, 182, 212),    # #7 Бирюзовый
        (236, 72, 153),   # #8 Розовый
        (226, 232, 240),  # #9 Белый
        (132, 204, 22),   # #10 Лаймовый
    ]

    def __init__(self) -> None:
        self._font_path = self._resolve_cyrillic_font_path()
        self.font_bold_lg = self._make_font(17)
        self.font_bold_md = self._make_font(13)
        self.font_bold_sm = self._make_font(11)
        self.font_title = self._make_font(23)

    @staticmethod
    def _font_supports_cyrillic(font_path: str) -> bool:
        """Проверяет, что TTF-шрифт умеет рисовать кириллицу (а не квадратики .notdef)."""
        try:
            f = ImageFont.truetype(font_path, size=20)
            g1 = bytes(f.getmask("Г"))
            g2 = bytes(f.getmask("Ж"))
            g3 = bytes(f.getmask("Я"))
            return len(g1) > 0 and (g1 != g2) and (g2 != g3)
        except Exception:
            return False

    @classmethod
    def _resolve_cyrillic_font_path(cls) -> Optional[str]:
        """Ищет системный шрифт с кириллицей (Android/Termux/Linux/Windows/macOS) или скачивает 1 раз."""
        candidates = [
            FONT_CACHE_PATH,
            "/system/fonts/Roboto-Bold.ttf",
            "/system/fonts/NotoSans-Bold.ttf",
            "/system/fonts/DroidSans-Bold.ttf",
            "/data/data/com.termux/files/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
            "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
            "/usr/share/fonts/truetype/ubuntu/Ubuntu-B.ttf",
            "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
            "C:/Windows/Fonts/arialbd.ttf",
            "C:/Windows/Fonts/segoeuib.ttf",
            "C:/Windows/Fonts/calibrib.ttf",
            "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        ]
        for path in candidates:
            if os.path.exists(path) and cls._font_supports_cyrillic(path):
                logger.info(f"Выбран шрифт с кириллицей: {path}")
                return path

        mirrors = [
            "https://github.com/dejavu-fonts/dejavu-fonts/raw/master/ttf/DejaVuSans-Bold.ttf",
            "https://raw.githubusercontent.com/googlefonts/roboto/main/src/hinted/Roboto-Bold.ttf",
        ]
        for url in mirrors:
            try:
                logger.info(f"Скачиваю шрифт с поддержкой кириллицы: {url} ...")
                req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=15) as resp:
                    data = resp.read()
                with open(FONT_CACHE_PATH, "wb") as fh:
                    fh.write(data)
                if cls._font_supports_cyrillic(FONT_CACHE_PATH):
                    logger.info(f"Шрифт успешно сохранён в {FONT_CACHE_PATH}")
                    return FONT_CACHE_PATH
            except Exception as exc:
                logger.warning(f"Не удалось скачать шрифт {url}: {exc}")

        return None

    def _make_font(self, size: int) -> ImageFont.FreeTypeFont:
        if self._font_path:
            try:
                return ImageFont.truetype(self._font_path, size=size)
            except Exception:
                pass
        return ImageFont.load_default()

    @classmethod
    def _lane_center_world_y(cls, car_number: int) -> float:
        """Возвращает мировую Y-координату центра полосы машины (1..10)."""
        return cls.CURB_HEIGHT + (car_number - 0.5) * cls.LANE_H

    def _simulate_race(
        self,
        racers: List[RacerEntry],
        total_frames: int,
    ) -> Tuple[Dict[int, List[float]], Dict[int, List[bool]], List[RacerEntry], float, List[float]]:
        """
        Честная, но максимально напряжённая симуляция заезда:
          • Все машины имеют абсолютно равные шансы (случайная перестановка ролей).
          • До 78% дистанции работает динамический слипстрим — пелотон идёт плотно,
            лидер меняется 4–6 раз по ходу гонки.
          • На последних 2.5 секундах (финишная прямая) 3–4 случайных претендента
            включают турбо-рывок и решают исход на фотофинише в миллиметрах!
        Возвращает: (positions, boosts, ranking, winner_finish_sec, overtake_times_sec).
        """
        go_frame = int(self.GO_TIME * RACE_FPS)
        target_finish_frame = int(13.25 * RACE_FPS)
        race_frames = max(1, target_finish_frame - go_frame)
        track_dist = self.WORLD_FINISH_X - self.WORLD_START_X

        # Случайно назначаем каждому участнику характер прохождения дистанции (100% честно)
        shuffled_nums = [r.car_number for r in racers]
        random.shuffle(shuffled_nums)
        final_contenders = set(shuffled_nums[: min(4, len(shuffled_nums))])
        early_rockets = set(shuffled_nums[min(2, len(shuffled_nums) - 1) : min(5, len(shuffled_nums))])

        car_params: Dict[int, Dict[str, Any]] = {}
        for r in racers:
            cn = r.car_number
            # Финальный рывок на финишной прямой у случайных претендентов
            has_late_nitro = cn in final_contenders
            late_start = random.randint(int(race_frames * 0.74), int(race_frames * 0.85))
            late_len = random.randint(24, 42)
            car_params[cn] = {
                "base": random.uniform(0.96, 1.04),
                "freq1": random.uniform(2.6, 4.4),
                "phase1": random.uniform(0, math.tau),
                "freq2": random.uniform(5.2, 8.8),
                "phase2": random.uniform(0, math.tau),
                "mid_boost_start": random.randint(int(race_frames * 0.16), int(race_frames * 0.64)),
                "mid_boost_len": random.randint(18, 34),
                "mid_boost_power": random.uniform(0.32, 0.56),
                "has_late_nitro": has_late_nitro,
                "late_start": late_start,
                "late_len": late_len,
                "late_power": random.uniform(0.36, 0.64) if has_late_nitro else random.uniform(0.05, 0.25),
                "launch_kick": random.uniform(1.06, 1.20) if cn in early_rockets else random.uniform(0.88, 1.05),
                "sprint_finish": random.uniform(0.95, 1.18) if has_late_nitro else random.uniform(0.82, 0.98),
            }

        raw_trajs: Dict[int, List[float]] = {r.car_number: [0.0] * total_frames for r in racers}
        boosts: Dict[int, List[bool]] = {r.car_number: [False] * total_frames for r in racers}

        cur_vals = {r.car_number: 0.0 for r in racers}
        for f in range(go_frame, total_frames):
            rf = f - go_frame
            t = rf / float(race_frames)
            accel_ramp = min(1.0, rf / (0.65 * RACE_FPS))
            leader_val = max(cur_vals.values()) if cur_vals else 0.0

            for r in racers:
                cn = r.car_number
                p = car_params[cn]
                wave = (
                    0.26 * math.sin(t * p["freq1"] * math.pi + p["phase1"])
                    + 0.14 * math.cos(t * p["freq2"] * math.pi + p["phase2"])
                )

                mid_boost = p["mid_boost_start"] <= rf <= (p["mid_boost_start"] + p["mid_boost_len"])
                late_boost = p["has_late_nitro"] and (p["late_start"] <= rf <= (p["late_start"] + p["late_len"]))
                in_boost = mid_boost or late_boost
                boost_add = (p["mid_boost_power"] if mid_boost else 0.0) + (p["late_power"] if late_boost else 0.0)

                # Плотный слипстрим до 78% дистанции: держит борьбу напряжённой и порождает обгоны
                gap = max(0.0, leader_val - cur_vals[cn])
                if t < 0.78:
                    slipstream = min(0.36, gap * 0.011)
                else:
                    # На финишной прямой слипстрим ослабевает — решает чистый спурт и нитро!
                    slipstream = min(0.08, gap * 0.002)

                # Лёгкое «сопротивление воздуха» лидеру до 75%, чтобы его реально догоняли и обгоняли
                leader_drag = -0.11 if (t < 0.75 and gap < 1.5) else 0.0
                finish_mult = p["sprint_finish"] if t >= 0.78 else 1.0
                jitter = random.uniform(-0.07, 0.09)

                speed = max(0.34, (p["base"] + wave + boost_add + slipstream + leader_drag + jitter) * finish_mult)
                speed *= (0.25 + 0.75 * accel_ramp * p["launch_kick"])

                cur_vals[cn] += speed
                raw_trajs[cn][f] = cur_vals[cn]
                boosts[cn][f] = in_boost

        winner_raw_at_target = max(raw_trajs[r.car_number][target_finish_frame] for r in racers)
        scale = track_dist / max(1e-6, winner_raw_at_target)

        positions: Dict[int, List[float]] = {}
        finish_frame_map: Dict[int, float] = {}

        for r in racers:
            cn = r.car_number
            xs: List[float] = []
            exact_finish: Optional[float] = None
            for f in range(total_frames):
                if f < go_frame:
                    t_sec = f / float(RACE_FPS)
                    rev_shake = 1.6 * math.sin(f * 2.1) if (0.75 <= t_sec <= 1.08 or 1.65 <= t_sec <= 1.98) else 0.0
                    x_pos = self.WORLD_START_X + rev_shake
                else:
                    x_pos = self.WORLD_START_X + raw_trajs[cn][f] * scale
                    if exact_finish is None and x_pos >= self.WORLD_FINISH_X:
                        prev_x = xs[-1] if xs else self.WORLD_START_X
                        frac = (self.WORLD_FINISH_X - prev_x) / max(1e-6, (x_pos - prev_x))
                        exact_finish = (f - 1) + frac
                    if x_pos > self.WORLD_FINISH_X + 125:
                        x_pos = self.WORLD_FINISH_X + 125 + (x_pos - (self.WORLD_FINISH_X + 125)) * 0.14
                xs.append(x_pos)

            positions[cn] = xs
            if exact_finish is not None:
                finish_frame_map[cn] = exact_finish
            else:
                finish_frame_map[cn] = total_frames + (self.WORLD_FINISH_X - xs[-1])

        ranking = sorted(racers, key=lambda r: finish_frame_map[r.car_number])
        winner_finish_sec = min(RACE_DURATION_SEC - 1.1, finish_frame_map[ranking[0].car_number] / float(RACE_FPS))

        # Фиксируем моменты смены лидера (для звука обгона и всплывающего баннера «ОБГОН!»)
        overtake_times: List[float] = []
        prev_leader_car: Optional[int] = None
        last_overtake_sec = -10.0
        for f in range(go_frame + 12, int(winner_finish_sec * RACE_FPS)):
            lead_car = max(racers, key=lambda r: positions[r.car_number][f]).car_number
            t_sec = f / float(RACE_FPS)
            if prev_leader_car is not None and lead_car != prev_leader_car and (t_sec - last_overtake_sec) >= 0.75:
                overtake_times.append(t_sec)
                last_overtake_sec = t_sec
            prev_leader_car = lead_car

        return positions, boosts, ranking, winner_finish_sec, overtake_times

    def _synthesize_race_audio(
        self,
        wav_path: str,
        racers: List[RacerEntry],
        positions: Dict[int, List[float]],
        boosts: Dict[int, List[bool]],
        winner_finish_sec: float,
        overtake_times: List[float],
    ) -> None:
        """
        Генерирует 15-секундную звуковую дорожку (.wav, 22050 Hz, mono):
          • 3 сигнала светофора + яркий СТАРТ!
          • Перегазовка на решётке -> рёв мотора + переключения передач -> выкат.
          • Вжух-свист при обгоне (смене лидера) и визг турбины на нитро.
          • Победная фанфара на фотофинише.
        """
        sr = 22050
        total_frames = RACE_DURATION_SEC * RACE_FPS
        samples_per_frame = sr // RACE_FPS
        total_samples = total_frames * samples_per_frame

        leader_speeds: List[float] = []
        leader_boosts: List[bool] = []
        prev_lead_x = self.WORLD_START_X
        for f in range(total_frames):
            lead_r = max(racers, key=lambda r: positions[r.car_number][f])
            lx = positions[lead_r.car_number][f]
            spd = max(0.0, lx - prev_lead_x)
            prev_lead_x = lx
            leader_speeds.append(spd)
            leader_boosts.append(boosts[lead_r.car_number][f])

        buf = array("h", [0] * total_samples)
        eng_phase = 0.0
        whine_phase = 0.0
        lp_noise = 0.0
        twopi = math.tau
        fanfare_notes = (523.25, 659.25, 783.99, 1046.50)

        for idx in range(total_samples):
            t = idx / float(sr)
            f_idx = min(total_frames - 1, idx // samples_per_frame)
            sample = 0.0

            # 1. Мотор и газ
            if t < self.GO_TIME:
                rev = 0.0
                for blip_t in (0.90, 1.80):
                    dt_b = abs(t - blip_t)
                    if dt_b < 0.22:
                        rev = max(rev, math.cos((dt_b / 0.22) * (math.pi * 0.5)))
                eng_freq = 56.0 + 66.0 * rev
                eng_amp = 0.14 + 0.14 * rev
            elif t < winner_finish_sec:
                race_t = t - self.GO_TIME
                norm_spd = min(1.5, leader_speeds[f_idx] / 13.5)
                gear_cycle = (race_t % 2.1) / 2.1
                boost_bonus = 40.0 if leader_boosts[f_idx] else 0.0
                # На финишной прямой мотор звучит выше и напряжённее!
                tension = 22.0 if t > (winner_finish_sec - 2.6) else 0.0
                eng_freq = 86.0 + 50.0 * norm_spd + 28.0 * gear_cycle + boost_bonus + tension
                eng_amp = 0.21 + (0.06 if leader_boosts[f_idx] else 0.0)
            else:
                after_t = t - winner_finish_sec
                fade = max(0.0, 1.0 - after_t / 1.4)
                eng_freq = 122.0 * fade + 45.0
                eng_amp = 0.18 * fade

            eng_phase += twopi * eng_freq / sr
            if eng_phase > twopi:
                eng_phase -= twopi
            engine_wave = (
                0.52 * math.sin(eng_phase)
                + 0.30 * math.sin(2.0 * eng_phase)
                + 0.18 * math.sin(3.0 * eng_phase)
            )
            white = random.uniform(-1.0, 1.0)
            lp_noise = lp_noise * 0.85 + white * 0.15
            sample += engine_wave * eng_amp + lp_noise * (eng_amp * 0.32)

            # 2. Свист турбины (нитро)
            if self.GO_TIME <= t < winner_finish_sec and leader_boosts[f_idx]:
                whine_phase += twopi * 610.0 / sr
                if whine_phase > twopi:
                    whine_phase -= twopi
                sample += 0.09 * math.sin(whine_phase)

            # 3. Звук обгона (короткий свистящий «вжух!»)
            for ot in overtake_times:
                dt_o = t - ot
                if 0.0 <= dt_o < 0.26:
                    env = math.sin((dt_o / 0.26) * math.pi)
                    sweep_f = 340.0 + 520.0 * (dt_o / 0.26)
                    sample += 0.16 * env * math.sin(twopi * sweep_f * dt_o)

            # 4. Стартовое табло (3 красных круга -> зелёный СТАРТ)
            for bt in self.LIGHTS_ON_TIMES:
                dt = t - bt
                if 0.0 <= dt < 0.22:
                    env = min(1.0, dt / 0.015) * min(1.0, (0.22 - dt) / 0.03)
                    sample += 0.34 * env * (math.sin(twopi * 523.25 * dt) + 0.3 * math.sin(twopi * 1046.5 * dt))

            dt_go = t - self.GO_TIME
            if 0.0 <= dt_go < 0.50:
                env = min(1.0, dt_go / 0.012) * math.exp(-dt_go * 4.0)
                sample += 0.42 * env * (
                    math.sin(twopi * 1046.5 * dt_go)
                    + 0.45 * math.sin(twopi * 783.99 * dt_go)
                )

            # 5. Финишная победная фанфара
            dt_fin = t - winner_finish_sec
            if 0.0 <= dt_fin < 1.20:
                note_idx = min(len(fanfare_notes) - 1, int(dt_fin / 0.13))
                note_t = dt_fin - note_idx * 0.13
                freq = fanfare_notes[note_idx]
                decay = 3.0 if note_idx == len(fanfare_notes) - 1 else 7.5
                env = min(1.0, note_t / 0.01) * math.exp(-note_t * decay)
                sample += 0.30 * env * (math.sin(twopi * freq * note_t) + 0.25 * math.sin(twopi * freq * 2.0 * note_t))

            clamped = max(-0.95, min(0.95, sample))
            buf[idx] = int(clamped * 32767)

        with wave.open(wav_path, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(buf.tobytes())

    def _draw_viewport_track(
        self,
        draw: ImageDraw.ImageDraw,
        cam_x: float,
        cam_y: float,
        leader_car_num: int,
        elapsed_sec: float,
        frame_idx: int,
        high_speed: bool,
    ) -> None:
        """
        Рисует приближенный участок трассы в координатах viewport (WIDTH × VIEW_H).
        В кадре видно ~5–6 полос (2–3 сверху, подсвеченная полоса лидера и 2–3 снизу).
        """
        # 1. Полосы асфальта (только попадающие в текущую камеру cam_y)
        for i in range(MAX_CARS):
            wy0 = self.CURB_HEIGHT + i * self.LANE_H
            wy1 = wy0 + self.LANE_H
            sy0 = int(wy0 - cam_y)
            sy1 = int(wy1 - cam_y)
            if sy1 < 0 or sy0 > self.VIEW_H:
                continue

            is_leader_lane = (i + 1 == leader_car_num) and (elapsed_sec >= self.GO_TIME)
            if is_leader_lane:
                # Лёгкая подсветка дорожки текущего лидера
                asphalt = (36, 46, 66)
            else:
                asphalt = (29, 35, 47) if i % 2 == 0 else (23, 28, 39)

            draw.rectangle([0, max(0, sy0), self.WIDTH, min(self.VIEW_H, sy1)], fill=asphalt)

            # Крупный полупрозрачный номер дорожки на асфальте каждые 320px
            lane_tag = f"#{i + 1}"
            mark_step = 320
            first_mark = int(cam_x // mark_step) * mark_step
            for wx in range(first_mark, int(cam_x + self.WIDTH + mark_step), mark_step):
                if wx <= self.WORLD_START_X + 60 or wx >= self.WORLD_FINISH_X - 60:
                    continue
                msx = int(wx - cam_x)
                draw.text((msx, sy0 + self.LANE_H // 2 - 9), lane_tag, fill=(44, 54, 72), font=self.font_bold_lg)

            # Бегущий пунктир разделителя полос
            if i > 0 and 0 <= sy0 <= self.VIEW_H:
                dash_step = 56
                offset = int(cam_x) % dash_step
                for sx in range(-offset, self.WIDTH + dash_step, dash_step):
                    draw.line([(sx, sy0), (sx + 26, sy0)], fill=(71, 85, 105), width=2)

            # Золотистая кромка у дорожки лидера
            if is_leader_lane:
                lead_col = self.CAR_PALETTE[leader_car_num - 1]
                if 0 <= sy0 <= self.VIEW_H:
                    draw.line([(0, sy0 + 1), (self.WIDTH, sy0 + 1)], fill=lead_col, width=1)
                if 0 <= sy1 <= self.VIEW_H:
                    draw.line([(0, sy1 - 1), (self.WIDTH, sy1 - 1)], fill=lead_col, width=1)

        # 2. Верхний и нижний красно-белые поребрики (видны только когда камера у 1-й или 10-й полосы)
        stripe_w = 28
        curb_offset = int(cam_x) % (stripe_w * 2)
        top_y0, top_y1 = int(-cam_y), int(self.CURB_HEIGHT - cam_y)
        bot_y0, bot_y1 = int(self.WORLD_H - self.CURB_HEIGHT - cam_y), int(self.WORLD_H - cam_y)

        for sx in range(-curb_offset, self.WIDTH + stripe_w * 2, stripe_w):
            world_idx = int((sx + cam_x) // stripe_w)
            col = (220, 38, 38) if world_idx % 2 == 0 else (241, 245, 249)
            if top_y1 > 0 and top_y0 < self.VIEW_H:
                draw.rectangle([sx, max(0, top_y0), sx + stripe_w, min(self.VIEW_H, top_y1)], fill=col)
            if bot_y1 > 0 and bot_y0 < self.VIEW_H:
                draw.rectangle([sx, max(0, bot_y0), sx + stripe_w, min(self.VIEW_H, bot_y1)], fill=col)

        # 3. Линии дистанции (100м .. 900м)
        total_dist = self.WORLD_FINISH_X - self.WORLD_START_X
        for step in range(1, 10):
            wx = self.WORLD_START_X + total_dist * (step / 10.0)
            sx = int(wx - cam_x)
            if -35 <= sx <= self.WIDTH + 35:
                draw.line([(sx, 0), (sx, self.VIEW_H)], fill=(51, 65, 85), width=2)
                rem_m = (10 - step) * 100
                dist_label = f"{rem_m}м до финиша" if rem_m <= 300 else f"{step * 100}м"
                col_txt = (251, 191, 36) if rem_m <= 200 else (100, 116, 139)
                draw.text((sx + 5, 6), dist_label, fill=col_txt, font=self.font_bold_sm)

        # 4. Стартовая решётка
        start_sx = int(self.WORLD_START_X - cam_x)
        if -12 <= start_sx <= self.WIDTH + 12:
            draw.line([(start_sx, 0), (start_sx, self.VIEW_H)], fill=(226, 232, 240), width=4)

        # 5. Клетчатый финиш
        fin_sx = int(self.WORLD_FINISH_X - cam_x)
        if -40 <= fin_sx <= self.WIDTH + 40:
            cell = 12
            for r_idx, fy in enumerate(range(0, self.VIEW_H, cell)):
                for c_idx in range(3):
                    fx = fin_sx + c_idx * cell
                    c = (248, 250, 252) if (r_idx + c_idx) % 2 == 0 else (15, 23, 42)
                    draw.rectangle([fx, fy, fx + cell, min(fy + cell, self.VIEW_H)], fill=c)

        # 6. Кинематографичные линии скорости (усиливаются на высокой скорости / турбо)
        if elapsed_sec >= self.GO_TIME:
            line_count = 14 if high_speed else 6
            for k in range(line_count):
                ly = ((k * 59 + frame_idx * 17) % (self.VIEW_H - 12)) + 6
                lx = self.WIDTH - ((frame_idx * (38 if high_speed else 24) + k * 97) % (self.WIDTH + 90))
                llen = 42 if high_speed else 22
                lcol = (148, 163, 184) if high_speed else (58, 70, 92)
                draw.line([(lx, ly), (lx + llen, ly)], fill=lcol, width=1)

    def _draw_start_gantry(self, draw: ImageDraw.ImageDraw, elapsed_sec: float) -> None:
        """
        Рисует сверху реалистичное стартовое табло с 3 кругами внутри viewport:
          • По очереди загораются 3 красных круга -> затем зелёный СТАРТ!
          • После 3.45с плавно уезжает вверх за пределы кадра.
        """
        if elapsed_sec > 4.05:
            return

        slide_offset = 0
        if elapsed_sec > 3.45:
            progress = (elapsed_sec - 3.45) / 0.55
            slide_offset = -int(progress * 96)

        box_w, box_h = 216, 66
        bx0 = (self.WIDTH - box_w) // 2
        by0 = 12 + slide_offset
        bx1 = bx0 + box_w
        by1 = by0 + box_h

        # Крепления к верхней границе viewport (строгая защита от y1 < y0)
        if by0 + 4 > 0:
            draw.rectangle([bx0 + 30, 0, bx0 + 38, by0 + 4], fill=(51, 65, 85))
            draw.rectangle([bx1 - 38, 0, bx1 - 30, by0 + 4], fill=(51, 65, 85))

        draw.rounded_rectangle(
            [bx0, by0, bx1, by1],
            radius=13,
            fill=(15, 23, 42),
            outline=(100, 116, 139),
            width=2,
        )

        is_go = elapsed_sec >= self.GO_TIME
        lit_reds = sum(1 for t_on in self.LIGHTS_ON_TIMES if elapsed_sec >= t_on)

        cy = by0 + box_h // 2
        radius = 19
        for idx in range(3):
            cx = bx0 + 44 + idx * 64
            draw.ellipse([cx - radius - 3, cy - radius - 3, cx + radius + 3, cy + radius + 3], fill=(9, 13, 22))
            if is_go:
                draw.ellipse([cx - radius, cy - radius, cx + radius, cy + radius], fill=(34, 197, 94), outline=(187, 247, 208), width=2)
                draw.ellipse([cx - 8, cy - 10, cx + 2, cy - 2], fill=(220, 252, 231))
            elif idx < lit_reds:
                draw.ellipse([cx - radius, cy - radius, cx + radius, cy + radius], fill=(239, 68, 68), outline=(254, 202, 202), width=2)
                draw.ellipse([cx - 8, cy - 10, cx + 2, cy - 2], fill=(254, 226, 226))
            else:
                draw.ellipse([cx - radius, cy - radius, cx + radius, cy + radius], fill=(55, 24, 28), outline=(71, 85, 105), width=1)

        if is_go and elapsed_sec < 3.60:
            go_txt = "СТАРТ!"
            gb = draw.textbbox((0, 0), go_txt, font=self.font_title)
            gw, gh = gb[2] - gb[0], gb[3] - gb[1]
            gx = (self.WIDTH - gw) // 2
            gy = by1 + 8
            draw.rounded_rectangle([gx - 14, gy - 4, gx + gw + 14, gy + gh + 8], radius=8, fill=(15, 23, 42), outline=(34, 197, 94), width=2)
            draw.text((gx, gy), go_txt, fill=(74, 222, 128), font=self.font_title)

    def _draw_car(
        self,
        draw: ImageDraw.ImageDraw,
        screen_nose_x: float,
        screen_center_y: float,
        car_number: int,
        label: str,
        is_boosting: bool,
        is_leader: bool,
        frame_idx: int,
    ) -> None:
        """Рисует крупный детализированный гоночный болид с пламенем турбо и бейджем @username."""
        if (
            screen_nose_x < -190
            or screen_nose_x > self.WIDTH + 200
            or screen_center_y < -40
            or screen_center_y > self.VIEW_H + 40
        ):
            return

        color = self.CAR_PALETTE[car_number - 1]
        dark_color = tuple(max(0, c - 70) for c in color)
        light_color = tuple(min(255, c + 70) for c in color)

        cx = int(screen_nose_x)
        cy = int(screen_center_y)
        x1 = cx
        x0 = x1 - self.CAR_W
        y0 = cy - self.CAR_H // 2
        y1 = cy + self.CAR_H // 2

        # Пламя турбо-ускорения
        if is_boosting:
            flame_len = 22 + (frame_idx % 3) * 8
            draw.polygon([(x0, cy - 8), (x0 - flame_len, cy), (x0, cy + 8)], fill=(249, 115, 22))
            draw.polygon([(x0, cy - 4), (x0 - int(flame_len * 0.6), cy), (x0, cy + 4)], fill=(254, 240, 138))

        # Мягкая тень под болидом
        draw.rounded_rectangle([x0 + 4, y0 + 5, x1 + 4, y1 + 5], radius=9, fill=(9, 13, 22))

        # Широкие гоночные шины
        wcol = (12, 15, 22)
        draw.rounded_rectangle([x0 + 9, y0 - 4, x0 + 25, y0 + 3], radius=2, fill=wcol)
        draw.rounded_rectangle([x0 + 9, y1 - 3, x0 + 25, y1 + 4], radius=2, fill=wcol)
        draw.rounded_rectangle([x1 - 26, y0 - 4, x1 - 10, y0 + 3], radius=2, fill=wcol)
        draw.rounded_rectangle([x1 - 26, y1 - 3, x1 - 10, y1 + 4], radius=2, fill=wcol)

        # Заднее антикрыло
        draw.rounded_rectangle([x0 - 3, y0 + 1, x0 + 7, y1 - 1], radius=2, fill=dark_color, outline=light_color, width=1)

        # Основной аэродинамический корпус
        outline_col = (250, 204, 21) if is_leader else light_color
        outline_w = 2 if is_leader else 1
        draw.rounded_rectangle([x0 + 4, y0 + 1, x1, y1 - 1], radius=11, fill=color, outline=outline_col, width=outline_w)

        # Гоночная полоса по центру
        draw.rectangle([x0 + 10, cy - 2, x1 - 7, cy + 2], fill=light_color)

        # Кабина пилота + шлем
        draw.rounded_rectangle([x0 + 32, y0 + 6, x1 - 14, y1 - 6], radius=6, fill=(15, 23, 42), outline=(100, 116, 139), width=1)
        draw.ellipse([x0 + 40, cy - 5, x0 + 51, cy + 5], fill=(248, 250, 252))

        # Фары спереди
        draw.ellipse([x1 - 6, y0 + 5, x1 - 1, y0 + 10], fill=(254, 249, 195))
        draw.ellipse([x1 - 6, y1 - 10, x1 - 1, y1 - 5], fill=(254, 249, 195))

        # Номер машины на капоте
        num_s = str(car_number)
        nb = draw.textbbox((0, 0), num_s, font=self.font_bold_md)
        nw, nh = nb[2] - nb[0], nb[3] - nb[1]
        num_col = (15, 23, 42) if car_number in (4, 9, 10) else (255, 255, 255)
        draw.text((x0 + 19 - nw // 2, cy - nh // 2 - 2), num_s, fill=num_col, font=self.font_bold_md)

        # Плашка с @username (+ метка 1ST у лидера)
        prefix = "★ " if is_leader else ""
        tag = f"{prefix}{label[:14]}"
        tb = draw.textbbox((0, 0), tag, font=self.font_bold_sm)
        tw, th = tb[2] - tb[0], tb[3] - tb[1]
        pad_x = 6

        if x0 - tw - pad_x * 2 - 12 >= 6:
            bx1 = x0 - 10
            bx0 = bx1 - tw - pad_x * 2
        else:
            bx0 = x1 + 10
            bx1 = bx0 + tw + pad_x * 2

        by0 = cy - th // 2 - 4
        by1 = cy + th // 2 + 4
        tag_outline = (250, 204, 21) if is_leader else color
        draw.rounded_rectangle([bx0, by0, bx1, by1], radius=6, fill=(15, 23, 42), outline=tag_outline, width=2 if is_leader else 1)
        draw.text((bx0 + pad_x, by0 + 2), tag, fill=(254, 240, 138) if is_leader else (248, 250, 252), font=self.font_bold_sm)

    def generate_video(
        self,
        race_id: int,
        racers: List[RacerEntry],
        output_path: str,
    ) -> List[RacerEntry]:
        """
        Рендерит компактный 15-секундный MP4 со звуком, стартовым светофором,
        крупной 2D follow-камерой (3 полосы сверху, лидер, 2 снизу) и напряжённой борьбой.
        """
        total_frames = RACE_DURATION_SEC * RACE_FPS
        positions, boosts, ranking, winner_finish_sec, overtake_times = self._simulate_race(racers, total_frames)

        tmp_wav = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
        wav_path = tmp_wav.name
        tmp_wav.close()
        self._synthesize_race_audio(wav_path, racers, positions, boosts, winner_finish_sec, overtake_times)

        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
        cmd = [
            ffmpeg_exe,
            "-y",
            "-loglevel", "error",
            "-f", "rawvideo",
            "-vcodec", "rawvideo",
            "-s", f"{self.WIDTH}x{self.HEIGHT}",
            "-pix_fmt", "rgb24",
            "-r", str(RACE_FPS),
            "-i", "-",
            "-i", wav_path,
            "-c:v", "libx264",
            "-pix_fmt", "yuv420p",
            "-preset", "fast",
            "-crf", "24",
            "-c:a", "aac",
            "-b:a", "96k",
            "-shortest",
            "-movflags", "+faststart",
            output_path,
        ]

        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
        assert proc.stdin is not None and proc.stderr is not None

        confetti = [
            (
                random.randint(40, self.WIDTH - 40),
                random.randint(40, self.HEIGHT - 40),
                random.choice(self.CAR_PALETTE),
                random.randint(4, 8),
            )
            for _ in range(48)
        ]

        finish_frame = int(winner_finish_sec * RACE_FPS)
        podium_start_frame = int((winner_finish_sec + 0.42) * RACE_FPS)
        max_cam_x = max(0.0, self.WORLD_FINISH_X + 185.0 - self.WIDTH)
        max_cam_y = max(0.0, float(self.WORLD_H - self.VIEW_H))

        # Стартуем камеру по центру решётки (видны средние полосы)
        cam_x = 0.0
        cam_y = max_cam_y * 0.50

        prev_leader_car: Optional[int] = None
        overtake_banner_until = -1.0
        overtake_banner_text = ""

        try:
            for f in range(total_frames):
                elapsed_sec = f / float(RACE_FPS)
                ordered_now = sorted(racers, key=lambda r: positions[r.car_number][f], reverse=True)
                leader = ordered_now[0]
                runner_up = ordered_now[1] if len(ordered_now) > 1 else None
                leader_x = positions[leader.car_number][f]
                leader_y = self._lane_center_world_y(leader.car_number)
                leader_boosting = boosts[leader.car_number][f]

                # Фиксируем смену лидера для баннера «⚡ ОБГОН!»
                if elapsed_sec >= self.GO_TIME + 0.55 and f < finish_frame:
                    if prev_leader_car is not None and leader.car_number != prev_leader_car:
                        overtake_banner_until = elapsed_sec + 1.05
                        overtake_banner_text = f"⚡ ОБГОН! Новый лидер: #{leader.car_number} {leader.display_handle}"
                    prev_leader_car = leader.car_number

                # 2D Follow-камера: следит за лидером по X и по Y (~3 полосы сверху, 2 снизу!)
                if elapsed_sec < self.GO_TIME:
                    target_cam_x = 0.0
                    target_cam_y = max_cam_y * 0.50
                else:
                    target_cam_x = max(0.0, min(max_cam_x, leader_x - self.WIDTH * 0.68))
                    # Помещаем лидера на ~56% высоты viewport -> сверху ~3 полосы, снизу ~2 полосы
                    target_cam_y = max(0.0, min(max_cam_y, leader_y - self.VIEW_H * 0.56))

                cam_x += (target_cam_x - cam_x) * 0.16
                cam_y += (target_cam_y - cam_y) * 0.11

                # Лёгкая динамическая тряска камеры на старте и при турбо-ускорении
                shake_x = 0.0
                shake_y = 0.0
                if (self.GO_TIME <= elapsed_sec < self.GO_TIME + 0.35) or (leader_boosting and f < finish_frame):
                    shake_x = random.uniform(-1.5, 1.5)
                    shake_y = random.uniform(-1.2, 1.2)

                draw_cam_x = cam_x + shake_x
                draw_cam_y = max(0.0, min(max_cam_y, cam_y + shake_y))

                progress_ratio = max(0.0, min(1.0, (leader_x - self.WORLD_START_X) / (self.WORLD_FINISH_X - self.WORLD_START_X)))
                is_final_stretch = (progress_ratio >= 0.78) and (f < finish_frame)

                # --- РЕНДЕР VIEWPORT ТРАССЫ (отдельный слой -> 100% без залезания на HUD) ---
                vp = Image.new("RGB", (self.WIDTH, self.VIEW_H), (15, 23, 42))
                vp_draw = ImageDraw.Draw(vp)

                self._draw_viewport_track(
                    draw=vp_draw,
                    cam_x=draw_cam_x,
                    cam_y=draw_cam_y,
                    leader_car_num=leader.car_number,
                    elapsed_sec=elapsed_sec,
                    frame_idx=f,
                    high_speed=leader_boosting or is_final_stretch,
                )

                # Рисуем машины в координатах viewport
                for r in racers:
                    sx = positions[r.car_number][f] - draw_cam_x
                    sy = self._lane_center_world_y(r.car_number) - draw_cam_y
                    self._draw_car(
                        draw=vp_draw,
                        screen_nose_x=sx,
                        screen_center_y=sy,
                        car_number=r.car_number,
                        label=r.display_handle,
                        is_boosting=boosts[r.car_number][f],
                        is_leader=(r.car_number == leader.car_number and elapsed_sec >= self.GO_TIME),
                        frame_idx=f,
                    )

                # Индикатор ближайшего преследователя (2-е место), если он сейчас за кадром сверху/снизу!
                if runner_up and elapsed_sec >= self.GO_TIME + 0.4 and f < podium_start_frame:
                    ru_sy = self._lane_center_world_y(runner_up.car_number) - draw_cam_y
                    gap_m = max(1, int((leader_x - positions[runner_up.car_number][f]) / 3.5))
                    if ru_sy < 8 or ru_sy > self.VIEW_H - 8:
                        arrow = "▲" if ru_sy < 8 else "▼"
                        badge_txt = f"{arrow} 2-й: #{runner_up.car_number} {runner_up.display_handle[:11]} (-{gap_m}м)"
                        bb = vp_draw.textbbox((0, 0), badge_txt, font=self.font_bold_sm)
                        bw, bh = bb[2] - bb[0], bb[3] - bb[1]
                        bx0 = self.WIDTH - bw - 22
                        by0 = 8 if ru_sy < 8 else self.VIEW_H - bh - 16
                        ru_col = self.CAR_PALETTE[runner_up.car_number - 1]
                        vp_draw.rounded_rectangle([bx0, by0, bx0 + bw + 14, by0 + bh + 8], radius=7, fill=(15, 23, 42), outline=ru_col, width=2)
                        vp_draw.text((bx0 + 7, by0 + 3), badge_txt, fill=(248, 250, 252), font=self.font_bold_sm)

                # Стартовое табло с 3 красными кругами сверху viewport
                self._draw_start_gantry(vp_draw, elapsed_sec)

                # Всплывающий баннер «⚡ ОБГОН!» или «🔥 ФИНИШНАЯ ПРЯМАЯ!»
                if elapsed_sec <= overtake_banner_until and f < finish_frame:
                    ob = vp_draw.textbbox((0, 0), overtake_banner_text, font=self.font_bold_md)
                    ow, oh = ob[2] - ob[0], ob[3] - ob[1]
                    ox = 12
                    oy = self.VIEW_H - oh - 18
                    vp_draw.rounded_rectangle([ox, oy, ox + ow + 18, oy + oh + 10], radius=8, fill=(15, 23, 42), outline=(250, 204, 21), width=2)
                    vp_draw.text((ox + 9, oy + 4), overtake_banner_text, fill=(254, 240, 138), font=self.font_bold_md)
                elif is_final_stretch:
                    fin_txt = "🔥 ФИНИШНАЯ ПРЯМАЯ!"
                    fb = vp_draw.textbbox((0, 0), fin_txt, font=self.font_bold_md)
                    fw, fh = fb[2] - fb[0], fb[3] - fb[1]
                    fx = 12
                    fy = self.VIEW_H - fh - 18
                    pulse_col = (239, 68, 68) if (f // 4) % 2 == 0 else (250, 204, 21)
                    vp_draw.rounded_rectangle([fx, fy, fx + fw + 18, fy + fh + 10], radius=8, fill=(15, 23, 42), outline=pulse_col, width=2)
                    vp_draw.text((fx + 9, fy + 4), fin_txt, fill=(254, 226, 226), font=self.font_bold_md)

                # Короткая вспышка фотофиниша при пересечении линии
                if finish_frame <= f <= finish_frame + 2:
                    vp_draw.rectangle([0, 0, self.WIDTH - 1, self.VIEW_H - 1], outline=(254, 249, 195), width=6)

                # --- СОБИРАЕМ ИТОГОВЫЙ КАДР (HUD сверху + viewport снизу) ---
                frame = Image.new("RGB", (self.WIDTH, self.HEIGHT), (15, 23, 42))
                frame.paste(vp, (0, self.HUD_HEIGHT))
                draw = ImageDraw.Draw(frame)

                # Верхняя панель HUD
                draw.rectangle([0, 0, self.WIDTH, self.HUD_HEIGHT], fill=(15, 23, 42))
                draw.line([(0, self.HUD_HEIGHT - 1), (self.WIDTH, self.HUD_HEIGHT - 1)], fill=(51, 65, 85), width=2)
                draw.text((12, 8), f"ГОНКА #{race_id}", fill=(248, 250, 252), font=self.font_bold_lg)

                race_clock = max(0.0, elapsed_sec - self.GO_TIME)
                draw.text((132, 11), f"{race_clock:04.1f}с", fill=(148, 163, 184), font=self.font_bold_md)

                # Живая плашка лидера справа в HUD
                lead_col = self.CAR_PALETTE[leader.car_number - 1]
                lead_txt = f"1-Й: #{leader.car_number} {leader.display_handle}"
                lb = draw.textbbox((0, 0), lead_txt, font=self.font_bold_md)
                lw = lb[2] - lb[0]
                draw.rounded_rectangle(
                    [self.WIDTH - lw - 26, 6, self.WIDTH - 10, 30],
                    radius=7,
                    fill=(30, 41, 59),
                    outline=lead_col,
                    width=2,
                )
                draw.text((self.WIDTH - lw - 18, 10), lead_txt, fill=(248, 250, 252), font=self.font_bold_md)

                # Мини-радар всей дистанции (все 10 машин) внизу HUD
                bar_x0, bar_x1, bar_y = 12, self.WIDTH - 12, 42
                draw.rounded_rectangle([bar_x0, bar_y - 3, bar_x1, bar_y + 3], radius=3, fill=(30, 41, 59))
                span = self.WORLD_FINISH_X - self.WORLD_START_X
                for r in racers:
                    prog = max(0.0, min(1.0, (positions[r.car_number][f] - self.WORLD_START_X) / span))
                    dx = int(bar_x0 + prog * (bar_x1 - bar_x0))
                    cc = self.CAR_PALETTE[r.car_number - 1]
                    rad = 5 if r.car_number == leader.car_number else 3
                    draw.ellipse([dx - rad, bar_y - rad, dx + rad, bar_y + rad], fill=cc)

                # Финишный баннер подиума с конфетти
                if f >= podium_start_frame:
                    for cx_c, cy_c, ccol, csz in confetti:
                        cy_anim = (cy_c + (f - podium_start_frame) * 3) % self.HEIGHT
                        draw.rectangle([cx_c, cy_anim, cx_c + csz, cy_anim + csz], fill=ccol)

                    box_w, box_h = 420, 182
                    bx0 = (self.WIDTH - box_w) // 2
                    by0 = (self.HEIGHT - box_h) // 2 + 12
                    draw.rounded_rectangle(
                        [bx0, by0, bx0 + box_w, by0 + box_h],
                        radius=14,
                        fill=(15, 23, 42),
                        outline=(56, 189, 248),
                        width=3,
                    )
                    head = f"ФИНИШ ГОНКИ #{race_id}!"
                    hb = draw.textbbox((0, 0), head, font=self.font_title)
                    draw.text(
                        (bx0 + (box_w - (hb[2] - hb[0])) // 2, by0 + 14),
                        head,
                        fill=(250, 204, 21),
                        font=self.font_title,
                    )

                    medals = [
                        ("1 МЕСТО:", (250, 204, 21)),
                        ("2 МЕСТО:", (203, 213, 225)),
                        ("3 МЕСТО:", (251, 146, 60)),
                    ]
                    for idx, (m_label, m_col) in enumerate(medals):
                        if idx < len(ranking):
                            w = ranking[idx]
                            line = f"{m_label}  #{w.car_number}  {w.display_handle}"
                            draw.text((bx0 + 34, by0 + 64 + idx * 34), line, fill=m_col, font=self.font_bold_lg)

                proc.stdin.write(frame.tobytes())

            proc.stdin.close()
            err_bytes = proc.stderr.read()
            ret = proc.wait()
            if ret != 0:
                raise RuntimeError(f"FFmpeg завершился с кодом {ret}: {err_bytes.decode(errors='ignore')}")
        except Exception:
            proc.kill()
            raise
        finally:
            if os.path.exists(wav_path):
                try:
                    os.remove(wav_path)
                except OSError:
                    pass

        return ranking


# ==============================================================================
# 8. ГЛОБАЛЬНЫЕ ОБЪЕКТЫ И ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ
# ==============================================================================
bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher(storage=MemoryStorage())
router = Router()
dp.include_router(router)

raw_api = TelegramRawAPI(BOT_TOKEN)
db = Database(DB_PATH)
video_gen = RaceVideoGenerator()

BOT_USERNAME: str = ""
RACE_EXECUTION_LOCK = asyncio.Lock()

# Хранилище предрендеренного видео (чтобы отрендерить в XX:55, а выложить ровно в XX:00)
PRERENDERED_STATE: Dict[str, Any] = {
    "race_id": None,
    "video_path": None,
    "ranking": None,
    "racers": None,
}


def sanitize_md_cell(text: str) -> str:
    """Очищает ячейку Markdown-таблицы от спецсимволов, ломающих разметку."""
    cleaned = text.replace("|", "/").replace("\n", " ").replace("\r", " ").replace("`", "").strip()
    return cleaned or "-"


def minutes_until_close() -> int:
    """Сколько минут осталось до закрытия ставок текущего часа по МСК (XX:55 МСК)."""
    now = now_msk()
    if now.minute < BET_CLOSE_MINUTE:
        return BET_CLOSE_MINUTE - now.minute
    return 0


def build_channel_bet_button_row(race_id: int) -> Dict[str, Any]:
    """Синяя капсульная кнопка ВНУТРИ сообщения в канале @cars_race_1 -> переход в бота."""
    return rich_button_row(
        [
            rich_btn(
                text="🏎 Поставить на машину (15–50 ⭐)",
                url=f"https://t.me/{BOT_USERNAME}?start=bet_{race_id}",
                style="primary",
            )
        ],
        align="center",
    )


def build_channel_bet_fallback_kb(race_id: int) -> List[List[Dict[str, Any]]]:
    """Резервная кнопка под сообщением (на случай недоступности sendRichMessage)."""
    return [
        [
            {
                "text": "🏎 Поставить на машину (15–50 ⭐)",
                "url": f"https://t.me/{BOT_USERNAME}?start=bet_{race_id}",
                "style": "primary",
            }
        ]
    ]


# ==============================================================================
# 9. ВЫДАЧА ПОДАРКОВ (sendGift) И КОПИЛКА
# ==============================================================================
async def send_gifts_for_amount(
    user_id: int,
    target_stars: int,
    gift_caption: str,
) -> Tuple[int, int, int]:
    """
    Жадно подбирает подарки через getAvailableGifts на сумму <= target_stars
    и отправляет их пользователю через sendGift.

    Возвращает кортеж: (gifts_sent_count, stars_spent_on_gifts, remainder_stars).
    """
    if target_stars <= 0:
        return 0, 0, 0

    gifts = await raw_api.get_available_gifts()
    if not gifts:
        logger.warning("Каталог getAvailableGifts пуст — вся сумма уйдёт в копилку.")
        return 0, 0, target_stars

    remaining = target_stars
    gifts_sent = 0
    stars_spent = 0

    # Пытаемся набрать сумму самыми крупными доступными подарками
    for gift in gifts:
        cost = int(gift["star_count"])
        gift_id = str(gift["id"])

        while remaining >= cost:
            res = await raw_api.send_gift(user_id=user_id, gift_id=gift_id, text=gift_caption)
            if res.get("ok"):
                gifts_sent += 1
                stars_spent += cost
                remaining -= cost
                await asyncio.sleep(0.30)  # Небольшая пауза во избежание flood-limit
            else:
                err_desc = str(res.get("description", ""))
                err_low = err_desc.lower()
                retry_after = res.get("parameters", {}).get("retry_after")
                if retry_after:
                    await asyncio.sleep(int(retry_after) + 1)
                    continue

                logger.warning(f"Не удалось отправить подарок {gift_id} ({cost}⭐) юзеру {user_id}: {err_desc}")
                if "not enough" in err_low or "balance" in err_low or "blocked" in err_low or "user not found" in err_low:
                    # Уведомляем админа, а звёзды безопасно сохраняются в копилке игрока
                    try:
                        await bot.send_message(
                            ADMIN_ID,
                            f"⚠️ <b>Не удалось выдать подарок ({cost}⭐) игроку <code>{user_id}</code></b>\n"
                            f"Причина Telegram API: <code>{err_desc}</code>\n"
                            f"Остаток <b>{remaining} ⭐</b> сохранён игроку в копилку.",
                        )
                    except Exception:
                        pass
                    return gifts_sent, stars_spent, remaining
                break

    return gifts_sent, stars_spent, remaining


async def distribute_race_prizes(
    race_id: int,
    ranking: List[RacerEntry],
    is_test_race: bool = False,
) -> Dict[int, str]:
    """
    Рассчитывает призовой фонд (80% банка -> 50% / 30% / 20% для топ-3),
    автоматически выдаёт подарки Telegram через sendGift, остаток < 15 ⭐
    зачисляет в копилку игрока и отправляет победителю личное уведомление.
    """
    total_pool = sum(r.stars for r in ranking)
    prize_pool = int(total_pool * (1.0 - COMMISSION_RATE))

    prize_labels: Dict[int, str] = {}
    placements_to_save: List[Tuple[int, int, int]] = []

    for idx, racer in enumerate(ranking):
        place = idx + 1
        if place > len(PRIZE_SPLITS):
            prize_labels[racer.car_number] = "—"
            placements_to_save.append((racer.car_number, place, 0))
            continue

        share_stars = int(round(prize_pool * PRIZE_SPLITS[idx]))
        placements_to_save.append((racer.car_number, place, share_stars))

        if is_test_race or racer.is_dummy:
            prize_labels[racer.car_number] = f"🎁 ~{share_stars} ⭐ (тест)"
            continue

        gifts_sent, spent, remainder = await send_gifts_for_amount(
            user_id=racer.user_id,
            target_stars=share_stars,
            gift_caption=f"🏆 {place} место в Гонке #{race_id} ({CHANNEL_ID})!",
        )
        await db.add_piggy_balance(
            user_id=racer.user_id,
            stars=remainder,
            won=True,
            gifts=gifts_sent,
        )

        parts: List[str] = []
        if gifts_sent > 0:
            parts.append(f"🎁 {gifts_sent} под. ({spent}⭐)")
        if remainder > 0:
            parts.append(f"🐷 +{remainder}⭐")
        prize_labels[racer.car_number] = " + ".join(parts) if parts else f"{share_stars} ⭐"

        # Личное уведомление победителю (с кнопкой внутри сообщения)
        try:
            dm_blocks = [
                rich_p(rich_text_bold(f"🏆 Поздравляем! Вы заняли {place} место в Гонке #{race_id}!")),
                rich_table(
                    headers=["Показатель", "Значение"],
                    rows=[
                        ["Машина", f"#{racer.car_number}"],
                        ["Ваш выигрыш", f"{share_stars} ⭐"],
                        ["Подарки Telegram", f"{gifts_sent} шт. ({spent} ⭐)"],
                        ["В копилку", f"+{remainder} ⭐"],
                    ],
                    compact=True,
                ),
                rich_p(rich_text_italic("Накопите 15 ⭐ в копилке, чтобы обменять их на дополнительный подарок!")),
                rich_button_row(
                    [rich_btn("🐷 Открыть копилку", callback_data="open_piggy", style="success")],
                    align="center",
                ),
            ]
            dm_html = (
                f"🏆 <b>Поздравляем! Вы заняли {place} место в Гонке #{race_id}!</b>\n\n"
                f"🏎 Ваша машина: <b>#{racer.car_number}</b>\n"
                f"💰 Ваш выигрыш: <b>{share_stars} ⭐</b>\n"
                f"🎁 Отправлено подарков Telegram: <b>{gifts_sent} шт.</b> (на {spent} ⭐)\n"
                f"🐷 В копилку зачислено: <b>+{remainder} ⭐</b>"
            )
            await raw_api.send_rich_blocks(
                chat_id=racer.user_id,
                blocks=dm_blocks,
                fallback_html=dm_html,
                fallback_keyboard=[[{"text": "🐷 Открыть копилку", "callback_data": "open_piggy", "style": "success"}]],
            )
        except Exception as exc:
            logger.warning(f"Не удалось уведомить победителя {racer.user_id}: {exc}")

    await db.save_race_results(race_id, placements_to_save)
    await db.set_race_status(race_id, "finished", total_pool=total_pool)
    return prize_labels


# ==============================================================================
# 10. ПУБЛИКАЦИЯ В КАНАЛ @cars_race_1 (АНОНС, ВИДЕО СО ЗВУКОМ, ТАБЛИЦА + КНОПКА ВНУТРИ)
# ==============================================================================
async def announce_open_race(race_id: int) -> None:
    """Публикует в @cars_race_1 Rich-пост об открытии ставок с таблицей и кнопкой ВНУТРИ сообщения."""
    now = now_msk()
    next_hour = (now.hour + 1) % 24
    close_at = f"{now.hour:02d}:{BET_CLOSE_MINUTE:02d} МСК"
    start_at = f"{next_hour:02d}:00 МСК"

    blocks = [
        rich_p(rich_text_bold(f"🏁 ОТКРЫТ НАБОР НА ГОНКУ #{race_id}!")),
        rich_table(
            headers=["Параметр", "Условия заезда"],
            rows=[
                ["Машины", f"{MAX_CARS} слотов (1 машина = 1 игрок)"],
                ["Ставка", f"любая сумма от {MIN_BET} до {MAX_BET} ⭐"],
                ["Призовой фонд", "80% банка подарками (50% / 30% / 20%)"],
                ["Закрытие ставок", close_at],
                ["Старт гонки", start_at],
            ],
            compact=True,
        ),
        build_channel_bet_button_row(race_id),
    ]

    fallback_html = (
        f"🏁 <b>ОТКРЫТ НАБОР НА ГОНКУ #{race_id}!</b>\n\n"
        f"🏎 На трассе <b>{MAX_CARS} машин</b> — успей занять свободный номер!\n"
        f"⭐ Ставка: от <b>{MIN_BET} до {MAX_BET} Stars</b>.\n"
        f"🏆 Топ-3 делят 80% банка подарками Telegram (50% / 30% / 20%).\n"
        f"⏱ Приём ставок до <b>{close_at}</b>, старт — в <b>{start_at}</b>!"
    )

    res = await raw_api.send_rich_blocks(
        chat_id=CHANNEL_ID,
        blocks=blocks,
        fallback_html=fallback_html,
        fallback_keyboard=build_channel_bet_fallback_kb(race_id),
    )
    if res.get("ok"):
        await db.mark_race_announced(race_id)
        logger.info(f"Анонс гонки #{race_id} опубликован в {CHANNEL_ID} (по МСК).")
    else:
        logger.error(f"Не удалось опубликовать анонс в {CHANNEL_ID}. Проверьте, что бот — админ канала!")


def build_results_rich_blocks_and_fallback(
    race_id: int,
    ranking: List[RacerEntry],
    prize_labels: Dict[int, str],
    total_pool: int,
    next_race_id: int,
    is_test: bool = False,
) -> Tuple[List[Dict[str, Any]], str]:
    """
    Формирует:
      1) Rich-блоки (заголовок + нативная таблица с рамками + синяя кнопка ВНУТРИ сообщения!)
      2) Резервный HTML на случай ошибки API.
    """
    title_prefix = "🧪 ТЕСТОВАЯ " if is_test else ""
    prize_pool = int(total_pool * (1.0 - COMMISSION_RATE))

    table_rows: List[List[Any]] = []
    html_lines = [
        f"🏁 <b>{title_prefix}ГОНКА #{race_id} — ИТОГИ</b>",
        f"💰 Банк: <b>{total_pool} ⭐</b> | Призовой фонд: <b>{prize_pool} ⭐</b>\n",
    ]

    medals = {1: "🥇 1", 2: "🥈 2", 3: "🥉 3"}
    for idx, r in enumerate(ranking):
        place = idx + 1
        place_str = medals.get(place, str(place))
        name_cell = sanitize_md_cell(r.display_name)
        handle_cell = sanitize_md_cell(r.display_handle)
        prize_cell = sanitize_md_cell(prize_labels.get(r.car_number, "—"))

        table_rows.append([
            rich_text_bold(place_str) if place <= 3 else place_str,
            name_cell,
            handle_cell,
            prize_cell,
        ])
        html_lines.append(f"{place_str}. <b>#{r.car_number}</b> {name_cell} ({handle_cell}) — {prize_cell}")

    blocks = [
        rich_p(rich_text_bold(f"🏁 {title_prefix}ГОНКА #{race_id} — ИТОГИ")),
        rich_p(
            "Общий банк: ",
            rich_text_bold(f"{total_pool} ⭐"),
            "  |  Призовой фонд: ",
            rich_text_bold(f"{prize_pool} ⭐"),
        ),
        rich_table(
            headers=["Место", "Имя", "Юзернейм", "Приз"],
            rows=table_rows,
            alignments=["center", "left", "left", "left"],
            bordered=True,
            compact=True,
        ),
        build_channel_bet_button_row(next_race_id),
    ]

    return blocks, "\n".join(html_lines)


async def publish_race_and_finish(
    race_id: int,
    video_path: str,
    ranking: List[RacerEntry],
    next_race_id: int,
    is_test: bool = False,
) -> None:
    """
    Публикует в канал:
      1) Компактное 15-секундное видео СО ЗВУКОМ (send_video, чтобы в Telegram играли звуки!)
      2) Ждёт 15 секунд (чтобы зрители посмотрели гонку без спойлера)
      3) Выдаёт подарки топ-3 и отправляет нативную таблицу + синюю кнопку ВНУТРИ сообщения.
    """
    total_pool = sum(r.stars for r in ranking)
    prefix = "🧪 ТЕСТОВАЯ " if is_test else ""

    # 1. Отправляем компактное видео со звуком в @cars_race_1
    try:
        caption = (
            f"🏁 <b>{prefix}ГОНКА #{race_id} СТАРТОВАЛА!</b>\n"
            f"🔊 <i>Включите звук!</i> | 🏎 Машин: <b>{len(ranking)}</b> | 💰 Банк: <b>{total_pool} ⭐</b>\n"
            f"⏳ <i>Таблица результатов и выдача призов появятся через {RESULT_DELAY_SEC} секунд...</i>"
        )
        await bot.send_video(
            chat_id=CHANNEL_ID,
            video=FSInputFile(video_path),
            caption=caption,
            width=RaceVideoGenerator.WIDTH,
            height=RaceVideoGenerator.HEIGHT,
            duration=RACE_DURATION_SEC,
            supports_streaming=True,
        )
        logger.info(f"Видео гонки #{race_id} (со звуком) отправлено в {CHANNEL_ID}.")
    except Exception as exc:
        logger.error(f"Ошибка отправки видео в {CHANNEL_ID}: {exc}")
    finally:
        if os.path.exists(video_path):
            try:
                os.remove(video_path)
            except OSError:
                pass

    # 2. Выдерживаем паузу 15 секунд без спойлера
    await asyncio.sleep(RESULT_DELAY_SEC)

    # 3. Распределяем призы (sendGift + копилка)
    prize_labels = await distribute_race_prizes(race_id, ranking, is_test_race=is_test)

    # 4. Отправляем нативную таблицу + кнопку ВНУТРИ пузыря сообщения
    blocks, fallback_html = build_results_rich_blocks_and_fallback(
        race_id=race_id,
        ranking=ranking,
        prize_labels=prize_labels,
        total_pool=total_pool,
        next_race_id=next_race_id,
        is_test=is_test,
    )
    await raw_api.send_rich_blocks(
        chat_id=CHANNEL_ID,
        blocks=blocks,
        fallback_html=fallback_html,
        fallback_keyboard=build_channel_bet_fallback_kb(next_race_id),
    )
    logger.info(f"Таблица результатов гонки #{race_id} с внутренней кнопкой опубликована в {CHANNEL_ID}.")


async def cancel_race_with_refunds(race_id: int, racers: List[RacerEntry]) -> None:
    """Отменяет заезд (< 3 участников) и автоматически возвращает все Telegram Stars."""
    await db.set_race_status(race_id, "cancelled")
    refunded_count = 0

    for r in racers:
        if r.is_dummy or not r.charge_id:
            continue
        res = await raw_api.refund_star_payment(r.user_id, r.charge_id)
        if res.get("ok"):
            refunded_count += 1
            try:
                await bot.send_message(
                    r.user_id,
                    f"🔄 <b>Гонка #{race_id} отменена</b> (набралось меньше {MIN_PARTICIPANTS} участников).\n"
                    f"Ваша ставка <b>{r.stars} ⭐</b> автоматически возвращена на ваш баланс Telegram Stars!",
                )
            except Exception:
                pass
        else:
            # Если возврат не прошёл, сохраняем звёзды в копилку, чтобы игрок ничего не потерял
            await db.add_piggy_balance(r.user_id, r.stars)
            logger.error(f"Ошибка возврата {r.stars}⭐ юзеру {r.user_id} — зачислено в копилку.")

    logger.info(f"Гонка #{race_id} отменена. Возвращено платежей: {refunded_count}.")


# ==============================================================================
# 11. ПОЧАСОВОЙ ПЛАНИРОВЩИК ПО МСК (XX:55 МСК ЗАКРЫТИЕ + РЕНДЕР, XX:00 МСК СТАРТ)
# ==============================================================================
async def hourly_scheduler_loop() -> None:
    """
    Фоновый планировщик строго по московскому времени (UTC+3):
      • XX:55 МСК — закрывает ставки текущего заезда:
          - если < 3 участников -> отменяет и возвращает Stars;
          - если >= 3 участников -> заранее рендерит 15-секундное видео со звуком.
      • XX:00 МСК — публикует видео, таблицу с кнопкой внутри, выдаёт призы и открывает новый заезд.
    """
    logger.info(f"Почасовой планировщик запущен (текущее время МСК: {now_msk().strftime('%H:%M:%S')}).")
    last_published_hour_key: Optional[str] = None

    while True:
        try:
            now = now_msk()
            hour_key = now.strftime("%Y-%m-%d-%H")

            async with RACE_EXECUTION_LOCK:
                race = await db.get_active_race()

                if race is None:
                    if now.minute < BET_CLOSE_MINUTE:
                        race = await db.create_race()
                        await announce_open_race(race["id"])

                elif race["status"] == "open":
                    if not race["announced"]:
                        await announce_open_race(race["id"])

                    created_dt = datetime.fromisoformat(race["created_at"])
                    if created_dt.tzinfo is None:
                        created_dt = created_dt.replace(tzinfo=MSK_TZ)
                    age_minutes = (now - created_dt).total_seconds() / 60.0

                    if now.minute >= BET_CLOSE_MINUTE and age_minutes >= 4.0:
                        race_id = race["id"]
                        racers = await db.get_race_bets(race_id)

                        if len(racers) < MIN_PARTICIPANTS:
                            await cancel_race_with_refunds(race_id, racers)
                            await raw_api.send_rich_blocks(
                                chat_id=CHANNEL_ID,
                                blocks=[
                                    rich_p(rich_text_bold(f"⏳ Гонка #{race_id} перенесена на следующий час (МСК)")),
                                    rich_p(
                                        f"Набралось участников: {len(racers)}/{MIN_PARTICIPANTS}. "
                                        "Все сделанные ставки автоматически возвращены в Telegram Stars!"
                                    ),
                                ],
                                fallback_html=(
                                    f"⏳ <b>Гонка #{race_id} перенесена на следующий час</b>\n"
                                    f"Набралось участников: <b>{len(racers)}/{MIN_PARTICIPANTS}</b>.\n"
                                    f"Все сделанные ставки автоматически возвращены в Telegram Stars!"
                                ),
                            )
                        else:
                            await db.set_race_status(race_id, "locked")
                            logger.info(f"Ставки на гонку #{race_id} закрыты в {now.strftime('%H:%M')} МСК ({len(racers)} уч.). Рендер...")

                            tmp = tempfile.NamedTemporaryFile(suffix=".mp4", delete=False)
                            video_path = tmp.name
                            tmp.close()

                            ranking = await asyncio.to_thread(
                                video_gen.generate_video, race_id, racers, video_path
                            )
                            PRERENDERED_STATE["race_id"] = race_id
                            PRERENDERED_STATE["video_path"] = video_path
                            PRERENDERED_STATE["ranking"] = ranking
                            PRERENDERED_STATE["racers"] = racers
                            logger.info(f"Видео для гонки #{race_id} готово к публикации в XX:00 МСК!")

                elif race["status"] == "locked" and now.minute == 0 and last_published_hour_key != hour_key:
                    last_published_hour_key = hour_key
                    race_id = race["id"]

                    if PRERENDERED_STATE["race_id"] == race_id and PRERENDERED_STATE["video_path"]:
                        video_path = PRERENDERED_STATE["video_path"]
                        ranking = PRERENDERED_STATE["ranking"]
                    else:
                        # Если бот перезапускался между XX:55 и XX:00 — дорендериваем сейчас
                        racers = await db.get_race_bets(race_id)
                        tmp = tempfile.NamedTemporaryFile(suffix=".mp4", delete=False)
                        video_path = tmp.name
                        tmp.close()
                        ranking = await asyncio.to_thread(
                            video_gen.generate_video, race_id, racers, video_path
                        )

                    # Очищаем буфер предрендера
                    PRERENDERED_STATE.update(
                        {"race_id": None, "video_path": None, "ranking": None, "racers": None}
                    )

                    # Сразу создаём новый заезд для следующего часа (чтобы кнопка под таблицей вела на него)
                    next_race = await db.create_race()
                    await publish_race_and_finish(
                        race_id=race_id,
                        video_path=video_path,
                        ranking=ranking,
                        next_race_id=next_race["id"],
                        is_test=False,
                    )
                    # Отдельно отмечаем новый заезд анонсированным (кнопка уже есть под таблицей)
                    await db.mark_race_announced(next_race["id"])

        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.exception(f"Ошибка в цикле планировщика: {exc}")

        await asyncio.sleep(5)


# ==============================================================================
# 12. ИНТЕРФЕЙС ПОЛЬЗОВАТЕЛЯ В БОТЕ (КНОПКИ ВНУТРИ СООБЩЕНИЯ + ТАБЛИЦЫ)
# ==============================================================================
async def build_main_menu_content(
    user_id: int,
) -> Tuple[List[Dict[str, Any]], str, List[List[Dict[str, Any]]]]:
    """
    Формирует Rich-блоки (таблица статуса + кнопки выбора 10 машин ВНУТРИ сообщения),
    а также резервные HTML + клавиатуру.
    """
    race = await db.get_active_race()
    user = await db.get_user(user_id)
    msk_str = now_msk().strftime("%H:%M МСК")

    if race is None:
        blocks = [
            rich_p(rich_text_bold("🏁 Car Race — Почасовые гонки на Telegram Stars!")),
            rich_p("⏳ Новый заезд откроется ровно в начале следующего часа по МСК."),
            rich_table(
                headers=["Инфо", "Значение"],
                rows=[
                    ["Время (МСК)", msk_str],
                    ["Канал", CHANNEL_ID],
                    ["Ваша копилка", f"{user['piggy_balance']} ⭐"],
                ],
                compact=True,
            ),
            rich_button_row(
                [
                    rich_btn("🔄 Обновить", callback_data="refresh_menu", style="primary"),
                    rich_btn(f"🐷 Копилка ({user['piggy_balance']}⭐)", callback_data="open_piggy"),
                    rich_btn("📖 Правила", callback_data="open_rules"),
                ]
            ),
        ]
        fb_html = (
            "🏁 <b>Car Race — Почасовые гонки на Telegram Stars!</b>\n\n"
            f"🕒 Сейчас: <b>{msk_str}</b>\n"
            "⏳ Новый заезд откроется в начале следующего часа.\n"
            f"🐷 Ваша копилка: <b>{user['piggy_balance']} ⭐</b>"
        )
        fb_kb = [
            [{"text": "🔄 Обновить", "callback_data": "refresh_menu", "style": "primary"}],
            [
                {"text": f"🐷 Копилка ({user['piggy_balance']}⭐)", "callback_data": "open_piggy"},
                {"text": "📖 Правила", "callback_data": "open_rules"},
            ],
        ]
        return blocks, fb_html, fb_kb

    race_id = race["id"]
    bets = await db.get_race_bets(race_id)
    bets_by_car = {b.car_number: b for b in bets}
    total_pool = sum(b.stars for b in bets)
    prize_pool = int(total_pool * (1.0 - COMMISSION_RATE))
    user_car = next((b.car_number for b in bets if b.user_id == user_id), None)

    if race["status"] == "locked":
        status_str = "🔒 Закрыто (старт в XX:00 МСК)"
    else:
        status_str = f"🟢 Открыто (~{minutes_until_close()} мин до XX:{BET_CLOSE_MINUTE:02d} МСК)"

    info_rows: List[List[Any]] = [
        ["Статус", status_str],
        ["Участники", f"{len(bets)} / {MAX_CARS} (мин. {MIN_PARTICIPANTS})"],
        ["Банк / Призы", f"{total_pool} ⭐ / {prize_pool} ⭐"],
        ["Ваша копилка", f"{user['piggy_balance']} ⭐"],
    ]
    if user_car:
        info_rows.append(["Ваша машина", rich_text_bold(f"#{user_car}")])

    blocks: List[Dict[str, Any]] = [
        rich_p(rich_text_bold(f"🏎 ГОНКА #{race_id}"), f"  •  {msk_str}"),
        rich_table(headers=["Показатель", "Значение"], rows=info_rows, compact=True),
        rich_p(rich_text_bold(f"👇 Выберите свободную машину (ставка {MIN_BET}–{MAX_BET} ⭐):")),
    ]

    # 10 машин в 5 рядах кнопок ВНУТРИ сообщения (2 кнопки в ряду)
    fb_kb: List[List[Dict[str, Any]]] = []
    for row_start in range(1, MAX_CARS + 1, 2):
        rich_row_btns: List[Dict[str, Any]] = []
        fb_row_btns: List[Dict[str, Any]] = []
        for car_num in (row_start, row_start + 1):
            if car_num in bets_by_car:
                b = bets_by_car[car_num]
                short_name = b.display_handle[:10]
                label = f"🔴 #{car_num} {short_name} ({b.stars}⭐)"
                rich_row_btns.append(rich_btn(label, callback_data=f"taken_{car_num}"))
                fb_row_btns.append({"text": label, "callback_data": f"taken_{car_num}"})
            else:
                label = f"🟢 Машина #{car_num}"
                st = "primary" if race["status"] == "open" else None
                rich_row_btns.append(rich_btn(label, callback_data=f"pick_car_{race_id}_{car_num}", style=st))
                fb_btn: Dict[str, Any] = {"text": label, "callback_data": f"pick_car_{race_id}_{car_num}"}
                if st:
                    fb_btn["style"] = st
                fb_row_btns.append(fb_btn)
        blocks.append(rich_button_row(rich_row_btns, align="center"))
        fb_kb.append(fb_row_btns)

    # Нижний ряд навигации ВНУТРИ сообщения
    blocks.append(
        rich_button_row(
            [
                rich_btn(f"🐷 Копилка ({user['piggy_balance']}⭐)", callback_data="open_piggy", style="success"),
                rich_btn("🔄 Обновить", callback_data="refresh_menu"),
                rich_btn("📖 Правила", callback_data="open_rules"),
            ],
            align="center",
        )
    )
    fb_kb.append(
        [
            {"text": f"🐷 Копилка ({user['piggy_balance']}⭐)", "callback_data": "open_piggy", "style": "success"},
            {"text": "🔄 Обновить", "callback_data": "refresh_menu"},
            {"text": "📖 Правила", "callback_data": "open_rules"},
        ]
    )

    fb_html = (
        f"🏎 <b>ГОНКА #{race_id}</b> | {msk_str}\n"
        f"{status_str}\n"
        f"👥 Участников: <b>{len(bets)}/{MAX_CARS}</b> | 💰 Банк: <b>{total_pool} ⭐</b>\n"
        f"🐷 Копилка: <b>{user['piggy_balance']} ⭐</b>"
    )
    return blocks, fb_html, fb_kb


@router.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject, state: FSMContext) -> None:
    """Обработка /start (в том числе перехода по кнопке из канала)."""
    await state.clear()
    u = message.from_user
    if u:
        await db.upsert_user(u.id, u.username or "", u.full_name or "")
        blocks, fb_html, fb_kb = await build_main_menu_content(u.id)
        await raw_api.send_rich_blocks(
            chat_id=message.chat.id,
            blocks=blocks,
            fallback_html=fb_html,
            fallback_keyboard=fb_kb,
        )


@router.callback_query(F.data == "refresh_menu")
async def cb_refresh_menu(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    blocks, fb_html, fb_kb = await build_main_menu_content(callback.from_user.id)
    if callback.message:
        await raw_api.edit_rich_blocks(
            chat_id=callback.message.chat.id,
            message_id=callback.message.message_id,
            blocks=blocks,
            fallback_html=fb_html,
            fallback_keyboard=fb_kb,
        )
    await callback.answer("Обновлено!")


@router.callback_query(F.data.startswith("taken_"))
async def cb_car_taken(callback: CallbackQuery) -> None:
    car_num = callback.data.split("_")[1]
    await callback.answer(f"Машина #{car_num} уже занята другим игроком! Выберите зелёную 🟢.", show_alert=True)


@router.callback_query(F.data.startswith("pick_car_"))
async def cb_pick_car(callback: CallbackQuery, state: FSMContext) -> None:
    """Игрок выбрал свободную машину — предлагаем ввести сумму от 15 до 50 ⭐."""
    parts = callback.data.split("_")
    race_id = int(parts[2])
    car_num = int(parts[3])
    user_id = callback.from_user.id

    race = await db.get_active_race()
    if not race or race["id"] != race_id or race["status"] != "open":
        await callback.answer("Приём ставок на этот заезд уже закрыт!", show_alert=True)
        return

    existing_car = await db.has_user_bet_in_race(race_id, user_id)
    if existing_car is not None:
        await callback.answer(
            f"Вы уже участвуете в этом заезде на машине #{existing_car}!",
            show_alert=True,
        )
        return

    if await db.is_car_taken(race_id, car_num):
        await callback.answer("Эту машину только что успели занять! Выберите другую.", show_alert=True)
        return

    await state.set_state(BetStates.waiting_amount)
    await state.update_data(race_id=race_id, car_number=car_num)

    blocks = [
        rich_p(rich_text_bold(f"🏎 Вы выбрали Машину #{car_num}"), f" (Гонка #{race_id})"),
        rich_p(
            "⭐ Введите любую сумму ставки числом от ",
            rich_text_bold(f"{MIN_BET} до {MAX_BET}"),
            " или нажмите быструю кнопку ниже:",
        ),
        rich_button_row(
            [
                rich_btn("⭐ 15", callback_data=f"quick_bet_{race_id}_{car_num}_15", style="primary"),
                rich_btn("⭐ 25", callback_data=f"quick_bet_{race_id}_{car_num}_25", style="primary"),
                rich_btn("⭐ 35", callback_data=f"quick_bet_{race_id}_{car_num}_35", style="primary"),
                rich_btn("⭐ 50", callback_data=f"quick_bet_{race_id}_{car_num}_50", style="primary"),
            ],
            align="center",
        ),
        rich_button_row(
            [rich_btn("⬅️ Назад к машинам", callback_data="refresh_menu", style="danger")],
            align="center",
        ),
    ]
    prompt_text = (
        f"🏎 <b>Вы выбрали Машину #{car_num}</b> (Гонка #{race_id})\n\n"
        f"⭐ <b>Введите сумму ставки</b> числом от <b>{MIN_BET} до {MAX_BET}</b>\n"
        f"или нажмите быструю кнопку ниже:"
    )
    fb_kb = [
        [
            {"text": "⭐ 15", "callback_data": f"quick_bet_{race_id}_{car_num}_15", "style": "primary"},
            {"text": "⭐ 25", "callback_data": f"quick_bet_{race_id}_{car_num}_25", "style": "primary"},
            {"text": "⭐ 35", "callback_data": f"quick_bet_{race_id}_{car_num}_35", "style": "primary"},
            {"text": "⭐ 50", "callback_data": f"quick_bet_{race_id}_{car_num}_50", "style": "primary"},
        ],
        [{"text": "⬅️ Назад к машинам", "callback_data": "refresh_menu", "style": "danger"}],
    ]
    if callback.message:
        await raw_api.edit_rich_blocks(
            chat_id=callback.message.chat.id,
            message_id=callback.message.message_id,
            blocks=blocks,
            fallback_html=prompt_text,
            fallback_keyboard=fb_kb,
        )
    await callback.answer()


async def send_bet_invoice(chat_id: int, user_id: int, race_id: int, car_num: int, amount: int) -> None:
    """Выставляет счёт на оплату ставки в Telegram Stars (currency='XTR')."""
    race = await db.get_active_race()
    if not race or race["id"] != race_id or race["status"] != "open":
        await bot.send_message(chat_id, "⛔ Приём ставок на этот заезд уже закрыт.")
        return

    if await db.is_car_taken(race_id, car_num):
        await bot.send_message(chat_id, f"⛔ Машина #{car_num} уже занята! Нажмите /start и выберите другую.")
        return

    payload = json.dumps({"race_id": race_id, "car": car_num, "stars": amount})
    await bot.send_invoice(
        chat_id=chat_id,
        title=f"Ставка на Машину #{car_num} (Гонка #{race_id})",
        description=(
            f"Участие в ежечасной гонке #{race_id} канала {CHANNEL_ID}. "
            f"Ваш ник будет отображаться на машине #{car_num}. "
            f"Топ-3 получают подарки Telegram из 80% общего банка!"
        ),
        payload=payload,
        currency="XTR",
        prices=[LabeledPrice(label=f"Машина #{car_num} — Гонка #{race_id}", amount=amount)],
        provider_token="",
    )


@router.callback_query(F.data.startswith("quick_bet_"))
async def cb_quick_bet(callback: CallbackQuery, state: FSMContext) -> None:
    """Быстрая ставка по кнопке 15 / 25 / 35 / 50 ⭐."""
    parts = callback.data.split("_")
    race_id, car_num, amount = int(parts[2]), int(parts[3]), int(parts[4])
    await state.clear()
    await callback.answer("Выставляю счёт в Telegram Stars...")
    if callback.message:
        await send_bet_invoice(callback.message.chat.id, callback.from_user.id, race_id, car_num, amount)


@router.message(BetStates.waiting_amount)
async def msg_bet_amount(message: Message, state: FSMContext) -> None:
    """Ручной ввод любой суммы от 15 до 50 Stars."""
    raw_text = (message.text or "").strip()
    if not raw_text.isdigit():
        await message.answer(f"⚠️ Введите целое число от <b>{MIN_BET}</b> до <b>{MAX_BET}</b> (например, <code>27</code>).")
        return

    amount = int(raw_text)
    if amount < MIN_BET or amount > MAX_BET:
        await message.answer(f"⚠️ Сумма должна быть в пределах от <b>{MIN_BET}</b> до <b>{MAX_BET} ⭐</b>!")
        return

    data = await state.get_data()
    race_id = data.get("race_id")
    car_num = data.get("car_number")
    await state.clear()

    if race_id and car_num and message.from_user:
        await send_bet_invoice(message.chat.id, message.from_user.id, race_id, car_num, amount)


# ==============================================================================
# 13. ОБРАБОТКА ОПЛАТЫ TELEGRAM STARS (PreCheckoutQuery + SuccessfulPayment)
# ==============================================================================
@router.pre_checkout_query()
async def on_pre_checkout(query: PreCheckoutQuery) -> None:
    """
    Последняя проверка перед списанием звёзд:
    гарантирует, что заезд ещё открыт, а выбранная машина свободна.
    """
    try:
        data = json.loads(query.invoice_payload)
        race_id = int(data["race_id"])
        car_num = int(data["car"])
    except Exception:
        await query.answer(ok=False, error_message="Некорректные данные счёта.")
        return

    race = await db.get_active_race()
    if not race or race["id"] != race_id or race["status"] != "open":
        await query.answer(ok=False, error_message="Приём ставок на эту гонку уже закрыт!")
        return

    if await db.is_car_taken(race_id, car_num):
        await query.answer(ok=False, error_message=f"Машину #{car_num} только что заняли! Выберите другую.")
        return

    existing_car = await db.has_user_bet_in_race(race_id, query.from_user.id)
    if existing_car is not None:
        await query.answer(ok=False, error_message=f"Вы уже заняли машину #{existing_car} в этом заезде!")
        return

    await query.answer(ok=True)


@router.message(F.successful_payment)
async def on_successful_payment(message: Message) -> None:
    """Фиксирует оплаченную ставку в базе данных."""
    sp = message.successful_payment
    u = message.from_user
    if not sp or not u:
        return

    try:
        data = json.loads(sp.invoice_payload)
        race_id = int(data["race_id"])
        car_num = int(data["car"])
        stars = int(sp.total_amount)
        charge_id = sp.telegram_payment_charge_id
    except Exception as exc:
        logger.error(f"Ошибка разбора payload успешного платежа: {exc}")
        return

    saved = await db.add_bet(
        race_id=race_id,
        user_id=u.id,
        username=u.username or "",
        full_name=u.full_name or "",
        car_number=car_num,
        stars=stars,
        charge_id=charge_id,
    )

    if not saved:
        # На случай одновременной оплаты в одну миллисекунду — сразу возвращаем Stars
        await raw_api.refund_star_payment(u.id, charge_id)
        await message.answer(
            f"⚠️ Машину #{car_num} успели занять на долю секунды раньше.\n"
            f"Ваши <b>{stars} ⭐</b> автоматически возвращены! Нажмите /start, чтобы выбрать другую машину."
        )
        return

    bets = await db.get_race_bets(race_id)
    total_pool = sum(b.stars for b in bets)
    handle = f"@{u.username}" if u.username else u.full_name
    blocks = [
        rich_p(rich_text_bold("✅ Ставка принята!")),
        rich_table(
            headers=["Детали", "Значение"],
            rows=[
                ["Гонка", f"#{race_id}"],
                ["Ваша машина", f"#{car_num} ({handle})"],
                ["Ставка", f"{stars} ⭐"],
                ["Общий банк", f"{total_pool} ⭐ ({len(bets)}/{MAX_CARS} машин)"],
            ],
            compact=True,
        ),
        rich_p(f"📺 Видео гонки со звуком выйдет в {CHANNEL_ID} ровно в начале следующего часа по МСК. Удачи!"),
        rich_button_row(
            [
                rich_btn("📢 Перейти в канал", url=CHANNEL_URL, style="primary"),
                rich_btn("🏎 Статус заезда", callback_data="refresh_menu"),
            ],
            align="center",
        ),
    ]
    fb_html = (
        f"✅ <b>Ставка принята!</b>\n\n"
        f"🏁 Гонка: <b>#{race_id}</b> | 🏎 Машина: <b>#{car_num}</b>\n"
        f"⭐ Ставка: <b>{stars} ⭐</b> | 💰 Банк: <b>{total_pool} ⭐</b>\n"
        f"📺 Старт в {CHANNEL_ID} в начале следующего часа по МСК!"
    )
    await raw_api.send_rich_blocks(
        chat_id=message.chat.id,
        blocks=blocks,
        fallback_html=fb_html,
        fallback_keyboard=[
            [
                {"text": "📢 Перейти в канал", "url": CHANNEL_URL, "style": "primary"},
                {"text": "🏎 Статус заезда", "callback_data": "refresh_menu"},
            ]
        ],
    )
    logger.info(f"Новая ставка: гонка #{race_id}, машина #{car_num}, юзер {u.id}, {stars}⭐.")


# ==============================================================================
# 14. КОПИЛКА (ОСТАТКИ < 15 ⭐) И ПРАВИЛА (С КНОПКАМИ ВНУТРИ СООБЩЕНИЯ)
# ==============================================================================
async def render_piggy_menu(
    user_id: int,
) -> Tuple[List[Dict[str, Any]], str, List[List[Dict[str, Any]]]]:
    user = await db.get_user(user_id)
    bal = user["piggy_balance"]

    blocks: List[Dict[str, Any]] = [
        rich_p(rich_text_bold("🐷 Ваша копилка остатков")),
        rich_table(
            headers=["Статистика", "Значение"],
            rows=[
                ["Баланс копилки", rich_text_bold(f"{bal} ⭐")],
                ["Всего ставок", str(user["total_bets"])],
                ["Попаданий в ТОП-3", str(user["total_wins"])],
                ["Получено подарков", str(user["gifts_received"])],
            ],
            compact=True,
        ),
        rich_p(
            rich_text_italic(
                "Сюда попадает сдача от выигрышей (< 15 ⭐). "
                "Как только накопится 15 ⭐ и больше — заберите подарок Telegram!"
            )
        ),
    ]
    btn_row: List[Dict[str, Any]] = []
    fb_kb: List[List[Dict[str, Any]]] = []
    if bal >= 15:
        btn_row.append(rich_btn(f"🎁 Забрать подарок ({bal}⭐)", callback_data="claim_piggy", style="success"))
        fb_kb.append([{"text": f"🎁 Забрать подарок ({bal}⭐)", "callback_data": "claim_piggy", "style": "success"}])
    btn_row.append(rich_btn("⬅️ К гонке", callback_data="refresh_menu", style="primary"))
    blocks.append(rich_button_row(btn_row, align="center"))
    fb_kb.append([{"text": "⬅️ К гонке", "callback_data": "refresh_menu", "style": "primary"}])

    fb_html = (
        f"🐷 <b>Ваша копилка остатков</b>\n\n"
        f"⭐ Баланс: <b>{bal} ⭐</b> | 🏎 Ставок: <b>{user['total_bets']}</b>\n"
        f"🏆 ТОП-3: <b>{user['total_wins']}</b> | 🎁 Подарков: <b>{user['gifts_received']}</b>"
    )
    return blocks, fb_html, fb_kb


@router.message(Command("piggy"))
async def cmd_piggy(message: Message) -> None:
    if message.from_user:
        blocks, fb_html, fb_kb = await render_piggy_menu(message.from_user.id)
        await raw_api.send_rich_blocks(
            chat_id=message.chat.id,
            blocks=blocks,
            fallback_html=fb_html,
            fallback_keyboard=fb_kb,
        )


@router.callback_query(F.data == "open_piggy")
async def cb_open_piggy(callback: CallbackQuery) -> None:
    blocks, fb_html, fb_kb = await render_piggy_menu(callback.from_user.id)
    if callback.message:
        await raw_api.edit_rich_blocks(
            chat_id=callback.message.chat.id,
            message_id=callback.message.message_id,
            blocks=blocks,
            fallback_html=fb_html,
            fallback_keyboard=fb_kb,
        )
    await callback.answer()


@router.callback_query(F.data == "claim_piggy")
async def cb_claim_piggy(callback: CallbackQuery) -> None:
    """Обменивает накопленные в копилке звёзды на подарки Telegram через sendGift."""
    user_id = callback.from_user.id
    user = await db.get_user(user_id)
    bal = user["piggy_balance"]

    if bal < 15:
        await callback.answer("Нужно минимум 15 ⭐ в копилке для получения подарка!", show_alert=True)
        return

    await callback.answer("Отправляю подарок из копилки...")
    gifts_sent, spent, remainder = await send_gifts_for_amount(
        user_id=user_id,
        target_stars=bal,
        gift_caption=f"🐷 Подарок из копилки Car Race ({CHANNEL_ID})!",
    )

    if gifts_sent > 0:
        await db.deduct_piggy_balance(user_id, spent, gifts_sent)
        msg = (
            f"🎉 <b>Готово!</b> Отправлено подарков: <b>{gifts_sent} шт.</b> (на {spent} ⭐).\n"
            f"🐷 Остаток в копилке: <b>{remainder} ⭐</b>."
        )
    else:
        msg = "⚠️ Сейчас не удалось отправить подарок (возможно, временно недоступен баланс бота). Ваши звёзды сохранены в копилке!"

    if callback.message:
        await raw_api.send_rich_blocks(
            chat_id=callback.message.chat.id,
            blocks=[
                rich_p(msg.replace("<b>", "").replace("</b>", "")),
                rich_button_row([rich_btn("⬅️ В меню", callback_data="refresh_menu", style="primary")]),
            ],
            fallback_html=msg,
            fallback_keyboard=[[{"text": "⬅️ В меню", "callback_data": "refresh_menu", "style": "primary"}]],
        )


@router.callback_query(F.data == "open_rules")
async def cb_open_rules(callback: CallbackQuery) -> None:
    blocks = [
        rich_p(rich_text_bold(f"📖 Правила гонок {CHANNEL_ID}")),
        rich_table(
            headers=["Пункт", "Как это работает"],
            rows=[
                ["Расписание (МСК)", f"Каждый час: ставки до XX:{BET_CLOSE_MINUTE:02d} МСК, старт в XX:00 МСК"],
                ["Участие", f"1 машина = 1 игрок (#1–#{MAX_CARS}), ставка {MIN_BET}–{MAX_BET} ⭐"],
                ["Призы (80%)", "🥇 50% / 🥈 30% / 🥉 20% подарками Telegram + копилка для сдачи"],
                ["Автовозврат", f"Если меньше {MIN_PARTICIPANTS} игроков — все Stars возвращаются автоматически"],
            ],
            compact=True,
        ),
        rich_button_row([rich_btn("⬅️ Назад к машинам", callback_data="refresh_menu", style="primary")]),
    ]
    fb_html = (
        f"📖 <b>Правила гонок {CHANNEL_ID}</b>\n\n"
        f"• Заезд каждый час по <b>МСК</b> (ставки до XX:{BET_CLOSE_MINUTE:02d}, старт в XX:00).\n"
        f"• 1 машина = 1 игрок, ставка от {MIN_BET} до {MAX_BET} ⭐.\n"
        f"• 80% банка уходит ТОП-3 подарками Telegram (50% / 30% / 20%), остаток — в копилку.\n"
        f"• При &lt;{MIN_PARTICIPANTS} игроках — автовозврат Stars."
    )
    if callback.message:
        await raw_api.edit_rich_blocks(
            chat_id=callback.message.chat.id,
            message_id=callback.message.message_id,
            blocks=blocks,
            fallback_html=fb_html,
            fallback_keyboard=[[{"text": "⬅️ Назад к машинам", "callback_data": "refresh_menu", "style": "primary"}]],
        )
    await callback.answer()


# ==============================================================================
# 15. АДМИН-ПАНЕЛЬ И ТЕСТОВЫЙ ЗАЕЗД (/admin, /test_race, /force_race, /announce)
# ==============================================================================
def is_admin(user_id: Optional[int]) -> bool:
    return user_id == ADMIN_ID


@router.message(Command("admin"))
async def cmd_admin(message: Message) -> None:
    if not is_admin(message.from_user.id if message.from_user else None):
        return

    stats = await db.get_stats_summary()
    race = await db.get_active_race()
    star_bal = await raw_api.get_my_star_balance()
    star_bal_str = f"{star_bal} ⭐" if star_bal is not None else "не удалось получить"
    active_info = f"Гонка #{race['id']} ({race['status']})" if race else "нет"
    bets_now = len(await db.get_race_bets(race["id"])) if race else 0

    text = (
        f"🛠 <b>Админ-панель Car Race</b>\n\n"
        f"🕒 Текущее время МСК: <b>{now_msk().strftime('%H:%M:%S')}</b>\n"
        f"⭐ Реальный баланс бота: <b>{star_bal_str}</b>\n"
        f"📢 Канал: <b>{CHANNEL_ID}</b>\n"
        f"🏁 Активный заезд: <b>{active_info}</b> ({bets_now}/{MAX_CARS} машин)\n"
        f"✅ Завершено гонок: <b>{stats['finished_races']}</b>\n"
        f"👥 Игроков в базе: <b>{stats['users_count']}</b>\n"
        f"💰 Оборот реальных ставок: <b>{stats['real_volume']} ⭐</b> ({stats['real_bets']} ставок)\n\n"
        f"<b>Команды администратора:</b>\n"
        f"• /test_race — запустить тестовую гонку (видео + таблица) в {CHANNEL_ID}\n"
        f"• /test_gift — проверить выдачу реального подарка (15 ⭐) себе на аккаунт\n"
        f"• /force_race — досрочно запустить текущий реальный заезд\n"
        f"• /announce — повторно отправить пост о наборе в {CHANNEL_ID}"
    )
    await message.answer(text)


@router.message(Command("test_gift"))
async def cmd_test_gift(message: Message) -> None:
    """Тестовая отправка самого дешёвого подарка (15 ⭐) админу для 100% проверки sendGift."""
    if not is_admin(message.from_user.id if message.from_user else None):
        return

    bal = await raw_api.get_my_star_balance()
    gifts = await raw_api.get_available_gifts()
    if not gifts:
        await message.answer("❌ Не удалось получить каталог подарков (getAvailableGifts пуст).")
        return

    cheapest = min(gifts, key=lambda g: int(g["star_count"]))
    cost = int(cheapest["star_count"])
    if bal is not None and bal < cost:
        await message.answer(
            f"⚠️ На балансе бота сейчас <b>{bal} ⭐</b>, а минимальный подарок стоит <b>{cost} ⭐</b>.\n"
            f"Сделай одну тестовую ставку на 15 ⭐ в боте, и затем снова вызови /test_gift."
        )
        return

    res = await raw_api.send_gift(
        user_id=ADMIN_ID,
        gift_id=str(cheapest["id"]),
        text=f"🧪 Тест автовыдачи призов Car Race ({CHANNEL_ID})!",
    )
    if res.get("ok"):
        new_bal = await raw_api.get_my_star_balance()
        await message.answer(
            f"✅ <b>Подарок за {cost} ⭐ успешно отправлен тебе!</b>\n"
            f"⭐ Остаток на балансе бота: <b>{new_bal} ⭐</b>"
        )
    else:
        await message.answer(f"❌ Ошибка sendGift: <code>{res.get('description')}</code>")


@router.message(Command("announce"))
async def cmd_announce(message: Message) -> None:
    if not is_admin(message.from_user.id if message.from_user else None):
        return
    race = await db.get_active_race()
    if not race:
        race = await db.create_race()
    await announce_open_race(race["id"])
    await message.answer(f"✅ Анонс гонки #{race['id']} отправлен в {CHANNEL_ID}.")


@router.message(Command("test_race"))
async def cmd_test_race(message: Message) -> None:
    """
    Мгновенно генерирует и публикует тестовую гонку из 10 машин в @cars_race_1:
    проверяет рендер 15-сек MP4, отправку анимации, паузу 15 сек,
    нативную таблицу sendRichMessage и синюю кнопку!
    """
    if not is_admin(message.from_user.id if message.from_user else None):
        return

    if RACE_EXECUTION_LOCK.locked():
        await message.answer("⏳ Сейчас уже выполняется другой заезд, подождите пару секунд.")
        return

    status_msg = await message.answer("🎬 Генерирую тестовую 15-секундную гонку (10 машин)... Это займёт ~3–5 секунд.")

    async with RACE_EXECUTION_LOCK:
        # Создаём отдельный тестовый заезд, чтобы не ломать текущий открытый набор
        test_race = await db.create_race()
        test_race_id = test_race["id"]
        await db.set_race_status(test_race_id, "locked")

        dummy_profiles = [
            ("Vladya777", "thebrohereguys_lol"),
            ("TurboMax", "turbomax_race"),
            ("Andrew", "ItzPhodus"),
            ("DriftKing", "drift_king_77"),
            ("Dozzi", "Dozzibrossa"),
            ("Laxis", "LaxisStillHere"),
            ("NitroFox", "nitro_fox"),
            ("Speedy", "speedy_gonz"),
            ("CyberCar", "cyber_racer"),
            ("Vortex", "vortex_f1"),
        ]

        racers: List[RacerEntry] = []
        for idx, (fname, uname) in enumerate(dummy_profiles, start=1):
            bet_stars = random.randint(MIN_BET, MAX_BET)
            await db.add_bet(
                race_id=test_race_id,
                user_id=-idx,
                username=uname,
                full_name=fname,
                car_number=idx,
                stars=bet_stars,
                charge_id="test_dummy",
                is_dummy=True,
            )
            racers.append(
                RacerEntry(
                    car_number=idx,
                    user_id=-idx,
                    username=uname,
                    full_name=fname,
                    stars=bet_stars,
                    is_dummy=True,
                )
            )

        tmp = tempfile.NamedTemporaryFile(suffix=".mp4", delete=False)
        video_path = tmp.name
        tmp.close()

        try:
            ranking = await asyncio.to_thread(video_gen.generate_video, test_race_id, racers, video_path)
            await status_msg.edit_text(
                f"✅ Видео готово! Публикую в {CHANNEL_ID}...\n"
                f"⏳ Через {RESULT_DELAY_SEC} сек туда же выйдет нативная таблица результатов."
            )

            # Находим (или создаём) открытый заезд для кнопки под таблицей
            open_race = await db.get_active_race()
            if not open_race or open_race["status"] != "open":
                open_race = await db.create_race()

            await publish_race_and_finish(
                race_id=test_race_id,
                video_path=video_path,
                ranking=ranking,
                next_race_id=open_race["id"],
                is_test=True,
            )
            await message.answer(
                f"🏁 Тестовая гонка #{test_race_id} полностью опубликована в {CHANNEL_ID}!\n"
                f"🥇 Победитель: #{ranking[0].car_number} {ranking[0].display_handle}"
            )
        except Exception as exc:
            logger.exception(f"Ошибка в /test_race: {exc}")
            await message.answer(f"❌ Ошибка при запуске тестовой гонки: <code>{exc}</code>")


@router.message(Command("force_race"))
async def cmd_force_race(message: Message) -> None:
    """Досрочно запускает текущий реальный открытый заезд (для проверки реальных ставок)."""
    if not is_admin(message.from_user.id if message.from_user else None):
        return

    async with RACE_EXECUTION_LOCK:
        race = await db.get_active_race()
        if not race or race["status"] != "open":
            await message.answer("⚠️ Сейчас нет открытого заезда.")
            return

        race_id = race["id"]
        racers = await db.get_race_bets(race_id)
        if not racers:
            await message.answer(f"⚠️ В гонке #{race_id} ещё нет ни одной ставки. Для теста используйте /test_race.")
            return

        await db.set_race_status(race_id, "locked")
        await message.answer(f"🎬 Запускаю реальную гонку #{race_id} ({len(racers)} уч.)...")

        tmp = tempfile.NamedTemporaryFile(suffix=".mp4", delete=False)
        video_path = tmp.name
        tmp.close()

        ranking = await asyncio.to_thread(video_gen.generate_video, race_id, racers, video_path)
        next_race = await db.create_race()
        await publish_race_and_finish(
            race_id=race_id,
            video_path=video_path,
            ranking=ranking,
            next_race_id=next_race["id"],
            is_test=False,
        )
        await db.mark_race_announced(next_race["id"])
        await message.answer(f"✅ Реальная гонка #{race_id} завершена, призы выданы, открыта гонка #{next_race['id']}!")


# ==============================================================================
# 16. ТОЧКА ВХОДА
# ==============================================================================
async def main() -> None:
    global BOT_USERNAME

    await db.init()
    me = await bot.get_me()
    BOT_USERNAME = me.username or ""
    logger.info(f"Бот запущен: @{BOT_USERNAME} (ID: {me.id}) | Канал: {CHANNEL_ID}")

    # Убеждаемся, что при старте есть открытый заезд
    active = await db.get_active_race()
    if active is None:
        active = await db.create_race()
        logger.info(f"Создан стартовый заезд #{active['id']}.")

    scheduler_task = asyncio.create_task(hourly_scheduler_loop())

    try:
        await dp.start_polling(bot)
    finally:
        scheduler_task.cancel()
        try:
            await scheduler_task
        except asyncio.CancelledError:
            pass
        await raw_api.close()
        await bot.session.close()
        logger.info("Бот остановлен.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n[INFO] Остановка бота по Ctrl+C.")
