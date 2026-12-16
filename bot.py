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
                f"━━━━━━━━━━━━━━━━━━\n"
                f"<b>Подключение:</b> <code>connect {ip}:{port}</code>\n"
                f"<b>Онлайн:</b> {info.player_count}/{info.max_players} (Очередь: {queued})\n"
                f"<b>Карта:</b> {info.map_name}\n"
                f"{fps_line}"
                f"<b>Пинг до бота:</b> {ping} мс (Query: {q_port})\n"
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
        f"<i>Проверены порты {ports_to_try} и база BattleMetrics.</i>"
    )


def get_refresh_keyboard(ip: str, port: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Обновить", callback_data=f"refresh:{ip}:{port}")]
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


def build_server_details(srv: dict, user_id: int | None) -> ServerDetails | None:
    """Берёт ip/port из servers.json, а токен/ID — из servers.json или токена пользователя."""
    saved = get_user_token(user_id)
    payload = decode_jwt_payload(saved["auth_token"]) if saved and saved.get("auth_token") else {}

    ip = srv.get("ip")
    port = srv.get("port")
    player_id = srv.get("playerId") or payload.get("steamId") or (saved or {}).get("steam_id")
    player_token = srv.get("playerToken") or (saved or {}).get("auth_token")

    if not ip or not port or not player_id or not player_token:
        return None
    return ServerDetails(ip, int(port), str(player_id), player_token)


# ---------- Команды ----------
@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    token_status = "Сохранён" if has_any_token() else "Не задан (просто скинь токен или /token)"
    await message.answer(
        "<b>RustInfo бот готов к работе.</b>\n\n"
        f"<b>Токен:</b> {token_status}\n\n"
        "<b>Что можно сделать сразу:</b>\n"
        "• Скинь <b>токен</b> (или <code>/token ...</code>) — сохраню его\n"
        "• Скинь <code>ip:port</code> или <code>connect ip:port</code> — покажу статус сервера\n"
        "• <code>/time</code> — время на активном сервере\n"
        "• <code>/events</code> — время и ивенты на активном сервере\n"
        "• <code>/fcm</code> — зарегистрировать FCM (нужны ключи в окружении)\n"
        "• <code>/death &lt;строка&gt;</code> — ник, квадрат карты и время смерти",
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
        await socket_client.connect()
        rust_time = await socket_client.get_time()
        await socket_client.disconnect()

        await wait_msg.edit_text(
            f"<b>Время на сервере: {srv.get('name', srv['ip'])}</b>\n"
            f"{format_rust_time_details(rust_time)}\n"
            f"<i>Обновлено: {time.strftime('%H:%M:%S')}</i>",
            parse_mode="HTML",
        )
    except Exception as e:
        try:
            await socket_client.disconnect()
        except Exception:
            pass
        await wait_msg.edit_text(f"[ERR] Не удалось получить время: <code>{e}</code>", parse_mode="HTML")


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
        await socket_client.connect()
        info = await socket_client.get_info()
        rust_time = await socket_client.get_time()
        markers = await socket_client.get_markers()
        await socket_client.disconnect()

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
    except Exception as e:
        try:
            await socket_client.disconnect()
        except Exception:
            pass
        await wait_msg.edit_text(f"[ERR] Ошибка Rust+: <code>{e}</code>", parse_mode="HTML")


@dp.message(Command("death"))
async def cmd_death(message: Message):
    if not is_admin(message.from_user.id if message.from_user else None):
        return

    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await message.answer(
            "Пример: <code>/death PlayerName died at (-450.0, 12.0, 820.0) 14:25</code>",
            parse_mode="HTML",
        )
        return

    death = parse_death_event(parts[1])
    if not death:
        await message.answer("[ERR] Не нашёл ник и координаты/квадрат в строке.", parse_mode="HTML")
        return

    await message.answer(format_death_message(death), parse_mode="HTML")


@dp.message(F.text)
async def handle_text(message: types.Message):
    raw = (message.text or "").strip()

    # Если пользователь просто вставил токен без команды /token — сохраняем молча и безопасно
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
            f"[OK] <b>Токен сохранён для твоего ID {message.from_user.id}!</b>{steam_line}\n"
            "Теперь отправь <code>ip:port</code> для проверки сервера.",
            parse_mode="HTML",
        )
        return

    parsed = parse_address(raw)
    if not parsed:
        await message.answer(
            "Кинь адрес сервера в виде <code>79.137.98.16:28015</code>, токен или команду <code>/death ...</code>",
            parse_mode="HTML",
        )
        return

    ip, port = parsed
    msg = await message.answer("Проверяю сервер...")
    report = await fetch_server_info(ip, port)
    await msg.edit_text(
        report,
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
    logging.info("Бот запущен!")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
