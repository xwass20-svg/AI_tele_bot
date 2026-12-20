# AI_tele_bot

Telegram-бот на aiogram 3 и LangChain. Понимает задачу на естественном языке, сам выбирает инструмент и хранит историю каждого пользователя в `memory.json`.

## Инструменты

1. Веб-поиск через DuckDuckGo
2. HTTP-запросы через `requests`
3. Чтение и запись файлов внутри папки бота
4. Ограниченные безопасные терминальные команды
5. Контекстная память в `memory.json`
6. Погода через Open-Meteo
7. Курс криптовалюты
8. Курс обычных валют EUR/USD/RUB по ЦБ РФ
9. Генерация QR-кодов: бот присылает PNG в чат

## Запуск

```powershell
pip install -r requirements.txt
copy .env.example .env
```

Откройте `.env` и вставьте свои ключи:

```env
BOT_TOKEN=токен_от_BotFather
OPENAI_API_KEY=ваш_ключ
OPENAI_BASE_URL=https://proxy.gen-api.ru/v1
MODEL=gpt-4o-mini
```

Затем:

```powershell
python run.py
```

Команды: `/start`, `/help`, `/memory`, `/reset`.

Файл `.env` в git не коммитится. В репозиторий входит только `.env.example`.

## Публикация на GitHub

```powershell
git init
git add .
git status
git commit -m "Add Telegram AI agent bot"
git branch -M main
git remote add origin https://github.com/xwass20-svg/AI_tele_bot.git
git push -u origin main
```

Перед `git commit` проверьте `git status`: в списке не должно быть `.env`.
