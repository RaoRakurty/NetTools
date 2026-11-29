"""Load and schema-validate the canonical intent tree.

Layout (ADR-0003)::

    intent/fabric.yml
    intent/policies.yml
    intent/telemetry.yml
    intent/environments/<name>.yml
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from netops360.domain.models import FORBIDDEN_BGP_KNOBS, IntentBundle
from netops360.domain.validation import validate_intent
from netops360.errors import IntentError, Violation

TOP_LEVEL_FILES = ("fabric", "policies", "telemetry")

# Custom PydanticCustomError types that map directly to violation codes.
_CUSTOM_CODES = frozenset(
    {"invalid_prefix", "invalid_address", "invalid_asn", "invalid_image", "role_field_mismatch"}
)


class _StrictLoader(yaml.SafeLoader):
    """SafeLoader that rejects duplicate mapping keys instead of silently overwriting."""


def _construct_mapping(loader: _StrictLoader, node: yaml.MappingNode) -> dict[Any, Any]:
    loader.flatten_mapping(node)
    result: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=True)
        if key in result:
            raise yaml.constructor.ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                f"duplicate key {key!r}",
                key_node.start_mark,
            )
        result[key] = loader.construct_object(value_node, deep=True)
    return result


_StrictLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_mapping,
)


def load_yaml_text(text: str, source: str) -> Any:
    try:
        return yaml.load(text, Loader=_StrictLoader)  # noqa: S506 (SafeLoader subclass)
    except yaml.YAMLError as exc:
        raise IntentError([Violation("YAML_ERROR", source, str(exc).replace("\n", " "))]) from None


def read_raw_intent(root: Path) -> dict[str, Any]:
    """Read every intent file into ``{"fabric": ..., ..., "environments": {name: ...}}``."""
    violations: list[Violation] = []
    raw: dict[str, Any] = {"environments": {}}

    def _read(path: Path, label: str) -> Any:
        if not path.is_file():
            violations.append(Violation("MISSING_FILE", label, f"{path} does not exist"))
            return None
        try:
            return load_yaml_text(path.read_text(encoding="utf-8"), label)
        except IntentError as exc:
            violations.extend(exc.violations)
            return None

    for name in TOP_LEVEL_FILES:
        raw[name] = _read(root / f"{name}.yml", f"{name}.yml")
    env_dir = root / "environments"
    env_files = sorted(env_dir.glob("*.yml")) if env_dir.is_dir() else []
    if not env_files:
        violations.append(Violation("MISSING_FILE", "environments/", "no environment files found"))
    for path in env_files:
        raw["environments"][path.stem] = _read(path, f"environments/{path.name}")
    if violations:
        raise IntentError(violations)
    return raw


def _scan_forbidden(node: Any, file: str, path: str = "") -> list[Violation]:
    out: list[Violation] = []
    if isinstance(node, Mapping):
        for key, value in node.items():
            sub = f"{path}.{key}" if path else str(key)
            if isinstance(key, str) and key.lower() in FORBIDDEN_BGP_KNOBS:
                out.append(
                    Violation(
                        "FORBIDDEN_BGP_KNOB",
                        f"{file}: {sub}",
                        f"{key!r} is forbidden (no allowas-in / as-override "
                        "without a demonstrated design requirement)",
                    )
                )
            out += _scan_forbidden(value, file, sub)
    elif isinstance(node, list):
        for i, item in enumerate(node):
            out += _scan_forbidden(item, file, f"{path}[{i}]")
    return out


def _file_of(loc: tuple[int | str, ...]) -> tuple[str, tuple[int | str, ...]]:
    if loc and loc[0] == "environments" and len(loc) > 1:
        return f"environments/{loc[1]}.yml", loc[2:]
    if loc and isinstance(loc[0], str) and loc[0] in TOP_LEVEL_FILES:
        return f"{loc[0]}.yml", loc[1:]
    return "intent", loc


def _format_loc(loc: tuple[int | str, ...]) -> str:
    text = ""
    for part in loc:
        text += f"[{part}]" if isinstance(part, int) else (f".{part}" if text else str(part))
    return text or "<root>"


def violations_from_validation_error(exc: ValidationError) -> list[Violation]:
    out: list[Violation] = []
    for err in exc.errors():
        file, rest = _file_of(tuple(err["loc"]))
        etype = str(err["type"])
        code = etype.upper() if etype in _CUSTOM_CODES else f"SCHEMA_{etype.upper()}"
        out.append(Violation(code, f"{file}: {_format_loc(rest)}", str(err["msg"])))
    return out


def parse_intent(raw: Mapping[str, Any]) -> IntentBundle:
    """Schema-validate raw intent data. Raises IntentError listing every problem."""
    violations: list[Violation] = []
    for name in TOP_LEVEL_FILES:
        violations += _scan_forbidden(raw.get(name), f"{name}.yml")
    environments = raw.get("environments") or {}
    if isinstance(environments, Mapping):
        for env_name, env_raw in environments.items():
            violations += _scan_forbidden(env_raw, f"environments/{env_name}.yml")
            if isinstance(env_raw, Mapping) and env_raw.get("name") != env_name:
                violations.append(
                    Violation(
                        "ENVIRONMENT_NAME_MISMATCH",
                        f"environments/{env_name}.yml",
                        f"'name' must equal the file stem {env_name!r}",
                    )
                )
    bundle: IntentBundle | None = None
    try:
        bundle = IntentBundle.model_validate(dict(raw))
    except ValidationError as exc:
        violations += violations_from_validation_error(exc)
    if violations or bundle is None:
        raise IntentError(violations)
    return bundle


def load_intent(root: Path) -> IntentBundle:
    return parse_intent(read_raw_intent(root))


def load_and_validate(root: Path, envs: Iterable[str] | None = None) -> IntentBundle:
    """Load, schema-validate and cross-validate. Raises IntentError on any violation."""
    bundle = load_intent(root)
    envs_list = None if envs is None else list(envs)
    violations = validate_intent(bundle, envs_list)
    if violations:
        raise IntentError(violations)
    return bundle


def canonical_json(data: Any) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def intent_digest(bundle: IntentBundle) -> str:
    """SHA-256 over the canonicalized, schema-normalized intent content.

    Independent of file mtimes, YAML formatting, comments and key order.
    """
    payload = canonical_json(bundle.model_dump(mode="json"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
