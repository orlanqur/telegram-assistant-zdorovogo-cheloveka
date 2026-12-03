#!/bin/sh
# Откат на предыдущий релиз: make rollback
set -eu
cd /opt/tg-assistant/releases
cur=$(basename "$(readlink /opt/tg-assistant/current)")
prev=$(ls -1 | grep -v "^$cur$" | tail -1)
[ -n "$prev" ] || { echo "предыдущего релиза нет"; exit 1; }
ln -sfn "/opt/tg-assistant/releases/$prev" /opt/tg-assistant/current
systemctl restart tga-collector tga-bot
echo "откат: $cur -> $prev"
