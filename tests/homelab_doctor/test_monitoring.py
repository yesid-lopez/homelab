import http.server
import threading
import unittest
from datetime import timedelta
from unittest import mock

from helpers import NOW, FakeKube, context, doctor, statuses


def sample(value, **metric):
    return {"metric": metric, "value": [NOW.timestamp(), str(value)]}


def alert(name, severity, **metric):
    return sample(1, alertname=name, severity=severity, **metric)


WATCHDOG = alert("Watchdog", "none")


class Reboots(unittest.TestCase):
    def run_with(self, **age):
        boot = (NOW - timedelta(**age)).timestamp()
        nodes = [{"metadata": {"name": "n1"}}]
        kube = FakeKube({"/nodes": nodes}, {"node_boot_time_seconds": [sample(boot, instance="n1")]})
        return doctor.check_reboots(context(kube))

    def test_recent_boot_is_warning(self):
        got = self.run_with(minutes=26)
        self.assertEqual(got[0].status, "warn")
        self.assertIn("n1 arrancó hace 26 min", got[0].summary)
        self.assertEqual(got[0].fix, "kubectl describe node n1")

    def test_old_boot_is_ok(self):
        self.assertEqual(self.run_with(hours=3)[0].status, "ok")

    def test_no_data_is_unknown(self):
        with self.assertRaises(doctor.CheckError):
            doctor.check_reboots(context(FakeKube({"/nodes": []}, {"node_boot": []})))

    def test_node_without_data_is_unknown_not_ok(self):
        nodes = [{"metadata": {"name": "n1"}}, {"metadata": {"name": "n2"}}]
        boot = (NOW - timedelta(hours=9)).timestamp()
        kube = FakeKube({"/nodes": nodes}, {"node_boot": [sample(boot, instance="n1")]})
        self.assertEqual(statuses(doctor.check_reboots(context(kube))), [("reboots.n2", "unknown")])


class Alerts(unittest.TestCase):
    def run_with(self, *alerts, **cfg):
        return doctor.check_alerts(context(FakeKube(prom={"ALERTS": list(alerts)}), **cfg))

    def test_severity(self):
        for severity, want in [("critical", "fail"), ("warning", "warn"), ("info", "ok")]:
            with self.subTest(severity):
                self.assertEqual(self.run_with(WATCHDOG, alert("X", severity))[0].status, want)

    def test_missing_watchdog_is_unknown(self):
        with self.assertRaises(doctor.CheckError):
            self.run_with()
        with self.assertRaises(doctor.CheckError):
            self.run_with(alert("X", "warning"))

    def test_alerts_covered_elsewhere_or_ignored_are_skipped(self):
        got = self.run_with(
            WATCHDOG,
            alert("KubeJobFailed", "warning"),
            alert("KubeCPUOvercommit", "warning"),
            ignoreAlerts=["KubeCPUOvercommit"],
        )
        self.assertEqual(statuses(got), [("alerts", "ok")])

    def test_same_alert_many_times_is_one_line_with_worst_severity(self):
        got = self.run_with(WATCHDOG, alert("X", "warning", pod="a"), alert("X", "critical", pod="b"))
        self.assertEqual(statuses(got), [("alerts.X", "fail")])
        self.assertIn("(2)", got[0].summary)


class Delivery(unittest.TestCase):
    def run_with(self, *samples):
        kube = FakeKube(prom={"alertmanager_notifications_failed_total": list(samples)})
        return doctor.check_alert_delivery(context(kube))

    def test_delivery(self):
        self.assertEqual(self.run_with(sample(3.01))[0].status, "warn")
        self.assertEqual(self.run_with(sample(0))[0].status, "ok")

    def test_no_data_or_nan_is_unknown(self):
        for samples in [(), (sample("NaN"),)]:
            with self.subTest(samples), self.assertRaises(doctor.CheckError):
                self.run_with(*samples)


class Agents(unittest.TestCase):
    def serve(self, status, body):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(status)
                self.end_headers()
                self.wfile.write(body.encode())

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        return {"name": "Bot", "url": f"http://127.0.0.1:{server.server_port}/ready"}

    def test_agents(self):
        for status, body, want in [
            (200, '{"ready": true}', "ok"),
            (200, '{"status": "ready", "uptime": "1h"}', "ok"),
            (200, '{"ready": false}', "fail"),
            (200, "<html>", "fail"),
            (200, "[]", "fail"),
            (503, '{"ready": true}', "fail"),
        ]:
            with self.subTest(status=status, body=body):
                got = doctor.check_agents(context(agents=[self.serve(status, body)]))
                self.assertEqual(statuses(got), [("agents.Bot", want)])

    def test_agent_down_does_not_hide_the_other(self):
        down = {"name": "Off", "url": "http://127.0.0.1:1/ready"}
        got = doctor.check_agents(context(agents=[down, self.serve(200, '{"ready": true}')]))
        self.assertEqual(statuses(got), [("agents.Off", "fail"), ("agents.Bot", "ok")])

    def test_proxy_settings_are_ignored(self):
        with mock.patch.dict("os.environ", {"http_proxy": "http://127.0.0.1:1", "no_proxy": ""}):
            got = doctor.check_agents(context(agents=[self.serve(200, '{"ready": true}')]))
        self.assertEqual(got[0].status, "ok")

    def test_no_agents_configured_is_unknown(self):
        with self.assertRaises(doctor.CheckError):
            doctor.check_agents(context(agents=[]))


if __name__ == "__main__":
    unittest.main()
