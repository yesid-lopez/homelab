#!/usr/bin/env python3
"""Read-only health check for the whole homelab.

Exit codes: 0 all good, 1 warnings, 2 failures, 3 something could not be
checked. Anything that could not be checked is reported as unknown, never as
good. Suggested fixes are printed, never run.
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import stat
import sys
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

DEFAULT_CONFIG = Path.home() / ".config" / "homelab-doctor" / "config.json"
REQUIRED_CONFIG = {
    "network": ["targets"],
    "kubernetes": ["server", "caData", "token"],
    "proxmox": ["server", "fingerprint", "token", "expectedVms"],
}
ICONS = {"ok": "✅", "warn": "⚠️ ", "fail": "❌", "unknown": "❓"}
# Worst first. A known failure outranks an unknown, which outranks a warning.
SEVERITY = ["fail", "unknown", "warn", "ok"]
EXIT_CODES = {"ok": 0, "warn": 1, "fail": 2, "unknown": 3}


class ConfigError(Exception):
    """The message is shown to the user, so it must never contain secrets."""


@dataclass(frozen=True)
class Result:
    id: str
    group: str
    status: str  # ok | warn | fail | unknown
    summary: str
    fix: str | None = None


def load_config(path: Path) -> dict:
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode & 0o077:
            raise ConfigError(f"Otros usuarios pueden leer {path}. Ejecuta: chmod 600 {path}")
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"No existe la configuración {path}") from None
    except OSError as error:
        raise ConfigError(f"No se puede leer {path}: {error.strerror}") from None
    except ValueError:
        raise ConfigError(f"{path} no es un JSON válido") from None
    if not isinstance(cfg, dict):
        raise ConfigError(f"{path} debe contener un objeto JSON")
    for section, keys in REQUIRED_CONFIG.items():
        for key in keys:
            if not isinstance(cfg.get(section), dict) or not cfg[section].get(key):
                raise ConfigError(f"Falta {section}.{key} en {path}")
    return cfg


def overall(results: list[Result]) -> str:
    present = {r.status for r in results}
    return next((s for s in SEVERITY if s in present), "unknown")


def exit_code(results: list[Result]) -> int:
    return EXIT_CODES[overall(results)]


def render_text(results: list[Result]) -> str:
    width = max((len(r.group) for r in results), default=0)
    lines = []
    for r in results:
        lines.append(f"{ICONS[r.status]} {r.group:<{width}}  {r.summary}")
        if r.fix:
            lines.append(f"   {'':<{width}}  → {r.fix}")
    count = {s: sum(r.status == s for r in results) for s in SEVERITY}
    lines += [
        "",
        f"RESULTADO: {count['fail']} fallos, {count['warn']} avisos, "
        f"{count['unknown']} sin comprobar",
    ]
    return "\n".join(lines)


def render_json(results: list[Result], host: str, now: datetime) -> str:
    return json.dumps(
        {
            "schemaVersion": 1,
            "generatedAt": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "host": host,
            "status": overall(results),
            "checks": [asdict(r) for r in results],
        },
        ensure_ascii=False,
        indent=2,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="homelab-doctor", description="Revisa el homelab en modo solo lectura."
    )
    parser.add_argument("--json", action="store_true", help="salida para agentes")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    try:
        args = parser.parse_args(argv)
    except SystemExit as stop:
        # argparse exits with 2 on bad usage, which here would mean "failures".
        return EXIT_CODES["unknown"] if stop.code else 0

    now = datetime.now(UTC)
    try:
        load_config(args.config)
        results: list[Result] = []
    except ConfigError as error:
        results = [Result("config", "Config", "unknown", str(error))]
    except Exception as error:  # an uncaught crash would exit 1, i.e. "warnings"
        results = [
            Result("internal", "Doctor", "unknown", f"Error interno: {type(error).__name__}")
        ]
    if args.json:
        print(render_json(results, socket.gethostname(), now))
    else:
        print(render_text(results))
    return exit_code(results)


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    sys.stderr.flush()
    # Skip interpreter shutdown, which would wait for any check still hanging.
    os._exit(code)
