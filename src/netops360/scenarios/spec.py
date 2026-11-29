"""Declarative fault-scenario definitions (``scenarios/*.yml`` at the repo root).

The YAML file is the reviewable contract: what is touched (blast radius), what
must hold first (prechecks), what is done (action), what should happen
(expected), how it is undone (restore) and when to stop early (abort). The
behaviour itself lives in a registered Python implementation, selected by
``implementation``; loading fails if the YAML names prechecks the
implementation does not provide.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from netops360.errors import ScenarioError

_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{1,62}$")
_PARAM_VALUE_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ParamSpec(_Strict):
    description: str
    role: str | None = None  # device role the value must name (leaf/spine), if any
    required: bool = True


class BlastRadius(_Strict):
    devices: list[str]
    links: list[str] = Field(default_factory=list)
    traffic: str


class StepSpec(_Strict):
    id: str
    description: str


class ScenarioLimits(_Strict):
    convergence_timeout_s: float = 240
    recovery_timeout_s: float = 300
    poll_interval_s: float = 0.25
    ping_interval_s: float = 0.2
    ping_chunk: int = 25
    baseline_s: float = 3
    steady_state_s: float = 6
    post_convergence_grace_s: float = 2
    # Slice G hand-off scenarios: how long the fault is left for the incident/remediation
    # pipeline before the scenario force-restores (and fails), and its poll interval.
    handoff_timeout_s: float = 900
    handoff_poll_s: float = 3


class ScenarioSpec(_Strict):
    name: str
    implementation: str
    description: str
    disruptive: bool
    environments: list[str]
    params: dict[str, ParamSpec] = Field(default_factory=dict)
    blast_radius: BlastRadius
    prechecks: list[StepSpec]
    action: str
    expected: list[str]
    restore: str
    abort_conditions: list[str]
    limits: ScenarioLimits = Field(default_factory=ScenarioLimits)

    @field_validator("name", "implementation")
    @classmethod
    def _name(cls, v: str) -> str:
        if not _NAME_RE.fullmatch(v):
            raise ValueError(f"invalid name {v!r}")
        return v

    @field_validator("disruptive")
    @classmethod
    def _disruptive(cls, v: bool) -> bool:
        if not v:
            raise ValueError("fault scenarios are disruptive by definition (disruptive: true)")
        return v

    def render(self, text: str, params: dict[str, str]) -> str:
        return text.format(**params)

    def blast_radius_for(self, params: dict[str, str]) -> dict[str, Any]:
        return {
            "devices": [self.render(d, params) for d in self.blast_radius.devices],
            "links": [self.render(lk, params) for lk in self.blast_radius.links],
            "traffic": self.render(self.blast_radius.traffic, params),
        }


def load_spec(path: Path) -> ScenarioSpec:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        spec = ScenarioSpec.model_validate(data)
    except (OSError, yaml.YAMLError, ValidationError) as exc:
        raise ScenarioError(f"{path}: invalid scenario definition: {exc}") from None
    if spec.name != path.stem:
        raise ScenarioError(f"{path}: name {spec.name!r} must match the file name")
    return spec


def load_specs(directory: Path) -> dict[str, ScenarioSpec]:
    if not directory.is_dir():
        raise ScenarioError(f"scenario directory {directory} not found")
    specs = [load_spec(p) for p in sorted(directory.glob("*.yml"))]
    return {s.name: s for s in specs}


def parse_params(pairs: list[str]) -> dict[str, str]:
    """``["leaf=leaf1", "spine=spine1"]`` -> dict (strict: names and values are identifiers)."""
    out: dict[str, str] = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        if not sep or not _PARAM_VALUE_RE.fullmatch(key) or not _PARAM_VALUE_RE.fullmatch(value):
            raise ScenarioError(f"invalid --param {pair!r} (expected name=value)")
        if key in out:
            raise ScenarioError(f"--param {key} given twice")
        out[key] = value
    return out


def check_params(spec: ScenarioSpec, params: dict[str, str], roles: dict[str, str]) -> None:
    """Every required param given, no unknown ones, and role-typed values name such a device."""
    unknown = sorted(set(params) - set(spec.params))
    if unknown:
        raise ScenarioError(f"{spec.name}: unknown parameter(s) {unknown}")
    for name, p in spec.params.items():
        if name not in params:
            if p.required:
                raise ScenarioError(f"{spec.name}: missing required parameter {name!r}")
            continue
        if p.role is not None and roles.get(params[name]) != p.role:
            raise ScenarioError(
                f"{spec.name}: parameter {name}={params[name]!r} must name a {p.role} "
                f"in this environment"
            )
