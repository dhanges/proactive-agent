# CI runs these same targets, so `make check` passing locally means Job 1 passes.
PYTHON ?= $(shell [ -x .venv/bin/python ] && echo .venv/bin/python || echo python)
IMAGE  ?= proactive-agent:ci

.PHONY: install lint test check run docker-build docker-test up down

install:
	$(PYTHON) -m pip install -r requirements-dev.txt

lint:
	$(PYTHON) -m ruff check .

test:
	$(PYTHON) -m pytest -q

check: lint test

run:
	$(PYTHON) -m uvicorn api:app --reload --port 8000

docker-build:
	docker build -t $(IMAGE) .

# unit tests inside the built image, with networking disabled
docker-test: docker-build
	docker run --rm --network none $(IMAGE) python -m pytest -q

up:
	docker compose up --build -d

down:
	docker compose down
