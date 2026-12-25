# Host & Service Monitor

Checks hosts with ping and services with TCP connections every 10 seconds, stores the results in SQLite, and sends one alert when a target goes down and one when it recovers. It has a small web dashboard, a JSON API and Prometheus metrics.

Built as part of a networking project. [secure-small-office-monitoring](https://github.com/shreyas1405/secure-small-office-monitoring) holds the network design it watches, and its [case study](https://github.com/shreyas1405/secure-small-office-monitoring/blob/main/docs/PORTFOLIO_CASE_STUDY.md) describes how the projects fit together.

## Run it with Docker

```bash
git clone https://github.com/shreyas1405/host-monitor.git
cd host-monitor
export MONITOR_USER=admin
export MONITOR_PASSWORD='choose-a-long-password'
docker compose up -d --build
```

Open http://127.0.0.1:5055. Add Prometheus (http://127.0.0.1:5056) and Grafana (http://127.0.0.1:5057, same login) with:

```bash
docker compose --profile monitoring up -d --build
```

Every port is published on 127.0.0.1 only. Grafana takes about a minute on its first start. It keeps the password from that first start, so change it in Grafana later, not only in the environment.

History and alerts live in the named volumes `data` and `logs` and survive restarts and rebuilds. `docker compose down` keeps them; `docker compose down -v` deletes them.

| Hardening | Setting |
|---|---|
| User | 10001, no root |
| Filesystem | Read-only, except `data`, `logs` and a 16 MB `/tmp` |
| Capabilities | All dropped, `no-new-privileges` |
| Limits | 256 MB memory, 100 processes |
| Dependencies | Pinned with hashes |

Ping still works without capabilities because the compose file sets `net.ipv4.ping_group_range`, which allows unprivileged ICMP sockets. TCP checks need no special rights.

To reach a service on the Docker host, use `host.docker.internal` as the host name in `targets.yaml` (Docker Desktop).

## Run it with Python

Tested with Python 3.12.

```bash
pip install -r requirements.txt
python monitor.py            # check every target once and print the result
python monitor.py --serve    # start the dashboard; needs MONITOR_USER and MONITOR_PASSWORD
```

## Targets

Edit `targets.yaml`. Names must be unique, because history is stored by name.

```yaml
targets:
  - name: Gateway
    host: 192.168.10.1
    type: ping
  - name: Intranet
    host: 192.168.50.80
    type: tcp
    port: 443
```

Only add hosts you are allowed to check.

## Web pages and settings

| Path | Login | Returns |
|------|-------|---------|
| `/` | yes | HTML dashboard |
| `/api/status` | yes | Current state of every target |
| `/api/history?target=NAME&limit=100` | yes | Past results, newest first; both parameters are optional |
| `/api/incidents?limit=100` | yes | Outages, newest first; `ended` is null while one is ongoing |
| `/metrics` | yes | Prometheus metrics |
| `/health` | no | 200 while checks run and are saved, otherwise 503 |

| Environment variable | Default | Purpose |
|------|-------|---------|
| `MONITOR_USER`, `MONITOR_PASSWORD` | none, required | Dashboard login |
| `MONITOR_AUTH_DISABLED` | `false` | `true` removes the login. Refused with `ENV=production` or a non-loopback `MONITOR_HOST` |
| `MONITOR_HOST`, `MONITOR_PORT` | `127.0.0.1`, `5055` | Listen address |
| `MONITOR_ALERT_COOLDOWN` | `300` | Seconds between alerts for the same target |
| `MONITOR_RETENTION_DAYS` | `30` | Older history is deleted once a day |
| `MONITOR_CSV_LOG` | `false` | `true` also appends results to `logs/status_log.csv` |
| `MONITOR_WEBHOOK_URL` | unset | Receives each alert as a JSON POST |
| `TG_TOKEN`, `TG_CHAT_ID` | unset | Sends alerts to a Telegram chat |

Basic Auth sends the password unencrypted, so put the dashboard behind HTTPS before exposing it beyond your own machine.

## Alerts

Alerts go to the console and `logs/alerts.log`, plus a webhook or Telegram if configured:

```
[ALERT] 2026-01-01T10:31:20+00:00 - Intranet (192.168.50.80:443) - timed out
[RECOVERY] 2026-01-01T10:36:00+00:00 - Intranet (192.168.50.80:443)
```

One failed check is enough to alert, so a single lost ping counts as an outage. A target that keeps going up and down alerts at most once per `MONITOR_ALERT_COOLDOWN`. If it is still down when the cooldown ends, the delayed alert is sent then. Alert state is stored in the database, so a restart does not repeat an alert.

To send alerts elsewhere, add a function that takes the event dict to `CHANNELS` in `alerts.py`.

## Prometheus and Grafana

| Metric | Meaning |
|---|---|
| `target_up` | 1 up, 0 down. Absent until the first check |
| `target_rtt_ms` | Last round-trip time. Absent while the target is down |
| `probe_healthy` | 0 when checks have stopped or results are not being saved |
| `probe_errors_total` | Failed or unsaved checks |
| `alerts_fired_total` | Outage alerts sent |
| `alerts_deduped_total` | Failed checks that did not send another alert |

Counters start at zero when the process starts. An alert sent before Prometheus first reads the counter does not appear in the Grafana "Alerts sent" panel, but it is in `logs/alerts.log`.

`deploy/alert-rules.yml` has rules for an unreachable monitor, stopped checks, a target that is down, flapping or slow, with unit tests in `deploy/alert-rules.test.yml`. No Alertmanager is included, so these alerts only appear at http://127.0.0.1:5056/alerts. To use the dashboard in your own Grafana, import `deploy/grafana/dashboards/host-monitor.json`; it expects a Prometheus data source with the UID `prometheus`.

## Files

| File | Purpose |
|---|---|
| `monitor.py` | Checks, web pages and API |
| `storage.py` | SQLite history, incidents and alert state |
| `alerts.py` | Alert channels |
| `metrics.py` | Prometheus output |
| `deploy/` | Prometheus and Grafana configuration |
| `tests/` | Unit tests; no network access |

## Tests

```bash
pip install --require-hashes -r requirements-dev.txt
python -m pytest
```

CI also runs bandit, pip-audit, the Prometheus rule tests, and a container test that checks health, login and the non-root user.

## Troubleshooting

- **The container exits at once:** run `docker compose logs monitor`. The usual causes are a missing login or a mistake in `targets.yaml`.
- **Ping reports "Permission denied" on Linux without Docker:** your user may not open ICMP sockets. Run `sudo sysctl net.ipv4.ping_group_range="0 2147483647"` instead of running the monitor as root.
- **`/health` returns 503:** checks have stopped, or results cannot be saved. Check disk space and the logs.

## Contributing

Contributions are welcome! Please feel free to submit pull requests or open issues for bugs and feature requests.

---

## License

MIT License - Feel free to use this project for educational and commercial purposes.

---

## Author

**Shreyas** - CSE Student, SJBIT  
Build Date: January 2025  
GitHub: [@shreyas1405](https://github.com/shreyas1405)  

For more projects and updates, visit my [portfolio](https://github.com/shreyas1405).

---

## Contact & Support

For questions, issues, or suggestions:
- Open an issue on GitHub
- Email: shreyas1405@gmail.com
- LinkedIn: [Profile](https://linkedin.com/in/shreyas-)

---

*Last Updated: January 2025*
