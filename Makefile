.PHONY: bootstrap check check-static test ci-check rollback-check

JUNIT_XML ?=

# SQLite-heavy fixtures spend most of their time syncing temporary files.
# Give pytest a private directory only on hosts with enough shared memory.
define run_tests
@set -e; \
if [ -w /dev/shm ] && df -Pk /dev/shm | awk 'NR == 2 { ok = $$4 >= 65536 } END { exit !ok }' && \
    tmp=$$(mktemp -d /dev/shm/signal-briefs.XXXXXXXX); then \
    trap 'rm -rf -- "$$tmp"' EXIT; \
    set -- --basetemp="$$tmp/tests"; \
fi; \
uv run --locked pytest $(1) "$$@"
endef

bootstrap:
	uv sync --locked

check: bootstrap
	$(MAKE) -j2 check-static test
	git diff --check

check-static:
	@if test -f .public-source.toml; then uv run --locked python scripts/check-public-source.py; fi
	uv lock --check
	uv run --locked ruff check src tests scripts
	uv run --locked ruff format --check src tests scripts
	uv run --locked mypy src
	uv run --locked python scripts/check-boundaries.py

test:
	$(call run_tests,-m 'not live' -q $(if $(JUNIT_XML),--junitxml=$(JUNIT_XML)))

ci-check:
	mkdir -p reports/junit
	$(MAKE) check JUNIT_XML=reports/junit/check.xml
	test -s reports/junit/check.xml

rollback-check:
	uv run --locked python scripts/rollback-check.py
