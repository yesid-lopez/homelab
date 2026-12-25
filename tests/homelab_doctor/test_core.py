import base64
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helpers import NOW, TlsServer, doctor, run_main


def results(*statuses):
    return [doctor.Result(str(i), "g", s, "") for i, s in enumerate(statuses)]


class ExitCode(unittest.TestCase):
    def test_exit_code_priority(self):
        for statuses, want in [
            (("ok", "ok"), 0),
            (("ok", "warn"), 1),
            (("warn", "unknown"), 3),
            (("unknown", "fail", "warn"), 2),
            ((), 3),
        ]:
            with self.subTest(statuses):
                self.assertEqual(doctor.exit_code(results(*statuses)), want)

    def test_bad_option_exits_3(self):
        code, _, err = run_main(["--nope"])
        self.assertEqual(code, 3)
        self.assertIn("--nope", err)

    def test_help_exits_0(self):
        self.assertEqual(run_main(["--help"])[0], 0)

    def test_crash_exits_3_and_hides_details(self):
        with mock.patch.object(doctor, "load_config", side_effect=RuntimeError("tok-123")):
            code, out, err = run_main([])
        self.assertEqual(code, 3)
        self.assertIn("RuntimeError", out + err)
        self.assertNotIn("tok-123", out + err)


class Config(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "config.json"

    def write(self, text, mode=0o600):
        self.path.write_text(text)
        os.chmod(self.path, mode)

    def test_example_config_is_valid(self):
        example = Path(doctor.__file__).with_name("homelab-doctor.example.json")
        self.write(example.read_text())
        self.assertEqual(doctor.load_config(self.path)["agents"][0]["name"], "OpenClaw")

    def test_config_readable_by_others_is_rejected(self):
        self.write("{}", 0o644)
        with self.assertRaisesRegex(doctor.ConfigError, "chmod 600"):
            doctor.load_config(self.path)

    def test_missing_section_is_named(self):
        self.write('{"network": {"targets": ["192.0.2.1:80"]}}')
        with self.assertRaisesRegex(doctor.ConfigError, "kubernetes"):
            doctor.load_config(self.path)

    def test_invalid_json_does_not_echo_content(self):
        self.write('{"token": "tok-123"')
        with self.assertRaises(doctor.ConfigError) as caught:
            doctor.load_config(self.path)
        self.assertNotIn("tok-123", str(caught.exception))

    def test_config_error_with_json_is_still_json(self):
        code, out, _ = run_main(["--json", "--config", "/no/existe"])
        self.assertEqual(code, 3)
        self.assertEqual(json.loads(out)["checks"][0]["id"], "config")


class EndToEnd(unittest.TestCase):
    def test_real_process_with_everything_down(self):
        server = TlsServer()
        self.addCleanup(server.close)
        nowhere = "127.0.0.1:1"
        config = {
            "network": {"targets": [nowhere]},
            "kubernetes": {
                "server": f"https://{nowhere}",
                "caData": base64.b64encode(server.pem.encode()).decode(),
                "token": "tok-123",
            },
            "proxmox": {"server": f"https://{nowhere}", "fingerprint": "00", "token": "tok-456",
                        "expectedVms": ["bot"]},
            "agents": [{"name": "Bot", "url": f"http://{nowhere}/ready"}],
            "webs": {"fallback": [nowhere]},
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps(config))
            path.chmod(0o600)
            done = subprocess.run(
                [sys.executable, doctor.__file__, "--json", "--config", str(path)],
                capture_output=True, text=True, timeout=20,
            )
        self.assertEqual((done.returncode, done.stderr), (2, ""))
        self.assertNotIn("tok-", done.stdout)
        got = {c["id"]: c["status"] for c in json.loads(done.stdout)["checks"]}
        self.assertEqual(got.pop("network.lan"), "fail")
        self.assertEqual(got.pop("webs"), "fail")
        self.assertEqual(set(got.values()), {"unknown"})


class ProcessErrors(unittest.TestCase):
    """Python exits 1 on its own errors, which here would mean "warnings"."""

    def run_script(self, *argv, **kw):
        return subprocess.run(argv, capture_output=True, text=True, timeout=20, **kw)

    def test_output_error_exits_3(self):
        done = self.run_script(
            "/bin/sh", "-c", f'"{sys.executable}" "{doctor.__file__}" --config /no/existe >&-'
        )
        self.assertEqual(done.returncode, 3)

    def test_ascii_terminal_still_works(self):
        env = os.environ | {"PYTHONIOENCODING": "ascii", "PYTHONUTF8": "0"}
        done = subprocess.run(
            [sys.executable, doctor.__file__, "--config", "/no/existe"],
            capture_output=True, timeout=20, env=env,
        )
        self.assertEqual(done.returncode, 3)
        self.assertIn("❓", done.stdout.decode("utf-8"))

    def test_old_python_exits_3_with_a_clear_message(self):
        program = (
            "import sys, runpy; sys.version_info = (3, 9, 6); "
            f"runpy.run_path({doctor.__file__!r}, run_name='__main__')"
        )
        done = self.run_script(sys.executable, "-c", program)
        self.assertEqual(done.returncode, 3)
        self.assertIn("Python 3.11", done.stderr)
        self.assertNotIn("Traceback", done.stderr)


class Rendering(unittest.TestCase):
    def test_json_shape(self):
        got = doctor.render_json([doctor.Result("a", "g", "fail", "s", "f")], "h", NOW)
        self.assertEqual(
            json.loads(got),
            {
                "schemaVersion": 1,
                "generatedAt": "2026-01-10T12:00:00Z",
                "host": "h",
                "status": "fail",
                "checks": [
                    {"id": "a", "group": "g", "status": "fail", "summary": "s", "fix": "f"}
                ],
            },
        )

    def test_text_shows_fix_and_totals(self):
        got = doctor.render_text(
            [
                doctor.Result("a", "Red", "ok", "LAN accesible"),
                doctor.Result("b", "Proxmox", "fail", "VM apagada", "qm start 101"),
                doctor.Result("c", "Alertas", "unknown", "sin datos"),
            ]
        )
        lines = got.splitlines()
        self.assertTrue(lines[0].startswith("✅ Red"))
        self.assertTrue(lines[1].startswith("❌ Proxmox"))
        self.assertIn("→ qm start 101", lines[2])
        self.assertTrue(lines[3].startswith("❓ Alertas"))
        self.assertEqual(lines[-1], "RESULTADO: 1 fallos, 0 avisos, 1 sin comprobar")


if __name__ == "__main__":
    unittest.main()
