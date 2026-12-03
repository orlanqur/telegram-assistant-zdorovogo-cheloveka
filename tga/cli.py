"""tga collector | bot | health | backup | setup | accept"""
import asyncio
import getpass
import glob
import gzip
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import time

from . import db

SECRETS = os.path.join(db.DATA, "secrets")
BACKUPS = os.environ.get("TGA_BACKUPS", "/var/backups/tg-assistant")


def health():
    """Таймер раз в 2 минуты. Пишет владельцу напрямую — бот может быть тем, кто упал."""
    from . import bot
    conn, now, problems = db.connect(), db.now(), []
    if db.kv_get(conn, "collector_state") == "ok" and \
            now - int(db.kv_get(conn, "collector_heartbeat", "0")) > 120:
        problems.append("сборщик не отвечает — новые сообщения не читаются")
    if now - int(db.kv_get(conn, "bot_heartbeat", str(now))) > 120:
        problems.append("бот и планировщик не отвечают")
    state = "; ".join(problems)
    if state != db.kv_get(conn, "health_state", ""):     # пишем только при смене состояния
        bot.api("sendMessage", chat_id=bot.OWNER,
                text=f"⚠️ Сбой: {state}." if state else "✅ Всё снова работает.")
        db.kv_put(conn, "health_state", state)      # запоминаем только доставленное: иначе повторим


def backup(keep=14):
    os.makedirs(BACKUPS, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M")
    tmp = os.path.join(BACKUPS, "db.tmp")
    src, dst = db.connect(), sqlite3.connect(tmp)
    with dst:
        src.backup(dst)
    dst.close()
    with open(tmp, "rb") as f, gzip.open(os.path.join(BACKUPS, f"db-{stamp}.sqlite.gz"), "wb") as g:
        shutil.copyfileobj(f, g)
    os.remove(tmp)
    memory = os.path.join(db.DATA, "memory")
    if os.path.isdir(memory):
        with tarfile.open(os.path.join(BACKUPS, f"memory-{stamp}.tgz"), "w:gz") as t:
            t.add(memory, arcname="memory")
    for pattern in ("db-*.sqlite.gz", "memory-*.tgz"):
        for old in sorted(glob.glob(os.path.join(BACKUPS, pattern)))[:-keep]:
            os.remove(old)
    db.kv_put(src, "last_backup", db.now())


def _read_env(name):
    try:
        with open(os.path.join(SECRETS, name)) as f:
            return dict(line.strip().split("=", 1) for line in f if "=" in line)
    except OSError:
        return {}


def _write_env(name, values):
    path = os.path.join(SECRETS, name)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.writelines(f"{k}={v}\n" for k, v in values.items())


def _ask_phone(ask):
    # без «+» и кода страны Telegram отвечает PhoneNumberInvalid, и вход падает целиком
    while True:
        phone = "".join(ask("Телефон с кодом страны, например +34600111222: ").split())
        if phone.startswith("+") and phone[1:].isdigit() and len(phone) > 8:
            return phone
        print("Нужен полный номер: «+», код страны и цифры без пробелов.")


def _find_tokens(output):
    """Токены из вывода `claude setup-token`; он переносит токен на вторую строку."""
    text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", output)
    found = re.findall(r"sk-ant-oat01-[\w-]+(?:[ \t]*\r*\n[ \t]*[\w-]+)*", text)
    return list(dict.fromkeys("".join(t.split()) for t in reversed(found)))


def _claude_login():
    """Вход в Claude; токен забираем из вывода сами — ручное копирование его обрезало."""
    import pty
    seen = bytearray()

    def read(fd):
        data = os.read(fd, 4096)
        seen.extend(data)
        return data
    pty.spawn(["claude", "setup-token"], read)
    return _find_tokens(seen.decode("utf-8", "replace"))


def _token_ok(token):
    return subprocess.run(["claude", "-p", "ok", "--model", "haiku", "--tools", ""], capture_output=True,
                          env={"PATH": os.environ["PATH"], "HOME": os.environ["HOME"],
                               "CLAUDE_CODE_OAUTH_TOKEN": token}).returncode == 0


def _ask_token(readline):
    parts = []
    while (line := readline().strip()):
        parts.append(line)
    return "".join(parts)


def _paste_token():
    # getpass не годится: каждый его вызов сбрасывает буфер ввода и съедает вторую строку вставки
    import termios
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    new = old[:]
    new[3] &= ~termios.ECHO
    print("Вставь токен (не виден) и нажми Enter два раза; сразу Enter — пропустить: ", end="", flush=True)
    termios.tcsetattr(fd, termios.TCSADRAIN, new)
    try:
        return _ask_token(sys.stdin.readline)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
        print()


def setup():
    """Интерактивный вход. Запускает владелец сам: коды и пароли видит только он."""
    from . import collector
    tg = _read_env("telegram.env")
    if not tg.get("TG_API_ID") or not tg.get("TG_API_HASH"):
        print("Шаг 1. Ключи приложения Telegram: https://my.telegram.org → API development tools.")
        tg = {"TG_API_ID": input("api_id: ").strip(), "TG_API_HASH": getpass.getpass("api_hash (не виден): ").strip()}
        _write_env("telegram.env", tg)
    os.environ.update(tg)
    # сборщик работает — вход уже есть; второй клиент на той же сессии её блокирует
    if subprocess.run(["systemctl", "is-active", "-q", "tga-collector"]).returncode != 0:
        _telegram_login(collector)
    _models_login()


def _telegram_login(collector):
    print("Шаг 2. Вход в аккаунт. Код придёт в Telegram на твоих устройствах.")
    asyncio.set_event_loop(asyncio.new_event_loop())
    client = collector.make_client()
    client.start(phone=lambda: _ask_phone(input),
                 code_callback=lambda: input("Код из Telegram: ").strip(),
                 password=lambda: getpass.getpass("Пароль двухэтапной проверки (не виден): "))
    me = client.loop.run_until_complete(client.get_me())
    print(f"Вошёл как {me.first_name}. Сессия сохранена, читаю только.")
    client.disconnect()
    os.chmod(collector.SESSION + ".session", 0o600)


def _models_login():
    if not _read_env("claude.env").get("CLAUDE_CODE_OAUTH_TOKEN"):
        print("\nШаг 3. Подписка Claude для «мозга». Сейчас откроется вход: перейди по ссылке,\n"
              "подтверди в браузере и вставь сюда код со страницы. Токен я заберу сам.")
        input("Enter — начать… ")
        tokens = _claude_login()
        while True:
            token = next((t for t in tokens if _token_ok(t)), "")
            if token:
                _write_env("claude.env", {"CLAUDE_CODE_OAUTH_TOKEN": token})
                print("Токен получен и проверен, работает.")
                break
            print("Автоматически токен взять не удалось.")
            tokens = [_paste_token()]
            if not tokens[0]:
                break
    from . import brain
    if not brain.codex_ready():
        print("\nШаг 4. Запасной движок Codex (на случай лимита Claude). Открой ссылку, введи код\n"
              "из терминала и подтверди вход в свой ChatGPT. Ctrl+C — пропустить.")
        try:
            subprocess.run(["codex", "login", "--device-auth"])
        except KeyboardInterrupt:
            print("\nПропущено: запасного движка не будет, пока не войдёшь.")
    print("\nГотово.")


def accept():
    """Приёмка: сводка по пунктам. Журнал сервисов — на stdin. Текст переписки не печатает."""
    import re
    c = db.connect()

    def kv(k, d="—"):
        return db.kv_get(c, k, d)

    def pairs(q):
        return dict(c.execute(q).fetchall())

    n_chats, done, failed = c.execute(
        "SELECT COUNT(*), COALESCE(SUM(backfill_done=1),0), COALESCE(SUM(backfill_done=2),0) "
        "FROM chats").fetchone()
    n_msg, first = c.execute("SELECT COUNT(*), MIN(date) FROM messages").fetchone()
    print(f"2. История: диалогов {n_chats}, загружено {done}, недоступно {failed}; сообщений {n_msg}; "
          f"самая ранняя дата {time.strftime('%Y-%m-%d', time.gmtime(first)) if first else '—'}")
    print("   по категориям:", pairs("SELECT category, COUNT(*) FROM chats GROUP BY 1"))
    print("   не загружено, причины:",
          pairs("SELECT value, COUNT(*) FROM kv WHERE key LIKE 'backfill_err:%' GROUP BY 1") or "нет")
    print("   каналы только с хвостом истории:",
          c.execute("SELECT COUNT(*) FROM chats WHERE full_history=0").fetchone()[0])
    print(f"3. Задержка последнего нового сообщения: {kv('live_lag')} с; "
          f"отметка сборщика {db.now() - int(kv('collector_heartbeat', '0'))} с назад")
    print("4. Ждут ответа:", pairs("SELECT status, COUNT(*) FROM items WHERE kind='waiting' GROUP BY 1"))
    print("   Обязательства:",
          pairs("SELECT kind||'/'||status, COUNT(*) FROM items WHERE kind!='waiting' GROUP BY 1"))
    print("5-6. Вызовы модели:",
          pairs("SELECT job||(CASE ok WHEN 1 THEN '' ELSE '!' END), COUNT(*) FROM llm_calls GROUP BY 1"),
          "| сводки:", {k: kv("ran:" + k) for k in ("morning", "evening")})
    print("7. Черновики:", pairs("SELECT status, COUNT(*) FROM drafts GROUP BY 1"),
          "| отправка:", db.get(c, "sending"))
    print("8. Здоровье:", kv("health_state", "") or "ок", "| копия базы:", kv("last_backup"))
    print("9. Чтение не меняет «непрочитано» (счётчики до и после):", kv("readonly_check"))
    journal = sys.stdin.read()
    sample = [r[0] for r in c.execute("SELECT text FROM messages WHERE length(text)>=25 "
                                      "ORDER BY random() LIMIT 400")]
    leaks = sum(1 for t in sample if t[:25] in journal)
    tokens = len(re.findall(r"\d{6,12}:[A-Za-z0-9_-]{30,}|sk-ant-[A-Za-z0-9_-]{10,}", journal))
    print(f"10. Журнал: {len(journal.splitlines())} строк; совпадений с текстом {len(sample)} случайных "
          f"сообщений: {leaks}; похожих на токены: {tokens}")


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "collector":
        from . import collector
        collector.main()
    elif cmd == "bot":
        from . import bot
        bot.main()
    elif cmd in ("health", "backup", "setup", "accept"):
        globals()[cmd]()
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
