

## Hardware

Minisforum UM690: 
- 16GB RAM
- 1T NVMe
- Ubuntu Server

Raspberry Pi 5: 8GB RAM, 256 gb NVMe 
Unmanaged Switch net switch 2.5 gb

## Architecture

```mermaid
graph TD
    A["Internet"] --> B["Router<br/>(Entry Point)"]
    B --> C["Unmanaged Switch<br/>(2.5 Gb)"]
    C --> D["Minisforum UM690<br/>(Master Node)<br/>16GB RAM, 1TB NVMe"]
    C --> E["Raspberry Pi 5<br/>(Worker Node)<br/>8GB RAM, 256GB NVMe"]
```


### Cluster Setup

Minisforum -  Master node:
```bash
curl -sfL https://get.k3s.io | sh -s - server   --cluster-init   --disable=servicelb   --disable=traefik
```

Raspberry pi - Worker node:
```bash
curl -sfL https://get.k3s.io |   K3S_URL=https://MASTER_IP:6443   K3S_TOKEN=MY_COOL_TOKEN   sh -
```

- `--cluster-init`: Enables HA cluster with embedded etcd database
- `--disable=servicelb`: Allows MetalLB deployment for better load balancing
- `--disable=traefik`: Enables custom ingress controller choice (NGINX, etc.)

### OS changes:

I have disabled the swap for the nodes (`sudo swapoff -a`). For the minisforum:
```bash
sudo swapoff -a
sudo nano /etc/fstab
# comment this line:
# /swap.img	none	swap	sw	0	0
```

For the Raspberry:
```bash
sudo dphys-swapfile swapoff
sudo nano /etc/dphys-swapfile
# set:
CONF_SWAPSIZE=0
sudo systemctl disable dphys-swapfile
# or remove it:
sudo apt remove --purge dphys-swapfile

```

For the raspberry enable the cgroups in the `/boot/firmware/cmdline.txt` file by adding `cgroup_memory=1 cgroup_enable=memory` at the end of the line

## Backup Strategy

Longhorn volumes are backed up to an NFS server running on the Proxmox host.

### Infrastructure

```
Proxmox Host (192.168.2.10)
└── ZFS dataset: ssd-pool/longhorn-backups (500 GB quota, lz4 compression)
    └── Exposed via NFSv4 to 192.168.2.0/24
```

### Schedule

| Job | Time | Retention | Storage |
|---|---|---|---|
| `snapshot-daily` | 1 AM | 2 snapshots | Local (Longhorn) |
| `backup-daily` | 2 AM | 7 backups | NFS (Proxmox) |

### Backed up volumes

| Namespace | PVC | App |
|---|---|---|
| `multica` | `multica-uploads` | Multica user-uploaded files |
| `multica` | `multica-postgres-1` (CNPG) | Multica PostgreSQL data dir |
| `lulo` | `lulo-cms-postgres-1` (CNPG) | Lulo CMS PostgreSQL data dir |

Volumes are assigned to the `backup` recurring job group via the label `recurring-job-group.longhorn.io/backup=enabled`. CNPG clusters propagate the label to their PVCs through `spec.inheritedMetadata`, paired with `recurring-job.longhorn.io/source=enabled` so Longhorn syncs the group label from PVC → Volume. Monitoring volumes (Prometheus, Alertmanager, Loki) are intentionally excluded.

### PostgreSQL logical backups (CNPG → MinIO → NFS)

CloudNativePG clusters (`multica-postgres`, `lulo-cms-postgres`, `umami-postgres`) ship base backups and WAL to an in-cluster MinIO bucket (`s3://postgres-backups/…`) via the Barman Cloud plugin, with a `14d` retention policy. MinIO buckets are mirrored to the Proxmox NFS share every 6 hours so there is an off-cluster copy independent of the Longhorn flow above.

### Restore procedure

1. Open Longhorn UI: `kubectl -n longhorn-system port-forward svc/longhorn-frontend 8080:80`
2. Go to **Backup and Restore → Backups**
3. Select the volume → three dots → **Restore**
4. Scale down the affected deployment: `kubectl scale deployment <name> -n <namespace> --replicas=0`
5. Delete the existing PVC and create a new one pointing to the restored volume
6. Scale the deployment back up

### Verify backup target

```bash
kubectl -n longhorn-system get backuptargets default -o jsonpath='{.spec.backupTargetURL} — available: {.status.available}'
```

## Homelab Doctor

`make doctor` checks the whole homelab and says what is wrong. It is read-only: it suggests fixes but never runs them. It works from outside the cluster, so it still answers when the cluster or Proxmox is down.

It covers LAN access, nodes, workloads, Flux, Longhorn, Postgres, backups, recent reboots, alerts, Proxmox guests, the agents and the public sites.

| Exit code | Meaning |
|---|---|
| 0 | All good |
| 1 | Warnings |
| 2 | Failures |
| 3 | No failures, but something could not be checked (❓) |

Agents run `homelab-doctor --json` and get the same results with these exit codes. `make doctor` always exits 0.

### Install on a machine

It needs Python 3.11 or later and nothing else. Every machine has its own ServiceAccount (`infrastructure/configs/homelab-doctor`) and its own Proxmox token.

1. In the Proxmox shell, create the read-only user once and one token per machine. Each token is shown a single time. The last command prints the certificate fingerprint.

   ```bash
   pveum user add doctor@pve
   pveum acl modify /vms -user doctor@pve -role PVEAuditor

   pveum user token add doctor@pve <machine> -privsep 1
   pveum acl modify /vms -token 'doctor@pve!<machine>' -role PVEAuditor

   openssl x509 -in /etc/pve/local/pve-ssl.pem -noout -fingerprint -sha256
   ```

2. From this repo, write the configuration with the cluster credentials already filled in:

   ```bash
   umask 077 && mkdir -p ~/.config/homelab-doctor
   kubectl -n homelab-doctor get secret <machine>-token -o json |
     jq --slurpfile example scripts/homelab-doctor.example.json \
       '$example[0] * {kubernetes: {caData: .data["ca.crt"], token: (.data.token | @base64d)}}' \
     > ~/.config/homelab-doctor/config.json
   ```

3. Edit that file: addresses, Proxmox token and fingerprint, and the guests that must be running. It holds credentials, so it never goes into git, and the doctor refuses to run if other users can read it.

For another machine, write its file somewhere private, copy it over with `scp`, and copy `scripts/homelab-doctor.py` to `~/.local/bin/homelab-doctor`.

To revoke a machine, remove its account from `infrastructure/configs/homelab-doctor` and run `pveum user token remove doctor@pve <machine>`.

## Secrets

This homelab uses [Sealed Secrets](https://github.com/bitnami-labs/sealed-secrets) for secure secret management in GitOps.

### Usage

Install kubeseal: `brew install kubeseal` (macOS) or download from GitHub releases.

#### Using the Makefile (Recommended)

```bash
# 1. Create a plain secret file
kubectl create secret generic mysecret --from-literal=password=mypass --dry-run=client -o yaml > secret.yaml

# 2. Encrypt using the Makefile
make encrypt INPUT=secret.yaml OUTPUT=infrastructure/configs/sealed-mysecret.yaml

# 3. Clean up the plain secret
rm secret.yaml

# 4. Validate the sealed secret (optional)
make validate-sealed INPUT=infrastructure/configs/sealed-mysecret.yaml

# 5. Add to kustomization and commit
```

#### Manual kubeseal commands

```bash
# 1. Create and seal a secret
kubectl create secret generic mysecret --from-literal=password=mypass --dry-run=client -o yaml > secret.yaml
kubeseal --format yaml --controller-namespace flux-system --controller-name sealed-secrets-controller < secret.yaml > infrastructure/configs/sealed-mysecret.yaml
rm secret.yaml

# 2. Add to kustomization and commit
# 3. Flux automatically deploys and decrypts the secret
```

**Important**: Never commit plain text secrets. Sealed secrets are namespace/name specific and can only be decrypted by the target cluster.

### Decrypting Sealed Secrets

For debugging or recovery purposes, you can decrypt sealed secrets back to plain text:

```bash
# 1. Extract the private key from the cluster
kubectl -n flux-system get secret sealed-secrets-keyxs4cs -o go-template='{{ index .data "tls.key" }}' | base64 -d > private.key

# 2. Decrypt the sealed secret
kubeseal --recovery-unseal --recovery-private-key private.key --format yaml < path/to/sealed-secret.yaml > decrypted-secret.yaml

# 3. Clean up the private key (important for security)
rm private.key
```

**Warning**: Handle private keys with extreme care and never commit them to version control.


