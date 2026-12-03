#!/bin/sh
# Выполняется на сервере под root: install.sh <каталог с исходниками> <метка релиза>
set -eu
SRC=$1; STAMP=$2
APP=/opt/tg-assistant; DATA=/var/lib/tg-assistant; REL=$APP/releases/$STAMP

id tgassist >/dev/null 2>&1 || useradd --system --home-dir $DATA/home --shell /usr/sbin/nologin tgassist
install -d -o tgassist -g tgassist -m 700 $DATA $DATA/home $DATA/secrets $DATA/session $DATA/memory /var/backups/tg-assistant
install -d -m 755 $APP $APP/releases $REL
cp -r $SRC/tga $SRC/tests $SRC/requirements.txt $REL/
python3 -m venv $REL/venv
$REL/venv/bin/pip install -q --disable-pip-version-check -r $REL/requirements.txt
# тесты на серверном Python: провал останавливает установку до переключения релиза
if ! (cd $REL && BOT_TOKEN=1:test OWNER_ID=1 venv/bin/python -m unittest discover -s tests >$REL/tests.log 2>&1); then
  tail -30 $REL/tests.log; echo "тесты не прошли — релиз $STAMP не включён"; exit 1
fi
tail -3 $REL/tests.log

if [ ! -d $DATA/memory/.git ]; then
  runuser -u tgassist -- sh -c "cd $DATA/memory && git init -q && git config user.name tga && git config user.email tga@localhost \
    && printf '# Стиль ответов\n\n' > style.md && printf '# Правила\n\n' > rules.md && git add -A && git commit -qm init"
fi
if [ ! -x $DATA/home/.local/bin/claude ]; then   # официальный установщик Claude Code, в домашний каталог сервиса
  runuser -u tgassist -- env HOME=$DATA/home sh -c 'cd && curl -fsSL https://claude.ai/install.sh | bash >/dev/null 2>&1' || echo "claude не установился"
fi

install -m 644 $SRC/deploy/*.service $SRC/deploy/*.timer /etc/systemd/system/
install -m 755 $SRC/deploy/tga /usr/local/bin/tga
ln -sfn $REL $APP/current
systemctl daemon-reload
systemctl enable -q tga-collector tga-bot tga-health.timer tga-backup.timer
if [ -f $DATA/secrets/bot.env ]; then systemctl restart tga-bot; fi
systemctl restart tga-collector || true
systemctl start tga-health.timer tga-backup.timer
ls -1d $APP/releases/* | head -n -5 | xargs -r rm -rf
rm -rf "$SRC"
echo "релиз $STAMP установлен"
