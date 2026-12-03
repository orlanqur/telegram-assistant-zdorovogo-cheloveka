# Свой сервер: SSH-алиас в local.mk (в git не попадает), например: HOST = my-server
-include local.mk
HOST ?= tga-server

test:
	.venv/bin/python -m unittest discover -s tests

deploy: test
	TGA_HOST=$(HOST) sh deploy/deploy.sh

rollback:
	ssh $(HOST) 'sudo sh -s' < deploy/rollback.sh

# Вход в Telegram и Claude. Коды и пароли вводишь сам, в терминале.
login:
	ssh -t $(HOST) 'sudo -u tgassist -H tga setup && sudo systemctl restart tga-collector tga-bot'

status:
	ssh $(HOST) 'systemctl is-active tga-collector tga-bot tga-health.timer tga-backup.timer; readlink /opt/tg-assistant/current'

logs:
	ssh $(HOST) 'sudo journalctl -u tga-collector -u tga-bot -n 80 --no-pager -o short-iso'

# Приёмка: состояние по пунктам. Только читает, текст переписки не выводит.
accept:
	@ssh $(HOST) 'U="tga-collector tga-bot tga-health.timer tga-backup.timer"; echo "1. Сервисы: $$(systemctl is-active $$U | xargs) | автозапуск: $$(systemctl is-enabled $$U | xargs)"; sudo journalctl -u tga-collector -u tga-bot -u tga-health -u tga-backup --no-pager -o cat | sudo -u tgassist -H tga accept'
	@echo "10. git: отслеживаемых файлов с секретами, сессией или базой: $$(git ls-files | grep -E -c '\.env$$|\.session|\.sqlite|secrets/')"

.PHONY: test deploy rollback login status logs accept
