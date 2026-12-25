#!/usr/bin/env python3
"""Read-only health check for the whole homelab.

Exit codes: 0 all good, 1 warnings, 2 failures, 3 something could not be
checked. Anything that could not be checked is reported as unknown, never as
good. Suggested fixes are printed, never run.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import http.client
import json
import os
import socket
import ssl
import stat
import sys
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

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
PROMETHEUS = (
    "/api/v1/namespaces/prometheus/services/"
    "http:kube-prometheus-stack-prometheus:9090/proxy/api/v1/query?query="
)


class ConfigError(Exception):
    """The message is shown to the user, so it must never contain secrets."""


class CheckError(Exception):
    """A request that gave no usable answer. The message never holds secrets."""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind  # unreachable | timeout | denied | bad-response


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


def https_get(
    server: str,
    path: str,
    authorization: str,
    context: ssl.SSLContext,
    timeout: float,
    fingerprint: str | None = None,
) -> tuple[http.client.HTTPResponse, bytes]:
    """GET that sends the credential only after the server has been verified."""
    url = urlsplit(server)
    where = url.hostname
    connection = http.client.HTTPSConnection(
        url.hostname, url.port or 443, timeout=timeout, context=context
    )
    try:
        connection.connect()
        if fingerprint is not None:
            certificate = connection.sock.getpeercert(binary_form=True)
            if hashlib.sha256(certificate).hexdigest() != fingerprint:
                raise CheckError(
                    "bad-response", f"El certificado de {where} no coincide con la huella guardada"
                )
        connection.request("GET", path, headers={"Authorization": authorization})
        response = connection.getresponse()
        body = response.read()
    except TimeoutError:
        raise CheckError("timeout", f"{where} no respondió a tiempo") from None
    except ssl.SSLError:
        raise CheckError("bad-response", f"El certificado de {where} no es válido") from None
    except OSError:
        raise CheckError("unreachable", f"No se puede conectar con {where}") from None
    except (http.client.HTTPException, ValueError):
        raise CheckError("bad-response", f"{where} dio una respuesta inválida") from None
    finally:
        connection.close()
    if response.status in (401, 403):
        raise CheckError("denied", f"{where} rechazó el token (HTTP {response.status})")
    if response.status != 200:
        raise CheckError("bad-response", f"{where} respondió HTTP {response.status}")
    return response, body


def parse_object(body: bytes, where: str) -> dict:
    try:
        data = json.loads(body)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise CheckError("bad-response", f"{where} dio una respuesta inválida")
    return data


class KubeClient:
    def __init__(self, cfg: dict, timeout: float = 6):
        self.server = cfg["server"]
        self.timeout = timeout
        self.server_now: datetime | None = None
        self._authorization = f"Bearer {cfg['token'].strip()}"
        try:
            ca = base64.b64decode(cfg["caData"], validate=True).decode()
            self._context = ssl.create_default_context(cadata=ca)
        except (ValueError, ssl.SSLError):
            raise ConfigError("kubernetes.caData no es un certificado válido") from None

    def _get(self, path: str) -> bytes:
        response, body = https_get(
            self.server, path, self._authorization, self._context, self.timeout
        )
        try:
            self.server_now = parsedate_to_datetime(response.headers["Date"])
        except (TypeError, ValueError):
            pass  # no usable Date header: keep the previous value
        return body

    def ready(self) -> None:
        self._get("/readyz")

    def get(self, path: str) -> dict:
        return parse_object(self._get(path), "La API de Kubernetes")

    def items(self, path: str) -> list[dict]:
        items = self.get(path).get("items")
        if not isinstance(items, list):
            raise CheckError("bad-response", "La API de Kubernetes dio una respuesta inválida")
        return items

    def prom(self, query: str) -> list[dict]:
        answer = self.get(PROMETHEUS + quote(query, safe=""))
        result = (answer.get("data") or {}).get("result")
        if answer.get("status") != "success" or not isinstance(result, list):
            raise CheckError("bad-response", "Prometheus dio una respuesta inválida")
        return result


class ProxmoxClient:
    def __init__(self, cfg: dict, timeout: float = 6):
        self.server = cfg["server"]
        self.timeout = timeout
        self._authorization = f"PVEAPIToken={cfg['token'].strip()}"
        self._fingerprint = cfg["fingerprint"].replace(":", "").strip().lower()
        # Proxmox signs its own certificate, so it is pinned by fingerprint.
        self._context = ssl.create_default_context()
        self._context.check_hostname = False
        self._context.verify_mode = ssl.CERT_NONE

    def get(self, path: str) -> Any:
        _, body = https_get(
            self.server,
            "/api2/json" + path,
            self._authorization,
            self._context,
            self.timeout,
            self._fingerprint,
        )
        answer = parse_object(body, "Proxmox")
        if "data" not in answer:
            raise CheckError("bad-response", "Proxmox dio una respuesta inválida")
        return answer["data"]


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
