# AGENTS.md — mi-exporter

This file tells agents and humans how to work in this repository. It is
**strictly English** (D02). `SPEC.md` is the authoritative technical
specification; `README.md` is the entry point for users.

## What this repository is

A small **Python** service that reads environmental and state metrics from
Xiaomi Mi smart-home devices over the local **miIO** protocol (UDP, port 54321)
and exposes them as **Prometheus** metrics on an HTTP `/metrics` endpoint.
Target device family: air purifiers (e.g. `zhimi.airpurifier.mb3`), extensible
to other miIO/MIoT devices (pet feeders, humidifiers, …).

The project is a **server**-class application (Q01): long-running,
network-reachable, packaged as a container image.

## Repository language policy

- `AGENTS.md`, `SPEC.md` — **strictly English** (D02). Never write these in
  another language.
- `README.md` — **English** (D01, chosen by the owner).
- Reporting to the user may be in the user's language; all committed
  documentation is English.

## How work is done here (roles)

This repository is developed primarily by AI agents with light human review.
Quality is therefore enforced **mechanically in CI**, not by human reading of
diffs.

- **@qa** writes the **tests first** (TDD, T01), in an isolated context:
  unit tests, hermetic mocks of the miIO device (T03), coverage ≥ 95%.
- **@developer** writes the **implementation** (T01) in an isolated context,
  making the @qa-written tests pass, then validates against the SPEC (A04).
- **@security** performs the **domain security audit (S14)** and reviews the
  security posture (see `SPEC.md` → Security).
- **@architect** reviews the layered architecture (A01) and the dependency
  edges before implementation starts.

Any production-logic change follows the dual-independent-agent rule: **@developer
and @qa both** analyse the change independently and return their solution
without writing; the orchestrator reconciles the two and applies the agreed
version. Tests/docs/config may be edited by a single agent.

## The quality gates (non-negotiable)

These exist because the code is AI-written and lightly human-reviewed. They are
**hard** — CI fails below them — and may be raised, never lowered.

- **Coverage ≥ 95%** (C01) — `pytest --cov-fail-under=95`.
- **Mutation testing as a hard gate** (C02/C08PY) — `mutmut`, fails on survivors.
- **Strict lint** (C03PY) — `ruff format` + `ruff check`, `mypy`. Findings are
  **fixed, not suppressed** (S05).
- **SAST** (C05PY) — `bandit`. **Dependency audit** (C06PY) — `uv audit`.
  Findings fixed, not suppressed.
- **Secret scan over git history** (C03) — `gitleaks`, a dedicated hard-gate job.
- **Architecture edges** (C07PY) — `import-linter` enforces the layer boundaries
  in CI.

A human may grant an **explicit, documented exception** to a gate only where the
gate is genuinely inapplicable; the exception is recorded in `SPEC.md`.

## Build-system interface

CI binds to the standard `make` interface (R07), **not** to raw language
commands:

- `make lint` — ruff, mypy, bandit, uv audit, import-linter.
- `make test` — pytest with coverage ≥ 95%.
- `make mutation` — mutmut hard gate.
- `make build` — build the project.
- `make container-image` — build the container image.
- `make container-image push=true` — build **and push** the image.

Parameterized by `APP_CLASS=server`.

## Documented exception — build inside the Dockerfile

The framework default (C06/N55) is to build the executable **outside** the
Dockerfile and package the ready artifact. This project **deliberately
deviates**: per explicit owner decision, **dependency installation and the
build happen inside a multi-stage Dockerfile** (a `builder` stage installs
dependencies and builds; a minimal `runtime` stage copies the result). This is a
recorded, documented exception in `SPEC.md` and must not be silently reverted.

## Definition of done

A change is done when:

1. `make lint && make test && make mutation` pass (≥ 95% coverage, no survivors).
2. The implementation conforms to `SPEC.md` on all conformance axes (A04):
   endpoints, layout, config/env names, versions, CI composition, hermeticity.
3. Secrets never appear in code, config, argv, logs, or git history
   (SEC01–SEC05, C03).
4. Docs are updated in English (`README.md` where user-facing; `SPEC.md` if a
   contract changed).
