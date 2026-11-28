# -*- coding: utf-8 -*-
"""
tracker.py - разовая проверка: есть ли игрок на серверах Squad / Rising Storm 2: Vietnam
(публичный API BattleMetrics) + уведомления в Telegram.

Рассчитан на запуск в GitHub Actions по расписанию: один запуск = одна проверка.
Состояние между запусками хранится в state.json (его коммитит workflow).

Единственная зависимость: requests
"""

import html
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

try:
    from zoneinfo import ZoneInfo
except ImportError:  # очень старый Python
    ZoneInfo = None

# ============================== НАСТРОЙКИ ================================
# Значения берутся из переменных окружения (GitHub Secrets / env в workflow).
# Если переменная не задана - используется значение по умолчанию справа.
TARGET_NICKNAME = (os.environ.get("TARGET_NICKNAME") or "PlayerName").strip()
GAME = (os.environ.get("GAME") or "squad").strip().lower()          # 'squad' или 'rs2vietnam'
NOTIFY_ON_LEAVE = (os.environ.get("NOTIFY_ON_LEAVE") or "true").strip().lower() in ("1", "true", "yes", "on")
TIMEZONE = (os.environ.get("TIMEZONE") or "UTC").strip()            # например "Europe/Moscow"

TELEGRAM_BOT_TOKEN = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
TELEGRAM_CHAT_ID = (os.environ.get("TELEGRAM_CHAT_ID") or "").strip()
BATTLEMETRICS_TOKEN = (os.environ.get("BATTLEMETRICS_TOKEN") or "").strip()  # необязательно

SEND_TEST = (os.environ.get("SEND_TEST") or "").strip().lower() == "true"    # ручной запуск с тестом
STATE_FILE = Path(os.environ.get("STATE_FILE") or "state.json")
# =========================================================================

BM_API = "https://api.battlemetrics.com"
VALID_GAMES = ("squad", "rs2vietnam")
GAME_TITLES = {"squad": "Squad", "rs2vietnam": "Rising Storm 2: Vietnam"}

MAX_CANDIDATES = 10     # сколько игроков с похожим ником проверяем за запуск
REQUEST_PAUSE = 1.2     # пауза между запросами (лимит публичного API ~60/мин)
MAX_RETRIES = 4
MAX_WAIT = 60           # максимум секунд ожидания при 429/5xx
HTTP_TIMEOUT = 20

PERMANENT_TG_ERRORS = {
    400: "неверный TELEGRAM_CHAT_ID.",
    401: "неверный TELEGRAM_BOT_TOKEN.",
    403: "бот заблокирован или ты ещё не нажал Start в диалоге с ботом.",
    404: "неверный TELEGRAM_BOT_TOKEN.",
}

_use_online_filter = True
_session = requests.Session()


class ApiError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def log(text):
    # ВАЖНО: ник игрока в логи не пишем - в публичном репозитории логи видны всем.
    print("[{}] {}".format(datetime.now(timezone.utc).strftime("%H:%M:%S"), text), flush=True)


def local_now():
    try:
        tz = ZoneInfo(TIMEZONE) if ZoneInfo else timezone.utc
    except Exception:
        tz = timezone.utc
    return datetime.now(tz).strftime("%Y-%m-%d %H:%M:%S %Z")


def h(value):
    return html.escape(str(value))


# ----------------------------- BattleMetrics -----------------------------

def api_get(path, params=None):
    """GET к BattleMetrics с повторами при сетевых сбоях, 5xx и HTTP 429."""
    headers = {"Accept": "application/json", "User-Agent": "bm-player-tracker/3.0"}
    if BATTLEMETRICS_TOKEN:
        headers["Authorization"] = "Bearer " + BATTLEMETRICS_TOKEN

    last_error = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = _session.get(BM_API + path, params=params, headers=headers, timeout=HTTP_TIMEOUT)

            if resp.status_code == 429:
                retry_after = resp.headers.get("Retry-After", "")
                wait = int(retry_after) if retry_after.isdigit() else 15 * attempt
                wait = min(wait, MAX_WAIT)
                log("Лимит запросов BattleMetrics (429). Жду {} сек...".format(wait))
                time.sleep(wait)
                last_error = ApiError(429, "Too Many Requests")
                continue

            if 500 <= resp.status_code < 600:
                wait = min(5 * attempt, MAX_WAIT)
                log("Ошибка сервера BattleMetrics ({}). Повтор через {} сек...".format(resp.status_code, wait))
                time.sleep(wait)
                last_error = ApiError(resp.status_code, "Server error")
                continue

            if resp.status_code >= 400:
                raise ApiError(resp.status_code, "HTTP {} для {}".format(resp.status_code, path))

            return resp.json()

        except ApiError:
            raise
        except requests.exceptions.RequestException as e:
            wait = min(5 * attempt, MAX_WAIT)
            log("Проблема с сетью ({}). Повтор через {} сек...".format(type(e).__name__, wait))
            time.sleep(wait)
            last_error = ApiError(0, type(e).__name__)
        except ValueError:
            time.sleep(3)
            last_error = ApiError(0, "Некорректный JSON в ответе")

    raise last_error or ApiError(0, "Неизвестная ошибка запроса")


def search_players():
    """Игроки с подходящим ником (частичное совпадение, регистр не важен)."""
    global _use_online_filter
    params = {"filter[search]": TARGET_NICKNAME, "page[size]": "100"}
    if _use_online_filter:
        params["filter[online]"] = "true"
    try:
        data = api_get("/players", params)
    except ApiError as e:
        if _use_online_filter and e.code in (400, 403, 422):
            log("API не принял filter[online], работаю без него.")
            _use_online_filter = False
            return search_players()
        raise

    target = TARGET_NICKNAME.lower()
    result = [p for p in data.get("data", [])
              if target in p.get("attributes", {}).get("name", "").lower()]
    return result[:MAX_CANDIDATES]


def find_online_server(player_id):
    """Сервер выбранной игры, на котором игрок онлайн прямо сейчас (или None)."""
    data = api_get("/players/{}".format(player_id), {"include": "server"})

    online_ids = set()
    rel = data.get("data", {}).get("relationships", {}).get("servers", {}).get("data", [])
    for item in rel:
        if item.get("meta", {}).get("online"):
            online_ids.add(item.get("id"))

    for inc in data.get("included", []):
        if inc.get("type") != "server":
            continue
        attrs = inc.get("attributes", {})
        if attrs.get("game") != GAME:
            continue
        if inc.get("id") in online_ids or inc.get("meta", {}).get("online"):
            return {"id": str(inc["id"]), "attributes": attrs}
    return None


def get_fresh_server_info(server):
    """Уточняет данные сервера (название, онлайн, IP:Port) через /servers/{id}."""
    try:
        time.sleep(REQUEST_PAUSE)
        data = api_get("/servers/{}".format(server["id"]))
        attrs = data.get("data", {}).get("attributes", {})
        if attrs:
            return attrs
    except ApiError:
        pass
    return server["attributes"]


def find_player_online():
    """Возвращает {'name', 'server_id', 'attrs'} или None, если игрока нет онлайн."""
    for p in search_players():
        time.sleep(REQUEST_PAUSE)
        server = find_online_server(p["id"])
        if server:
            return {
                "name": p["attributes"].get("name", "?"),
                "server_id": server["id"],
                "attrs": server["attributes"],
            }
    return None


# -------------------------------- Telegram -------------------------------

def tg_send(text):
    """Отправка в Telegram. Возвращает (успех, код_ответа). Токен в логи не попадает."""
    url = "https://api.telegram.org/bot{}/sendMessage".format(TELEGRAM_BOT_TOKEN)
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    code = 0
    for attempt in range(1, 4):
        try:
            resp = requests.post(url, data=payload, timeout=HTTP_TIMEOUT)
            code = resp.status_code
            if code == 200:
                return True, 200
            if code == 429:
                try:
                    wait = int(resp.json().get("parameters", {}).get("retry_after", 5))
                except Exception:
                    wait = 5
                time.sleep(min(wait, 30))
                continue
            if 500 <= code < 600:
                time.sleep(3 * attempt)
                continue
            return False, code
        except requests.exceptions.RequestException as e:
            log("Telegram недоступен ({}). Повтор...".format(type(e).__name__))
            time.sleep(3 * attempt)
    return False, code


def send_or_fail(text):
    """True - отправлено. False - временный сбой (повторим в следующий запуск).
    При неверном токене/Chat ID завершает скрипт с ошибкой, чтобы это было видно в Actions."""
    ok, code = tg_send(text)
    if ok:
        return True
    if code in PERMANENT_TG_ERRORS:
        log("ОШИБКА Telegram (код {}): {}".format(code, PERMANENT_TG_ERRORS[code]))
        sys.exit(1)
    log("Не удалось отправить сообщение в Telegram (код {}). Повторю при следующем запуске.".format(code))
    return False


# ---------------------------------- Состояние ----------------------------

def load_state():
    default = {"online": False, "server_id": None, "server_name": None}
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            default.update({k: data.get(k, default[k]) for k in default})
            default["online"] = bool(default["online"])
    except FileNotFoundError:
        pass
    except Exception as e:
        log("state.json повреждён ({}), начинаю с чистого состояния.".format(type(e).__name__))
    return default


def save_state(online, server_id, server_name):
    state = {
        "online": online,
        "server_id": server_id,
        "server_name": server_name,
        "updated_at": local_now(),
    }
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


# ----------------------------------- main --------------------------------

def check_config():
    problems = []
    if GAME not in VALID_GAMES:
        problems.append("GAME должен быть 'squad' или 'rs2vietnam'.")
    if not TARGET_NICKNAME or TARGET_NICKNAME == "PlayerName":
        problems.append("не задан секрет TARGET_NICKNAME.")
    if not TELEGRAM_BOT_TOKEN:
        problems.append("не задан секрет TELEGRAM_BOT_TOKEN.")
    if not TELEGRAM_CHAT_ID:
        problems.append("не задан секрет TELEGRAM_CHAT_ID.")
    if problems:
        for p in problems:
            log("ОШИБКА настройки: " + p)
        sys.exit(1)


def main():
    check_config()

    if SEND_TEST:
        if send_or_fail("✅ Трекер работает. Игра: {}. Проверка каждые ~5 минут.".format(
                h(GAME_TITLES[GAME]))):
            log("Тестовое сообщение отправлено.")

    prev = load_state()

    try:
        current = find_player_online()
    except ApiError as e:
        # временный сбой BattleMetrics - состояние не трогаем, просто выходим без ошибки
        log("Не удалось получить данные BattleMetrics ({}). Попробую в следующий запуск.".format(e))
        return

    if current:
        server_id = current["server_id"]
        already_there = prev["online"] and prev["server_id"] == server_id
        if already_there:
            log("Игрок онлайн на том же сервере - уведомление не нужно.")
            return

        switched = prev["online"] and prev["server_id"] != server_id
        attrs = get_fresh_server_info({"id": server_id, "attributes": current["attrs"]})
        server_name = attrs.get("name", "?")

        lines = [
            "🔄 <b>Игрок сменил сервер!</b>" if switched else "🟢 <b>Игрок онлайн!</b>",
            "👤 Ник: <b>{}</b>".format(h(current["name"])),
            "🎮 Игра: {}".format(h(GAME_TITLES[GAME])),
            "🖥 Сервер: {}".format(h(server_name)),
            "👥 Онлайн: {}/{}".format(h(attrs.get("players", "?")), h(attrs.get("maxPlayers", "?"))),
            "🌐 Адрес: <code>{}:{}</code>".format(h(attrs.get("ip", "?")), h(attrs.get("port", "?"))),
            "🕒 {}".format(h(local_now())),
        ]
        if switched and prev["server_name"]:
            lines.insert(4, "↩️ Был на: {}".format(h(prev["server_name"])))

        if send_or_fail("\n".join(lines)):
            save_state(True, server_id, server_name)
            log("Игрок найден, уведомление отправлено, состояние обновлено.")
        return

    # игрока нет онлайн
    if prev["online"]:
        if NOTIFY_ON_LEAVE:
            text = "🔴 Игрок вышел с сервера:\n{}\n🕒 {}".format(
                h(prev["server_name"] or "?"), h(local_now()))
            if not send_or_fail(text):
                return
        save_state(False, None, None)
        log("Игрок вышел, состояние обновлено.")
    else:
        log("Игрок не найден онлайн.")


if __name__ == "__main__":
    main()
