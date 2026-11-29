# Environment discovery

Captured 2026-11-29T04:44Z by read-only commands, at repo revision `e190f41`.
Re-run these checks (later via `make doctor`) before any lab work. Nothing below was installed or changed.

## Decision: lab host

The user directed (2026-11-29) that **all network devices are built on this same server**. This EVE-NG host is therefore the Containerlab host for every SONiC switch and Linux test host. See [ADR-0002](../adr/0002-lab-host-and-platform.md).

## Repository

| Item | Observed |
|---|---|
| Path | `/home/rao/projects/NetTools` (project name NetOps360; repo dir stays `NetTools`) |
| Branch | `main`, tracking `origin/main`, clean tree |
| Remote | `ssh://git@github.com/RaoRakurty/NetTools.git` |
| Commits | `fe7fe74` Initial commit, `e190f41` Add project gitignore |
| Contents | `README.md` (2 lines), `.gitignore` (Python, secrets, `backups/`, `.claude/settings.local.json`) |

## Host

| Item | Observed | Command |
|---|---|---|
| OS | Ubuntu 22.04.5 LTS (jammy) | `cat /etc/os-release` |
| Kernel | `6.7.5-eveng-6-ksm+` (EVE-NG custom) | `uname -a` |
| Hostname | `EVE-NG` | `uname -a` |
| Hypervisor stack | EVE-NG Pro 6.2.0-4, eve-ng-qemu 6.3.0-2, qemu-system-x86 6.2, libvirt0 8.0 | `dpkg -l` |
| CPU | Intel Xeon E3-1226 v3 @ 3.30GHz, **4 cores / 4 threads**, 1 socket, VT-x | `lscpu` |
| KVM | `/dev/kvm` present, `root:kvm 0660`; user `rao` is **not** in the `kvm` group | `ls -l /dev/kvm`, `id` |
| RAM | 31 GiB total, ~29 GiB available; 8 GiB swap | `free -h` |
| Disk | `/` 233 GB, 162 GB free (Docker would use `/var/lib/docker` on the same LV) | `df -h` |
| User | `rao` (uid 1000), groups: `rao` only; `sudo` requires a password | `id`, `sudo -n true` |

## Toolchain

| Tool | Status |
|---|---|
| python3 | 3.10.12 (`/usr/bin/python3`) |
| pip / ensurepip / venv | **Missing**: no `pip` module, no `ensurepip`, so `python3 -m venv` cannot bootstrap pip |
| uv, pipx, poetry | **Missing** |
| docker, compose plugin | **Missing**: no binary, no `/var/run/docker.sock`, no `/etc/docker`, `docker`/`containerd` services inactive |
| containerlab | **Missing** |
| ansible, gnmic, gh | **Missing** |
| git, make, jq | Present |

## Existing images

- SONiC: none found (`find / -maxdepth 4 -iname '*sonic*'`).
- EVE-NG QEMU images: `linux-ubuntu-22.04-desktop`, `versaana-22.1.4`, `versadir-22.1.4`, `versafvnf-21.2.3`, `versafvnf-22.1.4`. IOL and dynamips addon dirs exist. These are out of scope (the project uses SONiC only).
- Docker images: none (no Docker).

## Networking

| Item | Observed |
|---|---|
| Interfaces | `pnet0` UP 192.168.2.238/24 (EVE-NG management bridge over `eth0`); `pnet1..9`, `eth1..3` DOWN; no `vunl*` lab taps active |
| Routes | default via 192.168.2.1 dev pnet0; 192.168.2.0/24 connected |
| `172.30.100.0/24` | No local route or interface; currently follows the default route (`ip route get 172.30.100.11` → via 192.168.2.1). **No local collision.** Upstream LAN use of that range is unknown; it only matters if lab mgmt must reach off-host, which is not planned. |
| Lab data prefixes (10.0.0.0/31s, 10.255.0.0/24, 192.168.10/20/30.0/24) | No local collision. They live inside Containerlab veths/namespaces, not on the host. |
| `net.ipv4.ip_forward` | `0` |
| `br_netfilter` | Not loaded (`/proc/sys/net/bridge/...` absent) |
| iptables | nf_tables backend; ruleset not readable without root |

### Listening ports (host)

`22` (sshd), `80` (EVE-NG web), `127.0.0.1:3306/33060` (MySQL), `127.0.0.1:4822` (guacd), `127.0.0.1:8005, 8080` (Tomcat/Guacamole), `127.0.0.1:42131`, `127.0.0.53:53`.

Planned NetOps360 host ports, all free today: API `127.0.0.1:8000`, Prometheus `9090`, Alertmanager `9093`, Grafana `3000`, polling exporter `9180`.
**Conflict:** `8080` is taken on loopback. If gNMI on SONiC uses 8080 it must be reached on the container mgmt IP, never published to the host on 8080.

## Observed on the lab (2026-11-29)

- Each sonic-vs switch uses about 125 MB RAM and under 1% CPU at idle. The 5-switch + 3-host full lab barely moves the host (load average below 1).
- sonic-vs creates all 32 Force10-S6000 ports in CONFIG_DB and the kernel. Only linked ports appear in `lanemap.ini`.

## Risks specific to this host

1. **Docker vs EVE-NG networking.** Installing Docker Engine enables `ip_forward` and, by default, sets the iptables `FORWARD` chain policy to `DROP`. EVE-NG labs bridge traffic through `pnet*` Linux bridges. If `br_netfilter` gets loaded (Docker loads it for some network modes), bridged EVE-NG traffic would cross the `FORWARD` chain and could be dropped. This must be handled deliberately in the Docker daemon config. That change needs approval and is tracked in ADR-0002.
2. **CPU budget.** 4 cores without SMT. 5 sonic-vs containers plus 3 hosts plus the monitoring stack is plausible. sonic-vm (QEMU, about 2 vCPU and 4 GB each) for 5 nodes would oversubscribe the CPU heavily. sonic-vs is strongly preferred here.
3. **Co-tenancy.** Any EVE-NG lab running at the same time competes for CPU/RAM and shares the kernel. Lab bring-up should check load first.
4. **Python 3.10 and no pip.** The project needs a user-local toolchain. The proposal is `uv` installed into `~/.local/bin` (no root), using a uv-managed Python 3.12.

## Commands used

```
pwd; ls -la; git status; git branch -a; git remote -v; git log --oneline -5
cat /etc/os-release; uname -a; nproc; lscpu; free -h; df -h; ls -l /dev/kvm; id
command -v python3 uv pip3 docker containerlab ansible gnmic gh git make jq
python3 -c 'import venv, ensurepip'; python3 -m pip --version
ip -br addr; ip route; ip route get 172.30.100.11; ss -ltnH
dpkg -l | grep -iE 'eve-ng|docker|containerd|qemu-system|libvirt'
systemctl is-active docker containerd; ls /var/run/docker.sock
find / -maxdepth 4 -iname '*sonic*'
cat /proc/sys/net/ipv4/ip_forward; lsmod | grep -E 'br_netfilter|overlay'; sudo -n true
```
