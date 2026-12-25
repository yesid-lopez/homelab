# Homelab Doctor Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Un comando de solo lectura que diga, en menos de 30 segundos, si todo el homelab está bien.

**Architecture:** Un archivo de Python con tres piezas: clientes HTTPS (Kubernetes y Proxmox), comprobaciones que devuelven `Result`, y un ejecutor que las corre en paralelo respetando dependencias. El acceso al cluster es una ServiceAccount por equipo, desplegada con Flux.

**Tech Stack:** Python ≥ 3.11 (solo biblioteca estándar), `unittest`, Kustomize, Flux.

**Spec:** `docs/superpowers/specs/2026-12-25-homelab-doctor-design.md`

## Global Constraints

- Solo biblioteca estándar, compatible con Python 3.11. Un archivo: `scripts/homelab-doctor.py`.
- Solo lectura: todas las peticiones son `GET`. El doctor nunca ejecuta los arreglos que sugiere.
- Timeout, 401, 403, respuesta inválida o lista vacía inesperada → `unknown`, nunca `ok`.
- Códigos de salida: `0` bien, `1` avisos, `2` fallos, `3` sin fallos pero algo sin comprobar. Prioridad: 2 > 3 > 1 > 0.
- TLS siempre verificado: CA del cluster en Kubernetes, huella SHA-256 en Proxmox.
- Ningún token en salidas ni errores. Repo público: sin tokens, sin direcciones reales y con respuestas de prueba inventadas (`192.0.2.x`, `example.com`).
- Textos para el usuario en español. Nada se sube directo a `main`: siempre PR.
- Trabajar en un worktree aparte: Cursor usa el mismo directorio.

## Review Focus

1. **Error interno del script:** Python sale con `1` y `argparse` con `2`, que aquí significan "avisos" y "fallos". Deben salir con `3`. (Tarea 1)
2. **Token de Proxmox sin permisos:** Proxmox devuelve una lista vacía, no un error. La VM esperada sale `unknown` con la pista del permiso. (Tarea 6)
3. **Reloj incorrecto en la Raspberry tras un corte:** las antigüedades se calculan con la hora de la API de Kubernetes, no con la local. (Tarea 2)
4. **DNS colgado:** no obedece al timeout del socket. El programa debe terminar igual antes de 30 s. (Tarea 3)
5. **Ingress sin reglas:** existe uno, de clase `tailscale`. Se ignora sin romper la comprobación. (Tarea 7)

## Archivos

| Archivo | Para qué |
|---|---|
| `infrastructure/configs/homelab-doctor/{kustomization,namespace,serviceaccounts,rbac,tokens}.yaml` | Accesos de solo lectura |
| `infrastructure/configs/kustomization.yaml` | Añadir `homelab-doctor` |
| `scripts/homelab-doctor.py` | El doctor |
| `scripts/homelab-doctor.example.json` | Configuración de ejemplo |
| `tests/homelab_doctor/helpers.py` y `test_*.py` | Pruebas |
| `Makefile`, `.gitignore`, `README.md`, `.github/workflows/validate.yaml` | Integración |

---

## PR 1: accesos

### Task 0: ServiceAccounts y permisos

**Files:** Create: los cinco de `infrastructure/configs/homelab-doctor/`. Modify: `infrastructure/configs/kustomization.yaml`.

**Interfaces:** Produces: namespace `homelab-doctor`; ServiceAccounts `mac`, `lulaclaw`, `luloclaw`; Secrets `mac-token`, `lulaclaw-token`, `luloclaw-token`.

- [ ] **Step 1: Escribir los manifiestos**

`rbac.yaml`: ClusterRole `homelab-doctor-readonly` con verbos `get` y `list`, enlazado a las tres cuentas:

| apiGroup | resources |
|---|---|
| `""` | `nodes` |
| `apps` | `deployments`, `statefulsets`, `daemonsets` |
| `batch` | `jobs`, `cronjobs` |
| `networking.k8s.io` | `ingresses` |
| `kustomize.toolkit.fluxcd.io` | `kustomizations` |
| `helm.toolkit.fluxcd.io` | `helmreleases` |
| `longhorn.io` | `volumes`, `backuptargets` |
| `postgresql.cnpg.io` | `clusters`, `backups` |

Más un Role y su RoleBinding en el namespace `prometheus`:

```yaml
rules:
  - apiGroups: [""]
    resources: ["services/proxy"]
    resourceNames: ["http:kube-prometheus-stack-prometheus:9090"]
    verbs: ["get"]
```

`tokens.yaml`: tres Secrets de tipo `kubernetes.io/service-account-token` con la anotación `kubernetes.io/service-account.name` y **sin** `data` ni `stringData`. Un comentario explica que no contienen ningún secreto. El nombre del archivo evita el patrón `*secret*` de `.gitignore`.

- [ ] **Step 2: Validar**

Run: `kustomize build infrastructure/configs | kubectl apply --dry-run=server -f - | grep doctor`
Expected: todos los recursos salen como `created (server dry run)`. Los que dependen del namespace nuevo pueden dar `namespaces "homelab-doctor" not found`; es el único error admitido.

Run: `git grep -nE '^\s*(data|stringData|token):' infrastructure/configs/homelab-doctor`
Expected: sin resultados.

- [ ] **Step 3: Commit y PR** `feat: add read-only access for homelab doctor`

- [ ] **Step 4: Tras el merge, comprobar permisos**

```bash
SA=system:serviceaccount:homelab-doctor:luloclaw
kubectl auth can-i list nodes --as=$SA                 # yes
kubectl auth can-i list backups.postgresql.cnpg.io -A --as=$SA  # yes
kubectl auth can-i get secrets -A --as=$SA             # no
kubectl auth can-i list configmaps -A --as=$SA         # no
kubectl auth can-i delete pods -A --as=$SA             # no
kubectl auth can-i create services/proxy -n prometheus --as=$SA  # no
```

---

## PR 2: el doctor

### Task 1: Núcleo, configuración y salida

**Files:** Create: `scripts/homelab-doctor.py`, `scripts/homelab-doctor.example.json`, `tests/homelab_doctor/helpers.py`, `tests/homelab_doctor/test_core.py`.

**Interfaces:** Produces:

```python
@dataclass(frozen=True)
class Result: id: str; group: str; status: str; summary: str; fix: str | None = None
# status: "ok" | "warn" | "fail" | "unknown"
class ConfigError(Exception)
def load_config(path: Path) -> dict
def overall(results: list[Result]) -> str
def exit_code(results: list[Result]) -> int
def render_text(results: list[Result]) -> str
def render_json(results: list[Result], host: str, now: datetime) -> str
def main(argv: list[str] | None = None) -> int      # opciones: --json, --config RUTA
```

`helpers.py` produce `doctor` (el módulo, cargado con `importlib` y registrado en `sys.modules` para que funcionen las dataclasses), `NOW = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)` y `ago(**kw) -> str`, que da una fecha ISO con `Z`.

Configuración, igual que el ejemplo del repo:

```json
{
  "network": {"targets": ["192.0.2.1:80", "192.0.2.10:8006"], "publicProbe": "https://example.com"},
  "kubernetes": {"server": "https://192.0.2.20:6443", "caData": "<PEM en base64>", "token": "<token>"},
  "proxmox": {"server": "https://192.0.2.10:8006", "fingerprint": "<SHA-256>", "token": "doctor@pve!mac=<uuid>", "expectedVms": ["agent-vm", "homeassistant"]},
  "agents": [{"name": "OpenClaw", "url": "http://192.0.2.30:18789/ready"}],
  "webs": {"fallback": ["www.example.com"], "ignore": []},
  "ignoreAlerts": ["KubeCPUOvercommit", "KubeMemoryOvercommit"]
}
```

- [ ] **Step 1: Pruebas que fallan**

```python
def test_exit_code_priority(self):
    r = lambda *s: [doctor.Result(str(i), "g", x, "") for i, x in enumerate(s)]
    self.assertEqual(doctor.exit_code(r("ok", "ok")), 0)
    self.assertEqual(doctor.exit_code(r("ok", "warn")), 1)
    self.assertEqual(doctor.exit_code(r("warn", "unknown")), 3)
    self.assertEqual(doctor.exit_code(r("unknown", "fail", "warn")), 2)
    self.assertEqual(doctor.exit_code([]), 3)

def test_bad_option_exits_3(self):            # argparse saldría con 2
    self.assertEqual(doctor.main(["--nope"]), 3)

def test_crash_exits_3_and_hides_details(self):
    with mock.patch.object(doctor, "load_config", side_effect=RuntimeError("tok-123")):
        code, out, err = run_main([])         # ayuda local que captura stdout y stderr
    self.assertEqual(code, 3); self.assertNotIn("tok-123", out + err)

def test_config_readable_by_others_is_rejected(self):   # modo 0644
    with self.assertRaisesRegex(doctor.ConfigError, "chmod 600"): doctor.load_config(self.path)

def test_config_error_with_json_is_still_json(self):
    code, out, _ = run_main(["--json", "--config", "/no/existe"])
    self.assertEqual(code, 3); self.assertEqual(json.loads(out)["checks"][0]["id"], "config")

def test_json_shape(self):
    d = json.loads(doctor.render_json([doctor.Result("a", "g", "fail", "s", "f")], "h", NOW))
    self.assertEqual(d, {"schemaVersion": 1, "generatedAt": "2026-01-10T12:00:00Z", "host": "h",
        "status": "fail", "checks": [{"id": "a", "group": "g", "status": "fail", "summary": "s", "fix": "f"}]})
```

- [ ] **Step 2:** Run: `python3 -m unittest discover -s tests/homelab_doctor -v`. Expected: FAIL, el script no existe.
- [ ] **Step 3: Implementar.** Ruta por defecto: `~/.config/homelab-doctor/config.json`. Texto: una línea por resultado con ✅ ⚠️ ❌ ❓, el grupo alineado, el arreglo debajo con `→`, y al final `RESULTADO: N fallos, N avisos, N sin comprobar`. Los errores internos muestran solo el tipo de excepción.
- [ ] **Step 4:** Mismo comando. Expected: PASS.
- [ ] **Step 5: Commit** `feat: add homelab doctor core`

### Task 2: Clientes HTTPS

**Files:** Modify: `scripts/homelab-doctor.py`. Test: `tests/homelab_doctor/test_clients.py`.

**Interfaces:** Produces:

```python
class CheckError(Exception): kind: str   # "unreachable" | "timeout" | "denied" | "bad-response"
class KubeClient:
    def __init__(self, cfg: dict, timeout: float = 6)
    server_now: datetime | None          # cabecera Date de la última respuesta
    def get(self, path: str) -> dict
    def items(self, path: str) -> list[dict]
    def prom(self, query: str) -> list[dict]     # data.result
class ProxmoxClient:
    def __init__(self, cfg: dict, timeout: float = 6)
    def get(self, path: str) -> Any              # campo "data"; path sin /api2/json
```

- [ ] **Step 1: Pruebas que fallan**, contra un servidor HTTPS local con un certificado creado con `openssl` en un directorio temporal:

```python
def test_401_and_403_are_denied(self): ...            # kind == "denied" con ambos códigos
def test_500_and_invalid_json_are_bad_response(self): ...
def test_slow_server_is_timeout(self): ...             # timeout=0.3
def test_closed_port_is_unreachable(self): ...
def test_wrong_ca_is_rejected(self): ...               # kind == "bad-response"
def test_error_text_never_contains_token(self): ...    # str(e) y repr(e)
def test_server_now_comes_from_date_header(self): ...
def test_prom_status_error_is_bad_response(self): ...  # {"status": "error"}
def test_proxmox_wrong_fingerprint_sends_nothing(self):
    with self.assertRaises(doctor.CheckError): client.get("/version")
    self.assertEqual(self.server.requests, [])         # el token no llegó a salir
def test_proxmox_accepts_fingerprint_with_colons_any_case(self): ...
```

- [ ] **Step 2:** Correr. Expected: FAIL.
- [ ] **Step 3: Implementar** con `http.client`. En Proxmox: conectar, comparar el SHA-256 de `getpeercert(binary_form=True)` y solo entonces enviar `Authorization: PVEAPIToken=…`. Prometheus va por `/api/v1/namespaces/prometheus/services/http:kube-prometheus-stack-prometheus:9090/proxy/api/v1/query`.
- [ ] **Step 4:** Correr. Expected: PASS.
- [ ] **Step 5: Commit** `feat: add verified kubernetes and proxmox clients`

### Task 3: Red, dependencias y ejecución en paralelo

**Files:** Modify: `scripts/homelab-doctor.py`. Test: `tests/homelab_doctor/test_runner.py`.

**Interfaces:** Produces:

```python
@dataclass
class Context: cfg: dict; kube: KubeClient; proxmox: ProxmoxClient; now: datetime
@dataclass(frozen=True)
class Check: group: str; needs: frozenset[str]; fn: Callable[[Context], list[Result]]  # needs: "lan", "kube"
CHECKS: list[Check]                      # cada tarea siguiente añade las suyas
def check_network(ctx: Context) -> list[Result]     # id "network.lan"
def check_kube_api(ctx: Context) -> list[Result]    # id "cluster.api", usa /readyz
def run(ctx: Context, checks: list[Check], deadline: float = 25) -> list[Result]
```

- [ ] **Step 1: Pruebas que fallan**

```python
def test_lan_down_is_one_failure_and_rest_unknown(self):
    # todos los destinos fallan; checks con needs={"lan"} y {"lan","kube"}
    self.assertEqual([r.status for r in res].count("fail"), 1)
    self.assertTrue(all(r.status == "unknown" for r in res if r.id != "network.lan"))
def test_refused_does_not_count_as_reachable(self): ...     # así responde Mullvad
def test_one_reachable_target_is_enough(self): ...
def test_mullvad_block_gives_exact_fix(self): ...           # fix == "mullvad lan set allow"
def test_public_probe_ok_but_lan_down_mentions_vpn(self): ...
def test_kube_unreachable_is_fail_and_dependents_unknown(self): ...
def test_kube_401_is_unknown_not_fail(self): ...            # la API vive, el token no sirve
def test_check_exception_becomes_unknown_for_its_group(self): ...
def test_hung_check_does_not_block(self):                   # fn duerme 10 s, deadline=0.5
    self.assertLess(elapsed, 2); self.assertEqual(res[0].status, "unknown")
def test_now_uses_api_time_and_warns_on_clock_skew(self): ...  # más de 5 min: warn "network.clock"
```

- [ ] **Step 2:** Correr. Expected: FAIL.
- [ ] **Step 3: Implementar.** Orden: red, API y luego el resto con `ThreadPoolExecutor`. Al terminar, `shutdown(wait=False, cancel_futures=True)`; el bloque `__main__` vacía la salida y usa `os._exit(code)` para no esperar hilos colgados. Mullvad se consulta solo en macOS, con `mullvad lan get`, y solo si falla la LAN.
- [ ] **Step 4:** Correr. Expected: PASS.
- [ ] **Step 5: Commit** `feat: run checks in parallel with dependencies`

### Task 4: Comprobaciones del cluster

**Files:** Modify: `scripts/homelab-doctor.py`. Test: `tests/homelab_doctor/test_cluster.py`.

**Interfaces:** Consumes: `KubeClient.items`, `Context`, `Check`. Produces: `check_nodes`, `check_workloads`, `check_flux`, `check_longhorn`, `check_postgres`, `check_backups`, todas `(ctx) -> list[Result]` con `needs={"lan","kube"}`. Sin problemas devuelven un solo `ok` con el recuento; con problemas, un `Result` por cada uno.

- [ ] **Step 1: Pruebas que fallan.** Cada fila es una prueba:

| Comprobación | Entrada | Resultado |
|---|---|---|
| nodes | `Ready=False` o `Unknown` | `fail` |
| workloads | `spec.replicas=2`, `readyReplicas` ausente | `fail` |
| workloads | `spec.replicas=0` | `ok` |
| workloads | DaemonSet `desiredNumberScheduled=2`, `numberReady=1` | `fail` |
| workloads | Job fallido, y su CronJob con `lastSuccessfulTime` posterior | `ok` |
| workloads | Job fallido sin éxito posterior | `warn` |
| workloads | Job fallido de un CronJob de `WATCHED_BACKUPS` | se omite; lo cubre backups |
| flux | `Ready=False` / `Ready=Unknown` / `suspend: true` | `fail` / `warn` / `warn` |
| longhorn | robustness `faulted` / `degraded` | `fail` / `warn` |
| longhorn | volumen `detached`, robustness `unknown` | `ok` |
| longhorn | backuptarget `available: false` | `fail` |
| postgres | `readyInstances` < `spec.instances` | `fail` |
| postgres | condición `ContinuousArchiving=False` | `warn` |
| backups | diario con 27 h / MinIO con 13 h | `fail` |
| backups | `lastScheduleTime` > `lastSuccessfulTime`, sin `active`, dentro del límite | `warn` |
| backups | igual, pero con un Job `active` | `ok` |
| backups | CronJob vigilado que no existe | `fail` |
| backups | Postgres: `lastSuccessfulBackup` de hace meses y un `Backup` `completed` de hace 9 h | `ok` |
| backups | Postgres: último `Backup` `failed` y uno bueno de hace 20 h | `warn` |
| backups | Postgres sin ningún `Backup` `completed` | `fail` |
| nodes, longhorn, postgres | lista vacía | `unknown` |

- [ ] **Step 2:** Correr. Expected: FAIL.
- [ ] **Step 3: Implementar.** Constantes, iguales que en `public-status-api`:

```python
WATCHED_BACKUPS = [("longhorn-system", "backup-daily", 26), ("longhorn-system", "snapshot-daily", 26),
    ("minio", "minio-mirror-backup", 12), ("etcd-backup", "etcd-snapshot-offsite", 26),
    ("etcd-backup", "sealed-secrets-keys-offsite", 26)]   # horas
POSTGRES_BACKUP_MAX_HOURS = 26
```

Versiones: `longhorn.io/v1beta2`, `postgresql.cnpg.io/v1`, `kustomize.toolkit.fluxcd.io/v1`, `helm.toolkit.fluxcd.io/v2`. Arreglos: `kubectl describe node X`, `kubectl -n NS describe KIND X`, `flux reconcile KIND X -n NS`, `flux resume KIND X -n NS`. Para un backup: `kubectl -n NS create job --from=cronjob/X X-manual`.

- [ ] **Step 4:** Correr. Expected: PASS.
- [ ] **Step 5: Commit** `feat: check cluster, storage and backups`

### Task 5: Reinicios, alertas y agentes

**Files:** Modify: `scripts/homelab-doctor.py`. Test: `tests/homelab_doctor/test_monitoring.py`.

**Interfaces:** Consumes: `KubeClient.prom`. Produces: `check_reboots`, `check_alerts`, `check_alert_delivery` (`needs={"lan","kube"}`) y `check_agents` (`needs={"lan"}`).

- [ ] **Step 1: Pruebas que fallan**

| Comprobación | Entrada | Resultado |
|---|---|---|
| reboots | `node_boot_time_seconds` de hace 26 min / 3 h | `warn` / `ok` |
| reboots | resultado vacío | `unknown` |
| alerts | `critical` / `warning` / `info` | `fail` / `warn` / se omite |
| alerts | `Watchdog` ausente | `unknown`: Prometheus no está evaluando reglas |
| alerts | nombre en `SKIP_ALERTS` o en `ignoreAlerts` | se omite |
| delivery | incremento > 0 en 15 min / 0 / vacío | `warn` / `ok` / `unknown` |
| agents | 200 con `{"ready": true}` o `{"status": "ready"}` | `ok` |
| agents | 200 con otro cuerpo, 503 o sin conexión | `fail` |

- [ ] **Step 2:** Correr. Expected: FAIL.
- [ ] **Step 3: Implementar**

```python
SKIP_ALERTS = {"Watchdog", "InfoInhibitor", "KubeJobFailed", "NodeRecentlyRebooted",
    "AlertmanagerFailedToSendAlerts", "AlertmanagerClusterFailedToSendAlerts"}
DELIVERY_QUERY = 'sum(increase(alertmanager_notifications_failed_total{integration="webhook"}[15m]))'
```

- [ ] **Step 4:** Correr. Expected: PASS.
- [ ] **Step 5: Commit** `feat: check reboots, alerts and agents`

### Task 6: Proxmox

**Files:** Modify: `scripts/homelab-doctor.py`. Test: `tests/homelab_doctor/test_proxmox.py`.

**Interfaces:** Consumes: `ProxmoxClient.get`. Produces: `check_proxmox` con `needs={"lan"}`. Lee `/cluster/resources?type=vm` y `/nodes/{node}/{type}/{vmid}/config`, donde `type` es `qemu` o `lxc`.

- [ ] **Step 1: Pruebas que fallan**

| Entrada | Resultado |
|---|---|
| Sin conexión / 401 | `fail` / `unknown` |
| VM esperada `stopped` | `fail`, fix `qm start 101` |
| VM esperada `running` con `onboot` ausente o `0` | `warn`, fix `qm set 101 --onboot 1` |
| VM apagada y sin `onboot` | un `fail` y un `warn` |
| Contenedor `lxc` | los mismos casos, con `pct` en vez de `qm` |
| Lista vacía o VM esperada que no aparece | `unknown`: "no existe o el token no tiene permiso" |
| VM apagada que no está en `expectedVms` | se omite |

- [ ] **Step 2:** Correr. Expected: FAIL.
- [ ] **Step 3: Implementar.**
- [ ] **Step 4:** Correr. Expected: PASS.
- [ ] **Step 5: Commit** `feat: check proxmox guests`

### Task 7: Webs

**Files:** Modify: `scripts/homelab-doctor.py`. Test: `tests/homelab_doctor/test_webs.py`.

**Interfaces:** Produces: `check_webs` con `needs=frozenset()`, para que funcione sin LAN y sin cluster. `probe_web(host: str, timeout: float = 6) -> tuple[int, datetime]` devuelve el código HTTP y la caducidad del certificado.

- [ ] **Step 1: Pruebas que fallan**

| Entrada | Resultado |
|---|---|
| 200, 302, 403 o 404 | `ok`: varias APIs no sirven nada en `/` |
| 502 | `fail` |
| Falla una vez y responde al reintento | `ok` |
| Falla dos veces | `fail` |
| Certificado que caduca en 13 días / 15 días | `warn` / `ok` |
| Certificado inválido | `fail` |
| Ingress sin `rules`, o regla sin `host` | se omite |
| Host en `webs.ignore` | se omite |
| API de Kubernetes caída | usa `webs.fallback` y el resumen lo indica |
| Sin Ingress y `fallback` vacío | `unknown` |

- [ ] **Step 2:** Correr. Expected: FAIL.
- [ ] **Step 3: Implementar** con 8 hilos como máximo y un reintento: con 25 conexiones a la vez aparecieron timeouts falsos.
- [ ] **Step 4:** Correr. Expected: PASS.
- [ ] **Step 5: Commit** `feat: check public sites and certificates`

### Task 8: Integración y PR

**Files:** Modify: `Makefile`, `.gitignore`, `README.md`, `.github/workflows/validate.yaml`.

- [ ] **Step 1: `Makefile`.** Objetivo `doctor`: `@python3 scripts/homelab-doctor.py $(ARGS) || true`, porque `make` convierte cualquier código en un error. Un comentario indica que los agentes llaman al script directamente. Objetivo `test-doctor` con el comando de pruebas. Ambos en `.PHONY`.
- [ ] **Step 2: `.gitignore`.** Añadir `.env*` y `homelab-doctor*.json`, con la excepción `!scripts/homelab-doctor.example.json`.

Run: `git check-ignore -q apps/production/poststudio-api/.env.prod && ! git check-ignore -q scripts/homelab-doctor.example.json && echo ok`
Expected: `ok`

- [ ] **Step 3: CI.** Job `homelab-doctor` con Python `3.11` y `3.14`, que corre las pruebas sin secretos.
- [ ] **Step 4: `README.md`.** Uso, códigos de salida, instalación, y cómo revocar un equipo (borrar su Secret y su token de Proxmox).
- [ ] **Step 5: Comprobar que no hay datos reales**

Run: `git diff origin/main -- scripts tests README.md docs/superpowers | grep -nE '^\+.*(192\.168\.|eyJhbGci)'`
Expected: sin resultados.

- [ ] **Step 6: Commit y PR** con el diseño y este plan incluidos: `feat: add homelab doctor`

---

## Instalación

### Task 9: Los tres equipos

**Necesita de Yesid:** ejecutar el Step 1 en Proxmox, y acceso SSH a `luloclaw` o hacer allí el Step 2 a mano.

- [ ] **Step 1: Tokens de Proxmox**, en su shell. Con `privsep` el token necesita permiso propio además del permiso del usuario:

```bash
pveum user add doctor@pve
pveum acl modify /vms -user doctor@pve -role PVEAuditor
for t in mac lulaclaw luloclaw; do
  pveum user token add doctor@pve $t -privsep 1
  pveum acl modify /vms -token "doctor@pve!$t" -role PVEAuditor
done
openssl x509 -in /etc/pve/local/pve-ssl.pem -noout -fingerprint -sha256
```

Cada token se muestra una sola vez y va directo al `config.json` de su equipo, nunca al chat. Si `:8006` usa un certificado propio, la huella sale de `pveproxy-ssl.pem`.

- [ ] **Step 2: Instalar en cada equipo.** Copiar el script a `~/.local/bin/homelab-doctor` y crear la configuración con `umask 077`. El token y la CA de Kubernetes salen del Secret de ese equipo y se escriben sin mostrarlos. En `luloclaw`, confirmar antes que `python3 --version` es ≥ 3.11.
- [ ] **Step 3: Pruebas reales**, sin apagar nada:

| Prueba | Esperado |
|---|---|
| Los tres equipos, todo encendido | Mismos resultados, en menos de 30 s |
| Mac con Mullvad bloqueando la LAN | Un `fail` de red, fix `mullvad lan set allow`, el resto `unknown` salvo las webs |
| `kubernetes.server` con un puerto cerrado | `fail` en `cluster.api`; Proxmox y agentes se revisan igual |
| `proxmox.server` con un puerto cerrado | `fail` en Proxmox; el resto igual |
| Token de Kubernetes inventado | `unknown`, código `3` |

- [ ] **Step 4: Instrucción para los agentes**, en el `AGENTS.md` de OpenClaw y su equivalente en picoclaw. Mostrar el texto a Yesid antes de guardarlo:

> Para saber si el homelab está bien, ejecuta `homelab-doctor --json`. `fail` es un fallo, `warn` un aviso y `unknown` significa que no se pudo comprobar: nunca lo presentes como bueno. Propón los comandos de `fix`, pero no los ejecutes sin permiso.
