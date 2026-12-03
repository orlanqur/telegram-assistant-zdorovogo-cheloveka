"""Детерминированная логика: кандидаты «ждут ответа», поиск, проверка JSON от модели.

Модель никогда не решает, какие id существуют: всё, что она вернула, сверяется со входом.
"""
import hashlib
import html
import json
import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from . import db

ACTIVE_CATS = db.WORK + ("new",)   # 'new' участвует, пока чат не размечен
APPROVAL_TTL = 900
FRESH = 600          # «свежий» проход: входящее без ответа дольше 10 минут
STOP = set("""и в во не что он на я с со как а то все она так его но да ты к у же вы за бы по
только ее мне было вот от меня еще нет о из ему теперь когда даже ну вдруг ли если уже или ни
быть был него до вас нибудь опять уж вам ведь там потом себя ничего ей может они тут где есть
надо ней для мы тебя их чем была сам чтоб без будто чего раз тоже себе под будет ж тогда кто
этот того потому этого какой совсем ним здесь этом один почти мой тем чтобы нее были куда
зачем всех никогда можно при наконец два об другой хоть после над больше тот через эти нас
про всего них какая много разве три эту моя впрочем хорошо свою этой перед иногда лучше чуть
том нельзя такой им более всегда конечно всю между найди найти покажи скажи расскажи напомни
обсуждали обсуждение говорили писал писали написал""".split())


class BadReply(ValueError):
    """Ответ модели не прошёл проверку — отбрасывается целиком."""


# ---------- ссылки и формат ----------

def msg_link(chat_id, msg_id, kind, username=None):
    """Ссылка на сообщение. У личных чатов и обычных групп её не существует."""
    if kind in ("supergroup", "channel"):
        if username:
            return f"https://t.me/{username}/{msg_id}"
        return f"https://t.me/c/{-chat_id - 10**12}/{msg_id}"
    return None


def age(seconds):
    if seconds < 3600:
        return f"{max(1, seconds // 60)} мин"
    if seconds < 86400:
        return f"{seconds // 3600} ч"
    return f"{seconds // 86400} дн"


def esc(s):
    return html.escape(s or "", quote=False)


def cut(s, n):
    s = " ".join((s or "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


def fit(text, limit=3000):
    """Текст черновика, который целиком помещается в одну карточку бота после экранирования.

    Кнопка «Да, отправить» подтверждает хеш всего текста — значит, весь он должен быть виден.
    """
    while len(esc(text)) > limit:
        text = text[: len(text) - max(1, (len(esc(text)) - limit))]
    return text


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def links(text, n=3):
    """Внешние ссылки из текста сообщения (карточка в трекере, документ) — показать рядом с пунктом.

    ponytail: только ссылки, написанные текстом; спрятанные под словом Telegram хранит отдельно,
    сборщик их не сохраняет — добавить, если такие встретятся.
    """
    out = []
    for u in re.findall(r"https?://[^\s<>\"'`]+", text or ""):
        u = u.rstrip(".,;:!?")
        for a, b in ("()", "[]"):      # скобка — часть адреса, только если у неё есть пара
            while u.endswith(b) and u.count(b) > u.count(a):
                u = u[:-1].rstrip(".,;:!?")
        out.append(u)
    return list(dict.fromkeys(out))[:n]


def ref(conn, chat_id, msg_id, now):
    """Привязка к сообщению для показа владельцу: (заголовок-ссылка, давность, цитата)."""
    r = conn.execute(
        "SELECT c.kind, c.title, c.username, m.date, m.text, m.media FROM chats c "
        "LEFT JOIN messages m ON m.chat_id=c.id AND m.id=? WHERE c.id=?", (msg_id, chat_id)).fetchone()
    if r is None:
        return f"чат {chat_id}", "", ""
    title = esc(cut(r["title"] or str(chat_id), 80))      # без переносов строк: они рвут разметку при нарезке
    link = msg_link(chat_id, msg_id, r["kind"], r["username"])
    if link:
        head = f'<a href="{link}">{title}</a>'
    elif r["kind"] == "user":
        head = f'<a href="tg://user?id={chat_id}">{title}</a>'
    else:
        head = f"<b>{title}</b>"
    when = f"{age(now - r['date'])} назад" if r["date"] else ""
    return head, when, esc(cut(r["text"] or (f"[{r['media']}]" if r["media"] else ""), 140))


# ---------- ждут ответа ----------

def _ctx(conn, chat_id, upto_id, n):
    rows = conn.execute(
        "SELECT m.id, m.date, m.out, m.text, m.media, u.name FROM messages m "
        "LEFT JOIN users u ON u.id=m.sender_id "
        "WHERE m.chat_id=? AND m.id<=? AND m.deleted_at IS NULL ORDER BY m.id DESC LIMIT ?",
        (chat_id, upto_id, n)).fetchall()
    return [{"id": r["id"], "from": "я" if r["out"] else (r["name"] or "собеседник"),
             "text": cut(r["text"] or f"[{r['media'] or 'вложение'}]", 400)} for r in reversed(rows)]


def waiting_candidates(conn, now, only_new=True, fresh=False):
    """Сообщения, на которые владелец, возможно, должен ответить.

    Личный чат: после моего последнего сообщения есть входящие, и самое раннее из
    «свежих» (после последнего разобранного) старше порога. Якорь — последнее входящее.
    Группа: входящее с упоминанием меня или ответом на моё сообщение, после которого
    я в чате не писал. fresh — не ждать порога wait_hours (ежечасный поиск срочного).
    """
    threshold = now - (FRESH if fresh else int(float(db.get(conn, "wait_hours")) * 3600))
    horizon = now - int(db.get(conn, "wait_days")) * 86400
    marks = ",".join("?" * len(ACTIVE_CATS))
    chats = conn.execute(
        f"SELECT id, kind, title, username FROM chats WHERE muted=0 AND category IN ({marks}) "
        "AND kind IN ('user','group','supergroup') AND last_date>=?", (*ACTIVE_CATS, horizon)).fetchall()
    out = []
    for c in chats:
        last_out = conn.execute(
            "SELECT COALESCE(MAX(id),0) FROM messages WHERE chat_id=? AND out=1", (c["id"],)).fetchone()[0]
        if c["kind"] == "user":
            handled = conn.execute(
                "SELECT COALESCE(MAX(msg_id),0) FROM items WHERE kind='waiting' AND chat_id=? "
                "AND status!='open'", (c["id"],)).fetchone()[0]
            block = conn.execute(
                "SELECT id, date FROM messages WHERE chat_id=? AND out=0 AND deleted_at IS NULL "
                "AND id>? AND date>=? ORDER BY id", (c["id"], max(last_out, handled), horizon)).fetchall()
            if not block or block[0]["date"] > threshold:
                continue
            anchors = [block[-1]]
        else:
            anchors = conn.execute(
                "SELECT m.id, m.date FROM messages m WHERE m.chat_id=? AND m.out=0 "
                "AND m.deleted_at IS NULL AND m.id>? AND m.date BETWEEN ? AND ? AND (m.mentioned=1 OR "
                "EXISTS(SELECT 1 FROM messages r WHERE r.chat_id=m.chat_id AND r.id=m.reply_to AND r.out=1))",
                (c["id"], last_out, horizon, threshold)).fetchall()
        for a in anchors:
            if only_new and conn.execute(
                    "SELECT 1 FROM items WHERE kind='waiting' AND chat_id=? AND msg_id=?",
                    (c["id"], a["id"])).fetchone():
                continue
            out.append({"chat_id": c["id"], "msg_id": a["id"], "chat": c["title"] or "",
                        "kind": c["kind"], "date": a["date"],
                        "context": _ctx(conn, c["id"], a["id"], 8)})
    return out


def saved_plan(conn, today):
    """Утренний план на сегодня: [(item_id, почему)]. Битая или вчерашняя запись — пустой план."""
    try:
        saved = json.loads(db.kv_get(conn, "plan_day", "{}"))
        if saved.get("day") != today:
            return []
        return [(i, str(why)) for i, why in saved["items"] if type(i) is int]
    except (ValueError, TypeError, KeyError, AttributeError):
        return []


def close_answered(conn):
    """Закрыть «ждут ответа», если после сообщения я уже написал в чат."""
    return conn.execute(
        "UPDATE items SET status='done' WHERE kind='waiting' AND status='open' AND EXISTS("
        "SELECT 1 FROM messages m WHERE m.chat_id=items.chat_id AND m.out=1 AND m.id>items.msg_id)"
    ).rowcount


def save_waiting(conn, verdicts, candidates, now):
    kinds = {(c["chat_id"], c["msg_id"]): c["kind"] for c in candidates}
    for v in verdicts:
        key = (v["chat_id"], v["msg_id"])
        if kinds[key] == "user":   # новый якорь в личном чате заменяет прежние
            conn.execute("UPDATE items SET status='done' WHERE kind='waiting' AND status='open' "
                         "AND chat_id=? AND msg_id<?", key)
        conn.execute(
            "INSERT OR IGNORE INTO items(kind,chat_id,msg_id,summary,urgency,status,created_at) "
            "VALUES('waiting',?,?,?,?,?,?)",
            (*key, v["summary"], v["urgency"], "open" if v["needs_reply"] else "dismissed", now))


# ---------- решения владельца по пунктам ----------

def iso_date(value):
    """Дата в каноническом виде YYYY-MM-DD; None, если это не дата. Сроки сравниваются как строки."""
    try:
        return date.fromisoformat(value).isoformat()
    except (TypeError, ValueError):
        return None


def act(conn, item_id, action, now, value=None):
    """Решение владельца по пункту — из кнопки в чате или из приложения. True — применено.

    done — сделано; drop — не нужно; later — в долгий ящик; open — вернуть в работу;
    snooze — отложить на value дней (до начала того дня по часам владельца); pin/unpin — приоритет;
    due — срок (дата или пусто); edit — суть, срок и заметка (только изменённые поля) одним действием. Каждое решение
    ставит touched_at: по ним ассистент потом учится, что владельцу важно.
    """
    sets = {"done": ("status='done'", ()), "drop": ("status='dismissed'", ()),
            "later": ("status='later', snooze_until=0", ()), "open": ("status='open', snooze_until=0", ()),
            "pin": ("pinned=1", ()), "unpin": ("pinned=0", ())}
    if action == "snooze":
        days = value if type(value) is int and 1 <= value <= 90 else 1
        tz = ZoneInfo(db.get(conn, "tz"))
        day = datetime.fromtimestamp(now, tz).date() + timedelta(days=days)
        until = int(datetime(day.year, day.month, day.day, tzinfo=tz).timestamp())
        sets[action] = ("status='open', snooze_until=?", (until,))
    elif action == "due":
        if value and not iso_date(value):
            return False
        sets[action] = ("due=?", (iso_date(value) if value else None,))
    elif action == "edit":      # приходят только изменённые поля: свежая правка остальных не затирается
        if not isinstance(value, dict) or not value or not set(value) <= {"text", "due", "note"}:
            return False
        cols, args = [], []
        if "text" in value:
            cols.append("summary=?")
            args.append(cut(str(value["text"] or ""), 300))
            if not args[-1]:
                return False
        if "due" in value:
            if value["due"] and not iso_date(value["due"]):
                return False
            cols.append("due=?")
            args.append(iso_date(value["due"]) if value["due"] else None)
        if "note" in value:
            cols.append("note=?")
            args.append(cut(str(value["note"] or ""), 300))
        sets[action] = (", ".join(cols), tuple(args))
    if action not in sets:
        return False
    sql, args = sets[action]
    return conn.execute(f"UPDATE items SET {sql}, touched_at=? WHERE id=?", (*args, now, item_id)).rowcount == 1


def add_task(conn, text, due, now):
    """Задача, которую владелец завёл сам. Возвращает id или None."""
    text = cut(text if isinstance(text, str) else "", 300)
    if not text or (due and not iso_date(due)):
        return None
    dup = conn.execute("SELECT id FROM items WHERE kind='task' AND summary=? AND due IS ? AND created_at>?",
                       (text, iso_date(due) if due else None, now - 60)).fetchone()
    if dup:      # повтор запроса после потерянного ответа — та же задача, а не вторая
        return dup[0]
    # номер и вставка — одним оператором: два одновременных добавления не получат один номер
    return conn.execute("INSERT INTO items(kind,chat_id,msg_id,summary,due,created_at,touched_at) "
                        "SELECT 'task',0,COALESCE(MAX(msg_id),0)+1,?,?,?,? FROM items WHERE kind='task'",
                        (text, iso_date(due) if due else None, now, now)).lastrowid


# ---------- проверка ответов модели ----------

def _need(cond, why):
    if not cond:
        raise BadReply(why)


def _items(resp, key="items"):
    _need(isinstance(resp, dict) and isinstance(resp.get(key), list), f"нет списка {key}")
    return resp[key]


def _ref(it, allowed):
    _need(isinstance(it, dict), "элемент не объект")
    ref = (it.get("chat_id"), it.get("msg_id"))
    _need(all(type(x) is int for x in ref), "id не числа")
    _need(ref in allowed, f"неизвестное сообщение {ref}")
    return ref


def check_waiting(resp, candidates):
    allowed = {(c["chat_id"], c["msg_id"]) for c in candidates}
    out, seen = [], set()
    for it in _items(resp):
        ref = _ref(it, allowed)
        _need(ref not in seen, "повтор")
        seen.add(ref)
        _need(type(it.get("needs_reply")) is bool, "needs_reply не bool")
        _need(it.get("urgency") in (1, 2, 3), "urgency вне 1..3")
        _need(isinstance(it.get("summary"), str), "summary не строка")
        out.append({"chat_id": ref[0], "msg_id": ref[1], "needs_reply": it["needs_reply"],
                    "urgency": it["urgency"], "summary": cut(it["summary"], 300)})
    return out


def owner_names(conn):
    """Как к владельцу обращаются: настройка owner_names, иначе имя из его профиля Telegram."""
    names = db.get(conn, "owner_names")
    if not names.strip():
        me = conn.execute("SELECT name FROM users WHERE id=?", (int(db.kv_get(conn, "me_id", "0")),)).fetchone()
        names = " ".join((me["name"] if me and me["name"] else "").split()[:1])
    return [n.strip() for n in names.split(",") if len(n.strip()) >= 3]


def called_by_name(conn, text):
    """Обращаются ли в тексте к владельцу по имени (в любом падеже — сравнение по основе)."""
    stems = [re.escape(n.lower()[:max(4, len(n) - 2)]) for n in owner_names(conn)]
    return bool(stems and re.search(r"(?<!\w)(?:" + "|".join(stems) + ")", (text or "").lower()))


def takes_part(conn, chat_id, now, days=90):
    """Участвует ли владелец в чате: писал сам или к нему обращались (ответ, упоминание) за days дней.

    Личный чат — всегда да. Группа, где он только читает, — «наблюдатель»: задачи там чужие.
    """
    if conn.execute("SELECT 1 FROM chats WHERE id=? AND kind='user'", (chat_id,)).fetchone():
        return True
    return conn.execute(
        "SELECT 1 FROM messages m WHERE m.chat_id=? AND m.date>=? AND m.deleted_at IS NULL AND (m.out=1 OR "
        "m.mentioned=1 OR EXISTS(SELECT 1 FROM messages r WHERE r.chat_id=m.chat_id AND r.id=m.reply_to "
        "AND r.out=1)) LIMIT 1", (chat_id, now - days * 86400)).fetchone() is not None


def promise_to_owner(conn, chat_id, msg_id, strict=False):
    """Есть ли у чужого обещания в группе признак, что оно дано владельцу. Модель одна этого не решает.

    strict — для поручений: участия в разговоре мало, нужен адрес (ответ мне, упоминание, имя).

    Признаки, привязанные к самому обещанию: это ответ на сообщение владельца; его упомянули;
    к нему обратились по имени (в любом падеже — сравнение по основе); либо он участвует в этом
    разговоре — писал среди двенадцати предыдущих сообщений чата не раньше чем за сутки.
    ponytail: «участвует в разговоре» — приближение; мешает — сузить окно или убрать этот признак.
    """
    m = conn.execute("SELECT date, mentioned, reply_to, text FROM messages WHERE chat_id=? AND id=?",
                     (chat_id, msg_id)).fetchone()
    if m is None:
        return False
    if m["mentioned"] or conn.execute("SELECT 1 FROM messages WHERE chat_id=? AND id=? AND out=1",
                                      (chat_id, m["reply_to"])).fetchone():
        return True
    if called_by_name(conn, m["text"]):
        return True
    if strict:
        return False
    before = conn.execute("SELECT out, date FROM messages WHERE chat_id=? AND id<? AND deleted_at IS NULL "
                          "ORDER BY id DESC LIMIT 12", (chat_id, msg_id)).fetchall()
    return any(r["out"] and m["date"] - 86400 <= r["date"] <= m["date"] for r in before)


def check_promises(resp, allowed):
    out = []
    for it in _items(resp):
        ref = _ref(it, allowed)
        _need(it.get("direction") in ("mine", "theirs", "assigned"), "direction")
        _need(isinstance(it.get("who"), str) and isinstance(it.get("what"), str) and it["what"].strip(),
              "who/what")
        due = it.get("due")
        if due is not None:
            due = iso_date(due)
            _need(due, "срок не дата")
        out.append({"chat_id": ref[0], "msg_id": ref[1], "direction": it["direction"],
                    "who": cut(it["who"], 80), "what": cut(it["what"], 300), "due": due,
                    "to_owner": it.get("to_owner") is True})
    return out


def check_plan(resp, allowed):
    """«Сделай сегодня»: [(item_id, почему)] — только пункты, которые были во входе, без повторов."""
    out, seen = [], set()
    for it in _items(resp):
        _need(isinstance(it, dict) and type(it.get("item_id")) is int, "item_id не число")
        _need(it["item_id"] in allowed and it["item_id"] not in seen, f"неизвестный пункт {it['item_id']}")
        seen.add(it["item_id"])
        out.append((it["item_id"], cut(str(it.get("why") or ""), 160)))
    return out


def check_sources(resp, allowed, key="sources"):
    """Источники ответа/сводки: только сообщения, которые были во входе."""
    return [_ref(it, allowed) for it in _items(resp, key)]


def check_categories(resp, chat_ids):
    out = {}
    for it in _items(resp):
        _need(isinstance(it, dict) and it.get("chat_id") in chat_ids, "неизвестный чат")
        _need(it.get("category") in db.CATEGORIES, "неизвестная категория")
        out[it["chat_id"]] = it["category"]
    return out


MEMORY_FILE = re.compile(r"^(?:(?:people|clients|projects)/[a-z0-9а-яё_-]{1,60}|rules|style)\.md$")


def check_memory(resp):
    out = []
    for it in _items(resp):
        _need(isinstance(it, dict), "элемент не объект")
        f, t = it.get("file"), it.get("text")
        _need(isinstance(f, str) and MEMORY_FILE.match(f), f"недопустимый файл {f!r}")
        _need(isinstance(t, str) and t.strip(), "пустой текст")
        out.append({"file": f, "text": cut(t, 500), "reason": cut(str(it.get("reason") or ""), 200)})
    return out


# ---------- поиск ----------

def stems(question):
    """Грубые основы слов. Потолок: без морфологии; мешает — заменить FTS на trigram."""
    words = [w for w in re.findall(r"\w+", question.lower()) if len(w) > 2 and w not in STOP]
    seen, out = set(), []
    for w in words:
        s = w if len(w) <= 4 else w[: max(4, min(len(w) - 3, 6))]
        if s not in seen:
            seen.add(s)
            out.append(s)
    return out[:8]


def fts_query(question):
    return " OR ".join(f'"{s}"*' for s in stems(question))


def search(conn, question, limit=30):
    """Фрагменты переписки под вопрос: FTS по всем чатам + чаты, названные в вопросе."""
    q = fts_query(question)
    if not q:
        return []
    base = ("SELECT m.rowid, m.chat_id, m.id, m.date, m.out, m.text, c.title, c.kind, c.username, u.name "
            "FROM messages_fts f JOIN messages m ON m.rowid=f.rowid JOIN chats c ON c.id=m.chat_id "
            "LEFT JOIN users u ON u.id=m.sender_id "
            "WHERE messages_fts MATCH ? AND m.deleted_at IS NULL AND c.category!='noise' ")
    rows = conn.execute(base + "ORDER BY bm25(messages_fts) LIMIT ?", (q, limit)).fetchall()
    named = [r["id"] for s in stems(question) for r in conn.execute(
        "SELECT id FROM chats WHERE lower(title) LIKE ? AND category!='noise' LIMIT 3", (f"%{s}%",))]
    if named:
        marks = ",".join("?" * len(named))
        rows += conn.execute(base + f"AND m.chat_id IN ({marks}) ORDER BY bm25(messages_fts) LIMIT ?",
                             (q, *named, limit)).fetchall()
    hits, seen = [], set()
    for r in rows:
        if r["rowid"] in seen:
            continue
        seen.add(r["rowid"])
        hits.append({"chat_id": r["chat_id"], "msg_id": r["id"], "date": r["date"],
                     "chat": r["title"] or "", "kind": r["kind"], "username": r["username"],
                     "from": "я" if r["out"] else (r["name"] or "собеседник"),
                     "text": cut(r["text"], 600)})
    return hits


# слова о деле, а не имя чата: «задачи», «чатах», «планы» (но не «планета»)
GENERIC = re.compile(r"(?:задач|чат|план|списк|список|проект|сообщени|переписк|работ|отч[её]т|групп|канал|клиент"
                     r"|команд)\w{0,2}|видишь|скажи|покажи|запиши|зафиксируй")


def named_chats(conn, question, limit=3):
    """Чаты, которые владелец назвал в вопросе: ссылка t.me/имя или @имя, иначе слово из названия чата.

    Точное имя из ссылки решает само: по словам тогда не ищем. По слову чат берётся, только если
    совпадение однозначно — не больше двух чатов; «проект», подходящее к десятку названий, — не имя.
    ponytail: слово сравнивается с началом слова в названии (у личных чатов — от трёх букв, чтобы
    «Маши» нашло «Маша»; у групп — от четырёх). «Маша» не найдёт «Марию» — выручает ссылка на профиль.
    """
    marks = ",".join("?" * len(ACTIVE_CATS))
    chats = conn.execute(f"SELECT id, kind, title, username FROM chats WHERE muted=0 AND category IN ({marks}) "
                         "ORDER BY last_date DESC", ACTIVE_CATS).fetchall()
    names = {n.lower() for n in re.findall(r"(?:t\.me/|@)(\w{4,})", question)}
    out = [c["id"] for c in chats if (c["username"] or "").lower() in names]
    if out:
        return out[:limit]
    for w in re.findall(r"\w{4,}", re.sub(r"\S*t\.me/\S+|@\w+", " ", question.lower())):
        if w in STOP or GENERIC.fullmatch(w):
            continue
        stem = w[:max(3, len(w) - 2)]
        hit = [c["id"] for c in chats if (len(stem) > 3 or c["kind"] == "user")
               and re.search(r"(?<!\w)" + re.escape(stem), (c["title"] or "").lower())]
        out += hit if len(hit) <= 2 else []
    return list(dict.fromkeys(out))[:limit]


def agrees(question):
    """Короткое «да» на предложение записать задачи. Реплика целиком, а не начало: «давно?» — не согласие."""
    return bool(re.fullmatch(r"\W*(?:да|ага|угу|давай|ок|окей|хорошо|запиши|записывай)"
                             r"(?:[\s,]+(?:да|давай|запиши|записывай|пожалуйста))*\W*", question.lower()))


def wants_record(question):
    """Просит ли владелец записать задачу: команда («запиши», «зафиксируй») или упрёк («почему не записал»).

    Решает текст самого вопроса, а не модель: её ответ зависит от чужой переписки.
    """
    q = question.lower()
    if re.search(r"\bне\s+(?:записывай|запиши|фиксируй|зафиксируй|заводи|заведи|добавляй|добавь|вноси|внеси"
                 r"|ставь|поставь)", q):
        return False
    return bool(re.search(r"\b(?:запиши|зафиксируй|заведи|добавь|внеси|поставь)\w*"
                          r"|\bне\s+(?:записал|записыва|зафиксировал|фиксиру|зав[её]л|добавил|вн[её]с|поставил)", q))


def coverage(conn, now):
    """Сколько рабочих чатов и сообщений ещё не разобрано на задачи: (чатов всего, с хвостом, сообщений)."""
    marks, horizon = ",".join("?" * len(db.WORK)), now - 30 * 86400
    total, behind = conn.execute(
        f"SELECT COUNT(*), COALESCE(SUM(top_id>promise_cursor),0) FROM chats WHERE muted=0 "
        f"AND category IN ({marks}) AND last_date>=?", (*db.WORK, horizon)).fetchone()
    left = conn.execute(
        f"SELECT COUNT(*) FROM messages m JOIN chats c ON c.id=m.chat_id WHERE c.muted=0 AND c.category IN ({marks}) "
        "AND m.id>c.promise_cursor AND m.date>=? AND m.text!='' AND m.deleted_at IS NULL",
        (*db.WORK, horizon)).fetchone()[0]
    return total, behind, left


# ---------- черновики: отправка только после кнопки ----------

def new_draft(conn, chat_id, reply_to, text, flags, now):
    return conn.execute(
        "INSERT INTO drafts(chat_id,reply_to,text,sha,flags,created_at) VALUES(?,?,?,?,?,?)",
        (chat_id, reply_to, text, sha(text), ",".join(flags), now)).lastrowid


def approve_draft(conn, draft_id, shown_sha, now):
    """Одобрить можно только ту версию текста, которую владелец видел на карточке."""
    return conn.execute(
        "UPDATE drafts SET status='approved', approved_at=? WHERE id=? AND status='draft' AND sha=?",
        (now, draft_id, shown_sha)).rowcount == 1


def next_approved(conn, now):
    """Следующий одобренный черновик — без захвата. Просроченные одобрения гасит."""
    # одобрение живёт 15 минут: если сборщик лежал, старое «да» не выстрелит позже
    conn.execute("UPDATE drafts SET status='cancelled' WHERE status='approved' AND approved_at<?",
                 (now - APPROVAL_TTL,))
    return conn.execute("SELECT * FROM drafts WHERE status='approved' ORDER BY id LIMIT 1").fetchone()


def claim_draft(conn, now, draft_id=None):
    """Сборщик забирает одобренный черновик ровно один раз. None, если слать нечего/нельзя.

    Вызывается вплотную перед отправкой: выключатель и /panic проверяются здесь, после
    всех ожиданий. Захват пишется на диск с fsync — после сбоя питания черновик останется
    в 'sending' и повторно не уйдёт.
    """
    row = next_approved(conn, now)
    if row is None or (draft_id is not None and row["id"] != draft_id):
        return None
    conn.execute("PRAGMA synchronous=FULL")
    try:
        conn.execute("BEGIN IMMEDIATE")
        ok = db.get(conn, "sending") == "on"
        sent_hour = conn.execute("SELECT COUNT(*) FROM drafts WHERE status IN ('sending','sent') "
                                 "AND approved_at>?", (now - 3600,)).fetchone()[0]
        ok = ok and sent_hour < int(db.get(conn, "send_cap_hour"))
        ok = ok and conn.execute("UPDATE drafts SET status='sending' WHERE id=? AND status='approved'",
                                 (row["id"],)).rowcount == 1
        if ok and sha(row["text"]) != row["sha"]:
            conn.execute("UPDATE drafts SET status='failed' WHERE id=?", (row["id"],))
            ok = False
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.execute("PRAGMA synchronous=NORMAL")
    return row if ok else None


def panic(conn):
    """Стоп-кран: в одной транзакции с проверкой в claim_draft. Возвращает число уже ушедших в сеть."""
    conn.execute("BEGIN IMMEDIATE")
    db.put(conn, "sending", "off")
    conn.execute("UPDATE drafts SET status='cancelled' WHERE status IN ('draft','approved')")
    flying = conn.execute("SELECT COUNT(*) FROM drafts WHERE status='sending'").fetchone()[0]
    conn.execute("COMMIT")
    return flying
