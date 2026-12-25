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
import shutil
import socket
import ssl
import stat
import subprocess
import sys
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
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
MULLVAD_APP = "/Applications/Mullvad VPN.app/Contents/Resources/mullvad"
MAX_CLOCK_SKEW = timedelta(minutes=5)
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


@dataclass
class Context:
    cfg: dict
    kube: KubeClient
    proxmox: ProxmoxClient
    now: datetime  # taken from the API server when it answers


@dataclass(frozen=True)
class Check:
    group: str
    needs: frozenset[str]  # "lan", "kube"
    fn: Callable[[Context], list[Result]]

    @property
    def id(self) -> str:
        return self.fn.__name__.removeprefix("check_")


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


def can_connect(target: str, timeout: float = 3) -> bool:
    """A refused connection counts as unreachable: that is how a VPN blocks the LAN."""
    host, _, port = target.rpartition(":")
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except (OSError, ValueError):
        return False


def find_mullvad() -> str | None:
    if sys.platform != "darwin":
        return None
    return shutil.which("mullvad") or (MULLVAD_APP if os.path.exists(MULLVAD_APP) else None)


def mullvad_blocks_lan() -> bool:
    binary = find_mullvad()
    if not binary:
        return False
    try:
        answer = subprocess.run([binary, "lan", "get"], capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return False
    return "block" in answer.stdout


def check_network(ctx: Context) -> list[Result]:
    targets = ctx.cfg["network"]["targets"]
    with ThreadPoolExecutor(len(targets)) as pool:
        if any(pool.map(can_connect, targets)):
            return [Result("network.lan", "Red", "ok", "LAN accesible")]
    if mullvad_blocks_lan():
        summary, fix = "Mullvad bloquea la red local", "mullvad lan set allow"
    else:
        summary = "No hay acceso a la LAN"
        fix = "Comprueba que estás en la red de casa y que ninguna VPN la bloquea"
    return [Result("network.lan", "Red", "fail", summary, fix)]


def check_kube_api(ctx: Context) -> list[Result]:
    try:
        ctx.kube.ready()
    except CheckError as error:
        if error.kind == "denied":
            fix = "Renueva kubernetes.token en la configuración"
            return [Result("cluster.api", "Cluster", "unknown", str(error), fix)]
        fix = "En el nodo master: sudo systemctl status k3s"
        return [Result("cluster.api", "Cluster", "fail", str(error), fix)]
    return [Result("cluster.api", "Cluster", "ok", "La API de Kubernetes responde")]


def adopt_server_time(ctx: Context) -> list[Result]:
    """Ages use the server clock: a Raspberry Pi can boot with the wrong time."""
    if ctx.kube.server_now is None:
        return []
    skew = abs(ctx.kube.server_now - ctx.now)
    ctx.now = ctx.kube.server_now
    if skew <= MAX_CLOCK_SKEW:
        return []
    minutes = int(skew.total_seconds() // 60)
    summary = f"El reloj de este equipo difiere {minutes} min del cluster"
    return [Result("network.clock", "Red", "warn", summary, "timedatectl status")]


CHECKS: list[Check] = []


def run(ctx: Context, checks: list[Check], deadline: float = 25) -> list[Result]:
    end = time.monotonic() + deadline
    pool = ThreadPoolExecutor(max_workers=32)

    def collect(check: Check, future: Future) -> list[Result]:
        try:
            results = future.result(timeout=max(0, end - time.monotonic()))
            problem = "La comprobación no devolvió nada"
        except FutureTimeout:
            results, problem = [], "No terminó a tiempo"
        except CheckError as error:
            results, problem = [], str(error)
        except Exception as error:
            results, problem = [], f"Error interno: {type(error).__name__}"
        return results or [Result(check.id, check.group, "unknown", problem)]

    def run_now(check: Check) -> list[Result]:
        return collect(check, pool.submit(check.fn, ctx))

    try:
        results = run_now(Check("Red", frozenset(), check_network))
        missing = {}
        if results[0].status != "ok":
            missing = dict.fromkeys(("lan", "kube"), "Sin comprobar: no hay acceso a la LAN")
            results.append(Result("cluster.api", "Cluster", "unknown", missing["kube"]))
        else:
            api = run_now(Check("Cluster", frozenset(), check_kube_api))
            if api[0].status == "ok":
                results += adopt_server_time(ctx)
            else:
                missing["kube"] = "Sin comprobar: no hay acceso a la API de Kubernetes"
            results += api

        pending = []
        for check in checks:
            reason = next((missing[n] for n in sorted(check.needs) if n in missing), None)
            pending.append((check, reason, None if reason else pool.submit(check.fn, ctx)))
        for check, reason, future in pending:
            if future is None:
                results.append(Result(check.id, check.group, "unknown", reason))
            else:
                results += collect(check, future)
        return results
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def diagnose(cfg: dict) -> tuple[list[Result], datetime]:
    ctx = Context(
        cfg, KubeClient(cfg["kubernetes"]), ProxmoxClient(cfg["proxmox"]), datetime.now(UTC)
    )
    results = run(ctx, CHECKS)
    return results, ctx.now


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
        results, now = diagnose(load_config(args.config))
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
