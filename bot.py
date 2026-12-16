import asyncio
import base64
import json
import logging
import os
import re
import socket
import time
from urllib.parse import parse_qs, urlparse

import a2s
import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, F, types
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from push_receiver.android_fcm_register import AndroidFCM
from rustplus import FCMListener, RustSocket, ServerDetails

# ================= НАСТРОЙКИ =================
API_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "7039849964"))
MAP_SIZE = float(os.getenv("RUST_MAP_SIZE", "4000"))
TELEGRAM_PROXY = os.getenv("TELEGRAM_PROXY", "").strip()  # http:// или socks5://

TOKEN_FILE = os.getenv("TOKEN_FILE", "token.json")       # {"users": {"<id>": {...}}}
SERVERS_FILE = os.getenv("SERVERS_FILE", "servers.json")
SETTINGS_FILE = os.getenv("SETTINGS_FILE", "data/settings.json")
FCM_FILE = "fcm_credentials.json"

FCM_API_KEY = os.getenv("FCM_API_KEY", "")
FCM_PROJECT_ID = os.getenv("FCM_PROJECT_ID", "")
FCM_SENDER_ID = os.getenv("FCM_SENDER_ID", "")
FCM_APP_ID = os.getenv("FCM_APP_ID", "")
FCM_PACKAGE_NAME = "com.facepunch.rust.companion"
FCM_PACKAGE_CERT = os.getenv("FCM_PACKAGE_CERT", "")
# =============================================

if not API_TOKEN:
    raise RuntimeError("Не задана переменная окружения TELEGRAM_BOT_TOKEN")

logging.basicConfig(level=logging.INFO)
session = AiohttpSession(proxy=TELEGRAM_PROXY) if TELEGRAM_PROXY else None
bot = Bot(token=API_TOKEN, session=session) if session else Bot(token=API_TOKEN)
dp = Dispatcher()

active_listener: FCMListener | None = None
chat_watch_task: asyncio.Task | None = None
chat_watch_enabled = os.getenv("RUST_CHAT_WATCH", "1").strip() not in {"0", "false", "False"}
CHAT_WATCH_INTERVAL = int(os.getenv("CHAT_WATCH_INTERVAL", "20"))
EVENT_ALERTS_ENABLED = os.getenv("RUST_EVENT_ALERTS", "1").strip() not in {"0", "false", "False"}


def load_json(path: str, default: dict) -> dict:
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return default
    return default


def save_json(path: str, data: dict) -> None:
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def load_token_db() -> dict:
    """Читает token.json. Поддерживает старый формат с одним общим токеном."""
    data = load_json(TOKEN_FILE, {})
    if isinstance(data.get("users"), dict):
        return data
    if data.get("auth_token"):
        return {"users": {"legacy": data}}
    return {"users": {}}


def save_token_db(data: dict) -> None:
    save_json(TOKEN_FILE, data)


def get_user_token(user_id: int | None) -> dict | None:
    users = load_token_db()["users"]
    if user_id is not None and str(user_id) in users:
        return users[str(user_id)]
    # Пока пользователь не прислал свой токен, используем единственный старый.
    if len(users) == 1 and "legacy" in users:
        return users["legacy"]
    return None


def has_any_token() -> bool:
    return any(
        rec.get("auth_token")
        for rec in load_token_db()["users"].values()
        if isinstance(rec, dict)
    )


DEFAULT_SETTINGS = {
    "notify_rust_chat": True,
    "notify_telegram": False,
    "telegram_chat_id": None,
    "death_notify": False,
    "events": {"cargo": True, "heli": True, "chinook": True, "crate": True},
}


def load_settings() -> dict:
    data = load_json(SETTINGS_FILE, {})
    merged = json.loads(json.dumps(DEFAULT_SETTINGS))
    if isinstance(data, dict):
        for k in ("notify_rust_chat", "notify_telegram", "telegram_chat_id", "death_notify"):
            if k in data:
                merged[k] = data[k]
        if isinstance(data.get("events"), dict):
            for k in merged["events"]:
                if k in data["events"]:
                    merged["events"][k] = bool(data["events"][k])
    return merged


def save_settings(data: dict) -> None:
    save_json(SETTINGS_FILE, data)


def looks_like_token(text: str) -> bool:
    s = text.strip()
    if "token=" in s:
        return True
    if s.startswith("eyJ") and s.count(".") >= 1 and len(s) > 40:
        return True
    return False


def extract_token(raw_text: str) -> str:
    s = raw_text.strip()
    if "token=" in s:
        parsed = urlparse(s)
        qs = parse_qs(parsed.query)
        if "token" in qs and qs["token"]:
            return qs["token"][0]
        match = re.search(r"token=([^&\s]+)", s)
        if match:
            return match.group(1)
    return s


def decode_jwt_payload(token: str) -> dict:
    parts = token.split(".")
    # Обычный JWT: header.payload.signature.
    # Rust+ companion: payload.signature (полезная carga в первом сегменте).
    for idx in (1, 0):
        if len(parts) <= idx:
            continue
        payload_b64 = parts[idx]
        payload_b64 += "=" * (-len(payload_b64) % 4)
        try:
            decoded = base64.urlsafe_b64decode(payload_b64.encode("utf-8")).decode("utf-8")
            data = json.loads(decoded)
            if isinstance(data, dict):
                return data
        except Exception:
            continue
    return {}


def is_admin(user_id: int | None) -> bool:
    return ADMIN_ID == 0 or user_id == ADMIN_ID


def save_user_token(raw_text: str, user_id: int) -> dict:
    """Сохраняет токен конкретного пользователя, не перезаписывая чужие."""
    token = extract_token(raw_text)
    payload = decode_jwt_payload(token)
    record = {
        "auth_token": token,
        "steam_id": payload.get("steamId"),
        "saved_at": int(time.time()),
    }
    db = load_token_db()
    db["users"][str(user_id)] = record
    save_token_db(db)
    return record


def register_fcm_data(raw_text: str, user_id: int) -> dict:
    """Регистрирует FCM-учётные данные и сохраняет их вместе с токеном пользователя."""
    missing = [
        name
        for name, val in (
            ("FCM_API_KEY", FCM_API_KEY),
            ("FCM_PROJECT_ID", FCM_PROJECT_ID),
            ("FCM_SENDER_ID", FCM_SENDER_ID),
            ("FCM_APP_ID", FCM_APP_ID),
            ("FCM_PACKAGE_NAME", FCM_PACKAGE_NAME),
            ("FCM_PACKAGE_CERT", FCM_PACKAGE_CERT),
        )
        if not val
    ]
    if missing:
        raise ValueError("Не заполнены: " + ", ".join(missing))

    record = save_user_token(raw_text, user_id)
    record["fcm_credentials"] = AndroidFCM.register(
        api_key=FCM_API_KEY,
        project_id=FCM_PROJECT_ID,
        gcm_sender_id=FCM_SENDER_ID,
        gms_app_id=FCM_APP_ID,
        android_package_name=FCM_PACKAGE_NAME,
        android_package_cert=FCM_PACKAGE_CERT,
    )
    db = load_token_db()
    db["users"][str(user_id)] = record
    save_token_db(db)
    return record


class TelegramFCMListener(FCMListener):
    """Пересылает Rust+ push-уведомления в Telegram-чат."""

    def __init__(self, data: dict, chat_id: int, loop: asyncio.AbstractEventLoop):
        super().__init__(data)
        self.chat_id = chat_id
        self.loop = loop

    def on_notification(self, notification, data_message) -> None:
        text = f"Rust+ push: {notification}"
        if data_message:
            text += f"\nData: {data_message}"
        asyncio.run_coroutine_threadsafe(
            bot.send_message(self.chat_id, text[:4000]),
            self.loop,
        )


# ---------- Время сервера и квадраты карты ----------
def format_rust_clock(hours_float: float) -> str:
    total_minutes = int(round((float(hours_float) % 24.0) * 60)) % (24 * 60)
    hh = total_minutes // 60
    mm = total_minutes % 60
    return f"{hh:02d}:{mm:02d}"


def format_rust_time_details(rust_time) -> str:
    current_h = getattr(rust_time, "time", None)
    sunrise_h = getattr(rust_time, "sunrise", None)
    sunset_h = getattr(rust_time, "sunset", None)

    if current_h is None:
        return "Неизвестно"

    now_str = format_rust_clock(current_h)
    phase = "Неизвестно"
    if sunrise_h is not None and sunset_h is not None:
        if sunrise_h <= sunset_h:
            is_day = sunrise_h <= current_h < sunset_h
        else:
            is_day = current_h >= sunrise_h or current_h < sunset_h
        phase = "День" if is_day else "Ночь"

    extra = []
    if sunrise_h is not None:
        extra.append(f"рассвет {format_rust_clock(sunrise_h)}")
    if sunset_h is not None:
        extra.append(f"закат {format_rust_clock(sunset_h)}")

    extra_str = f" ({', '.join(extra)})" if extra else ""
    return f"<code>{now_str}</code> — <b>{phase}</b>{extra_str}"


def coords_to_grid(
    x: float,
    z: float,
    map_size: float = MAP_SIZE,
    cell_size: float | None = None,
) -> str:
    map_size = float(map_size)
    if cell_size is None:
        # 146.3 м — размер клетки для карты 4000; масштабируем для 8000 и др.
        cell_size = 146.3 * (map_size / 4000.0)
    cell_size = float(cell_size)

    half = map_size / 2.0
    max_index = max(0, int(map_size / cell_size))

    gx = int((float(x) + half) // cell_size)
    gz = int((half - float(z)) // cell_size)
    gx = min(max(gx, 0), max_index)
    gz = min(max(gz, 0), max_index)

    col = ""
    n = gx + 1
    while n > 0:
        n, rem = divmod(n - 1, 26)
        col = chr(65 + rem) + col

    return f"{col}{gz}"


def parse_death_event(
    line: str,
    map_size: float = MAP_SIZE,
    cell_size: float | None = None,
) -> dict | None:
    text = line.strip()
    if not text:
        return None

    time_match = re.search(r"\b(\d{1,2}:\d{2}(?::\d{2})?)\b", text)
    event_time = time_match.group(1) if time_match else time.strftime("%H:%M:%S")

    coords_match = re.search(
        r"\(\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)(?:\s*,\s*(-?\d+(?:\.\d+)?))?\s*\)",
        text,
    )
    grid_match = re.search(r"\b([A-Z]{1,2}\d{1,2})\b", text)

    player = None
    for pat in [
        r"(?:игрок|player)\s+([^\s(]+(?:\s+[^\s(]+)?)\s+(?:умер|погиб|died|killed)",
        r"([^\s(]+)\s+(?:was killed|died|умер|погиб)",
    ]:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            player = m.group(1).strip()
            break

    if not player:
        tokens = text.split()
        if tokens:
            player = tokens[0].strip("[]():")

    grid = None
    if coords_match:
        x_val = float(coords_match.group(1))
        z_val = float(coords_match.group(3)) if coords_match.group(3) is not None else float(coords_match.group(2))
        grid = coords_to_grid(x_val, z_val, map_size=map_size, cell_size=cell_size)
    elif grid_match:
        grid = grid_match.group(1)

    if not player or not grid:
        return None

    return {
        "player": player,
        "grid": grid,
        "time": event_time,
    }


def format_death_message(death: dict) -> str:
    return (
        f"<b>Смерть игрока</b>\n"
        f"<b>Ник:</b> <code>{death['player']}</code>\n"
        f"<b>Квадрат:</b> <b>{death['grid']}</b>\n"
        f"<b>Время:</b> <code>{death['time']}</code>"
    )


# ---------- Статус сервера по адресу ----------
def parse_address(text: str) -> tuple[str, int] | None:
    cleaned = (
        text.strip()
        .lower()
        .replace("client.connect", "")
        .replace("connect", "")
        .strip()
    )
    if ":" not in cleaned:
        return None
    host, port_str = cleaned.rsplit(":", 1)
    host, port_str = host.strip(), port_str.strip()
    if not host or not port_str.isdigit():
        return None
    port = int(port_str)
    return (host, port) if 1 <= port <= 65535 else None


async def fetch_from_battlemetrics(ip: str, port: int) -> str | None:
    url = "https://api.battlemetrics.com/servers"
    params = {
        "filter[game]": "rust",
        "filter[search]": f"{ip}:{port}",
    }
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, params=params, timeout=aiohttp.ClientTimeout(total=5)) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json()
                for srv in data.get("data", []):
                    attr = srv.get("attributes", {})
                    if attr.get("ip") == ip and attr.get("port") == port:
                        details = attr.get("details", {})
                        status = "ONLINE" if attr.get("status") == "online" else "OFFLINE"
                        name = attr.get("name", "Без названия")
                        players = attr.get("players", 0)
                        max_players = attr.get("maxPlayers", 0)
                        queued = details.get("rust_queued_players", 0)
                        map_name = details.get("map", "Неизвестно")
                        wipe = details.get("rust_last_wipe", "")[:10] or "Неизвестно"

                        return (
                            f"[{status}] <b>{name}</b>\n"
                            f"━━━━━━━━━━━━━━━━━━\n"
                            f"<b>Подключение:</b> <code>connect {ip}:{port}</code>\n"
                            f"<b>Онлайн:</b> {players}/{max_players} (Очередь: {queued})\n"
                            f"<b>Карта:</b> {map_name}\n"
                            f"<b>Последний вайп:</b> {wipe}\n"
                            f"<i>Источник: BattleMetrics API</i>\n"
                            f"<i>Обновлено: {time.strftime('%H:%M:%S')}</i>"
                        )
    except Exception:
        return None
    return None


async def fetch_server_info(ip: str, port: int) -> str:
    ports_to_try = [port]
    if port + 1 <= 65535:
        ports_to_try.append(port + 1)
    if port - 1 >= 1:
        ports_to_try.append(port - 1)

    for q_port in ports_to_try:
        start = time.perf_counter()
        try:
            info = await asyncio.to_thread(a2s.info, (ip, q_port), 1.5)
            ping = round((time.perf_counter() - start) * 1000)

            keywords = getattr(info, "keywords", "") or ""
            queued = "0"
            fps = None
            for tag in keywords.split(","):
                tag = tag.strip()
                if tag.startswith("qp"):
                    queued = tag[2:] or "0"
                elif tag.startswith("fps"):
                    fps = tag[3:]

            fps_line = f"<b>FPS сервера:</b> {fps}\n" if fps else ""

            return (
                f"[ONLINE] <b>{info.server_name}</b>\n"
                f"──────────────────\n"
                f"<b>Подключение:</b> <code>connect {ip}:{port}</code>\n"
                f"<b>Онлайн:</b> {info.player_count}/{info.max_players} (Очередь: {queued})\n"
                f"<b>Карта:</b> {info.map_name}\n"
                f"{fps_line}"
                f"<b>Пинг до вас:</b> {ping} мс (Query: {q_port})\n"
                f"<b>Версия:</b> {info.version}\n"
                f"<i>Обновлено: {time.strftime('%H:%M:%S')}</i>"
            )
        except Exception:
            continue

    bm_report = await fetch_from_battlemetrics(ip, port)
    if bm_report:
        return bm_report

    return (
        f"[OFFLINE] <b>Сервер не отвечает или не найден</b>\n"
        f"Адрес: <code>{ip}:{port}</code>\n"
        f"<i>Проверил порты {ports_to_try} и базу BattleMetrics.</i>"
    )


def get_refresh_keyboard(ip: str, port: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Обновить", callback_data=f"refresh:{ip}:{port}")]
        ]
    )


def _onoff(v: bool) -> str:
    return "✅" if v else "❌"


def build_alerts_text(settings: dict) -> str:
    ev = settings["events"]
    tg_target = settings.get("telegram_chat_id") or "не выбран"
    return (
        "<b>Настройки уведомлений</b>\n\n"
        f"Cargo: {_onoff(ev['cargo'])}\n"
        f"Патрульный вертолёт: {_onoff(ev['heli'])}\n"
        f"Chinook: {_onoff(ev['chinook'])}\n"
        f"Locked crate: {_onoff(ev['crate'])}\n"
        f"Смерти в Rust чат: {_onoff(settings.get('death_notify', False))}\n\n"
        f"Отправлять в Rust team chat: {_onoff(settings.get('notify_rust_chat', True))}\n"
        f"Отправлять в Telegram: {_onoff(settings.get('notify_telegram', False))}\n"
        f"Telegram chat id: <code>{tg_target}</code>\n\n"
        "<i>Нажми кнопки ниже, чтобы переключить.</i>"
    )


def build_alerts_keyboard(settings: dict) -> InlineKeyboardMarkup:
    ev = settings["events"]
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"Cargo {_onoff(ev['cargo'])}", callback_data="set:toggle:cargo")],
            [InlineKeyboardButton(text=f"Вертолёт {_onoff(ev['heli'])}", callback_data="set:toggle:heli")],
            [InlineKeyboardButton(text=f"Chinook {_onoff(ev['chinook'])}", callback_data="set:toggle:chinook")],
            [InlineKeyboardButton(text=f"Crate {_onoff(ev['crate'])}", callback_data="set:toggle:crate")],
            [InlineKeyboardButton(text=f"Смерти в Rust чат {_onoff(settings.get('death_notify', False))}", callback_data="set:toggle:death_notify")],
            [InlineKeyboardButton(text=f"В Rust чат {_onoff(settings.get('notify_rust_chat', True))}", callback_data="set:toggle:notify_rust_chat")],
            [InlineKeyboardButton(text=f"В Telegram {_onoff(settings.get('notify_telegram', False))}", callback_data="set:toggle:notify_telegram")],
            [InlineKeyboardButton(text="Обновить", callback_data="set:refresh")],
        ]
    )


def get_active_rust_server() -> dict | None:
    db = load_json(SERVERS_FILE, {"active": None, "servers": {}})
    active_id = db.get("active")
    servers = db.get("servers", {})
    if active_id and active_id in servers:
        return servers[active_id]
    if servers:
        first_id = next(iter(servers))
        return servers[first_id]
    return None


def set_active_server(ip: str, port: int, name: str | None = None) -> dict:
    db = load_json(SERVERS_FILE, {"active": None, "servers": {}})
    servers = db.setdefault("servers", {})
    server_id = f"{ip}:{port}"
    servers[server_id] = {"ip": ip, "port": int(port), "name": name or server_id}
    db["active"] = server_id
    save_json(SERVERS_FILE, db)
    return servers[server_id]


def pick_any_saved_token() -> dict | None:
    users = load_token_db().get("users", {})
    if not isinstance(users, dict) or not users:
        return None
    # предпочитаем обычного пользователя, а не legacy
    for k, v in users.items():
        if k != "legacy" and isinstance(v, dict) and v.get("auth_token"):
            return v
    for v in users.values():
        if isinstance(v, dict) and v.get("auth_token"):
            return v
    return None


def build_server_details(srv: dict, user_id: int | None) -> ServerDetails | None:
    """Берёт ip/port из servers.json, а токен/ID — из servers.json или токена пользователя."""
    saved = get_user_token(user_id) or pick_any_saved_token()
    payload = decode_jwt_payload(saved["auth_token"]) if saved and saved.get("auth_token") else {}

    ip = srv.get("ip")
    port = srv.get("port")
    player_id = srv.get("playerId") or payload.get("steamId") or (saved or {}).get("steam_id")
    player_token = srv.get("playerToken") or (saved or {}).get("auth_token")

    if not ip or not port or not player_id or not player_token:
        return None
    return ServerDetails(ip, int(port), str(player_id), player_token)


RAID_COSTS = {
    "stone_wall": ("Каменная стена", {"Ракеты": 4, "C4": 2, "Сатчели": 10, "Экспо. патроны": 185}),
    "metal_wall": ("МВК стена", {"Ракеты": 8, "C4": 4, "Сатчели": 23, "Экспо. патроны": 400}),
    "armored_wall": ("Броня стена", {"Ракеты": 15, "C4": 8, "Сатчели": 46, "Экспо. патроны": 799}),
    "sheet_door": ("Железная дверь", {"Ракеты": 2, "C4": 1, "Сатчели": 4, "Экспо. патроны": 63}),
    "garage_door": ("Гаражка", {"Ракеты": 3, "C4": 2, "Сатчели": 9, "Экспо. патроны": 150}),
    "armored_door": ("Бронированная дверь", {"Ракеты": 5, "C4": 2, "Сатчели": 12, "Экспо. патроны": 200}),
}


async def rust_command_reply(cmd: str, args: list[str], user_id: int | None) -> str:
    cmd = cmd.lower().strip().lstrip("!/")
    if cmd in {"help", "commands"}:
        return "Команды: !time !pop !events !raid stone 2 !grid -450 820"
    if cmd in {"grid"}:
        if len(args) < 2:
            return "Пример: !grid -450 820"
        try:
            x, z = float(args[0]), float(args[1])
            size = float(args[2]) if len(args) > 2 else MAP_SIZE
        except ValueError:
            return "Неверный формат координат."
        return f"Квадрат: {coords_to_grid(x, z, map_size=size)} ({int(size)})"
    if cmd in {"raid"}:
        if not args:
            return "Пример: !raid stone 2 | stone/metal/armored/door/garage/armordoor"
        target = args[0].lower()
        aliases = {"stone":"stone_wall","metal":"metal_wall","armored":"armored_wall","sheet":"sheet_door","garage":"garage_door","door":"sheet_door","armordoor":"armored_door"}
        target = aliases.get(target, target)
        if target not in RAID_COSTS:
            return "Не знаю цель. !help"
        count = 1
        if len(args) > 1:
            try:
                count = max(1, min(int(args[1]), 20))
            except Exception:
                count = 1
        name, costs = RAID_COSTS[target]
        parts = [f"{k}:{v*count}" for k, v in costs.items()]
        return f"{name} x{count} - " + ", ".join(parts)

    srv = get_active_rust_server()
    if not srv:
        return "Нет активного сервера. В Telegram отправь ip:port."
    details = build_server_details(srv, user_id)
    if not details:
        return "Нет Rust+ токена. В Telegram отправь /token."
    socket_client = RustSocket(details)
    try:
        await asyncio.wait_for(socket_client.connect(), timeout=20)
        if cmd in {"time"}:
            rust_time = await asyncio.wait_for(socket_client.get_time(), timeout=15)
            return f"Время: {format_rust_clock(getattr(rust_time, 'time', 0))}"
        if cmd in {"pop", "online", "players"}:
            info = await asyncio.wait_for(socket_client.get_info(), timeout=15)
            return f"Онлайн: {info.players}/{info.max_players} (очередь {info.queued_players})"
        if cmd in {"events"}:
            rust_time = await asyncio.wait_for(socket_client.get_time(), timeout=15)
            markers = await asyncio.wait_for(socket_client.get_markers(), timeout=15)
            cargo = sum(1 for m in markers if getattr(m, "type", None) == 5)
            heli = sum(1 for m in markers if getattr(m, "type", None) == 8)
            chinook = sum(1 for m in markers if getattr(m, "type", None) == 4)
            crates = sum(1 for m in markers if getattr(m, "type", None) == 6)
            return f"{format_rust_clock(getattr(rust_time,'time',0))} | cargo:{'да' if cargo else 'нет'} heli:{'да' if heli else 'нет'} chinook:{'да' if chinook else 'нет'} crates:{crates}"
        return "Не знаю команду. !help"
    except asyncio.TimeoutError:
        return "Ошибка: таймаут Rust+"
    except Exception as e:
        return f"Ошибка: {str(e)[:80]}"
    finally:
        try:
            await asyncio.wait_for(socket_client.disconnect(), timeout=5)
        except Exception:
            pass


_last_chat_seen: set[str] = set()
_last_event_state = {"cargo": 0, "heli": 0, "chinook": 0, "crate": 0}
_last_team_alive: dict[str, bool] = {}
_last_team_death_time: dict[str, int] = {}


async def watch_rust_team_chat() -> None:
    """Слушает team chat Rust+ и отвечает на команды вида !time / !events / !raid."""
    global _last_chat_seen, _last_event_state, _last_team_alive, _last_team_death_time
    logging.info("Rust chat watcher запущен (interval=%ss, alerts=%s)", CHAT_WATCH_INTERVAL, EVENT_ALERTS_ENABLED)
    # пропускаем старые сообщения на первом цикле
    first_pass = True
    while True:
        try:
            if not chat_watch_enabled:
                await asyncio.sleep(CHAT_WATCH_INTERVAL)
                continue
            srv = get_active_rust_server()
            details = build_server_details(srv, None) if srv else None
            if not details:
                await asyncio.sleep(CHAT_WATCH_INTERVAL)
                continue

            socket_client = RustSocket(details)
            try:
                await asyncio.wait_for(socket_client.connect(), timeout=20)
                messages = await asyncio.wait_for(socket_client.get_team_chat(), timeout=15)
                own_steam_id = str(details.player_id)

                markers_ok = False
                markers = []
                if EVENT_ALERTS_ENABLED:
                    try:
                        markers = await asyncio.wait_for(socket_client.get_markers(), timeout=15)
                        markers_ok = True
                    except Exception:
                        markers_ok = False

                if isinstance(messages, list):
                    # сообщения обычно от новых к старым; обработаем в хронологическом порядке
                    for msg in reversed(messages[-20:]):
                        text = (getattr(msg, "message", "") or "").strip()
                        steam_id = str(getattr(msg, "steam_id", ""))
                        ts = str(getattr(msg, "time", ""))
                        sig = f"{ts}|{steam_id}|{text}"
                        if sig in _last_chat_seen:
                            continue
                        _last_chat_seen.add(sig)
                        if len(_last_chat_seen) > 500:
                            _last_chat_seen = set(list(_last_chat_seen)[-200:])
                        if first_pass:
                            continue
                        if steam_id == own_steam_id:
                            continue
                        if not text.startswith("!"):
                            continue
                        parts = text[1:].split()
                        if not parts:
                            continue
                        cmd, args = parts[0], parts[1:]
                        reply = await rust_command_reply(cmd, args, None)
                        await socket_client.send_team_message(reply[:180])

                settings = load_settings()

                # Авто-уведомления о смерти (Rust+ team info): ник | квадрат | время
                if settings.get("death_notify", False):
                    try:
                        team = await asyncio.wait_for(socket_client.get_team_info(), timeout=15)
                        members = getattr(team, "members", None)
                        if isinstance(members, list):
                            for member in members:
                                sid = str(getattr(member, "steam_id", ""))
                                name = getattr(member, "name", None) or sid
                                is_alive = bool(getattr(member, "is_alive", True))
                                death_time = int(getattr(member, "death_time", 0) or 0)
                                prev_alive = _last_team_alive.get(sid)
                                prev_death = _last_team_death_time.get(sid, 0)

                                # Детектим переход alive -> dead или новую метку смерти.
                                just_died = (prev_alive is True and not is_alive) or (
                                    not is_alive and death_time > 0 and death_time != prev_death
                                )
                                _last_team_alive[sid] = is_alive
                                _last_team_death_time[sid] = death_time

                                if first_pass or not just_died:
                                    continue

                                # По умолчанию уведомляем только о своей смерти.
                                if sid != own_steam_id:
                                    continue

                                x = float(getattr(member, "x", 0.0) or 0.0)
                                y = float(getattr(member, "y", 0.0) or 0.0)  # Rust+ team member: x,y (map coords)
                                grid = coords_to_grid(x, y, map_size=MAP_SIZE)
                                ts = (
                                    time.strftime("%H:%M:%S", time.localtime(death_time))
                                    if death_time > 0
                                    else time.strftime("%H:%M:%S")
                                )
                                death_text = f"{name} | {grid} | {ts}"

                                if settings.get("notify_rust_chat", True):
                                    try:
                                        await socket_client.send_team_message(death_text[:180])
                                        logging.info("Death alert sent to Rust chat: %s", death_text)
                                    except Exception as e:
                                        logging.warning("Не удалось отправить death alert в Rust chat: %s", e)

                                if settings.get("notify_telegram") and settings.get("telegram_chat_id"):
                                    try:
                                        await bot.send_message(int(settings["telegram_chat_id"]), f"☠️ {death_text}")
                                    except Exception as e:
                                        logging.warning("Не удалось отправить death alert в Telegram: %s", e)
                    except Exception as e:
                        logging.warning("Death watcher error: %s", e)

                if markers_ok:
                    cargo = sum(1 for m in markers if getattr(m, "type", None) == 5)
                    heli = sum(1 for m in markers if getattr(m, "type", None) == 8)
                    chinook = sum(1 for m in markers if getattr(m, "type", None) == 4)
                    crates = sum(1 for m in markers if getattr(m, "type", None) == 6)
                    new_state = {"cargo": cargo, "heli": heli, "chinook": chinook, "crate": crates}
                    if not first_pass:
                        alerts = []
                        if settings["events"]["cargo"] and _last_event_state["cargo"] == 0 and cargo > 0:
                            alerts.append("Событие: Cargo ship на карте!")
                        if settings["events"]["heli"] and _last_event_state["heli"] == 0 and heli > 0:
                            alerts.append("Событие: Патрульный вертолёт вылетел!")
                        if settings["events"]["chinook"] and _last_event_state["chinook"] == 0 and chinook > 0:
                            alerts.append("Событие: Chinook в воздухе!")
                        if settings["events"]["crate"] and _last_event_state["crate"] == 0 and crates > 0:
                            alerts.append(f"Событие: Locked crate на карте ({crates})")
                        for alert in alerts:
                            if settings.get("notify_rust_chat", True):
                                try:
                                    await socket_client.send_team_message(alert[:180])
                                    logging.info("Event alert sent to Rust chat: %s", alert)
                                except Exception as e:
                                    logging.warning("Не удалось отправить alert в Rust chat: %s", e)
                            if settings.get("notify_telegram") and settings.get("telegram_chat_id"):
                                try:
                                    await bot.send_message(int(settings["telegram_chat_id"]), alert)
                                    logging.info("Event alert sent to Telegram: %s", alert)
                                except Exception as e:
                                    logging.warning("Не удалось отправить alert в Telegram: %s", e)
                    _last_event_state = new_state
            finally:
                try:
                    await asyncio.wait_for(socket_client.disconnect(), timeout=5)
                except Exception:
                    pass
            first_pass = False
        except Exception as e:
            logging.warning("Chat watcher error: %s", e)
        await asyncio.sleep(max(8, CHAT_WATCH_INTERVAL))


# ---------- Команды ----------
@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    token_status = "Сохранён" if has_any_token() else "Не задан (просто скинь токен или /token)"
    await message.answer(
        "<b>RustInfo бот готов к работе.</b>\n\n"
        f"<b>Токен:</b> {token_status}\n\n"
        "<b>Команды:</b>\n"
        "• <code>ip:port</code> — статус сервера + сделать его активным\n"
        "• <code>/server ip:port</code> — выбрать активный сервер\n"
        "• <code>/time</code> — время на активном сервере (Rust+)\n"
        "• <code>/events</code> — ивенты на активном сервере (Rust+)\n"
        "• <code>/grid X Z [size]</code> — координаты → квадрат карты\n"
        "• <code>/raid</code> — калькулятор рейда\n"
        "• <code>/death &lt;строка&gt;</code> — ник/квадрат/время смерти\n"
        "• <code>/alerts</code> — настройки уведомлений об ивентах\n"
        "• <code>/token ...</code> — сохранить Rust+ токен\n"
        "• <code>/fcm</code> — зарегистрировать FCM (нужны ключи)\n\n"
        "<b>Команды в Rust team chat:</b> <code>!time</code> <code>!pop</code> <code>!events</code> <code>!raid stone 2</code> <code>!grid -450 820</code>",
        parse_mode="HTML",
    )


@dp.message(Command("help"))
async def cmd_help(message: types.Message):
    await message.answer(
        "<b>Справка по командам</b>\n\n"
        "<b>Telegram:</b>\n"
        "• <code>/start</code> — запуск и список команд\n"
        "• <code>/help</code> — эта справка\n"
        "• <code>ip:port</code> — статус сервера (A2S) и сделать его активным\n"
        "• <code>/server ip:port</code> — выбрать активный сервер\n"
        "• <code>/server</code> — показать активный сервер\n"
        "• <code>/time</code> — игровое время (Rust+)\n"
        "• <code>/events</code> — ивенты: cargo/heli/chinook/crates (Rust+)\n"
        "• <code>/grid X Z [size]</code> — координаты в квадрат карты\n"
        "• <code>/raid [цель] [кол-во]</code> — калькулятор рейда (stone/metal/armored/door/garage/armordoor)\n"
        "• <code>/death on|off|status</code> — авто-уведомление о смерти в Rust team chat (ник | квадрат | время)\n"
        "• <code>/death Ник D6</code> — отправить сообщение о смерти вручную\n"
        "• <code>/alerts</code> — настройки уведомлений об ивентах/смертях\n"
        "• <code>/token ...</code> — сохранить Rust+ токен для вашего Telegram ID\n"
        "• <code>/fcm</code> — зарегистрировать FCM (нужны FCM_* переменные)\n\n"
        "<b>В Rust team chat (через Rust+):</b>\n"
        "• <code>!help</code> — список команд\n"
        "• <code>!time</code> — игровое время\n"
        "• <code>!pop</code> — онлайн/очередь\n"
        "• <code>!events</code> — ивенты на карте\n"
        "• <code>!raid stone 2</code> — калькулятор рейда\n"
        "• <code>!grid -450 820</code> — координаты в квадрат",
        parse_mode="HTML",
    )


@dp.message(Command("token"))
async def cmd_token(message: Message):
    if not is_admin(message.from_user.id if message.from_user else None):
        return

    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await message.answer("Вставь токен после команды: <code>/token eyJ...</code>", parse_mode="HTML")
        return

    try:
        await message.delete()
    except Exception:
        pass

    saved = save_user_token(parts[1], message.from_user.id)
    steam_line = f"\n<b>Steam ID:</b> <code>{saved['steam_id']}</code>" if saved.get("steam_id") else ""
    await message.answer(
        f"[OK] <b>Токен сохранён для твоего ID {message.from_user.id}!</b>{steam_line}\n"
        "Теперь можешь кидать <code>ip:port</code> для проверки сервера или использовать <code>/death</code>.",
        parse_mode="HTML",
    )


@dp.message(Command("fcm"))
async def cmd_fcm(message: Message):
    global active_listener
    if not is_admin(message.from_user.id if message.from_user else None):
        return

    saved = get_user_token(message.from_user.id if message.from_user else None)
    if not saved or not saved.get("auth_token"):
        await message.answer("Сначала отправь токен через <code>/token</code>.", parse_mode="HTML")
        return

    try:
        saved = register_fcm_data(saved["auth_token"], message.from_user.id)
    except Exception as e:
        await message.answer(f"[ERR] FCM регистрация: <code>{e}</code>", parse_mode="HTML")
        return

    try:
        active_listener = TelegramFCMListener(
            saved, message.chat.id, asyncio.get_running_loop()
        )
        active_listener.start(daemon=True)
    except Exception as e:
        await message.answer(f"[ERR] FCM listener: <code>{e}</code>", parse_mode="HTML")
        return
    await message.answer("[OK] FCM-данные сохранены, listener запущен.", parse_mode="HTML")


@dp.message(Command("time"))
async def cmd_time(message: Message):
    if not is_admin(message.from_user.id if message.from_user else None):
        return

    srv = get_active_rust_server()
    if not srv:
        await message.answer(
            "Для Rust+ нужен активный сервер в <code>servers.json</code> (хотя бы <code>ip</code> и <code>port</code>).\n"
            "Токен можно просто отправить боту — он привяжется к твоему Telegram ID.",
            parse_mode="HTML",
        )
        return

    wait_msg = await message.answer(f"Узнаю время на <b>{srv.get('name', 'сервере')}</b>...", parse_mode="HTML")
    details = build_server_details(srv, message.from_user.id if message.from_user else None)
    if not details:
        await wait_msg.edit_text(
            "[ERR] Не хватает данных Rust+: нужен токен и/или <code>playerId</code>, <code>playerToken</code> в <code>servers.json</code>.",
            parse_mode="HTML",
        )
        return
    socket_client = RustSocket(details)

    try:
        await asyncio.wait_for(socket_client.connect(), timeout=20)
        rust_time = await asyncio.wait_for(socket_client.get_time(), timeout=20)

        await wait_msg.edit_text(
            f"<b>Время на сервере: {srv.get('name', srv['ip'])}</b>\n"
            f"{format_rust_time_details(rust_time)}\n"
            f"<i>Обновлено: {time.strftime('%H:%M:%S')}</i>",
            parse_mode="HTML",
        )
    except asyncio.TimeoutError:
        await wait_msg.edit_text(
            "[ERR] Rust+ не ответил (таймаут). Проверь: активный сервер, Rust+ токен/пару, онлайн сервера.",
            parse_mode="HTML",
        )
    except Exception as e:
        await wait_msg.edit_text(f"[ERR] Не удалось получить время: <code>{e}</code>", parse_mode="HTML")
    finally:
        try:
            await asyncio.wait_for(socket_client.disconnect(), timeout=5)
        except Exception:
            pass


@dp.message(Command("events"))
async def cmd_events(message: Message):
    if not is_admin(message.from_user.id if message.from_user else None):
        return

    srv = get_active_rust_server()
    if not srv:
        await message.answer(
            "Для Rust+ нужен активный сервер в <code>servers.json</code> (хотя бы <code>ip</code> и <code>port</code>).\n"
            "Просто скинь <code>ip:port</code> — покажу статус, онлайн, очередь, карту и вайп.",
            parse_mode="HTML",
        )
        return

    wait_msg = await message.answer(f"Подключаюсь к <b>{srv.get('name', 'серверу')}</b>...", parse_mode="HTML")
    details = build_server_details(srv, message.from_user.id if message.from_user else None)
    if not details:
        await wait_msg.edit_text(
            "[ERR] Не хватает данных Rust+: нужен токен и/или <code>playerId</code>, <code>playerToken</code> в <code>servers.json</code>.",
            parse_mode="HTML",
        )
        return
    socket_client = RustSocket(details)

    try:
        await asyncio.wait_for(socket_client.connect(), timeout=20)
        info = await asyncio.wait_for(socket_client.get_info(), timeout=20)
        rust_time = await asyncio.wait_for(socket_client.get_time(), timeout=20)
        markers = await asyncio.wait_for(socket_client.get_markers(), timeout=20)

        cargo = sum(1 for m in markers if getattr(m, "type", None) == 5)
        heli = sum(1 for m in markers if getattr(m, "type", None) == 8)
        chinook = sum(1 for m in markers if getattr(m, "type", None) == 4)
        crates = sum(1 for m in markers if getattr(m, "type", None) == 6)
        shops = sum(1 for m in markers if getattr(m, "type", None) == 3)

        text = (
            f"<b>Ивенты на карте: {info.name}</b>\n"
            f"<b>Время на сервере:</b> {format_rust_time_details(rust_time)}\n"
            f"Онлайн: <b>{info.players}/{info.max_players}</b> (Очередь: {info.queued_players})\n\n"
            f"<b>Карго (Cargo Ship):</b> {'На карте!' if cargo else 'Нет'}\n"
            f"<b>Патрульный вертолёт:</b> {'Летает!' if heli else 'Нет'}\n"
            f"<b>Чинук (CH47):</b> {'В воздухе!' if chinook else 'Нет'}\n"
            f"<b>Закрытые ящики (Crate):</b> {crates} шт.\n"
            f"<b>Магазины на карте:</b> {shops} шт.\n"
            f"<i>Обновлено: {time.strftime('%H:%M:%S')}</i>"
        )
        await wait_msg.edit_text(text, parse_mode="HTML")
    except asyncio.TimeoutError:
        await wait_msg.edit_text(
            "[ERR] Rust+ не ответил (таймаут). Проверь Rust+ пару/токен, активный сервер и доступность Rust+.",
            parse_mode="HTML",
        )
    except Exception as e:
        await wait_msg.edit_text(f"[ERR] Ошибка Rust+: <code>{e}</code>", parse_mode="HTML")
    finally:
        try:
            await asyncio.wait_for(socket_client.disconnect(), timeout=5)
        except Exception:
            pass


@dp.message(Command("server"))
async def cmd_server(message: Message):
    if not is_admin(message.from_user.id if message.from_user else None):
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        srv = get_active_rust_server()
        if not srv:
            await message.answer("Активный сервер не задан. Пример: <code>/server 79.137.98.16:28015</code>", parse_mode="HTML")
        else:
            await message.answer(f"Активный сервер: <code>{srv.get('ip')}:{srv.get('port')}</code>", parse_mode="HTML")
        return
    parsed = parse_address(parts[1])
    if not parsed:
        await message.answer("Формат: <code>/server 79.137.98.16:28015</code>", parse_mode="HTML")
        return
    ip, port = parsed
    set_active_server(ip, port)
    await message.answer(f"[OK] Активный сервер: <code>{ip}:{port}</code>\nТеперь можно /time и /events.", parse_mode="HTML")


@dp.message(Command("grid"))
async def cmd_grid(message: Message):
    parts = (message.text or "").replace(",", " ").split()
    if len(parts) < 3:
        await message.answer("Пример: <code>/grid -450 820</code> или <code>/grid -450 820 8000</code>", parse_mode="HTML")
        return
    try:
        x = float(parts[1])
        z = float(parts[2])
        map_size = float(parts[3]) if len(parts) > 3 else MAP_SIZE
    except ValueError:
        await message.answer("Координаты должны быть числами.", parse_mode="HTML")
        return
    grid = coords_to_grid(x, z, map_size=map_size)
    await message.answer(
        f"<b>Квадрат:</b> <code>{grid}</code>\n<b>X:</b> <code>{x}</code> <b>Z:</b> <code>{z}</code>\n<b>Карта:</b> <code>{int(map_size)}</code>",
        parse_mode="HTML",
    )


@dp.message(Command("alerts"))
async def cmd_alerts(message: Message):
    if not is_admin(message.from_user.id if message.from_user else None):
        return
    settings = load_settings()
    # по умолчанию привязываем текущий чат для Telegram-уведомлений
    if settings.get("telegram_chat_id") is None:
        settings["telegram_chat_id"] = message.chat.id
        save_settings(settings)
    await message.answer(build_alerts_text(settings), parse_mode="HTML", reply_markup=build_alerts_keyboard(settings))


@dp.message(Command("raid"))
async def cmd_raid(message: Message):
    parts = (message.text or "").split()
    if len(parts) == 1:
        lines = ["<b>Калькулятор рейда</b>", "Пример: <code>/raid stone_wall 2</code>", "", "<b>Цели:</b>"]
        for key, (name, _) in RAID_COSTS.items():
            lines.append(f"• <code>{key}</code> — {name}")
        await message.answer("\n".join(lines), parse_mode="HTML")
        return
    target = parts[1].lower().strip()
    aliases = {
        "stone": "stone_wall", "stonewall": "stone_wall", "камень": "stone_wall",
        "metal": "metal_wall", "metalwall": "metal_wall", "мвк": "metal_wall",
        "armored": "armored_wall", "armoredwall": "armored_wall", "броня": "armored_wall",
        "sheet": "sheet_door", "door": "sheet_door", "дверь": "sheet_door",
        "garage": "garage_door", "гараж": "garage_door", "гаражка": "garage_door",
        "armoreddoor": "armored_door", "бронедверь": "armored_door",
    }
    target = aliases.get(target, target)
    if target not in RAID_COSTS:
        await message.answer("Не знаю такую цель. Напиши <code>/raid</code> для списка.", parse_mode="HTML")
        return
    count = 1
    if len(parts) > 2:
        try:
            count = max(1, min(int(parts[2]), 50))
        except ValueError:
            count = 1
    name, costs = RAID_COSTS[target]
    lines = [f"<b>Рейд: {name} x{count}</b>"]
    for item, amount in costs.items():
        lines.append(f"• {item}: <b>{amount * count}</b>")
    await message.answer("\n".join(lines), parse_mode="HTML")


@dp.message(Command("death"))
async def cmd_death(message: Message):
    if not is_admin(message.from_user.id if message.from_user else None):
        return

    parts = (message.text or "").split(maxsplit=1)
    args = (parts[1].strip().lower() if len(parts) > 1 else "")
    settings = load_settings()

    if args in {"on", "off", "status"}:
        if args == "on":
            settings["death_notify"] = True
            save_settings(settings)
            await message.answer("✅ Уведомления о смертях в Rust team chat: ВКЛ. (нужен активный сервер + Rust+ токен).", parse_mode="HTML")
            return
        if args == "off":
            settings["death_notify"] = False
            save_settings(settings)
            await message.answer("❌ Уведомления о смертях в Rust team chat: ВЫКЛ.", parse_mode="HTML")
            return
        await message.answer(f"Смерти в Rust team chat: {_onoff(settings.get('death_notify', False))}\nВкл: <code>/death on</code>\nВыкл: <code>/death off</code>", parse_mode="HTML")
        return

    if len(parts) < 2:
        await message.answer(
            "Использование:\n"
            "• <code>/death on</code> — вкл уведомления о смертях в Rust chat\n"
            "• <code>/death off</code> — выкл\n"
            "• <code>/death Ник D6</code> — отправить сообщение о смерти сейчас\n"
            "• <code>/death Ник -450 820</code> — по координатам",
            parse_mode="HTML",
        )
        return

    # ручной режим: /death Ник D6  или  /death Ник -450 820 [4000]
    raw = parts[1].strip()
    m = re.match(r"^(.+?)\s+([A-Za-z]{1,2}\d{1,2})\s*$", raw)
    player = None
    grid = None
    if m:
        player = m.group(1).strip()
        grid = m.group(2).upper()
    else:
        m2 = re.match(r"^(.+?)\s+(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)(?:\s+(\d+(?:\.\d+)?))?\s*$", raw)
        if m2:
            player = m2.group(1).strip()
            x = float(m2.group(2)); z = float(m2.group(3))
            map_size = float(m2.group(4)) if m2.group(4) else MAP_SIZE
            grid = coords_to_grid(x, z, map_size=map_size)
    if not player or not grid:
        await message.answer("Формат: <code>/death Ник D6</code> или <code>/death Ник -450 820</code>", parse_mode="HTML")
        return

    death_text = f"{player} | {grid} | {time.strftime('%H:%M:%S')}"
    sent = False
    err = None
    if settings.get("death_notify", False):
        srv = get_active_rust_server()
        details = build_server_details(srv, message.from_user.id if message.from_user else None) if srv else None
        if details:
            socket_client = RustSocket(details)
            try:
                await asyncio.wait_for(socket_client.connect(), timeout=20)
                await asyncio.wait_for(socket_client.send_team_message(death_text[:180]), timeout=15)
                sent = True
            except asyncio.TimeoutError:
                err = "таймаут подключения к Rust+"
            except Exception as e:
                err = str(e)
            finally:
                try:
                    await asyncio.wait_for(socket_client.disconnect(), timeout=5)
                except Exception:
                    pass
        else:
            err = "нет активного сервера или Rust+ токена"
    status = "и отправлено в Rust team chat" if sent else "сформировано (в Rust chat не отправлено: выключено или нет подключения)"
    if err and not sent and settings.get("death_notify", False):
        status = f"сформировано, но не отправлено в Rust chat ({err[:80]})"
    await message.answer(f"<b>Смерть:</b> <code>{death_text}</code>\n<i>{status}</i>", parse_mode="HTML")


@dp.message(F.text)
async def handle_text(message: types.Message):
    raw = (message.text or "").strip()

    # Если пользователь просто скинул токен (или ссылку /token) — сохраняем токен по Telegram ID
    if looks_like_token(raw):
        if not is_admin(message.from_user.id if message.from_user else None):
            return
        try:
            await message.delete()
        except Exception:
            pass
        saved = save_user_token(raw, message.from_user.id)
        steam_line = f"\n<b>Steam ID:</b> <code>{saved['steam_id']}</code>" if saved.get("steam_id") else ""
        await message.answer(
            f"[OK] <b>Токен сохранён для вашего ID {message.from_user.id}!</b>{steam_line}\n"
            "Теперь скиньте <code>ip:port</code> для статуса сервера.",
            parse_mode="HTML",
        )
        return

    parsed = parse_address(raw)
    if not parsed:
        await message.answer(
            "Пришлите адрес сервера в виде <code>79.137.98.16:28015</code>, либо используйте <code>/help</code>",
            parse_mode="HTML",
        )
        return

    ip, port = parsed
    msg = await message.answer("Проверяю сервер...")
    report = await fetch_server_info(ip, port)
    set_active_server(ip, port)
    await msg.edit_text(
        report + f"\n\n<i>Этот сервер сохранён как активный. Теперь можно /time и /events.</i>",
        parse_mode="HTML",
        reply_markup=get_refresh_keyboard(ip, port),
    )


@dp.callback_query(F.data.startswith("refresh:"))
async def cb_refresh(callback: CallbackQuery):
    _, ip, port_str = (callback.data or "").split(":", 2)
    port = int(port_str)
    report = await fetch_server_info(ip, port)
    try:
        await callback.message.edit_text(
            report,
            parse_mode="HTML",
            reply_markup=get_refresh_keyboard(ip, port),
        )
    except Exception:
        pass
    await callback.answer("Обновил")


@dp.callback_query(F.data.startswith("set:"))
async def cb_settings(callback: CallbackQuery):
    if not is_admin(callback.from_user.id if callback.from_user else None):
        await callback.answer("Нет доступа", show_alert=True)
        return
    settings = load_settings()
    action = (callback.data or "")
    if action == "set:refresh":
        pass
    elif action.startswith("set:toggle:"):
        key = action.split(":", 2)[2]
        if key in settings["events"]:
            settings["events"][key] = not settings["events"][key]
        elif key in ("notify_rust_chat", "notify_telegram", "death_notify"):
            settings[key] = not settings.get(key, False)
            if key == "notify_telegram" and settings.get("telegram_chat_id") is None and callback.message:
                settings["telegram_chat_id"] = callback.message.chat.id
        save_settings(settings)
    try:
        await callback.message.edit_text(
            build_alerts_text(settings),
            parse_mode="HTML",
            reply_markup=build_alerts_keyboard(settings),
        )
    except Exception:
        pass
    await callback.answer("Ок")


async def health_handler(request: web.Request) -> web.Response:
    return web.Response(text="ok")


async def start_health_server() -> None:
    """Минимальный HTTP-сервер для Render / healthcheck."""
    app = web.Application()
    app.router.add_get("/", health_handler)
    app.router.add_get("/health", health_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", "8080"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logging.info("Health-сервер слушает порт %s", port)


async def main():
    await start_health_server()
    global chat_watch_task
    if chat_watch_enabled:
        chat_watch_task = asyncio.create_task(watch_rust_team_chat())
        logging.info("Rust chat watcher включён")
    else:
        logging.info("Rust chat watcher выключен (RUST_CHAT_WATCH=0)")
    logging.info("Бот запущен!")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
