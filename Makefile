.PHONY: bootstrap check test ci-check rollback-check

JUNIT_XML ?=

bootstrap:
	uv sync --locked

check:
	@if test -f .public-source.toml; then uv run --locked python scripts/check-public-source.py; fi
	uv lock --check
	uv run --locked ruff check src tests scripts
	uv run --locked ruff format --check src tests scripts
	uv run --locked mypy src
	uv run --locked python scripts/check-boundaries.py
	uv run --locked pytest -m 'not live' -q $(if $(JUNIT_XML),--junitxml=$(JUNIT_XML))
	git diff --check

test:
	uv run --locked pytest -m 'not live' -q

ci-check: bootstrap
	mkdir -p reports/junit
	$(MAKE) check JUNIT_XML=reports/junit/check.xml
	test -s reports/junit/check.xml

rollback-check:
	uv run --locked python scripts/rollback-check.py
