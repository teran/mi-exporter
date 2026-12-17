# Contributing

Thanks for your interest in contributing! Please read this guide and the
repository's `AGENTS.md` and `SPEC.md` before opening a pull/merge request.

> `SPEC.md` and `AGENTS.md` are strictly English; the README is English (owner
> choice, D01).

## How to contribute

- **Report a bug** — open an issue. Include the exact command/arguments, the
  expected and actual behaviour, and (if relevant) logs **without secrets** —
  never paste your `XIAOMI_TOKEN`.
- **Request a feature** — open an issue describing the use case, who calls the
  app, and the external system it would talk to (this drives the class/function
  and security decisions, see `SPEC.md`).
- **Open a pull/merge request** — describe the change and link the related
  issue. Every change must keep CI green (see below).

## Development workflow

Work is done **test-first** (TDD):

1. **`@qa`** writes the tests first, using an **isolated context** (hermetic
   mocks of the miIO device, T03).
2. **`@developer`** writes the implementation, using an **isolated context**.

Do not weaken tests to make an implementation pass.

## Quality gates (CI enforces these)

CI binds to the **build-system interface** (R07) — it calls `make <target>`:

```bash
make lint               # ruff, mypy, bandit, uv audit, import-linter
make test               # pytest + coverage >= 95%
make build              # uv build -> dist/
make mutation           # mutmut hard gate (no surviving mutants)
make container-image    # build image (server class; push=true to push)
```

- **Coverage >= 95%** — `make test` fails below the threshold. Add tests with
  the code.
- **Mutation testing** (mutmut) — a hard gate; never lower the threshold.
- **ruff / mypy / bandit / uv audit / import-linter / gitleaks / hadolint /
  checkmake / markdownlint** — findings are **fixed, not suppressed** (S05).
- **Secrets** — never commit a device token, registry credential, or any secret
  (SEC01–SEC05, C03). gitleaks scans git history as a dedicated hard-gate job.
- **e2e tests** — none exist yet (N31); best-effort/optional until a hermetic
  harness exists.

## Definition of done

A change is done only when CI is green: lint, tests with coverage >= 95%,
bandit, uv audit, import-linter, gitleaks, the conditional linters, and the
mutation gate.

## Code of Conduct

This project adheres to the [Code of Conduct](CODE_OF_CONDUCT.md). By
participating you are expected to uphold this code.
