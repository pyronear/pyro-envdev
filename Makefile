# Makefile
# Build and run the local stack for Pyronear

help:
	@echo "Targets:"
	@echo "  init                Create .env from .env.test if missing"
	@echo "  build               Build local images in this repo"
	@echo "  build-external      Build images in sibling repos"
	@echo "  build-all           Build local and external images"
	@echo "  fetch-scenario      Download scenario images (SCENARIO=smoke-then-clear)"
	@echo "  run-backend         Start base services only"
	@echo "  run-camera          Start only the fake cameras, to work on pyro-engine"
	@echo "  run-engine-preprod  Fake alerts on the remote API of .env (DISTANT_API_URL)"
	@echo "  run-engine          Start base services plus engine profile"
	@echo "  run-tools-and-engine  Start base services plus tools and engine profiles"
	@echo "  run-tools           Start base services plus tools profile"
	@echo "  run                 Start base services plus front and tools profiles"
	@echo "  run-temporal        Same as run (front + tools) plus temporal model API"
	@echo "  stop-temporal       Stop only the temporal model API"
	@echo "  stop-engine         Stop only engine services (engine, pyro_camera_api, fake cameras)"
	@echo "  restart-engine      Restart engine services and replay the scenario from the start"
	@echo "  stop                Stop and remove all services and volumes"
	@echo "  ps                  Show compose status"
	@echo "  logs                Follow logs"
	@echo "  test                Run pytest"

# -------------------------------------------------------------------
# Init
# -------------------------------------------------------------------

init:
	@test -f .env || cp .env.test .env

# -------------------------------------------------------------------
# Build images in this repo
# -------------------------------------------------------------------

# The fake camera image embeds the default scenario, fetched first.
build: fetch-scenario
	docker build -f containers/init_script/Dockerfile -t pyronear/pyro-api-init:latest containers/init_script/
	docker build -f containers/notebooks/Dockerfile -t pyronear/notebooks:latest containers/notebooks/
	$(MAKE) fetch-scenario SCENARIO=smoke-then-clear
	docker build --build-context scenarios=data/scenarios -f containers/fake_camera/Dockerfile -t pyronear/fake-camera:latest containers/fake_camera/

# -------------------------------------------------------------------
# Build images from sibling repositories
# -------------------------------------------------------------------

build-external:
	cd ../pyro-api && make build
	cd ../pyro-engine && make build-lib
	cd ../pyro-engine && make build-app

build-all: build build-external

# -------------------------------------------------------------------
# Run targets
# -------------------------------------------------------------------

# Base services: db, rustfs, pyro_api, init_script
run-backend:
	docker compose up -d

# Fake camera scenarios: definitions are in data/scenarios/<name>/scenario.json,
# images come from the "scenarios" GitHub release.
SCENARIO ?= smoke-then-clear
SCENARIOS_URL = https://github.com/pyronear/pyro-envdev/releases/download/scenarios
# Downloads unless every camera of scenario.json already has frames.
fetch-scenario:
	@python3 -c "import glob, json, sys; d = 'data/scenarios/$(SCENARIO)'; \
		sys.exit(any(not glob.glob(f'{d}/{c}/*.jpg') for c in json.load(open(f'{d}/scenario.json'))['cameras']))" || \
		(curl -fsSL $(SCENARIOS_URL)/$(SCENARIO).zip -o /tmp/$(SCENARIO).zip && \
		unzip -oq /tmp/$(SCENARIO).zip -x '*/scenario.json' -d data/scenarios && rm /tmp/$(SCENARIO).zip)

# Fake cameras alone, for a pyro-engine running outside compose (see README)
run-camera: fetch-scenario
	docker compose up -d fakecam-1 fakecam-2

# Engine profile adds engine + pyro_camera_api + fake cameras
run-engine: fetch-scenario
	docker compose --profile engine up -d

# Fake alerts on a remote alert API: the fake cameras play the scenario in a
# loop as the cameras of data/credentials-preprod.template.json (org fake-cam
# on preprod). Tokens come from DISTANT_API_URL / DISTANT_ALERT_API_LOGIN /
# DISTANT_ALERT_API_PASSWORD in .env (an admin account). The local stack is
# not started. The URL is read once, so the tokens and the engine target the
# same API. To restart, run it again: restart-engine goes back to the local setup.
run-engine-preprod: fetch-scenario
	@url=$$(grep '^DISTANT_API_URL=' .env | cut -d= -f2- | tr -d "'\""); \
	test -n "$$url" || { echo "DISTANT_API_URL is not set in .env"; exit 1; }; \
	set -ex; \
	DISTANT_API_URL=$$url python3 scripts/preprod_credentials.py data/credentials-preprod.template.json data/credentials-preprod.json; \
	LOOP=true docker compose up -d --wait fakecam-1 fakecam-2; \
	ENGINE_API_URL=$$url CREDENTIALS_FILE=credentials-preprod.json \
		docker compose --profile engine up -d --no-deps pyro_camera_api engine

# Tools + engine (tools must be up first so the API is ready when engine starts)
run-tools-and-engine:
	$(MAKE) run-tools
	$(MAKE) run-engine

# Tools profile adds notebooks, db-ui
run-tools:
	docker compose --profile tools up -d

# Front profile adds frontend, here we also include tools
run:
	docker compose --profile front --profile tools up -d

# Same as `run` (front + tools) plus the temporal model API, with validation + auth enabled.
# Points pyro-api at the temporal service and shares a token with both.
# Override either: TEMPORAL_API_URL=... TEMPORAL_API_TOKEN=... make run-temporal
TEMPORAL_API_URL ?= http://temporal_model_api:8000
TEMPORAL_API_TOKEN ?= dev-temporal-token
run-temporal:
	TEMPORAL_API_URL=$(TEMPORAL_API_URL) TEMPORAL_API_TOKEN=$(TEMPORAL_API_TOKEN) docker compose --profile front --profile tools --profile temporal up -d

stop-temporal:
	docker compose --profile temporal stop temporal_model_api

stop-engine:
	docker compose --profile engine stop engine pyro_camera_api fakecam-1 fakecam-2

restart-engine: stop-engine
	docker compose --profile engine up -d fakecam-1 fakecam-2 pyro_camera_api engine --no-deps

stop:
	docker compose --profile front --profile engine --profile camera --profile tools --profile temporal down -v

ps:
	docker compose ps

logs:
	docker compose logs -f --tail=200

# -------------------------------------------------------------------
# Tests
# -------------------------------------------------------------------

test:
	pytest -s tests/*
