# Homelab Doctor: diseño

Estado: aprobado · 2026-12-25

## Para qué

Después de un corte, saber rápido y con certeza si volvió todo. Lo usan Yesid,
desde el Mac, y dos agentes que consultan el estado: OpenClaw y picoclaw.

El 2026-12-25 hubo un corte intencional. El cluster volvió solo, pero la VM de
OpenClaw no, porque no tenía "Start at boot". Encontrarlo a mano costó muchos
comandos, y al principio la VPN del Mac hacía parecer que todo estaba caído.

## Objetivos

- Un comando que revise todo el homelab en menos de 30 segundos.
- El mismo resultado para personas (texto) y agentes (`--json`).
- Funcionar con el cluster, Proxmox o uno de los agentes caído.

**Fuera de esta versión:** avisos automáticos, ejecución programada, arreglos
automáticos e interfaz web.

**Sería un fracaso si** mostrara ✅ en algo que no pudo comprobar.

## Opciones consideradas

| Opción | Resultado |
|---|---|
| **A. Script de Python sin dependencias** | **Elegida.** Sirve en los tres equipos y no depende del cluster. |
| B. Bash con `kubectl` y `jq` | Hay que instalar herramientas en los agentes, y es fácil que un error pase por "bien". |
| C. Ampliar `status.yesidlopez.de` | Corre dentro del cluster: no responde justo cuando se cae. Además es pública. |

## Dónde corre

| Equipo | Uso |
|---|---|
| Mac | `make doctor` |
| `lulaclaw`, VM en Proxmox | OpenClaw, `--json` |
| `luloclaw`, Raspberry Pi | picoclaw, `--json` |

`luloclaw` está fuera de Proxmox y del cluster, así que puede revisar ambos
cuando se caen.

## Qué revisa

| Grupo | ❌ Fallo | ⚠️ Aviso |
|---|---|---|
| Red | No hay acceso a la LAN | |
| Nodos | Nodo no listo | Arrancó hace menos de 2 h |
| Workloads | Réplicas listas por debajo de las deseadas | Jobs fallidos sin una ejecución correcta posterior |
| Flux | Kustomization o HelmRelease no lista | Recurso suspendido |
| Longhorn | Volumen `faulted` o destino de backup no disponible | Volumen `degraded` |
| Postgres | Cluster con menos instancias listas de las deseadas | Archivado de WAL parado |
| Backups | Último backup bueno demasiado antiguo | Última ejecución fallida, con uno bueno reciente |
| Proxmox | Host caído o VM esperada apagada | VM esperada sin "Start at boot" |
| Agentes | `/ready` no responde bien | Alertmanager no logra entregar alertas |
| Webs | Una web activa no responde o devuelve 5xx | Certificado caduca en menos de 14 días |
| Alertas | Alerta `critical` activa en Prometheus | Alerta `warning` activa |

Detalles comprobados en el cluster que hay que respetar:

- **Backups de Postgres:** usar el objeto `Backup` completado más reciente. El
  campo `lastSuccessfulBackup` del `Cluster` no sirve: en `lulo-cms-postgres`
  dice mayo y en otros tres está vacío, aunque todos tienen backup de hoy.
- **Antigüedad máxima:** 26 h para los diarios y 12 h para el espejo de MinIO,
  igual que en `public-status-api`.
- **Arranque de nodos y alertas:** se leen de Prometheus a través de la API de
  Kubernetes. Si Prometheus no responde, salen como ❓.
- **Agentes:** los dos responden en `/ready`. Sus direcciones van en la configuración.
- **Webs:** se leen de los Ingress del cluster. Si la API está caída, se usa una
  lista corta de la configuración.
- **Alertas repetidas:** se omiten `Watchdog` e `InfoInhibitor`, y las que ya
  cubre otro grupo, como `KubeJobFailed`.

## Resultado

Cada comprobación termina en ✅ bien, ⚠️ aviso, ❌ fallo o ❓ sin comprobar.

| Código de salida | Significado |
|---|---|
| 0 | Todo bien |
| 1 | Hay avisos |
| 2 | Hay fallos |
| 3 | Sin fallos, pero algo quedó sin comprobar |

- Un timeout, un permiso denegado o una respuesta inesperada nunca cuentan como ✅.
- Si falla la causa, lo que depende de ella sale como ❓. Sin acceso a la LAN hay
  un solo ❌ de red con la pista de la VPN, no una lista de caídas falsas.
- Cada ⚠️ y ❌ incluye el comando para arreglarlo. El doctor nunca lo ejecuta.
- `--json` incluye `schemaVersion`, fecha, equipo, resultado general y, por
  comprobación, `id`, `group`, `status`, `summary` y `fix`.

## Cómo se construye

- Un archivo, `scripts/homelab-doctor.py`, solo con la biblioteca estándar y
  compatible con Python 3.11. Falta confirmar la versión instalada en `luloclaw`.
- Habla por HTTPS con las API de Kubernetes y Proxmox. No necesita `kubectl`, y
  el código es el mismo en los tres equipos.
- Las comprobaciones corren en paralelo, cada una con su propio timeout.
- La configuración va en `~/.config/homelab-doctor/config.json`, con permisos
  `600` y fuera de git: direcciones, tokens, VMs esperadas y webs de respaldo.
  El repo incluye un ejemplo sin secretos.
- Los certificados TLS siempre se verifican: con la CA del cluster en Kubernetes
  y con la huella guardada en Proxmox.

## Accesos

- **Kubernetes:** una ServiceAccount por equipo, desplegada con Flux y con un
  ClusterRole común de solo lectura (`get` y `list`) sobre los recursos de la
  tabla. Sin acceso a Secrets ni ConfigMaps. El proxy se limita al servicio de
  Prometheus.
- **Proxmox:** un token por equipo con el rol `PVEAuditor`, creado por Yesid.
- **Riesgo aceptado:** leer Deployments o Jobs muestra las variables de entorno
  escritas en claro en ellos. Los valores que vienen de Secrets no se ven.

## Repo público

El repo es público, así que solo puede contener código y permisos, nunca
credenciales ni datos reales del homelab.

- Los tokens y las direcciones viven solo en la configuración local. El script
  no trae direcciones por defecto y el ejemplo usa valores inventados.
- Los manifiestos de las ServiceAccounts no llevan tokens: los genera el
  cluster y se copian a mano a cada equipo.
- Las respuestas guardadas para las pruebas son inventadas, no copias reales.
- El CI corre sin credenciales y sin acceso al homelab.
- El doctor nunca imprime tokens, ni en los errores, y su salida no se guarda en
  el repo ni se publica.
- `.gitignore` cubre `.env*` y la configuración del doctor.

## Pruebas

- Unitarias con respuestas inventadas: bien, aviso, fallo, timeout, 403 y JSON
  inválido en cada grupo. Se añaden al CI.
- Reales, sin apagar nada: ejecutarlo en los tres equipos, con Mullvad bloqueando
  la LAN y con direcciones falsas para simular Proxmox y el cluster caídos.

## Entrega

1. PR de infraestructura: ServiceAccounts y permisos.
2. PR del script, `make doctor`, pruebas, ejemplo de configuración y README.
3. Instalación en `lulaclaw` y `luloclaw`, con una instrucción para que cada
   agente sepa cuándo usarlo.

**Hace falta de Yesid:** los tokens de Proxmox, y acceso SSH a `luloclaw` o
instalarlo allí a mano.

## Queda a criterio de quien lo construya

Organización interna del código, textos exactos, valores de los timeouts y
formato de las pruebas.
