# BBQ Cook. `make install` once, then `make run` / `make test`.
PY      ?= python3
VENV    ?= .venv
VPY     := $(VENV)/bin/python
PORT    ?= 8765
DATA    ?= data
comma   := ,

.PHONY: install run run-https test test-fast test-e2e test-e2e-ingress test-addon addon-lint addon-build soak sim-report fixtures cert docker

$(VPY):
	$(PY) -m venv $(VENV)
	$(VPY) -m pip install -q --upgrade pip

install: $(VPY)
	$(VPY) -m pip install -q -e '.[test]'
	$(VPY) -m playwright install chromium

run: $(VPY)
	$(VPY) -m bbq --host 0.0.0.0 --port $(PORT) --data $(DATA)

# HTTPS lets phones use wake lock, install the PWA and show notifications (see README).
# Optional: make cert IP=192.168.1.50 to put the server's LAN IP in the certificate.
run-https: certs/cert.pem
	$(VPY) -m bbq --host 0.0.0.0 --port 8443 --data $(DATA) --ssl-cert certs/cert.pem --ssl-key certs/key.pem

cert: certs/cert.pem
certs/cert.pem:
	mkdir -p certs
	openssl req -x509 -newkey rsa:2048 -nodes -days 3650 -keyout certs/key.pem -out certs/cert.pem \
	  -subj "/CN=bbq-cook.local" \
	  -addext "subjectAltName=DNS:bbq-cook.local,DNS:localhost,IP:127.0.0.1$(if $(IP),$(comma)IP:$(IP),)"

# Everything except the 30-minute real-time soak: unit, simulation, replay, API,
# adapters (mock HA / MQTT), restart + crash resume, 14 h fast soak, browser E2E.
# (Two pytest processes: Playwright's sync API keeps an event loop running for the
#  session, which would break the asyncio adapter tests if they shared a process.)
# Also: add-on mode against a mock Supervisor, MQTT discovery against a real Mosquitto
# (Docker; skipped without it), ingress path tests, and the browser E2E twice: direct and
# through an HA-ingress-like proxy with a random path prefix.
test: $(VPY)
	$(VPY) -m pytest -q -m "not slow and not e2e and not container"
	$(VPY) -m pytest -q -m e2e tests/e2e
	BBQ_E2E_INGRESS=1 $(VPY) -m pytest -q -m e2e tests/e2e

test-fast: $(VPY)
	$(VPY) -m pytest -q -m "not slow and not e2e and not container"

test-e2e: $(VPY)
	$(VPY) -m pytest -q -m e2e tests/e2e

test-e2e-ingress: $(VPY)
	BBQ_E2E_INGRESS=1 $(VPY) -m pytest -q -m e2e tests/e2e

# Home Assistant add-on: lint (HA add-on linter, hadolint, shellcheck), build the image,
# run it under docker stop / docker kill mid-cook. Needs Docker.
LINTER_REF ?= v2.21
addon-lint:
	@test -d .cache/addon-linter || git clone -q --depth 1 --branch $(LINTER_REF) https://github.com/frenck/action-addon-linter.git .cache/addon-linter
	docker build -q -t addon-linter:$(LINTER_REF) .cache/addon-linter/src
	docker run --rm -e INPUT_PATH=/repo/bbq_cook -e INPUT_COMMUNITY=false -v $(CURDIR):/repo:ro addon-linter:$(LINTER_REF)
	docker run --rm -i hadolint/hadolint:latest hadolint --ignore DL3018 - < bbq_cook/Dockerfile
	docker run --rm -v $(CURDIR)/bbq_cook:/mnt:ro koalaman/shellcheck:stable /mnt/run.sh
	@echo "add-on lint: OK"

addon-build:
	docker build -t local/bbq_cook:test bbq_cook

test-addon: $(VPY) addon-lint addon-build
	$(VPY) -m pytest -q -s -m container tests/test_addon_container.py

# Real-time soak (default 30 min; SOAK_MINUTES=… to change)
soak: $(VPY)
	SOAK_MINUTES=$${SOAK_MINUTES:-30} $(VPY) -m pytest -q -s -m slow tests/test_restart_soak.py

sim-report: $(VPY)
	$(VPY) scripts/sim_report.py > docs/SIM_RESULTS.md

fixtures: $(VPY)
	$(VPY) scripts/make_fixtures.py

docker:
	docker compose up --build
