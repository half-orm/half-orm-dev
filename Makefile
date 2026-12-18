# Check that we're on the main branch
.PHONY: check-main-branch
check-main-branch:
	@CURRENT_BRANCH=$$(git rev-parse --abbrev-ref HEAD); \
	if [ "$$CURRENT_BRANCH" != "main" ]; then \
		echo "Error: Not on main branch (currently on $$CURRENT_BRANCH)"; \
		echo "Please switch to main branch: git checkout main"; \
		exit 1; \
	fi

# Check that the repository is clean (no uncommitted changes)
.PHONY: check-repo-clean
check-repo-clean:
	@if [ -n "$$(git status --porcelain)" ]; then \
		echo "Error: Repository has uncommitted changes:"; \
		git status --short; \
		echo ""; \
		echo "Please commit or stash your changes before building/deploying."; \
		exit 1; \
	fi

.PHONY: clean_build
clean_build:
	rm -rf dist

# Every test, e2e included, in parallel (pytest-xdist: each e2e test has its
# own database and origin). pytest.ini leaves tests/e2e/ out of a plain
# `pytest`: addopts is replaced here to bring it in. PostgreSQL is reached
# with libpq's defaults and PGHOST/PGPORT.
.PHONY: test
test:
	@echo "Installing this working tree (the e2e tests drive the installed CLI)..."
	python -m pip install -q -r requirements-dev.txt -e .
	@echo "Running all tests (unit, integration, e2e) in parallel..."
	pytest -x -n auto -o addopts="--tb=short --strict-markers" tests
	@echo "✓ All tests passed"

# Check that a compatible half-orm release exists on PyPI
.PHONY: check-half-orm-release
check-half-orm-release:
	@echo "Checking half-orm PyPI release compatibility..."
	@python scripts/check_half_orm_release.py

.PHONY: build
build: check-main-branch check-half-orm-release check-repo-clean test dist

# The package alone, without the tests: `make publish` uploads the commit
# `make release` tested.
.PHONY: dist
dist: check-main-branch check-half-orm-release check-repo-clean clean_build
	@echo "Building package..."
	python -m build

# HEAD must be the commit `make release` tagged: what is uploaded is what the
# tag names, and nothing else.
.PHONY: check-publish-ready
check-publish-ready:
	@VERSION=$$(cat half_orm_dev/version.txt | tr -d '[:space:]'); \
	if [ "$$(git tag --points-at HEAD | grep -Fx "$$VERSION")" != "$$VERSION" ]; then \
		echo "Error: HEAD is not tagged $$VERSION. Run 'make release' first."; \
		exit 1; \
	fi; \
	echo "✓ HEAD is tagged $$VERSION"

# The release must be on GitHub before it is uploaded: a release whose commit
# or tag is not there is a release nobody can find the source of. Checked on
# GitHub itself, whatever the remotes of this clone are: the tag names HEAD,
# and HEAD is on main.
GITHUB_URL := https://github.com/half-orm/half-orm-dev.git

.PHONY: check-release-pushed
check-release-pushed:
	@VERSION=$$(cat half_orm_dev/version.txt | tr -d '[:space:]'); \
	HEAD_SHA=$$(git rev-parse HEAD); \
	TAG_SHA=$$(git ls-remote $(GITHUB_URL) "refs/tags/$$VERSION" "refs/tags/$$VERSION^{}" | tail -n 1 | cut -f 1); \
	if [ -z "$$TAG_SHA" ]; then \
		echo "Error: tag $$VERSION is not on GitHub. Push it: git push <github remote> refs/tags/$$VERSION"; \
		exit 1; \
	fi; \
	if [ "$$TAG_SHA" != "$$HEAD_SHA" ]; then \
		echo "Error: tag $$VERSION on GitHub is $$TAG_SHA, not HEAD ($$HEAD_SHA)."; \
		exit 1; \
	fi; \
	if ! git fetch -q $(GITHUB_URL) main || ! git merge-base --is-ancestor HEAD FETCH_HEAD; then \
		echo "Error: HEAD is not on main on GitHub. Push it: git push <github remote> main"; \
		exit 1; \
	fi; \
	echo "✓ $$VERSION is on GitHub (tag and main)"

.PHONY: publish
publish: check-publish-ready check-release-pushed dist
	@echo "Publishing to PyPI..."
	twine upload -r half-orm-dev dist/*

# Bump version, verify half-orm compatibility, run every test (e2e included)
# with the new version installed, then commit and tag. The tests run before
# the commit: a test can depend on the version itself (the breaking-changes
# notes shown by a migration to it), and a failure leaves nothing to undo.
# half-orm follows Semantic Versioning: the dependency is half-orm>=MIN,<MAJOR+1
# and half_orm_dev's major version must be MAJOR. Both, and that the new
# version moves forward, are checked by scripts/check_half_orm_release.py
# before anything is written.
.PHONY: release
release: check-main-branch check-repo-clean
	@CURRENT=$$(cat half_orm_dev/version.txt | tr -d '[:space:]'); \
	echo "Current half-orm-dev version: $$CURRENT"; \
	CURRENT_MIN=$$(grep -oP '(?<=half-orm>=)[^,<"]+' pyproject.toml); \
	printf "Minimum half-orm version required [$$CURRENT_MIN]: "; \
	read MIN_HALF_ORM; \
	if [ -z "$$MIN_HALF_ORM" ]; then MIN_HALF_ORM="$$CURRENT_MIN"; fi; \
	if [ -z "$$MIN_HALF_ORM" ]; then echo "Aborted."; exit 1; fi; \
	printf "New half-orm-dev version: "; \
	read NEW_VERSION; \
	if [ -z "$$NEW_VERSION" ]; then echo "Aborted."; exit 1; fi; \
	echo "Checking half-orm PyPI release compatibility..."; \
	if ! python scripts/check_half_orm_release.py --min-half-orm "$$MIN_HALF_ORM" --dev-version "$$NEW_VERSION"; then \
		git checkout requirements.txt pyproject.toml codemeta.json; \
		echo "Nothing released."; \
		exit 1; \
	fi; \
	echo "$$NEW_VERSION" > half_orm_dev/version.txt; \
	if ! $(MAKE) test; then \
		git checkout half_orm_dev/version.txt requirements.txt pyproject.toml codemeta.json; \
		python -m pip install -q -e .; \
		echo "Tests failed with $$NEW_VERSION: nothing released."; \
		exit 1; \
	fi; \
	git add half_orm_dev/version.txt requirements.txt pyproject.toml codemeta.json; \
	git commit -m "[release] $$NEW_VERSION"; \
	git tag "$$NEW_VERSION"; \
	echo "✓ Tested, committed and tagged $$NEW_VERSION"; \
	echo "Push main and the tag to GitHub, then run 'make publish'."

# Drop the PostgreSQL databases left behind by interrupted e2e runs
.PHONY: clean-e2e
clean-e2e:
	@python scripts/drop-stale-e2e-databases.py

# Documentation site (mkdocs.yml). The package is installed too: the command
# reference is generated from it. `docs` builds with --strict, as the docs
# workflow does, into site/.
.PHONY: docs-deps
docs-deps:
	python -m pip install -q -r docs/requirements.txt -e .

.PHONY: docs
docs: docs-deps
	mkdocs build --strict

.PHONY: docs-serve
docs-serve: docs-deps
	mkdocs serve

# Figures of the documentation: LaTeX sources in figures/, SVG in docs/assets/
# (committed, so that building the site needs no LaTeX). Text is converted to
# paths: the SVG depends on no font.
FIGURES := $(patsubst figures/%.tex,docs/assets/%.svg,$(wildcard figures/*.tex))

.PHONY: figures
figures: $(FIGURES)

docs/assets/%.svg: figures/%.tex
	@mkdir -p build/figures docs/assets
	latex -interaction=nonstopmode -halt-on-error -output-directory=build/figures $< >/dev/null
	dvisvgm --no-fonts --exact-bbox -o $@ build/figures/$*.dvi
