"""Приложение «Задачи» (Telegram Mini App): HTTP на 127.0.0.1, наружу — только через nginx.

Доступ — владельцу и только по подписи Telegram: каждое обращение к данным несёт initData,
подписанные токеном бота. Приложение меняет лишь пункты списка. От имени владельца оно
ничего не отправляет: черновик, как и раньше, уходит только после двух кнопок в чате.
"""
import hashlib
import hmac
import json
import logging
import os
import threading
import urllib.parse
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import brain, db, logic

log = logging.getLogger("tga.webapp")
PORT = os.environ.get("TGA_WEB_PORT", "").strip().lstrip("0")      # разбирается в serve(): опечатка здесь не должна ронять бота
MAX_AGE = 86400          # подпись Telegram старше суток не принимается
PAGE = os.path.join(os.path.dirname(__file__), "webapp.html")
CSP = ("default-src 'none'; script-src 'unsafe-inline' https://telegram.org; style-src 'unsafe-inline'; "
       "connect-src 'self'; img-src data:; base-uri 'none'; form-action 'none'; "
       # встраивать страницу можно только веб-клиентам Telegram
       "frame-ancestors https://web.telegram.org https://webk.telegram.org https://webz.telegram.org")
VISIBLE = "(i.kind='task' OR (c.muted=0 AND c.category IN ({})))".format(",".join("?" * len(logic.ACTIVE_CATS)))
_slots = threading.BoundedSemaphore(8)      # одновременных запросов; остальным — 503, бот важнее
_ctx = {}                # токен, владелец и обработчик черновика — задаёт serve()


def is_owner(init_data, token, owner, now):
    """Проверка подписи Telegram Mini App: строка подписана ботом, свежая и выдана владельцу."""
    try:
        fields = urllib.parse.parse_qsl(init_data, keep_blank_values=True, strict_parsing=True)
        pairs = dict(fields)
        if len(pairs) != len(fields):       # повтор поля — не та строка, которую подписал Telegram
            return False
        got = pairs.pop("hash")
        check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
        secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
        want = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(got, want):
            return False
        return 0 <= now - int(pairs["auth_date"]) <= MAX_AGE and json.loads(pairs["user"])["id"] == owner
    except (KeyError, ValueError, TypeError):
        return False


def snapshot(conn, now):
    """Всё, что показывает приложение: пункты в работе и отложенные, недавно закрытые владельцем, план дня."""
    logic.close_answered(conn)
    today = brain.day_bounds(conn)[0]
    rows = conn.execute(
        "SELECT i.*, c.kind AS chat_kind, c.title, c.username, m.date AS msg_date, m.text AS msg_text "
        "FROM items i LEFT JOIN chats c ON c.id=i.chat_id "
        "LEFT JOIN messages m ON m.chat_id=i.chat_id AND m.id=i.msg_id AND m.deleted_at IS NULL "
        f"WHERE {VISIBLE} AND (i.status IN ('open','later') "
        "OR (i.status IN ('done','dismissed') AND i.touched_at>=?)) "
        # закрытые — в конце и под обрез: открытые пункты лимит не должен вытеснять
        "ORDER BY (i.status IN ('done','dismissed')), (i.status!='open'), i.pinned DESC, (i.due IS NULL), i.due, "
        "i.urgency DESC, i.created_at DESC LIMIT 500",
        (*logic.ACTIVE_CATS, now - 7 * 86400)).fetchall()
    items = []
    for r in rows:
        link = None
        if r["kind"] != "task":
            link = logic.msg_link(r["chat_id"], r["msg_id"], r["chat_kind"], r["username"]) or \
                (f"https://t.me/{r['username']}" if r["username"] else None)
        items.append({
            "id": r["id"], "kind": r["kind"], "status": r["status"], "text": r["summary"], "who": r["who"] or "",
            "due": r["due"], "urgency": r["urgency"], "pinned": bool(r["pinned"]), "note": r["note"],
            "snoozed": r["snooze_until"] > now,
            "until": brain.local(conn, r["snooze_until"], "%d.%m") if r["snooze_until"] > now else "",
            "chat": r["title"] or "", "link": link, "quote": logic.cut(r["msg_text"] or "", 240),
            "links": logic.links(r["msg_text"]),
            "at": r["msg_date"] or r["created_at"]})
    shown = {it["id"] for it in items}      # причина из плана не должна пережить скрытие самого пункта
    plan = [[i, why] for i, why in logic.saved_plan(conn, today) if i in shown]
    week_ago = (date.fromisoformat(today) - timedelta(days=7)).isoformat()
    total = conn.execute(f"SELECT COUNT(*) FROM items i LEFT JOIN chats c ON c.id=i.chat_id WHERE {VISIBLE} "
                         "AND i.status IN ('open','later')", logic.ACTIVE_CATS).fetchone()[0]
    more = total - sum(1 for it in items if it["status"] in ("open", "later"))
    return {"items": items, "plan": plan, "today": today, "week_ago": week_ago, "now": now, "more": max(0, more)}


def eligible(conn, iid):
    """Пункт виден владельцу сейчас: чат не заглушён и не переведён в личное. Те же правила, что у списка."""
    return type(iid) is int and 0 < iid < 2 ** 62 and conn.execute(
        f"SELECT 1 FROM items i LEFT JOIN chats c ON c.id=i.chat_id WHERE i.id=? AND {VISIBLE}",
        (iid, *logic.ACTIVE_CATS)).fetchone() is not None


def handle(conn, req, now, on_draft=None):
    """Одна операция приложения; в ответе всегда свежий список."""
    op, iid, action = req.get("op"), req.get("id"), req.get("action")
    if op == "list":
        ok = True
    elif op == "act":
        ok = isinstance(action, str) and eligible(conn, iid) and logic.act(conn, iid, action, now, req.get("value"))
    elif op == "add":
        ok = logic.add_task(conn, req.get("text"), req.get("due"), now) is not None
    elif op == "draft":      # черновик появится в чате с ботом; отправка — только там и только по кнопкам
        it = conn.execute("SELECT chat_id, msg_id, kind FROM items WHERE id=?", (iid,)).fetchone() \
            if eligible(conn, iid) else None
        ok = bool(it and it["kind"] != "task" and on_draft)
        if ok and now - int(db.kv_get(conn, f"draft_req:{iid}", "0")) > 120:   # повтор запроса не плодит вызовы модели
            db.kv_put(conn, f"draft_req:{iid}", now)
            on_draft(it["chat_id"], it["msg_id"])
    else:
        return {"ok": False, "error": "unknown"}
    return {"ok": bool(ok), **snapshot(conn, now)}


class Handler(BaseHTTPRequestHandler):
    server_version, sys_version, timeout = "tga", "", 20

    def log_message(self, *args):      # в журнал сервиса запросы не пишем
        pass

    def reply(self, code, body=b"", ctype="text/plain"):
        self.send_response(code)
        for k, v in (("Content-Type", ctype), ("Content-Length", str(len(body))), ("Cache-Control", "no-store"),
                     ("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "no-referrer"),
                     ("Content-Security-Policy", CSP)):
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.split("?")[0] != "/":
            return self.reply(404)
        with open(PAGE, "rb") as f:
            self.reply(200, f.read(), "text/html; charset=utf-8")

    def do_POST(self):
        if not _slots.acquire(blocking=False):
            return self.reply(503)
        try:
            size = int(self.headers.get("Content-Length") or 0)
            if self.path != "/api" or not 0 < size <= 20000:
                return self.reply(404)
            if not is_owner(self.headers.get("X-Init-Data", ""), _ctx["token"], _ctx["owner"], db.now()):
                return self.reply(403)
            req = json.loads(self.rfile.read(size))
            if not isinstance(req, dict):
                return self.reply(400)
            conn = db.connect()
            try:
                out = handle(conn, req, db.now(), _ctx["on_draft"])
            finally:
                conn.close()
            self.reply(200, json.dumps(out, ensure_ascii=False).encode(), "application/json")
        except ValueError:
            self.reply(400)
        except Exception as e:      # текст ошибки в журнал не пишем: в нём могут быть данные
            log.warning("webapp: %s", type(e).__name__)
            self.reply(500)
        finally:
            _slots.release()


def serve(token, owner, on_draft):
    """Поднять сервер приложения в фоне. Слушает только локальный адрес."""
    _ctx.update(token=token, owner=owner, on_draft=on_draft)
    server = ThreadingHTTPServer(("127.0.0.1", int(PORT)), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log.info("webapp on 127.0.0.1:%s", int(PORT))
