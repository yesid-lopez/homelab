#!/usr/bin/env python3
"""Read-only health check for the whole homelab.

Exit codes: 0 all good, 1 warnings, 2 failures, 3 something could not be
checked. Anything that could not be checked is reported as unknown, never as
good. Suggested fixes are printed, never run.
"""
from __future__ import annotations

import sys

# Before the other imports: on an old Python they fail, and Python would exit
# with 1, which here means "warnings".
if sys.version_info < (3, 11):
    print("homelab-doctor necesita Python 3.11 o posterior", file=sys.stderr)
    sys.exit(3)

import argparse
import base64
import hashlib
import http.client
import json
import math
import os
import shutil
import socket
import ssl
import stat
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from contextlib import closing, contextmanager, suppress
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
# (namespace, cronjob, max hours since the last success). Same limits as
# apps/production/public-status-api.
WATCHED_BACKUPS = [
    ("longhorn-system", "backup-daily", 26),
    ("longhorn-system", "snapshot-daily", 26),
    ("minio", "minio-mirror-backup", 12),
    ("etcd-backup", "etcd-snapshot-offsite", 26),
    ("etcd-backup", "sealed-secrets-keys-offsite", 26),
]
POSTGRES_BACKUP_MAX_HOURS = 26
RECENT_BOOT = timedelta(hours=2)
# Always firing by design, or already covered by another check.
SKIP_ALERTS = {
    "Watchdog",
    "InfoInhibitor",
    "KubeJobFailed",
    "NodeRecentlyRebooted",
    "AlertmanagerFailedToSendAlerts",
    "AlertmanagerClusterFailedToSendAlerts",
}
DELIVERY_QUERY = (
    'sum(increase(alertmanager_notifications_failed_total{integration="webhook"}[15m]))'
)
CERTIFICATE_WARNING = timedelta(days=14)
# OpenSSL verify codes that can also mean that the local clock is wrong.
CERTIFICATE_ERRORS = {
    9: ("not-yet-valid", "aún no es válido según la hora de este equipo"),
    10: ("expired", "ha caducado según la hora de este equipo"),
}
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
        # unreachable | timeout | denied | bad-response
        # Certificate rejected: certificate | not-yet-valid | expired
        self.kind = kind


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
    kube_up: bool = True
    clock_ok: bool = True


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


@contextmanager
def readable_errors(where: str):
    """Turn network errors into a CheckError without leaking request details."""
    try:
        yield
    except TimeoutError:
        raise CheckError("timeout", f"{where} no respondió a tiempo") from None
    except ssl.SSLCertVerificationError as error:
        kind, problem = CERTIFICATE_ERRORS.get(error.verify_code, ("certificate", "no es válido"))
        raise CheckError(kind, f"El certificado de {where} {problem}") from None
    except ssl.SSLError:
        raise CheckError("bad-response", f"Falló la conexión segura con {where}") from None
    except OSError:
        raise CheckError("unreachable", f"No se puede conectar con {where}") from None
    except (http.client.HTTPException, ValueError):
        raise CheckError("bad-response", f"{where} dio una respuesta inválida") from None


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
    with readable_errors(where), closing(connection):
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
        if error.kind in ("certificate", "not-yet-valid", "expired"):  # it did answer
            fix = "Comprueba la hora de este equipo (date) y kubernetes.caData en la configuración"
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
    ctx.clock_ok = False
    minutes = int(skew.total_seconds() // 60)
    summary = f"El reloj de este equipo difiere {minutes} min del cluster"
    return [Result("network.clock", "Red", "warn", summary, "Corrige la hora de este equipo")]


def key(item: dict) -> tuple[str, str]:
    return item["metadata"].get("namespace", ""), item["metadata"]["name"]


def condition(item: dict, kind: str) -> str | None:
    conditions = item.get("status", {}).get("conditions") or []
    return next((c.get("status") for c in conditions if c.get("type") == kind), None)


def parse_time(value: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except ValueError:
        return None


def require(items: list, what: str) -> list:
    """An empty list where there should be something proves nothing."""
    if not items:
        raise CheckError("bad-response", f"La API no devolvió {what}")
    return items


def hours(delta: timedelta) -> str:
    return f"{delta.total_seconds() / 3600:.0f} h"


def check_nodes(ctx: Context) -> list[Result]:
    nodes = require(ctx.kube.items("/api/v1/nodes"), "ningún nodo")
    down = [n["metadata"]["name"] for n in nodes if condition(n, "Ready") != "True"]
    if down:
        return [
            Result(f"nodes.{n}", "Nodos", "fail", f"{n} no está listo", f"kubectl describe node {n}")
            for n in down
        ]
    return [Result("nodes", "Nodos", "ok", f"{len(nodes)}/{len(nodes)} listos")]


def check_workloads(ctx: Context) -> list[Result]:
    results, total = [], 0
    for kind in ("deployment", "statefulset", "daemonset"):
        for item in ctx.kube.items(f"/apis/apps/v1/{kind}s"):
            total += 1
            ns, name = key(item)
            status = item.get("status", {})
            if kind == "daemonset":
                want, have = status.get("desiredNumberScheduled", 0), status.get("numberReady", 0)
            else:
                want, have = item["spec"].get("replicas", 1), status.get("readyReplicas", 0)
            if have < want:
                summary = f"{ns}/{name}: {have}/{want} réplicas listas"
                fix = f"kubectl -n {ns} describe {kind} {name}"
                results.append(Result(f"workloads.{ns}.{name}", "Workloads", "fail", summary, fix))
    if not total:
        raise CheckError("bad-response", "La API no devolvió ningún workload")

    last_success = {
        key(c): parse_time(c.get("status", {}).get("lastSuccessfulTime"))
        for c in ctx.kube.items("/apis/batch/v1/cronjobs")
    }
    watched = {(ns, name) for ns, name, _ in WATCHED_BACKUPS}
    failed: dict[tuple[str, str], str] = {}  # CronJob or standalone Job -> last failed Job
    for job in ctx.kube.items("/apis/batch/v1/jobs"):
        if condition(job, "Failed") != "True":
            continue
        ns, name = key(job)
        owners = job["metadata"].get("ownerReferences") or []
        source = (ns, next((o["name"] for o in owners if o.get("kind") == "CronJob"), name))
        created = parse_time(job["metadata"].get("creationTimestamp"))
        recovered = last_success.get(source)
        if source in watched or (recovered and created and recovered > created):
            continue
        failed[source] = name
    for (ns, source), job_name in failed.items():
        results.append(
            Result(
                f"jobs.{ns}.{source}",
                "Workloads",
                "warn",
                f"{ns}/{source}: job fallido sin una ejecución correcta posterior",
                f"kubectl -n {ns} describe job {job_name}",
            )
        )
    return results or [Result("workloads", "Workloads", "ok", f"{total} workloads, 0 caídos")]


def check_flux(ctx: Context) -> list[Result]:
    results, total = [], 0
    for kind, path in (
        ("kustomization", "/apis/kustomize.toolkit.fluxcd.io/v1/kustomizations"),
        ("helmrelease", "/apis/helm.toolkit.fluxcd.io/v2/helmreleases"),
    ):
        for item in ctx.kube.items(path):
            total += 1
            ns, name = key(item)
            ready = condition(item, "Ready")
            if item["spec"].get("suspend"):
                status, text, verb = "warn", "suspendido", "resume"
            elif ready == "True":
                continue
            elif ready == "False":
                status, text, verb = "fail", "no está listo", "reconcile"
            else:
                status, text, verb = "warn", "todavía se está aplicando", "reconcile"
            fix = f"flux {verb} {kind} {name} -n {ns}"
            results.append(
                Result(f"flux.{kind}.{ns}.{name}", "Flux", status, f"{kind} {name}: {text}", fix)
            )
    if not total:
        raise CheckError("bad-response", "La API no devolvió ningún recurso de Flux")
    return results or [Result("flux", "Flux", "ok", f"{total}/{total} sincronizados")]


def check_longhorn(ctx: Context) -> list[Result]:
    base = "/apis/longhorn.io/v1beta2/namespaces/longhorn-system"
    volumes = require(ctx.kube.items(f"{base}/volumes"), "ningún volumen")
    targets = require(ctx.kube.items(f"{base}/backuptargets"), "ningún destino de backups")
    results = []
    for volume in volumes:
        name = volume["metadata"]["name"]
        status = volume.get("status", {})
        health = status.get("robustness")
        # Longhorn cannot rate a detached volume, so "unknown" is normal there.
        if health == "healthy" or (health == "unknown" and status.get("state") == "detached"):
            continue
        level = "fail" if health == "faulted" else "warn"
        fix = f"kubectl -n longhorn-system describe volumes.longhorn.io {name}"
        summary = f"Volumen {name}: {health or 'sin estado'}"
        results.append(Result(f"longhorn.volume.{name}", "Longhorn", level, summary, fix))
    for target in targets:
        if target.get("status", {}).get("available") is not True:
            name = target["metadata"]["name"]
            fix = f"kubectl -n longhorn-system describe backuptargets.longhorn.io {name}"
            summary = f"El destino de backups {name} no está disponible"
            results.append(Result(f"longhorn.target.{name}", "Longhorn", "fail", summary, fix))
    count = len(volumes)
    return results or [Result("longhorn", "Longhorn", "ok", f"{count}/{count} volúmenes sanos")]


POSTGRES_API = "/apis/postgresql.cnpg.io/v1"


def check_postgres(ctx: Context) -> list[Result]:
    clusters = require(ctx.kube.items(f"{POSTGRES_API}/clusters"), "ningún Postgres")
    results = []
    for cluster in clusters:
        ns, name = key(cluster)
        want = cluster["spec"].get("instances", 1)
        have = cluster.get("status", {}).get("readyInstances", 0)
        fix = f"kubectl -n {ns} describe clusters.postgresql.cnpg.io {name}"
        if have < want:
            summary = f"{name}: {have}/{want} instancias listas"
            results.append(Result(f"postgres.{ns}.{name}", "Postgres", "fail", summary, fix))
            continue
        archiving = condition(cluster, "ContinuousArchiving")
        if archiving == "False":
            summary = f"{name}: el archivado de WAL está parado"
            results.append(Result(f"postgres.{ns}.{name}", "Postgres", "warn", summary, fix))
        elif archiving != "True":
            summary = f"{name}: no se sabe si el archivado de WAL funciona"
            results.append(Result(f"postgres.{ns}.{name}", "Postgres", "unknown", summary, fix))
    return results or [Result("postgres", "Postgres", "ok", f"{len(clusters)}/{len(clusters)} sanos")]


def rate_backup(
    ctx: Context, good: datetime | None, last_run_failed: bool, max_hours: int
) -> tuple[str, str]:
    if good is None:
        return "fail", "no hay ningún backup bueno"
    age = ctx.now - good
    if age > timedelta(hours=max_hours):
        return "fail", f"el último bueno es de hace {hours(age)} (máximo {max_hours} h)"
    if last_run_failed:
        return "warn", f"falló la última ejecución; el último bueno es de hace {hours(age)}"
    return "ok", ""


def check_backups(ctx: Context) -> list[Result]:
    results = []

    def add(id_: str, name: str, status: str, text: str, fix: str) -> None:
        if status != "ok":
            results.append(Result(f"backups.{id_}", "Backups", status, f"{name}: {text}", fix))

    cronjobs = {key(c): c for c in ctx.kube.items("/apis/batch/v1/cronjobs")}
    for ns, name, max_hours in WATCHED_BACKUPS:
        cronjob = cronjobs.get((ns, name))
        if cronjob is None:
            add(f"{ns}.{name}", name, "fail", "no existe el CronJob", f"kubectl -n {ns} get cronjobs")
            continue
        state = cronjob.get("status", {})
        good = parse_time(state.get("lastSuccessfulTime"))
        started = parse_time(state.get("lastScheduleTime"))
        last_failed = bool(good and started and started > good and not state.get("active"))
        status, text = rate_backup(ctx, good, last_failed, max_hours)
        fix = f"kubectl -n {ns} create job --from=cronjob/{name} {name}-manual"
        if status == "ok" and cronjob.get("spec", {}).get("suspend"):
            status, text = "warn", "el CronJob está suspendido"
            fix = f"kubectl -n {ns} describe cronjob {name}"
        add(f"{ns}.{name}", name, status, text, fix)

    # Cluster.status.lastSuccessfulBackup goes stale with the Barman plugin, so
    # only the Backup objects are trusted.
    clusters = require(ctx.kube.items(f"{POSTGRES_API}/clusters"), "ningún Postgres")
    backups = ctx.kube.items(f"{POSTGRES_API}/backups")
    for ns, name in map(key, clusters):
        good, failed = None, None
        for backup in backups:
            if key(backup)[0] != ns or backup["spec"]["cluster"]["name"] != name:
                continue
            state = backup.get("status", {})
            if state.get("phase") == "completed":
                stopped = parse_time(state.get("stoppedAt"))
                good = max(filter(None, (good, stopped)), default=None)
            elif state.get("phase") == "failed":
                created = parse_time(backup["metadata"].get("creationTimestamp"))
                failed = max(filter(None, (failed, created)), default=None)
        last_failed = bool(good and failed and failed > good)
        status, text = rate_backup(ctx, good, last_failed, POSTGRES_BACKUP_MAX_HOURS)
        add(f"{ns}.{name}", name, status, text, f"kubectl -n {ns} get backups.postgresql.cnpg.io")

    total = len(WATCHED_BACKUPS) + len(clusters)
    return results or [Result("backups", "Backups", "ok", f"{total}/{total} recientes")]


def check_reboots(ctx: Context) -> list[Result]:
    samples = require(ctx.kube.prom("node_boot_time_seconds"), "la hora de arranque de los nodos")
    nodes = {n["metadata"]["name"] for n in ctx.kube.items("/api/v1/nodes")}
    silent = sorted(nodes - {s["metric"].get("instance") for s in samples})
    results = [
        Result(f"reboots.{node}", "Reinicios", "unknown", f"{node}: Prometheus no tiene datos")
        for node in silent
    ]
    for sample in samples:
        node = sample["metric"].get("instance", "?")
        age = ctx.now - datetime.fromtimestamp(float(sample["value"][1]), UTC)
        if age < RECENT_BOOT:
            summary = f"{node} arrancó hace {age.total_seconds() / 60:.0f} min"
            results.append(
                Result(f"reboots.{node}", "Reinicios", "warn", summary, f"kubectl describe node {node}")
            )
    return results or [Result("reboots", "Reinicios", "ok", "Ninguno en las últimas 2 h")]


def check_alerts(ctx: Context) -> list[Result]:
    firing = ctx.kube.prom('ALERTS{alertstate="firing"}')
    names = [a["metric"].get("alertname", "?") for a in firing]
    if "Watchdog" not in names:  # it always fires while Prometheus evaluates rules
        raise CheckError("bad-response", "Prometheus no está evaluando las alertas")
    skip = SKIP_ALERTS | set(ctx.cfg.get("ignoreAlerts", []))
    worst: dict[str, str] = {}
    for name, alert in zip(names, firing, strict=True):
        level = {"critical": "fail", "warning": "warn"}.get(alert["metric"].get("severity"))
        if level and name not in skip:
            worst[name] = min(level, worst.get(name, "ok"), key=SEVERITY.index)
    if not worst:
        return [Result("alerts", "Alertas", "ok", "Ninguna alerta activa")]
    fix = "Revisa la alerta en Grafana"
    return [
        Result(f"alerts.{name}", "Alertas", level, f"{name} activa ({names.count(name)})", fix)
        for name, level in worst.items()
    ]


def check_alert_delivery(ctx: Context) -> list[Result]:
    samples = require(ctx.kube.prom(DELIVERY_QUERY), "los envíos de Alertmanager")
    failures = float(samples[0]["value"][1])
    if math.isnan(failures):
        raise CheckError("bad-response", "La API no devolvió los envíos de Alertmanager")
    if failures > 0:
        fix = "kubectl -n prometheus logs alertmanager-kube-prometheus-stack-alertmanager-0"
        summary = "Alertmanager no logra entregar alertas"
        return [Result("alert_delivery", "Envío", "warn", summary, fix)]
    return [Result("alert_delivery", "Envío", "ok", "Sin errores al entregar alertas")]


def agent_is_ready(url: str) -> bool:
    # The agents are on the LAN, so any proxy configured here must not be used.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=5) as response:
            answer = json.loads(response.read())
    except urllib.error.HTTPError as error:
        error.close()
        return False
    except (OSError, ValueError, http.client.HTTPException):
        return False
    return isinstance(answer, dict) and (
        answer.get("ready") is True or answer.get("status") == "ready"
    )


def check_agents(ctx: Context) -> list[Result]:
    agents = ctx.cfg.get("agents")
    if not agents:
        raise CheckError("bad-response", "No hay agentes en la configuración")
    results = []
    for agent in agents:
        name = agent["name"]
        if agent_is_ready(agent["url"]):
            results.append(Result(f"agents.{name}", "Agentes", "ok", f"{name} responde"))
        else:
            fix = f"Comprueba que el equipo de {name} está encendido y su servicio activo"
            results.append(
                Result(f"agents.{name}", "Agentes", "fail", f"{name} no responde bien", fix)
            )
    return results


def check_proxmox(ctx: Context) -> list[Result]:
    try:
        guests = ctx.proxmox.get("/cluster/resources?type=vm")
    except CheckError as error:
        if error.kind in ("unreachable", "timeout"):
            fix = "Comprueba que el host de Proxmox está encendido"
            return [Result("proxmox", "Proxmox", "fail", str(error), fix)]
        raise
    by_name = {g.get("name"): g for g in guests}
    results = []
    for name in ctx.cfg["proxmox"]["expectedVms"]:
        guest = by_name.get(name)
        if guest is None:  # Proxmox hides what the token may not see
            summary = f"{name}: no existe o el token no tiene permiso para verla"
            fix = "En Proxmox: pveum acl list"
            results.append(Result(f"proxmox.{name}", "Proxmox", "unknown", summary, fix))
            continue
        kind, vmid = guest["type"], guest["vmid"]
        tool = "pct" if kind == "lxc" else "qm"
        state = guest.get("status") or "unknown"
        if state == "stopped":
            fix = f"En Proxmox: {tool} start {vmid}"
            results.append(
                Result(f"proxmox.{name}", "Proxmox", "fail", f"{name} está apagada", fix)
            )
        elif state != "running":
            level = "unknown" if state == "unknown" else "fail"
            fix = f"En Proxmox: {tool} status {vmid} --verbose"
            results.append(
                Result(f"proxmox.{name}", "Proxmox", level, f"{name}: estado {state}", fix)
            )
        onboot_id = f"proxmox.{name}.onboot"
        try:
            config = ctx.proxmox.get(f"/nodes/{guest['node']}/{kind}/{vmid}/config")
        except CheckError as error:
            results.append(Result(onboot_id, "Proxmox", "unknown", f"{name}: {error}"))
            continue
        if not config.get("onboot"):
            fix = f"En Proxmox: {tool} set {vmid} --onboot 1"
            summary = f'{name} no tiene "Start at boot"'
            results.append(Result(onboot_id, "Proxmox", "warn", summary, fix))
    count = len(ctx.cfg["proxmox"]["expectedVms"])
    return results or [Result("proxmox", "Proxmox", "ok", f"{count}/{count} VMs encendidas")]


def probe_web(
    host: str, timeout: float = 4, context: ssl.SSLContext | None = None
) -> tuple[int, datetime]:
    """HTTP status of the home page and when the certificate expires."""
    context = context or ssl.create_default_context()
    connection = http.client.HTTPSConnection(host, timeout=timeout, context=context)
    with readable_errors(host), closing(connection):
        connection.connect()
        expires = ssl.cert_time_to_seconds(connection.sock.getpeercert()["notAfter"])
        connection.request("GET", "/", headers={"User-Agent": "homelab-doctor"})
        return connection.getresponse().status, datetime.fromtimestamp(expires, UTC)


def check_webs(ctx: Context) -> list[Result]:
    webs = ctx.cfg.get("webs", {})
    results = []
    try:
        if not ctx.kube_up:
            raise CheckError("unreachable", "La API de Kubernetes no responde")
        source = ""
        ingresses = ctx.kube.items("/apis/networking.k8s.io/v1/ingresses")
        rules = [r for i in ingresses for r in i.get("spec", {}).get("rules") or []]
        hosts = {r["host"] for r in rules if r.get("host")}
    except CheckError as error:
        if ctx.kube_up:  # otherwise cluster.api already reports it
            summary = f"No se pudo leer la lista de webs: {error}"
            results.append(Result("webs.list", "Webs", "unknown", summary))
        hosts, source = set(webs.get("fallback", [])), " (lista de respaldo)"
    hosts = require(sorted(hosts - set(webs.get("ignore", []))), "ninguna web que revisar")

    def attempt(host: str) -> tuple[str, str]:
        try:
            status, expires = probe_web(host)
        except CheckError as error:
            clock = error.kind == "not-yet-valid" or (error.kind == "expired" and not ctx.clock_ok)
            return ("clock" if clock else "fail"), str(error)
        if status >= 500:
            return "fail", f"{host} respondió HTTP {status}"
        if expires - ctx.now < CERTIFICATE_WARNING:
            return "warn", f"El certificado de {host} caduca el {expires:%Y-%m-%d}"
        return "ok", ""

    # More connections at once cause false timeouts on slow links.
    with ThreadPoolExecutor(max_workers=8) as pool:
        outcome = dict(zip(hosts, pool.map(attempt, hosts), strict=True))
        failed = [h for h in hosts if outcome[h][0] == "fail"]
        # Retrying a widespread outage would only run out of time.
        if len(failed) <= 8:
            outcome |= zip(failed, pool.map(attempt, failed), strict=True)
            failed = [h for h in hosts if outcome[h][0] == "fail"]

    if len(failed) == len(hosts):
        fix = "Comprueba internet, el router y kubectl -n nginx-ingress-controller get pods"
        summary = f"No responde ninguna web{source}"
        return [*results, Result("webs", "Webs", "fail", summary, fix)]
    fixes = {"fail": "kubectl get ingress,pods -A", "warn": "kubectl get certificates -A"}
    problems = [
        Result(f"webs.{host}", "Webs", status, text, fixes[status])
        for host, (status, text) in outcome.items()
        if status in fixes
    ]
    count = len(hosts)
    unclear = sum(status == "clock" for status, _ in outcome.values())
    if unclear:
        summary = f"{unclear} webs sin comprobar: la hora de este equipo parece incorrecta"
        fix = "Corrige la hora de este equipo"
        problems.append(Result("webs.clock", "Webs", "unknown", summary, fix))
    good = Result("webs", "Webs", "ok", f"{count}/{count} responden{source}")
    return results + (problems or [good])


LAN = frozenset({"lan"})
CLUSTER = frozenset({"lan", "kube"})
CHECKS = [
    Check("Nodos", CLUSTER, check_nodes),
    Check("Workloads", CLUSTER, check_workloads),
    Check("Flux", CLUSTER, check_flux),
    Check("Longhorn", CLUSTER, check_longhorn),
    Check("Postgres", CLUSTER, check_postgres),
    Check("Backups", CLUSTER, check_backups),
    Check("Reinicios", CLUSTER, check_reboots),
    Check("Alertas", CLUSTER, check_alerts),
    Check("Envío", CLUSTER, check_alert_delivery),
    Check("Proxmox", LAN, check_proxmox),
    Check("Agentes", LAN, check_agents),
    Check("Webs", frozenset(), check_webs),
]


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

        ctx.kube_up = "kube" not in missing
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
    # Python would exit with 1 on its own errors, which here means "warnings".
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        code = main()
        sys.stdout.flush()
        sys.stderr.flush()
    except BaseException as error:
        code = EXIT_CODES["unknown"]
        with suppress(Exception):
            print(f"Error interno: {type(error).__name__}", file=sys.stderr, flush=True)
    # Skip interpreter shutdown, which would wait for any check still hanging.
    os._exit(code)
