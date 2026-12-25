"""Unit tests. Every probe and outgoing alert is mocked, so nothing is sent to the network."""
import csv
import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import alerts
import metrics
import monitor
import storage

LOGIN = {"MONITOR_USER": "alice", "MONITOR_PASSWORD": "test-only-password"}
AUTH = tuple(LOGIN.values())
PRIVATE_PATHS = ("/", "/api/status", "/api/history", "/api/incidents", "/metrics")


def reply(loss=0.0, rtt=5.0):
    return SimpleNamespace(packet_loss=loss, avg_rtt=rtt)


class MonitorTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.target = monitor.Target(name="gateway", host="192.0.2.1", type="ping")
        self.ping = mock.Mock(return_value=reply())
        self.connect = mock.MagicMock()
        self.urlopen = mock.MagicMock()
        self.clock = 1_800_000_000.0
        for patch in (
            mock.patch.object(monitor, "TARGETS", [self.target]),
            mock.patch.object(monitor, "LOG_PATH", self.folder / "logs" / "status_log.csv"),
            mock.patch.object(monitor, "ALERT_COOLDOWN_SECONDS", 300),
            mock.patch.object(storage, "DB_PATH", self.folder / "data" / "monitor.db"),
            mock.patch.object(alerts, "LOG_PATH", self.folder / "logs" / "alerts.log"),
            mock.patch.object(alerts.urllib.request, "urlopen", self.urlopen),
            mock.patch.object(monitor, "ping", self.ping),
            mock.patch.object(monitor.socket, "create_connection", self.connect),
            mock.patch.dict(monitor.os.environ, LOGIN),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        for name in ("ENV", "MONITOR_AUTH_DISABLED", "MONITOR_HOST", "MONITOR_PORT", "MONITOR_CSV_LOG",
                     "MONITOR_WEBHOOK_URL", "TG_TOKEN", "TG_CHAT_ID"):
            monitor.os.environ.pop(name, None)
        monitor.logging.disable(monitor.logging.CRITICAL)
        self.addCleanup(monitor.logging.disable, monitor.logging.NOTSET)
        storage.init()
        metrics.reset()

    def client(self):
        with mock.patch.object(monitor.Prober, "run"):
            return monitor.create_app().test_client()

    def probe(self, up, after=10):
        """Run one cycle `after` seconds later with the target up or down."""
        self.clock += after
        self.ping.return_value = reply(loss=0.0 if up else 1.0)
        with mock.patch.object(monitor.time, "time", return_value=self.clock):
            monitor.run_one_cycle()

    def sent(self):
        path = alerts.LOG_PATH
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        return [line[1:line.index("]")] for line in lines]

    # ---------- login ----------

    def test_server_refuses_to_start_without_a_real_login(self):
        for change in ({"MONITOR_USER": ""}, {"MONITOR_PASSWORD": ""},
                       {"MONITOR_PASSWORD": "ChangeThisPassword"},
                       {"MONITOR_PASSWORD": "ChangeThisPassword", "ENV": "production"},
                       {"MONITOR_AUTH_DISABLED": "true", "ENV": "production"},
                       {"MONITOR_AUTH_DISABLED": "yes", "MONITOR_PASSWORD": ""}):
            with self.subTest(change), mock.patch.dict(monitor.os.environ, change):
                with self.assertRaises(RuntimeError):
                    self.client()

    def test_pages_need_the_configured_login(self):
        client = self.client()
        for path in PRIVATE_PATHS:
            with self.subTest(path):
                self.assertEqual(client.get(path).status_code, 401)
                for wrong in (("alice", "wrong"), ("bob", LOGIN["MONITOR_PASSWORD"]), ("admin", "ChangeThisPassword")):
                    self.assertEqual(client.get(path, auth=wrong).status_code, 401)
                self.assertEqual(client.get(path, auth=AUTH).status_code, 200)

    def test_login_can_be_disabled_only_on_loopback(self):
        with mock.patch.dict(monitor.os.environ, {"MONITOR_AUTH_DISABLED": "true"}), \
                mock.patch.object(monitor.Prober, "run"), \
                mock.patch.object(monitor.waitress, "serve") as serve, \
                mock.patch.object(monitor.socket, "create_server"), \
                mock.patch.object(monitor.sys, "argv", ["monitor.py", "--serve"]):
            self.assertEqual(monitor.create_app().test_client().get("/api/status").status_code, 200)
            monitor.main()
            serve.assert_called_once()
            monitor.os.environ["MONITOR_HOST"] = "0.0.0.0"
            with self.assertRaises(SystemExit):
                monitor.main()
            serve.assert_called_once()

    # ---------- background checks ----------

    def test_page_loads_never_probe(self):
        client = self.client()
        for path in (*PRIVATE_PATHS, "/health"):
            client.get(path, auth=AUTH)
        self.ping.assert_not_called()
        self.connect.assert_not_called()

    def test_pages_respond_while_a_probe_hangs_and_health_reports_a_dead_thread(self):
        probing, release = threading.Event(), threading.Event()

        def slow_ping(*args, **kwargs):
            probing.set()
            release.wait(10)
            return reply()

        self.ping.side_effect = slow_ping
        # SystemExit from sleep ends the probe thread after one cycle.
        with mock.patch.object(monitor.time, "sleep", side_effect=SystemExit):
            client = monitor.create_app().test_client()
            thread = next(t for t in threading.enumerate() if t.name == "probe")
            self.assertTrue(probing.wait(5))
            page = client.get("/api/status", auth=AUTH)
            self.assertEqual(page.json["targets"][0]["status"], "UNKNOWN")
            self.assertEqual(client.get("/health").status_code, 200)
            release.set()
            thread.join(5)
        self.assertEqual(client.get("/health").status_code, 503)
        self.assertEqual(self.target.status, "UP")

    def test_unsaved_result_does_not_stop_other_targets_and_is_reported(self):
        other = monitor.Target(name="other", host="192.0.2.2", type="ping")
        monitor.TARGETS.append(other)
        with mock.patch.object(storage, "record", side_effect=[sqlite3.OperationalError("disk full"), None]):
            self.assertFalse(monitor.run_one_cycle())
        self.assertEqual(other.status, "UP")

        looked = []
        with mock.patch.object(storage, "record", side_effect=sqlite3.OperationalError("disk full")):
            def sleep(_):
                looked.append(client.get("/health"))
                raise SystemExit
            with mock.patch.object(monitor.Prober, "start"):
                app = monitor.create_app()
            client = app.test_client()
            with mock.patch.object(monitor.time, "sleep", side_effect=sleep), \
                    mock.patch.object(monitor.Prober, "is_alive", return_value=True):
                prober = next(c.cell_contents for c in app.view_functions["health"].__closure__)
                with self.assertRaises(SystemExit):
                    prober.run()
        self.assertEqual(looked[0].status_code, 503)

    def test_tcp_check(self):
        target = monitor.Target(name="web", host="192.0.2.3", type="tcp", port=80)
        monitor.check_tcp(target)
        self.assertEqual(target.status, "UP")
        self.connect.side_effect = ConnectionRefusedError("refused")
        monitor.check_tcp(target)
        self.assertEqual((target.status, target.last_error), ("DOWN", "refused"))
        target.port = None
        monitor.check_tcp(target)
        self.assertEqual(target.last_error, "TCP check requires port")

    def test_duplicate_target_names_are_refused(self):
        config = self.folder / "targets.yaml"
        config.write_text("targets:\n" + "  - {name: a, host: 192.0.2.1, type: ping}\n" * 2, encoding="utf-8")
        with mock.patch.object(monitor, "CONFIG_PATH", config), self.assertRaisesRegex(ValueError, "unique"):
            monitor.load_targets()

    # ---------- alerts: once per outage, cooldown, recovery ----------

    def test_alerts_once_per_outage_with_recovery(self):
        for up in (True, False, False, False, True, True):
            self.probe(up)
        self.assertEqual(self.sent(), ["ALERT", "RECOVERY"])
        self.probe(False, after=300)
        self.assertEqual(self.sent(), ["ALERT", "RECOVERY", "ALERT"])

    def test_flapping_within_cooldown_is_silent(self):
        for up in (False, True, False, True, False, True):
            self.probe(up)
        self.assertEqual(self.sent(), ["ALERT", "RECOVERY"])
        self.assertEqual(len(storage.incidents(10)), 3)

    def test_outage_that_outlasts_the_cooldown_still_alerts(self):
        for up in (False, True, False):
            self.probe(up)
        self.assertEqual(self.sent(), ["ALERT", "RECOVERY"])
        self.probe(False, after=300)
        self.probe(False)
        self.probe(True)
        self.assertEqual(self.sent(), ["ALERT", "RECOVERY", "ALERT", "RECOVERY"])

    def test_restart_does_not_repeat_an_alert(self):
        self.probe(False)
        self.target.status = "UNKNOWN"  # what a restarted process starts with
        self.probe(False, after=1000)
        self.assertEqual(self.sent(), ["ALERT"])
        self.probe(True)
        self.assertEqual(self.sent(), ["ALERT", "RECOVERY"])

    # ---------- alert channels ----------

    def test_unconfigured_channels_send_nothing(self):
        self.probe(False)
        self.urlopen.assert_not_called()

    def test_webhook_and_telegram_payloads(self):
        with mock.patch.dict(monitor.os.environ, {"MONITOR_WEBHOOK_URL": "https://hooks.example/x",
                                                  "TG_TOKEN": "token", "TG_CHAT_ID": "42"}):
            self.probe(False)
        hook, telegram = (call.args[0] for call in self.urlopen.call_args_list)
        self.assertEqual(hook.full_url, "https://hooks.example/x")
        event = json.loads(hook.data)
        self.assertEqual((event["event"], event["target"], event["host"], event["error"]),
                         ("ALERT", "gateway", "192.0.2.1", "No reply"))
        self.assertEqual(telegram.full_url, "https://api.telegram.org/bottoken/sendMessage")
        self.assertEqual(json.loads(telegram.data)["chat_id"], "42")

    def test_broken_channel_is_logged_without_its_secret_and_others_still_run(self):
        monitor.logging.disable(monitor.logging.NOTSET)
        self.urlopen.side_effect = OSError("failed for https://api.telegram.org/botSECRET/")
        with mock.patch.dict(monitor.os.environ, {"MONITOR_WEBHOOK_URL": "file:///etc/passwd",
                                                  "TG_TOKEN": "SECRET", "TG_CHAT_ID": "42"}), \
                self.assertLogs(level="ERROR") as logs:
            self.probe(False)
        self.assertEqual(len(logs.output), 2)
        self.assertNotIn("SECRET", "".join(logs.output))
        self.assertEqual(self.urlopen.call_count, 1)  # the file:// webhook was never opened
        self.assertEqual(self.sent(), ["ALERT"])

    # ---------- SQLite ----------

    def test_history_persists_in_wal_mode_with_indexes(self):
        self.probe(True)
        self.probe(False)
        with closing(sqlite3.connect(storage.DB_PATH)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            self.assertEqual(db.execute("SELECT status FROM results ORDER BY ts").fetchall(), [("UP",), ("DOWN",)])
            plan = " ".join(str(row) for row in db.execute(
                "EXPLAIN QUERY PLAN SELECT status FROM results WHERE target = 'a' ORDER BY ts DESC LIMIT 100"))
        self.assertIn("results_target_ts", plan)
        self.assertNotIn("TEMP B-TREE", plan)
        self.assertEqual(storage.uptime_percent("gateway"), 50.0)
        self.assertEqual(storage.uptime_percent("unknown"), 0.0)

    def test_prune_keeps_recent_results_and_open_incidents(self):
        for up in (False, True, False):
            self.probe(up)
        self.probe(False, after=1000)
        storage.prune(self.clock - 500)
        self.assertEqual(len(storage.history(None, 100)), 1)
        [incident] = storage.incidents(10)
        self.assertIsNone(incident["ended"])

    def test_parallel_reads_and_writes(self):
        errors = []

        def work(action):
            try:
                for i in range(25):
                    action(i)
            except Exception as exc:
                errors.append(exc)

        write = lambda n: lambda i: storage.record(float(i), f"t{n}", "UP" if i % 2 else "DOWN", 1.0, None, 0)
        threads = [threading.Thread(target=work, args=(write(n),)) for n in range(3)]
        threads += [threading.Thread(target=work, args=(lambda i: storage.history(None, 50),)) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(errors, [])
        self.assertEqual(len(storage.history(None, 1000)), 75)

    def test_csv_log_is_optional(self):
        self.probe(True)
        self.assertFalse(monitor.LOG_PATH.exists())
        with mock.patch.dict(monitor.os.environ, {"MONITOR_CSV_LOG": "true"}):
            self.probe(True)
        with monitor.LOG_PATH.open(newline="") as f:
            [row] = csv.DictReader(f)
        self.assertEqual((row["name"], row["status"], row["rtt_ms"]), ("gateway", "UP", "5.000"))
        self.assertEqual(datetime.fromisoformat(row["timestamp"]).utcoffset(), timedelta(0))

    # ---------- API ----------

    def test_status_api_and_page(self):
        self.probe(False)
        client = self.client()
        [row] = client.get("/api/status", auth=AUTH).json["targets"]
        self.assertEqual((row["name"], row["status"], row["last_rtt_ms"], row["uptime_percent"]),
                         ("gateway", "DOWN", None, 0.0))
        self.assertEqual(datetime.fromisoformat(row["last_checked"]).timestamp(), self.clock)
        page = client.get("/", auth=AUTH).text
        self.assertIn("gateway", page)
        self.assertIn(row["last_checked"], page)

    def test_history_and_incidents_api(self):
        for up in (True, False, True):
            self.probe(up)
        client = self.client()
        get = lambda path: client.get(path, auth=AUTH)
        rows = get("/api/history?limit=2").json["history"]
        self.assertEqual([r["status"] for r in rows], ["UP", "DOWN"])
        self.assertEqual(len(get("/api/history?target=gateway").json["history"]), 3)
        self.assertEqual(get("/api/history?target=x'%20OR%201=1--").json["history"], [])
        [incident] = get("/api/incidents").json["incidents"]
        self.assertEqual((incident["target"], incident["error"]), ("gateway", "No reply"))
        self.assertLess(incident["started"], incident["ended"])
        for bad in ("0", "1001", "-1", "abc", ""):
            for path in ("/api/history", "/api/incidents"):
                with self.subTest(path=path, limit=bad):
                    self.assertEqual(get(f"{path}?limit={bad}").status_code, 400)

    def metric(self, client, name):
        lines = client.get("/metrics", auth=AUTH).text.splitlines()
        return {line.split()[0]: float(line.split()[1]) for line in lines if line.startswith(name)}

    def test_metrics_count_alerts_and_suppressed_repeats(self):
        client = self.client()
        self.assertEqual(self.metric(client, "target_up"), {})  # nothing is known before the first check
        self.assertEqual(self.metric(client, "alerts_fired_total"), {'alerts_fired_total{target="gateway"}': 0})
        for up in (True, False, False, False, True, False):  # the second outage is inside the cooldown
            self.probe(up)
        for name, value in (("target_up", 0), ("probe_errors_total", 4), ("alerts_fired_total", 1),
                            ("alerts_deduped_total", 3)):
            with self.subTest(name):
                self.assertEqual(self.metric(client, name), {f'{name}{{target="gateway"}}': value})
        self.assertEqual(self.metric(client, "target_rtt_ms"), {})
        self.probe(True)
        self.assertEqual(self.metric(client, "target_rtt_ms"), {'target_rtt_ms{target="gateway"}': 5})

    def test_metrics_count_unsaved_results_once(self):
        self.ping.return_value = reply(loss=1.0)
        with mock.patch.object(storage, "record", side_effect=sqlite3.OperationalError("disk full")):
            monitor.run_one_cycle()
        self.assertEqual(self.metric(self.client(), "probe_errors_total"), {'probe_errors_total{target="gateway"}': 1})

    def test_metric_labels_are_escaped(self):
        row = {"name": 'a"b\\c\nd', "status": "UP", "last_rtt_ms": 1.0}
        self.assertIn('target_up{target="a\\"b\\\\c\\nd"} 1\n', metrics.render([row], True))

    def test_health_reveals_nothing_about_targets(self):
        self.assertNotIn("192.0.2.1", self.client().get("/health").text)

    def test_listens_on_localhost_5055_before_the_first_check(self):
        steps = mock.Mock()
        with mock.patch.object(monitor.Prober, "start", steps.first_check), \
                mock.patch.object(monitor.socket, "create_server", steps.listen), \
                mock.patch.object(monitor.waitress, "serve", steps.serve), \
                mock.patch.object(monitor.sys, "argv", ["monitor.py", "--serve"]):
            monitor.main()
        self.assertEqual(steps.mock_calls, [
            mock.call.listen(("127.0.0.1", 5055), family=monitor.socket.AF_INET),
            mock.call.first_check(),
            mock.call.serve(mock.ANY, sockets=[steps.listen.return_value], ident=None)])


if __name__ == "__main__":
    unittest.main()
