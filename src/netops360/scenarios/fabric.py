"""Leaf-spine fault scenarios: ``uplink-failure`` and ``fabric-isolation``.

Both shut leaf uplink ports with the SONiC CLI (``config interface shutdown``,
the same write the Slice B bypass test uses) and restore them with
``config interface startup``. Neither touches BGP configuration, Redis or
saved files: the shut is a running-CONFIG_DB change that restore reverts, which
the postconditions prove (running == intended == saved).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from netops360.errors import CommandError, RecoveryRequiredError, ScenarioError
from netops360.scenarios.framework import ScenarioAbort, ScenarioImpl, ScenarioRun
from netops360.scenarios.measure import (
    PingStream,
    PollerGroup,
    PollResult,
    PollSpec,
    converged_at,
    loss_summary,
    probes,
)
from netops360.scenarios.topology import (
    FabricLink,
    all_host_pairs,
    changed_routes,
    fabric_links,
    host_pairs_via,
    link,
    routes_with_links_down,
    uplinks,
)
from netops360.sonic.client import SonicClient
from netops360.validation.live import (
    ASIC_LIMITATION,
    ROUTE_VIEWS,
    CheckResult,
    bgp_established,
    check_ecmp_asic,
    check_routes,
    check_running_vs_intended,
    check_saved_vs_running,
    expected_view,
    host_data_iface,
    observe_view,
    ping_pair,
    wait_for,
)

SCENARIO_LIMITATIONS = (
    ASIC_LIMITATION,
    "timings: resolution = poll interval + one docker exec round trip (tens of ms); "
    "t=0 is just before 'config interface shutdown' is invoked, and the SONiC CLI itself "
    "takes about a second, so elapsed times include CLI runtime (shutdown_command_s)",
    "ping loss inferred from busybox seq gaps at the configured interval; one ICMP flow per "
    "ordered host pair, so each flow exercises only the spine the kernel ECMP hash picked "
    "(recorded per flow in flow_paths_nominal)",
    "sonic-vs forwards in the Linux kernel; loss/convergence numbers describe this virtual "
    "lab only and are not a hardware convergence claim",
)


def _port_admin(client: SonicClient, port: str) -> str:
    return str(client.config_db().get("PORT", {}).get(port, {}).get("admin_status", ""))


def _peer_state(client: SonicClient, peer_ip: str) -> str:
    p = client.bgp_summary().get(peer_ip)
    return p.state if p is not None else "ABSENT"


# --------------------------------------------------------------------------- shared steps


def check_fabric_healthy(run: ScenarioRun) -> list[CheckResult]:
    """Every switch's sessions Established, nominal routes/ECMP everywhere, all pairs ping."""
    ctx = run.ctx
    out: list[CheckResult] = []
    for name, c in sorted(ctx.switches.items()):
        out.append(bgp_established(c, ctx.gen.expectations["bgp"]["devices"][name]))
    for leaf, routes in sorted(ctx.gen.expectations["routes"].items()):
        c = ctx.switches[leaf]
        out.append(check_routes(c, routes))
        out.append(check_ecmp_asic(c, routes))
    for src, dst in all_host_pairs(ctx.gen):
        out.append(ping_pair(ctx, src, dst, attempts=2))
    return [CheckResult(f"pre:{r.name}", r.device, r.passed, r.detail) for r in out]


def check_two_uplinks(run: ScenarioRun, leaf: str) -> CheckResult:
    c = run.ctx.switches[leaf]
    links = uplinks(run.ctx.gen, leaf)
    states = {lk.spine: _peer_state(c, lk.spine_ip) for lk in links}
    ok = len(links) == 2 and all(s == "Established" for s in states.values())
    return CheckResult("pre:leaf-two-uplinks-established", leaf, ok, {"uplinks": states})


def check_ports_admin_up(run: ScenarioRun, leaf: str, ports: list[str]) -> CheckResult:
    c = run.ctx.switches[leaf]
    admin = {p: _port_admin(c, p) for p in ports}
    return CheckResult(
        "pre:target-ports-admin-up", leaf, all(v == "up" for v in admin.values()), admin
    )


def bgp_specs(
    run: ScenarioRun, links: list[FabricLink], *, established: bool, spine_side: bool = True
) -> list[PollSpec]:
    """Leaf-side (and optionally spine-side) session state per link (observer clients)."""
    specs: list[PollSpec] = []

    def pred(state: Any) -> bool:
        return bool((state == "Established") == established)

    def state_probe(c: SonicClient, ip: str) -> Callable[[], Any]:
        return lambda: _peer_state(c, ip)

    for lk in links:
        leaf_c, spine_c = run.observer.switches[lk.leaf], run.observer.switches[lk.spine]
        specs.append(PollSpec(f"{lk.leaf}:bgp->{lk.spine}", state_probe(leaf_c, lk.spine_ip), pred))
        if spine_side:
            specs.append(
                PollSpec(f"{lk.spine}:bgp->{lk.leaf}", state_probe(spine_c, lk.leaf_ip), pred)
            )
    return specs


def _view_probe(c: SonicClient, view: str, prefixes: list[str]) -> Callable[[], Any]:
    return lambda: observe_view(c, view, prefixes)


def _equals(want: dict[str, str]) -> Callable[[Any], bool]:
    return lambda v: bool(v == want)


def route_specs(
    run: ScenarioRun, target: dict[str, list[dict[str, Any]]], prefixes: dict[str, list[str]]
) -> list[PollSpec]:
    """One poller per (leaf, view): observed summaries == the target expectation."""
    specs: list[PollSpec] = []
    for leaf, pfx in sorted(prefixes.items()):
        rows = [r for r in target[leaf] if r["prefix"] in pfx]
        c = run.observer.switches[leaf]
        for view in ROUTE_VIEWS:
            specs.append(
                PollSpec(
                    f"{leaf}:{view}",
                    _view_probe(c, view, pfx),
                    _equals(expected_view(view, rows)),
                )
            )
    return specs


def _poll(run: ScenarioRun, specs: list[PollSpec], t0: float, timeout_s: float) -> PollerGroup:
    return PollerGroup(
        specs,
        t0=t0,
        timeout_s=timeout_s,
        interval_s=run.spec.limits.poll_interval_s,
        clock=run.clock,
        sleep=run.sleep,
    )


def shut_ports(run: ScenarioRun, leaf: str, ports: list[str], group: PollerGroup) -> float:
    """Shut ports one by one (recorded BEFORE each command so restore covers partial
    failure). Returns the CLI runtime of the last command. Aborts on any failure."""
    c = run.ctx.switches[leaf]
    t_cmd = run.clock()
    for port in ports:
        run.state.setdefault("shut", []).append((leaf, port))
        t_cmd = run.clock()
        res = c.transport.run(["config", "interface", "shutdown", port], timeout=120)
        if not res.ok:
            group.abort()
            raise ScenarioAbort(f"shutdown {leaf} {port} failed rc={res.returncode}")
        run.note(f"{leaf}: config interface shutdown {port} ({run.clock() - t_cmd:.2f}s)")
    bad = {p: a for p in ports if (a := _port_admin(c, p)) != "down"}
    if bad:
        group.abort()
        raise ScenarioAbort(f"{leaf}: ports not admin down after shutdown: {bad}")
    return run.clock() - t_cmd


def startup_ports(run: ScenarioRun) -> None:
    """Restore: ``config interface startup`` for every port we shut, then verify admin up.
    Every port is attempted even if an earlier one fails."""
    errors: list[str] = []
    shut: list[tuple[str, str]] = run.state.get("shut", [])
    for leaf, port in shut:
        c = run.ctx.switches[leaf]
        try:
            res = c.transport.run(["config", "interface", "startup", port], timeout=120)
            run.note(f"{leaf}: config interface startup {port} (rc={res.returncode})")
        except CommandError as exc:  # pragma: no cover - transport-level failure
            errors.append(f"{leaf} {port}: {exc}")
    for leaf, port in shut:
        admin = _port_admin(run.ctx.switches[leaf], port)
        if admin != "up":
            errors.append(f"{leaf} {port} admin_status={admin!r}")
    if errors:
        raise RecoveryRequiredError(f"restore failed: {'; '.join(errors)}")


def common_postconditions(run: ScenarioRun, leaf: str) -> list[CheckResult]:
    """Restore verified: ports up, all sessions, nominal routes + ECMP in every view, all
    host pairs ping, and the touched leaf is back to intended == saved state."""
    ctx = run.ctx
    out: list[CheckResult] = []
    c = ctx.switches[leaf]
    shut = [p for lf, p in run.state.get("shut", []) if lf == leaf]
    admin = {p: _port_admin(c, p) for p in shut}
    out.append(
        CheckResult(
            "post:restored-ports-admin-up", leaf, all(v == "up" for v in admin.values()), admin
        )
    )
    for name, sc in sorted(ctx.switches.items()):
        exp = ctx.gen.expectations["bgp"]["devices"][name]
        out.append(wait_for(ctx, lambda sc=sc, exp=exp: bgp_established(sc, exp), 60))  # type: ignore[misc]
    for lf, routes in sorted(ctx.gen.expectations["routes"].items()):
        lc = ctx.switches[lf]
        out.append(wait_for(ctx, lambda lc=lc, routes=routes: check_routes(lc, routes), 60))  # type: ignore[misc]
        out.append(check_ecmp_asic(lc, routes))
    for src, dst in all_host_pairs(ctx.gen):
        out.append(ping_pair(ctx, src, dst, attempts=3))
    out.append(check_running_vs_intended(c, ctx.gen))
    out.append(check_saved_vs_running(c))
    return [
        CheckResult(f"post:{r.name.removeprefix('post:')}", r.device, r.passed, r.detail)
        for r in out
    ]


def flow_paths(run: ScenarioRun, pairs: list[tuple[str, str]]) -> dict[str, Any]:
    """Per ordered host pair: which spine the first-hop leaf's kernel ECMP hash picks
    (``ip route get ... iif <host port>``, read-only). ICMP flows hash on L3 only."""
    gen = run.ctx.gen
    spine_by_ip = {(lk.leaf, lk.spine_ip): lk.spine for lk in fabric_links(gen).values()}
    out: dict[str, Any] = {}
    for src, dst in pairs:
        src_dev = gen.devices[src]
        leaf = next(i.peer_device for i in src_dev.interfaces if i.link_kind == "host")
        port = next(
            i.port
            for i in gen.devices[leaf].interfaces
            if i.link_kind == "host" and i.peer_device == src
        )
        _, src_ip, _ = host_data_iface(src_dev)
        _, dst_ip, _ = host_data_iface(gen.devices[dst])
        gw, dev = run.ctx.switches[leaf].route_get(str(dst_ip), str(src_ip), port)
        out[f"{src}->{dst}"] = {
            "first_hop_leaf": leaf,
            "gateway": gw,
            "dev": dev,
            "spine": spine_by_ip.get((leaf, gw), "?"),
        }
    return out


def _fmt(r: PollResult, missing: str) -> str:
    return f"{r.elapsed_s:.2f}s" if r.elapsed_s is not None else missing


def _timings(results: list[PollResult]) -> dict[str, float | None]:
    return {r.name: (None if r.elapsed_s is None else round(r.elapsed_s, 3)) for r in results}


# --------------------------------------------------------------------------- uplink-failure


@dataclass
class UplinkFailure:
    """Shut one leaf uplink; measure detection, RIB/FIB/APPL/ASIC convergence and loss."""

    precheck_ids: frozenset[str] = frozenset(
        {"fabric-healthy", "leaf-two-uplinks-established", "target-ports-admin-up"}
    )

    def _setup(self, run: ScenarioRun) -> FabricLink:
        if "link" not in run.state:
            gen = run.ctx.gen
            lk = link(gen, run.params["leaf"], run.params["spine"])
            nominal = routes_with_links_down(gen, set())
            degraded = routes_with_links_down(gen, {(lk.leaf, lk.spine)})
            run.state.update(
                link=lk,
                nominal=nominal,
                degraded=degraded,
                changed=changed_routes(nominal, degraded),
            )
            run.measurements["target"] = {
                "link": lk.name,
                "leaf_port": lk.leaf_port,
                "spine_port": lk.spine_port,
                "watched_prefixes": run.state["changed"],
            }
        lk_: FabricLink = run.state["link"]
        return lk_

    def prechecks(self, run: ScenarioRun) -> list[CheckResult]:
        lk = self._setup(run)
        return [
            *check_fabric_healthy(run),
            check_two_uplinks(run, lk.leaf),
            check_ports_admin_up(run, lk.leaf, [lk.leaf_port]),
        ]

    def start(self, run: ScenarioRun) -> None:
        lk = self._setup(run)
        lim = run.spec.limits
        pairs = host_pairs_via(run.ctx.gen, lk.leaf)
        paths = flow_paths(run, pairs)
        for label, p in paths.items():
            # a remote leaf hashing this flow onto the failed spine depends on the SPINE
            # noticing the failure (the target leaf itself reroutes locally)
            p["exposed_to_far_side_detection"] = (
                p["first_hop_leaf"] != lk.leaf and p["spine"] == lk.spine
            )
            run.note(f"flow {label}: {p['first_hop_leaf']} -> {p['spine']} ({p['gateway']})")
        run.measurements["flow_paths_nominal"] = paths
        streams = []
        for src, dst in pairs:
            _, src_ip, _ = host_data_iface(run.ctx.gen.devices[src])
            _, dst_ip, _ = host_data_iface(run.ctx.gen.devices[dst])
            s = PingStream(
                run.ctx.hosts[src],
                src_ip,
                dst_ip,
                f"{src}->{dst}",
                lim.ping_interval_s,
                lim.ping_chunk,
                run.clock,
            )
            s.start()
            streams.append(s)
        run.state["streams"] = streams
        run.state["t_streams"] = run.clock()
        run.note(f"started {len(streams)} ping streams; baseline {lim.baseline_s}s")
        run.sleep(lim.baseline_s)

    def action(self, run: ScenarioRun) -> None:
        lk = self._setup(run)
        lim = run.spec.limits
        specs = [
            *bgp_specs(run, [lk], established=False),
            *route_specs(run, run.state["degraded"], run.state["changed"]),
        ]
        t0 = run.clock()
        run.state["t0"] = t0
        group = _poll(run, specs, t0, lim.convergence_timeout_s)
        try:
            run.measurements["shutdown_command_s"] = round(
                shut_ports(run, lk.leaf, [lk.leaf_port], group), 3
            )
            results = group.wait()
        except BaseException:
            group.abort()
            raise
        run.measurements["failure_polls"] = [r.as_dict() for r in results]
        run.measurements["failure_timings_s"] = _timings(results)
        conv = converged_at(results)
        run.measurements["failure_converged_s"] = None if conv is None else round(conv, 3)
        for r in results:
            run.note(f"{r.name:<28} {_fmt(r, 'NOT CONVERGED')}")
        self._split(run, lk, results)
        if conv is None:
            raise ScenarioAbort(
                f"convergence timeout ({lim.convergence_timeout_s}s): "
                f"{[r.name for r in results if not r.matched]}"
            )
        ss_start = run.clock() - t0
        run.sleep(lim.steady_state_s)
        run.state["steady"] = (ss_start, run.clock() - t0)
        # degraded steady state, verified with recorded reads
        for leaf, routes in sorted(run.state["degraded"].items()):
            c = run.ctx.switches[leaf]
            run.record(check_routes(c, routes, "degraded:routes-frr-kernel-appl-asic"))
            run.record(check_ecmp_asic(c, routes, "degraded:ecmp-asic"))
        leaf_c = run.ctx.switches[lk.leaf]
        states = {u.spine: _peer_state(leaf_c, u.spine_ip) for u in uplinks(run.ctx.gen, lk.leaf)}
        ok = all((st == "Established") == (s != lk.spine) for s, st in states.items())
        run.record(CheckResult("degraded:leaf-bgp", lk.leaf, ok, {"uplinks": states}))

    @staticmethod
    def _split(run: ScenarioRun, lk: FabricLink, results: list[PollResult]) -> None:
        """Leaf-local convergence vs far-side (spine) detection, as separate numbers."""
        local = converged_at([r for r in results if r.name.startswith(f"{lk.leaf}:")])
        spine = next(r for r in results if r.name == f"{lk.spine}:bgp->{lk.leaf}")
        leaf_bgp = next(r for r in results if r.name == f"{lk.leaf}:bgp->{lk.spine}")
        run.measurements["leaf_local_converged_s"] = None if local is None else round(local, 3)
        run.measurements["spine_detection_s"] = (
            None if spine.elapsed_s is None else round(spine.elapsed_s, 3)
        )
        if (
            run.recorder is not None
            and spine.elapsed_s is not None
            and leaf_bgp.elapsed_s is not None
            and spine.elapsed_s - leaf_bgp.elapsed_s > 10
        ):
            run.recorder.limitation(
                f"observed: shutting {lk.leaf} {lk.leaf_port} did not drop carrier on "
                f"{lk.spine} {lk.spine_port} (containerlab veth); {lk.spine} kept the session "
                f"until its BGP hold timer expired ({spine.elapsed_s:.1f}s after t0), so remote "
                f"leaves kept an ECMP path through {lk.spine} until then"
            )

    def restore(self, run: ScenarioRun) -> None:
        lk = self._setup(run)
        lim = run.spec.limits
        specs = [
            *bgp_specs(run, [lk], established=True),
            *route_specs(run, run.state["nominal"], run.state["changed"]),
        ]
        t_r = run.clock()
        run.state["t_restore"] = t_r
        group = _poll(run, specs, t_r, lim.recovery_timeout_s)
        try:
            startup_ports(run)
            results = group.wait()
        except BaseException:
            group.abort()
            raise
        run.measurements["restore_polls"] = [r.as_dict() for r in results]
        run.measurements["restore_timings_s"] = _timings(results)
        conv = converged_at(results)
        run.measurements["restore_converged_s"] = None if conv is None else round(conv, 3)
        for r in results:
            run.note(f"{r.name:<28} {_fmt(r, 'NOT RESTORED')}")
        if conv is None:
            raise RecoveryRequiredError(
                f"not reconverged within {lim.recovery_timeout_s}s: "
                f"{[r.name for r in results if not r.matched]}"
            )
        tail = run.clock()
        run.sleep(lim.steady_state_s)
        run.state["tail"] = (tail, run.clock())

    def postconditions(self, run: ScenarioRun) -> list[CheckResult]:
        return common_postconditions(run, self._setup(run).leaf)

    def stop(self, run: ScenarioRun) -> None:
        streams: list[PingStream] = run.state.get("streams", [])
        for s in streams:
            s.stop()
        t0 = run.state.get("t0", run.state.get("t_streams", run.clock()))
        lim = run.spec.limits
        t_r = run.state.get("t_restore")
        r_rel = None if t_r is None else t_r - t0
        tail = run.state.get("tail")
        out: dict[str, Any] = {}
        for s in streams:
            ps = probes(s.chunks, lim.ping_interval_s, t0)
            row: dict[str, Any] = {
                "overall": loss_summary(ps, lim.ping_interval_s),
                "baseline": loss_summary(ps, lim.ping_interval_s, None, 0.0),
                "failure_phase": loss_summary(ps, lim.ping_interval_s, 0.0, r_rel),
                "errors": s.errors,
            }
            if "steady" in run.state:
                a, b = run.state["steady"]
                row["degraded_steady_state"] = loss_summary(ps, lim.ping_interval_s, a, b)
            if r_rel is not None:
                row["restore_phase"] = loss_summary(ps, lim.ping_interval_s, r_rel, None)
            if tail is not None:
                row["tail"] = loss_summary(ps, lim.ping_interval_s, tail[0] - t0, tail[1] - t0)
            out[s.label] = row
            if run.recorder is not None:
                run.recorder.snapshot(
                    "pings",
                    s.label.replace("->", "_to_"),
                    "probes.json",
                    [{"t_s": round(p.t_s, 3), "ok": p.ok} for p in ps],
                )
        run.measurements["pings"] = out
        run.measurements["restore_started_s"] = None if r_rel is None else round(r_rel, 3)

    def evaluate(self, run: ScenarioRun) -> list[CheckResult]:
        lim = run.spec.limits
        m = run.measurements
        pings: dict[str, Any] = m.get("pings", {})
        conv = m.get("failure_converged_s")
        rconv = m.get("restore_converged_s")
        r_start = m.get("restore_started_s")
        out = [
            CheckResult(
                "expect:failure-converged-all-views",
                run.params["leaf"],
                conv is not None,
                {
                    "failure_converged_s": conv,
                    "leaf_local_converged_s": m.get("leaf_local_converged_s"),
                    "spine_detection_s": m.get("spine_detection_s"),
                    "timings_s": m.get("failure_timings_s"),
                },
            ),
            CheckResult(
                "expect:ecmp-restored-all-views",
                run.params["leaf"],
                rconv is not None,
                {"restore_converged_s": rconv, "timings_s": m.get("restore_timings_s")},
            ),
        ]
        steady = {k: v.get("degraded_steady_state", {}) for k, v in pings.items()}
        out.append(
            CheckResult(
                "expect:connectivity-preserved-degraded",
                run.params["leaf"],
                bool(steady)
                and all(s.get("sent", 0) > 0 and s.get("lost", 1) == 0 for s in steady.values()),
                {"degraded_steady_state": steady},
            )
        )
        bounded: dict[str, Any] = {}
        ok = conv is not None and rconv is not None and r_start is not None
        for label, row in pings.items():
            fl = row["failure_phase"]["last_loss_s"]
            rl = row.get("restore_phase", {}).get("last_loss_s")
            f_ok = fl is None or (conv is not None and fl <= conv + lim.post_convergence_grace_s)
            r_ok = rl is None or (
                rconv is not None
                and r_start is not None
                and rl <= r_start + rconv + lim.post_convergence_grace_s
            )
            ok &= f_ok and r_ok
            bounded[label] = {
                "failure_lost": row["failure_phase"]["lost"],
                "failure_max_window_s": row["failure_phase"]["max_window_s"],
                "failure_last_loss_s": fl,
                "restore_lost": row.get("restore_phase", {}).get("lost"),
                "restore_last_loss_s": rl,
                "within_convergence": f_ok and r_ok,
                "nominal_path": m.get("flow_paths_nominal", {}).get(label),
            }
        out.append(
            CheckResult("expect:loss-bounded-by-convergence", run.params["leaf"], ok, bounded)
        )
        tails = {k: v.get("tail", {}) for k, v in pings.items()}
        out.append(
            CheckResult(
                "expect:pings-recovered",
                run.params["leaf"],
                bool(tails)
                and all(t.get("sent", 0) > 0 and t.get("lost", 1) == 0 for t in tails.values()),
                {"tail": tails},
            )
        )
        return out


# --------------------------------------------------------------------------- fabric-isolation


@dataclass
class FabricIsolation:
    """Shut BOTH uplinks of a leaf: its host must lose all fabric reachability (proves data-
    plane tests cannot leak over the Docker management network), then restore."""

    precheck_ids: frozenset[str] = frozenset(
        {"fabric-healthy", "leaf-two-uplinks-established", "target-ports-admin-up"}
    )

    def _setup(self, run: ScenarioRun) -> list[FabricLink]:
        if "links" not in run.state:
            gen = run.ctx.gen
            links = uplinks(gen, run.params["leaf"])
            if len(links) < 2:
                raise ScenarioError(f"{run.params['leaf']} has {len(links)} uplinks; need 2")
            nominal = routes_with_links_down(gen, set())
            isolated = routes_with_links_down(gen, {(lk.leaf, lk.spine) for lk in links})
            run.state.update(
                links=links,
                nominal=nominal,
                isolated=isolated,
                changed=changed_routes(nominal, isolated),
            )
            run.measurements["target"] = {
                "links": [lk.name for lk in links],
                "leaf_ports": [lk.leaf_port for lk in links],
                "watched_prefixes": run.state["changed"],
            }
        links_: list[FabricLink] = run.state["links"]
        return links_

    def prechecks(self, run: ScenarioRun) -> list[CheckResult]:
        links = self._setup(run)
        leaf = run.params["leaf"]
        return [
            *check_fabric_healthy(run),
            check_two_uplinks(run, leaf),
            check_ports_admin_up(run, leaf, [lk.leaf_port for lk in links]),
        ]

    def start(self, run: ScenarioRun) -> None:
        self._setup(run)

    def action(self, run: ScenarioRun) -> None:
        links = self._setup(run)
        leaf = run.params["leaf"]
        lim = run.spec.limits
        # Only the isolated leaf's own views gate the negative test: remote leaves keep
        # stale paths until the spines' hold timers expire (observed ~165 s, see
        # uplink-failure), which does not affect whether the leaf's host can reach anyone.
        local = {leaf: run.state["changed"][leaf]}
        specs = [
            *bgp_specs(run, links, established=False, spine_side=False),
            *route_specs(run, run.state["isolated"], local),
        ]
        t0 = run.clock()
        group = _poll(run, specs, t0, lim.convergence_timeout_s)
        try:
            shut_ports(run, leaf, [lk.leaf_port for lk in links], group)
            results = group.wait()
        except BaseException:
            group.abort()
            raise
        run.measurements["isolation_polls"] = [r.as_dict() for r in results]
        run.measurements["isolation_timings_s"] = _timings(results)
        conv = converged_at(results)
        run.measurements["isolation_converged_s"] = None if conv is None else round(conv, 3)
        for r in results:
            run.note(f"{r.name:<28} {_fmt(r, 'NOT CONVERGED')}")
        if conv is None:
            raise ScenarioAbort(
                f"isolation not converged within {lim.convergence_timeout_s}s: "
                f"{[r.name for r in results if not r.matched]}"
            )
        neg = []
        for src, dst in host_pairs_via(run.ctx.gen, leaf):
            p = ping_pair(run.ctx, src, dst)
            neg.append(
                run.record(
                    CheckResult(
                        "fabric-isolation-ping-fails",
                        src,
                        not p.passed and "0 packets received" in " ".join(p.detail["summary"]),
                        {"leaf": leaf, "dst": dst, "ping": p.detail},
                    )
                )
            )
        run.state["negative"] = neg

    def restore(self, run: ScenarioRun) -> None:
        self._setup(run)
        lim = run.spec.limits
        specs = [
            *bgp_specs(run, run.state["links"], established=True),
            *route_specs(run, run.state["nominal"], run.state["changed"]),
        ]
        t_r = run.clock()
        group = _poll(run, specs, t_r, lim.recovery_timeout_s)
        try:
            startup_ports(run)
            results = group.wait()
        except BaseException:
            group.abort()
            raise
        run.measurements["restore_polls"] = [r.as_dict() for r in results]
        run.measurements["restore_timings_s"] = _timings(results)
        conv = converged_at(results)
        run.measurements["restore_converged_s"] = None if conv is None else round(conv, 3)
        for r in results:
            run.note(f"{r.name:<28} {_fmt(r, 'NOT RESTORED')}")
        if conv is None:
            raise RecoveryRequiredError(
                f"not reconverged within {lim.recovery_timeout_s}s: "
                f"{[r.name for r in results if not r.matched]}"
            )

    def postconditions(self, run: ScenarioRun) -> list[CheckResult]:
        return common_postconditions(run, run.params["leaf"])

    def stop(self, run: ScenarioRun) -> None:
        return None

    def evaluate(self, run: ScenarioRun) -> list[CheckResult]:
        neg: list[CheckResult] = run.state.get("negative", [])
        return [
            CheckResult(
                "expect:isolated-host-unreachable",
                run.params["leaf"],
                bool(neg) and all(r.passed for r in neg),
                {
                    "pairs": [f"{r.device}->{r.detail['dst']}" for r in neg],
                    "isolation_converged_s": run.measurements.get("isolation_converged_s"),
                },
            ),
            CheckResult(
                "expect:restored-ecmp-and-reachability",
                run.params["leaf"],
                run.measurements.get("restore_converged_s") is not None,
                {
                    "restore_converged_s": run.measurements.get("restore_converged_s"),
                    "timings_s": run.measurements.get("restore_timings_s"),
                },
            ),
        ]


IMPLEMENTATIONS: dict[str, type[UplinkFailure] | type[FabricIsolation]] = {
    "uplink-failure": UplinkFailure,
    "fabric-isolation": FabricIsolation,
}


def implementation(name: str) -> ScenarioImpl:
    from netops360.scenarios.remediation import HANDOFF_IMPLEMENTATIONS  # noqa: PLC0415

    if name in HANDOFF_IMPLEMENTATIONS:
        return HANDOFF_IMPLEMENTATIONS[name]()
    try:
        return IMPLEMENTATIONS[name]()
    except KeyError:
        raise ScenarioError(f"unknown scenario implementation {name!r}") from None
