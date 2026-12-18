# PDF Forensic Diff Studio: setup and run tasks.
#
#   make setup   install backend (venv) and frontend (npm) dependencies
#   make dev     run backend (port 8000) and frontend (port 5173) together
#   make help    list every target
#
# Works on Windows (PowerShell, cmd or Git Bash) and macOS/Linux.
# Requires GNU make, Python 3.10+ and Node.js 18+.

BACKEND  := backend
FRONTEND := frontend
HOST     ?= 127.0.0.1
PORT     ?= 8000

ifeq ($(OS),Windows_NT)
  # Force cmd.exe so recipes behave the same whether make is started from
  # PowerShell, cmd or Git Bash.
  SHELL       := cmd.exe
  .SHELLFLAGS := /c
  PYTHON      ?= python
  VENV_PY     := .venv\Scripts\python.exe
  BLANK       := echo.
else
  PYTHON      ?= python3
  VENV_PY     := .venv/bin/python
  BLANK       := echo
endif

# Stamp files: dependencies are reinstalled only when the manifests change.
BACKEND_STAMP  := $(BACKEND)/.venv/.installed
FRONTEND_STAMP := $(FRONTEND)/node_modules/.installed

.DEFAULT_GOAL := help
.PHONY: help setup install backend-setup frontend-setup samples dev \
        run-backend run-frontend build start test typecheck check \
        clean clean-data distclean

help:
	@echo PDF Forensic Diff Studio
	@$(BLANK)
	@echo   make setup          Install backend and frontend dependencies
	@echo   make dev            Run backend and frontend dev servers together
	@echo   make run-backend    Run only the API server with auto-reload
	@echo   make run-frontend   Run only the Vite dev server on port 5173
	@echo   make samples        Generate demo PDFs in backend/samples
	@echo   make build          Build the frontend into frontend/dist
	@echo   make start          Build, then serve API and UI from one server
	@echo   make test           Run the backend test suite
	@echo   make typecheck      Type-check the frontend
	@echo   make check          Run tests and type check
	@echo   make clean          Remove caches, build output and job data
	@echo   make distclean      clean, plus the venv and node_modules
	@$(BLANK)
	@echo   Options: HOST=127.0.0.1 PORT=8000 PYTHON=python

# ---------------------------------------------------------------- setup

setup install: backend-setup frontend-setup
	@echo Setup complete. Run "make dev" and open http://localhost:5173

backend-setup: $(BACKEND_STAMP)

$(BACKEND_STAMP): $(BACKEND)/requirements.txt
	cd $(BACKEND) && $(PYTHON) -m venv .venv
	cd $(BACKEND) && $(VENV_PY) -m pip install --upgrade pip
	cd $(BACKEND) && $(VENV_PY) -m pip install -r requirements.txt
	cd $(BACKEND) && $(VENV_PY) -c "open('.venv/.installed', 'w').close()"

frontend-setup: $(FRONTEND_STAMP)

$(FRONTEND_STAMP): $(FRONTEND)/package.json
	cd $(FRONTEND) && npm install
	cd $(FRONTEND) && node -e "require('fs').writeFileSync('node_modules/.installed', '')"

samples: backend-setup
	cd $(BACKEND) && $(VENV_PY) scripts/make_samples.py

# ---------------------------------------------------------------- run

# Both servers run in parallel; Ctrl+C stops them.
dev: backend-setup frontend-setup
	@echo Backend: http://$(HOST):$(PORT)   Frontend: http://localhost:5173
	@$(MAKE) --no-print-directory -j2 run-backend run-frontend

run-backend: backend-setup
	cd $(BACKEND) && $(VENV_PY) -m uvicorn app.main:app --reload --host $(HOST) --port $(PORT)

run-frontend: frontend-setup
	cd $(FRONTEND) && npm run dev

build: frontend-setup
	cd $(FRONTEND) && npm run build

# Production-style: the backend serves the built UI at http://HOST:PORT
start: backend-setup build
	cd $(BACKEND) && $(VENV_PY) -m uvicorn app.main:app --host $(HOST) --port $(PORT)

# ---------------------------------------------------------------- quality

test: backend-setup
	cd $(BACKEND) && $(VENV_PY) -m pytest

typecheck: frontend-setup
	cd $(FRONTEND) && npm run typecheck

check: test typecheck

# ---------------------------------------------------------------- cleanup

# Removes caches and build output; uses Python so it works on every OS.
clean:
	$(PYTHON) -c "import pathlib, shutil; [shutil.rmtree(p, ignore_errors=True) for p in [*pathlib.Path('$(BACKEND)').rglob('__pycache__'), pathlib.Path('$(BACKEND)/.pytest_cache'), pathlib.Path('$(FRONTEND)/dist'), pathlib.Path('$(BACKEND)/data')] if '.venv' not in p.parts]"

clean-data:
	$(PYTHON) -c "import shutil; shutil.rmtree('$(BACKEND)/data', ignore_errors=True)"

distclean: clean
	$(PYTHON) -c "import shutil; [shutil.rmtree(p, ignore_errors=True) for p in ['$(BACKEND)/.venv', '$(FRONTEND)/node_modules']]"
