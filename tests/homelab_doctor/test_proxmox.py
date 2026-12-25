import unittest

from helpers import context, doctor, statuses


class FakeProxmox:
    def __init__(self, guests, configs=None):
        self.guests, self.configs = guests, configs or {}

    def get(self, path):
        if isinstance(self.guests, Exception):
            raise self.guests
        if path == "/cluster/resources?type=vm":
            return self.guests
        answer = self.configs[path]
        if isinstance(answer, Exception):
            raise answer
        return answer


def guest(name="bot", vmid=101, status="running", kind="qemu"):
    return {"name": name, "vmid": vmid, "status": status, "type": kind, "node": "pve"}


class Proxmox(unittest.TestCase):
    def run_with(self, guests, configs=None, expected=("bot",)):
        cfg = {"expectedVms": list(expected)}
        return doctor.check_proxmox(context(proxmox=FakeProxmox(guests, configs), proxmox_cfg=cfg))

    def config(self, vmid=101, kind="qemu", **values):
        return {f"/nodes/pve/{kind}/{vmid}/config": values}

    def test_running_with_onboot_is_ok(self):
        got = self.run_with([guest()], self.config(onboot=1))
        self.assertEqual(statuses(got), [("proxmox", "ok")])

    def test_stopped_vm_is_failure_with_fix(self):
        got = self.run_with([guest(status="stopped")], self.config(onboot=1))
        self.assertEqual(statuses(got), [("proxmox.bot", "fail")])
        self.assertEqual(got[0].fix, "En Proxmox: qm start 101")

    def test_other_states_are_not_called_switched_off(self):
        for status, want in [("unknown", "unknown"), (None, "unknown"), ("paused", "fail")]:
            with self.subTest(status):
                got = self.run_with([guest(status=status)], self.config(onboot=1))
                self.assertEqual(statuses(got), [("proxmox.bot", want)])
                self.assertNotIn("apagada", got[0].summary)
                self.assertNotIn("start", got[0].fix or "")

    def test_missing_or_zero_onboot_is_warning_with_fix(self):
        for values in ({}, {"onboot": 0}):
            with self.subTest(values):
                got = self.run_with([guest()], self.config(**values))
                self.assertEqual(statuses(got), [("proxmox.bot.onboot", "warn")])
                self.assertEqual(got[0].fix, "En Proxmox: qm set 101 --onboot 1")

    def test_stopped_and_without_onboot_reports_both(self):
        got = self.run_with([guest(status="stopped")], self.config())
        self.assertEqual([r.status for r in got], ["fail", "warn"])

    def test_containers_use_pct(self):
        got = self.run_with([guest(status="stopped", kind="lxc")], self.config(kind="lxc"))
        self.assertEqual(
            [r.fix for r in got],
            ["En Proxmox: pct start 101", "En Proxmox: pct set 101 --onboot 1"],
        )

    def test_missing_vm_or_empty_list_is_unknown_and_mentions_permission(self):
        for guests in ([], [guest("other")]):
            with self.subTest(guests):
                got = self.run_with(guests, self.config(onboot=1))
                self.assertEqual(statuses(got), [("proxmox.bot", "unknown")])
                self.assertIn("permiso", got[0].summary)

    def test_unexpected_guests_are_ignored(self):
        got = self.run_with([guest(), guest("old", 102, "stopped")], self.config(onboot=1))
        self.assertEqual(statuses(got), [("proxmox", "ok")])

    def test_unreadable_config_does_not_hide_the_rest(self):
        denied = doctor.CheckError("denied", "x")
        configs = {"/nodes/pve/qemu/101/config": denied} | self.config(102)
        guests = [guest(), guest("home", 102, "stopped")]
        got = self.run_with(guests, configs, expected=("bot", "home"))
        self.assertEqual(
            statuses(got),
            [("proxmox.bot.onboot", "unknown"), ("proxmox.home", "fail"),
             ("proxmox.home.onboot", "warn")],
        )

    def test_host_down_is_failure_but_rejected_token_is_unknown(self):
        for kind, want in [("unreachable", "fail"), ("timeout", "fail")]:
            with self.subTest(kind):
                got = self.run_with(doctor.CheckError(kind, "x"))
                self.assertEqual(statuses(got), [("proxmox", want)])
        for kind in ("denied", "bad-response"):
            with self.subTest(kind), self.assertRaises(doctor.CheckError):
                self.run_with(doctor.CheckError(kind, "x"))


if __name__ == "__main__":
    unittest.main()
