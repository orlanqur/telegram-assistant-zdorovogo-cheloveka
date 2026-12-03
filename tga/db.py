"""SQLite-хранилище: схема, подключение, настройки."""
import os
import sqlite3
import time

DATA = os.environ.get("TGA_DATA", "/var/lib/tg-assistant")
DB_PATH = os.path.join(DATA, "tga.sqlite")

WORK = ("client", "webmaster", "team", "contractor")
CATEGORIES = WORK + ("personal", "noise")
CAT_RU = {
    "client": "клиент", "webmaster": "вебмастер", "team": "команда",
    "contractor": "подрядчик", "personal": "личное", "noise": "шум", "new": "не размечен",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS chats(
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL,                 -- user|bot|group|supergroup|channel
  title TEXT, username TEXT,
  category TEXT NOT NULL DEFAULT 'new',
  muted INTEGER NOT NULL DEFAULT 0,
  members INTEGER,
  top_id INTEGER NOT NULL DEFAULT 0,  -- самый новый известный id
  backfill_id INTEGER,                -- самый старый загруженный id
  backfill_done INTEGER NOT NULL DEFAULT 0,
  full_history INTEGER NOT NULL DEFAULT 1,
  last_date INTEGER NOT NULL DEFAULT 0,
  promise_cursor INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY, name TEXT, username TEXT, is_bot INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS messages(
  rowid INTEGER PRIMARY KEY,
  chat_id INTEGER NOT NULL, id INTEGER NOT NULL,
  date INTEGER NOT NULL, sender_id INTEGER, out INTEGER NOT NULL DEFAULT 0,
  reply_to INTEGER, text TEXT NOT NULL DEFAULT '', media TEXT,
  mentioned INTEGER NOT NULL DEFAULT 0,
  edit_date INTEGER, deleted_at INTEGER,
  UNIQUE(chat_id, id)
);
CREATE INDEX IF NOT EXISTS messages_chat_date ON messages(chat_id, date);
CREATE INDEX IF NOT EXISTS messages_date ON messages(date);
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
  text, content='messages', content_rowid='rowid', tokenize='unicode61 remove_diacritics 2'
);
CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
  INSERT INTO messages_fts(rowid, text) VALUES (new.rowid, new.text);
END;
CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
  INSERT INTO messages_fts(messages_fts, rowid, text) VALUES('delete', old.rowid, old.text);
END;
CREATE TRIGGER IF NOT EXISTS messages_au AFTER UPDATE OF text ON messages BEGIN
  INSERT INTO messages_fts(messages_fts, rowid, text) VALUES('delete', old.rowid, old.text);
  INSERT INTO messages_fts(rowid, text) VALUES (new.rowid, new.text);
END;
CREATE TABLE IF NOT EXISTS edits(
  chat_id INTEGER NOT NULL, id INTEGER NOT NULL, edited_at INTEGER NOT NULL, old_text TEXT
);
CREATE TABLE IF NOT EXISTS items(
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL,                 -- waiting|mine|theirs|task (task — задача, заведённая владельцем)
  chat_id INTEGER NOT NULL, msg_id INTEGER NOT NULL,
  who TEXT, summary TEXT NOT NULL DEFAULT '', due TEXT, urgency INTEGER NOT NULL DEFAULT 2,
  status TEXT NOT NULL DEFAULT 'open', -- open|done|dismissed|later (later — «в долгий ящик»)
  snooze_until INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL,
  UNIQUE(kind, chat_id, msg_id)
);
CREATE TABLE IF NOT EXISTS drafts(
  id INTEGER PRIMARY KEY,
  chat_id INTEGER NOT NULL, reply_to INTEGER,
  text TEXT NOT NULL, sha TEXT NOT NULL, flags TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'draft', -- draft|approved|sending|sent|cancelled|failed
  created_at INTEGER NOT NULL, approved_at INTEGER, sent_id INTEGER
);
CREATE TABLE IF NOT EXISTS memory_proposals(
  id INTEGER PRIMARY KEY, file TEXT NOT NULL, text TEXT NOT NULL, reason TEXT,
  status TEXT NOT NULL DEFAULT 'new', created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS notes(      -- уведомления владельцу, доставляет бот
  id INTEGER PRIMARY KEY, text TEXT NOT NULL, sent INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS llm_calls(
  ts INTEGER NOT NULL, job TEXT NOT NULL, engine TEXT NOT NULL, ok INTEGER NOT NULL,
  secs REAL, chars_in INTEGER, chars_out INTEGER, err TEXT
);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

# Колонки, которых не было в первых базах: добавляются при подключении.
MIGRATIONS = (
    ("items", "pinned", "INTEGER NOT NULL DEFAULT 0"),       # владелец отметил приоритетом
    ("items", "note", "TEXT NOT NULL DEFAULT ''"),           # заметка владельца к пункту
    ("items", "touched_at", "INTEGER NOT NULL DEFAULT 0"),   # когда владелец последний раз что-то решил
    ("drafts", "docs", "TEXT NOT NULL DEFAULT ''"),          # пути документов, на которые опирается черновик
)

DEFAULTS = {
    "tz": "Europe/Madrid",
    "owner_profile": "",        # кто владелец и чем занят — одной фразой; помогает размечать чаты
    "owner_names": "",          # как к владельцу обращаются, через запятую; пусто — имя из профиля Telegram
    "morning": "08:00",
    "midday": "11:00,15:00",    # дневные сводки, через запятую
    "evening": "19:00",
    "wait_hours": "4",          # порог «ждут ответа»
    "wait_days": "14",          # глубина поиска неотвеченного
    "remind": "15:00",          # дневное напоминание по срокам
    "llm_cap": "150",           # дневной потолок вызовов модели
    "sending": "on",            # общий выключатель отправки от имени владельца
    "send_cap_hour": "20",
    "fallback": "on",           # запасной движок codex при лимите Claude (владелец разрешил 2026-12-02)
}


def connect(path=None):
    conn = sqlite3.connect(path or DB_PATH, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.executescript(SCHEMA)
    for table, col, ddl in MIGRATIONS:
        if col not in {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}:
            try:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
            except sqlite3.OperationalError:      # простительно, только если второй процесс успел раньше
                if col not in {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}:
                    raise
    if kv_get(conn, "promise_ver") != "2":      # разбор научился видеть поручения — пройти окно заново
        conn.execute("BEGIN IMMEDIATE")          # бот и сборщик стартуют вместе: сброс — ровно один раз
        if kv_get(conn, "promise_ver") != "2":
            conn.execute("UPDATE chats SET promise_cursor=0")
            kv_put(conn, "promise_ver", "2")
        conn.execute("COMMIT")
    return conn


def get(conn, key):
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else DEFAULTS[key]


def put(conn, key, value):
    conn.execute("INSERT INTO settings(key,value) VALUES(?,?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))


def kv_get(conn, key, default=None):
    row = conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def kv_put(conn, key, value):
    conn.execute("INSERT INTO kv(key,value) VALUES(?,?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))


def note(conn, text):
    """Уведомление владельцу. Текст переписки сюда не кладём."""
    conn.execute("INSERT INTO notes(text) VALUES(?)", (text,))


def now():
    return int(time.time())
