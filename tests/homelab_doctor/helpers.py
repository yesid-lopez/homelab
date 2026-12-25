"""Shared helpers. Every value here is invented: this repo is public."""
import contextlib
import importlib.util
import io
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "homelab-doctor.py"
NOW = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)


def _load():
    spec = importlib.util.spec_from_file_location("homelab_doctor", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up here
    spec.loader.exec_module(module)
    return module


doctor = sys.modules.get("homelab_doctor") or _load()


def ago(**kw) -> str:
    return (NOW - timedelta(**kw)).strftime("%Y-%m-%dT%H:%M:%SZ")


def run_main(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = doctor.main(argv)
    return code, out.getvalue(), err.getvalue()
