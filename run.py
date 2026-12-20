"""Запуск Telegram-бота: python run.py"""

from __future__ import annotations

import runpy
from pathlib import Path

BOT_FILE = Path(__file__).resolve().parent / "bot.py"

if __name__ == "__main__":
    runpy.run_path(str(BOT_FILE), run_name="__main__")
