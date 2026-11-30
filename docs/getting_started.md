# Getting started: from a fresh clone to a running SONiC fabric

The short version:

```bash
git clone https://github.com/RaoRakurty/NetTools.git && cd NetTools
make install INSTALL_ARGS=--lab
```

That one command checks the host, installs `uv` (user-local) and the pinned Python environment, then downloads, verifies and loads the SONiC image. It deploys the `full` fabric (2 spines, 3 leaves, 3 hosts), bootstraps it to intent, validates it (50 live checks) and starts Prometheus, Alertmanager and Grafana. It takes about 10–15 minutes on a 4-core host, most of it downloads and the bootstrap.

The rest of this page explains each step, the network access it needs, and what to do when something fails.

---

## 1. Host requirements (install these once, with sudo)

| Need | Why | Check |
|---|---|---|
| Linux x86_64, 4+ cores, 16+ GB RAM, 20 GB free disk | 5 SONiC containers + 3 hosts + monitoring (`full-gnmi` adds a 4 GB QEMU VM) | `make doctor` |
| Docker Engine, your user in the `docker` group | runs every node | `docker info` without sudo |
| Containerlab ≥ 0.83 | deploys the topology | `containerlab version` |
| `wget`, `git`, `make`, `python3` | install scripts | `make install` checks them |

Ubuntu/Debian example (the install script prints the same commands when something is missing):

```bash
sudo apt-get install -y wget git make python3
wget -qO- https://get.docker.com | sudo sh && sudo usermod -aG docker $USER
wget -qO- https://get.containerlab.dev | sudo bash
# log out and back in so the docker group applies
```

> **On an EVE-NG host** read [ADR-0002](../adr/0002-lab-host-and-platform.md) before installing Docker. Docker sets the iptables `FORWARD` policy to `DROP`, which can break EVE-NG's bridged labs.
>
> Docker group membership is root-equivalent. See the [threat model](threat_model.md).

## 2. Network access the install needs

Everything is downloaded with `wget` (or `docker pull` / `git clone`). **These sources must be reachable from the host**, directly or through your proxy (`https_proxy` is honoured by wget, git and uv):

| Source | What | When |
|---|---|---|
| `astral.sh`, `github.com` | `uv` 0.13.10 installer and binary | only if `uv` is missing |
| `pypi.org`, `files.pythonhosted.org` | Python packages (hash-locked in `uv.lock`) | always |
| `sonic-build.azurewebsites.net` → redirects to Azure blob storage (`*.blob.core.windows.net`, `dev.azure.com`) | `docker-sonic-vs.gz` (~210 MB) | always |
| same | `sonic-vs.img.gz` (~2.1 GB) | `--with-vm` only |
| `github.com/srl-labs/vrnetlab` | builds the sonic-vm container | `--with-vm` only |
| Docker Hub (`registry-1.docker.io`) | `alpine` hosts, Prometheus/Alertmanager/Grafana (pinned by digest) | lab and monitoring |

No account or token is needed for any of them.

## 3. What `make install` does

`make install` runs [`scripts/install.sh`](../scripts/install.sh) and stops before deploying anything. Each step is idempotent, so re-running it is safe.

1. **Host checks**: OS, tools, Docker access, Containerlab version. It never runs sudo itself.
2. **uv**: installed to `~/.local/bin` if missing (pinned version).
3. **Python environment**: `make setup` (`uv sync --locked`, Python 3.12).
4. **SONiC images**: [`scripts/fetch-sonic-images.sh`](../scripts/fetch-sonic-images.sh), also available as `make images`:
   - downloads with `wget` into `~/netops360-images/sonic-202511-1290417/`;
   - checks the SHA-256 against the tested build (202511, Azure build 1290417);
   - runs `docker load` and tags `docker-sonic-vs:202511`.
5. **Offline checks**: intent validation, generated artifacts up to date, `make doctor`.

With `INSTALL_ARGS=--lab` it continues:

6. **Deploy and verify**: `make lab-up` (deploy + bootstrap to intent), then `netops lab validate --env full --no-bypass` (50 read-only checks), then `make telemetry-up`.

Flags (pass them with `INSTALL_ARGS="..."` or call `scripts/install.sh` directly):

| Flag | Effect |
|---|---|
| `--lab` | deploy, validate and start monitoring after installing |
| `--with-vm` | also build the sonic-vm image and use the `full-gnmi` environment (leaf3 = sonic-vm, gNMI over mutual TLS). It creates the lab-only `secrets/sonic_vm_credentials` (containerlab's default sonic-vm login) and a lab CA (`make pki-init`) |
| `--accept-unpinned` | accept a SONiC build other than the tested one (see below) |

## 4. If the SONiC download fails the hash check

The SONiC build server URL always serves the **latest successful 202511 build**. Once upstream publishes a newer one, the SHA-256 no longer matches the tested build 1290417, and the script **stops on purpose** rather than silently running an untested image. You have two choices:

- **Use the newer build:** `make images IMAGE_ARGS=--accept-unpinned` (or `scripts/install.sh --accept-unpinned ...`). It prints the new hash so you can record it. Treat the first `make validate` as the acceptance test. The project's workarounds (ADR-0007/0008/0015) are verified only on 1290417.
- **Use the tested file:** if you have `docker-sonic-vs.gz` from build 1290417 (SHA-256 `2534c873…dec4f`, see [compatibility_matrix.md](compatibility_matrix.md)), run `scripts/fetch-sonic-images.sh --from-dir <dir>`.

## 5. After install: see it working

```bash
make lab-health LAB_ENV=full          # BGP + services, read-only
docker exec clab-netops360-full-host1 ping -c3 192.168.30.10   # host1 -> host3 across the fabric
```

**Grafana:** http://127.0.0.1:3000, user `admin`, password from `grep GRAFANA_ADMIN_PASSWORD .env` (generated at `make telemetry-up`). From another machine, tunnel it:

```bash
ssh -L 3000:127.0.0.1:3000 -L 9090:127.0.0.1:9090 <user>@<lab-host>   # then open http://localhost:3000
```

Next steps: the guided demo (`make demo`, [demo.md](demo.md)), the topology walkthrough ([topology.md](topology.md)), and the change pipeline (`netops plan | approve | execute`, [architecture.md](architecture.md)).

## 6. Troubleshooting

| Symptom | Fix |
|---|---|
| `cannot use Docker` | `sudo usermod -aG docker $USER`, then log out and back in |
| `download failed` | check that the sources in section 2 are reachable (proxy, firewall, DNS) |
| `sha256 ... does not match` | section 4 |
| `make lab-up` fails at readiness | host busy? `uptime`; see [runbooks/lab-startup-failure.md](../runbooks/lab-startup-failure.md) |
| Grafana login fails | the password is in `.env`, created by `make telemetry-up` |
| start over | `make lab-down LAB_ENV=full` (project resources only), then `make install INSTALL_ARGS=--lab` |
