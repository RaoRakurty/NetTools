"""Load the generated artifacts of one environment, failing closed when stale."""

from __future__ import annotations

import json
from dataclasses import dataclass
from ipaddress import IPv4Network
from pathlib import Path
from typing import Any

import yaml

from netops360.domain.derive import DeviceModel
from netops360.errors import IntentError, LabError
from netops360.inventory.loader import load_and_validate
from netops360.rendering.generator import MANIFEST, diff_against_disk, render_environment
from netops360.rendering.serialize import sha256_hex


@dataclass(frozen=True)
class GeneratedEnv:
    env: str
    root: Path
    intent_sha256: str
    manifest_sha256: str
    devices: dict[str, DeviceModel]
    expectations: dict[str, Any]
    mgmt_subnet: IPv4Network

    def switches(self) -> list[DeviceModel]:
        return [d for _, d in sorted(self.devices.items()) if d.role.is_switch]

    def hosts(self) -> list[DeviceModel]:
        return [d for _, d in sorted(self.devices.items()) if not d.role.is_switch]

    def candidate_config_db(self, device: str) -> dict[str, Any]:
        data: dict[str, Any] = json.loads(
            (self.root / "sonic" / device / "config_db.base.json").read_text()
        )
        return data

    def candidate_frr(self, device: str) -> str:
        return (self.root / "sonic" / device / "frr.conf").read_text()

    def topology_path(self) -> Path:
        return self.root / "containerlab" / "topology.clab.yml"


def check_fresh(intent_dir: Path, generated_root: Path, env: str) -> None:
    """Raise LabError unless artifacts/generated/<env>/ matches current intent byte-for-byte."""
    try:
        bundle = load_and_validate(intent_dir, [env])
    except IntentError as exc:
        raise LabError(
            f"intent invalid ({len(exc.violations)} violations); fix intent first"
        ) from exc
    problems = diff_against_disk(render_environment(bundle, env), generated_root / env)
    if problems:
        raise LabError(
            f"generated artifacts for {env} are STALE vs intent ({'; '.join(problems[:5])}); "
            "run 'make generate' and review the diff"
        )


def load_generated(intent_dir: Path, generated_root: Path, env: str) -> GeneratedEnv:
    check_fresh(intent_dir, generated_root, env)
    root = generated_root / env
    manifest_bytes = (root / MANIFEST).read_bytes()
    manifest = json.loads(manifest_bytes)
    topology = yaml.safe_load((root / "containerlab" / "topology.clab.yml").read_text())
    devices = {
        p.stem: DeviceModel.model_validate_json(p.read_text())
        for p in sorted((root / "model").glob("*.json"))
    }
    return GeneratedEnv(
        env=env,
        root=root,
        intent_sha256=str(manifest["intent_sha256"]),
        manifest_sha256=sha256_hex(manifest_bytes),
        devices=devices,
        expectations=json.loads((root / "validation" / "expectations.json").read_text()),
        mgmt_subnet=IPv4Network(topology["mgmt"]["ipv4-subnet"]),
    )
