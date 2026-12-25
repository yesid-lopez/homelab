import collections
import ssl
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock

from helpers import NOW, FakeKube, TlsServer, context, doctor, statuses

GOOD = (200, NOW + timedelta(days=60))


def ingress(*hosts):
    return {"metadata": {"name": "i", "namespace": "demo"}, "spec": {"rules": [{"host": h} for h in hosts]}}


class Webs(unittest.TestCase):
    def run_with(self, answers, items=None, clock_ok=True, **webs):
        """answers: host -> list of outcomes, one per attempt; the last one repeats."""
        self.calls = collections.Counter()

        def probe(host):
            outcomes = answers[host]
            outcome = outcomes[min(self.calls[host], len(outcomes) - 1)]
            self.calls[host] += 1
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        if items is None:
            items = [ingress(*answers)]
        with mock.patch.object(doctor, "probe_web", side_effect=probe):
            ctx = context(FakeKube({"/ingresses": items}), webs=webs)
            ctx.clock_ok = clock_ok
            return doctor.check_webs(ctx)

    def test_any_answer_below_500_is_ok(self):
        for code in (200, 302, 403, 404):
            with self.subTest(code):
                got = self.run_with({"a.example.com": [(code, GOOD[1])]})
                self.assertEqual(statuses(got), [("webs", "ok")])

    def three(self, *bad):
        return {"a.example.com": list(bad), "b.example.com": [GOOD], "c.example.com": [GOOD]}

    def test_502_is_failure(self):
        got = self.run_with(self.three((502, GOOD[1])))
        self.assertEqual(statuses(got), [("webs.a.example.com", "fail")])
        self.assertIn("502", got[0].summary)

    def test_one_retry(self):
        down = doctor.CheckError("timeout", "x")
        self.assertEqual(statuses(self.run_with(self.three(down, GOOD))), [("webs", "ok")])
        self.assertEqual(self.calls["b.example.com"], 1)
        got = self.run_with(self.three(down))
        self.assertEqual(statuses(got), [("webs.a.example.com", "fail")])
        self.assertEqual(self.calls["a.example.com"], 2)

    def test_everything_down_is_one_line_without_retrying(self):
        down = doctor.CheckError("timeout", "x")
        got = self.run_with({f"{i}.example.com": [down] for i in range(9)})
        self.assertEqual(statuses(got), [("webs", "fail")])
        self.assertEqual(self.calls["0.example.com"], 1)

    def test_a_short_list_is_always_retried(self):
        down = doctor.CheckError("timeout", "x")
        got = self.run_with({"a.example.com": [down, GOOD]})
        self.assertEqual(statuses(got), [("webs", "ok")])

    def test_wrong_local_clock_is_not_a_failed_site(self):
        early = doctor.CheckError("not-yet-valid", "x")
        got = self.run_with({"a.example.com": [early], "b.example.com": [early]})
        self.assertEqual(statuses(got), [("webs.clock", "unknown")])

    def test_expired_certificate_is_failure_unless_the_clock_is_wrong(self):
        expired = doctor.CheckError("expired", "x")
        self.assertEqual(self.run_with(self.three(expired))[0].status, "fail")
        got = self.run_with(self.three(expired), clock_ok=False)
        self.assertEqual(statuses(got), [("webs.clock", "unknown")])

    def test_unreadable_ingress_list_is_unknown_while_the_api_is_up(self):
        kube = FakeKube({"/ingresses": doctor.CheckError("denied", "rechazado")})
        with mock.patch.object(doctor, "probe_web", return_value=GOOD):
            got = doctor.check_webs(context(kube, webs={"fallback": ["www.example.com"]}))
        self.assertEqual(statuses(got), [("webs.list", "unknown"), ("webs", "ok")])

    def test_certificate_about_to_expire(self):
        for days, want in [(13, "warn"), (15, "ok")]:
            with self.subTest(days):
                got = self.run_with({"a.example.com": [(200, NOW + timedelta(days=days))]})
                self.assertEqual(got[0].status, want)

    def test_ingress_without_rules_or_host_is_skipped(self):
        items = [{"metadata": {"name": "t"}, "spec": {"ingressClassName": "tailscale"}},
                 {"metadata": {"name": "u"}, "spec": {"rules": [{}]}}, ingress("a.example.com")]
        got = self.run_with({"a.example.com": [GOOD]}, items=items)
        self.assertEqual(statuses(got), [("webs", "ok")])

    def test_ignored_and_repeated_hosts(self):
        items = [ingress("a.example.com", "b.example.com"), ingress("a.example.com")]
        self.run_with({"a.example.com": [GOOD]}, items=items, ignore=["b.example.com"])
        self.assertEqual(self.calls, {"a.example.com": 1})

    def test_uses_fallback_when_the_api_is_down(self):
        ctx = context(webs={"fallback": ["www.example.com"]})
        ctx.kube_up = False
        with mock.patch.object(doctor, "probe_web", return_value=GOOD) as probe:
            got = doctor.check_webs(ctx)
        probe.assert_called_once_with("www.example.com")
        self.assertEqual(got[0].status, "ok")
        self.assertIn("lista de respaldo", got[0].summary)

    def test_nothing_to_check_is_unknown(self):
        with self.assertRaises(doctor.CheckError):
            self.run_with({}, items=[])


class Probe(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = TlsServer()
        cls.host = cls.server.url.removeprefix("https://")

    @classmethod
    def tearDownClass(cls):
        cls.server.close()

    def test_returns_status_and_certificate_expiry(self):
        self.server.status = 404
        trusted = ssl.create_default_context(cadata=self.server.pem)
        status, expires = doctor.probe_web(self.host, context=trusted)
        self.assertEqual(status, 404)
        self.assertAlmostEqual((expires - datetime.now(UTC)).days, 29, delta=1)

    def test_untrusted_certificate_is_rejected(self):
        with self.assertRaisesRegex(doctor.CheckError, "certificado"):
            doctor.probe_web(self.host)


if __name__ == "__main__":
    unittest.main()
