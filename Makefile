# Short commands for everyday work. Run `make` to list them.
# The backend commands run in backend/, with the exact tool versions in
# backend/uv.lock. The web-* commands run in frontend/, with the exact package
# versions in frontend/package-lock.json.

BACKEND := backend
FRONTEND := frontend
RUN := cd $(BACKEND) && uv run
NPM := npm --prefix $(FRONTEND)
# How many times `make evaluate` asks each question, 1 to 5: make evaluate TRIALS=3
TRIALS ?= 1
# Where `make evaluate` saves its report, from backend/. Give a second run its own
# file to compare the two: make evaluate EVAL_OUTPUT=../artifacts/before.json
EVAL_OUTPUT ?= ../artifacts/answer-eval.json

.DEFAULT_GOAL := help
.PHONY: help setup format lint typecheck jpl test test-postgres security check run docker smoke clean \
	web-setup web-check web-dev web-e2e up compose-smoke safety-harness evaluate demo

help: ## List the commands
	@grep -E '^[a-z0-9-]+:.*## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*## "} {printf "  make %-14s %s\n", $$1, $$2}'

setup: ## Install the backend's locked tools and packages, and the git hooks
	cd $(BACKEND) && uv sync --locked --all-groups
	$(RUN) pre-commit install

format: ## Fix formatting and the lint problems that can be fixed automatically
	$(RUN) ruff check --fix .
	$(RUN) ruff format .

lint: ## Ruff: lint, then check the formatting
	$(RUN) ruff check .
	$(RUN) ruff format --check .

typecheck: ## mypy (strict) and basedpyright
	$(RUN) mypy
	$(RUN) basedpyright

jpl: ## The NASA/JPL Power of Ten checker
	$(RUN) python -m tools.power_of_ten app tools

test: ## The tests, with the 95% branch-coverage gate
	$(RUN) pytest --cov --cov-report=term-missing

test-postgres: ## The tests with a real Postgres server, which this starts and stops (needs Docker)
	eval "$$(scripts/test-postgres.sh start)" && (cd $(BACKEND) && uv run pytest -m postgres); \
		status=$$?; scripts/test-postgres.sh stop; exit $$status

security: ## Known vulnerabilities in the locked dependencies (needs internet access)
	cd $(BACKEND) && uv export --locked --no-emit-project --all-groups --format requirements-txt --quiet \
		| uv run pip-audit --strict --require-hashes --disable-pip --progress-spinner off -r /dev/stdin

check: lint typecheck jpl test ## Every check that CI runs on the backend code

safety-harness: ## Exercise enforced guardrails with adversarial replies; no API key or spend
	$(RUN) python -m evals.safety_harness --output ../artifacts/safety-harness.json

evaluate: ## Grade the agent's answers to the evaluation set (needs an API key; spends tokens)
	$(RUN) python -m evals.answer_eval --trials $(TRIALS) --output $(EVAL_OUTPUT)

demo: ## Record the demo GIF with the real model: artifacts/demo/ (needs an API key; spends tokens)
	$(NPM) run build
	scripts/record-demo.sh

run: ## Start the development server on http://localhost:8000
	$(RUN) uvicorn app.main:app --reload

docker: ## Build the container image
	docker build -t ai-data-analyst $(BACKEND)

smoke: ## Smoke-test the image from `make docker` (Docker must be running)
	scripts/smoke-test.sh ai-data-analyst

web-setup: ## Install the web UI's locked packages
	$(NPM) ci

web-check: ## Check the web UI's formatting, lint, types and unit tests
	$(NPM) run check

web-dev: ## Start the web UI on http://localhost:3000 (start the API with `make run`)
	$(NPM) run dev

web-e2e: ## Build the web UI and run the browser tests (needs `npx playwright install chromium`)
	$(NPM) run build
	$(NPM) run test:e2e

up: ## Start the whole app with Docker Compose on http://localhost:3000
	docker compose up --build

compose-smoke: ## Build both images, start them with Compose, and use the app
	scripts/compose-smoke-test.sh

clean: ## Delete caches and coverage reports
	cd $(BACKEND) && rm -rf .coverage coverage.xml htmlcov .mypy_cache .pytest_cache .ruff_cache
	cd $(FRONTEND) && rm -rf coverage test-results playwright-report
