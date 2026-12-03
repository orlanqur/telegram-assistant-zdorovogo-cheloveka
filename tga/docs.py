"""Рабочие документы владельца: папка на сервере → полнотекстовый индекс → выдержки для модели.

Папку наполняет что угодно — Syncthing, rsync, git pull по расписанию. Ассистент её только читает:
раз в десять минут обходит файлы, новые и изменённые режет на куски по заголовкам и кладёт в
отдельную базу docs.sqlite (её можно удалить — соберётся заново, в резервные копии она не входит).
Модель файлов не видит: подходящие куски находит Python и передаёт их как данные, вместе с путём.
Без TGA_DOCS_DIR модуль молчит. Подпапки первого уровня считаются проектами.
"""
import logging
import os
import re
import sqlite3
import stat
import time

from . import db, logic

log = logging.getLogger("tga.docs")
DIR = os.environ.get("TGA_DOCS_DIR", "").rstrip("/")
PATH = os.path.join(db.DATA, "docs.sqlite")
EXT = (".md", ".txt")
MAX_FILE = 300_000      # ponytail: у огромного файла индексируется начало; мешает — поднять предел
CHUNK = 1500
OVERVIEW = ("overview", "status", "readme", "обзор", "статус")
GENERIC = {"docs", "tools", "release", "code", "knowledge", "guide", "skills", "task", "notes", "project"}
RU_LAT = str.maketrans({
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e", "ж": "zh", "з": "z", "и": "i",
    "й": "i", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t",
    "у": "u", "ф": "f", "х": "h", "ц": "c", "ч": "ch", "ш": "sh", "щ": "sch", "ъ": "", "ы": "y", "ь": "",
    "э": "e", "ю": "yu", "я": "ya"})
SCHEMA = """
CREATE TABLE IF NOT EXISTS files(
  path TEXT PRIMARY KEY, project TEXT NOT NULL, title TEXT NOT NULL,
  mtime INTEGER NOT NULL, size INTEGER NOT NULL,
  added INTEGER NOT NULL,             -- когда файл впервые появился (0 — был при первом обходе)
  changed INTEGER NOT NULL            -- когда в последний раз менялся (0 — не менялся с первого обхода)
);
CREATE TABLE IF NOT EXISTS chunks(id INTEGER PRIMARY KEY, path TEXT NOT NULL, heading TEXT NOT NULL, text TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS chunks_path ON chunks(path);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
  heading, text, content='chunks', content_rowid='id', tokenize='unicode61 remove_diacritics 2');
CREATE TRIGGER IF NOT EXISTS chunks_ai AFTER INSERT ON chunks BEGIN
  INSERT INTO chunks_fts(rowid, heading, text) VALUES (new.id, new.heading, new.text);
END;
CREATE TRIGGER IF NOT EXISTS chunks_ad AFTER DELETE ON chunks BEGIN
  INSERT INTO chunks_fts(chunks_fts, rowid, heading, text) VALUES('delete', old.id, old.heading, old.text);
END;
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def connect(path=None):
    conn = sqlite3.connect(path or PATH, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(SCHEMA)
    return conn


def split(text):
    """Документ → [(заголовок раздела, кусок)]: по заголовкам Markdown, длинные разделы — по абзацам."""
    out, heading, buf = [], "", []

    def flush():
        body = "\n".join(buf).strip()
        buf.clear()
        while body:
            if len(body) <= CHUNK:
                out.append((heading, body))
                break
            cut = body.rfind("\n\n", CHUNK // 3, CHUNK)
            cut = cut if cut > 0 else body.rfind(" ", CHUNK // 3, CHUNK)
            cut = cut if cut > 0 else CHUNK
            out.append((heading, body[:cut].strip()))
            body = body[cut:].strip()
    for line in text.splitlines():
        m = re.match(r"#{1,6}\s+(.+)", line)
        if m:
            flush()
            heading = m.group(1).strip()[:160]
        else:
            buf.append(line)
    flush()
    return out


def scan(conn, root=None):
    """Один обход папки: новые и изменённые файлы — в индекс, исчезнувшие — из индекса.

    Возвращает (новых, изменённых, удалённых). Файлы, найденные первым обходом, новыми не считаются.
    """
    root, now = os.path.realpath(root or DIR), db.now()
    was = conn.execute("SELECT value FROM meta WHERE key='root'").fetchone()
    if was and was[0] != root:      # папку сменили — прежний индекс к ней не относится
        conn.executescript("DELETE FROM chunks; DELETE FROM files; DELETE FROM meta;")
    first = conn.execute("SELECT 1 FROM meta WHERE key='ready'").fetchone() is None
    errors = []
    known = {r["path"]: (r["mtime"], r["size"]) for r in conn.execute("SELECT path, mtime, size FROM files")}
    seen, new, changed = set(), 0, 0
    for base, dirs, names in os.walk(root, onerror=errors.append):
        dirs[:] = [d for d in dirs if not d.startswith(".")]      # .stversions, .git и прочее служебное
        for name in names:
            if name.startswith(".") or not name.lower().endswith(EXT) \
                    or ".sync-conflict-" in name or "conflicted copy" in name.lower():
                continue
            full = os.path.join(base, name)
            rel = os.path.relpath(full, root)
            try:
                fd = os.open(full, os.O_RDONLY | os.O_NOFOLLOW)   # ссылки наружу папки не читаем
            except OSError:
                errors.append(full)
                continue
            try:
                with os.fdopen(fd, encoding="utf-8", errors="replace") as f:
                    st = os.fstat(f.fileno())                     # проверяем тот же файл, который читаем
                    if not stat.S_ISREG(st.st_mode):
                        continue
                    stamp = (int(st.st_mtime), st.st_size)
                    rel.encode("utf-8")                           # имя, которое не записать в базу, пропускаем
                    seen.add(rel)
                    if known.get(rel) == stamp:
                        continue
                    parts = split(f.read(MAX_FILE))
            except (OSError, UnicodeError):
                errors.append(full)
                continue
            title = next((h for h, _ in parts if h), os.path.splitext(name)[0])[:160]
            project = rel.split(os.sep)[0] if os.sep in rel else ""
            conn.execute("BEGIN")
            conn.execute("DELETE FROM chunks WHERE path=?", (rel,))
            conn.executemany("INSERT INTO chunks(path, heading, text) VALUES(?,?,?)", [(rel, h, t) for h, t in parts])
            conn.execute(
                "INSERT INTO files(path,project,title,mtime,size,added,changed) VALUES(?,?,?,?,?,?,?) "
                "ON CONFLICT(path) DO UPDATE SET title=excluded.title, mtime=excluded.mtime, "
                "size=excluded.size, changed=excluded.changed",
                (rel, project, title, *stamp, 0 if first else now, 0 if first else now))
            conn.execute("COMMIT")
            new, changed = new + (rel not in known), changed + (rel in known)
    if not seen:      # папка пропала, пуста или не читается — индекс и отметку первого обхода не трогаем
        log.warning("docs: folder is empty or unreadable, index kept")
        return 0, 0, 0
    # что-то не прочиталось (права, сбой синхронизации) — ничего не удаляем: исчезнувшее уберём в другой раз
    gone = [] if errors else [p for p in known if p not in seen]
    conn.execute("BEGIN")
    for p in gone:
        conn.execute("DELETE FROM chunks WHERE path=?", (p,))
        conn.execute("DELETE FROM files WHERE path=?", (p,))
    conn.execute("COMMIT")
    conn.execute("INSERT OR REPLACE INTO meta VALUES('root', ?)", (root,))
    conn.execute("INSERT OR REPLACE INTO meta VALUES('ready', '1')")
    conn.execute("INSERT OR REPLACE INTO meta VALUES('scanned', ?)", (str(now),))
    return (0 if first else new), changed, len(gone)


def watch(interval=600):
    """Фоновый обход папки раз в interval секунд. Сбой обхода боту не мешает."""
    while True:
        try:
            conn = connect()
            result = scan(conn)
            conn.close()
            if any(result):
                log.info("docs: new=%s changed=%s removed=%s", *result)
        except Exception as e:
            log.warning("docs scan: %s", type(e).__name__)
        time.sleep(interval)


def pick(projects, texts, limit=3):
    """Проекты, названные в вопросе или в названиях чатов; кириллица сопоставляется с латиницей.

    ponytail: сравнение по первому значимому слову названия папки; проект с названием короче
    четырёх букв так не найдётся — его документы всё равно доступны общему поиску.
    """
    raw = " ".join(texts).lower()
    hay = " " + re.sub(r"[^a-zа-яё0-9]+", " ", raw + " " + raw.translate(RU_LAT)) + " "
    out = []
    for name in projects:
        words = [w for w in re.split(r"[^a-zа-яё0-9]+", name.lower())
                 if len(w) >= 4 and not w.isdigit() and w not in GENERIC]
        if words:
            stem = words[0][:max(4, len(words[0]) - 1)]      # без последней буквы: «по Волне» находит volna
            if f" {stem}" in hay or f" {stem.translate(RU_LAT)}" in hay:
                out.append(name)
    return out[:limit]


def search(question, titles=(), limit=6, loose=False):
    """Выдержки из документов по вопросу: [{project, path, heading, text}]. Любой сбой — пустой список.

    Проект назван в вопросе или в чатах — ищем только в нём (любое из слов вопроса), а если слов там
    нет, отдаём его обзорные файлы (overview, status, readme). Проект не назван — берём лишь документы,
    где есть все слова вопроса сразу: случайные совпадения модели только мешают.
    """
    if not DIR or not os.path.exists(PATH):
        return []
    try:
        conn = connect()
        try:
            projects = [r[0] for r in conn.execute("SELECT DISTINCT project FROM files WHERE project!=''")]
            # проект, названный в самом вопросе, важнее догадки по названиям чатов
            named = pick(projects, [question]) or pick(projects, titles)
            marks = ",".join("?" * len(named))
            sql = ("SELECT c.path, c.heading, c.text, f.project FROM chunks_fts JOIN chunks c ON c.id=chunks_fts.rowid "
                   "JOIN files f ON f.path=c.path WHERE chunks_fts MATCH ? {} ORDER BY bm25(chunks_fts, 4.0, 1.0) LIMIT ?")
            stems = [f'"{w}"*' for w in logic.stems(question)]
            rows = []
            if named and stems:
                rows = conn.execute(sql.format(f"AND f.project IN ({marks})"), (" OR ".join(stems), *named, limit)).fetchall()
            if named and not rows:
                like = " OR ".join("lower(f.path) LIKE ?" for _ in OVERVIEW)
                rows += conn.execute(
                    "SELECT c.path, c.heading, c.text, f.project FROM files f JOIN chunks c "
                    "ON c.id=(SELECT MIN(id) FROM chunks WHERE path=f.path) "
                    f"WHERE f.project IN ({marks}) AND ({like}) ORDER BY f.mtime DESC LIMIT 3",
                    (*named, *(f"%/{w}%" for w in OVERVIEW))).fetchall()
            if not named and len(stems) >= (1 if loose else 2):      # loose — прямой поиск владельца (/find)
                rows = conn.execute(sql.format(""), (" AND ".join(stems), 3)).fetchall()
        finally:
            conn.close()
        out, seen = [], set()
        for r in rows:
            key = (r["path"], r["heading"], r["text"][:60])
            if key not in seen:
                seen.add(key)
                out.append({"project": r["project"], "path": r["path"], "heading": logic.cut(r["heading"], 120),
                            "text": logic.cut(r["text"], 600)})
        return out[:limit]
    except Exception as e:      # документы — дополнение: без них ответ по переписке всё равно нужен
        log.warning("docs search: %s", type(e).__name__)
        return []


def recent(since):
    """Что появилось и изменилось в папке с момента since: (новые [(проект, название, путь)], сколько обновлено)."""
    if not DIR or not os.path.exists(PATH):
        return [], 0
    try:
        conn = connect()
        try:
            new = [(r["project"], r["title"], r["path"]) for r in conn.execute(
                "SELECT project, title, path FROM files WHERE added>=? AND added>0 ORDER BY added DESC LIMIT 500", (since,))]
            updated = conn.execute("SELECT COUNT(*) FROM files WHERE changed>=? AND changed>0 AND added<?", (since, max(since, 1))).fetchone()[0]
        finally:
            conn.close()
        return new, updated
    except Exception as e:
        log.warning("docs recent: %s", type(e).__name__)
        return [], 0


def stats():
    """(файлов в индексе, время последнего обхода) или None, если документы не подключены."""
    if not DIR or not os.path.exists(PATH):
        return None
    try:
        conn = connect()
        try:
            scanned = conn.execute("SELECT value FROM meta WHERE key='scanned'").fetchone()
            return conn.execute("SELECT COUNT(*) FROM files").fetchone()[0], int(scanned[0]) if scanned else 0
        finally:
            conn.close()
    except Exception as e:      # сломанный индекс не должен прятать остальной статус
        log.warning("docs stats: %s", type(e).__name__)
        return None
