```python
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
import asyncio
import json
import logging
import math
import os
import random
import sqlite3
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta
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
BOT_TOKEN: str = "8680588517:AAEKEmzjdduIf5C1QrKihi8m6rz8njQNp50"
ADMIN_ID: int = 8968493605
CHANNEL_ID: str = "@cars_race_1"

# Параметры ставок и экономики
MIN_BET: int = 15
MAX_BET: int = 50
MIN_PARTICIPANTS: int = 3       # Минимум игроков для запуска реального заезда
MAX_CARS: int = 10              # Количество машин на трассе (1 машина = 1 игрок)
COMMISSION_RATE: float = 0.20   # 20% комиссия бота, 80% идёт в призовой фонд
PRIZE_SHARES: Tuple[float, float, float] = (0.50, 0.30, 0.20)  # Топ-1 / Топ-2 / Топ-3

# Параметры расписания и видео
BET_CLOSE_MINUTE: int = 55      # В XX:55 ставки закрываются и стартует рендер видео
RACE_DURATION_SEC: int = 15     # Длительность анимации гонки в секундах
RACE_FPS: int = 30              # Кадров в секунду (15 * 30 = 450 кадров)
RESULT_DELAY_SEC: int = 15      # Задержка таблицы после гифки (без спойлера!)
DB_PATH: str = "race_bot.db"

# Настройка логирования
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("CarRaceBot")


# ==============================================================================
# 4. СОСТОЯНИЯ FSM И МОДЕЛИ ДАННЫХ
# ==============================================================================
class BetStates(StatesGroup):
    """Состояния ввода суммы ставки игроком."""
    waiting_amount = State()


@dataclass
class RacerEntry:
    """Участник конкретного заезда (занимает одну из 10 машин)."""
    car_number: int
    user_id: int
    username: str
    full_name: str
    stars: int
    charge_id: str = ""
    is_dummy: bool = False

    @property
    def display_handle(self) -> str:
        """Возвращает @username или имя, если юзернейма нет."""
        if self.username:
            return f"@{self.username}"
        clean = (self.full_name or f"Игрок_{self.car_number}").strip()
        return clean[:16]

    @property
    def display_name(self) -> str:
        """Короткое имя для колонки «Имя» в таблице."""
        clean = (self.full_name or self.username or f"Car #{self.car_number}").strip()
        return clean[:18]


# ==============================================================================
# 5. ПРЯМОЙ КЛИЕНТ TELEGRAM BOT API (Bot API 9.4+ / 10.1+ / sendGift)
# ==============================================================================
class TelegramRawAPI:
    """
    Обёртка над прямыми HTTP-запросами к Telegram Bot API.
    Гарантирует работу новейших возможностей вне зависимости от версии aiogram:
      - sendRichMessage (нативные таблицы с рамками, Bot API 10.1+)
      - style="primary" / "success" / "danger" на инлайн-кнопках (Bot API 9.4+)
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
                    logger.warning(f"Telegram API [{method}] error: {data}")
                return data
        except Exception as exc:
            logger.error(f"Telegram API [{method}] exception: {exc}")
            return {"ok": False, "description": str(exc)}

    async def send_styled_message(
        self,
        chat_id: Any,
        text: str,
        inline_keyboard: Optional[List[List[Dict[str, Any]]]] = None,
        parse_mode: str = "HTML",
        disable_web_page_preview: bool = True,
    ) -> Dict[str, Any]:
        """Отправляет сообщение со стилизованными инлайн-кнопками (style='primary'/'success'/'danger')."""
        payload: Dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": parse_mode,
            "link_preview_options": {"is_disabled": disable_web_page_preview},
        }
        if inline_keyboard:
            payload["reply_markup"] = {"inline_keyboard": inline_keyboard}
        return await self.call("sendMessage", payload)

    async def edit_styled_message(
        self,
        chat_id: Any,
        message_id: int,
        text: str,
        inline_keyboard: Optional[List[List[Dict[str, Any]]]] = None,
        parse_mode: str = "HTML",
    ) -> Dict[str, Any]:
        """Редактирует сообщение со стилизованными инлайн-кнопками."""
        payload: Dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
            "parse_mode": parse_mode,
            "link_preview_options": {"is_disabled": True},
        }
        if inline_keyboard is not None:
            payload["reply_markup"] = {"inline_keyboard": inline_keyboard}
        return await self.call("editMessageText", payload)

    async def send_rich_message(
        self,
        chat_id: Any,
        markdown_text: str,
        inline_keyboard: Optional[List[List[Dict[str, Any]]]] = None,
        fallback_html: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Отправляет нативное Rich-сообщение с таблицей через sendRichMessage (Bot API 10.1+).
        Если сервер/клиент отклонит метод, автоматически отправляет резервный HTML-вариант.
        """
        payload: Dict[str, Any] = {
            "chat_id": chat_id,
            "rich_message": {
                "markdown": markdown_text,
            },
        }
        if inline_keyboard:
            payload["reply_markup"] = {"inline_keyboard": inline_keyboard}

        res = await self.call("sendRichMessage", payload)
        if res.get("ok"):
            return res

        # Резервная отправка обычным сообщением, чтобы результаты гарантированно дошли
        logger.warning("sendRichMessage не прошёл, использую резервный sendMessage.")
        return await self.send_styled_message(
            chat_id=chat_id,
            text=fallback_html or f"<pre>{markdown_text}</pre>",
            inline_keyboard=inline_keyboard,
            parse_mode="HTML",
        )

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

    async def refund_star_payment(self, user_id: int, charge_id: str) -> Dict[str, Any]:
        """Возвращает пользователю конкретный платёж в Telegram Stars."""
        return await self.call(
            "refundStarPayment",
            {"user_id": user_id, "telegram_payment_charge_id": charge_id},
        )


# ==============================================================================
# 6. БАЗА ДАННЫХ (SQLite / aiosqlite)
# ==============================================================================
class Database:
    """Асинхронное хранилище заездов, ставок и копилок игроков."""

    def __init__(self, path: str) -> None:
        self.path = path

    async def init(self) -> None:
        """Создаёт все необходимые таблицы, если их ещё нет."""
        async with aiosqlite.connect(self.path) as db:
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS races (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    status TEXT NOT NULL,           -- open | locked | finished | cancelled
                    created_at TEXT NOT NULL,
                    finished_at TEXT,
                    total_pool INTEGER DEFAULT 0,
                    announced INTEGER DEFAULT 0
                )
                """
            )
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS bets (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    race_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    username TEXT DEFAULT '',
                    full_name TEXT DEFAULT '',
                    car_number INTEGER NOT NULL,
                    stars INTEGER NOT NULL,
                    charge_id TEXT DEFAULT '',
                    place INTEGER,
                    prize_stars INTEGER DEFAULT 0,
                    is_dummy INTEGER DEFAULT 0,
                    created_at TEXT NOT NULL,
                    UNIQUE(race_id, car_number)
                )
                """
            )
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    username TEXT DEFAULT '',
                    full_name TEXT DEFAULT '',
                    piggy_balance INTEGER DEFAULT 0,
                    total_bets INTEGER DEFAULT 0,
                    total_wins INTEGER DEFAULT 0,
                    gifts_received INTEGER DEFAULT 0
                )
                """
            )
            await db.commit()

    async def upsert_user(self, user_id: int, username: str, full_name: str) -> None:
        async with aiosqlite.connect(self.path) as db:
            await db.execute(
                """
                INSERT INTO users (user_id, username, full_name)
                VALUES (?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    username = excluded.username,
                    full_name = excluded.full_name
                """,
                (user_id, username or "", full_name or ""),
            )
            await db.commit()

    async def get_user(self, user_id: int) -> Dict[str, Any]:
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)) as cur:
                row = await cur.fetchone()
                if row:
                    return dict(row)
        return {
            "user_id": user_id,
            "username": "",
            "full_name": "",
            "piggy_balance": 0,
            "total_bets": 0,
            "total_wins": 0,
            "gifts_received": 0,
        }

    async def add_piggy_balance(self, user_id: int, stars: int, won: bool = False, gifts: int = 0) -> None:
        async with aiosqlite.connect(self.path) as db:
            await db.execute(
                """
                INSERT INTO users (user_id, piggy_balance, total_wins, gifts_received)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    piggy_balance = piggy_balance + excluded.piggy_balance,
                    total_wins = total_wins + excluded.total_wins,
                    gifts_received = gifts_received + excluded.gifts_received
                """,
                (user_id, stars, 1 if won else 0, gifts),
            )
            await db.commit()

    async def deduct_piggy_balance(self, user_id: int, stars: int, gifts_sent: int) -> None:
        async with aiosqlite.connect(self.path) as db:
            await db.execute(
                """
                UPDATE users
                SET piggy_balance = MAX(0, piggy_balance - ?),
                    gifts_received = gifts_received + ?
                WHERE user_id = ?
                """,
                (stars, gifts_sent, user_id),
            )
            await db.commit()

    async def get_active_race(self) -> Optional[Dict[str, Any]]:
        """Возвращает текущий открытый или заблокированный (ожидающий старта) заезд."""
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM races WHERE status IN ('open', 'locked') ORDER BY id DESC LIMIT 1"
            ) as cur:
                row = await cur.fetchone()
                return dict(row) if row else None

    async def create_race(self) -> Dict[str, Any]:
        now_iso = datetime.now().isoformat()
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute(
                "INSERT INTO races (status, created_at, announced) VALUES ('open', ?, 0)",
                (now_iso,),
            )
            race_id = cur.lastrowid
            await db.commit()
        return {
            "id": race_id,
            "status": "open",
            "created_at": now_iso,
            "finished_at": None,
            "total_pool": 0,
            "announced": 0,
        }

    async def mark_race_announced(self, race_id: int) -> None:
        async with aiosqlite.connect(self.path) as db:
            await db.execute("UPDATE races SET announced = 1 WHERE id = ?", (race_id,))
            await db.commit()

    async def set_race_status(self, race_id: int, status: str, total_pool: Optional[int] = None) -> None:
        async with aiosqlite.connect(self.path) as db:
            if status in ("finished", "cancelled"):
                await db.execute(
                    "UPDATE races SET status = ?, finished_at = ?, total_pool = COALESCE(?, total_pool) WHERE id = ?",
                    (status, datetime.now().isoformat(), total_pool, race_id),
                )
            else:
                await db.execute("UPDATE races SET status = ? WHERE id = ?", (status, race_id))
            await db.commit()

    async def get_race_bets(self, race_id: int) -> List[RacerEntry]:
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM bets WHERE race_id = ? ORDER BY car_number ASC",
                (race_id,),
            ) as cur:
                rows = await cur.fetchall()
                return [
                    RacerEntry(
                        car_number=row["car_number"],
                        user_id=row["user_id"],
                        username=row["username"] or "",
                        full_name=row["full_name"] or "",
                        stars=row["stars"],
                        charge_id=row["charge_id"] or "",
                        is_dummy=bool(row["is_dummy"]),
                    )
                    for row in rows
                ]

    async def is_car_taken(self, race_id: int, car_number: int) -> bool:
        async with aiosqlite.connect(self.path) as db:
            async with db.execute(
                "SELECT 1 FROM bets WHERE race_id = ? AND car_number = ?",
                (race_id, car_number),
            ) as cur:
                return (await cur.fetchone()) is not None

    async def has_user_bet_in_race(self, race_id: int, user_id: int) -> Optional[int]:
        """Возвращает номер машины, если игрок уже участвует в этом заезде."""
        async with aiosqlite.connect(self.path) as db:
            async with db.execute(
                "SELECT car_number FROM bets WHERE race_id = ? AND user_id = ?",
                (race_id, user_id),
            ) as cur:
                row = await cur.fetchone()
                return row[0] if row else None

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
        """Сохраняет ставку. Возвращает False, если машина уже успела быть занята."""
        try:
            async with aiosqlite.connect(self.path) as db:
                await db.execute(
                    """
                    INSERT INTO bets (
                        race_id, user_id, username, full_name,
                        car_number, stars, charge_id, is_dummy, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        race_id,
                        user_id,
                        username or "",
                        full_name or "",
                        car_number,
                        stars,
                        charge_id,
                        1 if is_dummy else 0,
                        datetime.now().isoformat(),
                    ),
                )
                if not is_dummy:
                    await db.execute(
                        """
                        INSERT INTO users (user_id, username, full_name, total_bets)
                        VALUES (?, ?, ?, 1)
                        ON CONFLICT(user_id) DO UPDATE SET
                            username = excluded.username,
                            full_name = excluded.full_name,
                            total_bets = total_bets + 1
                        """,
                        (user_id, username or "", full_name or ""),
                    )
                await db.commit()
            return True
        except sqlite3.IntegrityError:
            return False

    async def save_race_results(self, race_id: int, placements: List[Tuple[int, int, int]]) -> None:
        """
        Сохраняет итоговые места и призы.
        placements: список кортежей (car_number, place, prize_stars)
        """
        async with aiosqlite.connect(self.path) as db:
            for car_num, place, prize in placements:
                await db.execute(
                    "UPDATE bets SET place = ?, prize_stars = ? WHERE race_id = ? AND car_number = ?",
                    (place, prize, race_id, car_num),
                )
            await db.commit()

    async def get_stats_summary(self) -> Dict[str, int]:
        async with aiosqlite.connect(self.path) as db:
            async with db.execute("SELECT COUNT(*) FROM races WHERE status = 'finished'") as c1:
                finished_races = (await c1.fetchone())[0]
            async with db.execute("SELECT COUNT(*), COALESCE(SUM(stars), 0) FROM bets WHERE is_dummy = 0") as c2:
                row = await c2.fetchone()
                real_bets, real_volume = row[0], row[1]
            async with db.execute("SELECT COUNT(*) FROM users") as c3:
                users_count = (await c3.fetchone())[0]
        return {
            "finished_races": finished_races,
            "real_bets": real_bets,
            "real_volume": real_volume,
            "users_count": users_count,
        }


# ==============================================================================
# 7. ГЕНЕРАТОР 15-СЕКУНДНОЙ АНИМАЦИИ ГОНКИ (Pillow + FFmpeg)
# ==============================================================================
class RaceVideoGenerator:
    """
    Генерирует зрелищное 15-секундное видео гонки 10 машин (MP4 без звука,
    чтобы Telegram воспроизводил его как зацикленную GIF через sendAnimation).
    """

    WIDTH = 960
    HEIGHT = 720
    HUD_HEIGHT = 64
    CURB_HEIGHT = 12
    START_X = 76
    FINISH_X = 880
    CAR_W = 68
    CAR_H = 34

    # 10 ярких контрастных цветов болидов
    CAR_PALETTE = [
        (239, 68, 68),    # #1 Красный (Ferrari)
        (59, 130, 246),   # #2 Синий (Racing Blue)
        (34, 197, 94),    # #3 Зелёный (Emerald)
        (250, 204, 21),   # #4 Жёлтый (Taxi Turbo)
        (168, 85, 247),   # #5 Фиолетовый (Neon Purple)
        (249, 115, 22),   # #6 Оранжевый (McLaren)
        (6, 182, 212),    # #7 Бирюзовый (Cyan)
        (236, 72, 153),   # #8 Розовый (Hot Pink)
        (226, 232, 240),  # #9 Белый (Pearl)
        (132, 204, 22),   # #10 Лаймовый (Acid Lime)
    ]

    def __init__(self) -> None:
        self.font_bold_lg = self._load_font(24, bold=True)
        self.font_bold_md = self._load_font(17, bold=True)
        self.font_bold_sm = self._load_font(14, bold=True)
        self.font_title = self._load_font(34, bold=True)

    @staticmethod
    def _load_font(size: int, bold: bool = True) -> ImageFont.FreeTypeFont:
        """Ищет системный шрифт с поддержкой кириллицы (Windows / Linux / macOS)."""
        candidates = [
            # Windows
            "C:/Windows/Fonts/arialbd.ttf" if bold else "C:/Windows/Fonts/arial.ttf",
            "C:/Windows/Fonts/segoeuib.ttf" if bold else "C:/Windows/Fonts/segoeui.ttf",
            "C:/Windows/Fonts/calibrib.ttf",
            # Linux
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
            "/usr/share/fonts/truetype/ubuntu/Ubuntu-B.ttf",
            "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
            # macOS
            "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
            "/System/Library/Fonts/Helvetica.ttc",
        ]
        for path in candidates:
            if os.path.exists(path):
                try:
                    return ImageFont.truetype(path, size=size)
                except Exception:
                    continue
        return ImageFont.load_default()

    def _build_track_background(self, racers_by_car: Dict[int, RacerEntry]) -> Image.Image:
        """Рисует статичный фон трассы (асфальт, поребрики, разметка, старт, финиш)."""
        img = Image.new("RGB", (self.WIDTH, self.HEIGHT), (15, 23, 42))
        draw = ImageDraw.Draw(img)

        track_top = self.HUD_HEIGHT + self.CURB_HEIGHT
        track_bottom = self.HEIGHT - self.CURB_HEIGHT
        lane_h = (track_bottom - track_top) / MAX_CARS

        # Поребрики (красно-белые шашки сверху и снизу)
        stripe_w = 24
        for x in range(0, self.WIDTH, stripe_w):
            color = (220, 38, 38) if (x // stripe_w) % 2 == 0 else (241, 245, 249)
            draw.rectangle([x, self.HUD_HEIGHT, x + stripe_w, track_top], fill=color)
            draw.rectangle([x, track_bottom, x + stripe_w, self.HEIGHT], fill=color)

        # Полосы трассы (чередующийся оттенок тёмного асфальта)
        for i in range(MAX_CARS):
            y0 = int(track_top + i * lane_h)
            y1 = int(track_top + (i + 1) * lane_h)
            asphalt = (30, 36, 48) if i % 2 == 0 else (24, 29, 40)
            draw.rectangle([0, y0, self.WIDTH, y1], fill=asphalt)

            # Пунктирный разделитель дорожек
            if i > 0:
                for dx in range(self.START_X, self.FINISH_X, 34):
                    draw.line([(dx, y0), (dx + 16, y0)], fill=(71, 85, 105), width=2)

            # Номер дорожки на старте
            car_num = i + 1
            cy = (y0 + y1) // 2
            badge_col = self.CAR_PALETTE[i] if car_num in racers_by_car else (55, 65, 81)
            draw.rounded_rectangle([10, cy - 15, 42, cy + 15], radius=6, fill=badge_col)
            num_txt = str(car_num)
            bbox = draw.textbbox((0, 0), num_txt, font=self.font_bold_md)
            tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
            text_col = (15, 23, 42) if car_num in (4, 9, 10) else (255, 255, 255)
            draw.text((26 - tw // 2, cy - th // 2 - 2), num_txt, fill=text_col, font=self.font_bold_md)

        # Вертикальные маркеры дистанции 25%, 50%, 75%
        dist = self.FINISH_X - self.START_X
        for frac in (0.25, 0.50, 0.75):
            mx = int(self.START_X + dist * frac)
            draw.line([(mx, track_top), (mx, track_bottom)], fill=(51, 65, 85), width=1)

        # Стартовая линия
        draw.line([(self.START_X, track_top), (self.START_X, track_bottom)], fill=(226, 232, 240), width=3)

        # Финишная клетчатая линия
        cell = 10
        for row_idx, fy in enumerate(range(track_top, track_bottom, cell)):
            for col_idx in range(3):
                fx = self.FINISH_X + col_idx * cell
                is_white = (row_idx + col_idx) % 2 == 0
                c = (248, 250, 252) if is_white else (15, 23, 42)
                draw.rectangle([fx, fy, fx + cell, min(fy + cell, track_bottom)], fill=c)

        return img

    def _simulate_race(
        self,
        racers: List[RacerEntry],
        total_frames: int,
    ) -> Tuple[Dict[int, List[float]], Dict[int, List[bool]], List[RacerEntry]]:
        """
        Честно симулирует физику движения всех участвующих машин.
        Возвращает:
          - positions[car_number] = список координат X (нос машины) для каждого кадра
          - boosts[car_number] = список булевых флагов турбо-ускорения (для анимации огня)
          - ranking = итоговый список RacerEntry от 1-го до последнего места
        """
        # Оставляем ~1.4 секунды в конце на показ финишного подиума
        active_race_frames = int(total_frames * 0.90)
        finish_dist = float(self.FINISH_X - self.START_X)

        # У каждой машины уникальная волна скорости + случайные рывки, чтобы были яркие обгоны
        car_params = {}
        for r in racers:
            car_params[r.car_number] = {
                "base": random.uniform(0.92, 1.08),
                "freq1": random.uniform(1.8, 3.6),
                "phase1": random.uniform(0, math.tau),
                "freq2": random.uniform(4.5, 8.5),
                "phase2": random.uniform(0, math.tau),
                "boost_frame": random.randint(int(active_race_frames * 0.25), int(active_race_frames * 0.82)),
                "boost_len": random.randint(25, 50),
                "boost_power": random.uniform(0.30, 0.58),
            }

        # Первичная симуляция сырых траекторий
        raw_trajs: Dict[int, List[float]] = {}
        boosts: Dict[int, List[bool]] = {}
        for r in racers:
            p = car_params[r.car_number]
            traj = [0.0]
            b_flags = [False]
            cur_x = 0.0
            for f in range(1, total_frames):
                t = f / float(active_race_frames)
                wave = (
                    0.26 * math.sin(t * p["freq1"] * math.pi + p["phase1"])
                    + 0.14 * math.cos(t * p["freq2"] * math.pi + p["phase2"])
                )
                in_boost = p["boost_frame"] <= f <= (p["boost_frame"] + p["boost_len"])
                boost_add = p["boost_power"] if in_boost else 0.0
                jitter = random.uniform(-0.10, 0.12)
                speed = max(0.25, p["base"] + wave + boost_add + jitter)
                cur_x += speed
                traj.append(cur_x)
                b_flags.append(in_boost)
            raw_trajs[r.car_number] = traj
            boosts[r.car_number] = b_flags

        # Нормируем масштаб так, чтобы самый быстрый болид пересёк финиш ровно на ~88% длительности
        winner_dist_at_target = max(raw_trajs[r.car_number][active_race_frames] for r in racers)
        scale = finish_dist / winner_dist_at_target

        positions: Dict[int, List[float]] = {}
        finish_frame_map: Dict[int, float] = {}

        for r in racers:
            cn = r.car_number
            xs: List[float] = []
            exact_finish: Optional[float] = None
            for f in range(total_frames):
                x_pos = self.START_X + raw_trajs[cn][f] * scale
                if exact_finish is None and x_pos >= self.FINISH_X:
                    # Линейная интерполяция точного момента пересечения линии (без ничьих!)
                    prev_x = xs[-1] if xs else float(self.START_X)
                    frac = (self.FINISH_X - prev_x) / max(1e-6, (x_pos - prev_x))
                    exact_finish = (f - 1) + frac
                # После финиша плавно тормозим за линией
                if x_pos > self.FINISH_X + 38:
                    x_pos = self.FINISH_X + 38 + (x_pos - (self.FINISH_X + 38)) * 0.12
                    x_pos = min(x_pos, float(self.WIDTH - 14))
                xs.append(x_pos)

            positions[cn] = xs
            # Если кто-то не доехал к концу ролика, сортируем по пройденной дистанции
            if exact_finish is not None:
                finish_frame_map[cn] = exact_finish
            else:
                finish_frame_map[cn] = total_frames + (self.FINISH_X - xs[-1])

        ranking = sorted(racers, key=lambda r: finish_frame_map[r.car_number])
        return positions, boosts, ranking

    def _draw_car(
        self,
        draw: ImageDraw.ImageDraw,
        nose_x: float,
        center_y: int,
        car_number: int,
        label: str,
        is_boosting: bool,
        frame_idx: int,
    ) -> None:
        """Рисует детализированный гоночный болид с колёсами, спойлером, номером и подписью."""
        color = self.CAR_PALETTE[car_number - 1]
        dark_color = tuple(max(0, c - 65) for c in color)
        light_color = tuple(min(255, c + 65) for c in color)

        x1 = int(nose_x)
        x0 = x1 - self.CAR_W
        y0 = center_y - self.CAR_H // 2
        y1 = center_y + self.CAR_H // 2

        # Турбо-пламя из выхлопа при ускорении
        if is_boosting:
            flame_len = 16 + (frame_idx % 4) * 5
            draw.polygon(
                [(x0, center_y - 6), (x0 - flame_len, center_y), (x0, center_y + 6)],
                fill=(251, 146, 60),
            )
            draw.polygon(
                [(x0, center_y - 3), (x0 - flame_len // 2, center_y), (x0, center_y + 3)],
                fill=(254, 240, 138),
            )

        # Тень под болидом
        draw.rounded_rectangle([x0 + 3, y0 + 5, x1 + 2, y1 + 4], radius=9, fill=(10, 14, 22))

        # 4 колеса
        wheel_col = (15, 18, 25)
        draw.rounded_rectangle([x0 + 7, y0 - 4, x0 + 21, y0 + 4], radius=2, fill=wheel_col)
        draw.rounded_rectangle([x0 + 7, y1 - 4, x0 + 21, y1 + 4], radius=2, fill=wheel_col)
        draw.rounded_rectangle([x1 - 21, y0 - 4, x1 - 7, y0 + 4], radius=2, fill=wheel_col)
        draw.rounded_rectangle([x1 - 21, y1 - 4, x1 - 7, y1 + 4], radius=2, fill=wheel_col)

        # Задний спойлер
        draw.rounded_rectangle([x0 - 3, y0 + 2, x0 + 6, y1 - 2], radius=2, fill=dark_color)

        # Основной корпус болида
        draw.rounded_rectangle([x0 + 3, y0 + 2, x1, y1 - 2], radius=10, fill=color, outline=light_color, width=1)

        # Гоночная полоса по центру
        draw.rectangle([x0 + 10, center_y - 2, x1 - 6, center_y + 2], fill=light_color)

        # Кабина / лобовое стекло
        draw.rounded_rectangle([x0 + 28, y0 + 7, x1 - 14, y1 - 7], radius=5, fill=(15, 23, 42))

        # Фары спереди
        draw.ellipse([x1 - 5, y0 + 5, x1, y0 + 10], fill=(254, 249, 195))
        draw.ellipse([x1 - 5, y1 - 10, x1, y1 - 5], fill=(254, 249, 195))

        # Номер на крыше
        num_s = str(car_number)
        nb = draw.textbbox((0, 0), num_s, font=self.font_bold_sm)
        nw, nh = nb[2] - nb[0], nb[3] - nb[1]
        num_col = (15, 23, 42) if car_number in (4, 9, 10) else (255, 255, 255)
        draw.text((x0 + 17 - nw // 2, center_y - nh // 2 - 2), num_s, fill=num_col, font=self.font_bold_sm)

        # Плашка с @username позади машины (или спереди у самого старта, чтобы не вылезала за край)
        tag = label[:16]
        tb = draw.textbbox((0, 0), tag, font=self.font_bold_sm)
        tw, th = tb[2] - tb[0], tb[3] - tb[1]
        pad_x = 7

        if x0 - tw - pad_x * 2 - 10 >= self.START_X - 18:
            # Ставим плашку слева (позади машины)
            bx1 = x0 - 10
            bx0 = bx1 - tw - pad_x * 2
        else:
            # На самом старте ставим справа (перед носом машины)
            bx0 = x1 + 10
            bx1 = bx0 + tw + pad_x * 2

        by0 = center_y - th // 2 - 4
        by1 = center_y + th // 2 + 4
        draw.rounded_rectangle([bx0, by0, bx1, by1], radius=6, fill=(15, 23, 42), outline=color, width=1)
        draw.text((bx0 + pad_x, by0 + 2), tag, fill=(248, 250, 252), font=self.font_bold_sm)

    def generate_video(
        self,
        race_id: int,
        racers: List[RacerEntry],
        output_path: str,
    ) -> List[RacerEntry]:
        """
        Рендерит 15-секундный MP4-ролик гонки напрямую в ffmpeg через pipe.
        Возвращает итоговый рейтинг участников (1-е место ... последнее место).
        """
        total_frames = RACE_DURATION_SEC * RACE_FPS
        racers_by_car = {r.car_number: r for r in racers}
        bg = self._build_track_background(racers_by_car)

        positions, boosts, ranking = self._simulate_race(racers, total_frames)

        track_top = self.HUD_HEIGHT + self.CURB_HEIGHT
        track_bottom = self.HEIGHT - self.CURB_HEIGHT
        lane_h = (track_bottom - track_top) / MAX_CARS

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
            "-an",                         # Без звука -> Telegram крутит как GIF!
            "-vcodec", "libx264",
            "-pix_fmt", "yuv420p",
            "-preset", "fast",
            "-crf", "23",
            "-movflags", "+faststart",
            output_path,
        ]

        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
        assert proc.stdin is not None and proc.stderr is not None

        # Конфетти для финишного кадра (последние ~1.2 сек)
        confetti = [
            (
                random.randint(120, self.WIDTH - 120),
                random.randint(90, self.HEIGHT - 90),
                random.choice(self.CAR_PALETTE),
                random.randint(5, 10),
            )
            for _ in range(55)
        ]

        podium_start_frame = int(total_frames * 0.91)

        try:
            for f in range(total_frames):
                frame = bg.copy()
                draw = ImageDraw.Draw(frame)

                # Определяем текущего лидера в этом кадре
                leader = max(racers, key=lambda r: positions[r.car_number][f])
                elapsed_sec = f / float(RACE_FPS)

                # Верхняя панель HUD
                draw.rectangle([0, 0, self.WIDTH, self.HUD_HEIGHT], fill=(15, 23, 42))
                draw.text((20, 18), f"ГОНКА #{race_id}", fill=(248, 250, 252), font=self.font_bold_lg)

                timer_txt = f"{elapsed_sec:05.2f}s / {RACE_DURATION_SEC:02d}.00s"
                draw.text((230, 20), timer_txt, fill=(148, 163, 184), font=self.font_bold_md)

                lead_col = self.CAR_PALETTE[leader.car_number - 1]
                lead_txt = f"ЛИДЕР: #{leader.car_number} {leader.display_handle}"
                lb = draw.textbbox((0, 0), lead_txt, font=self.font_bold_md)
                lw = lb[2] - lb[0]
                draw.rounded_rectangle(
                    [self.WIDTH - lw - 42, 14, self.WIDTH - 16, 50],
                    radius=10,
                    fill=(30, 41, 59),
                    outline=lead_col,
                    width=2,
                )
                draw.text((self.WIDTH - lw - 29, 21), lead_txt, fill=(248, 250, 252), font=self.font_bold_md)

                # Рисуем все машины
                for r in racers:
                    lane_idx = r.car_number - 1
                    cy = int(track_top + (lane_idx + 0.5) * lane_h)
                    self._draw_car(
                        draw=draw,
                        nose_x=positions[r.car_number][f],
                        center_y=cy,
                        car_number=r.car_number,
                        label=r.display_handle,
                        is_boosting=boosts[r.car_number][f],
                        frame_idx=f,
                    )

                # Финальный баннер подиума в конце гонки
                if f >= podium_start_frame:
                    for cx, cy_c, ccol, csz in confetti:
                        cy_anim = (cy_c + (f - podium_start_frame) * 4) % self.HEIGHT
                        draw.rectangle([cx, cy_anim, cx + csz, cy_anim + csz], fill=ccol)

                    box_w, box_h = 560, 230
                    bx0 = (self.WIDTH - box_w) // 2
                    by0 = (self.HEIGHT - box_h) // 2
                    draw.rounded_rectangle(
                        [bx0, by0, bx0 + box_w, by0 + box_h],
                        radius=20,
                        fill=(15, 23, 42),
                        outline=(56, 189, 248),
                        width=3,
                    )
                    head = f"ФИНИШ ГОНКИ #{race_id}!"
                    hb = draw.textbbox((0, 0), head, font=self.font_title)
                    draw.text(
                        (bx0 + (box_w - (hb[2] - hb[0])) // 2, by0 + 20),
                        head,
                        fill=(250, 204, 21),
                        font=self.font_title,
                    )

                    medals = [
                        ("1 МЕСТО", (250, 204, 21)),
                        ("2 МЕСТО", (203, 213, 225)),
                        ("3 МЕСТО", (251, 146, 60)),
                    ]
                    for idx, (m_label, m_col) in enumerate(medals):
                        if idx < len(ranking):
                            w = ranking[idx]
                            line = f"{m_label}:  #{w.car_number}  {w.display_handle}"
                            draw.text((bx0 + 48, by0 + 82 + idx * 44), line, fill=m_col, font=self.font_bold_lg)

                proc.stdin.write(frame.tobytes())

            proc.stdin.close()
            err_bytes = proc.stderr.read()
            ret = proc.wait()
            if ret != 0:
                raise RuntimeError(f"FFmpeg завершился с кодом {ret}: {err_bytes.decode(errors='ignore')}")
        except Exception:
            proc.kill()
            raise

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
    """Сколько минут осталось до закрытия ставок текущего часа (XX:55)."""
    now = datetime.now()
    if now.minute < BET_CLOSE_MINUTE:
        return BET_CLOSE_MINUTE - now.minute
    return 0


def build_channel_bet_button(race_id: int) -> List[List[Dict[str, Any]]]:
    """Синяя кнопка (style='primary') для канала @cars_race_1 -> переход в бота."""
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
                await asyncio.sleep(0.25)  # Небольшая пауза во избежание flood-limit
            else:
                # Например, подарок закончился или не хватает звёзд на балансе бота
                err_desc = str(res.get("description", ""))
                logger.warning(f"Не удалось отправить подарок {gift_id} ({cost}⭐) юзеру {user_id}: {err_desc}")
                if "not enough" in err_desc.lower() or "balance" in err_desc.lower():
                    # Если не хватает звёзд на балансе бота — прекращаем попытки и сохраняем остаток в копилку
                    return gifts_sent, stars_spent, remaining
                break

    return gifts_sent, stars_spent, remaining


async def distribute_race_prizes(
    race_id: int,
    ranking: List[RacerEntry],
    is_test_race: bool = False,
) -> Dict[int, str]:
    """
    Рассчитывает призовой фонд (80% банка: 50% / 30% / 20% топ-3),
    автоматически выдаёт подарки (sendGift) реальным игрокам и зачисляет сдачу в копилку.
    Возвращает словарь {car_number: текст_приза_для_таблицы}.
    """
    total_pool = sum(r.stars for r in ranking)
    prize_pool = int(total_pool * (1.0 - COMMISSION_RATE))

    placements_to_save: List[Tuple[int, int, int]] = []
    prize_labels: Dict[int, str] = {}

    for idx, racer in enumerate(ranking):
        place = idx + 1
        if place <= 3 and prize_pool > 0:
            share_stars = int(prize_pool * PRIZE_SHARES[place - 1])
        else:
            share_stars = 0

        placements_to_save.append((racer.car_number, place, share_stars))

        if share_stars <= 0:
            prize_labels[racer.car_number] = "—"
            continue

        # Для тестовых ботов-пустышек реальные подарки не отправляем
        if racer.is_dummy or is_test_race and racer.is_dummy:
            prize_labels[racer.car_number] = f"🎁 {share_stars} ⭐ (тест)"
            continue

        caption = f"🏆 {place} место в Гонке #{race_id} (@cars_race_1)!"
        gifts_sent, spent, remainder = await send_gifts_for_amount(
            user_id=racer.user_id,
            target_stars=share_stars,
            gift_caption=caption,
        )

        # Зачисляем остаток (сдачу < 15⭐ или резерв) в копилку победителя
        await db.add_piggy_balance(
            user_id=racer.user_id,
            stars=remainder,
            won=True,
            gifts=gifts_sent,
        )

        # Красивое описание приза для таблицы
        if gifts_sent > 0 and remainder > 0:
            prize_labels[racer.car_number] = f"🎁 {gifts_sent} под. (+{remainder}⭐)"
        elif gifts_sent > 0:
            prize_labels[racer.car_number] = f"🎁 {gifts_sent} под. ({spent}⭐)"
        else:
            prize_labels[racer.car_number] = f"🐷 +{remainder} ⭐ в копилку"

        # Личное уведомление победителю
        try:
            dm_text = (
                f"🏆 <b>Поздравляем! Вы заняли {place} место в Гонке #{race_id}!</b>\n\n"
                f"🏎 Ваша машина: <b>#{racer.car_number}</b>\n"
                f"💰 Ваш выигрыш: <b>{share_stars} ⭐</b>\n"
                f"🎁 Отправлено подарков Telegram: <b>{gifts_sent} шт.</b> (на {spent} ⭐)\n"
                f"🐷 В копилку зачислено: <b>+{remainder} ⭐</b>\n\n"
                f"<i>Накопите 15 ⭐ в копилке, чтобы обменять их на дополнительный подарок через /piggy!</i>"
            )
            await raw_api.send_styled_message(
                chat_id=racer.user_id,
                text=dm_text,
                inline_keyboard=[
                    [{"text": "🐷 Открыть копилку", "callback_data": "open_piggy", "style": "success"}]
                ],
            )
        except Exception as exc:
            logger.warning(f"Не удалось уведомить победителя {racer.user_id}: {exc}")

    await db.save_race_results(race_id, placements_to_save)
    await db.set_race_status(race_id, "finished", total_pool=total_pool)
    return prize_labels


# ==============================================================================
# 10. ПУБЛИКАЦИЯ В КАНАЛ @cars_race_1 (АНОНС, ГИФКА, НАТИВНАЯ ТАБЛИЦА)
# ==============================================================================
async def announce_open_race(race_id: int) -> None:
    """Публикует в @cars_race_1 пост об открытии ставок с синей кнопкой."""
    close_at = f"{datetime.now().hour:02d}:{BET_CLOSE_MINUTE:02d}"
    text = (
        f"🏁 <b>ОТКРЫТ НАБОР НА ГОНКУ #{race_id}!</b>\n\n"
        f"🏎 На трассе <b>10 машин</b> — успей занять свободный номер!\n"
        f"⭐ Ставка: любая сумма от <b>{MIN_BET} до {MAX_BET} Stars</b>.\n"
        f"🏆 Призовой фонд (80% банка) делится между <b>ТОП-3</b> подарками Telegram:\n"
        f"   🥇 1 место — <b>50%</b>\n"
        f"   🥈 2 место — <b>30%</b>\n"
        f"   🥉 3 место — <b>20%</b>\n\n"
        f"⏱ Приём ставок до <b>{close_at}</b>, старт гонки — в начале следующего часа!"
    )
    res = await raw_api.send_styled_message(
        chat_id=CHANNEL_ID,
        text=text,
        inline_keyboard=build_channel_bet_button(race_id),
    )
    if res.get("ok"):
        await db.mark_race_announced(race_id)
        logger.info(f"Анонс гонки #{race_id} опубликован в {CHANNEL_ID}.")
    else:
        logger.error(f"Не удалось опубликовать анонс в {CHANNEL_ID}. Проверьте, что бот — админ канала!")


def build_results_markdown_and_fallback(
    race_id: int,
    ranking: List[RacerEntry],
    prize_labels: Dict[int, str],
    total_pool: int,
    is_test: bool = False,
) -> Tuple[str, str]:
    """
    Формирует:
      1) Markdown с нативной таблицей для sendRichMessage (как на скриншоте!)
      2) Резервный HTML на случай, если API вернёт ошибку.
    """
    title_prefix = "🧪 ТЕСТОВАЯ " if is_test else ""
    prize_pool = int(total_pool * (1.0 - COMMISSION_RATE))

    md_lines = [
        f"**🏁 {title_prefix}ГОНКА #{race_id} — ИТОГИ**",
        f"Общий банк: **{total_pool} ⭐** | Призовой фонд: **{prize_pool} ⭐**",
        "",
        "| Место | Имя | Юзернейм | Приз |",
        "| --- | --- | --- | --- |",
    ]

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

        md_lines.append(f"| {place_str} | {name_cell} | {handle_cell} | {prize_cell} |")
        html_lines.append(f"{place_str}. <b>#{r.car_number}</b> {name_cell} ({handle_cell}) — {prize_cell}")

    return "\n".join(md_lines), "\n".join(html_lines)


async def publish_race_and_finish(
    race_id: int,
    video_path: str,
    ranking: List[RacerEntry],
    next_race_id: int,
    is_test: bool = False,
) -> None:
    """
    Публикует в канал:
      1) 15-секундную гифку (MP4 без звука через sendAnimation)
      2) Ждёт 15 секунд (чтобы зрители посмотрели заезд без спойлера)
      3) Выдаёт подарки топ-3 и отправляет нативную таблицу через sendRichMessage
         с синей кнопкой перехода в бота на следующий заезд.
    """
    total_pool = sum(r.stars for r in ranking)
    prefix = "🧪 ТЕСТОВАЯ " if is_test else ""

    # 1. Отправляем анимацию гонки в @cars_race_1
    try:
        caption = (
            f"🏁 <b>{prefix}ГОНКА #{race_id} СТАРТОВАЛА!</b>\n"
            f"🏎 Участников: <b>{len(ranking)}</b> | 💰 Банк: <b>{total_pool} ⭐</b>\n"
            f"⏳ <i>Таблица результатов и выдача призов появятся через {RESULT_DELAY_SEC} секунд...</i>"
        )
        await bot.send_animation(
            chat_id=CHANNEL_ID,
            animation=FSInputFile(video_path),
            caption=caption,
            width=RaceVideoGenerator.WIDTH,
            height=RaceVideoGenerator.HEIGHT,
            duration=RACE_DURATION_SEC,
        )
        logger.info(f"Анимация гонки #{race_id} отправлена в {CHANNEL_ID}.")
    except Exception as exc:
        logger.error(f"Ошибка отправки анимации в {CHANNEL_ID}: {exc}")
    finally:
        # Удаляем временный видеофайл
        if os.path.exists(video_path):
            try:
                os.remove(video_path)
            except OSError:
                pass

    # 2. Выдерживаем паузу 15 секунд, чтобы не спойлерить победителя
    await asyncio.sleep(RESULT_DELAY_SEC)

    # 3. Распределяем призы (sendGift + копилка)
    prize_labels = await distribute_race_prizes(race_id, ranking, is_test_race=is_test)

    # 4. Отправляем нативную таблицу через sendRichMessage + синюю кнопку на новый заезд
    md_table, fallback_html = build_results_markdown_and_fallback(
        race_id=race_id,
        ranking=ranking,
        prize_labels=prize_labels,
        total_pool=total_pool,
        is_test=is_test,
    )
    await raw_api.send_rich_message(
        chat_id=CHANNEL_ID,
        markdown_text=md_table,
        inline_keyboard=build_channel_bet_button(next_race_id),
        fallback_html=fallback_html,
    )
    logger.info(f"Таблица результатов гонки #{race_id} опубликована в {CHANNEL_ID}.")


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
# 11. ПОЧАСОВОЙ ПЛАНИРОВЩИК (XX:55 ЗАКРЫТИЕ + РЕНДЕР, XX:00 ПУБЛИКАЦИЯ)
# ==============================================================================
async def hourly_scheduler_loop() -> None:
    """
    Фоновый планировщик, синхронизированный с системными часами:
      • XX:55 — закрывает ставки текущего заезда:
          - если < 3 участников -> отменяет и возвращает Stars;
          - если >= 3 участников -> рендерит 15-секундный ролик заранее.
      • XX:00 — публикует готовый ролик, таблицу, выдаёт призы и открывает новый часовой заезд.
    """
    logger.info("Почасовой планировщик запущен.")
    last_published_hour_key: Optional[str] = None

    while True:
        try:
            now = datetime.now()
            hour_key = now.strftime("%Y-%m-%d-%H")

            async with RACE_EXECUTION_LOCK:
                race = await db.get_active_race()

                # Если нет активного заезда (например, после отмены или первого запуска) — создаём
                if race is None:
                    # Не открываем пустой заезд в XX:55..XX:59, дожидаемся XX:00
                    if now.minute < BET_CLOSE_MINUTE:
                        race = await db.create_race()
                        await announce_open_race(race["id"])

                elif race["status"] == "open":
                    # Убеждаемся, что открытый заезд был анонсирован
                    if not race["announced"]:
                        await announce_open_race(race["id"])

                    # Защита: не закрываем заезд, который был создан меньше 5 минут назад
                    created_dt = datetime.fromisoformat(race["created_at"])
                    age_minutes = (now - created_dt).total_seconds() / 60.0

                    if now.minute >= BET_CLOSE_MINUTE and age_minutes >= 4.0:
                        race_id = race["id"]
                        racers = await db.get_race_bets(race_id)

                        if len(racers) < MIN_PARTICIPANTS:
                            await cancel_race_with_refunds(race_id, racers)
                            await raw_api.send_styled_message(
                                chat_id=CHANNEL_ID,
                                text=(
                                    f"⏳ <b>Гонка #{race_id} перенесена на следующий час</b>\n"
                                    f"Набралось участников: <b>{len(racers)}/{MIN_PARTICIPANTS}</b>.\n"
                                    f"Все сделанные ставки автоматически возвращены в Telegram Stars!"
                                ),
                            )
                        else:
                            # Блокируем ставки и заранее рендерим 15-секундную гонку в отдельном потоке
                            await db.set_race_status(race_id, "locked")
                            logger.info(f"Ставки на гонку #{race_id} закрыты ({len(racers)} уч.). Начинаю рендер...")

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
                            logger.info(f"Видео для гонки #{race_id} готово к публикации в XX:00!")

                elif race["status"] == "locked" and now.minute == 0 and last_published_hour_key != hour_key:
                    # Ровно XX:00 — публикуем заезд и открываем следующий!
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
# 12. ИНТЕРФЕЙС ПОЛЬЗОВАТЕЛЯ В БОТЕ (СТАВКИ, МАШИНЫ, КОПИЛКА, ПРАВИЛА)
# ==============================================================================
async def build_main_menu_content(user_id: int) -> Tuple[str, List[List[Dict[str, Any]]]]:
    """Формирует текст и сетку 10 машин для главного меню бота."""
    race = await db.get_active_race()
    user = await db.get_user(user_id)

    if race is None:
        text = (
            "🏁 <b>Car Race — Почасовые гонки на Telegram Stars!</b>\n\n"
            "⏳ Новый заезд откроется в начале следующего часа.\n"
            f"📢 Канал с гонками: {CHANNEL_ID}\n"
            f"🐷 Ваша копилка: <b>{user['piggy_balance']} ⭐</b>"
        )
        kb = [
            [{"text": "🔄 Обновить", "callback_data": "refresh_menu", "style": "primary"}],
            [
                {"text": f"🐷 Копилка ({user['piggy_balance']}⭐)", "callback_data": "open_piggy"},
                {"text": "📖 Правила", "callback_data": "open_rules"},
            ],
        ]
        return text, kb

    race_id = race["id"]
    bets = await db.get_race_bets(race_id)
    bets_by_car = {b.car_number: b for b in bets}
    total_pool = sum(b.stars for b in bets)
    prize_pool = int(total_pool * (1.0 - COMMISSION_RATE))
    user_car = next((b.car_number for b in bets if b.user_id == user_id), None)

    if race["status"] == "locked":
        status_line = "🔒 <b>Ставки закрыты!</b> Идёт подготовка к старту в начале часа."
    else:
        mins = minutes_until_close()
        status_line = f"🟢 <b>Ставки открыты!</b> До закрытия: ~<b>{mins} мин.</b>"

    my_car_line = f"\n✅ <b>Ваша машина в этом заезде: #{user_car}</b>" if user_car else ""

    text = (
        f"🏎 <b>ГОНКА #{race_id}</b> | {CHANNEL_ID}\n"
        f"{status_line}\n\n"
        f"👥 Участников: <b>{len(bets)}/{MAX_CARS}</b> (минимум {MIN_PARTICIPANTS})\n"
        f"💰 Текущий банк: <b>{total_pool} ⭐</b> (в призы: <b>{prize_pool} ⭐</b>)\n"
        f"🐷 Ваша копилка: <b>{user['piggy_balance']} ⭐</b>"
        f"{my_car_line}\n\n"
        f"👇 <b>Выберите свободную машину (ставка {MIN_BET}–{MAX_BET} ⭐):</b>"
    )

    # Сетка 10 машин (по 2 в ряд)
    kb: List[List[Dict[str, Any]]] = []
    for row_start in range(1, MAX_CARS + 1, 2):
        row_btns = []
        for car_num in (row_start, row_start + 1):
            if car_num in bets_by_car:
                b = bets_by_car[car_num]
                short_name = b.display_handle[:11]
                row_btns.append(
                    {
                        "text": f"🔴 #{car_num} {short_name} ({b.stars}⭐)",
                        "callback_data": f"taken_{car_num}",
                    }
                )
            else:
                btn: Dict[str, Any] = {
                    "text": f"🟢 Машина #{car_num}",
                    "callback_data": f"pick_car_{race_id}_{car_num}",
                }
                if race["status"] == "open":
                    btn["style"] = "primary"
                row_btns.append(btn)
        kb.append(row_btns)

    # Нижний ряд навигации
    kb.append(
        [
            {"text": f"🐷 Копилка ({user['piggy_balance']}⭐)", "callback_data": "open_piggy", "style": "success"},
            {"text": "🔄 Обновить", "callback_data": "refresh_menu"},
            {"text": "📖 Правила", "callback_data": "open_rules"},
        ]
    )
    return text, kb


@router.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject, state: FSMContext) -> None:
    """Обработка /start (в том числе перехода по синей кнопке из канала)."""
    await state.clear()
    u = message.from_user
    if u:
        await db.upsert_user(u.id, u.username or "", u.full_name or "")
        text, kb = await build_main_menu_content(u.id)
        await raw_api.send_styled_message(chat_id=message.chat.id, text=text, inline_keyboard=kb)


@router.callback_query(F.data == "refresh_menu")
async def cb_refresh_menu(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    text, kb = await build_main_menu_content(callback.from_user.id)
    if callback.message:
        await raw_api.edit_styled_message(
            chat_id=callback.message.chat.id,
            message_id=callback.message.message_id,
            text=text,
            inline_keyboard=kb,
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

    prompt_text = (
        f"🏎 <b>Вы выбрали Машину #{car_num}</b> (Гонка #{race_id})\n\n"
        f"⭐ <b>Введите сумму ставки</b> числом от <b>{MIN_BET} до {MAX_BET}</b>\n"
        f"или нажмите быструю кнопку ниже:"
    )
    kb = [
        [
            {"text": "⭐ 15", "callback_data": f"quick_bet_{race_id}_{car_num}_15", "style": "primary"},
            {"text": "⭐ 25", "callback_data": f"quick_bet_{race_id}_{car_num}_25", "style": "primary"},
            {"text": "⭐ 35", "callback_data": f"quick_bet_{race_id}_{car_num}_35", "style": "primary"},
            {"text": "⭐ 50", "callback_data": f"quick_bet_{race_id}_{car_num}_50", "style": "primary"},
        ],
        [{"text": "⬅️ Назад к выбору машин", "callback_data": "refresh_menu", "style": "danger"}],
    ]
    if callback.message:
        await raw_api.edit_styled_message(
            chat_id=callback.message.chat.id,
            message_id=callback.message.message_id,
            text=prompt_text,
            inline_keyboard=kb,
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
    await raw_api.send_styled_message(
        chat_id=message.chat.id,
        text=(
            f"✅ <b>Ставка принята!</b>\n\n"
            f"🏁 Гонка: <b>#{race_id}</b>\n"
            f"🏎 Ваша машина: <b>#{car_num}</b> ({'@' + u.username if u.username else u.full_name})\n"
            f"⭐ Ставка: <b>{stars} ⭐</b>\n"
            f"💰 Общий банк заезда: <b>{total_pool} ⭐</b> ({len(bets)}/{MAX_CARS} машин)\n\n"
            f"📺 Трансляция гонки выйдет в канале {CHANNEL_ID} в начале следующего часа. Удачи!"
        ),
        inline_keyboard=[
            [
                {"text": "📢 Перейти в канал", "url": "https://t.me/cars_race_1", "style": "primary"},
                {"text": "🏎 Статус заезда", "callback_data": "refresh_menu"},
            ]
        ],
    )
    logger.info(f"Новая ставка: гонка #{race_id}, машина #{car_num}, юзер {u.id}, {stars}⭐.")


# ==============================================================================
# 14. КОПИЛКА (ОСТАТКИ < 15 ⭐) И ПРАВИЛА
# ==============================================================================
async def render_piggy_menu(user_id: int) -> Tuple[str, List[List[Dict[str, Any]]]]:
    user = await db.get_user(user_id)
    bal = user["piggy_balance"]
    text = (
        f"🐷 <b>Ваша копилка остатков</b>\n\n"
        f"⭐ Баланс копилки: <b>{bal} ⭐</b>\n"
        f"🏎 Всего ставок: <b>{user['total_bets']}</b>\n"
        f"🏆 Попаданий в ТОП-3: <b>{user['total_wins']}</b>\n"
        f"🎁 Получено подарков: <b>{user['gifts_received']}</b>\n\n"
        f"<i>Сюда попадает сдача от выигрышей (меньше цены минимального подарка 15 ⭐). "
        f"Как только накопится 15 ⭐ и больше — нажмите кнопку ниже, чтобы забрать подарок Telegram!</i>"
    )
    kb: List[List[Dict[str, Any]]] = []
    if bal >= 15:
        kb.append([{"text": f"🎁 Забрать подарок ({bal}⭐)", "callback_data": "claim_piggy", "style": "success"}])
    kb.append([{"text": "⬅️ Вернуться к гонке", "callback_data": "refresh_menu", "style": "primary"}])
    return text, kb


@router.message(Command("piggy"))
async def cmd_piggy(message: Message) -> None:
    if message.from_user:
        text, kb = await render_piggy_menu(message.from_user.id)
        await raw_api.send_styled_message(chat_id=message.chat.id, text=text, inline_keyboard=kb)


@router.callback_query(F.data == "open_piggy")
async def cb_open_piggy(callback: CallbackQuery) -> None:
    text, kb = await render_piggy_menu(callback.from_user.id)
    if callback.message:
        await raw_api.edit_styled_message(
            chat_id=callback.message.chat.id,
            message_id=callback.message.message_id,
            text=text,
            inline_keyboard=kb,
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
        gift_caption="🐷 Подарок из копилки Car Race (@cars_race_1)!",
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
        await raw_api.send_styled_message(
            chat_id=callback.message.chat.id,
            text=msg,
            inline_keyboard=[[{"text": "⬅️ В меню", "callback_data": "refresh_menu", "style": "primary"}]],
        )


@router.callback_query(F.data == "open_rules")
async def cb_open_rules(callback: CallbackQuery) -> None:
    text = (
        f"📖 <b>Правила гонок {CHANNEL_ID}</b>\n\n"
        f"1️⃣ <b>Заезд каждый час</b>: ставки открыты с XX:00 до XX:{BET_CLOSE_MINUTE:02d}, "
        f"а ровно в XX:00 видео гонки выходит в канале.\n"
        f"2️⃣ <b>1 машина = 1 игрок</b>: выбирай свободный номер от #1 до #10 и вводи любую ставку от {MIN_BET} до {MAX_BET} ⭐.\n"
        f"3️⃣ <b>Честный рандом</b>: 15-секундная гонка с обгонами и турбо-ускорениями — побеждает тот, кто первым пересёк финиш.\n"
        f"4️⃣ <b>Призы (80% от банка)</b>:\n"
        f"   🥇 1 место — <b>50%</b> призового фонда\n"
        f"   🥈 2 место — <b>30%</b> призового фонда\n"
        f"   🥉 3 место — <b>20%</b> призового фонда\n"
        f"   Призы автоматически прилетают <b>подарками Telegram</b>, а сдача (&lt; 15 ⭐) копится в вашей копилке.\n"
        f"5️⃣ <b>Возврат</b>: если на заезд набралось меньше {MIN_PARTICIPANTS} игроков — все Stars возвращаются автоматически!"
    )
    kb = [[{"text": "⬅️ Назад к машинам", "callback_data": "refresh_menu", "style": "primary"}]]
    if callback.message:
        await raw_api.edit_styled_message(
            chat_id=callback.message.chat.id,
            message_id=callback.message.message_id,
            text=text,
            inline_keyboard=kb,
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
    active_info = f"Гонка #{race['id']} ({race['status']})" if race else "нет"
    bets_now = len(await db.get_race_bets(race["id"])) if race else 0

    text = (
        f"🛠 <b>Админ-панель Car Race</b>\n\n"
        f"📢 Канал: <b>{CHANNEL_ID}</b>\n"
        f"🏁 Активный заезд: <b>{active_info}</b> ({bets_now}/{MAX_CARS} машин)\n"
        f"✅ Завершено гонок: <b>{stats['finished_races']}</b>\n"
        f"👥 Игроков в базе: <b>{stats['users_count']}</b>\n"
        f"⭐ Оборот реальных ставок: <b>{stats['real_volume']} ⭐</b> ({stats['real_bets']} ставок)\n\n"
        f"<b>Команды администратора:</b>\n"
        f"• /test_race — мгновенно запустить тестовую гонку (10 машин-ботов) в {CHANNEL_ID}\n"
        f"• /force_race — досрочно запустить текущий реальный заезд\n"
        f"• /announce — повторно отправить пост о наборе в {CHANNEL_ID}"
    )
    await message.answer(text)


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
```
