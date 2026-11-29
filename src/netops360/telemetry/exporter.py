"""The long-running polling exporter (``netops telemetry exporter``).

Runs on the lab host as the operator user, because it reads the switches with
``docker exec`` (sonic-vs) or key-only SSH (sonic-vm, one batched exec per device
per cycle); no monitoring container gets the Docker socket or the SSH key (T8).
It binds only to loopback or to an address inside the project's Docker
address pool (172.31.0.0/16, threat T20), e.g. the telemetry bridge gateway
172.31.250.1 that the Prometheus container scrapes; never to 0.0.0.0 or the
host LAN (threat T16).
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Network, ip_address
from pathlib import Path

from prometheus_client import ProcessCollector, generate_latest, start_http_server
from prometheus_client.registry import CollectorRegistry

from netops360.inventory.loader import load_and_validate
from netops360.lab.generated import load_generated
from netops360.lab.session import switch_transport
from netops360.telemetry.collector import (
    DeviceTarget,
    ExporterState,
    Poller,
    targets_from_generated,
)
from netops360.telemetry.logs import log
from netops360.telemetry.metrics import NetOpsCollector
from netops360.transports.base import Transport

ALLOWED_BIND_NETS = (IPv4Network("127.0.0.0/8"), IPv4Network("172.31.0.0/16"))


def parse_listen(value: str) -> tuple[str, int]:
    """``host:port`` -> (host, port); refuses wildcard and non-allowlisted addresses."""
    host, sep, port_s = value.rpartition(":")
    if not sep or not host:
        raise ValueError(f"--listen must be HOST:PORT, got {value!r}")
    try:
        addr = ip_address(host)
        port = int(port_s)
    except ValueError:
        raise ValueError(f"--listen must be IPv4:PORT, got {value!r}") from None
    if not isinstance(addr, IPv4Address) or not any(addr in n for n in ALLOWED_BIND_NETS):
        allowed = ", ".join(str(n) for n in ALLOWED_BIND_NETS)
        raise ValueError(f"refusing to bind {host}: allowed networks are {allowed}")
    if not 1 <= port <= 65535:
        raise ValueError(f"port out of range: {port}")
    return host, port


@dataclass
class ExporterConfig:
    env: str
    intent_dir: Path
    generated_dir: Path
    interval_s: float
    listen_host: str
    listen_port: int
    concurrency: int = 4
    device_timeout_s: float = 10.0


@dataclass
class Exporter:
    config: ExporterConfig
    state: ExporterState
    poller: Poller
    registry: CollectorRegistry

    def metrics_text(self) -> str:
        return generate_latest(self.registry).decode()


def default_listen(intent_dir: Path, env: str) -> tuple[str, int, int]:
    """(listen host, port, scrape interval) from intent/telemetry.yml."""
    bundle = load_and_validate(intent_dir, [env])
    p = bundle.telemetry.polling
    return str(p.exporter_listen), p.exporter_port, p.scrape_interval_seconds


def build_exporter(
    config: ExporterConfig,
    transport_factory: Callable[[DeviceTarget], Transport] | None = None,
) -> Exporter:
    bundle = load_and_validate(config.intent_dir, [config.env])
    gen = load_generated(config.intent_dir, config.generated_dir, config.env)
    targets = targets_from_generated(gen, list(bundle.telemetry.polling.targets))
    state = ExporterState(tuple(targets))
    if transport_factory is not None:
        factory = transport_factory
    else:
        cache: dict[str, Transport] = {}

        def factory(t: DeviceTarget) -> Transport:
            # Platform-selected: docker exec (sonic-vs) or SSH + sonic-vm variants.
            if t.name not in cache:
                cache[t.name] = switch_transport(config.env, gen.devices[t.name])
            return cache[t.name]

    poller = Poller(
        state,
        factory,
        gen,
        concurrency=config.concurrency,
        device_timeout_s=config.device_timeout_s,
    )
    registry = CollectorRegistry(auto_describe=True)
    registry.register(NetOpsCollector(state))
    ProcessCollector(namespace="netops_exporter", registry=registry)
    return Exporter(config, state, poller, registry)


def run_cycle(exporter: Exporter, logger: logging.Logger) -> None:
    snaps = exporter.poller.cycle()
    for s in snaps:
        if s.errors:
            log(
                logger,
                logging.WARNING,
                "device collection incomplete",
                device=s.device,
                device_up=s.up,
                duration_s=round(s.duration_s, 3),
                errors=dict(s.errors),
            )
    log(
        logger,
        logging.INFO,
        "poll cycle done",
        env=exporter.config.env,
        devices=len(snaps),
        devices_up=sum(1 for s in snaps if s.up),
        complete=sum(1 for s in snaps if s.complete),
        cycle_s=round(exporter.state.cycle_duration_s or 0.0, 3),
    )


def serve(
    exporter: Exporter,
    logger: logging.Logger,
    stop: threading.Event,
    *,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Serve /metrics and poll every ``interval_s`` until ``stop`` is set."""
    cfg = exporter.config
    server, thread = start_http_server(cfg.listen_port, cfg.listen_host, exporter.registry)
    log(
        logger,
        logging.INFO,
        "exporter listening",
        listen=f"{cfg.listen_host}:{cfg.listen_port}",
        env=cfg.env,
        targets=[t.name for t in exporter.state.targets],
        interval_s=cfg.interval_s,
        concurrency=cfg.concurrency,
        device_timeout_s=cfg.device_timeout_s,
    )
    try:
        while not stop.is_set():
            started = clock()
            try:
                run_cycle(exporter, logger)
            except Exception:  # keep serving; the failure is visible in metrics + logs
                logger.exception("poll cycle crashed")
            stop.wait(max(0.0, cfg.interval_s - (clock() - started)))
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        log(logger, logging.INFO, "exporter stopped")
