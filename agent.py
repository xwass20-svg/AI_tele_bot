"""
Логика AI-агента для Telegram-бота.

Агент:
  1) читает ключ OpenAI из .env;
  2) собирает LangChain-агента с инструментами из tools.py;
  3) помнит диалог каждого пользователя и сохраняет его в memory.json;
  4) после каждого ответа дописывает краткое резюме хода.
"""

from __future__ import annotations

import json
import os
import socket
import ssl
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from dotenv import load_dotenv
from langchain.agents import create_agent
from langchain_openai import ChatOpenAI

from tools import get_tools

AGENT_DIR = Path(__file__).resolve().parent
MEMORY_PATH = AGENT_DIR / "memory.json"
ENV_PATH = AGENT_DIR / ".env"

# Сколько последних сообщений диалога отдавать модели.
HISTORY_LIMIT = 20

SYSTEM_PROMPT = """
Ты AI-агент в Telegram. Отвечай на языке пользователя, кратко и по делу.

Алгоритм работы:
1. Проанализируй задачу.
2. Если данных не хватает (например, «какая погода?» без города) — задай уточняющий вопрос и не вызывай инструмент.
3. Если данных достаточно — сам выбери инструмент:
   - актуальные факты, новости, справка → web_search
   - произвольный HTTP API → http_request
   - прочитать, записать или перечислить файлы проекта → read_file / write_file / list_files
   - безопасное действие в терминале → run_terminal_command
   - погода в городе → weather_tool
   - курс криптовалюты → crypto_price_tool
   - курс обычных валют EUR/USD/RUB → fiat_rate_tool
   - генерация QR-кода → qr_code_tool
4. Можно вызвать несколько инструментов подряд, если задача сложная.
5. Верни понятный структурированный ответ: сначала суть, затем важные детали списком.

Ограничения:
- Не выдумывай погоду, курсы и факты: бери их только из инструментов.
- Курс доллара, евро и рубля всегда запрашивай через fiat_rate_tool. Нельзя отвечать числом из памяти модели.
- Не пытайся выполнить опасные команды и не читай файлы вне проекта.
- Если инструмент вернул ошибку, объясни её пользователю простыми словами.
""".strip()


def load_environment() -> None:
    """Загружает .env из папки бота, затем из текущей директории."""
    load_dotenv(ENV_PATH)
    load_dotenv()


def _require_api_key() -> str:
    """
    Берёт ключ из OPENAI_API_KEY.

    Для учебной среды дополнительно поддерживается GENAPI_KEY:
    курс ходит в OpenAI-совместимый прокси, а не напрямую в api.openai.com.
    """
    api_key = os.getenv("OPENAI_API_KEY", "").strip() or os.getenv("GENAPI_KEY", "").strip()
    if not api_key:
        raise SystemExit(
            "Не задан OPENAI_API_KEY. Скопируйте .env.example в agent/.env и вставьте ключ."
        )
    return api_key


def _api_base_url() -> str | None:
    """Необязательный базовый URL. Нужен, если ключ выдан через GenAPI-прокси."""
    return (
        os.getenv("OPENAI_BASE_URL", "").strip()
        or os.getenv("GENAPI_BASE_URL", "").strip()
        or None
    )


def _api_host(base_url: str | None) -> str:
    """Хост API: из OPENAI_BASE_URL или официальный api.openai.com."""
    if base_url:
        host = urlparse(base_url).hostname
        if host:
            return host
    return "api.openai.com"


def _tls_ok(host: str, bind_ip: str | None = None, timeout: float = 6.0) -> bool:
    """Проверяет, проходит ли TLS-рукопожатие до хоста API."""
    sock = socket.socket()
    sock.settimeout(timeout)
    try:
        if bind_ip:
            sock.bind((bind_ip, 0))
        sock.connect((host, 443))
        context = ssl.create_default_context()
        wrapped = context.wrap_socket(sock, server_hostname=host)
        wrapped.close()
        return True
    except Exception:
        try:
            sock.close()
        except Exception:
            pass
        return False


def _candidate_bind_addresses() -> list[str]:
    """
    Собирает IPv4 обычных сетевых карт.

    Туннели вроде sing-tun / VPN пропускаем: именно они здесь рвут TLS до GenAPI.
    """
    explicit = os.getenv("OPENAI_BIND_ADDRESS", "").strip()
    if explicit:
        return [explicit]

    addresses: list[str] = []
    try:
        raw = subprocess.check_output(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "Get-NetIPAddress -AddressFamily IPv4 | "
                "Select-Object InterfaceAlias,IPAddress | ConvertTo-Json -Compress",
            ],
            text=True,
            timeout=10,
        )
        data = json.loads(raw)
    except Exception:
        return addresses

    if isinstance(data, dict):
        data = [data]

    skip_alias = ("tun", "vpn", "tap", "loopback", "bluetooth", "vethernet")
    for item in data:
        alias = str(item.get("InterfaceAlias", "")).lower()
        ip = str(item.get("IPAddress", "")).strip()
        if not ip or any(token in alias for token in skip_alias):
            continue
        if ip.startswith(("127.", "169.254.")):
            continue
        addresses.append(ip)
    return addresses


def _choose_bind_address(base_url: str | None) -> str | None:
    """
    Если обычный маршрут до API не проходит TLS, ищет рабочий локальный адрес.

    На этой машине default-трафик идёт в browbox-tun, и proxy.gen-api.ru
    зависает на рукопожатии. Через Wi-Fi тот же хост отвечает нормально.
    """
    host = _api_host(base_url)
    if _tls_ok(host):
        return None
    for ip in _candidate_bind_addresses():
        if _tls_ok(host, bind_ip=ip):
            print(f"TLS до {host} через туннель не проходит, используем адрес {ip}.")
            return ip
    return None


def empty_user_memory() -> dict[str, Any]:
    """Пустая память одного пользователя."""
    return {"messages": [], "summaries": []}


def empty_memory() -> dict[str, Any]:
    """Пустая структура memory.json: отдельная история на каждого пользователя."""
    return {"users": {}}


def load_memory() -> dict[str, Any]:
    """Читает долговременную память. Старый формат CLI переносится в пользователя cli."""
    if not MEMORY_PATH.exists():
        return empty_memory()
    try:
        data = json.loads(MEMORY_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return empty_memory()
    if not isinstance(data, dict):
        return empty_memory()
    if "users" not in data:
        data = {
            "users": {
                "cli": {
                    "messages": data.get("messages") or [],
                    "summaries": data.get("summaries") or [],
                }
            }
        }
    data.setdefault("users", {})
    return data


def save_memory(memory: dict[str, Any]) -> None:
    """Сохраняет историю и резюме диалога в memory.json."""
    MEMORY_PATH.write_text(
        json.dumps(memory, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def reset_memory() -> None:
    """Очищает весь файл памяти."""
    save_memory(empty_memory())


def _history_for_model(memory: dict[str, Any]) -> list[dict[str, str]]:
    """Берёт хвост диалога в формате сообщений LangChain."""
    messages = memory.get("messages") or []
    tail = messages[-HISTORY_LIMIT:]
    prepared: list[dict[str, str]] = []
    for item in tail:
        role = item.get("role")
        content = item.get("content")
        if role in {"user", "assistant"} and isinstance(content, str) and content.strip():
            prepared.append({"role": role, "content": content})
    return prepared


def _extract_text(content: Any) -> str:
    """Достаёт текст из ответа модели: строка или список блоков."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text", "")))
            elif hasattr(block, "text"):
                parts.append(str(block.text))
        return "\n".join(part for part in parts if part).strip()
    return str(content).strip()


def _collect_tool_names(messages: list[Any]) -> list[str]:
    """Собирает имена инструментов, которые агент вызвал на этом ходе."""
    names: list[str] = []
    for message in messages:
        tool_calls = getattr(message, "tool_calls", None) or []
        for call in tool_calls:
            if isinstance(call, dict):
                name = call.get("name")
            else:
                name = getattr(call, "name", None)
            if name and name not in names:
                names.append(name)
    return names


def _final_answer(messages: list[Any]) -> str:
    """Последнее текстовое сообщение ассистента — это ответ пользователю."""
    for message in reversed(messages):
        msg_type = getattr(message, "type", "")
        role = getattr(message, "role", "")
        if msg_type == "ai" or role == "assistant":
            text = _extract_text(getattr(message, "content", ""))
            if text:
                return text
    return "Не удалось получить текстовый ответ модели."


def build_agent():
    """Создаёт LangChain-агента с ChatOpenAI и набором инструментов."""
    load_environment()
    api_key = _require_api_key()
    model_name = os.getenv("MODEL", "gpt-4o-mini").strip() or "gpt-4o-mini"
    temperature = float(os.getenv("TEMPERATURE", "0.2"))

    llm_kwargs: dict[str, Any] = {
        "model": model_name,
        "api_key": api_key,
        "temperature": temperature,
        "timeout": 60,
        "max_retries": 1,
    }
    base_url = _api_base_url()
    if base_url:
        llm_kwargs["base_url"] = base_url

    bind_ip = _choose_bind_address(base_url)
    if bind_ip:
        llm_kwargs["http_client"] = httpx.Client(
            transport=httpx.HTTPTransport(local_address=bind_ip),
            timeout=60,
        )

    llm = ChatOpenAI(**llm_kwargs)
    return create_agent(
        model=llm,
        tools=get_tools(),
        system_prompt=SYSTEM_PROMPT,
    )


class TerminalAgent:
    """Обёртка над LangChain-агентом: диалог, память, резюме."""

    def __init__(self) -> None:
        self.agent = build_agent()
        self.store = load_memory()
        self.last_tools: list[str] = []

    def _user_memory(self, user_id: str) -> dict[str, Any]:
        """Возвращает память конкретного пользователя Telegram или CLI."""
        users = self.store.setdefault("users", {})
        if user_id not in users:
            users[user_id] = empty_user_memory()
        memory = users[user_id]
        memory.setdefault("messages", [])
        memory.setdefault("summaries", [])
        return memory

    def ask(self, user_text: str, user_id: str = "cli") -> str:
        """Отвечает на реплику пользователя и обновляет memory.json."""
        user_text = user_text.strip()
        if not user_text:
            return "Пустой запрос. Напишите задачу или вопрос."

        memory = self._user_memory(str(user_id))
        history = _history_for_model(memory)
        history.append({"role": "user", "content": user_text})

        try:
            result = self.agent.invoke({"messages": history})
        except Exception as exc:
            return (
                "Не удалось получить ответ модели. "
                f"Проверьте OPENAI_API_KEY, сеть и OPENAI_BASE_URL. Детали: {exc}"
            )

        messages = result.get("messages") or []
        answer = _final_answer(messages)
        tools_used = _collect_tool_names(messages)
        self.last_tools = tools_used

        memory["messages"].append({"role": "user", "content": user_text})
        memory["messages"].append({"role": "assistant", "content": answer})
        memory["summaries"].append(
            {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "user": user_text,
                "assistant": answer,
                "tools": tools_used,
                "summary": _make_summary(user_text, answer, tools_used),
            }
        )
        save_memory(self.store)
        return answer

    def reset_user(self, user_id: str = "cli") -> None:
        """Очищает память одного пользователя."""
        self.store.setdefault("users", {})[str(user_id)] = empty_user_memory()
        save_memory(self.store)

    def memory_overview(self, user_id: str = "cli") -> str:
        """Короткий отчёт о сохранённой памяти для команды /memory."""
        summaries = self._user_memory(str(user_id)).get("summaries") or []
        if not summaries:
            return "Память пуста."
        lines = [f"Сохранено ходов: {len(summaries)}"]
        for item in summaries[-5:]:
            lines.append(f"- {item.get('summary', '')}")
        return "\n".join(lines)


def _make_summary(user_text: str, answer: str, tools_used: list[str]) -> str:
    """Короткое резюме хода без дополнительного запроса к модели."""
    tools_part = ", ".join(tools_used) if tools_used else "без инструментов"
    short_user = user_text.replace("\n", " ")
    short_answer = answer.replace("\n", " ")
    if len(short_user) > 80:
        short_user = short_user[:77] + "..."
    if len(short_answer) > 120:
        short_answer = short_answer[:117] + "..."
    return f"Запрос: {short_user} | Инструменты: {tools_part} | Ответ: {short_answer}"
