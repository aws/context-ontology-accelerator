PYTHON ?= .venv/bin/python

.PHONY: test-unit test-integ lint format format-check type-check build
test-unit:
	$(PYTHON) -m pytest tests/unit -q
test-integ:
	$(PYTHON) -m pytest tests/integ -q
lint:
	$(PYTHON) -m ruff check src tests
format:
	$(PYTHON) -m ruff format src tests
format-check:
	$(PYTHON) -m ruff format --check src tests
type-check:
	$(PYTHON) -m mypy --strict src
build:
	$(PYTHON) -m build --wheel --no-isolation
