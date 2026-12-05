# Common actions for steely. Run `make` to list them.
# Override the hosts like deploy.sh: make deploy PI=pi@otherhost, make web WEB=otherhost
PI  ?= pi@steely.local
WEB ?= rpi6
export PI WEB

.PHONY: help deploy setup web check logs status ssh restart update reboot shot

help: ## list the targets
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  make %-8s %s\n", $$1, $$2}'

deploy: check ## sync pi-dash/ and pi-setup/ to the Pi and restart the dashboard
	./deploy.sh

setup: check ## sync, then run pi-setup/setup.sh on the Pi (needs writable mode)
	./deploy.sh --setup

web: ## publish web/steely-wifi.html to the web server (WEB, default rpi6)
	./deploy.sh --web

check: ## syntax-check the Python and shell scripts here, before they go to the Pi
	@python3 -c 'import ast, sys; [ast.parse(open(f).read(), f) for f in sys.argv[1:]]' \
		pi-dash/dash.py pi-dash/wifiprov.py pi-setup/make-panel-bin.py
	@sh -n deploy.sh && sh -n pi-setup/setup.sh && bash -n pi-setup/pictl
	@echo "syntax ok"

logs: ## follow the dashboard's log
	ssh $(PI) journalctl -u pi-dash -f -n 50

status: ## read-only mode, memory, services and network (pictl status)
	ssh $(PI) pictl status

ssh: ## open a shell on the Pi
	ssh $(PI)

restart: ## restart the dashboard
	ssh $(PI) 'sudo systemctl restart pi-dash && systemctl is-active pi-dash'

update: ## apt upgrade onto the SD card (pictl update); reboot afterwards
	ssh -t $(PI) sudo pictl update

reboot: ## reboot the Pi and wait until it is back
	-ssh $(PI) sudo systemctl reboot
	@sleep 15; until ssh -o ConnectTimeout=4 -o BatchMode=yes $(PI) true 2>/dev/null; do sleep 3; done
	@ssh $(PI) 'echo "back, up $$(cut -d" " -f1 /proc/uptime) s"'

shot: ## save what the panel shows now to shot.png (needs Pillow here)
	ssh $(PI) 'sudo head -c 153600 /dev/fb1' | python3 -c 'import sys; from PIL import Image; \
		Image.frombytes("RGB", (320, 240), sys.stdin.buffer.read(), "raw", "BGR;16").save("shot.png")'
	@echo "saved shot.png"
