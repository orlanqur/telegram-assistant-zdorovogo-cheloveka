#!/bin/sh
# Деплой с Мака одной командой: make deploy
set -eu
HOST=${TGA_HOST:-tga-server}
STAMP=$(date -u +%Y%m%d-%H%M%S)
cd "$(dirname "$0")/.."
rsync -a --delete --exclude __pycache__ tga tests requirements.txt deploy "$HOST:/tmp/tga-$STAMP/"
ssh "$HOST" "sudo sh /tmp/tga-$STAMP/deploy/install.sh /tmp/tga-$STAMP $STAMP"
