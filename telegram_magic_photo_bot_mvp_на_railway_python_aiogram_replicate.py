# ─────────────────────────────────────────────────────────────────────────────
# README (коротко)
# ─────────────────────────────────────────────────────────────────────────────
# Что это:
# MVP‑бот для «оживления» фото в Telegram. Принимает фото → вызывает модель 
# (через Replicate API) → возвращает короткое видео (mp4/gif).
# 
# Почему так:
# • Хостинг Railway: быстро, дешево, автодеплой из GitHub, https по умолчанию.
# • aiogram v3: надёжный Python‑фреймворк для Telegram.
# • Replicate API: внешнее GPU‑вычисление, не нужно поднимать свою видеокарту.
# • Хранение: по умолчанию ничего не сохраняем (GDPR‑френдли). При желании
#   подключите Supabase/S3 (см. TODO).
# 
# Флоу:
# 1) Пользователь присылает фото → бот получает публичный file_url через Telegram.
# 2) Бот отправляет URL в Replicate (модель Live Portrait/Face Animation).
# 3) Получает ссылку на готовое видео → забирает файл → отправляет пользователю.
# 
# Монетизация (MVP):
# • 1 бесплатная анимация / юзер. Далее — покупка пакета (TON/USDT/Stars).
# • В шаблоне есть простой лимитер «1 free per user».
# • Платёжный провайдер подключается позже (см. TODO в app.py).
# 
# Быстрый старт:
# 0) Создайте бота через @BotFather и получите BOT_TOKEN.
# 1) Зарегистрируйтесь на https://replicate.com, получите REPLICATE_API_TOKEN.
# 2) Сделайте форк репо с этим кодом → подключите к Railway.
# 3) В Railway добавьте переменные окружения из .env.sample.
# 4) Нажмите Deploy. Готово.
# 
# Примечание по моделям:
# В переменной REPLICATE_MODEL задайте конкретную модель «оживления портретов»,
# например один из Live Portrait/Face Animation форков на Replicate.
# Формат: `owner/model-name:version`.
# Пример: `cjwbw/live-portrait:xxx` (замените на актуальный тег вашей модели).
# 
# ─────────────────────────────────────────────────────────────────────────────
# ФАЙЛЫ ПРОЕКТА
# ─────────────────────────────────────────────────────────────────────────────

# ── .env.sample ──────────────────────────────────────────────────────────────
# BOT_TOKEN=123456:ABC...  # токен из @BotFather
# REPLICATE_API_TOKEN=r8_...
# REPLICATE_MODEL=owner/model:version
# ADMIN_USER_ID=0           # (опц.) ваш Telegram ID для /admin
# ALLOWED_CHAT_IDS=         # (опц.) CSV белого списка чатов (пусто = всем)
# MAX_FREE_ANIMS_PER_USER=1 # сколько бесплатных анимаций на юзера
# DOWNLOAD_TMP_DIR=/tmp     # временная папка


# ── requirements.txt ─────────────────────────────────────────────────────────
aiogram==3.13.1
python-dotenv==1.0.1
requests==2.32.3
pydantic==2.9.2
# FIX: в некоторых окружениях маркеры вида "; sys_platform != 'win32'" 
# читаются как синтаксическая ошибка. Ставим без маркера — на Railway (Linux)
# uvloop поддерживается и устанавливается корректно.
uvloop==0.20.0


# ── Dockerfile ───────────────────────────────────────────────────────────────
# Базовый образ
FROM python:3.11-slim

# Установка зависимостей системы (ffmpeg пригодится для постобработки)
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg curl && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# aiogram на long-polling, один процесс
CMD ["python", "app.py"]


# ── app.py ───────────────────────────────────────────────────────────────────
import os
import asyncio
import logging
from typing import Optional

from aiogram import Bot, Dispatcher, F
from aiogram.types import Message, FSInputFile
from aiogram.filters import CommandStart, Command
from aiogram.enums.parse_mode import ParseMode
from aiogram.client.default import DefaultBotProperties

from dotenv import load_dotenv

from limiter import FreeUsageLimiter
from processing import animate_photo_via_replicate, download_file

load_dotenv()

logging.basicConfig(level=logging.INFO,
                    format='[%(asctime)s] %(levelname)s:%(name)s:%(message)s')
logger = logging.getLogger("magicphotobot")

BOT_TOKEN = os.getenv("BOT_TOKEN")
REPLICATE_MODEL = os.getenv("REPLICATE_MODEL")
ADMIN_USER_ID = int(os.getenv("ADMIN_USER_ID", "0"))
ALLOWED_CHAT_IDS = [int(x) for x in os.getenv("ALLOWED_CHAT_IDS", "").split(',') if x]
MAX_FREE_ANIMS_PER_USER = int(os.getenv("MAX_FREE_ANIMS_PER_USER", "1"))
DOWNLOAD_TMP_DIR = os.getenv("DOWNLOAD_TMP_DIR", "/tmp")

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is not set")

bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()
limiter = FreeUsageLimiter(max_free=MAX_FREE_ANIMS_PER_USER)

WELCOME = (
    "<b>👋 Привет!</b> Это <b>MagicPhotoBot</b>.\n\n"
    "🪄 Пришли мне <b>фото</b>, и я оживлю его в стиле фильмов о Гарри Поттере.\n"
    "Первое оживление — <b>бесплатно</b>. Дальше — доступные пакеты.\n\n"
    "Подсказка: лучше всего работают портреты, где лицо прямо и хорошо освещено."
)

PRICING = (
    "<b>Тарифы:</b>\n"
    "• 1 бесплатное оживление\n"
    "• 3 анимации — 2$\n"
    "• 10 анимаций — 5$\n\n"
    "Оплата скоро: TON / USDT / Telegram Stars."
)

@dp.message(CommandStart())
async def on_start(message: Message):
    # Белый список чатов (опционально)
    if ALLOWED_CHAT_IDS and message.chat.id not in ALLOWED_CHAT_IDS:
        await message.answer("Бот временно доступен по инвайту. Напишите администратору.")
        return
    await message.answer(WELCOME)

@dp.message(Command("pricing"))
async def on_pricing(message: Message):
    await message.answer(PRICING)

@dp.message(Command("admin"))
async def on_admin(message: Message):
    if ADMIN_USER_ID and message.from_user and message.from_user.id == ADMIN_USER_ID:
        await message.answer(
            f"Users in memory: {limiter.users_count()} | Total anims: {limiter.total_count()}"
        )
    else:
        await message.answer("Недостаточно прав.")

@dp.message(F.photo)
async def on_photo(message: Message):
    user_id = message.from_user.id if message.from_user else 0

    # Лимит бесплатных анимаций
    if not limiter.can_use(user_id):
        await message.answer("Вы использовали бесплатное оживление. Оформите пакет: /pricing")
        return

    # Получаем самый большой размер фото
    photo = message.photo[-1]

    try:
        status = await message.answer("⚙️ Обрабатываю фото, это займёт ~20–60 секунд...")

        # 1) Получаем публичный file_url у Telegram (годится для запроса в Replicate)
        file_info = await bot.get_file(photo.file_id)
        file_url = f"https://api.telegram.org/file/bot{BOT_TOKEN}/{file_info.file_path}"

        # 2) Отправляем на анимацию
        video_url = await animate_photo_via_replicate(source_image_url=file_url)

        if not video_url:
            await status.edit_text("❌ Не удалось оживить фото. Попробуйте другое изображение.")
            return

        # 3) Скачиваем видео локально и отправляем пользователю
        tmp_video_path = os.path.join(DOWNLOAD_TMP_DIR, f"anim_{photo.file_unique_id}.mp4")
        await download_file(video_url, tmp_video_path)

        await bot.send_video(chat_id=message.chat.id, video=FSInputFile(tmp_video_path),
                             caption="Готово! Если понравилось — /pricing")

        # Отмечаем использование
        limiter.mark_used(user_id)

        try:
            os.remove(tmp_video_path)
        except Exception:
            pass

        await status.delete()

    except Exception as e:
        logger.exception("Animation failed: %s", e)
        await message.answer("⚠️ Произошла ошибка на обработке. Попробуйте ещё раз или другое фото.")


def main():
    asyncio.run(dp.start_polling(bot))

if __name__ == "__main__":
    main()


# ── processing.py ────────────────────────────────────────────────────────────
import os
import time
import asyncio
import logging
from typing import Optional

import requests

logger = logging.getLogger("processing")

REPLICATE_API_TOKEN = os.getenv("REPLICATE_API_TOKEN")
REPLICATE_MODEL = os.getenv("REPLICATE_MODEL")

REPLICATE_API_URL = "https://api.replicate.com/v1/predictions"
HEADERS = {
    "Authorization": f"Token {REPLICATE_API_TOKEN}" if REPLICATE_API_TOKEN else "",
    "Content-Type": "application/json"
}

async def animate_photo_via_replicate(source_image_url: str) -> Optional[str]:
    """Запрашивает анимацию у Replicate и возвращает URL готового видео (mp4/gif)."""
    if not REPLICATE_API_TOKEN or not REPLICATE_MODEL:
        logger.error("Replicate credentials/model are not set")
        return None

    # Входные параметры модели зависят от конкретной модели Live Portrait.
    # Ниже — общий пример, подправьте под выбранную модель.
    payload = {
        "version": REPLICATE_MODEL,
        "input": {
            "image": source_image_url,  # большинство моделей принимают 'image'/'source_image'
            # Доп. параметры под нужную модель, например:
            # "enhance_face": True,
            # "motion": "blink_smile",
        }
    }

    # 1) Создаём prediction
    r = requests.post(REPLICATE_API_URL, json=payload, headers=HEADERS, timeout=60)
    if r.status_code != 201:
        logger.error("Replicate create failed: %s %s", r.status_code, r.text)
        return None

    pred = r.json()
    get_url = pred.get("urls", {}).get("get")

    # 2) Ожидаем завершения
    for _ in range(120):  # до ~2 минут
        time.sleep(1)
        rr = requests.get(get_url, headers=HEADERS, timeout=30)
        data = rr.json()
        status = data.get("status")
        if status in ("succeeded", "failed", "canceled"):
            if status == "succeeded":
                # Большинство моделей возвращают массив output с ссылками на файлы
                out = data.get("output")
                if isinstance(out, list) and out:
                    # Ищем первый mp4/gif
                    for u in out:
                        if isinstance(u, str) and (u.endswith('.mp4') or u.endswith('.gif')):
                            return u
                    # если не нашли — вернём первый элемент
                    return out[0] if isinstance(out[0], str) else None
            else:
                logger.error("Replicate status: %s", status)
                return None
    return None

async def download_file(url: str, dst_path: str):
    """Простая загрузка файла по URL (в отдельном потоке, чтобы не блокировать event loop)."""
    loop = asyncio.get_running_loop()
    def _download():
        with requests.get(url, stream=True, timeout=120) as r:
            r.raise_for_status()
            with open(dst_path, 'wb') as f:
                for chunk in r.iter_content(chunk_size=8192):
                    if chunk:
                        f.write(chunk)
    await loop.run_in_executor(None, _download)


# ── limiter.py ───────────────────────────────────────────────────────────────
import time
from collections import defaultdict

class FreeUsageLimiter:
    """Наивный лимитер бесплатных использований в памяти процесса."""
    def __init__(self, max_free: int = 1):
        self.max_free = max_free
        self._usage = defaultdict(int)
        self._total = 0

    def can_use(self, user_id: int) -> bool:
        return self._usage[user_id] < self.max_free

    def mark_used(self, user_id: int):
        self._usage[user_id] += 1
        self._total += 1

    def users_count(self) -> int:
        return len(self._usage)

    def total_count(self) -> int:
        return self._total


# ── tests/smoke_test.py ─────────────────────────────────────────────────────
# Мини‑тесты, чтобы быстро проверить окружение и импорты.
# Запуск: python -m tests.smoke_test

import sys

def _assert(cond: bool, msg: str):
    if not cond:
        raise AssertionError(msg)

print("[smoke] Python:", sys.version)

# Импорты пакетов
try:
    import aiogram, requests, pydantic, dotenv
    print("[smoke] aiogram:", getattr(aiogram, "__version__", "?"))
    print("[smoke] requests:", requests.__version__)
    print("[smoke] pydantic:", pydantic.__version__)
except Exception as e:
    raise SystemExit(f"[smoke] Import error: {e}")

# Базовые проверки переменных окружения (не фейлим, если пусто в CI)
import os
bt = os.getenv("BOT_TOKEN", "")
if bt:
    _assert(':' in bt, "BOT_TOKEN выглядит странно — проверьте @BotFather токен")

print("[smoke] OK")


# ── railway.json (опционально) ──────────────────────────────────────────────
# {
#   "build": {
#     "builder": "Docker"
#   },
#   "deploy": {
#     "numReplicas": 1,
#     "restartPolicyType": "ON_FAILURE"
#   }
# }


# ── TODO (дорожная карта) ───────────────────────────────────────────────────
# 1) Подключить платёжку:
#    • Telegram Stars (встроенные покупки в Telegram)
#    • TON / USDT (@wallet pay) или крипто‑эквайринг через провайдера
#    • Stripe/LiqPay/Fondy на лендинге + выдача кодов активации в боте
# 2) Очередь задач (Redis) + воркер, если будет много запросов.
# 3) Хранилище результатов (S3/Supabase) и личный кабинет с историей.
# 4) Лицо‑сейфти: отклонять обработку для NSFW/насилия/политиков (по желанию).
# 5) Кастомные «движения»: пресеты motion (моргнуть/улыбка/кивок и т.п.).
# 6) Мульти‑язык (RU/UA/EN) и реферальная система.
