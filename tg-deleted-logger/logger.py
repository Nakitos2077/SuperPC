"""
Telegram: показывает удалённые (и изменённые) сообщения из ваших чатов.

Работает от имени вашего аккаунта (userbot на Telethon): запоминает каждое
входящее сообщение в локальную базу, а когда собеседник его удаляет —
присылает копию в «Избранное» (или в указанный LOG_CHAT).

Запуск:  python logger.py   (при первом запуске попросит номер и код входа)
"""

import asyncio
import html
import logging
import os
import sqlite3
import time
from pathlib import Path

from telethon import TelegramClient, events
from telethon.tl.types import PeerChannel, User

BASE = Path(__file__).resolve().parent
MEDIA_DIR = BASE / "media"
DB_PATH = BASE / "cache.db"

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO
)
log = logging.getLogger("deleted-logger")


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

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
LOG_CHAT_RAW = os.environ.get("LOG_CHAT", "me")
WATCH = {w.strip() for w in os.environ.get("WATCH", "private,groups").split(",") if w.strip()}
SAVE_MEDIA = os.environ.get("SAVE_MEDIA", "private")
MAX_MEDIA_BYTES = int(float(os.environ.get("MAX_MEDIA_MB", "20")) * 1024 * 1024)
NOTIFY_EDITS = os.environ.get("NOTIFY_EDITS", "1") == "1"
KEEP_DAYS = int(os.environ.get("KEEP_DAYS", "14"))


# ---------- база ----------

db = sqlite3.connect(DB_PATH)
db.execute(
    """
    CREATE TABLE IF NOT EXISTS messages (
        channel_id INTEGER NOT NULL,   -- 0 для личных чатов и обычных групп
        msg_id     INTEGER NOT NULL,
        chat_id    INTEGER,
        chat_title TEXT,
        sender     TEXT,
        text       TEXT,
        media_path TEXT,
        media_kind TEXT,
        date       INTEGER,
        PRIMARY KEY (channel_id, msg_id)
    )
    """
)
db.commit()


def channel_key(peer) -> int:
    # В личках и обычных группах id сообщений уникальны на весь аккаунт,
    # а в супергруппах/каналах — только внутри канала. Удаление из лички
    # приходит без chat_id, поэтому ищем по (0, msg_id).
    return peer.channel_id if isinstance(peer, PeerChannel) else 0


def display_name(entity) -> str:
    if entity is None:
        return "неизвестно"
    if isinstance(entity, User):
        name = " ".join(p for p in (entity.first_name, entity.last_name) if p) or "без имени"
        if entity.username:
            name += f" (@{entity.username})"
        return name
    return getattr(entity, "title", None) or str(getattr(entity, "id", "?"))


def chat_kind(event) -> str:
    if event.is_private:
        return "private"
    if event.is_group:
        return "groups"
    return "channels"


def media_kind(msg) -> str | None:
    if msg.photo:
        return "фото"
    if msg.sticker:
        return "стикер"
    if msg.gif:
        return "GIF"
    if msg.voice:
        return "голосовое"
    if msg.video_note:
        return "кружок"
    if msg.video:
        return "видео"
    if msg.audio:
        return "аудио"
    if msg.document:
        return "файл"
    if msg.geo:
        return "геолокация"
    if msg.contact:
        return "контакт"
    if msg.poll:
        return "опрос"
    if msg.media:
        return "медиа"
    return None


def media_size(msg) -> int:
    if msg.file and msg.file.size:
        return msg.file.size
    return 0


# ---------- клиент ----------

# catch_up=True — после переподключения догоняет пропущенные события
client = TelegramClient(str(BASE / "account"), API_ID, API_HASH, catch_up=True)
log_chat = None     # куда шлём отчёты
log_chat_id = None


def should_watch(event) -> bool:
    if event.out:
        return False  # свои сообщения не интересны
    if log_chat is not None and event.chat_id == log_chat_id:
        return False
    return chat_kind(event) in WATCH


@client.on(events.NewMessage())
async def on_new(event):
    if not should_watch(event):
        return
    msg = event.message
    kind = media_kind(msg)
    media_path = None

    want_media = SAVE_MEDIA == "all" or (SAVE_MEDIA == "private" and event.is_private)
    if kind and want_media and msg.file and media_size(msg) <= MAX_MEDIA_BYTES:
        try:
            MEDIA_DIR.mkdir(exist_ok=True)
            target = MEDIA_DIR / f"{event.chat_id}_{msg.id}"
            media_path = await msg.download_media(file=str(target))
        except Exception as e:  # медиа не критично
            log.warning("не удалось скачать медиа %s: %s", msg.id, e)

    sender = await event.get_sender()
    chat = await event.get_chat()
    db.execute(
        "INSERT OR REPLACE INTO messages VALUES (?,?,?,?,?,?,?,?,?)",
        (
            channel_key(msg.peer_id),
            msg.id,
            event.chat_id,
            display_name(chat),
            display_name(sender),
            msg.message or "",
            media_path,
            kind,
            int(msg.date.timestamp()),
        ),
    )
    db.commit()


@client.on(events.MessageEdited())
async def on_edit(event):
    if not should_watch(event):
        return
    msg = event.message
    key = (channel_key(msg.peer_id), msg.id)
    row = db.execute(
        "SELECT chat_title, sender, text FROM messages WHERE channel_id=? AND msg_id=?",
        key,
    ).fetchone()
    new_text = msg.message or ""
    if row:
        old_text = row[2]
        db.execute(
            "UPDATE messages SET text=? WHERE channel_id=? AND msg_id=?",
            (new_text, *key),
        )
        db.commit()
        if NOTIFY_EDITS and old_text != new_text and (old_text or new_text):
            await send_report(
                f"✏️ <b>Изменено</b>\n"
                f"Чат: {html.escape(row[0] or '')}\n"
                f"От: {html.escape(row[1] or '')}\n\n"
                f"<b>Было:</b>\n{html.escape(old_text) or '—'}\n\n"
                f"<b>Стало:</b>\n{html.escape(new_text) or '—'}"
            )


@client.on(events.MessageDeleted())
async def on_deleted(event):
    upd = event.original_update
    chan = getattr(upd, "channel_id", None) or 0
    for msg_id in event.deleted_ids:
        row = db.execute(
            "SELECT chat_title, sender, text, media_path, media_kind, date "
            "FROM messages WHERE channel_id=? AND msg_id=?",
            (chan, msg_id),
        ).fetchone()
        if not row:
            continue  # сообщение пришло до запуска или было исключено фильтром
        chat_title, sender, text, media_path, kind, date = row
        when = time.strftime("%d.%m.%Y %H:%M", time.localtime(date))
        parts = [
            "🗑 <b>Удалено</b>",
            f"Чат: {html.escape(chat_title or '')}",
            f"От: {html.escape(sender or '')}",
            f"Отправлено: {when}",
        ]
        if kind:
            parts.append(f"Вложение: {kind}" + ("" if media_path else " (не сохранено)"))
        parts.append("")
        parts.append(html.escape(text) if text else "<i>(без текста)</i>")
        await send_report("\n".join(parts), media_path)

        db.execute(
            "DELETE FROM messages WHERE channel_id=? AND msg_id=?", (chan, msg_id)
        )
        db.commit()


async def send_report(text: str, media_path: str | None = None) -> None:
    try:
        # лимит сообщения 4096 символов — режем на куски
        chunks = [text[i:i + 4000] for i in range(0, len(text), 4000)] or [""]
        first = None
        for chunk in chunks:
            try:
                sent = await client.send_message(log_chat, chunk, parse_mode="html", link_preview=False)
            except Exception:
                # разрез мог попасть внутрь тега — отправим без разметки
                sent = await client.send_message(log_chat, chunk, parse_mode=None, link_preview=False)
            first = first or sent
        if media_path and Path(media_path).exists():
            await client.send_file(log_chat, media_path, reply_to=first)
    except Exception as e:
        log.error("не удалось отправить отчёт: %s", e)


async def cleanup_loop() -> None:
    while True:
        cutoff = int(time.time()) - KEEP_DAYS * 86400
        old = db.execute(
            "SELECT media_path FROM messages WHERE date < ? AND media_path IS NOT NULL",
            (cutoff,),
        ).fetchall()
        for (p,) in old:
            try:
                Path(p).unlink(missing_ok=True)
            except OSError:
                pass
        db.execute("DELETE FROM messages WHERE date < ?", (cutoff,))
        db.commit()
        await asyncio.sleep(3600)


async def main() -> None:
    global log_chat, log_chat_id
    await client.start()
    target = LOG_CHAT_RAW
    if target.lstrip("-").isdigit():
        target = int(target)
    log_chat = await client.get_input_entity(target)
    log_chat_id = await client.get_peer_id(log_chat)
    me = await client.get_me()
    log.info("вошли как %s, отчёты идут в %s, следим за: %s",
             display_name(me), LOG_CHAT_RAW, ", ".join(sorted(WATCH)))
    asyncio.create_task(cleanup_loop())
    await client.run_until_disconnected()


if __name__ == "__main__":
    client.loop.run_until_complete(main())
