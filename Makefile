# =============================================================================
# mi-exporter — Python Makefile (R07 build-system interface, APP_CLASS=server).
#
# CI binds to this interface (`make <target>`) instead of raw language commands,
# so it stays identical across CI providers. Parameterized by APP_CLASS.
#
# Interface targets:
#   make build                 uv build -> dist/ (sdist + wheel)
#   make container-image       build the image (deps+build inside the Dockerfile —
#                              documented C06/N55 owner exception); push=true to
#                              build + push (needs IMAGE + registry credentials)
#   make test                  pytest + coverage >= 95% gate + pytest-xdist
#   make lint                  ruff, mypy, bandit, uv audit, import-linter
#   make mutation              mutmut hard gate (no surviving mutants)
#
# gitleaks (secret scan, C03) stays a DEDICATED CI job, not in this interface
# (R07/N31). The conditional linters (hadolint/checkmake/markdownlint) run as
# dedicated CI jobs, gated on the matching file type.
# =============================================================================

APP_CLASS ?= server

# For IMAGE_TAGS (comma-separated) handling in the container-image target.
comma := ,
empty :=
space := $(empty) $(empty)

# Container image ref (server class). In CI this is supplied via variables.
IMAGE ?= ghcr.io/teran/mi-exporter

# `make container-image push=true` -> add --push (needs IMAGE + registry creds).
PUSH ?= false

PLATFORMS ?= linux/amd64,linux/arm64

.PHONY: all build container-image test lint mutation fmt clean

## Default target — build the project.
all: build

## Build the project into dist/ (sdist + wheel).
build:
	uv build

## Build the container image from the Dockerfile (deps+build inside, documented
## C06/N55 exception). `make container-image push=true` also pushes.
## Honors IMAGE_TAGS (comma-separated list of tag suffixes, e.g. from CI);
## each is prefixed with $(IMAGE). When unset, tags the single IMAGE ref.
container-image:
	@if [ "$(PUSH)" = "true" ]; then \
		tags="$(subst $(comma),$(space),$(IMAGE_TAGS))"; \
		if [ -z "$$tags" ]; then tags="$(IMAGE)"; \
			for tag in $$tags; do echo ">> docker buildx build --push $$tag"; docker buildx build --push --platform $(PLATFORMS) -t "$$tag" .; done; \
		else \
			for tag in $$tags; do echo ">> docker buildx build --push $(IMAGE):$$tag"; docker buildx build --push --platform $(PLATFORMS) -t "$(IMAGE):$$tag" .; done; \
		fi; \
	else \
		echo ">> docker buildx build --load $(IMAGE)"; \
		docker buildx build --load --platform $(PLATFORMS) -t "$(IMAGE)" .; \
	fi

## Unit tests + coverage >= 95% gate (C01/C04PY), pytest-xdist.
test:
	pytest --cov --cov-fail-under=95 -n auto

## Language linters (C03PY-C07PY): ruff, mypy, bandit, uv audit, import-linter.
## Findings must be FIXED, not suppressed (S05). The conditional linters
## (hadolint/checkmake/markdownlint) are dedicated CI jobs, not part of this
## target.
lint:
	@echo ">> ruff format --check"
	ruff format --check .
	@echo ">> ruff check"
	ruff check .
	@echo ">> mypy"
	mypy
	@echo ">> bandit"
	bandit -q -r src -c pyproject.toml
	@echo ">> uv audit"
	uv audit
	@echo ">> import-linter"
	lint-imports

## Mutation testing gate via mutmut (C08PY). Hard gate: no surviving mutants.
mutation:
	@mutmut run --paths-to-mutate src/mi_exporter
	@mutmut export-cicd-stats
	@python -c "import json; d=json.load(open('mutants/mutmut-cicd-stats.json')); s=int(d.get('survived', 0)); print('no surviving mutants' if s == 0 else f'ERROR: {s} surviving mutants'); exit(1 if s else 0)"

## Optional — ruff format in place.
fmt:
	ruff format .
	ruff check --fix .

## Optional — remove build/cache artifacts.
clean:
	rm -rf dist/ build/ *.egg-info .coverage htmlcov .pytest_cache .mypy_cache \
		.ruff_cache .mutmut-cache .importlinter_cache
