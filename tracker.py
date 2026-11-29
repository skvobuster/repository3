# -*- coding: utf-8 -*-
"""
tracker.py - разовая проверка нескольких целей (игра + ник) за один запуск.
Игры: Squad, Rising Storm 2: Vietnam, Garry's Mod.
Источники: публичный API BattleMetrics и (по желанию) прямой опрос серверов через A2S.
Уведомления - в Telegram. Состояние по каждой цели хранится в state.json.

Зависимости: requests, python-a2s
"""

import copy
import hashlib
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
except ImportError:
    ZoneInfo = None

try:
    import a2s
except ImportError:
    a2s = None

# ============================ СПИСОК ЦЕЛЕЙ ================================
# Каждая цель: игра + ник. Поля:
#   "game"           - 'squad', 'rs2vietnam' или 'gmod'
#   "nickname"       - ник или его часть (регистр не важен)
#   "direct_servers" - (необязательно) список "ip:port" для прямого опроса через A2S.
#                      Нужен порт ЗАПРОСОВ (query port), у GMod обычно совпадает с игровым.
#                      Если игрок не найден на этих серверах - идёт поиск через BattleMetrics.
#
# Чтобы НЕ светить ники в публичном репозитории, лучше задать цели секретом TARGETS_JSON
# (тот же формат, но в JSON). Если секрет задан, список ниже игнорируется.
TARGETS = [
    {"game": "rs2vietnam", "nickname": "НикДруга"},
    {"game": "gmod", "nickname": "НикДруга", "direct_servers": ["1.2.3.4:27015"]},
    {"game": "squad", "nickname": "НикДруга"},
]
# =========================================================================

# Прочие настройки (обычно задаются в workflow через env)
NOTIFY_ON_LEAVE = (os.environ.get("NOTIFY_ON_LEAVE") or "true").strip().lower() in ("1", "true", "yes", "on")
TIMEZONE = (os.environ.get("TIMEZONE") or "Europe/Moscow").strip()
TELEGRAM_BOT_TOKEN = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
TELEGRAM_CHAT_ID = (os.environ.get("TELEGRAM_CHAT_ID") or "").strip()
BATTLEMETRICS_TOKEN = (os.environ.get("BATTLEMETRICS_TOKEN") or "").strip()  # необязательно
SEND_TEST = (os.environ.get("SEND_TEST") or "").strip().lower() == "true"
STATE_FILE = Path(os.environ.get("STATE_FILE") or "state.json")

PLACEHOLDER_NICK = "НикДруга"

GAMES = {
    "squad": {"title": "Squad", "short": "Squad", "console": "open"},
    "rs2vietnam": {"title": "Rising Storm 2: Vietnam", "short": "RS2V", "console": "open"},
    "gmod": {"title": "Garry's Mod", "short": "GMod", "console": "connect"},
}

BM_API = "https://api.battlemetrics.com"
MAX_CANDIDATES = 10     # сколько игроков с похожим ником проверяем на одну цель
REQUEST_PAUSE = 1.2     # минимум секунд между запросами к BattleMetrics (лимит ~60/мин)
MAX_RETRIES = 4
MAX_WAIT = 60
HTTP_TIMEOUT = 20
A2S_TIMEOUT = 4.0

PERMANENT_TG_ERRORS = {
    400: "неверный TELEGRAM_CHAT_ID.",
    401: "неверный TELEGRAM_BOT_TOKEN.",
    403: "бот заблокирован или ты ещё не нажал Start в диалоге с ботом.",
    404: "неверный TELEGRAM_BOT_TOKEN.",
}

_session = requests.Session()
_last_bm_call = 0.0
_bm_down = False              # если BattleMetrics упал надолго - остальные запросы пропускаем
_use_online_filter = True
_search_cache = {}            # ник -> список найденных игроков
_online_cache = {}            # id игрока -> список серверов, где он онлайн


class ApiError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class TelegramConfigError(Exception):
    pass


# ------------------------------- утилиты ---------------------------------

def log(text):
    # Ники в логи не пишем: в публичном репозитории логи видны всем.
    print("[{}] {}".format(datetime.now(timezone.utc).strftime("%H:%M:%S"), text), flush=True)


def h(value):
    return html.escape(str(value))


def now_utc():
    return datetime.now(timezone.utc)


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(text):
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def fmt_local(dt=None):
    dt = dt or now_utc()
    try:
        tz = ZoneInfo(TIMEZONE) if ZoneInfo else timezone.utc
    except Exception:
        tz = timezone.utc
    return dt.astimezone(tz).strftime("%d.%m.%Y %H:%M:%S %Z")


def fmt_duration(start_iso):
    start = parse_iso(start_iso)
    if not start:
        return None
    minutes = int((now_utc() - start).total_seconds() // 60)
    if minutes < 1:
        return "меньше минуты"
    hours, mins = divmod(minutes, 60)
    if hours and mins:
        return "≈ {} ч {} мин".format(hours, mins)
    if hours:
        return "≈ {} ч".format(hours)
    return "≈ {} мин".format(mins)


def parse_address(text):
    host, _, port = str(text).strip().rpartition(":")
    if not host or not port.isdigit():
        raise ValueError("нужен формат ip:port")
    return host, int(port)


def server_identity(ip, port, fallback_id):
    """Единый идентификатор сервера (ip:port), одинаковый для A2S и BattleMetrics."""
    if ip and port:
        return "{}:{}".format(ip, port).lower()
    return "bm:{}".format(fallback_id)


def target_key(game, nickname):
    # Ключ состояния: хэш с солью (Chat ID), чтобы ник не светился в публичном state.json.
    raw = "{}|{}|{}".format(game, nickname.lower(), TELEGRAM_CHAT_ID)
    return "{}_{}".format(game, hashlib.sha256(raw.encode("utf-8")).hexdigest()[:10])


# ------------------------------ загрузка целей ---------------------------

def load_targets():
    raw = (os.environ.get("TARGETS_JSON") or "").strip()
    if raw:
        try:
            data = json.loads(raw)
        except ValueError:
            log('ОШИБКА настройки: секрет TARGETS_JSON - некорректный JSON '
                '(проверь, что кавычки обычные ", а не «ёлочки» или “умные”).')
            sys.exit(1)
    else:
        data = TARGETS

    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list) or not data:
        log("ОШИБКА настройки: список целей пуст.")
        sys.exit(1)

    targets, seen, problems = [], set(), []
    for i, item in enumerate(data, 1):
        if not isinstance(item, dict):
            problems.append("цель #{}: ожидается объект {{...}}".format(i))
            continue
        game = str(item.get("game", "")).strip().lower()
        nick = str(item.get("nickname", "")).strip()
        if game not in GAMES:
            problems.append("цель #{}: game должен быть одним из: {}".format(i, ", ".join(GAMES)))
            continue
        if not nick or nick == PLACEHOLDER_NICK:
            problems.append("цель #{}: не задан nickname".format(i))
            continue

        servers = item.get("direct_servers") or []
        if isinstance(servers, str):
            servers = [servers]
        clean = []
        for s in servers:
            try:
                parse_address(s)
                clean.append(str(s).strip())
            except ValueError:
                problems.append("цель #{}: некорректный адрес в direct_servers (нужен ip:port)".format(i))

        key = target_key(game, nick)
        if key in seen:
            log("Цель #{} дублирует предыдущую (та же игра и ник) - пропускаю.".format(i))
            continue
        seen.add(key)
        targets.append({
            "key": key,
            "game": game,
            "nickname": nick,
            "nick_l": nick.lower(),
            "direct_servers": clean,
            "label": "#{} {}".format(i, GAMES[game]["short"]),
        })

    if problems:
        for p in problems:
            log("ОШИБКА настройки: " + p)
        sys.exit(1)
    return targets


# ----------------------------- BattleMetrics -----------------------------

def api_get(path, params=None):
    """GET к BattleMetrics: пауза между запросами, повторы при сбоях, 5xx и 429."""
    global _last_bm_call, _bm_down
    if _bm_down:
        raise ApiError(0, "BattleMetrics недоступен в этом запуске")

    headers = {"Accept": "application/json", "User-Agent": "bm-player-tracker/4.0"}
    if BATTLEMETRICS_TOKEN:
        headers["Authorization"] = "Bearer " + BATTLEMETRICS_TOKEN

    last_error = None
    for attempt in range(1, MAX_RETRIES + 1):
        gap = REQUEST_PAUSE - (time.monotonic() - _last_bm_call)
        if gap > 0:
            time.sleep(gap)
        _last_bm_call = time.monotonic()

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

    _bm_down = True
    raise last_error or ApiError(0, "Неизвестная ошибка запроса")


def search_players(nickname):
    """Игроки с подходящим ником (результат кэшируется на время запуска)."""
    global _use_online_filter
    nick_l = nickname.lower()
    if nick_l in _search_cache:
        return _search_cache[nick_l]

    params = {"filter[search]": nickname, "page[size]": "100"}
    if _use_online_filter:
        params["filter[online]"] = "true"
    try:
        data = api_get("/players", params)
    except ApiError as e:
        if _use_online_filter and e.code in (400, 403, 422):
            log("API не принял filter[online], работаю без него.")
            _use_online_filter = False
            return search_players(nickname)
        raise

    result = [p for p in data.get("data", [])
              if nick_l in p.get("attributes", {}).get("name", "").lower()][:MAX_CANDIDATES]
    _search_cache[nick_l] = result
    return result


def online_servers(player_id):
    """Все серверы (любых игр), где игрок онлайн прямо сейчас (кэшируется)."""
    if player_id in _online_cache:
        return _online_cache[player_id]

    data = api_get("/players/{}".format(player_id), {"include": "server"})
    online_ids = set()
    rel = data.get("data", {}).get("relationships", {}).get("servers", {}).get("data", [])
    for item in rel:
        if item.get("meta", {}).get("online"):
            online_ids.add(item.get("id"))

    result = []
    for inc in data.get("included", []):
        if inc.get("type") != "server":
            continue
        if inc.get("id") in online_ids or inc.get("meta", {}).get("online"):
            result.append({"id": str(inc["id"]), "attrs": inc.get("attributes", {})})
    _online_cache[player_id] = result
    return result


def attrs_to_view(a):
    details = a.get("details")
    game_map = details.get("map") if isinstance(details, dict) else None
    return {
        "server_name": a.get("name") or "?",
        "map": game_map,
        "players": a.get("players"),
        "max_players": a.get("maxPlayers"),
        "ip": a.get("ip"),
        "port": a.get("port"),
    }


def refresh_from_bm(info):
    """Уточняет данные сервера через /servers/{id} (перед отправкой уведомления)."""
    if not info.get("bm_id"):
        return
    try:
        data = api_get("/servers/{}".format(info["bm_id"]))
        attrs = data.get("data", {}).get("attributes", {})
        if attrs:
            info.update(attrs_to_view(attrs))
    except ApiError:
        pass


def lookup_bm(target):
    """Поиск через BattleMetrics. Возвращает info или None. Бросает ApiError при сбое."""
    for p in search_players(target["nickname"]):
        for s in online_servers(p["id"]):
            if s["attrs"].get("game") == target["game"]:
                info = {
                    "matched_name": p["attributes"].get("name", "?"),
                    "server_id": server_identity(s["attrs"].get("ip"), s["attrs"].get("port"), s["id"]),
                    "bm_id": s["id"],
                }
                info.update(attrs_to_view(s["attrs"]))
                return info
    return None


# ---------------------------------- A2S ----------------------------------

def query_direct(address, nick_l):
    """Прямой опрос сервера. Возвращает info, если ник найден, иначе None.
    Бросает исключение, если сервер не ответил."""
    if a2s is None:
        raise RuntimeError("python-a2s не установлен")
    host, port = parse_address(address)
    players = a2s.players((host, port), timeout=A2S_TIMEOUT)
    matched = next((p.name for p in players if nick_l in (p.name or "").lower()), None)
    if matched is None:
        return None

    info = {
        "matched_name": matched,
        "server_id": "{}:{}".format(host, port).lower(),
        "bm_id": None,
        "server_name": "{}:{}".format(host, port),
        "map": None,
        "players": None,
        "max_players": None,
        "ip": host,
        "port": port,
    }
    try:
        si = a2s.info((host, port), timeout=A2S_TIMEOUT)
        info.update({
            "server_name": si.server_name,
            "map": si.map_name,
            "players": si.player_count,
            "max_players": si.max_players,
        })
    except Exception:
        pass  # игрок найден, а подробности сервера не получили - не страшно
    return info


# ------------------------------- проверка цели ---------------------------

def lookup(target):
    """Возвращает ('found', info) / ('absent', None) / ('unknown', None)."""
    uncertain = False

    for address in target["direct_servers"]:
        try:
            found = query_direct(address, target["nick_l"])
        except Exception as e:
            log("{}: сервер из direct_servers не ответил ({}) - пропускаю.".format(
                target["label"], type(e).__name__))
            uncertain = True
            continue
        if found:
            return "found", found

    try:
        found = lookup_bm(target)
    except ApiError as e:
        log("{}: BattleMetrics недоступен ({}) - пропускаю цель.".format(target["label"], e))
        return "unknown", None
    if found:
        return "found", found

    # Если часть прямых серверов молчала, нельзя утверждать, что игрока нет.
    return ("unknown" if uncertain else "absent"), None


# -------------------------------- Telegram -------------------------------

def tg_send(text):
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


def notify(text):
    """True - отправлено; False - временный сбой (повторим в следующий запуск).
    Неверный токен/Chat ID - бросает TelegramConfigError."""
    ok, code = tg_send(text)
    if ok:
        return True
    if code in PERMANENT_TG_ERRORS:
        log("ОШИБКА Telegram (код {}): {}".format(code, PERMANENT_TG_ERRORS[code]))
        raise TelegramConfigError()
    log("Не удалось отправить сообщение в Telegram (код {}). Повторю при следующем запуске.".format(code))
    return False


# ------------------------------- сообщения -------------------------------

def slots_text(players, max_players):
    try:
        players, max_players = int(players), int(max_players)
    except (TypeError, ValueError):
        return "—"
    free = max_players - players
    if free > 0:
        return "{} / {} — ✅ есть свободные слоты: {}".format(players, max_players, free)
    return "{} / {} — ⛔ сервер полный".format(players, max_players)


def build_join_message(target, info, prev, switched):
    game = GAMES[target["game"]]
    lines = [
        "🔄 <b>ИГРОК СМЕНИЛ СЕРВЕР</b>" if switched else "🟢 <b>ИГРОК В СЕТИ</b>",
        "",
        "👤 Ник: <b>{}</b>".format(h(target["nickname"])),
        "🏷 На сервере: <b>{}</b>".format(h(info["matched_name"])),
        "🎮 Игра: {}".format(h(game["title"])),
        "🖥 Сервер: {}".format(h(info["server_name"])),
    ]
    if info.get("map"):
        lines.append("🗺 Карта: {}".format(h(info["map"])))
    lines.append("👥 Онлайн: {}".format(slots_text(info.get("players"), info.get("max_players"))))

    if switched and prev.get("server_name"):
        spent = fmt_duration(prev.get("server_since"))
        prev_line = "↩️ Был на: {}".format(h(prev["server_name"]))
        if spent:
            prev_line += " ({})".format(spent)
        lines.append(prev_line)

    ip, port = info.get("ip"), info.get("port")
    if ip and port:
        addr = "{}:{}".format(ip, port)
        lines += [
            "",
            "🔌 Адрес: <code>{}</code>".format(h(addr)),
            "⌨️ Консоль: <code>{} {}</code>".format(game["console"], h(addr)),
            "🔗 Steam: <code>steam://connect/{}</code>".format(h(addr)),
        ]
    lines += ["", "🕒 Обнаружен: {}".format(h(fmt_local()))]
    return "\n".join(lines)


def build_leave_message(target, prev):
    game = GAMES[target["game"]]
    lines = [
        "🔴 <b>ИГРОК ВЫШЕЛ</b>",
        "",
        "👤 Ник: <b>{}</b>".format(h(target["nickname"])),
        "🎮 Игра: {}".format(h(game["title"])),
        "🖥 Сервер: {}".format(h(prev.get("server_name") or "?")),
    ]
    spent = fmt_duration(prev.get("joined_at"))
    if spent:
        lines.append("⏱ Был в игре: {} (оценка по времени проверок)".format(spent))
    lines += ["", "🕒 Замечен офлайн: {}".format(h(fmt_local()))]
    return "\n".join(lines)


# -------------------------------- состояние ------------------------------

EMPTY_STATE = {"online": False, "server_id": None, "server_name": None,
               "joined_at": None, "server_since": None}


def load_state():
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        targets = data.get("targets") if isinstance(data, dict) else None
        if isinstance(targets, dict):
            return targets
    except FileNotFoundError:
        pass
    except Exception as e:
        log("state.json повреждён ({}), начинаю с чистого состояния.".format(type(e).__name__))
    return {}


def save_state(targets_state):
    data = {"version": 2, "updated_at": fmt_local(), "targets": targets_state}
    STATE_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                          encoding="utf-8")


# ----------------------------------- main --------------------------------

def process_target(target, states):
    status, info = lookup(target)
    if status == "unknown":
        return

    prev = dict(EMPTY_STATE)
    prev.update(states.get(target["key"], {}))

    if status == "found":
        if prev["online"] and prev["server_id"] == info["server_id"]:
            log("{}: игрок на том же сервере - уведомление не нужно.".format(target["label"]))
            return

        switched = bool(prev["online"])
        refresh_from_bm(info)
        message = build_join_message(target, info, prev, switched)
        if not notify(message):
            return
        now_text = iso(now_utc())
        states[target["key"]] = {
            "game": target["game"],
            "online": True,
            "server_id": info["server_id"],
            "server_name": info["server_name"],
            "joined_at": prev["joined_at"] if switched and prev["joined_at"] else now_text,
            "server_since": now_text,
        }
        log("{}: игрок {}, уведомление отправлено.".format(
            target["label"], "сменил сервер" if switched else "найден онлайн"))
        return

    # status == "absent"
    if prev["online"]:
        if NOTIFY_ON_LEAVE and not notify(build_leave_message(target, prev)):
            return
        states[target["key"]] = dict(EMPTY_STATE, game=target["game"])
        log("{}: игрок вышел, состояние обновлено.".format(target["label"]))
    else:
        log("{}: игрок не найден онлайн.".format(target["label"]))


def main():
    problems = []
    if not TELEGRAM_BOT_TOKEN:
        problems.append("не задан секрет TELEGRAM_BOT_TOKEN.")
    if not TELEGRAM_CHAT_ID:
        problems.append("не задан секрет TELEGRAM_CHAT_ID.")
    if problems:
        for p in problems:
            log("ОШИБКА настройки: " + p)
        sys.exit(1)

    targets = load_targets()
    log("Целей: {} ({}).".format(len(targets), ", ".join(t["label"] for t in targets)))

    if SEND_TEST:
        try:
            notify("✅ Трекер работает. Целей: {} ({}). Проверка примерно каждые 5 минут.".format(
                len(targets), h(", ".join(sorted({GAMES[t["game"]]["short"] for t in targets})))))
        except TelegramConfigError:
            sys.exit(1)

    states = load_state()
    before = copy.deepcopy(states)
    fatal = False

    try:
        for target in targets:
            try:
                process_target(target, states)
            except TelegramConfigError:
                fatal = True
                break
            except Exception as e:
                log("{}: цель пропущена из-за ошибки ({}).".format(target["label"], type(e).__name__))
    finally:
        if states != before:
            save_state(states)

    if fatal:
        sys.exit(1)


if __name__ == "__main__":
    main()
