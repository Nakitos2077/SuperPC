// Telegram-бот: показывает удалённые и изменённые сообщения из личных чатов.
// Работает через «Telegram для бизнеса» (нужен Premium) на Cloudflare Workers.
//
// Настройка (всё делается в браузере):
//   • Секрет  BOT_TOKEN      — токен от @BotFather
//   • Привязка D1 с именем DB — база для сообщений
//   • (необяз.) переменная ALLOWED_USERS — ваш id; несколько через запятую
//   • (необяз.) переменная TIMEZONE — часовой пояс, по умолчанию Europe/Moscow
// Затем откройте https://<ваш-воркер>.workers.dev/setup — бот готов.

const KEEP_DAYS = 30;

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const secret = await webhookSecret(env.BOT_TOKEN);

    if (url.pathname === "/setup") return setup(url, env, secret);

    if (url.pathname === "/webhook" && request.method === "POST") {
      if (request.headers.get("X-Telegram-Bot-Api-Secret-Token") !== secret) {
        return new Response("forbidden", { status: 403 });
      }
      const update = await request.json();
      try {
        await handle(update, env);
      } catch (e) {
        console.log("ошибка:", e.stack || e);
      }
      if (Math.random() < 0.02) await cleanup(env);
      return new Response("ok");
    }

    return new Response("Бот работает. Для настройки откройте /setup");
  },
};

// ---------- настройка ----------

async function setup(url, env, secret) {
  const problems = [];
  if (!env.BOT_TOKEN) problems.push("Не задан секрет BOT_TOKEN (Settings → Variables and Secrets).");
  if (!env.DB) problems.push("Не подключена база D1 с именем DB (Settings → Bindings).");
  if (problems.length) return page("⚠️ " + problems.join("<br>"));

  await env.DB.batch([
    env.DB.prepare(`CREATE TABLE IF NOT EXISTS messages (
      conn_id TEXT NOT NULL, chat_id INTEGER NOT NULL, msg_id INTEGER NOT NULL,
      chat_name TEXT, sender TEXT, text TEXT, media_kind TEXT, file_id TEXT, extra TEXT,
      date INTEGER, PRIMARY KEY (conn_id, chat_id, msg_id))`),
    env.DB.prepare(`CREATE TABLE IF NOT EXISTS connections (
      conn_id TEXT PRIMARY KEY, user_id INTEGER, user_chat_id INTEGER, enabled INTEGER)`),
  ]);

  try {
    const me = await api(env, "getMe");
    await api(env, "setWebhook", {
      url: `${url.origin}/webhook`,
      secret_token: secret,
      allowed_updates: Object.keys(HANDLERS),
    });
    return page(
      `✅ Готово! Бот <b>@${esc(me.username)}</b> подключён к этому адресу.<br><br>` +
        `Теперь в Telegram: Настройки → Telegram для бизнеса → Чат-боты → @${esc(me.username)}.`
    );
  } catch (e) {
    return page("⚠️ Telegram ответил ошибкой: " + esc(e.message) + "<br>Проверьте BOT_TOKEN.");
  }
}

function page(body) {
  return new Response(
    `<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">` +
      `<body style="font:18px/1.5 system-ui;padding:24px;max-width:560px;margin:auto">${body}</body>`,
    { headers: { "Content-Type": "text/html; charset=utf-8" } }
  );
}

async function webhookSecret(token) {
  const hash = await crypto.subtle.digest("SHA-256", new TextEncoder().encode("wh:" + (token || "")));
  return [...new Uint8Array(hash)].map((b) => b.toString(16).padStart(2, "0")).join("").slice(0, 48);
}

// ---------- Telegram API ----------

async function api(env, method, params = {}) {
  const resp = await fetch(`https://api.telegram.org/bot${env.BOT_TOKEN}/${method}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(params),
  });
  const body = await resp.json();
  if (!body.ok) throw new Error(`${method}: ${body.description}`);
  return body.result;
}

function esc(s) {
  return String(s ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

function person(u) {
  if (!u) return "неизвестно";
  let name = [u.first_name, u.last_name].filter(Boolean).join(" ") || u.title || "без имени";
  if (u.username) name += ` (@${u.username})`;
  return name;
}

function allowed(env, userId) {
  const list = String(env.ALLOWED_USERS || "").split(",").map((s) => s.trim()).filter(Boolean);
  return list.length === 0 || list.includes(String(userId));
}

// ---------- подключения ----------

async function saveConnection(env, c) {
  await env.DB.prepare("INSERT OR REPLACE INTO connections VALUES (?,?,?,?)")
    .bind(c.id, c.user.id, c.user_chat_id, c.is_enabled === false ? 0 : 1)
    .run();
}

// -> { userId, chatId } владельца или null
async function owner(env, connId) {
  let row = await env.DB.prepare("SELECT * FROM connections WHERE conn_id=?").bind(connId).first();
  if (!row) {
    try {
      await saveConnection(env, await api(env, "getBusinessConnection", { business_connection_id: connId }));
    } catch (e) {
      console.log("getBusinessConnection:", e.message);
      return null;
    }
    row = await env.DB.prepare("SELECT * FROM connections WHERE conn_id=?").bind(connId).first();
  }
  if (!row || !row.enabled || !allowed(env, row.user_id)) return null;
  return { userId: row.user_id, chatId: row.user_chat_id };
}

// ---------- разбор сообщений ----------

// тип вложения → [подпись, метод отправки]
const MEDIA = {
  photo: ["фото", "sendPhoto"],
  video: ["видео", "sendVideo"],
  animation: ["GIF", "sendAnimation"],
  voice: ["голосовое", "sendVoice"],
  video_note: ["кружок", "sendVideoNote"],
  audio: ["аудио", "sendAudio"],
  document: ["файл", "sendDocument"],
  sticker: ["стикер", "sendSticker"],
};
const OTHER = { location: "геолокация", contact: "контакт", poll: "опрос" };

function extract(msg) {
  const text = msg.text || msg.caption || "";
  for (const kind of Object.keys(MEDIA)) {
    if (msg[kind]) {
      const obj = kind === "photo" ? msg.photo[msg.photo.length - 1] : msg[kind];
      return { text, kind, fileId: obj.file_id, extra: null };
    }
  }
  if (msg.location) return { text, kind: "location", fileId: null, extra: `${msg.location.latitude},${msg.location.longitude}` };
  if (msg.contact) {
    const c = msg.contact;
    return { text, kind: "contact", fileId: null, extra: [c.first_name, c.last_name, c.phone_number].filter(Boolean).join(" ") };
  }
  if (msg.poll) {
    return { text, kind: "poll", fileId: null, extra: msg.poll.question + "\n" + msg.poll.options.map((o) => "• " + o.text).join("\n") };
  }
  return { text, kind: null, fileId: null, extra: null };
}

// ---------- отправка владельцу ----------

async function sendText(env, chatId, text) {
  let first = null;
  for (let i = 0; i < text.length; i += 4000) {
    const chunk = text.slice(i, i + 4000);
    let sent;
    try {
      sent = await api(env, "sendMessage", {
        chat_id: chatId, text: chunk, parse_mode: "HTML", link_preview_options: { is_disabled: true },
      });
    } catch {
      sent = await api(env, "sendMessage", { chat_id: chatId, text: chunk });
    }
    first = first ?? sent.message_id;
  }
  return first;
}

async function sendMedia(env, chatId, kind, fileId, replyTo) {
  const params = { chat_id: chatId, [kind]: fileId };
  if (replyTo) params.reply_parameters = { message_id: replyTo, allow_sending_without_reply: true };
  try {
    await api(env, MEDIA[kind][1], params);
  } catch (e) {
    console.log("вложение:", e.message);
  }
}

// ---------- обработчики ----------

const HANDLERS = {
  business_connection: onConnection,
  business_message: onMessage,
  edited_business_message: onEdited,
  deleted_business_messages: onDeleted,
  message: onPrivate,
};

async function handle(update, env) {
  for (const [key, fn] of Object.entries(HANDLERS)) {
    if (update[key]) await fn(env, update[key]);
  }
}

async function onConnection(env, c) {
  await saveConnection(env, c);
  if (!allowed(env, c.user.id)) return;
  const text = c.is_enabled === false
    ? "⏸ Бот отключён от вашего аккаунта."
    : "✅ Бот подключён. Буду присылать сюда удалённые и изменённые сообщения из ваших личных чатов.";
  try {
    await api(env, "sendMessage", { chat_id: c.user_chat_id, text });
  } catch (e) {
    console.log("не смог написать владельцу:", e.message);
  }
}

async function onMessage(env, msg) {
  const own = await owner(env, msg.business_connection_id);
  if (!own || msg.from?.id === own.userId) return; // свои сообщения не запоминаем
  const { text, kind, fileId, extra } = extract(msg);
  await env.DB.prepare("INSERT OR REPLACE INTO messages VALUES (?,?,?,?,?,?,?,?,?,?)")
    .bind(msg.business_connection_id, msg.chat.id, msg.message_id, person(msg.chat), person(msg.from),
      text, kind, fileId, extra, msg.date)
    .run();
}

async function onEdited(env, msg) {
  const own = await owner(env, msg.business_connection_id);
  if (!own || msg.from?.id === own.userId) return;
  const key = [msg.business_connection_id, msg.chat.id, msg.message_id];
  const row = await env.DB.prepare("SELECT * FROM messages WHERE conn_id=? AND chat_id=? AND msg_id=?")
    .bind(...key).first();
  if (!row) return onMessage(env, msg);
  const newText = msg.text || msg.caption || "";
  await env.DB.prepare("UPDATE messages SET text=? WHERE conn_id=? AND chat_id=? AND msg_id=?")
    .bind(newText, ...key).run();
  if (env.NOTIFY_EDITS === "0" || row.text === newText) return;
  await sendText(env, own.chatId,
    `✏️ <b>Изменено</b>\nЧат: ${esc(row.chat_name)}\nОт: ${esc(row.sender)}\n\n` +
    `<b>Было:</b>\n${esc(row.text) || "—"}\n\n<b>Стало:</b>\n${esc(newText) || "—"}`);
}

async function onDeleted(env, d) {
  const own = await owner(env, d.business_connection_id);
  if (!own) return;
  for (const msgId of d.message_ids) {
    const key = [d.business_connection_id, d.chat.id, msgId];
    const row = await env.DB.prepare("SELECT * FROM messages WHERE conn_id=? AND chat_id=? AND msg_id=?")
      .bind(...key).first();
    if (!row) continue; // пришло до подключения бота или это ваше сообщение
    const when = new Date(row.date * 1000).toLocaleString("ru-RU", {
      timeZone: env.TIMEZONE || "Europe/Moscow", day: "2-digit", month: "2-digit", year: "numeric", hour: "2-digit", minute: "2-digit",
    });
    const parts = [
      "🗑 <b>Удалено</b>",
      `Чат: ${esc(row.chat_name)}`,
      `От: ${esc(row.sender)}`,
      `Отправлено: ${when}`,
    ];
    if (row.media_kind) parts.push(`Вложение: ${(MEDIA[row.media_kind] || [])[0] || OTHER[row.media_kind] || row.media_kind}`);
    parts.push("");
    if (row.text) parts.push(esc(row.text));
    if (row.extra) parts.push(esc(row.extra));
    if (!row.text && !row.extra && !row.media_kind) parts.push("<i>(без текста)</i>");

    const reportId = await sendText(env, own.chatId, parts.join("\n"));
    if (MEDIA[row.media_kind] && row.file_id) await sendMedia(env, own.chatId, row.media_kind, row.file_id, reportId);
    await env.DB.prepare("DELETE FROM messages WHERE conn_id=? AND chat_id=? AND msg_id=?").bind(...key).run();
  }
}

async function onPrivate(env, msg) {
  if (msg.chat?.type !== "private") return;
  await api(env, "sendMessage", {
    chat_id: msg.chat.id,
    text:
      "Привет! Я показываю удалённые и изменённые сообщения.\n\n" +
      "Подключите меня: Настройки → Telegram для бизнеса → Чат-боты → введите мой @username " +
      "и выберите «Все личные чаты». Нужен Telegram Premium.",
  });
}

async function cleanup(env) {
  const cutoff = Math.floor(Date.now() / 1000) - KEEP_DAYS * 86400;
  await env.DB.prepare("DELETE FROM messages WHERE date < ?").bind(cutoff).run();
}
