from __future__ import annotations

import hmac
import logging
import socket
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Literal, List, Optional

import csv
from datetime import datetime, timezone
from pathlib import Path
import os

from flask import Flask, Response, abort, current_app, jsonify, render_template_string, request
from flask_httpauth import HTTPBasicAuth
from icmplib import ping
import waitress
import yaml

import alerts
import metrics
import storage


CheckType = Literal["ping", "tcp"]


@dataclass
class Target:
    name: str
    host: str
    type: CheckType
    port: Optional[int] = None

    status: str = field(default="UNKNOWN")  # UP/DOWN/UNKNOWN
    last_rtt_ms: Optional[float] = field(default=None)
    last_checked: Optional[float] = field(default=None)
    last_error: Optional[str] = field(default=None)


CONFIG_PATH = Path("targets.yaml")
LOG_PATH = Path("logs") / "status_log.csv"
PROBE_INTERVAL_SECONDS = 10
PRUNE_INTERVAL_SECONDS = 24 * 60 * 60
ALERT_COOLDOWN_SECONDS = float(os.environ.get("MONITOR_ALERT_COOLDOWN", "300"))
RETENTION_DAYS = float(os.environ.get("MONITOR_RETENTION_DAYS", "30"))

# Guards Target fields. Never held while probing, so pages do not wait on the network.
STATE_LOCK = threading.Lock()


def load_targets() -> List[Target]:
    if not CONFIG_PATH.exists():
        raise FileNotFoundError(f"Config file not found: {CONFIG_PATH}")

    data = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
    targets_conf = data.get("targets", [])
    targets: List[Target] = []
    for entry in targets_conf:
        targets.append(
            Target(
                name=entry["name"],
                host=str(entry["host"]),
                type=entry["type"],
                port=entry.get("port"),
            )
        )
    if len({t.name for t in targets}) != len(targets):
        raise ValueError(f"{CONFIG_PATH}: target names must be unique, history is stored by name")
    return targets


TARGETS: List[Target] = load_targets()


def log_result(target: Target) -> None:
    """Append to the CSV log, for tools that read it. Enabled with MONITOR_CSV_LOG=true."""
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    is_new = not LOG_PATH.exists()
    with LOG_PATH.open(mode="a", newline="") as f:
        writer = csv.writer(f)
        if is_new:
            writer.writerow(
                [
                    "timestamp",
                    "name",
                    "host",
                    "type",
                    "port",
                    "status",
                    "rtt_ms",
                    "error",
                ]
            )
        writer.writerow(
            [
                datetime.now(timezone.utc).isoformat(),
                target.name,
                target.host,
                target.type,
                target.port or "",
                target.status,
                f"{target.last_rtt_ms:.3f}"
                if target.last_rtt_ms is not None
                else "",
                target.last_error or "",
            ]
        )


def record_result(
    target: Target, status: str, rtt_ms: Optional[float] = None, error: Optional[str] = None
) -> None:
    """Publish one probe result to the pages, the database and, on a change, the alert channels."""
    now = time.time()
    with STATE_LOCK:
        target.status = status
        target.last_rtt_ms = rtt_ms
        target.last_error = error
        target.last_checked = now

    event = storage.record(now, target.name, status, rtt_ms, error, ALERT_COOLDOWN_SECONDS)
    if event == "SUPPRESSED":
        metrics.count("alerts_deduped_total", target.name)
    elif event:
        if event == "ALERT":
            metrics.count("alerts_fired_total", target.name)
        alerts.send({"event": event, "target": target.name, "host": target.host, "port": target.port,
                     "time": storage.iso(now), "error": error})
    if os.environ.get("MONITOR_CSV_LOG", "").lower() == "true":
        log_result(target)


def check_ping(target: Target, count: int = 1, timeout: float = 1.0) -> None:
    try:
        result = ping(
            target.host,
            count=count,
            timeout=timeout,
            interval=0.2,
            privileged=False,
        )
    except Exception as e:
        record_result(target, "DOWN", error=str(e))
        return
    if result.packet_loss < 1.0:
        record_result(target, "UP", rtt_ms=result.avg_rtt)
    else:
        record_result(target, "DOWN", error="No reply")


def check_tcp(target: Target, timeout: float = 1.0) -> None:
    if target.port is None:
        record_result(target, "DOWN", error="TCP check requires port")
        return

    start = time.perf_counter_ns()
    try:
        with socket.create_connection((target.host, target.port), timeout=timeout):
            rtt_ms = (time.perf_counter_ns() - start) / 1e6
    except Exception as e:
        record_result(target, "DOWN", error=str(e))
        return
    record_result(target, "UP", rtt_ms=rtt_ms)


def run_one_cycle() -> bool:
    """Check every target once. Returns False if any result could not be processed."""
    all_saved = True
    for t in TARGETS:
        saved = True
        try:
            if t.type == "ping":
                check_ping(t)
            elif t.type == "tcp":
                check_tcp(t)
        except Exception:  # e.g. disk full: keep checking the other targets
            logging.exception("Check failed for %s", t.name)
            saved = all_saved = False
        if not saved or t.status == "DOWN":
            metrics.count("probe_errors_total", t.name)
    return all_saved


class Prober(threading.Thread):
    """Checks all targets in the background and deletes old history once a day."""

    def __init__(self) -> None:
        super().__init__(name="probe", daemon=True)
        self.last_cycle_ok = True

    def run(self) -> None:
        next_prune = 0.0
        while True:
            self.last_cycle_ok = run_one_cycle()
            if time.time() >= next_prune:
                try:
                    storage.prune(time.time() - RETENTION_DAYS * 24 * 60 * 60)
                    next_prune = time.time() + PRUNE_INTERVAL_SECONDS
                except Exception:
                    logging.exception("Deleting old history failed")
            time.sleep(PROBE_INTERVAL_SECONDS)


def current_state() -> List[dict]:
    """Copy of the current state, safe to render while a probe is running."""
    with STATE_LOCK:
        return [
            {
                "name": t.name,
                "host": t.host,
                "type": t.type,
                "port": t.port,
                "status": t.status,
                "last_rtt_ms": t.last_rtt_ms,
                "last_checked": storage.iso(t.last_checked),
                "last_error": t.last_error,
            }
            for t in TARGETS
        ]


def snapshot() -> List[dict]:
    """Current state plus uptime from the database."""
    rows = current_state()
    for row in rows:
        row["uptime_percent"] = storage.uptime_percent(row["name"])
    return rows


# ---------- Basic Auth setup ----------

auth = HTTPBasicAuth()


def load_credentials() -> Optional[tuple[str, str]]:
    """Read the login from the environment. Returns None only when login is explicitly disabled."""
    if os.environ.get("MONITOR_AUTH_DISABLED", "false").lower() == "true":
        if os.environ.get("ENV", "").lower() == "production":
            raise RuntimeError("MONITOR_AUTH_DISABLED is not allowed with ENV=production.")
        logging.warning("Login is disabled: anyone who can reach this port sees the dashboard.")
        return None
    user = os.environ.get("MONITOR_USER")
    password = os.environ.get("MONITOR_PASSWORD")
    if not user or not password:
        raise RuntimeError("Set MONITOR_USER and MONITOR_PASSWORD before starting the web server.")
    if password == "ChangeThisPassword":
        raise RuntimeError("MONITOR_PASSWORD is the old published default. Choose another one.")
    return user, password


@auth.verify_password
def verify_password(username, password):
    # Constant-time comparison. Hashing would only add CPU load: the environment holds the plain text.
    if current_app.config["CREDENTIALS"] is None:
        return "anonymous"
    expected_user, expected_password = current_app.config["CREDENTIALS"]
    user_ok = hmac.compare_digest(username.encode(), expected_user.encode())
    password_ok = hmac.compare_digest(password.encode(), expected_password.encode())
    if user_ok and password_ok:
        return username

# ---------- HTML Template with Bootstrap ----------

TEMPLATE = """
<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8">
    <title>Host & Service Monitor</title>
    <meta http-equiv="refresh" content="10">

    <!-- Bootstrap CSS -->
    <link
      rel="stylesheet"
      href="https://cdn.jsdelivr.net/npm/bootstrap@4.6.2/dist/css/bootstrap.min.css"
      integrity="sha384-GTVjCwVYxZ1dQc5sKXc5teLoI0lp4rWuIwoMvVJE9idh+NROGy4nQJ5c8NyEJD7B"
      crossorigin="anonymous"
    />

    <style>
      body { padding-top: 20px; }
      .status-pill {
        display: inline-block;
        padding: 2px 10px;
        border-radius: 999px;
        font-size: 0.8rem;
        color: #fff;
      }
      .status-up { background-color: #28a745; }
      .status-down { background-color: #dc3545; }
      .status-unknown { background-color: #6c757d; }
      .small-text { font-size: 0.8rem; color: #666; }
    </style>
  </head>
  <body>
    <div class="container">
      <div class="d-flex justify-content-between align-items-center mb-3">
        <div>
          <h1 class="h3 mb-0">Host & Service Monitor</h1>
          <p class="small-text mb-0">Auto-refreshes every 10 seconds.</p>
        </div>
        <div class="text-right small-text">
          <div>Total targets: {{ targets|length }}</div>
        </div>
      </div>

      <div class="table-responsive">
        <table class="table table-hover table-sm">
          <thead class="thead-light">
            <tr>
              <th>Name</th>
              <th>Host</th>
              <th>Type</th>
              <th>Port</th>
              <th>Status</th>
              <th>RTT (ms)</th>
              <th>Uptime (%)</th>
              <th>Last Checked (UTC)</th>
              <th>Error</th>
            </tr>
          </thead>
          <tbody>
            {% for t in targets %}
            <tr
              class="
                {% if t.status == 'UP' %}table-success
                {% elif t.status == 'DOWN' %}table-danger
                {% else %}table-secondary
                {% endif %}
              "
            >
              <td>{{ t.name }}</td>
              <td><code>{{ t.host }}</code></td>
              <td>{{ t.type }}</td>
              <td>{{ t.port if t.port else '-' }}</td>
              <td>
                {% if t.status == 'UP' %}
                  <span class="status-pill status-up">UP</span>
                {% elif t.status == 'DOWN' %}
                  <span class="status-pill status-down">DOWN</span>
                {% else %}
                  <span class="status-pill status-unknown">UNKNOWN</span>
                {% endif %}
              </td>
              <td>{{ '%.2f'|format(t.last_rtt_ms) if t.last_rtt_ms is not none else '-' }}</td>
              <td>{{ '%.1f'|format(t.uptime_percent) }}</td>
              <td>{{ t.last_checked if t.last_checked else '-' }}</td>
              <td>{{ t.last_error if t.last_error else '-' }}</td>
            </tr>
            {% endfor %}
          </tbody>
        </table>
      </div>
    </div>

    <!-- Optional Bootstrap JS -->
    <script src="https://code.jquery.com/jquery-3.5.1.slim.min.js"
            integrity="sha384-DfXdXrZBOqVakiobP6KyHR+Y6z3Y0JVpaz6RtZpmjHtkobaN6D+PfYZ7R6pujISi"
            crossorigin="anonymous"></script>
    <script src="https://cdn.jsdelivr.net/npm/bootstrap@4.6.2/dist/js/bootstrap.bundle.min.js"
            integrity="sha384-Fy6S3B9q64WdZWQUiU+q4/2LcT9gC1XwjlzAIXazhbugzuDUFcPRl1bQY70dNDO7"
            crossorigin="anonymous"></script>
  </body>
</html>
"""


def requested_limit() -> int:
    try:
        limit = int(request.args.get("limit", "100"))
    except ValueError:
        limit = 0
    if not 1 <= limit <= 1000:
        abort(400, "limit must be a number from 1 to 1000")
    return limit


def create_app() -> Flask:
    """App factory, also used by `flask run`. Fails when no login is configured."""
    app = Flask(__name__)
    app.config["CREDENTIALS"] = load_credentials()
    storage.init()
    prober = Prober()

    @app.route("/")
    @auth.login_required
    def index():
        return render_template_string(TEMPLATE, targets=snapshot())

    @app.route("/api/status")
    @auth.login_required
    def api_status():
        return jsonify(targets=snapshot())

    @app.route("/api/history")
    @auth.login_required
    def api_history():
        return jsonify(history=storage.history(request.args.get("target"), requested_limit()))

    @app.route("/api/incidents")
    @auth.login_required
    def api_incidents():
        return jsonify(incidents=storage.incidents(requested_limit()))

    @app.route("/health")
    def health():  # no login, so it reveals nothing about the targets
        if not prober.is_alive():
            return jsonify(status="probe stopped"), 503
        if not prober.last_cycle_ok:
            return jsonify(status="results are not being saved"), 503
        return jsonify(status="ok")

    @app.route("/metrics")
    @auth.login_required
    def prometheus_metrics():
        healthy = prober.is_alive() and prober.last_cycle_ok
        return Response(metrics.render(current_state(), healthy), content_type="text/plain; version=0.0.4")

    prober.start()
    return app


def print_status():
    print(f"{'Name':<20}{'Host':<16}{'Type':<6}{'Status':<8}{'RTT (ms)':<10}")
    print("-" * 70)
    for t in TARGETS:
        rtt = f"{t.last_rtt_ms:.2f}" if t.last_rtt_ms is not None else "-"
        print(f"{t.name:<20}{t.host:<16}{t.type:<6}{t.status:<8}{rtt:<10}")


def main():
    if "--serve" in sys.argv[1:]:
        host = os.environ.get("MONITOR_HOST", "127.0.0.1")
        # Listen before the first check, so a target on this port is not reported down at startup.
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        listener = socket.create_server((host, int(os.environ.get("MONITOR_PORT", "5055"))), family=family)
        app = create_app()
        if app.config["CREDENTIALS"] is None and host not in ("127.0.0.1", "::1", "localhost"):
            raise SystemExit("MONITOR_AUTH_DISABLED needs MONITOR_HOST to be a loopback address.")
        waitress.serve(app, sockets=[listener], ident=None)
        return
    storage.init()
    run_one_cycle()
    print_status()


if __name__ == "__main__":
    main()
