"""
Telegram-бот: показывает удалённые и изменённые сообщения из ваших личных чатов.

Работает через «Telegram для бизнеса» (нужен Telegram Premium): вы подключаете
бота в Настройки → Telegram для бизнеса → Чат-боты, и Telegram начинает
пересылать боту сообщения из ваших личных чатов. Бот запоминает их, а когда
собеседник что-то удаляет или правит — присылает вам копию.

Без сторонних библиотек: нужен только Python 3.10+.
Запуск:  python bot.py
"""

import html
import json
import logging
import os
import sqlite3
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE = Path(__file__).resolve().parent
DB_PATH = BASE / "cache.db"

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
log = logging.getLogger("deleted-bot")


# ---------- настройки ----------

def load_env(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_env(BASE / ".env")

BOT_TOKEN = os.environ["BOT_TOKEN"]
# Кому разрешено подключать бота (id через запятую). Пусто — любому владельцу Premium.
ALLOWED_USERS = {int(x) for x in os.environ.get("ALLOWED_USERS", "").replace(" ", "").split(",") if x}
NOTIFY_EDITS = os.environ.get("NOTIFY_EDITS", "1") == "1"
KEEP_DAYS = int(os.environ.get("KEEP_DAYS", "30"))

API = f"https://api.telegram.org/bot{BOT_TOKEN}/"


def api(method: str, **params):
    data = json.dumps(params).encode()
    req = urllib.request.Request(API + method, data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=70) as resp:
            body = json.load(resp)
    except urllib.error.HTTPError as e:
        body = json.load(e)
    if not body.get("ok"):
        raise RuntimeError(f"{method}: {body.get('description')}")
    return body["result"]


# ---------- база ----------

db = sqlite3.connect(DB_PATH)
db.executescript(
    """
    CREATE TABLE IF NOT EXISTS messages (
        conn_id    TEXT NOT NULL,
        chat_id    INTEGER NOT NULL,
        msg_id     INTEGER NOT NULL,
        chat_name  TEXT,
        sender     TEXT,
        text       TEXT,
        media_kind TEXT,
        file_id    TEXT,
        extra      TEXT,
        date       INTEGER,
        PRIMARY KEY (conn_id, chat_id, msg_id)
    );
    CREATE TABLE IF NOT EXISTS connections (
        conn_id      TEXT PRIMARY KEY,
        user_id      INTEGER,
        user_chat_id INTEGER,
        enabled      INTEGER
    );
    """
)
db.commit()


def remember_connection(c: dict) -> None:
    db.execute(
        "INSERT OR REPLACE INTO connections VALUES (?,?,?,?)",
        (c["id"], c["user"]["id"], c["user_chat_id"], int(c.get("is_enabled", True))),
    )
    db.commit()


def get_connection(conn_id: str):
    """(user_id, user_chat_id) владельца аккаунта или None, если подключение чужое."""
    row = db.execute(
        "SELECT user_id, user_chat_id, enabled FROM connections WHERE conn_id=?", (conn_id,)
    ).fetchone()
    if row is None:
        try:
            remember_connection(api("getBusinessConnection", business_connection_id=conn_id))
        except Exception as e:
            log.warning("не получилось узнать подключение %s: %s", conn_id, e)
            return None
        return get_connection(conn_id)
    user_id, user_chat_id, enabled = row
    if not enabled or (ALLOWED_USERS and user_id not in ALLOWED_USERS):
        return None
    return user_id, user_chat_id


# ---------- разбор сообщений ----------

def person(u: dict | None) -> str:
    if not u:
        return "неизвестно"
    name = " ".join(p for p in (u.get("first_name"), u.get("last_name")) if p) or u.get("title") or "без имени"
    if u.get("username"):
        name += f" (@{u['username']})"
    return name


# тип вложения → (подпись, метод отправки, имя параметра)
MEDIA = {
    "photo": ("фото", "sendPhoto", "photo"),
    "video": ("видео", "sendVideo", "video"),
    "animation": ("GIF", "sendAnimation", "animation"),
    "voice": ("голосовое", "sendVoice", "voice"),
    "video_note": ("кружок", "sendVideoNote", "video_note"),
    "audio": ("аудио", "sendAudio", "audio"),
    "document": ("файл", "sendDocument", "document"),
    "sticker": ("стикер", "sendSticker", "sticker"),
}


def extract(msg: dict):
    """-> (text, media_kind, file_id, extra)"""
    text = msg.get("text") or msg.get("caption") or ""
    for kind in MEDIA:
        if kind in msg:
            obj = msg[kind]
            if kind == "photo":
                obj = obj[-1]  # самое большое разрешение
            return text, kind, obj["file_id"], None
    if "location" in msg:
        loc = msg["location"]
        return text, "location", None, f"{loc['latitude']},{loc['longitude']}"
    if "contact" in msg:
        c = msg["contact"]
        return text, "contact", None, f"{c.get('first_name', '')} {c.get('last_name', '')} {c.get('phone_number', '')}".strip()
    if "poll" in msg:
        p = msg["poll"]
        return text, "poll", None, p["question"] + "\n" + "\n".join("• " + o["text"] for o in p["options"])
    return text, None, None, None


def kind_label(kind: str | None) -> str:
    if kind in MEDIA:
        return MEDIA[kind][0]
    return {"location": "геолокация", "contact": "контакт", "poll": "опрос"}.get(kind, kind or "")


# ---------- отправка владельцу ----------

def send_text(chat_id: int, text: str) -> int | None:
    first = None
    for i in range(0, len(text), 4000):
        chunk = text[i:i + 4000]
        try:
            sent = api("sendMessage", chat_id=chat_id, text=chunk, parse_mode="HTML",
                       link_preview_options={"is_disabled": True})
        except RuntimeError:
            # разрез мог попасть внутрь тега — без разметки
            sent = api("sendMessage", chat_id=chat_id, text=chunk)
        first = first or sent["message_id"]
    return first


def send_media(chat_id: int, kind: str, file_id: str, reply_to: int | None) -> None:
    _, method, param = MEDIA[kind]
    params = {"chat_id": chat_id, param: file_id}
    if reply_to:
        params["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
    try:
        api(method, **params)
    except RuntimeError as e:
        log.warning("не удалось отправить вложение: %s", e)


# ---------- обработчики ----------

def on_connection(c: dict) -> None:
    remember_connection(c)
    user = c["user"]
    if ALLOWED_USERS and user["id"] not in ALLOWED_USERS:
        log.info("подключение от постороннего %s проигнорировано", user["id"])
        return
    text = ("✅ Бот подключён. Буду присылать сюда удалённые и изменённые сообщения из ваших личных чатов."
            if c.get("is_enabled", True) else "⏸ Бот отключён от вашего аккаунта.")
    try:
        api("sendMessage", chat_id=c["user_chat_id"], text=text)
    except RuntimeError as e:
        log.warning("не смог написать владельцу (нажмите /start в боте): %s", e)


def on_message(msg: dict) -> None:
    conn_id = msg["business_connection_id"]
    owner = get_connection(conn_id)
    if not owner:
        return
    if msg.get("from", {}).get("id") == owner[0]:
        return  # свои сообщения не запоминаем
    text, kind, file_id, extra = extract(msg)
    db.execute(
        "INSERT OR REPLACE INTO messages VALUES (?,?,?,?,?,?,?,?,?,?)",
        (conn_id, msg["chat"]["id"], msg["message_id"], person(msg["chat"]), person(msg.get("from")),
         text, kind, file_id, extra, msg["date"]),
    )
    db.commit()


def on_edited(msg: dict) -> None:
    conn_id = msg["business_connection_id"]
    owner = get_connection(conn_id)
    if not owner or msg.get("from", {}).get("id") == owner[0]:
        return
    key = (conn_id, msg["chat"]["id"], msg["message_id"])
    row = db.execute(
        "SELECT chat_name, sender, text FROM messages WHERE conn_id=? AND chat_id=? AND msg_id=?", key
    ).fetchone()
    new_text = msg.get("text") or msg.get("caption") or ""
    if not row:
        on_message(msg)
        return
    chat_name, sender, old_text = row
    db.execute("UPDATE messages SET text=? WHERE conn_id=? AND chat_id=? AND msg_id=?", (new_text, *key))
    db.commit()
    if NOTIFY_EDITS and old_text != new_text:
        send_text(owner[1],
                  f"✏️ <b>Изменено</b>\n"
                  f"Чат: {html.escape(chat_name)}\n"
                  f"От: {html.escape(sender)}\n\n"
                  f"<b>Было:</b>\n{html.escape(old_text) or '—'}\n\n"
                  f"<b>Стало:</b>\n{html.escape(new_text) or '—'}")


def on_deleted(d: dict) -> None:
    conn_id = d["business_connection_id"]
    owner = get_connection(conn_id)
    if not owner:
        return
    chat_id = d["chat"]["id"]
    for msg_id in d["message_ids"]:
        key = (conn_id, chat_id, msg_id)
        row = db.execute(
            "SELECT chat_name, sender, text, media_kind, file_id, extra, date "
            "FROM messages WHERE conn_id=? AND chat_id=? AND msg_id=?", key
        ).fetchone()
        if not row:
            continue  # пришло до подключения бота или это ваше сообщение
        chat_name, sender, text, kind, file_id, extra, date = row
        parts = [
            "🗑 <b>Удалено</b>",
            f"Чат: {html.escape(chat_name)}",
            f"От: {html.escape(sender)}",
            f"Отправлено: {time.strftime('%d.%m.%Y %H:%M', time.localtime(date))}",
        ]
        if kind:
            parts.append(f"Вложение: {kind_label(kind)}")
        parts.append("")
        if text:
            parts.append(html.escape(text))
        if extra:
            parts.append(html.escape(extra))
        if not text and not extra and not kind:
            parts.append("<i>(без текста)</i>")
        report_id = send_text(owner[1], "\n".join(parts))
        if kind in MEDIA and file_id:
            send_media(owner[1], kind, file_id, report_id)
        db.execute("DELETE FROM messages WHERE conn_id=? AND chat_id=? AND msg_id=?", key)
        db.commit()


def on_private(msg: dict) -> None:
    """Обычные сообщения боту — отвечаем подсказкой."""
    if msg.get("chat", {}).get("type") != "private":
        return
    api("sendMessage", chat_id=msg["chat"]["id"], text=(
        "Привет! Я показываю удалённые и изменённые сообщения.\n\n"
        "Подключите меня: Настройки → Telegram для бизнеса → Чат-боты → введите мой @username "
        "и выберите, к каким чатам дать доступ. Нужен Telegram Premium."
    ))


HANDLERS = {
    "business_connection": on_connection,
    "business_message": on_message,
    "edited_business_message": on_edited,
    "deleted_business_messages": on_deleted,
    "message": on_private,
}


def cleanup() -> None:
    db.execute("DELETE FROM messages WHERE date < ?", (int(time.time()) - KEEP_DAYS * 86400,))
    db.commit()


def main() -> None:
    me = api("getMe")
    log.info("бот @%s запущен", me["username"])
    offset = None
    last_cleanup = 0.0
    while True:
        try:
            updates = api("getUpdates", offset=offset, timeout=50, allowed_updates=list(HANDLERS))
        except Exception as e:
            log.warning("ошибка связи: %s — повтор через 5 с", e)
            time.sleep(5)
            continue
        for upd in updates:
            offset = upd["update_id"] + 1
            for key, handler in HANDLERS.items():
                if key in upd:
                    try:
                        handler(upd[key])
                    except Exception:
                        log.exception("ошибка при обработке %s", key)
        if time.time() - last_cleanup > 3600:
            cleanup()
            last_cleanup = time.time()


if __name__ == "__main__":
    main()
