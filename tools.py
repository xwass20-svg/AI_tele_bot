"""
Инструменты терминального агента.

Каждая функция ниже регистрируется в LangChain через декоратор @tool.
Агент сам выбирает нужный инструмент по смыслу запроса пользователя.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import socket
import subprocess
import sys
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests
from langchain.tools import tool

# Корень проекта: файлы и команды не должны выходить за папку бота.
PROJECT_ROOT = Path(__file__).resolve().parent
AGENT_DIR = Path(__file__).resolve().parent

HTTP_TIMEOUT = 20
SEARCH_MAX_RESULTS = 5
FILE_MAX_CHARS = 20_000
TERMINAL_TIMEOUT = 15

# Бесплатный геокодинг Open-Meteo: название города -> широта и долгота.
GEOCODING_URL = "https://geocoding-api.open-meteo.com/v1/search"
# Прогноз Open-Meteo. Параметр current_weather=true возвращает текущую погоду.
WEATHER_URL = "https://api.open-meteo.com/v1/forecast"
# CoinGecko без ключа. Если сеть блокирует этот хост, ниже есть запасной источник.
COINGECKO_URL = "https://api.coingecko.com/api/v3/simple/price"
# Бесплатные курсы обычных валют без ключа.
FIAT_RATES_URL = "https://open.er-api.com/v6/latest/{base}"
# Официальные курсы Банка России: для рубля это основной источник.
CBR_DAILY_URL = "https://www.cbr.ru/scripts/XML_daily.asp"
# Куда агент сохраняет PNG с QR-кодами.
QR_DIR = AGENT_DIR / "qr_codes"
# Последний созданный QR-код: Telegram-бот отправляет этот файл картинкой.
LAST_QR_PATH: str | None = None

# Короткие названия валют, которые пользователь может написать по-русски.
FIAT_ALIASES = {
    "usd": "USD",
    "доллар": "USD",
    "доллара": "USD",
    "долларов": "USD",
    "доллары": "USD",
    "$": "USD",
    "eur": "EUR",
    "евро": "EUR",
    "€": "EUR",
    "rub": "RUB",
    "rur": "RUB",
    "руб": "RUB",
    "рубль": "RUB",
    "рубля": "RUB",
    "рублей": "RUB",
    "рубли": "RUB",
}

# Коды погоды WMO, которые отдаёт Open-Meteo в поле weathercode.
WEATHER_CODES = {
    0: "ясно",
    1: "преимущественно ясно",
    2: "переменная облачность",
    3: "пасмурно",
    45: "туман",
    48: "изморозь",
    51: "лёгкая морось",
    53: "морось",
    55: "сильная морось",
    61: "небольшой дождь",
    63: "дождь",
    65: "сильный дождь",
    71: "небольшой снег",
    73: "снег",
    75: "сильный снег",
    77: "снежные зёрна",
    80: "ливень",
    81: "сильный ливень",
    82: "очень сильный ливень",
    85: "снегопад",
    86: "сильный снегопад",
    95: "гроза",
    96: "гроза с градом",
    99: "сильная гроза с градом",
}

# Для Binance: тикер монеты -> торговая пара к USDT.
BINANCE_SYMBOLS = {
    "bitcoin": "BTCUSDT",
    "btc": "BTCUSDT",
    "ethereum": "ETHUSDT",
    "eth": "ETHUSDT",
    "tether": "USDTUSDT",
    "usdt": "USDTUSDT",
    "binancecoin": "BNBUSDT",
    "bnb": "BNBUSDT",
    "solana": "SOLUSDT",
    "sol": "SOLUSDT",
    "ripple": "XRPUSDT",
    "xrp": "XRPUSDT",
    "cardano": "ADAUSDT",
    "ada": "ADAUSDT",
    "dogecoin": "DOGEUSDT",
    "doge": "DOGEUSDT",
    "toncoin": "TONUSDT",
    "ton": "TONUSDT",
}

# Разрешённые терминальные команды. Всё остальное агент выполнить не сможет.
ALLOWED_COMMANDS = {
    "dir",
    "ls",
    "pwd",
    "echo",
    "whoami",
    "hostname",
    "date",
    "time",
    "ver",
    "cd",
    "type",
    "cat",
    "python",
    "py",
    "pip",
    "git",
}

# Подкоманды git, которые только читают состояние репозитория.
ALLOWED_GIT_SUBCOMMANDS = {"status", "log", "diff", "branch", "rev-parse"}

# Символы, через которые можно склеить опасную вторую команду.
DANGEROUS_SHELL_CHARS = re.compile(r"[|&;<>`$]")


def _http_get(url: str, params: dict[str, Any] | None = None) -> requests.Response:
    """GET-запрос с единым таймаутом и User-Agent."""
    headers = {
        "Accept": "application/json,text/plain,*/*",
        "User-Agent": "local-terminal-agent/1.0",
    }
    response = requests.get(url, params=params, headers=headers, timeout=HTTP_TIMEOUT)
    response.raise_for_status()
    return response


def _safe_path(path: str) -> Path:
    """
    Превращает путь в абсолютный и проверяет, что он внутри проекта.

    Так инструмент чтения/записи не сможет открыть системные файлы.
    """
    raw = Path(path.strip() or ".")
    candidate = raw if raw.is_absolute() else (PROJECT_ROOT / raw)
    resolved = candidate.resolve()
    try:
        resolved.relative_to(PROJECT_ROOT)
    except ValueError as exc:
        raise ValueError(
            f"Путь '{path}' выходит за пределы проекта {PROJECT_ROOT}."
        ) from exc
    return resolved


def geocode_city(city: str) -> dict[str, Any]:
    """Находит координаты города через Open-Meteo Geocoding API."""
    city = city.strip()
    if not city:
        raise ValueError("Не указано название города.")

    response = _http_get(
        GEOCODING_URL,
        params={"name": city, "count": 1, "language": "ru", "format": "json"},
    )
    payload = response.json()
    results = payload.get("results") or []
    if not results:
        raise ValueError(f"Город '{city}' не найден. Уточните название.")

    place = results[0]
    return {
        "name": place.get("name", city),
        "country": place.get("country", ""),
        "latitude": place["latitude"],
        "longitude": place["longitude"],
        "timezone": place.get("timezone", ""),
    }


def get_weather(city: str) -> str:
    """
    Возвращает текущую погоду в городе.

    Сначала город превращается в координаты, затем запрашивается
    https://api.open-meteo.com/v1/forecast?latitude=...&longitude=...&current_weather=true
    """
    place = geocode_city(city)
    response = _http_get(
        WEATHER_URL,
        params={
            "latitude": place["latitude"],
            "longitude": place["longitude"],
            "current_weather": "true",
        },
    )
    current = response.json().get("current_weather") or {}
    if not current:
        raise RuntimeError("Open-Meteo не вернул блок current_weather.")

    code = int(current.get("weathercode", -1))
    condition = WEATHER_CODES.get(code, f"код погоды {code}")
    location = place["name"]
    if place["country"]:
        location = f"{location}, {place['country']}"

    return (
        f"Погода: {location}\n"
        f"Температура: {current.get('temperature')} °C\n"
        f"Ветер: {current.get('windspeed')} км/ч, направление {current.get('winddirection')}°\n"
        f"Условия: {condition}\n"
        f"Время наблюдения: {current.get('time')}"
    )


def _normalize_coin(coin: str) -> str:
    """Приводит название монеты к идентификатору CoinGecko."""
    value = coin.strip().lower()
    aliases = {
        "btc": "bitcoin",
        "eth": "ethereum",
        "bnb": "binancecoin",
        "sol": "solana",
        "xrp": "ripple",
        "ada": "cardano",
        "doge": "dogecoin",
        "ton": "toncoin",
        "usdt": "tether",
    }
    return aliases.get(value, value)


def _price_from_coingecko(coin_id: str, currency: str) -> float:
    """Основной источник: CoinGecko simple/price без API-ключа."""
    response = _http_get(
        COINGECKO_URL,
        params={"ids": coin_id, "vs_currencies": currency},
    )
    payload = response.json()
    price = payload.get(coin_id, {}).get(currency)
    if price is None:
        raise RuntimeError(
            f"CoinGecko не вернул цену для coin='{coin_id}', currency='{currency}'."
        )
    return float(price)


def _usd_price_from_binance(coin_id: str) -> float:
    """Запасной источник цены в USD, если CoinGecko недоступен."""
    symbol = BINANCE_SYMBOLS.get(coin_id)
    if not symbol:
        raise RuntimeError(f"Для монеты '{coin_id}' нет запасного тикера Binance.")
    if symbol == "USDTUSDT":
        return 1.0
    response = _http_get(
        "https://api.binance.com/api/v3/ticker/price",
        params={"symbol": symbol},
    )
    return float(response.json()["price"])


def _convert_usd(amount_usd: float, currency: str) -> float:
    """Переводит долларовую цену в другую валюту. Для рубля берёт курс ЦБ."""
    if currency == "usd":
        return amount_usd
    if currency.lower() == "rub":
        return amount_usd * get_fiat_rate("USD", "RUB")
    response = _http_get("https://open.er-api.com/v6/latest/USD")
    rate = response.json().get("rates", {}).get(currency.upper())
    if rate is None:
        raise RuntimeError(f"Не удалось получить курс USD -> {currency.upper()}.")
    return amount_usd * float(rate)


def _normalize_fiat(code: str) -> str:
    """Приводит USD/EUR/RUB и русские названия к трёхбуквенному коду."""
    value = code.strip().lower()
    if not value:
        raise ValueError("Не указана валюта.")
    if value in FIAT_ALIASES:
        return FIAT_ALIASES[value]
    if len(value) == 3 and value.isalpha():
        return value.upper()
    raise ValueError(
        f"Не понял валюту '{code}'. Используйте USD, EUR, RUB или их названия."
    )


def _cbr_rates_to_rub() -> tuple[str, dict[str, float]]:
    """Читает официальные курсы ЦБ РФ: сколько рублей стоит 1 единица валюты."""
    response = requests.get(
        CBR_DAILY_URL,
        headers={"User-Agent": "local-terminal-agent/1.0"},
        timeout=HTTP_TIMEOUT,
    )
    response.raise_for_status()
    response.encoding = "windows-1251"
    root = ET.fromstring(response.text)
    rates = {"RUB": 1.0}
    for node in root.findall("Valute"):
        code = (node.findtext("CharCode") or "").upper()
        nominal_raw = (node.findtext("Nominal") or "1").replace(",", ".")
        value_raw = (node.findtext("VunitRate") or node.findtext("Value") or "").replace(",", ".")
        if not code or not value_raw:
            continue
        nominal = float(nominal_raw)
        value = float(value_raw)
        # VunitRate уже дан за 1 единицу; если его нет, делим Value на Nominal.
        rates[code] = value if node.findtext("VunitRate") else value / nominal
    return root.attrib.get("Date", ""), rates


def _fiat_rate_from_market(base_code: str, quote_code: str) -> float:
    """Запасной рыночный курс, если ЦБ недоступен или валюты нет в его списке."""
    response = _http_get(FIAT_RATES_URL.format(base=base_code))
    payload = response.json()
    if payload.get("result") not in {None, "success"}:
        raise RuntimeError(f"Сервис курсов вернул ошибку для {base_code}.")
    rate = (payload.get("rates") or {}).get(quote_code)
    if rate is None:
        raise RuntimeError(f"Нет курса {base_code} -> {quote_code}.")
    return float(rate)


def get_fiat_rate(base: str, quote: str) -> float:
    """
    Возвращает курс обычной валюты: сколько единиц quote дают за 1 base.

    Для пар с рублём используется официальный курс ЦБ РФ.
    Пример: get_fiat_rate("USD", "RUB") -> 83.4458
    """
    rate, _source = get_fiat_rate_with_source(base, quote)
    return rate


def get_fiat_rate_with_source(base: str, quote: str) -> tuple[float, str]:
    """Возвращает курс и короткое описание источника."""
    base_code = _normalize_fiat(base)
    quote_code = _normalize_fiat(quote)
    if base_code == quote_code:
        return 1.0, "одинаковые валюты"

    if "RUB" in {base_code, quote_code}:
        try:
            date, rates = _cbr_rates_to_rub()
            if base_code not in rates or quote_code not in rates:
                raise RuntimeError("ЦБ не публикует одну из валют пары.")
            rate = rates[base_code] / rates[quote_code]
            source = f"ЦБ РФ на {date}" if date else "ЦБ РФ"
            return rate, source
        except Exception:
            pass

    return _fiat_rate_from_market(base_code, quote_code), "рыночный курс"


def generate_qr_code(text: str, filename: str = "") -> str:
    """
    Создаёт PNG с QR-кодом и возвращает путь к файлу.

    text — строка, которую нужно закодировать: ссылка, текст, реквизиты.
    filename — необязательное имя файла без выхода из папки проекта.
    """
    import qrcode

    payload = text.strip()
    if not payload:
        raise ValueError("Пустой текст для QR-кода.")

    QR_DIR.mkdir(parents=True, exist_ok=True)
    if filename.strip():
        name = Path(filename.strip()).name
        if not name.lower().endswith(".png"):
            name += ".png"
    else:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        name = f"qr_{stamp}.png"

    path = _safe_path(str(QR_DIR / name))
    image = qrcode.make(payload)
    image.save(path)
    global LAST_QR_PATH
    LAST_QR_PATH = str(path)
    return str(path)


def get_crypto_price(coin: str, currency: str) -> float:
    """
    Возвращает цену криптовалюты как число.

    Пример: get_crypto_price("bitcoin", "usd") -> 46494.16
    Сначала пробует CoinGecko, при блокировке берёт цену с Binance.
    """
    coin_id = _normalize_coin(coin)
    currency_id = currency.strip().lower()
    if not coin_id:
        raise ValueError("Не указана криптовалюта.")
    if not currency_id:
        raise ValueError("Не указана валюта.")

    try:
        return _price_from_coingecko(coin_id, currency_id)
    except Exception:
        usd_price = _usd_price_from_binance(coin_id)
        return round(_convert_usd(usd_price, currency_id), 8)


def _search_web(query: str) -> list[dict[str, str]]:
    """Ищет в DuckDuckGo. Если основной backend пустой, пробует запасные."""
    try:
        from ddgs import DDGS
    except ImportError:  # старое имя пакета из задания
        from duckduckgo_search import DDGS  # type: ignore

    backends = ("auto", "bing", "yandex")
    last_error: Exception | None = None
    for backend in backends:
        try:
            results = DDGS().text(
                query,
                region="ru-ru",
                max_results=SEARCH_MAX_RESULTS,
                backend=backend,
            )
            if results:
                return list(results)
        except Exception as exc:  # сеть/лимиты поиска не должны ронять агента
            last_error = exc
    if last_error:
        raise RuntimeError(f"Поиск не удался: {last_error}") from last_error
    return []


def _format_search_results(results: list[dict[str, str]]) -> str:
    if not results:
        return "Поиск ничего не нашёл. Уточните запрос."
    lines = []
    for index, item in enumerate(results, start=1):
        title = item.get("title") or "без названия"
        href = item.get("href") or item.get("url") or ""
        if href.startswith("/"):
            href = "https://duckduckgo.com" + href
        body = item.get("body") or item.get("description") or ""
        lines.append(f"{index}. {title}\n   {href}\n   {body}")
    return "\n".join(lines)


def _is_command_allowed(command: str) -> tuple[bool, str]:
    """Проверяет, что команда безопасна: без цепочек и только из белого списка."""
    stripped = command.strip()
    if not stripped:
        return False, "Пустая команда."
    if DANGEROUS_SHELL_CHARS.search(stripped):
        return False, "Команда содержит запрещённые символы оболочки."

    try:
        parts = shlex.split(stripped, posix=os.name != "nt")
    except ValueError:
        return False, "Не удалось разобрать команду."
    if not parts:
        return False, "Пустая команда."

    executable = Path(parts[0]).name.lower()
    if executable.endswith(".exe"):
        executable = executable[:-4]
    if executable not in ALLOWED_COMMANDS:
        allowed = ", ".join(sorted(ALLOWED_COMMANDS))
        return False, f"Команда '{executable}' запрещена. Разрешены: {allowed}."

    if executable == "git":
        sub = parts[1].lower() if len(parts) > 1 else ""
        if sub not in ALLOWED_GIT_SUBCOMMANDS:
            allowed = ", ".join(sorted(ALLOWED_GIT_SUBCOMMANDS))
            return False, f"Для git разрешены только: {allowed}."

    if executable in {"python", "py"}:
        # Разрешаем только безопасные справочные вызовы, без запуска произвольных скриптов.
        args = [item.lower() for item in parts[1:]]
        if args not in (["--version"], ["-v"], ["-V".lower()]):
            return False, "Python можно вызывать только как 'python --version'."

    if executable == "pip":
        args = [item.lower() for item in parts[1:]]
        if not args or args[0] not in {"--version", "list", "show"}:
            return False, "pip можно вызывать только как pip --version / pip list / pip show."

    return True, ""


# ---------------------------------------------------------------------------
# LangChain-инструменты. Их видит модель и выбирает сама.
# ---------------------------------------------------------------------------


@tool
def web_search(query: str) -> str:
    """Ищет актуальную информацию в интернете через DuckDuckGo.

    Используй, когда нужны факты, новости, справка или данные,
    которых нет в других инструментах. query — поисковый запрос.
    """
    try:
        return _format_search_results(_search_web(query))
    except Exception as exc:
        return f"Ошибка веб-поиска: {exc}"


@tool
def http_request(url: str, method: str = "GET", body: str = "") -> str:
    """Выполняет HTTP-запрос через библиотеку requests.

    url — полный адрес http/https.
    method — GET или POST.
    body — необязательное JSON-тело для POST.
    """
    parsed = urlparse(url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return "Разрешены только полные URL со схемой http или https."

    verb = method.strip().upper() or "GET"
    if verb not in {"GET", "POST"}:
        return "Поддерживаются только методы GET и POST."

    headers = {
        "Accept": "application/json,text/plain,*/*",
        "User-Agent": "local-terminal-agent/1.0",
    }
    try:
        if verb == "GET":
            response = requests.get(url, headers=headers, timeout=HTTP_TIMEOUT)
        else:
            payload: Any = None
            if body.strip():
                payload = json.loads(body)
            response = requests.post(
                url, headers=headers, json=payload, timeout=HTTP_TIMEOUT
            )
        text = response.text
        if len(text) > FILE_MAX_CHARS:
            text = text[:FILE_MAX_CHARS] + "\n...[ответ обрезан]"
        return f"HTTP {response.status_code}\n{text}"
    except json.JSONDecodeError:
        return "Тело POST должно быть корректным JSON."
    except Exception as exc:
        return f"Ошибка HTTP-запроса: {exc}"


@tool
def read_file(path: str) -> str:
    """Читает текстовый файл внутри проекта.

    path — относительный путь от корня проекта или абсолютный путь внутри него.
    """
    try:
        target = _safe_path(path)
        if not target.exists():
            return f"Файл не найден: {target}"
        if not target.is_file():
            return f"Это не файл: {target}"
        text = target.read_text(encoding="utf-8")
        if len(text) > FILE_MAX_CHARS:
            text = text[:FILE_MAX_CHARS] + "\n...[файл обрезан]"
        return text
    except Exception as exc:
        return f"Ошибка чтения файла: {exc}"


@tool
def write_file(path: str, content: str) -> str:
    """Записывает текст в файл внутри проекта. Создаёт папки при необходимости.

    path — путь к файлу.
    content — новое содержимое файла целиком.
    """
    try:
        target = _safe_path(path)
        if target.name == ".env":
            return "Запись в .env запрещена: там хранятся ключи."
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return f"Файл записан: {target} ({len(content)} символов)."
    except Exception as exc:
        return f"Ошибка записи файла: {exc}"


@tool
def list_files(path: str = ".") -> str:
    """Показывает список файлов и папок внутри проекта.

    path — каталог относительно корня проекта. По умолчанию корень проекта.
    """
    try:
        target = _safe_path(path)
        if not target.exists():
            return f"Каталог не найден: {target}"
        if not target.is_dir():
            return f"Это не каталог: {target}"
        entries = sorted(target.iterdir(), key=lambda item: (not item.is_dir(), item.name.lower()))
        if not entries:
            return f"Каталог пуст: {target}"
        lines = []
        for item in entries[:200]:
            mark = "/" if item.is_dir() else ""
            lines.append(f"{item.name}{mark}")
        return "\n".join(lines)
    except Exception as exc:
        return f"Ошибка списка файлов: {exc}"


@tool
def run_terminal_command(command: str) -> str:
    """Выполняет ограниченную безопасную терминальную команду.

    Разрешены только справочные команды: dir, ls, pwd, echo, whoami,
    hostname, date, type, git status/log/diff, python --version, pip list.
    command — одна команда без |, &, ; и перенаправлений.
    """
    allowed, reason = _is_command_allowed(command)
    if not allowed:
        return reason

    try:
        parts = shlex.split(command.strip(), posix=os.name != "nt")
        executable = Path(parts[0]).name.lower().removesuffix(".exe")

        # Встроенные команды Windows удобнее выполнить своими силами.
        if executable in {"pwd", "cd"} and len(parts) == 1:
            return str(PROJECT_ROOT)
        if executable in {"dir", "ls"}:
            target = _safe_path(parts[1] if len(parts) > 1 else ".")
            return list_files.invoke({"path": str(target)})
        if executable in {"type", "cat"}:
            if len(parts) < 2:
                return "Укажите путь к файлу."
            return read_file.invoke({"path": parts[1]})
        if executable == "echo":
            return " ".join(parts[1:])
        if executable == "whoami":
            return os.getenv("USERNAME") or os.getenv("USER") or "unknown"
        if executable == "hostname":
            return socket.gethostname()
        if executable == "date":
            return datetime.now().strftime("%Y-%m-%d")
        if executable == "time":
            return datetime.now().strftime("%H:%M:%S")
        if executable == "ver":
            return f"{sys.platform}, Python {sys.version.split()[0]}"

        completed = subprocess.run(
            parts,
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            timeout=TERMINAL_TIMEOUT,
            shell=False,
            encoding="utf-8",
            errors="replace",
        )
        output = (completed.stdout or "") + (completed.stderr or "")
        output = output.strip() or f"Команда завершилась с кодом {completed.returncode}."
        if len(output) > FILE_MAX_CHARS:
            output = output[:FILE_MAX_CHARS] + "\n...[вывод обрезан]"
        return output
    except subprocess.TimeoutExpired:
        return f"Команда превысила лимит {TERMINAL_TIMEOUT} секунд."
    except Exception as exc:
        return f"Ошибка выполнения команды: {exc}"


@tool
def weather_tool(city: str) -> str:
    """Узнаёт текущую погоду в городе: температуру, ветер и условия.

    city — название города, например 'Москва' или 'Berlin'.
    Если город не назван, не вызывай инструмент: сначала уточни город.
    """
    try:
        return get_weather(city)
    except Exception as exc:
        return f"Не удалось получить погоду: {exc}"


@tool
def crypto_price_tool(coin: str, currency: str = "usd") -> str:
    """Узнаёт текущий курс криптовалюты.

    coin — название или тикер: bitcoin, btc, ethereum, eth.
    currency — валюта котировки: usd, eur, rub.
    """
    try:
        price = get_crypto_price(coin, currency)
        coin_id = _normalize_coin(coin)
        currency_id = currency.strip().lower()
        return f"Курс {coin_id}: {price} {currency_id.upper()}"
    except Exception as exc:
        return f"Не удалось получить курс: {exc}"


@tool
def fiat_rate_tool(base: str, quote: str, amount: float = 1.0) -> str:
    """Узнаёт курс обычных валют: доллар, евро, рубль и другие фиатные валюты.

    Всегда вызывай этот инструмент, если спрашивают курс доллара, евро или рубля.
    Нельзя отвечать курсом по памяти модели.
    Для рубля инструмент берёт официальный курс ЦБ РФ.

    base — исходная валюта: USD, EUR, RUB, доллар, евро, рубль.
    quote — валюта, в которую нужно перевести.
    amount — сумма в исходной валюте, по умолчанию 1.
    Если не сказано, какая пара нужна, не вызывай инструмент: сначала уточни валюты.
    """
    try:
        rate, source = get_fiat_rate_with_source(base, quote)
        base_code = _normalize_fiat(base)
        quote_code = _normalize_fiat(quote)
        converted = round(float(amount) * rate, 4)
        return (
            f"Источник: {source}\n"
            f"Курс {base_code}/{quote_code}: {round(rate, 4)}\n"
            f"{amount} {base_code} = {converted} {quote_code}"
        )
    except Exception as exc:
        return f"Не удалось получить курс валют: {exc}"


@tool
def qr_code_tool(text: str, filename: str = "") -> str:
    """Генерирует QR-код в PNG и сохраняет файл в папку agent/qr_codes.

    text — содержимое кода: ссылка, текст, телефон, Wi-Fi строка.
    filename — необязательное имя файла, например ticket.png.
    Если не сказано, что кодировать, не вызывай инструмент: сначала уточни текст.
    """
    try:
        path = generate_qr_code(text, filename)
        return f"QR-код сохранён: {path}\nСодержимое: {text.strip()}"
    except Exception as exc:
        return f"Не удалось создать QR-код: {exc}"


def get_tools() -> list:
    """Список инструментов, который агент получает при запуске."""
    return [
        web_search,
        http_request,
        read_file,
        write_file,
        list_files,
        run_terminal_command,
        weather_tool,
        crypto_price_tool,
        fiat_rate_tool,
        qr_code_tool,
    ]
