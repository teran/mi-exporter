# SPEC.md — mi-exporter

**mi-exporter** collects environmental and state metrics from Xiaomi Mi
smart-home devices over the local **miIO** protocol and exposes them as
**Prometheus** metrics on an HTTP `/metrics` endpoint for scraping by
VictoriaMetrics / vmagent (or any Prometheus-compatible scraper).

This SPEC is generated per the **appspec** framework. Every requirement is
traced to a criteria code (see `reference/criteria/*` of the appspec skill).
Codes are the single source of truth; this file references them and never
duplicates their definitions.

---

## 1. Overview

- **What it does**: periodically polls a Xiaomi Mi device over LAN UDP (miIO,
  port 54321) using the device's token, reads MIoT properties (temperature,
  humidity, PM2.5, filter life, motor speed, fault, …), and serves them as
  Prometheus gauges on `GET /metrics`.
- **Who calls it**: a Prometheus-compatible scraper (vmagent) on the same host
  / LAN.
- **External systems**: the target Xiaomi Mi device (LAN, UDP miIO). No cloud,
  no internet is required at runtime — the device may be isolated from the
  internet while remaining on the LAN (the exporter still works).
- **Device model baseline**: `zhimi.airpurifier.mb3` (Air Purifier 3/3H). The
  property set is model-driven and extensible to other miIO/MIoT devices.

## 2. Repository & CI

- **Repository host & path (R05)**: `github.com/teran/mi-exporter` (GitHub.com).
- **Default branch (R02)**: `master`.
- **CI provider decision (R06)**: **GitHub Actions** — the native CI of the
  GitHub.com host (R05→R06 mapping). Recorded decision; migration to another
  provider is a regeneration of the semantic pipeline projection (R09).
- **Implementation language (C02PY)**: **Python** (profile `language-py.md`).
- **Versions (C05)**: the pinned set below is the target. The authoritative
  pins live in the appspec `reference/versions.md` SSOT; on scaffold the exact
  patch versions are confirmed against it and PyPI (C05/N33) and recorded here
  append-only. Baseline (latest-stable line at generation, resolved
  **2026-12-16**):
  - Python **3.14** (`requires-python >=3.13`; C01PY). Latest patch **3.14.11**
    — see `.python-version`.
  - Package manager: **uv** (lockfile `uv.lock` committed — S13/S24).
  - `python-miio` **0.5.12** — miIO/MIoT LAN client (device model
    `zhimi.airpurifier.mb3`).
  - `prometheus-client` **0.27.0** — metrics exposition (O01/O02).
  - Tooling: `ruff` **0.17.7** (C03PY), `mypy` **2.4.1** (C03PY),
    `pytest` **9.2.0** + `pytest-cov` **7.1.0** + `pytest-xdist` **3.9.0**
    (C04PY), `bandit` **1.9.4** (C05PY), `uv audit` (C06PY),
    `import-linter` **2.17** (C07PY), `mutmut` **3.10.0** (C08PY),
    `hypothesis` **6.177.0** (C04PY, property tests).

## 3. Class — server (Q01)

- **Artefacts (R01/B03)**: executable + **container image**, published via CI.
- **Observability (O01–O04)**: always present (see §9).
- **Class security (SRV)**: see §6.
- **Build system (R10)**: single-application repo → **`make` + tools**.
  Makefile provides the R07 interface: `build`, `test`, `lint`, `mutation`,
  `container-image` (`push=true` to build+push), parameterized by
  `APP_CLASS=server`.
- **Container registry**: the image is published to **GitHub Container
  Registry** (`ghcr.io/teran/mi-exporter`), from which the deployment pulls it.
  The registry is expressed in CI as a **variable / secret** (`IMAGE_REGISTRY`,
  `IMAGE_REPO`, registry credentials via provider secret), never as a hardcoded
  literal secret (R08/N54). Publishing to the registry is an external
  publication, permitted by N36.

### Documented exception — build inside the Dockerfile (C06/N55)

The framework default (C06/N55) is to build the artifact **outside** the
Dockerfile and package the ready artifact. Per **explicit owner decision**, this
project deviates: **dependency installation and the build occur inside a
multi-stage Dockerfile** — a `builder` stage runs `uv sync`/build and installs
`python-miio` + `prometheus-client`; a minimal `runtime` stage copies the
result and runs the exporter as a **non-root** user. This is a recorded,
documented exception granted by the owner; it is deliberate for this small
Python service and must not be silently reverted.

## 4. Function — Prometheus metrics exporter (HTTP server)

Not an MCP server, not a REST API. The app is an **HTTP server whose primary
surface is a single read-only endpoint**:

- `GET /metrics` — Prometheus text exposition of the device metrics (gauge
  family, see §5). This is the **product** endpoint (scraped).
- `GET /healthz`, `GET /readyz` — liveness / readiness probes (O01).

Operations are grouped read-only (S03); there is **no** write/mutating surface
(S12 not applicable — no destructive operations).

The exporter connects only to the **single configured device** (fixed IP over
LAN UDP). It does not accept arbitrary targets (S19).

## 5. Architecture (A01 — always layered)

Layered layout (composition root over isolated domain / application /
infrastructure), enforced by `import-linter` (A03/C07PY):

```text
mi-exporter/
├── pyproject.toml            # uv project metadata
├── uv.lock                   # committed lockfile (S13/S24)
├── Makefile                  # R07 build-system interface (APP_CLASS=server)
├── Dockerfile                # multi-stage; build+deps in builder stage (documented C06 exception)
├── .github/workflows/ci.yml  # GitHub Actions (R06/R09)
├── src/mi_exporter/
│   ├── __init__.py
│   ├── config.py             # env-driven config (O04, SEC01)
│   ├── device.py             # infrastructure: python-miio wrapper (mb3)
│   ├── poller.py             # application: background poll loop + in-memory cache
│   └── server.py             # composition root + HTTP /metrics server
└── tests/
    ├── test_config.py
    ├── test_device.py        # hermetic: mocked miIO device (T03)
    ├── test_poller.py
    ├── test_server.py
    └── test_composition.py   # composition root / lifecycle / defensive branches
```

- **Composition root**: `server.py` builds config → logger → device → poller →
  HTTP server, starts the background poll loop and the listener. For metrics,
  the app registers a **custom `prometheus_client.Collector`** in the **default
  registry**; the collector renders the device gauges from the poller's in-memory
  cache, and `prometheus-client`'s **native exposition** serves BOTH the default
  collectors (process/GC/HTTP) AND the device gauges on `GET /metrics`. There is
  **no separate hand-written `/metrics` handler** — only the native
  `prometheus-client` exposition — to avoid double registration of the same
  surface.
- **A03 — `import-linter` edges (enforced in CI, C07PY)**: the concrete
  dependency contracts are:
  - `device` and `config` are **independent** — they import **no internal
    module**.
  - `poller` may import `device`/`config` but **not** `server`.
  - `server` (composition root) may import **all** internal modules.
  - `tests` import **freely**.
- **Config (O04/A04)**: env-driven, no secrets in defaults (CLI02/SEC01):
  `LISTEN_ADDR` (default `:8080`), `INTERNAL_ADDR` (default `:8081`),
  `XIAOMI_IP`, `XIAOMI_TOKEN`, `POLL_INTERVAL_S` (default `30`),
  `LOG_LEVEL`, `LOG_FORMAT` (text/json, L04). `ALLOW_DIRS` is **not**
  applicable — the app does not touch the local filesystem (P02 not triggered).
- **Error handling**: upstream (device) failures are **returned and logged**, no
  silent retry (X03); the poller marks `up=0` and keeps retrying on the next
  interval; `/metrics` always serves (cached) values and never blocks on the
  device (X03, A02).
- **State & concurrency (X01/X05)**: the app is **stateless** across restarts
  (X01) — its only state is an **in-memory cache** of the latest device values,
  written by the background poller and read by the HTTP handler. Concurrent
  access to the cache is serialized (a lock / single-writer + snapshot read)
  (X05). No persistent storage (X04 not applicable).

## 6. Security

### Baseline (S01–S06, S11–S14)

- **S01** TLS is **never** implemented in-app; terminated by a reverse proxy /
  gateway where the endpoint is exposed. On the scrape path (vmagent ↔ exporter
  over host/LAN) plain HTTP is used.
- **S02** All config/response fields are modeled as typed structures; the device
  token field is annotated `secret:true` and a single redaction helper hides it
  in **all output and logs**. No regex "guessing".
- **S03** Surface is read-only; grouped read → (no write/delete).
- **S04/S28** Filesystem: **not applicable** (no local FS access).
- **S05** Scanner findings fixed, not suppressed.
- **S06** Public GitHub repo → standard public package name (`mi_exporter`).
- **S11** No shell/SQL/URL concatenation; no exec of strings.
- **S12** No destructive operations → HITL not applicable.
- **S13/S24** Supply-chain: `uv.lock` committed, `uv audit` in CI, dependencies
  scoped and minimal (`python-miio`, `prometheus-client`).
- **S25** Device responses parsed with strict, defensive parsing; never
  `eval`/unsafe deserialization of device data.

### Class security — server (SRV) + hardening (S16–S28)

- **SRV01/S01** TLS external.
- **SRV02/S20** Safe HTTP headers on the HTTP server (X-Content-Type-Options,
  no-store on responses where relevant).
- **SRV03/S21** Rate limiting: not meaningfully applicable to a single scrape
  endpoint on a trusted LAN; the endpoint is read-only and cheap. Documented as
  out-of-scope for the trusted scrape path. If the scrape endpoint is ever
  exposed beyond the trusted LAN/VPN, rate limiting is provided by the **reverse
  proxy**, not the app.
- **SRV04** Body limits: requests carry no bodies (GET only).
- **SRV05** Not applicable — **GET-only scrape endpoint, no state-changing
  requests**; there is no CSRF/origin surface to protect.
- **SRV06/S26** Explicit auth model: the scrape endpoint is **unauthenticated by
  design within the trusted LAN/VPN** (default-open on the trusted path); when
  exposed beyond it, **default-deny / auth is enforced by the reverse proxy**
  (never in-app). The model is explicit and documented — no implicit trust of
  callers.
- **S16** Least privilege: container runs **non-root**, minimal runtime image.
- **S17** Input validation at the boundary: device values validated (ranges,
  types) before being written to gauges; the single device target is validated
  as an IP at config load.
- **S19** SSRF: the exporter connects only to the **configured** device IP —
  no user-controlled host/scheme concatenation, no arbitrary target.
- **S22** Permissions: no files written; config via env only.
- **S27** Not applicable — no privileged/destructive operations exist (the
  surface is read-only); nothing to audit-log beyond the per-operation access
  log (L08).

### Secrets axis (P03 / SEC01–SEC05)

- **SEC01** Secret source: `XIAOMI_TOKEN` from the **environment** (deployment
  secret), never hardcoded in code or config.
- **SEC02** Redaction: token annotated `secret:true`, redacted in output/logs.
- **SEC03** Never in argv; env only.
- **SEC04** Rotation: token is config via env; rotating it is a redeploy with a
  new env value — no code change.
- **SEC05** No PII in logs.

### Domain security audit (S14)

> Embedded verbatim from the `security` agent's domain audit (S14). This is a
> domain-specific audit for a **LAN device metrics exporter**; it is layered on
> top of the baseline above.

**Domain threat model — trust zones & boundaries**

```text
[vmagent / scraper] --(HTTP /metrics)--> [exporter process] --(UDP miIO:54321, AES-token)--> [Xiaomi device]
        zone A  (trusted LAN, read-only scrape)        zone B (exporter, holds token)         zone C (device, untrusted)
```

- Boundary **A→B**: read-only HTTP scrape of sensor gauges. Crosses: metric
  values (public/low), never the token.
- Boundary **B→C**: LAN UDP miIO with per-device AES token. Crosses: property
  requests (out) and device responses (in, **treated as untrusted**).
- Token lives only in zone B (process memory / env), never crossing A or C in
  plaintext.

Realistic attackers:

- A **compromised/malicious LAN device** (zone C) returning malformed or
  hostile miIO responses → must be parsed defensively (S17/S25).
- A **rogue LAN host** trying to scrape `/metrics` (zone A) → read-only, low
  sensitivity; not an escalation vector.
- An attacker who gains **process access** (zone B) → token must be redacted and
  not in logs/argv/history (SEC02/SEC03/C03).
- A **network attacker** on the LAN → miIO traffic is already AES-token
  encrypted (device side); `/metrics` is plaintext but carries only low-sensitivity
  sensor data.

**Data sensitivity classification → C-I-A**

| Data class | Sensitivity | Confidentiality | Integrity | Availability |
|---|---|---|---|---|
| Device token (`XIAOMI_TOKEN`) | **Secret** | redact (SEC02/L05), env-only (SEC01), never in git (C03) | — | — |
| Sensor readings (temp/humidity/PM2.5/filter/motor/fault) | **Low / public** | none required | validate ranges (S17) | — |
| Device IP | **Low** | — | validate as IP at load (S17) | — |
| Exporter availability | — | — | — | operational (poller retries, `/metrics` always serves cache) |

**Domain-specific attack vectors & mitigations**

1. **Token leakage** (logs, argv, git history, config). *Impact*: full local
   control of the device by an attacker (the token grants LAN control).
   *Requirement*: env-only source (SEC01), annotation-based redaction (SEC02),
   never in argv (SEC03), `gitleaks` over git history (C03), no PII/token in
   logs (L05).
2. **Hostile device response** (malformed MIoT values, oversized fields, type
   confusion). *Impact*: metric corruption or a crash. *Requirement*: strict,
   defensive parsing; range/type validation before writing gauges (S17); no
   unsafe deserialization / `eval` (S25); structured output (S18).
3. **SSRF / arbitrary target** — connecting to a host other than the intended
   device. *Impact*: probing internal hosts or the metadata endpoint.
   *Requirement*: connect only to the single configured device IP, validated at
   load (S19); no user-controlled host concatenation (S11).
4. **Scrape abuse** (zone A). *Impact*: negligible (read-only gauges).
   *Requirement*: read-only surface only (S03); no write/mutating endpoints.
5. **Token in the container image / CI** — baking the token into the image or
   a literal in CI. *Impact*: token extraction from the image.
   *Requirement*: token supplied at runtime via env/secret (SEC01); registry and
   credentials as CI variables/secrets, never literals (R08/N54).

**Auditor checklist**

- [x] Trust zones & boundaries enumerated and documented.
- [x] Concrete threat model recorded for this domain.
- [x] Every data class classified with C-I-A requirements.
- [x] Domain-specific attack vectors identified beyond the generic baseline.
- [x] Each vector mapped to a concrete requirement (hardened S-code).
- [x] Redaction (S02) and no-secrets-in-logs (L05) confirmed for the token.
- [x] Destructive/irreversible operations flagged with HITL (S12) — none exist.
- [x] Filesystem access scoped per S04 — not applicable (no local FS).
- [x] Audit produced by the `security` agent and embedded verbatim (S14).

## 7. Data & state

- **X01 — stateless.** Declared stateless: the app holds no persistent state;
  each scrape serves the latest cached values from the in-memory cache. No
  storage, no encryption-at-rest, no migrations (X04 not applicable).
- **X02 — idempotency.** No mutating operations; not applicable.
- **X03 — upstream limits.** The miIO poll has an explicit timeout; failures are
  returned (up=0) and logged, no silent retry within a tick; the loop retries on
  the next interval.
- **X05 — concurrency.** Background poller writes the cache; HTTP handler reads
  it. Access serialized via a lock / atomic snapshot so `/metrics` never serves
  a partial value (N27 not applicable — in-memory only).

## 8. Logging (L03–L11)

- **L03** **Not applicable — file logging excluded by design (recorded owner
  exception).** This containerized 12-factor server logs **strictly to STDOUT**
  and has **no file logging**: `LOG_FILENAME` is not implemented and no log file
  is ever written. This is a deliberate 12-factor deviation, recorded here in the
  same documented-exception style as the C06/N55 exception in §3.
- **L04** Default **text** with full timestamps; `LOG_FORMAT=json` switches to
  JSON.
- **L05** No secrets/token in logs (driven by `secret:true` redaction, S02).
- **L06** When logging is enabled, the **B05 startup banner** is the first line.
- **L07** The SDK loggers — `python-miio` and `prometheus-client` — are wired to
  the app logger so their events appear in the app's logs (STDOUT), not at their
  SDK default.
- **L08** Per-operation access log at `info` for each poll and scrape:
  operation, redacted args, source, duration, outcome; no secrets.
- **L09** `request_id` correlation on the scrape path (X-Request-ID from the
  scraper when present).
- **L10/L11** Startup surface log: on start, log the registered endpoints
  (`/metrics`, `/healthz`, `/readyz`) with `always_present: true`.

## 9. Metrics & Observability (O01–O04)

- **O01** The app is itself a metrics exporter: `/metrics` on `LISTEN_ADDR`
  (default `:8080`) is the **product** endpoint, served by **`prometheus-client`'s
  native exposition** of the **default registry** — which includes the custom
  device-gauge `Collector` registered at composition (§5) alongside the default
  collectors. Per O01, internal observability — `/healthz`, `/readyz` probes and
  Python profiling if enabled (e.g. py-spy) — is served on a **separate**
  `INTERNAL_ADDR` (default `:8081`) so a reverse proxy forwards only the product
  port. pprof is Go-only and N/A in Python.
- **O02** Default HTTP metrics (request counters/histograms, process/memstats)
  are exposed via `prometheus-client` alongside the device gauges.
- **O04** `LISTEN_ADDR` / `INTERNAL_ADDR` are env-configurable (defaults `:8080`
  / `:8081`).

### Device metric surface (gauges, `prometheus-client`)

Exposed on `/metrics`, one gauge per property. Baseline for
`zhimi.airpurifier.mb3`:

| Metric | Source (siid/piid) | Unit |
|---|---|---|
| `mi_exporter_up` | poll success | 1/0 |
| `mi_exporter_temperature_celsius` | 3/8 | °C |
| `mi_exporter_humidity_percent` | 3/7 | % |
| `mi_exporter_pm25_density_ugm3` | 3/6 | µg/m³ |
| `mi_exporter_filter_life_percent` | 4/3 | % |
| `mi_exporter_filter_used_hours` | 4/5 | h |
| `mi_exporter_motor_speed_rpm` | 10/8 | rpm |
| `mi_exporter_aqi_state` | 13/8 | 0..5 |
| `mi_exporter_power` | 2/2 | 0/1 |
| `mi_exporter_mode` | 2/5 | enum |
| `mi_exporter_fault` | 2/1 | code |
| `mi_exporter_use_time_hours` | 12/1 | h |

The set is **model-driven**; other devices (pet feeders, humidifiers) map their
own MIoT properties onto the same gauge-family naming.

#### Pet-feeder model — `mmgg.feeder.inland`

The pet-feeder family registers its own property map. The following (siid, piid)
were **verified against the real device** (return `code=0`); all values are
integers. `led_control` (9/1) and `country_code` (9/13) report error codes on
the real device and are **intentionally NOT mapped**:

| Metric | Source (siid/piid) | Unit |
|---|---|---|
| `mi_exporter_fault` | 2/1 | code |
| `mi_exporter_pet_food_left_level` | 2/6 | 0=Normal, 1=Low, 2=Empty |
| `mi_exporter_indicator_light` | 3/1 | 0/1 |
| `mi_exporter_desiccant_left_time` | 11/2 | days |
| `mi_exporter_outfood_num` | 4/4 | count |
| `mi_exporter_outfood_id` | 4/5 | id |
| `mi_exporter_food_status` | 4/7 | 0..2 |
| `mi_exporter_outlet_status` | 4/8 | 0/1 |
| `mi_exporter_door_status` | 4/9 | 0=closed, 1=open |
| `mi_exporter_key_lock` | 6/1 | 0=unlocked, 1=locked |
| `mi_exporter_clean_time` | 8/1 | days |

A device whose model is unmapped (e.g. an unknown pet-feeder variant) exposes
**availability only** (`mi_exporter_up`) and performs no property reads.

## 10. CI/CD

- **Provider (R06)**: GitHub Actions (`github.com/teran/mi-exporter`).
- **Pipeline (R09)**: canonical `lint → test → mutation → build → e2e →
  release`, bound to the `make` interface (R07). `e2e` runs only when e2e tests
  exist (N31); for Python e2e is best-effort/optional until a hermetic harness
  exists (C09PY). `release` publishes the image on `master` push and `v*` tag.
- **Image tags (R03/R04)**: on each **git tag `X`**, the image is published as
  `X`, `X-{ts}`, `X-{commit}`, `X-{commit}-{ts}`; on each **commit to `master`**,
  as `master-{commit}`, `master-{ts}`, `master-{commit}-{ts}`.
- **Build metadata (B02)**: the released artifact/image embeds `appName`,
  `appVersion`, `appCommit`, `appTimestamp`. Non-tag / `master` builds embed a
  **SNAPSHOT** version (`{X}-SNAPSHOT-{commit}` / `master-{commit}-SNAPSHOT-{commit}`);
  a stable `v*` tag embeds simply `X`.
- **Composition (explicit)**:
  - **lint** — `gitleaks` (C03, dedicated hard-gate job) · conditional linters
    (`hadolint` on `Dockerfile` C08; `markdownlint` on `.md`; `checkmake` on
    `Makefile`) · Python linters: `ruff`, `mypy`, `bandit`, `uv audit`,
    `import-linter` (C03PY–C07PY).
  - **test** — `pytest` with **coverage ≥ 95%** (`--cov-fail-under=95`),
    `pytest-xdist` (C01/C04PY). Hermetic (T03) — miIO device mocked.
  - **mutation** — `mutmut` as a **hard gate** (C02/C08PY).
  - **build** — build the project; **container image** built from the builder
    stage (documented C06 exception) and published to GHCR on release.
  - **release** — image publish (`make container-image push=true`) on `master`
    push and `v*` tag, plus git release artifacts (B01/B02).
- **Portability (R08)**: no literal hostnames/registry/secrets in CI — registry
  and credentials via GitHub Actions variables/secrets. The `Makefile` is
  provider-agnostic (R08/N54).

## 11. Docs (D01–D09)

- **D01** `README.md` in **English** (owner choice). **D02** `SPEC.md` /
  `AGENTS.md` strictly English.
- **D03** README begins with the AI-Generated Content disclaimer.
- **D04** README carries the required badge set (CI status, release, license,
  Python, coverage, mutation, SAST).
- **D05–D08** Community files exist at repo root: `CODE_OF_CONDUCT.md`,
  `CONTRIBUTING.md`, `SECURITY.md`, `LICENSE` (default **Apache-2.0**).
- **D09** Startup artifacts produced in order `AGENTS.md → SPEC.md → README.md`.

---

## Conformance notes

- Implementation (A04) must match the SPEC on: endpoints (`/metrics`,
  `/healthz`, `/readyz`), layout (§5), config/env names (`LISTEN_ADDR`,
  `INTERNAL_ADDR`, `XIAOMI_IP`, `XIAOMI_TOKEN`, `POLL_INTERVAL_S`,
  `LOG_LEVEL`, `LOG_FORMAT`), versions (§2), CI composition (§10), and
  hermeticity (T03). A mismatch on any axis is a defect (N63).
- Version pins (§2) are reconciled with the appspec `reference/versions.md`
  SSOT at scaffold (C05/N33).
