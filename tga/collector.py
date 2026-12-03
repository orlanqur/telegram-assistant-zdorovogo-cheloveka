"""Сборщик: MTProto-клиент. Только читает; единственное действие от имени владельца —
отправка черновика, который владелец одобрил кнопкой (см. outbox)."""
import asyncio
import json
import logging
import os
import sys

from telethon import TelegramClient, events, utils
from telethon.errors import FloodWaitError, RPCError
from telethon.tl import functions, types

from . import db, logic

log = logging.getLogger("tga.collector")
SESSION = os.path.join(db.DATA, "session", "account")
PAGE = 100           # сообщений на запрос истории
PAUSE = 2.0          # секунд между запросами истории
CHANNEL_TAIL = 200   # у каналов-вещалок берём только хвост
NEED_SETUP = 3       # код выхода: нужен вход, перезапускать бессмысленно


def make_client():
    api_id, api_hash = os.environ.get("TG_API_ID"), os.environ.get("TG_API_HASH")
    if not api_id or not api_hash:
        return None
    return TelegramClient(SESSION, int(api_id), api_hash, device_model="tg-assistant",
                          system_version="Ubuntu 24.04", app_version="1.0",
                          flood_sleep_threshold=60)


def kind_of(e):
    if isinstance(e, types.User):
        return "bot" if e.bot else "user"
    if isinstance(e, types.Channel):
        return "supergroup" if e.megagroup else "channel"
    return "group"


def media_meta(m):
    if not m.media:
        return None
    for k in ("photo", "voice", "video_note", "video", "audio", "sticker", "gif", "document"):
        if getattr(m, k, None):
            break
    else:
        k = type(m.media).__name__.replace("MessageMedia", "").lower()
    d = {"kind": k}
    f = m.file
    if f is not None:
        d.update({a: v for a in ("name", "size", "duration") if (v := getattr(f, a, None))})
    return json.dumps(d, ensure_ascii=False)


def save_user(conn, e):
    if isinstance(e, types.User):
        conn.execute("INSERT INTO users(id,name,username,is_bot) VALUES(?,?,?,?) ON CONFLICT(id) DO "
                     "UPDATE SET name=excluded.name, username=excluded.username",
                     (e.id, utils.get_display_name(e), e.username, int(bool(e.bot))))


def save_chat(conn, chat_id, e, me_id):
    kind = kind_of(e)
    category = ("personal" if chat_id == me_id else "noise" if kind in ("bot", "channel") else "new")
    conn.execute(
        "INSERT INTO chats(id,kind,title,username,members,category,full_history) VALUES(?,?,?,?,?,?,?) "
        # заглушка от живого события (title IS NULL) получает настоящие категорию и режим истории
        "ON CONFLICT(id) DO UPDATE SET kind=excluded.kind, username=excluded.username, "
        "members=COALESCE(excluded.members, members), "
        "category=CASE WHEN chats.title IS NULL AND chats.category='new' THEN excluded.category "
        "ELSE chats.category END, "
        "full_history=CASE WHEN chats.title IS NULL THEN excluded.full_history ELSE chats.full_history END, "
        "title=excluded.title",
        (chat_id, kind, utils.get_display_name(e), getattr(e, "username", None),
         getattr(e, "participants_count", None), category, int(kind != "channel")))
    save_user(conn, e)


def save_message(conn, m):
    """Вставка или правка. Прежний текст правленого сообщения уходит в edits."""
    if m is None or not isinstance(m, types.Message):
        return                                    # служебные и пустые не храним
    chat_id, text = m.chat_id, m.message or ""
    ts = int(m.date.timestamp())
    if not conn.execute("SELECT 1 FROM chats WHERE id=?", (chat_id,)).fetchone():
        peer = m.peer_id                          # чат ещё не видели — заглушка до сверки диалогов
        kind = "user" if isinstance(peer, types.PeerUser) else \
            "group" if isinstance(peer, types.PeerChat) else "supergroup"
        conn.execute("INSERT OR IGNORE INTO chats(id,kind) VALUES(?,?)", (chat_id, kind))
    old = conn.execute("SELECT text FROM messages WHERE chat_id=? AND id=?", (chat_id, m.id)).fetchone()
    edit = int(m.edit_date.timestamp()) if m.edit_date else None
    if old is None:
        conn.execute(
            "INSERT INTO messages(chat_id,id,date,sender_id,out,reply_to,text,media,mentioned,edit_date) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (chat_id, m.id, ts, m.sender_id, int(bool(m.out)), m.reply_to_msg_id, text,
             media_meta(m), int(bool(m.mentioned)), edit))
    elif old["text"] != text:
        conn.execute("INSERT INTO edits(chat_id,id,edited_at,old_text) VALUES(?,?,?,?)",
                     (chat_id, m.id, edit or db.now(), old["text"]))
        conn.execute("UPDATE messages SET text=?, edit_date=?, media=? WHERE chat_id=? AND id=?",
                     (text, edit, media_meta(m), chat_id, m.id))
    conn.execute("UPDATE chats SET top_id=MAX(top_id,?), last_date=MAX(last_date,?) WHERE id=?",
                 (m.id, ts, chat_id))
    save_user(conn, m.sender)


def mark_deleted(conn, chat_id, ids):
    marks = ",".join("?" * len(ids))
    if chat_id is not None:
        conn.execute(f"UPDATE messages SET deleted_at=? WHERE chat_id=? AND id IN ({marks})",
                     (db.now(), chat_id, *ids))
    else:   # у личных чатов и обычных групп общая нумерация, чат в событии не приходит
        conn.execute(f"UPDATE messages SET deleted_at=? WHERE chat_id>-1000000000000 "
                     f"AND id IN ({marks})", (db.now(), *ids))


async def calm(conn, make):
    """Выполнить запрос, честно пережидая FloodWait."""
    while True:
        try:
            return await make()
        except FloodWaitError as e:
            log.warning("FloodWait %s c", e.seconds)
            if e.seconds > 600:
                db.note(conn, f"Telegram попросил подождать {e.seconds // 60} мин. Жду, ничего не делаю.")
            await asyncio.sleep(e.seconds + 5)


async def peer(client, chat_id, me_id):
    """Получатель строго по сохранённому id.

    Кэш Telethon ищет по «голому» номеру и может вернуть сущность другого типа
    (пользователь 123 → канал -100…123), поэтому результат сверяем с исходным id.
    """
    entity = await client.get_input_entity(chat_id)
    found = me_id if isinstance(entity, types.InputPeerSelf) else utils.get_peer_id(entity)
    if found != chat_id:
        raise LookupError("получатель не совпал с сохранённым чатом")
    return entity


async def sync_dialogs(client, conn, me_id, before=None):
    """Сверка списка диалогов: новые чаты и названия.

    before — {chat_id: верхний id} на момент старта, снятый ДО приёма живых событий.
    С ним догружаем то, что пришло за время простоя: живое сообщение поднимает top_id
    и иначе скрыло бы пропуск. Пока сборщик на связи, пропуски закрывает сам Telethon.
    """
    gaps = []
    async for d in client.iter_dialogs():
        save_chat(conn, d.id, d.entity, me_id)
        if d.date:
            conn.execute("UPDATE chats SET last_date=MAX(last_date,?) WHERE id=?",
                         (int(d.date.timestamp()), d.id))
        if before and before.get(d.id) and d.message and d.message.id > before[d.id]:
            gaps.append((d.id, before[d.id]))
    for chat_id, since in gaps:
        entity = await peer(client, chat_id, me_id)
        msgs = await calm(conn, lambda: client.get_messages(
            entity, min_id=since, limit=None, reverse=True, wait_time=PAUSE))
        for m in msgs:
            save_message(conn, m)
        log.info("gap chat=%s loaded=%s", chat_id, len(msgs))


async def readonly_check(client, conn):
    """Самопроверка: чтение истории не должно менять «непрочитано».

    Берём до трёх диалогов с непрочитанными, читаем страницу истории и тут же заново
    спрашиваем счётчик. Уменьшился — останавливаемся насовсем и зовём владельца.
    Состояния: нет записи — ещё не проверяли; «N из N» — пройдена; «ПРОВАЛ…» — стоим.
    """
    state = db.kv_get(conn, "readonly_check", "")
    if state.startswith("ПРОВАЛ"):
        log.error("readonly check failed earlier — collector stays stopped")
        sys.exit(NEED_SETUP)
    if state:
        return
    same = checked = 0
    async for d in client.iter_dialogs(limit=60):
        if not d.unread_count or checked >= 3:
            continue
        checked += 1
        await client.get_messages(d.input_entity, limit=20)
        await asyncio.sleep(2)
        res = await client(functions.messages.GetPeerDialogsRequest(
            [types.InputDialogPeer(d.input_entity)]))
        same += res.dialogs[0].unread_count >= d.unread_count
    if same < checked:
        db.kv_put(conn, "readonly_check", f"ПРОВАЛ: {same} из {checked}")
        db.note(conn, "СТОП: после чтения истории счётчик непрочитанных уменьшился. "
                      "Сборщик остановлен, загрузку не начинаю — нужен разбор.")
        sys.exit(NEED_SETUP)
    if checked:      # непрочитанных не нашлось — проверим при следующем старте
        db.kv_put(conn, "readonly_check", f"{same} из {checked}")
    log.info("readonly check: %s/%s", same, checked)


async def backfill(client, conn, me_id):
    """Догрузка истории: от свежих чатов к старым, каналы в конце, по странице за раз."""
    while True:
        row = conn.execute("SELECT * FROM chats WHERE backfill_done=0 "
                           "ORDER BY kind='channel', last_date DESC LIMIT 1").fetchone()
        if row is None:
            if db.kv_get(conn, "backfill_announced") != "1" and \
                    conn.execute("SELECT COUNT(*) FROM chats").fetchone()[0]:
                db.kv_put(conn, "backfill_announced", "1")      # один раз; новые чаты догружаем молча
                db.note(conn, "История загружена полностью. " + progress(conn))
            await asyncio.sleep(120)
            continue
        cid = row["id"]
        try:
            entity = await peer(client, cid, me_id)
            msgs = await calm(conn, lambda: client.get_messages(
                entity, limit=PAGE, offset_id=row["backfill_id"] or 0))
        except Exception as e:  # чат недоступен (кикнули, удалён) — запоминаем причину, идём дальше
            log.warning("backfill chat=%s failed: %s", cid, type(e).__name__)
            conn.execute("UPDATE chats SET backfill_done=2 WHERE id=?", (cid,))
            db.kv_put(conn, f"backfill_err:{cid}", type(e).__name__)
            continue
        for m in msgs:
            save_message(conn, m)
        have = conn.execute("SELECT COUNT(*) FROM messages WHERE chat_id=?", (cid,)).fetchone()[0]
        done = len(msgs) < PAGE or (not row["full_history"] and have >= CHANNEL_TAIL)
        conn.execute("UPDATE chats SET backfill_done=?, backfill_id=? WHERE id=?",
                     (int(done), min((m.id for m in msgs), default=row["backfill_id"]), cid))
        if db.kv_get(conn, "backfill_announced") != "1" and \
                db.now() - int(db.kv_get(conn, "backfill_note_ts", "0")) > 3600:
            db.kv_put(conn, "backfill_note_ts", db.now())
            db.note(conn, "Загружаю историю. " + progress(conn))
        await asyncio.sleep(PAUSE)


def progress(conn):
    done, total = conn.execute("SELECT SUM(backfill_done>0), COUNT(*) FROM chats").fetchone()
    n = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    return f"Чатов: {done or 0} из {total}, сообщений: {n}."


def _finish(conn, draft_id, status, text, sent_id=None):
    """Итог отправки. Сбой записи не должен превращать доставленное в «не отправлено»."""
    try:
        conn.execute("UPDATE drafts SET status=?, sent_id=? WHERE id=?", (status, sent_id, draft_id))
        db.note(conn, f"Черновик №{draft_id}: {text}")
    except Exception as e:
        log.error("draft=%s result not recorded: %s", draft_id, type(e).__name__)


async def outbox(client, conn, me_id):
    """Отправка только того, что владелец одобрил кнопкой: один черновик — одна отправка."""
    # упали посреди отправки — результат неясен; повторять нельзя, сообщаем владельцу
    for r in conn.execute("SELECT id FROM drafts WHERE status='sending'").fetchall():
        _finish(conn, r["id"], "failed", "сервис перезапустился во время отправки. "
                                         "Проверь чат — повторно я не отправляю.")
    while True:
        await asyncio.sleep(3)
        row = logic.next_approved(conn, db.now())
        if row is None:
            continue
        try:      # получателя находим ДО захвата: между захватом и отправкой не должно быть ожиданий
            entity = await peer(client, row["chat_id"], me_id)
        except Exception as e:
            log.error("draft=%s peer: %s", row["id"], type(e).__name__)
            _finish(conn, row["id"], "failed", "не отправлен — получатель не найден.")
            continue
        row = logic.claim_draft(conn, db.now(), row["id"])     # здесь же проверяется /panic
        if row is None:
            continue
        try:
            sent = await client.send_message(entity, row["text"], reply_to=row["reply_to"],
                                             parse_mode=None, link_preview=False)
        except RPCError as e:      # Telegram отказал явно — сообщение не ушло
            log.error("draft=%s rejected: %s", row["id"], type(e).__name__)
            _finish(conn, row["id"], "failed", f"не отправлен, Telegram отказал ({type(e).__name__}).")
        except Exception as e:     # обрыв связи: могло уйти, могло нет
            log.error("draft=%s unknown: %s", row["id"], type(e).__name__)
            _finish(conn, row["id"], "failed", "доставка неизвестна (обрыв связи). "
                                               "Проверь чат — повторно я не отправляю.")
        else:
            _finish(conn, row["id"], "sent", "отправлен.", sent.id)


async def housekeeping(client, conn, me_id, before):
    n = 0
    while True:
        db.kv_put(conn, "collector_heartbeat", db.now())
        if n % 20 == 0:            # раз в 10 минут; пропуски за простой — только в первый раз
            try:
                await calm(conn, lambda: sync_dialogs(client, conn, me_id, before if n == 0 else None))
            except Exception as e:
                log.warning("sync failed: %s", type(e).__name__)
        n += 1
        await asyncio.sleep(30)


async def run():
    conn = db.connect()
    client = make_client()
    if client is None:
        log.error("нет TG_API_ID/TG_API_HASH — нужен `tga setup`")
        db.kv_put(conn, "collector_state", "need_setup")
        sys.exit(NEED_SETUP)
    await client.connect()
    if not await client.is_user_authorized():
        log.error("сессия не авторизована — нужен `tga setup`")
        db.kv_put(conn, "collector_state", "need_setup")
        sys.exit(NEED_SETUP)
    me = await client.get_me()
    db.kv_put(conn, "me_id", me.id)
    db.kv_put(conn, "collector_state", "ok")
    before = dict(conn.execute("SELECT id, top_id FROM chats WHERE top_id>0").fetchall())

    @client.on(events.NewMessage())
    async def _new(ev):
        save_message(conn, ev.message)
        db.kv_put(conn, "live_lag", db.now() - int(ev.message.date.timestamp()))

    @client.on(events.MessageEdited())
    async def _edit(ev):
        save_message(conn, ev.message)

    @client.on(events.MessageDeleted())
    async def _del(ev):
        if ev.deleted_ids:
            mark_deleted(conn, ev.chat_id, ev.deleted_ids)

    await readonly_check(client, conn)
    log.info("collector started")
    await asyncio.gather(housekeeping(client, conn, me.id, before), backfill(client, conn, me.id),
                         outbox(client, conn, me.id), client.run_until_disconnected())


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    # Telethon на уровне WARNING может напечатать запрос целиком, вместе с текстом сообщения
    logging.getLogger("telethon").setLevel(logging.ERROR)
    logging.getLogger("telethon.client.messageparse").setLevel(logging.CRITICAL)
    asyncio.run(run())
