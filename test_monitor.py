"""Unit tests. Every probe is mocked, so nothing is sent to the network."""
import csv
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import monitor

LOGIN = {"MONITOR_USER": "alice", "MONITOR_PASSWORD": "test-only-password"}


def reply(loss=0.0, rtt=5.0):
    return SimpleNamespace(packet_loss=loss, avg_rtt=rtt)


class MonitorTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.logs = Path(folder.name) / "logs"
        self.target = monitor.Target(name="gateway", host="192.0.2.1", type="ping")
        self.ping = mock.Mock(return_value=reply())
        self.connect = mock.MagicMock()
        self.alert = mock.Mock()
        for patch in (
            mock.patch.object(monitor, "TARGETS", [self.target]),
            mock.patch.object(monitor, "LOG_PATH", self.logs / "status_log.csv"),
            mock.patch.object(monitor, "ALERT_LOG_PATH", self.logs / "alerts.log"),
            mock.patch.object(monitor, "ALERT_HOOKS", [monitor.log_alert, self.alert]),
            mock.patch.object(monitor, "ping", self.ping),
            mock.patch.object(monitor.socket, "create_connection", self.connect),
            mock.patch.dict(monitor.os.environ, LOGIN),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        monitor.logging.disable(monitor.logging.CRITICAL)
        self.addCleanup(monitor.logging.disable, monitor.logging.NOTSET)

    def client(self):
        with mock.patch.object(monitor, "probe_forever"):
            return monitor.create_app().test_client()

    def events(self):
        return [call.args[0] for call in self.alert.call_args_list]

    # ---------- login ----------

    def test_server_refuses_to_start_without_a_real_login(self):
        for change in ({"MONITOR_USER": ""}, {"MONITOR_PASSWORD": ""},
                       {"MONITOR_PASSWORD": "ChangeThisPassword"}):
            with self.subTest(change), mock.patch.dict(monitor.os.environ, change):
                with self.assertRaises(RuntimeError):
                    self.client()

    def test_pages_need_the_configured_login(self):
        client = self.client()
        for path in ("/", "/api/status"):
            with self.subTest(path):
                self.assertEqual(client.get(path).status_code, 401)
                self.assertEqual(client.get(path, auth=("alice", "wrong")).status_code, 401)
                self.assertEqual(client.get(path, auth=("admin", "ChangeThisPassword")).status_code, 401)
                self.assertEqual(client.get(path, auth=("bob", LOGIN["MONITOR_PASSWORD"])).status_code, 401)
                self.assertEqual(client.get(path, auth=tuple(LOGIN.values())).status_code, 200)

    # ---------- background checks ----------

    def test_page_loads_never_probe(self):
        client = self.client()
        for path in ("/", "/api/status", "/health"):
            client.get(path, auth=tuple(LOGIN.values()))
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
            page = client.get("/api/status", auth=tuple(LOGIN.values()))
            self.assertEqual(page.json["targets"][0]["status"], "UNKNOWN")
            self.assertEqual(client.get("/health").status_code, 200)
            release.set()
            thread.join(5)
        self.assertEqual(client.get("/health").status_code, 503)
        self.assertEqual(self.target.status, "UP")

    def test_one_failing_target_does_not_stop_the_others(self):
        other = monitor.Target(name="other", host="192.0.2.2", type="ping")
        monitor.TARGETS.append(other)
        with mock.patch.object(monitor, "log_result", side_effect=[OSError("disk full"), None]):
            monitor.run_one_cycle()
        self.assertEqual(other.status, "UP")

    # ---------- results ----------

    def test_health_reveals_nothing_about_targets(self):
        self.assertNotIn("192.0.2.1", self.client().get("/health").text)

    def test_status_api_and_page_show_results_in_utc(self):
        self.ping.return_value = reply(loss=1.0, rtt=0.0)
        monitor.run_one_cycle()
        client = self.client()
        row = client.get("/api/status", auth=tuple(LOGIN.values())).json["targets"][0]
        self.assertEqual((row["name"], row["status"], row["last_rtt_ms"], row["uptime_percent"]),
                         ("gateway", "DOWN", None, 0.0))
        self.assertEqual(datetime.fromisoformat(row["last_checked"]).utcoffset(), timedelta(0))
        page = client.get("/", auth=tuple(LOGIN.values())).text
        self.assertIn("gateway", page)
        self.assertIn(row["last_checked"], page)

    def test_csv_log_has_utc_timestamps(self):
        monitor.run_one_cycle()
        with monitor.LOG_PATH.open(newline="") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual((rows[0]["name"], rows[0]["status"], rows[0]["rtt_ms"]), ("gateway", "UP", "5.000"))
        self.assertEqual(datetime.fromisoformat(rows[0]["timestamp"]).utcoffset(), timedelta(0))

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

    # ---------- alerts ----------

    def test_alerts_fire_once_per_change(self):
        for loss in (0, 1, 1, 1, 0, 0, 1):
            self.ping.return_value = reply(loss=float(loss))
            monitor.run_one_cycle()
        self.assertEqual(self.events(), ["ALERT", "RECOVERY", "ALERT"])
        self.assertEqual(len(monitor.ALERT_LOG_PATH.read_text(encoding="utf-8").splitlines()), 3)

    def test_target_already_down_at_startup_alerts_once(self):
        self.ping.side_effect = OSError("unreachable")
        monitor.run_one_cycle()
        monitor.run_one_cycle()
        self.assertEqual(self.events(), ["ALERT"])

    def test_broken_hook_does_not_block_other_hooks_or_logging(self):
        monitor.ALERT_HOOKS.insert(0, mock.Mock(side_effect=RuntimeError("boom")))
        self.ping.side_effect = OSError("unreachable")
        monitor.run_one_cycle()
        self.assertEqual(self.events(), ["ALERT"])
        self.assertTrue(monitor.LOG_PATH.exists())

    # ---------- defaults ----------

    def test_serves_on_localhost_5055_by_default(self):
        app = mock.Mock()
        with mock.patch.object(monitor, "create_app", return_value=app), \
                mock.patch.object(monitor.sys, "argv", ["monitor.py", "--serve"]):
            monitor.os.environ.pop("MONITOR_HOST", None)
            monitor.os.environ.pop("MONITOR_PORT", None)
            monitor.main()
        app.run.assert_called_once_with(host="127.0.0.1", port=5055)


if __name__ == "__main__":
    unittest.main()
