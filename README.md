<!-- AI-Generated Content disclaimer (D03) -->
> **AI-Generated Content.** This project was created with the assistance of AI
> agents and is developed primarily by AI with light human review. Quality is
> enforced mechanically in CI (see `AGENTS.md`).

# mi-exporter

Collect environmental and state metrics from **Xiaomi Mi smart-home devices**
over the local **miIO** protocol and expose them as **Prometheus** metrics on
`/metrics` — for scraping by VictoriaMetrics / vmagent or any
Prometheus-compatible scraper.

No cloud, no Home Assistant, no internet required at runtime: the exporter talks
directly to the device over your LAN (UDP 54321) using the device's token. The
device can even be isolated from the internet and the exporter keeps working.

[![CI](https://img.shields.io/github/actions/workflow/status/teran/mi-exporter/ci.yml?branch=master&label=CI)](https://github.com/teran/mi-exporter/actions)
[![Release](https://img.shields.io/github/v/release/teran/mi-exporter)](https://github.com/teran/mi-exporter/releases)
[![Python](https://img.shields.io/badge/Python-3.14-blue)](https://www.python.org/)
[![Coverage](https://img.shields.io/badge/coverage-%E2%89%A595%25-brightgreen)](https://github.com/teran/mi-exporter)
[![Mutation](https://img.shields.io/badge/mutation-gate-passing-brightgreen)](https://github.com/teran/mi-exporter)
[![SAST](https://img.shields.io/badge/SAST-bandit-blue)](https://github.com/teran/mi-exporter)
[![License](https://img.shields.io/github/license/teran/mi-exporter)](LICENSE)

---

## What it does

- Reads MIoT properties from a Xiaomi Mi device over LAN UDP (miIO) using the
  per-device token.
- Baseline device: **air purifier** (`zhimi.airpurifier.mb3`), exposing
  **temperature, humidity, PM2.5**, plus filter life, motor speed, fault, mode
  and more.
- Serves the values as Prometheus gauges on `GET /metrics`.
- Model-driven property set — extendable to other miIO/MIoT devices (pet
  feeders, humidifiers, …).

## Quick start

```sh
docker run -d --name mi-exporter \
  --network host \
  -e XIAOMI_IP=<device-ip> \
  -e XIAOMI_TOKEN=<32-hex-device-token> \
  registry.homelab.teran.dev/<owner>/mi-exporter:latest
```

Check it:

```sh
curl -s localhost:8080/metrics | grep mi_exporter_
```

### Get the device token

The token is a 32-hex secret for a specific device, obtained **once** from your
Mi Home account (e.g. via `mihome-ctl extract` — QR login — or another token
extractor), then kept in a secret store / env. It is valid indefinitely until
the device is factory-reset or re-paired. **Never commit it.**

## Configuration (env)

| Variable | Default | Description |
|---|---|---|
| `XIAOMI_IP` | — (required) | Device LAN IP address |
| `XIAOMI_TOKEN` | — (required, secret) | 32-hex device token |
| `LISTEN_ADDR` | `:8080` | Scrape endpoint address (`/metrics`) |
| `INTERNAL_ADDR` | `:8081` | Internal observability (`/healthz`, `/readyz`) |
| `POLL_INTERVAL_S` | `30` | Device poll interval (seconds) |
| `LOG_LEVEL` | `info` | Log level |
| `LOG_FORMAT` | `text` | `text` or `json` |

## Metrics

Gauges are served under the `mi_exporter_*` family — see `SPEC.md` §9 for the
full table (temperature, humidity, PM2.5, filter life, motor speed, fault,
`mi_exporter_up`, …).

## Development

This repository is developed by AI agents with mechanical quality gates:

- `make lint` — ruff, mypy, bandit, uv audit, import-linter
- `make test` — pytest, coverage ≥ 95%
- `make mutation` — mutmut hard gate
- `make build` / `make container-image [push=true]` — build / publish the image

See `AGENTS.md` (how to work here) and `SPEC.md` (the technical specification)
for details.

## Documentation

- [`AGENTS.md`](AGENTS.md) — how the repository is developed and its quality gates
- [`SPEC.md`](SPEC.md) — the technical specification
- [`CONTRIBUTING.md`](CONTRIBUTING.md) — how to contribute
- [`SECURITY.md`](SECURITY.md) — security and responsible disclosure
- [`CODE_OF_CONDUCT.md`](CODE_OF_CONDUCT.md)
- [`LICENSE`](LICENSE) — Apache-2.0

## Roadmap

- [ ] Multi-device support (pet feeder, humidifier) via model-driven property
      mapping
- [ ] Optional TLS / auth on the scrape endpoint behind a reverse proxy
- [ ] Example Grafana dashboard (temperature / humidity / PM2.5 / filter)
