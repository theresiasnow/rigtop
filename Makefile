# Shortcuts for rigtop. `make check` runs what CI runs: lint, format check, tests.
# If `uv run` fails because the exe is locked (app running): make test UV="uv run --no-sync"
UV ?= uv run

.DEFAULT_GOAL := help
.PHONY: help install run test lint format check

help:
	@echo "make install   install dependencies (uv)"
	@echo "make run       start rigtop"
	@echo "make test      run the tests"
	@echo "make lint      ruff check + format check (as CI)"
	@echo "make format    apply ruff formatting"
	@echo "make check     lint + test (run before pushing)"

install:
	uv sync

run:
	$(UV) rigtop

test:
	$(UV) pytest tests/

lint:
	$(UV) ruff check rigtop/
	$(UV) ruff format --check rigtop/

format:
	$(UV) ruff format rigtop/

check: lint test
