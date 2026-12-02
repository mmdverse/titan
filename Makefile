.PHONY: install test lint format typecheck migrate api worker scan clean

install:
	python -m venv .venv
	.venv/bin/pip install -e '.[dev]'

test:
	.venv/bin/pytest -q

lint:
	.venv/bin/ruff check src tests

format:
	.venv/bin/ruff format src tests

typecheck:
	.venv/bin/mypy src

migrate:
	.venv/bin/alembic upgrade head

api:
	.venv/bin/uvicorn titan.main:app --host 0.0.0.0 --port 8000 --reload

worker:
	.venv/bin/python -m titan.cli worker

scan:
	.venv/bin/python -m titan.cli scan

clean:
	rm -rf .pytest_cache .mypy_cache .ruff_cache
	find src tests migrations -type d -name __pycache__ -prune -exec rm -rf {} +
