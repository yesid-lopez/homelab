import base64
import socket
import ssl
import unittest
from datetime import UTC, datetime

from helpers import TlsServer, doctor

TOKEN = "tok-123"


class ClientCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = TlsServer()
        cls.other = TlsServer()

    @classmethod
    def tearDownClass(cls):
        cls.server.close()
        cls.other.close()

    def setUp(self):
        s = self.server
        s.requests.clear()
        s.status, s.body, s.delay, s.date = 200, "{}", 0, None

    def kube(self, pem=None, url=None, timeout=3):
        ca = base64.b64encode((pem or self.server.pem).encode()).decode()
        return doctor.KubeClient(
            {"server": url or self.server.url, "caData": ca, "token": TOKEN}, timeout=timeout
        )

    def proxmox(self, fingerprint=None, timeout=3):
        return doctor.ProxmoxClient(
            {
                "server": self.server.url,
                "fingerprint": fingerprint or self.server.fingerprint,
                "token": f"doctor@pve!t={TOKEN}",
            },
            timeout=timeout,
        )

    def assertKind(self, kind, call):
        with self.assertRaises(doctor.CheckError) as caught:
            call()
        self.assertEqual(caught.exception.kind, kind)
        self.assertNotIn(TOKEN, str(caught.exception) + repr(caught.exception))


class Kube(ClientCase):
    def test_get_sends_bearer_token_and_parses_json(self):
        self.server.body = '{"items": [{"a": 1}]}'
        self.assertEqual(self.kube().items("/api/v1/nodes"), [{"a": 1}])
        self.assertEqual(self.server.requests, [("/api/v1/nodes", f"Bearer {TOKEN}")])

    def test_401_and_403_are_denied(self):
        for status in (401, 403):
            with self.subTest(status):
                self.server.status = status
                self.assertKind("denied", lambda: self.kube().get("/x"))

    def test_other_errors_are_bad_response(self):
        for status, body in [(500, "{}"), (302, "{}"), (200, "<html>"), (200, "[]")]:
            with self.subTest(status=status, body=body):
                self.server.status, self.server.body = status, body
                self.assertKind("bad-response", lambda: self.kube().get("/x"))

    def test_missing_items_is_bad_response(self):
        self.assertKind("bad-response", lambda: self.kube().items("/x"))

    def test_slow_server_is_timeout(self):
        self.server.delay = 1
        self.assertKind("timeout", lambda: self.kube(timeout=0.3).get("/x"))

    def test_closed_port_is_unreachable(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        url = f"https://127.0.0.1:{port}"
        self.assertKind("unreachable", lambda: self.kube(url=url).get("/x"))

    def test_wrong_ca_is_rejected_before_sending(self):
        self.assertKind("certificate", lambda: self.kube(pem=self.other.pem).get("/x"))
        self.assertEqual(self.server.requests, [])

    def test_certificate_dates_that_do_not_fit_the_clock(self):
        for code, kind in [(9, "not-yet-valid"), (10, "expired"), (18, "certificate")]:
            error = ssl.SSLCertVerificationError("x")
            error.verify_code = code
            with self.subTest(code), self.assertRaises(doctor.CheckError) as caught:
                with doctor.readable_errors("host"):
                    raise error
            self.assertEqual(caught.exception.kind, kind)

    def test_server_now_comes_from_date_header(self):
        self.server.date = "Sat, 10 Jan 2026 12:00:00 GMT"
        client = self.kube()
        client.get("/x")
        self.assertEqual(client.server_now, datetime(2026, 1, 10, 12, 0, tzinfo=UTC))

    def test_ready_accepts_plain_text(self):
        self.server.body = "ok"
        self.kube().ready()
        self.assertEqual(self.server.requests[0][0], "/readyz")

    def test_prom_returns_result_and_escapes_query(self):
        self.server.body = '{"status": "success", "data": {"result": [{"value": [0, "1"]}]}}'
        self.assertEqual(self.kube().prom('up{a="b c"}'), [{"value": [0, "1"]}])
        self.assertTrue(
            self.server.requests[0][0].endswith(":9090/proxy/api/v1/query?query=up%7Ba%3D%22b%20c%22%7D")
        )

    def test_prom_status_error_is_bad_response(self):
        self.server.body = '{"status": "error"}'
        self.assertKind("bad-response", lambda: self.kube().prom("up"))


class Proxmox(ClientCase):
    def test_get_returns_data(self):
        self.server.body = '{"data": [1]}'
        self.assertEqual(self.proxmox().get("/version"), [1])
        self.assertEqual(
            self.server.requests, [("/api2/json/version", f"PVEAPIToken=doctor@pve!t={TOKEN}")]
        )

    def test_wrong_fingerprint_sends_nothing(self):
        self.assertKind(
            "bad-response", lambda: self.proxmox(self.other.fingerprint).get("/version")
        )
        self.assertEqual(self.server.requests, [])

    def test_accepts_fingerprint_with_colons_any_case(self):
        self.server.body = '{"data": {}}'
        f = self.server.fingerprint.upper()
        colons = ":".join(f[i : i + 2] for i in range(0, 64, 2))
        self.assertEqual(self.proxmox(colons).get("/version"), {})


if __name__ == "__main__":
    unittest.main()
