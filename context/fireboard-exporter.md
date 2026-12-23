# Fireboard Exporter — Context

- **What it is:** Polls FireBoard Cloud API and writes temps to Grafana Cloud and/or InfluxDB v2
- **Current stage:** v0.1.4 cook estimates (ETA, stall, rise, elapsed)
- **Key constraint:** FireBoard API rate limit = 17 calls / 5 minutes per IP
- **Default poll:** one `GET /api/v1/devices.json` every 60s; sessions every 300s

## 2026-03-25 — Initial implementation

- Configurable `SINKS=grafana|influx|grafana,influx` (neither required exclusively; at least one required)
- Grafana: Prometheus `/metrics` + optional remote_write
- Influx: measurement `fireboard_temperature`
- Cook estimates live in the exporter (`cook.py`) and ship to Grafana, Influx, and `/api/latest`
- Deferred: cross-cook ML on stored history
- Keg Monitor widget reads `GET /api/latest` in-cluster only (no public route)
