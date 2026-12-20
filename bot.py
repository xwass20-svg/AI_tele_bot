"""
Telegram-бот на базе AI-агента.

Запуск из папки AI_tele_bot:
  python bot.py

Перед стартом вставьте токен в .env:
  BOT_TOKEN=123456:ABC...
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import FSInputFile, Message

BOT_DIR = Path(__file__).resolve().parent
if str(BOT_DIR) not in sys.path:
    sys.path.insert(0, str(BOT_DIR))

from agent import TerminalAgent, load_environment  # noqa: E402
import tools as tools_module  # noqa: E402

TELEGRAM_MAX_MESSAGE_LEN = 4096

HELP_TEXT = """
Я AI-агент с инструментами. Напишите задачу обычным текстом.

Примеры:
  Какая погода в Москве?
  Сколько стоит Bitcoin в рублях?
  Какой курс доллара к рублю?
  Сгенерируй QR-код для https://gen-api.ru

Команды:
  /start  — приветствие
  /help   — эта справка
  /memory — последние ходы диалога
  /reset  — очистить вашу память
""".strip()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("telegram_agent")

dp = Dispatcher()
agent: TerminalAgent | None = None
user_locks: dict[int, asyncio.Lock] = {}


def _require_bot_token() -> str:
    """Читает токен Telegram-бота из .env. Пользователь вставляет его сам."""
    load_environment()
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit(
            "Не задан BOT_TOKEN. Вставьте токен бота в AI_tele_bot/.env и запустите снова."
        )
    return token


def _split_telegram_text(text: str) -> list[str]:
    """Режет длинный ответ на части не длиннее лимита Telegram."""
    if len(text) <= TELEGRAM_MAX_MESSAGE_LEN:
        return [text]
    chunks: list[str] = []
    rest = text
    while rest:
        chunks.append(rest[:TELEGRAM_MAX_MESSAGE_LEN])
        rest = rest[TELEGRAM_MAX_MESSAGE_LEN:]
    return chunks


def _user_lock(user_id: int) -> asyncio.Lock:
    """Один пользователь — один запрос за раз, чтобы не перемешать память."""
    if user_id not in user_locks:
        user_locks[user_id] = asyncio.Lock()
    return user_locks[user_id]


@dp.message(CommandStart())
async def cmd_start(message: Message) -> None:
    await message.answer(
        "Привет! Я AI-агент с инструментами: погода, курсы валют, "
        "криптовалюта, поиск, файлы и QR-коды.\n\n"
        + HELP_TEXT
    )


@dp.message(Command("help"))
async def cmd_help(message: Message) -> None:
    await message.answer(HELP_TEXT)


@dp.message(Command("memory"))
async def cmd_memory(message: Message) -> None:
    if message.from_user is None or agent is None:
        return
    await message.answer(agent.memory_overview(str(message.from_user.id)))


@dp.message(Command("reset"))
async def cmd_reset(message: Message) -> None:
    if message.from_user is None or agent is None:
        return
    agent.reset_user(str(message.from_user.id))
    await message.answer("Память очищена. Можно начать диалог заново.")


@dp.message(F.text)
async def handle_text(message: Message) -> None:
    """Обычный текст уходит агенту: он сам выбирает инструмент."""
    if message.from_user is None or agent is None or not message.text:
        return

    user_id = message.from_user.id
    user_text = message.text.strip()
    if not user_text:
        return

    await message.answer("Думаю...")
    tools_module.LAST_QR_PATH = None

    async with _user_lock(user_id):
        try:
            answer = await asyncio.to_thread(agent.ask, user_text, str(user_id))
        except Exception as exc:
            logger.exception("Ошибка агента")
            await message.answer(f"Не удалось обработать запрос: {exc}")
            return

        for chunk in _split_telegram_text(answer):
            await message.answer(chunk)

        qr_path = tools_module.LAST_QR_PATH
        if qr_path and Path(qr_path).exists() and "qr_code_tool" in agent.last_tools:
            await message.answer_photo(
                FSInputFile(qr_path),
                caption="QR-код",
            )


@dp.message()
async def handle_non_text(message: Message) -> None:
    await message.answer("Пожалуйста, отправьте текстовое сообщение.")


async def main() -> None:
    global agent
    token = _require_bot_token()
    agent = TerminalAgent()
    bot = Bot(token=token)
    logger.info("Telegram-бот запущен")
    try:
        await dp.start_polling(bot)
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
