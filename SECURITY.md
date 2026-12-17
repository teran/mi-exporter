# Security Policy

This application is developed and tested largely by AI agents with minimal human
review, so security is enforced automatically by CI (lint, coverage, mutation,
bandit, uv audit, gitleaks). The security baseline is described in `SPEC.md`
(S01–S14) — the single source of truth for the security contracts this
repository must honour.

## Reporting a Vulnerability

Please **do not** open a public issue for a security vulnerability.

Report vulnerabilities privately via the repository's **Security Advisories**
(private vulnerability reporting) on GitHub, or contact the maintainers
directly.

Please include:

- the affected version(s) and how you detected the issue;
- a minimal, reproducible description of the vulnerability;
- the potential impact and, if known, a suggested fix.

## What happens next

1. The maintainers acknowledge the report within 5 business days.
2. The issue is triaged: severity, affected versions, and a fix plan.
3. A fix is developed **test-first** and lands through the normal CI gates.
4. Once a fix is available, the vulnerability is disclosed and (if appropriate)
   a `v*` release is published.

We ask that you **do not** disclose the vulnerability publicly until a fix has
been released or the maintainers explicitly agree otherwise (responsible
disclosure).

## Supported Versions

| Version | Supported          |
|---------|--------------------|
| latest  | ✅                 |

Only the latest release line is supported. Older versions are not patched;
upgrade to a supported version.

## Security Baseline

- **TLS** is never implemented inside the app — it is terminated at the reverse
  proxy.
- **Secrets** (the `XIAOMI_TOKEN`) are never leaked into output or logs
  (annotation-based redaction, `secret:true`), and are supplied only via the
  environment (SEC01–SEC05).
- **Filesystem** — the app does **not** touch the local filesystem: no log
  file, no config file, no `ALLOW_DIRS` (S04/L03). It logs strictly to STDOUT.
- **Device responses** are treated as untrusted and parsed defensively; values
  are range/type validated before being written to gauges (S17/S25).
- **Network surface** — the exporter connects only to the single configured
  device IP (S19); `/metrics`, `/healthz`, `/readyz` are read-only (S03).
- **Destructive operations** — none exist; HITL is not applicable (S12).

See `SPEC.md` for the full domain-specific security audit (S14).
