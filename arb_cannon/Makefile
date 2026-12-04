SHELL := /bin/bash
.DEFAULT_GOAL := help

UV ?= /opt/homebrew/bin/uv
PYTHON_BIN ?= 3.14
VENV_DIR := .venv
PYTHON := $(VENV_DIR)/bin/python
PYTEST := $(VENV_DIR)/bin/pytest
UVICORN := $(VENV_DIR)/bin/uvicorn

HOST ?= 127.0.0.1
PORT ?= 8088
ARB_CANNON_DB_PATH ?= data/arb_cannon.db
ARB_CANNON_SEED_DEALS_PATH ?= config/seed_control_deals_2026.yaml
SEC_USER_AGENT ?= ArbCannonMonitor arb_research@example.com
PYTEST_ARGS ?= -q
UVICORN_ARGS ?=

.PHONY: help venv install check-port init-db test seed serve

help:
	@echo "Arb Cannon v2.0 Targets:"
	@echo "  make venv        Create Python 3.14 .venv via uv and install editable package"
	@echo "  make init-db     Initialize SQLite WAL schema at $(ARB_CANNON_DB_PATH)"
	@echo "  make test        Run pytest suite (PYTEST_ARGS='$(PYTEST_ARGS)')"
	@echo "  make seed        Populate SQLite WAL from config/seed_control_deals_2026.yaml"
	@echo "  make serve       Start FastAPI terminal strictly on http://$(HOST):$(PORT)"
	@echo "  make check-port  Verify $(HOST):$(PORT) is free before serving"

venv:
	$(UV) venv --clear --python "$(PYTHON_BIN)" --seed "$(VENV_DIR)"
	$(UV) pip install --python "$(PYTHON)" -e .

install: venv

check-port:
	@if lsof -nP -iTCP:$(PORT) -sTCP:LISTEN >/dev/null 2>&1; then \
		echo "ERROR: $(HOST):$(PORT) is already in use:" >&2; \
		lsof -nP -iTCP:$(PORT) -sTCP:LISTEN >&2; \
		exit 1; \
	fi

init-db:
	mkdir -p data
	ARB_CANNON_DB_PATH="$(ARB_CANNON_DB_PATH)" \
	$(PYTHON) -m arb_cannon.db

test:
	mkdir -p data
	ARB_CANNON_DB_PATH="$(ARB_CANNON_DB_PATH)" \
	SEC_USER_AGENT="$(SEC_USER_AGENT)" \
	$(PYTEST) $(PYTEST_ARGS)

seed: init-db
	mkdir -p "$$(dirname "$(ARB_CANNON_DB_PATH)")"
	ARB_CANNON_DB_PATH="$(ARB_CANNON_DB_PATH)" \
	ARB_CANNON_SEED_DEALS_PATH="$(ARB_CANNON_SEED_DEALS_PATH)" \
	SEC_USER_AGENT="$(SEC_USER_AGENT)" \
	$(PYTHON) -m arb_cannon.engine.ledger_backtest --seed

serve: check-port
	mkdir -p data
	ARB_CANNON_DB_PATH="$(ARB_CANNON_DB_PATH)" \
	SEC_USER_AGENT="$(SEC_USER_AGENT)" \
	ARB_CANNON_HOST="$(HOST)" \
	ARB_CANNON_PORT="$(PORT)" \
	$(UVICORN) arb_cannon.web.app:app --host $(HOST) --port $(PORT) $(UVICORN_ARGS)
