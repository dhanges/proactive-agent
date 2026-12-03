# CI runs these same targets, so `make check` passing locally means Job 1 passes.
PYTHON ?= $(shell [ -x .venv/bin/python ] && echo .venv/bin/python || echo python)
IMAGE  ?= proactive-agent:ci

.PHONY: install lint test test-integration check run docker-build docker-test sandbox-image bench bench-fake up down

install:
	$(PYTHON) -m pip install -r requirements-dev.txt

lint:
	$(PYTHON) -m ruff check .

test:
	$(PYTHON) -m pytest -q

# needs Neo4j, Postgres and Docker (e.g. `make up`); not part of check or CI
test-integration:
	$(PYTHON) -m pytest -q -m integration

check: lint test

run:
	$(PYTHON) -m uvicorn api:app --reload --port 8000

docker-build:
	docker build -t $(IMAGE) .

# unit tests inside the built image, with networking disabled
docker-test: docker-build
	docker run --rm --network none $(IMAGE) python -m pytest -q

# image the validator runs tests in (pinned pytest); needs network once
sandbox-image:
	$(PYTHON) -c "import sandbox; print(sandbox.ensure_image())"

# planted-issue bench; needs Neo4j, Postgres and Docker (e.g. `make up`)
bench:
	$(PYTHON) cli.py bench

# the same with the offline fake provider (what CI runs)
bench-fake:
	$(PYTHON) cli.py bench --fake

up:
	docker compose up --build -d

down:
	docker compose down
