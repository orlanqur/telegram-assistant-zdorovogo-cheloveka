"""Управляющий бот (Bot API, long polling) и планировщик заданий мозга.

Команды принимаются только от владельца в личном чате. Сессии аккаунта у этого
процесса нет: отправить от имени владельца он не может, только пометить черновик
одобренным после нажатия кнопки.
"""
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from . import brain, db, docs, logic, webapp

log = logging.getLogger("tga.bot")
TOKEN = os.environ.get("BOT_TOKEN", "")
OWNER = int(os.environ.get("OWNER_ID", "0"))
WEBAPP_URL = os.environ.get("TGA_WEBAPP_URL", "")     # приложение «Задачи»; пусто — кнопок нет
if not (WEBAPP_URL.startswith("https://") and webapp.PORT):      # кривой адрес не должен ломать обычные сообщения
    WEBAPP_URL = ""
MENU = [["Ждут ответа", "Обязательства"], ["Сводка", "Статус"]]
FLAG_RU = {"money": "деньги", "deadline": "срок", "promise": "обещание", "unsure": "не хватило фактов"}
HELP = (
    "Я читаю твою переписку и помогаю не терять хвосты. Отправить что-либо от твоего имени "
    "могу только после кнопки «Да, отправить».\n\n"
    "<b>Кнопки внизу</b> — ждут ответа, обязательства, сводка, статус.\n"
    "<b>Задачи</b> — приложение со всеми пунктами: отметить сделанное, отложить, убрать в долгий "
    "ящик, поставить приоритет, завести свою задачу.\n"
    "<b>Любой текст</b> — вопрос по переписке: «о чём договорились с Ивановым», "
    "«когда обещали оплату по проекту X». Можно и просто поговорить.\n"
    "/find слова — поиск без модели (не тратит лимит)\n"
    "/chats — категории чатов, заглушить\n"
    "/settings — время сводок, порог, лимиты\n"
    "/memory — что я предлагаю запомнить\n"
    "/panic — немедленно запретить любую отправку")


# ---------- Bot API ----------

def api(method, **params):
    req = urllib.request.Request(f"https://api.telegram.org/bot{TOKEN}/{method}",
                                 json.dumps(params).encode(), {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            return json.load(r)["result"]
    except urllib.error.HTTPError as e:
        body = json.loads(e.read() or b"{}")
        if e.code == 429:
            time.sleep(body.get("parameters", {}).get("retry_after", 3) + 1)
            return api(method, **params)
        raise RuntimeError(f"{method}: {e.code} {body.get('description', '')}") from None


def kb(rows):
    """Кнопки под сообщением. Адрес https:// вместо данных — кнопка открывает приложение."""
    def button(text, data):
        return {"text": text, "web_app": {"url": data}} if data.startswith("https://") else \
            {"text": text, "callback_data": data}
    return {"inline_keyboard": [[button(t, d) for t, d in row] for row in rows]}


def send(text, rows=None, **extra):
    """Сообщение владельцу. Длинное режется по строкам, кнопки — к последнему куску."""
    parts, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) > 3800:
            parts.append(cur)
            cur = ""
        cur += line + "\n"
    parts.append(cur)
    for i, part in enumerate(parts):
        last = i == len(parts) - 1
        api("sendMessage", chat_id=OWNER, text=part.strip() or "…", parse_mode="HTML",
            disable_web_page_preview=True,
            **({"reply_markup": kb(rows)} if rows and last else {}), **(extra if last else {}))


def edit(msg_id, text, rows=None):
    if len(text) > 4000:      # не режем молча: кнопки должны стоять под полным текстом
        return send(text, rows)
    try:
        api("editMessageText", chat_id=OWNER, message_id=msg_id, text=text, parse_mode="HTML",
            disable_web_page_preview=True, reply_markup=kb(rows or []))
    except RuntimeError as e:
        if "not modified" not in str(e):
            raise


# ---------- экраны ----------

def due_ru(due, today):
    """Срок словами: «сегодня», «завтра», «просрочено с 01.12», «до 05.12»."""
    d = date.fromisoformat(due)
    gap = (d - date.fromisoformat(today)).days
    return "сегодня" if gap == 0 else "завтра" if gap == 1 else \
        f"просрочено с {d:%d.%m}" if gap < 0 else f"до {d:%d.%m}"


def item_line(conn, n, it, now):
    """Пункт списка: шапка со ссылкой на чат, суть, цитата исходного сообщения."""
    mark = ("⭐ " if it["pinned"] else "") + ("🔥 " if it["urgency"] == 3 and it["kind"] == "waiting" else "")
    due = f" · ⏳ {due_ru(it['due'], brain.day_bounds(conn)[0])}" if it["due"] else ""
    note = f"\n📝 <i>{logic.esc(it['note'])}</i>" if it["note"] else ""
    if it["kind"] == "task":
        return f"<b>{n}.</b> {mark}{logic.esc(it['summary'])}{due}{note}"
    head, when, quote = logic.ref(conn, it["chat_id"], it["msg_id"], now)
    who = f"{logic.esc(it['who'])}: " if it["who"] else ""
    m = conn.execute("SELECT text FROM messages WHERE chat_id=? AND id=? AND deleted_at IS NULL",
                     (it["chat_id"], it["msg_id"])).fetchone()
    urls = "".join(f'\n🔗 <a href="{logic.esc(u)}">{logic.esc(logic.cut(u.split("//", 1)[1], 60))}</a>'
                   for u in logic.links(m["text"] if m else ""))
    return (f"<b>{n}.</b> {mark}{head} · {when}{due}\n{who}{logic.esc(it['summary'])}{note}"
            + (f"\n<blockquote>{quote}</blockquote>" if quote else "") + urls)


def open_items(conn, kinds, now):
    marks, cats = ",".join("?" * len(kinds)), ",".join("?" * len(logic.ACTIVE_CATS))
    return conn.execute(     # категория и «заглушён» берутся текущие: убрал чат в личное — пункты исчезли
        f"SELECT i.* FROM items i LEFT JOIN chats c ON c.id=i.chat_id WHERE i.status='open' "
        f"AND i.kind IN ({marks}) AND i.snooze_until<=? "
        f"AND (i.kind='task' OR (c.muted=0 AND c.category IN ({cats}))) "
        "ORDER BY i.pinned DESC, (i.due IS NULL), i.due, i.urgency DESC, i.created_at",
        (*kinds, now, *logic.ACTIVE_CATS)).fetchall()


def waiting_screen(conn, page=0):
    now = db.now()
    logic.close_answered(conn)
    items = open_items(conn, ("waiting",), now)
    cands = logic.waiting_candidates(conn, now)
    fresh = len(cands)
    if not items and not fresh:
        return "Никто не ждёт ответа. 👌", []
    if not items:     # модель ещё не оценила (или недоступна) — показываем кандидатов как есть
        lines = []
        for i, c in enumerate(cands[:7]):
            head, when, quote = logic.ref(conn, c["chat_id"], c["msg_id"], now)
            lines.append(f"<b>{i + 1}.</b> {head} · {when}\n<blockquote>{quote}</blockquote>")
        return (f"<b>Без ответа: {fresh}</b> — модель их ещё не оценила, показываю по правилам.\n\n"
                + "\n\n".join(lines)), [[("🔄 Оценить моделью", "w:r:0")]]
    page = max(0, min(page, (len(items) - 1) // 5))
    part = items[page * 5:page * 5 + 5]
    text = f"💬 <b>Ждут ответа · {len(items)}</b>\n\n" + "\n\n".join(
        item_line(conn, page * 5 + i + 1, it, now) for i, it in enumerate(part))
    if fresh:
        text += f"\n\nНе разобрано новых: {fresh}."
    rows = [[(f"{page * 5 + i + 1} ✍️ Черновик", f"w:d:{it['id']}"), ("⏰ Завтра", f"w:s:{it['id']}"),
             ("✖️ Не нужно", f"w:x:{it['id']}")] for i, it in enumerate(part)]
    nav = [("‹", f"w:p:{page - 1}")] if page else []
    nav += [("🔄 Обновить", "w:r:0")]
    nav += [("›", f"w:p:{page + 1}")] if (page + 1) * 5 < len(items) else []
    return text, rows + [nav]


def promises_screen(conn):
    now = db.now()
    items = open_items(conn, ("mine", "theirs", "task"), now)
    if not items:
        return "Открытых обязательств нет.", []
    text, rows, n = "", [], 0
    for kind, title in (("mine", "🤝 На мне"), ("theirs", "📥 Мне обещали"), ("task", "📝 Мои задачи")):
        part = [it for it in items if it["kind"] == kind][:4]     # коротко: кнопки должны стоять под своими пунктами
        if not part:
            continue
        text += f"<b>{title}</b>\n\n"
        for it in part:
            n += 1
            text += item_line(conn, n, it, now) + "\n\n"
            rows.append([(f"{n} ✅ Сделано", f"p:ok:{it['id']}"), ("📅 Срок", f"p:mv:{it['id']}"),
                         ("✖️ Убрать", f"p:x:{it['id']}")])
    more = len(items) - n
    if more > 0:
        text += f"…и ещё {more} — весь список в «Задачах»."
        if WEBAPP_URL:
            rows.append([("📋 Открыть задачи", WEBAPP_URL)])
    return text, rows


WEEKDAYS = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")
MONTHS = ("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября",
          "октября", "ноября", "декабря")
DIGEST_TITLE = {"morning": "☀️ <b>Доброе утро</b>", "midday": "🕑 <b>Днём</b>", "evening": "🌙 <b>Вечер</b>"}
VERB = {"waiting": "ответить", "mine": "сделать", "theirs": "напомнить", "task": "сделать"}
MODEL_DOWN = (brain.Limit, brain.ModelError, logic.BadReply)


def digest(conn, kind):
    """Сводка: утром — важное за ночь и план дня, днём — что изменилось, вечером — хвосты.

    Списки и сроки считает Python; модель нужна только утром («важное» и план дня).
    """
    now = db.now()
    today, tomorrow = brain.day_bounds(conn)
    local = datetime.now(brain.tz(conn))
    out = [f"{DIGEST_TITLE[kind]} · {WEEKDAYS[local.weekday()]}, {local.day} {MONTHS[local.month - 1]}"]
    since = max(int(db.kv_get(conn, "last_digest_ts", now - 14 * 3600)), now - 24 * 3600)
    n, chats = conn.execute(
        "SELECT COUNT(*), COUNT(DISTINCT m.chat_id) FROM messages m JOIN chats c ON c.id=m.chat_id "
        "WHERE m.date>=? AND m.out=0 AND c.category NOT IN ('noise','personal')", (since,)).fetchone()
    top = None
    if kind == "morning":
        try:
            top = brain.overnight(conn, since)
        except MODEL_DOWN as e:
            log.warning("digest without model: %s", type(e).__name__)
    logic.close_answered(conn)
    wait = open_items(conn, ("waiting",), now)
    duties = open_items(conn, ("mine", "theirs", "task"), now)
    pool = {it["id"]: it for it in wait + duties}
    # просроченное больше недели назад в сводке не перечисляем: его место — разбор в «Задачах»
    floor = (date.fromisoformat(today) - timedelta(days=7)).isoformat()
    stale = [p for p in duties if p["due"] and p["due"] < floor and not p["pinned"]]
    current = [p for p in duties if p not in stale]

    def about(it):
        if it["kind"] == "task":
            return logic.esc(it["summary"])
        return f"{logic.esc(it['summary'])} — {logic.ref(conn, it['chat_id'], it['msg_id'], now)[0]}"

    # утренний план, из которого убрано закрытое: его повторяют дневные сводки и сбойный пересчёт
    todo = [(i, why) for i, why in logic.saved_plan(conn, today) if i in pool]
    if kind == "morning" and top is not None:       # модель жива — просим план дня
        try:
            todo = brain.plan(conn, wait[:20] + current[:20], [t for _, _, t in top])
            db.kv_put(conn, "plan_day", json.dumps({"day": today, "items": todo}))
        except MODEL_DOWN as e:                     # прежний план на сегодня не затираем
            log.warning("digest without plan: %s", type(e).__name__)
    elif kind == "evening":
        todo = []
    if todo:
        out.append("\n🎯 <b>Сделай сегодня</b>")
        for i, (iid, why) in enumerate(todo, 1):
            out.append(f"<b>{i}.</b> {VERB[pool[iid]['kind']]}: {about(pool[iid])}"
                       + (f"\n     <i>{logic.esc(why)}</i>" if why else ""))
    planned = {iid for iid, _ in todo}
    pinned = [it for it in pool.values() if it["pinned"] and it["id"] not in planned]
    if pinned:
        out.append("\n⭐ <b>В приоритете</b>")
        out += [f"• {VERB[it['kind']]}: {about(it)}" for it in pinned[:6]]
    if top:
        out.append("\n📌 <b>Важное за ночь</b>")
        for chat_id, msg_id, text in top:
            head, when, _ = logic.ref(conn, chat_id, msg_id, now)
            out.append(f"• {logic.esc(text)} — {head}, {when}")
    elif kind == "morning" and top is None:
        out.append("\n<i>Модель недоступна — сводка без «важного»"
                   + ("; план — утренний.</i>" if todo else " и плана дня.</i>"))
    edge = tomorrow if kind == "evening" else today
    hot = [p for p in current if p["due"] and p["due"] <= edge]
    if hot or stale:
        out.append("\n⏳ <b>Сроки</b>")
        for p in hot[:8]:
            side = "мне должны" if p["kind"] == "theirs" else "я должен"
            out.append(f"• <b>{due_ru(p['due'], today)}</b> · {side}: {about(p)}")
        if stale:
            out.append(f"• давно просрочено: {len(stale)} — разбери в «Задачах»: сделано, не нужно или в долгий ящик")
    fresh = [it for it in wait if it["created_at"] >= since]
    show = fresh[:5] if kind == "midday" else wait[:3 if kind == "morning" else 7]
    out.append(f"\n💬 <b>Ждут ответа · {len(wait)}</b>" + (f" (новых: {len(fresh)})" if kind == "midday" else ""))
    out += [item_line(conn, i + 1, it, now) for i, it in enumerate(show)]
    if kind == "midday" and not (todo or pinned or hot or fresh):
        out.append("Новых вопросов и сроков с прошлой сводки нет.")
    if kind == "evening":      # что появилось в папке с документами за день
        fresh_docs, updated = docs.recent(int(datetime.strptime(today, "%Y-%m-%d").replace(tzinfo=brain.tz(conn)).timestamp()))
        if fresh_docs or updated:
            out.append(f"\n📁 <b>Документы за день</b> · новых {len(fresh_docs)}, обновлено {updated}")
            out += [f"• {logic.esc(project or 'без проекта')} — {logic.esc(title)}" for project, title, _ in fresh_docs[:5]]
    out.append(f"\n<i>С прошлой сводки: сообщений {n}, чатов {chats}</i>")
    row = ([("📋 Задачи", WEBAPP_URL)] if WEBAPP_URL else []) + ([("💬 Весь список", "w:p:0")] if wait else [])
    return "\n".join(out), [row] if row else []


def push_urgent(conn):
    """Сразу написать о новых срочных «ждут ответа» (срочность 3), каждый пункт — один раз."""
    now, seen = db.now(), int(db.kv_get(conn, "urgent_seen", "0"))
    hot = [it for it in open_items(conn, ("waiting",), now) if it["urgency"] == 3 and it["id"] > seen]
    for it in hot[:5]:
        send("🔥 <b>Срочно ждут ответа</b>\n" + item_line(conn, 1, it, now),
             [[("✍️ Черновик", f"w:d:{it['id']}"), ("⏰ Завтра", f"w:s:{it['id']}"),
               ("✖️ Не нужно", f"w:x:{it['id']}")]])
    db.kv_put(conn, "urgent_seen", conn.execute("SELECT COALESCE(MAX(id),0) FROM items").fetchone()[0])
    return len(hot)


def urgent(conn):
    """Раз в час между сводками: оценить свежие входящие и сообщить о срочных."""
    brain.waiting(conn, fresh=True)
    push_urgent(conn)
    # поручение попадает в список за час, а не к вечерней сводке; большой хвост (после загрузки
    # истории) разбирается крупнее — в пределах запаса вызовов, который держит сам разбор
    brain.promises(conn, max_batches=8 if logic.coverage(conn, db.now())[2] > 1500 else 2)


def remind(conn):
    """Раз в день: мои обещания со сроком сегодня и то, что мне обещали и просрочили на 1–3 дня."""
    now, today = db.now(), brain.day_bounds(conn)[0]
    floor = (date.fromisoformat(today) - timedelta(days=3)).isoformat()
    items = open_items(conn, ("mine", "theirs", "task"), now)
    mine = [p for p in items if p["kind"] in ("mine", "task") and p["due"] == today]
    late = [p for p in items if p["kind"] == "theirs" and p["due"] and floor <= p["due"] < today]
    text, rows, n = "", [], 0
    for title, part in (("Сегодня срок — моё", mine), ("Мне обещали и просрочили", late)):
        if not part:
            continue
        text += f"<b>{title}</b>\n\n"
        if len(part) > 5:
            text += f"<i>Показаны 5 из {len(part)}; остальные — в «Задачах».</i>\n\n"
        for it in part[:5]:
            n += 1
            text += item_line(conn, n, it, now) + "\n\n"
            first = (f"{n} ✍️ Напомнить", f"p:rm:{it['id']}") if it["kind"] == "theirs" else \
                (f"{n} ✅ Сделано", f"p:ok:{it['id']}")
            rows.append([first, ("📅 Срок", f"p:mv:{it['id']}"), ("✖️ Убрать", f"p:x:{it['id']}")])
    if n:
        send("⏰ " + text.rstrip(), rows)
    return n


def send_digest(conn, kind):
    """Отметка «сводка была» ставится только после того, как Telegram принял сообщение."""
    started = db.now()
    send(*digest(conn, kind))
    db.kv_put(conn, "last_digest_ts", started)
    db.kv_put(conn, "urgent_seen", conn.execute("SELECT COALESCE(MAX(id),0) FROM items").fetchone()[0])


def status(conn):
    now = db.now()
    beat = db.kv_get(conn, "collector_heartbeat")
    hb = now - int(beat or now)
    state = db.kv_get(conn, "collector_state", "need_setup")
    coll = "нужен вход (<code>make login</code>)" if state != "ok" else \
        "жду первую отметку" if not beat else \
        (f"работает, отметка {hb} с назад" if hb < 180 else f"⚠️ молчит {logic.age(hb)}")
    done, total = conn.execute("SELECT COALESCE(SUM(backfill_done>0),0), COUNT(*) FROM chats").fetchone()
    failed = conn.execute("SELECT COUNT(*) FROM chats WHERE backfill_done=2").fetchone()[0]
    n, first = conn.execute("SELECT COUNT(*), MIN(date) FROM messages").fetchone()
    limit = int(db.kv_get(conn, "limit_until", "0"))
    backup = db.kv_get(conn, "last_backup")
    ok = state == "ok" and beat and hb < 180
    found = docs.stats()
    work, behind, left = logic.coverage(conn, now)
    return "\n".join([
        f"{'🟢' if ok else '🔴'} <b>Сборщик:</b> {coll}",
        f"📚 <b>История:</b> чатов {done} из {total}" + (f" (недоступно: {failed})" if failed else "")
        + f", сообщений {n}" + (f", с {brain.local(conn, first, '%d.%m.%Y')}" if first else ""),
        f"⚡ <b>Свежесть:</b> последнее сообщение дошло за {logic.esc(db.kv_get(conn, 'live_lag', '—'))} с; "
        f"проверка «чтение не трогает непрочитанные»: {logic.esc(db.kv_get(conn, 'readonly_check', 'ещё не было'))}",
        "🗂 <b>Разбор на задачи:</b> " + (f"рабочих чатов {work}, все разобраны" if not behind else
                                           f"рабочих чатов {work}, с хвостом {behind} — в очереди сообщений: {left}"),
        f"🧠 <b>Модель:</b> вызовов сегодня {brain.calls_today(conn)} из {db.get(conn, 'llm_cap')}"
        + (f"; лимит подписки до {brain.local(conn, limit, '%H:%M')}" if limit > now else ""),
        f"✉️ <b>Отправка:</b> {'включена (только по кнопке)' if db.get(conn, 'sending') == 'on' else 'запрещена'}",
        "🛟 <b>Запасной Codex:</b> " + ("выключен" if db.get(conn, "fallback") != "on" else
                                         "включён" if brain.codex_ready() else
                                         "включён, но вход не выполнен (<code>make login</code>)"),
        f"💾 <b>Копия базы:</b> {brain.local(conn, int(backup)) if backup else 'ещё не было'}"]
        + ([f"📁 <b>Документы:</b> файлов {found[0]}, обход в {brain.local(conn, found[1], '%H:%M') if found[1] else '—'}"]
           if found else []))


SETTINGS = {  # ключ: (подпись, подсказка, проверка)
    "morning": ("Утренняя сводка", "время ЧЧ:ММ", lambda v: re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", v)),
    "midday": ("Дневные сводки", "время ЧЧ:ММ, можно несколько через запятую: 11:00,15:00",
               lambda v: re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d(,([01]\d|2[0-3]):[0-5]\d){0,3}", v)),
    "evening": ("Вечерняя сводка", "время ЧЧ:ММ", lambda v: re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", v)),
    "remind": ("Напоминание по срокам", "время ЧЧ:ММ", lambda v: re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", v)),
    "wait_hours": ("Порог «ждут ответа», ч", "число часов, например 4",
                   lambda v: re.fullmatch(r"\d{1,3}(\.\d)?", v) and float(v) > 0),
    "llm_cap": ("Потолок вызовов в день", "целое число", lambda v: re.fullmatch(r"\d{1,4}", v)),
    "tz": ("Часовой пояс", "например Europe/Madrid", lambda v: _tz_ok(v)),
    "owner_profile": ("О себе", "одна фраза: кто ты и чем занят — помогает размечать чаты",
                      lambda v: 3 <= len(v) <= 200),
    "owner_names": ("Как ко мне обращаются", "имена через запятую: Иван, Ваня — по ним видно, что в группе обещали тебе",
                    lambda v: 3 <= len(v) <= 200),
}


def _tz_ok(v):
    try:
        return bool(ZoneInfo(v))
    except Exception:
        return False


def settings_screen(conn):
    rows = [[(f"{label}: {logic.cut(db.get(conn, k), 30) or '—'}", f"s:{k}")] for k, (label, _, _) in SETTINGS.items()]
    rows.append([(f"Отправка: {'вкл' if db.get(conn, 'sending') == 'on' else 'ВЫКЛ'}", "t:sending")])
    rows.append([(f"Запасной Codex: {'вкл' if db.get(conn, 'fallback') == 'on' else 'выкл'}", "t:fallback")])
    return ("<b>Настройки</b>\nНажми, чтобы изменить. Запасной Codex подключается, когда лимит "
            "Claude исчерпан; с ним тексты переписки уходят в OpenAI."), rows


def chats_screen(conn, cat=None, page=0):
    if cat is None:
        counts = dict(conn.execute("SELECT category, COUNT(*) FROM chats GROUP BY 1").fetchall())
        rows = [[(f"{db.CAT_RU[c]}: {counts.get(c, 0)}", f"c:l:{c}:0")]
                for c in ("new",) + db.CATEGORIES]
        if counts.get("new"):
            rows.append([("🤖 Разметить новые моделью", "c:auto")])
        return ("<b>Чаты по категориям</b>\n«Личное» и «шум» хранятся, но в сводки, «ждут ответа» "
                "и обязательства не попадают."), rows
    chats = conn.execute("SELECT id, title, muted FROM chats WHERE category=? ORDER BY last_date DESC "
                         "LIMIT 8 OFFSET ?", (cat, page * 8)).fetchall()
    rows = [[(("🔇 " if c["muted"] else "") + logic.cut(c["title"] or str(c["id"]), 40), f"c:o:{c['id']}")]
            for c in chats]
    nav = [("‹", f"c:l:{cat}:{page - 1}")] if page else []
    nav += [("⬆️ Категории", "c:top")]
    nav += [("›", f"c:l:{cat}:{page + 1}")] if len(chats) == 8 else []
    return f"<b>{db.CAT_RU[cat].capitalize()}</b>, стр. {page + 1}", rows + [nav]


def chat_card(conn, chat_id):
    c = conn.execute("SELECT * FROM chats WHERE id=?", (chat_id,)).fetchone()
    n = conn.execute("SELECT COUNT(*) FROM messages WHERE chat_id=?", (chat_id,)).fetchone()[0]
    text = (f"<b>{logic.esc(c['title'] or str(chat_id))}</b>\nТип: {c['kind']}, сообщений: {n}\n"
            f"Категория: <b>{db.CAT_RU[c['category']]}</b>" + ("\n🔇 заглушён" if c["muted"] else ""))
    cats = [(db.CAT_RU[k], f"c:s:{chat_id}:{k}") for k in db.CATEGORIES]
    rows = [cats[:3], cats[3:], [("🔔 Включить" if c["muted"] else "🔇 Заглушить", f"c:m:{chat_id}")]]
    if c["kind"] == "channel" and not c["full_history"]:
        rows.append([("📥 Загрузить всю историю", f"c:h:{chat_id}")])
    return text, rows + [[("⬆️ Категории", "c:top")]]


def draft_card(conn, did, confirm=False):
    d = conn.execute("SELECT * FROM drafts WHERE id=?", (did,)).fetchone()
    head, when, quote = logic.ref(conn, d["chat_id"], d["reply_to"], db.now())
    flags = ", ".join(FLAG_RU[f] for f in d["flags"].split(",") if f)
    about = f"В ответ на ({when}): <i>«{quote}»</i>\n\n" if d["reply_to"] else "\n"
    used = "".join(f"\n📁 <code>{logic.esc(p)}</code>" for p in d["docs"].split("\n") if p)
    text = (f"✍️ <b>Черновик №{did}</b> → {head}\n{about}"
            f"{logic.esc(d['text'])}" + (f"\n\n⚠️ Проверь: {flags}" if flags else "")
            + (f"\n\nОпирался на документы:{used}" if used else ""))
    if d["status"] != "draft":
        ru = {"approved": "⏳ отправляю…", "sending": "⏳ отправляю…", "sent": "✅ отправлено",
              "cancelled": "отменён", "failed": "❌ не отправлен"}
        return text + f"\n\n<b>{ru[d['status']]}</b>", []
    if confirm:
        return (text + "\n\n<b>Отправить ровно этот текст от твоего имени?</b>",
                [[("✅ Да, отправить", f"d:yes:{did}:{d['sha'][:8]}"), ("Назад", f"d:back:{did}")]])
    return text, [[("Отправить", f"d:send:{did}"), ("Изменить", f"d:edit:{did}"), ("Отмена", f"d:no:{did}")]]


def memory_screen(conn):
    props = conn.execute("SELECT * FROM memory_proposals WHERE status='new' ORDER BY id LIMIT 5").fetchall()
    if not props:
        return "Новых предложений для памяти нет.", []
    text = "<b>Предлагаю запомнить</b>\n\n" + "\n\n".join(
        f"<b>{i + 1}.</b> <code>{logic.esc(p['file'])}</code>\n{logic.esc(p['text'])}"
        + (f"\n<i>{logic.esc(p['reason'])}</i>" if p["reason"] else "") for i, p in enumerate(props))
    return text, [[(f"{i + 1} ✅ Запомнить", f"m:ok:{p['id']}"), ("✖️ Нет", f"m:x:{p['id']}")]
                  for i, p in enumerate(props)]


def sources_text(conn, refs):
    now, out = db.now(), []
    for chat_id, msg_id in refs:
        head, when, quote = logic.ref(conn, chat_id, msg_id, now)
        d = conn.execute("SELECT date FROM messages WHERE chat_id=? AND id=?", (chat_id, msg_id)).fetchone()
        date = brain.local(conn, d["date"], "%d.%m.%Y %H:%M") if d else when
        out.append(f"• {head}, {date}\n<blockquote>{quote}</blockquote>")
    return "\n".join(out)


# ---------- действия ----------

def where(e):
    """Где упало — файл и строка, без текста исключения: в нём может оказаться кусок переписки."""
    tb = e.__traceback__
    while tb and tb.tb_next:
        tb = tb.tb_next
    return f"{type(e).__name__} at {os.path.basename(tb.tb_frame.f_code.co_filename)}:{tb.tb_lineno}" if tb \
        else type(e).__name__


def background(fn, *args):
    """Долгие вызовы модели не должны останавливать приём команд."""
    def run():
        conn = db.connect()
        try:
            try:
                fn(conn, *args)
            except brain.Limit as e:
                send(f"Модель сейчас недоступна: {logic.esc(str(e))}. /find ищет без модели.")
            except (brain.ModelError, logic.BadReply) as e:
                log.warning("job failed: %s", type(e).__name__)
                send("Модель вернула негодный ответ, я его отбросил. Попробуй ещё раз.")
            except Exception as e:
                log.warning("background: %s", where(e))
                send(f"Сбой: {type(e).__name__}. Подробности в журнале сервиса.")
        except Exception as e:      # не удалось даже сообщить: наружу исключение не выпускаем
            log.warning("background notify: %s", type(e).__name__)
    threading.Thread(target=run, daemon=True).start()


_asking = threading.Lock()      # вопросы — по одному: следующий должен видеть ответ на предыдущий


def do_ask(conn, question):
    with _asking:      # и ответ уходит под замком: порядок ответов = порядок реплик
        answer, refs, notes = brain.ask(conn, question)
        if answer is None:
            return send("В переписке не нашёл ответа. Попробуй другими словами или /find слова.")
        files = "\n".join(f"• <code>{logic.esc(n['path'])}</code>" + (f" — {logic.esc(n['heading'])}" if n["heading"] else "")
                          for n in notes)
        send(logic.esc(answer) + ("\n\n💬 <b>Источники</b>\n" + sources_text(conn, refs) if refs else "")
             + ("\n\n📁 <b>Документы</b>\n" + files if files else ""))


def do_find(conn, query):
    hits = logic.search(conn, query, limit=8)[:8]
    found = docs.search(query, limit=5, loose=True)
    text = ("<b>Найдено в переписке</b>\n" + sources_text(conn, [(h["chat_id"], h["msg_id"]) for h in hits])
            if hits else "") + ("\n\n" if hits and found else "") + (
        "📁 <b>Найдено в документах</b>\n" + "\n".join(
            f"• <code>{logic.esc(n['path'])}</code>" + (f" — {logic.esc(n['heading'])}" if n["heading"] else "")
            for n in found) if found else "")
    send(text or "Ничего не нашёл.")


def do_draft(conn, chat_id, msg_id, wish="", upto=None):
    send(*draft_card(conn, brain.draft(conn, chat_id, msg_id, wish, upto)))


def do_refresh(conn):
    brain.waiting(conn)
    send(*waiting_screen(conn))


def do_classify(conn):
    n = brain.classify_chats(conn)
    send(f"Разметил чатов: {n}. Проверь и поправь в /chats.")


def on_text(conn, text):
    waiting_for = db.kv_get(conn, "awaiting", "")
    db.kv_put(conn, "awaiting", "")
    cmd = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
    arg = text[len(text.split()[0]):].strip() if cmd else ""
    if waiting_for and not cmd and text not in sum(MENU, []):
        return on_input(conn, waiting_for, text.strip())
    if cmd in ("/start", "/help"):
        send(HELP, reply_markup={"keyboard": [[{"text": t} for t in r] for r in MENU],
                                 "resize_keyboard": True})
    elif cmd == "/waiting" or text == "Ждут ответа":
        send(*waiting_screen(conn))
    elif cmd == "/promises" or text == "Обязательства":
        send(*promises_screen(conn))
    elif cmd == "/digest" or text == "Сводка":
        background(send_digest, "morning")
    elif cmd == "/status" or text == "Статус":
        send(status(conn))
    elif cmd == "/chats":
        send(*chats_screen(conn))
    elif cmd == "/settings":
        send(*settings_screen(conn))
    elif cmd == "/memory":
        send(*memory_screen(conn))
    elif cmd == "/panic":
        flying = logic.panic(conn)
        send("🛑 Отправка запрещена, все черновики отменены. Вернуть: /settings → Отправка."
             + (f"\n⚠️ Уже ушло в сеть до команды: {flying} — остановить нельзя, проверь чат." if flying else ""))
    elif cmd == "/testsend":      # проверка отправки на «Избранном»: тот же путь, что у настоящих ответов
        me = db.kv_get(conn, "me_id")
        if not me:
            return send("Сборщик ещё не вошёл в аккаунт.")
        send(*draft_card(conn, logic.new_draft(
            conn, int(me), None, "Проверка: это сообщение отправил ассистент после твоего «Да».", [], db.now())))
    elif cmd == "/find":
        do_find(conn, arg) if arg else send("Напиши: /find слова")
    elif cmd:
        send("Не знаю такой команды. /help")
    else:
        send("💭 Думаю…")
        background(do_ask, text)


def on_input(conn, waiting_for, value):
    kind, _, rest = waiting_for.partition(":")
    if kind == "set":
        label, hint, ok = SETTINGS[rest]
        if not ok(value):
            return send(f"Не подходит. Нужно: {hint}. Настройка не изменена.")
        db.put(conn, rest, value)
        send(f"{label}: {logic.esc(value)}")
    elif kind == "due":
        try:
            due = datetime.strptime(value, "%d.%m.%Y").date().isoformat()
        except ValueError:
            return send("Нужна дата в виде 05.12.2026. Срок не изменён.")
        logic.act(conn, int(rest), "due", db.now(), due)
        send(f"Срок: {value}")
    elif kind == "edit":   # правка владельца = новый черновик и новое подтверждение
        d = conn.execute("SELECT * FROM drafts WHERE id=?", (int(rest),)).fetchone()
        conn.execute("UPDATE drafts SET status='cancelled' WHERE id=? AND status='draft'", (d["id"],))
        send(*draft_card(conn, logic.new_draft(conn, d["chat_id"], d["reply_to"], logic.fit(value), [], db.now())))


def on_callback(conn, cq):
    a = cq["data"].split(":")
    mid = cq["message"]["message_id"]
    note = ""
    if a[0] == "w":
        if a[1] == "d":
            it = conn.execute("SELECT * FROM items WHERE id=?", (int(a[2]),)).fetchone()
            note = "Пишу черновик…"
            background(do_draft, it["chat_id"], it["msg_id"])
        elif a[1] == "r":
            note = "Обновляю…"
            background(do_refresh)
        else:
            if a[1] in ("s", "x"):
                logic.act(conn, int(a[2]), "snooze" if a[1] == "s" else "drop", db.now())
            edit(mid, *waiting_screen(conn, int(a[2]) if a[1] == "p" else 0))
    elif a[0] == "p":
        if a[1] == "mv":
            db.kv_put(conn, "awaiting", f"due:{a[2]}")
            note = "Пришли новую дату: ДД.ММ.ГГГГ"
            send(note)
        elif a[1] == "rm":      # черновик-напоминание должнику; уйдёт только после двух кнопок
            it = conn.execute("SELECT * FROM items WHERE id=?", (int(a[2]),)).fetchone()
            if it:
                note = "Пишу напоминание…"
                last = conn.execute("SELECT MAX(id) FROM messages WHERE chat_id=?", (it["chat_id"],)).fetchone()[0]
                background(do_draft, it["chat_id"], it["msg_id"],
                           f"Это вежливое короткое напоминание: собеседник обещал «{it['summary']}» "
                           f"к {it['due']} и пока не сделал. Не дави и не выдумывай последствий.", last)
        else:
            logic.act(conn, int(a[2]), "done" if a[1] == "ok" else "drop", db.now())
            edit(mid, *promises_screen(conn))
    elif a[0] == "d":
        did = int(a[2])
        if a[1] == "send":      # первый шаг запоминаем: «да» без показанного вопроса не сработает
            d = conn.execute("SELECT sha FROM drafts WHERE id=?", (did,)).fetchone()
            if d:
                db.kv_put(conn, f"confirm:{did}", f"{d['sha']}:{db.now()}")
            edit(mid, *draft_card(conn, did, confirm=True))
        elif a[1] == "yes":
            d = conn.execute("SELECT sha FROM drafts WHERE id=?", (did,)).fetchone()
            asked_sha, _, asked_at = db.kv_get(conn, f"confirm:{did}", ":0").partition(":")
            db.kv_put(conn, f"confirm:{did}", ":0")
            ok = d and len(a) > 3 and a[3] == d["sha"][:8] and asked_sha == d["sha"] \
                and db.now() - int(asked_at) <= logic.APPROVAL_TTL \
                and logic.approve_draft(conn, did, d["sha"], db.now())
            note = "Отправляю" if ok else "Этот черновик уже нельзя отправить"
            edit(mid, *draft_card(conn, did))
        elif a[1] == "edit":
            db.kv_put(conn, f"confirm:{did}", ":0")
            db.kv_put(conn, "awaiting", f"edit:{did}")
            note = "Пришли свой текст — покажу новую карточку."
            send(note)
        elif a[1] == "no":
            db.kv_put(conn, f"confirm:{did}", ":0")
            conn.execute("UPDATE drafts SET status='cancelled' WHERE id=? AND status='draft'", (did,))
            edit(mid, *draft_card(conn, did))
        else:      # «Назад»: вопрос снят — старое «да» больше не годится
            db.kv_put(conn, f"confirm:{did}", ":0")
            edit(mid, *draft_card(conn, did))
    elif a[0] == "c":
        if a[1] == "top":
            edit(mid, *chats_screen(conn))
        elif a[1] == "l":
            edit(mid, *chats_screen(conn, a[2], int(a[3])))
        elif a[1] == "auto":
            note = "Размечаю…"
            background(do_classify)
        else:
            cid = int(a[2])
            if a[1] == "s" and a[3] in db.CATEGORIES:
                conn.execute("UPDATE chats SET category=? WHERE id=?", (a[3], cid))
            elif a[1] == "m":
                conn.execute("UPDATE chats SET muted=1-muted WHERE id=?", (cid,))
            elif a[1] == "h":
                conn.execute("UPDATE chats SET full_history=1, backfill_done=0 WHERE id=?", (cid,))
                note = "Догружу всю историю"
            edit(mid, *chat_card(conn, cid))
    elif a[0] == "s" and a[1] in SETTINGS:
        db.kv_put(conn, "awaiting", f"set:{a[1]}")
        send(f"{SETTINGS[a[1]][0]}: пришли новое значение ({SETTINGS[a[1]][1]}).")
    elif a[0] == "t" and a[1] in ("sending", "fallback"):
        db.put(conn, a[1], "off" if db.get(conn, a[1]) == "on" else "on")
        edit(mid, *settings_screen(conn))
    elif a[0] == "m":
        if a[1] == "ok":
            brain.apply_memory(conn, int(a[2]))
        else:
            conn.execute("UPDATE memory_proposals SET status='rejected' WHERE id=?", (int(a[2]),))
        edit(mid, *memory_screen(conn))
    api("answerCallbackQuery", callback_query_id=cq["id"], text=note[:190])


# ---------- расписание ----------

def due_jobs(conn, now_local):
    """Какие плановые задания пора запускать: [(имя, функция)]."""
    def at(hhmm, shift=0):
        h, m = map(int, hhmm.split(":"))
        return now_local.replace(hour=h, minute=m, second=0, microsecond=0) + timedelta(minutes=shift)
    m, e = db.get(conn, "morning"), db.get(conn, "evening")
    plan = [("chats", at(m, -40), brain.classify_chats),
            ("promises_am", at(m, -25), brain.promises), ("waiting_am", at(m, -10), brain.waiting),
            ("morning", at(m), lambda c: send_digest(c, "morning")),
            *((f"midday_{t.replace(':', '')}", at(t), lambda c: send_digest(c, "midday"))
              for t in db.get(conn, "midday").split(",") if t),
            ("remind", at(db.get(conn, "remind")), remind),
            ("promises_pm", at(e, -25), brain.promises), ("waiting_pm", at(e, -10), brain.waiting),
            ("evening", at(e), lambda c: send_digest(c, "evening")),
            ("memory", at("21:30"), brain.memory_proposals)]
    t = at(m, 60)                       # между сводками — ежечасный поиск срочного
    while t <= at(e, -90):              # последний час перед вечерней сводкой закрывает её пересчёт
        plan.append((f"urgent_{t:%H}", t, urgent))
        t += timedelta(hours=1)
    today = now_local.date().isoformat()
    return [(name, fn) for name, t, fn in plan
            # окно догона: 2 часа; у ежечасного — час, чтобы после простоя не гонять его дважды
            if t <= now_local < t + timedelta(hours=1 if name.startswith("urgent") else 2)
            and db.kv_get(conn, f"ran:{name}") != today]


def first_run(conn):
    try:
        n = brain.classify_chats(conn)
        brain.promises(conn)
        brain.waiting(conn)
        send(f"Первый разбор готов: размечено чатов — {n}. Проверь категории в /chats, "
             "затем жми «Ждут ответа» и «Обязательства».")
    except Exception as e:
        log.warning("first run: %s", type(e).__name__)
        send("Первый разбор не удался (модель недоступна). Повторю по расписанию; "
             "вручную — /chats → «Разметить новые».")


def scheduler():
    conn = db.connect()
    while True:
        try:
            db.kv_put(conn, "bot_heartbeat", db.now())
            for n in conn.execute("SELECT id, text FROM notes WHERE sent=0 ORDER BY id LIMIT 10").fetchall():
                send(logic.esc(n["text"]))
                conn.execute("UPDATE notes SET sent=1 WHERE id=?", (n["id"],))
            if db.kv_get(conn, "collector_state") == "ok":
                now_local = datetime.now(brain.tz(conn))
                if db.kv_get(conn, "backfill_announced") == "1" and not db.kv_get(conn, "ran:first"):
                    db.kv_put(conn, "ran:first", "1")      # история загружена — первый разбор сразу
                    first_run(conn)
                today = now_local.date().isoformat()
                for name, fn in due_jobs(conn, now_local):
                    # сводка считается выполненной после доставки (до трёх попыток);
                    # задания модели — сразу, чтобы сбой не жёг лимит повторами
                    tries = db.kv_get(conn, f"try:{name}", "")
                    tries = int(tries.split("#")[1]) if tries.startswith(today) else 0
                    db.kv_put(conn, f"try:{name}", f"{today}#{tries + 1}")
                    if not name.startswith(("morning", "midday", "evening")) or tries >= 2:
                        db.kv_put(conn, f"ran:{name}", today)
                    try:
                        fn(conn)
                        db.kv_put(conn, f"ran:{name}", today)
                    except brain.Limit:
                        log.info("job %s skipped: limit", name)
                    except Exception as e:
                        log.warning("job %s failed: %s", name, type(e).__name__)
                if conn.execute("SELECT 1 FROM memory_proposals WHERE status='new'").fetchone() \
                        and db.kv_get(conn, "ran:memory_ping") != now_local.date().isoformat() \
                        and now_local.hour >= 21:
                    db.kv_put(conn, "ran:memory_ping", now_local.date().isoformat())
                    send(*memory_screen(conn))
        except Exception as e:
            log.warning("scheduler: %s", type(e).__name__)
        time.sleep(15)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    if not TOKEN or not OWNER:
        raise SystemExit("нет BOT_TOKEN/OWNER_ID")
    conn = db.connect()
    threading.Thread(target=scheduler, daemon=True).start()
    try:      # приложение — удобство: его сбой не должен мешать боту работать
        if webapp.PORT:
            webapp.serve(TOKEN, OWNER, lambda chat_id, msg_id: background(do_draft, chat_id, msg_id))
    except Exception as e:
        log.warning("webapp not started: %s", type(e).__name__)

    if docs.DIR:      # папка с рабочими документами: обход раз в десять минут
        threading.Thread(target=docs.watch, daemon=True).start()

    def menu(conn):      # список команд и кнопка слева от поля ввода; в фоне, чтобы приём команд их не ждал
        api("setMyCommands", commands=[
            {"command": c, "description": d} for c, d in (
                ("waiting", "Ждут ответа"), ("promises", "Обязательства"), ("digest", "Сводка сейчас"),
                ("find", "Поиск без модели"), ("chats", "Категории чатов"), ("settings", "Настройки"),
                ("memory", "Память"), ("status", "Статус"), ("panic", "Запретить отправку"))])
        button = {"type": "web_app", "text": "Задачи", "web_app": {"url": WEBAPP_URL}} if WEBAPP_URL else \
            {"type": "default"}
        if WEBAPP_URL or db.kv_get(conn, "menu_button") == "app":      # выключили — вернуть обычное меню
            api("setChatMenuButton", chat_id=OWNER, menu_button=button)
            db.kv_put(conn, "menu_button", "app" if WEBAPP_URL else "")
    background(menu)
    log.info("bot started")
    while True:
        try:
            updates = api("getUpdates", offset=int(db.kv_get(conn, "bot_offset", "0")), timeout=25,
                          allowed_updates=["message", "callback_query"])
        except Exception as e:
            log.warning("poll: %s", type(e).__name__)
            time.sleep(5)
            continue
        for u in updates:
            db.kv_put(conn, "bot_offset", u["update_id"] + 1)
            try:
                msg, cq = u.get("message"), u.get("callback_query")
                who = (msg or cq or {}).get("from", {}).get("id")
                chat = (msg or (cq or {}).get("message") or {}).get("chat", {})
                if who != OWNER or chat.get("type") != "private":   # чужих не слушаем и не отвечаем
                    db.kv_put(conn, "denied", int(db.kv_get(conn, "denied", "0")) + 1)
                    continue
                if cq:
                    try:
                        on_callback(conn, cq)
                    except Exception:
                        api("answerCallbackQuery", callback_query_id=cq["id"], text="Не получилось")
                        raise
                elif msg.get("text"):
                    on_text(conn, msg["text"])
            except Exception as e:
                log.warning("update failed: %s", where(e))
