import socket
import subprocess
import threading
import time
import unittest
from datetime import timedelta
from unittest import mock

from helpers import NOW, FakeKube, context, doctor, statuses


def listener(case):
    s = socket.create_server(("127.0.0.1", 0))
    case.addCleanup(s.close)
    return f"127.0.0.1:{s.getsockname()[1]}"


def refused():
    with socket.socket() as s:  # bound but never listening, then released
        s.bind(("127.0.0.1", 0))
        return f"127.0.0.1:{s.getsockname()[1]}"


def check_good(ctx):
    return [doctor.Result("good", "Bien", "ok", "bien")]


def check(fn=check_good, needs=()):
    return doctor.Check("Grupo", frozenset(needs), fn)


class RunnerCase(unittest.TestCase):
    def ctx(self, *targets, kube=None, now=NOW):
        return context(kube, now=now, network={"targets": list(targets)})

    def setUp(self):
        patcher = mock.patch.object(doctor, "find_mullvad", return_value=None)
        self.find_mullvad = patcher.start()
        self.addCleanup(patcher.stop)


class Network(RunnerCase):
    def test_lan_down_is_one_failure_and_rest_unknown(self):
        checks = [check(needs={"lan"}), check(needs={"lan", "kube"})]
        got = doctor.run(self.ctx(refused(), refused()), checks)
        self.assertEqual(
            [(r.id, r.status) for r in got],
            [("network.lan", "fail"), ("cluster.api", "unknown"),
             ("good", "unknown"), ("good", "unknown")],
        )

    def test_checks_without_needs_still_run_when_lan_is_down(self):
        got = doctor.run(self.ctx(refused()), [check()])
        self.assertIn(("good", "ok"), statuses(got))

    def test_one_reachable_target_is_enough(self):
        got = doctor.check_network(self.ctx(refused(), listener(self)))
        self.assertEqual(statuses(got), [("network.lan", "ok")])

    def test_mullvad_block_gives_exact_fix(self):
        self.find_mullvad.return_value = "/bin/mullvad"
        answer = subprocess.CompletedProcess([], 0, "Local network sharing setting: block\n", "")
        with mock.patch.object(doctor.subprocess, "run", return_value=answer) as called:
            got = doctor.check_network(self.ctx(refused()))
        self.assertEqual(got[0].fix, "mullvad lan set allow")
        self.assertEqual(called.call_args.args[0], ["/bin/mullvad", "lan", "get"])

    def test_mullvad_allowing_lan_is_not_blamed(self):
        self.find_mullvad.return_value = "/bin/mullvad"
        answer = subprocess.CompletedProcess([], 0, "Local network sharing setting: allow\n", "")
        with mock.patch.object(doctor.subprocess, "run", return_value=answer):
            got = doctor.check_network(self.ctx(refused()))
        self.assertNotIn("mullvad", got[0].fix)


class Cluster(RunnerCase):
    def run_with(self, kube, now=NOW, checks=None):
        ctx = self.ctx(listener(self), kube=kube, now=now)
        return ctx, doctor.run(ctx, [check(needs={"lan", "kube"})] if checks is None else checks)

    def test_all_good_runs_everything(self):
        _, got = self.run_with(FakeKube())
        self.assertEqual(
            statuses(got), [("network.lan", "ok"), ("cluster.api", "ok"), ("good", "ok")]
        )

    def test_kube_unreachable_is_fail_and_dependents_unknown(self):
        for kind in ("unreachable", "timeout", "bad-response"):
            with self.subTest(kind):
                _, got = self.run_with(FakeKube(ready=doctor.CheckError(kind, "x")))
                self.assertEqual(statuses(got)[1:], [("cluster.api", "fail"), ("good", "unknown")])

    def test_webs_do_not_wait_for_an_api_known_to_be_down(self):
        kube = FakeKube(ready=doctor.CheckError("timeout", "x"))
        kube.items = mock.Mock(side_effect=AssertionError("API was queried"))
        ctx = self.ctx(listener(self), kube=kube)
        ctx.cfg["webs"] = {"fallback": ["www.example.com"]}
        with mock.patch.object(doctor, "probe_web", return_value=(200, NOW + timedelta(days=60))):
            got = doctor.run(ctx, [check(doctor.check_webs)])
        self.assertEqual(statuses(got)[-1], ("webs", "ok"))

    def test_kube_rejecting_token_is_unknown_not_fail(self):
        _, got = self.run_with(FakeKube(ready=doctor.CheckError("denied", "x")))
        self.assertEqual(statuses(got)[1:], [("cluster.api", "unknown"), ("good", "unknown")])

    def test_certificate_problem_on_the_api_is_unknown_not_fail(self):
        for kind in ("certificate", "not-yet-valid", "expired"):
            with self.subTest(kind):
                _, got = self.run_with(FakeKube(ready=doctor.CheckError(kind, "x")))
                self.assertEqual(statuses(got)[1:], [("cluster.api", "unknown"), ("good", "unknown")])
                self.assertIn("hora", got[1].fix)

    def test_now_uses_api_time_and_warns_on_clock_skew(self):
        ctx, got = self.run_with(FakeKube(server_now=NOW), now=NOW - timedelta(minutes=6))
        self.assertEqual(ctx.now, NOW)
        self.assertFalse(ctx.clock_ok)
        self.assertIn(("network.clock", "warn"), statuses(got))

    def test_small_clock_difference_is_ignored(self):
        _, got = self.run_with(FakeKube(server_now=NOW), now=NOW - timedelta(minutes=4))
        self.assertNotIn("network.clock", [r.id for r in got])


class Isolation(RunnerCase):
    def run_one(self, fn, **kw):
        return doctor.run(self.ctx(listener(self)), [check(fn)], **kw)[-1]

    def test_check_error_becomes_unknown_with_its_message(self):
        def check_x(ctx):
            raise doctor.CheckError("denied", "token rechazado")

        got = self.run_one(check_x)
        self.assertEqual((got.id, got.group, got.status), ("x", "Grupo", "unknown"))
        self.assertIn("token rechazado", got.summary)

    def test_unexpected_exception_becomes_unknown_and_hides_details(self):
        def check_x(ctx):
            raise KeyError("tok-123")

        got = self.run_one(check_x)
        self.assertEqual(got.status, "unknown")
        self.assertIn("KeyError", got.summary)
        self.assertNotIn("tok-123", got.summary)

    def test_check_returning_nothing_is_unknown(self):
        self.assertEqual(self.run_one(lambda ctx: []).status, "unknown")

    def test_hung_check_does_not_block(self):
        release = threading.Event()
        self.addCleanup(release.set)

        def check_x(ctx):
            release.wait(10)
            return []

        start = time.monotonic()
        got = self.run_one(check_x, deadline=0.5)
        self.assertLess(time.monotonic() - start, 2)
        self.assertEqual((got.id, got.status), ("x", "unknown"))


if __name__ == "__main__":
    unittest.main()
