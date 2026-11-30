"""Static policy checks of the GitHub Actions workflows (Slice H; threat model T5, T6, T9).

Pure file parsing: no network, no GitHub. These encode the supply-chain and
trust-separation rules so a workflow edit that breaks them fails PR CI.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

pytestmark = [pytest.mark.unit, pytest.mark.offline]

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_DIR = REPO_ROOT / ".github" / "workflows"
WORKFLOWS = sorted([*WORKFLOW_DIR.glob("*.yml"), *WORKFLOW_DIR.glob("*.yaml")])

SHA_PIN = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")
DOCKER_DIGEST = re.compile(r"^docker://[^@\s]+@sha256:[0-9a-f]{64}$")
VERSION_COMMENT = re.compile(r"#\s*v\d+\.\d+\.\d+\b")

# Workflows that run untrusted (PR) code: no secrets of any kind.
PR_WORKFLOWS = {"ci.yml", "codeql.yml"}

# The only write scopes any job may hold, per (workflow, job).
ALLOWED_WRITES: dict[tuple[str, str], set[str]] = {
    ("codeql.yml", "analyze"): {"security-events"},
    ("release.yml", "attest"): {"id-token", "attestations"},
}


def _load(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text())
    assert isinstance(data, dict), f"{path.name}: not a mapping"
    return data


def _code(path: Path) -> str:
    """Workflow text without whole-line comments (comments may name forbidden things)."""
    return "\n".join(
        line for line in path.read_text().splitlines() if not line.lstrip().startswith("#")
    )


def _triggers(doc: dict[str, Any]) -> set[str]:
    # PyYAML (YAML 1.1) parses the bare key `on` as boolean True.
    on = doc.get("on", doc.get(True))
    if isinstance(on, str):
        return {on}
    if isinstance(on, list):
        return {str(t) for t in on}
    if isinstance(on, dict):
        return {str(t) for t in on}
    raise AssertionError(f"unrecognised `on:` value: {on!r}")


def _jobs(doc: dict[str, Any]) -> dict[str, dict[str, Any]]:
    jobs = doc.get("jobs")
    assert isinstance(jobs, dict) and jobs, "workflow has no jobs"
    return jobs


def _uses(doc: dict[str, Any]) -> list[str]:
    found: list[str] = []
    for job in _jobs(doc).values():
        if "uses" in job:  # reusable workflow call
            found.append(str(job["uses"]))
        found.extend(str(step["uses"]) for step in job.get("steps", []) if "uses" in step)
    return found


def _is_self_hosted(runs_on: Any) -> bool:
    if isinstance(runs_on, str):
        return runs_on == "self-hosted"
    if isinstance(runs_on, list):
        return "self-hosted" in runs_on
    if isinstance(runs_on, dict):  # {group: ..., labels: ...} targets runner groups
        labels = runs_on.get("labels", [])
        return "group" in runs_on or "self-hosted" in (
            [labels] if isinstance(labels, str) else labels
        )
    return False


def _write_scopes(perms: Any) -> set[str]:
    if perms is None:
        return set()
    if isinstance(perms, str):
        assert perms in {"read-all", "write-all"}, f"unknown permissions shorthand {perms!r}"
        return {"*"} if perms == "write-all" else set()
    assert isinstance(perms, dict), f"permissions must be a mapping, got {perms!r}"
    return {scope for scope, level in perms.items() if level == "write"}


ids = [p.name for p in WORKFLOWS]


def test_workflows_exist() -> None:
    names = {p.name for p in WORKFLOWS}
    assert {"ci.yml", "codeql.yml", "release.yml", "live-lab.yml"} <= names


@pytest.mark.parametrize("path", WORKFLOWS, ids=ids)
def test_actions_pinned_by_full_sha(path: Path) -> None:
    doc = _load(path)
    for ref in _uses(doc):
        if ref.startswith("./"):
            continue  # local action/workflow: versioned with this repo
        if ref.startswith("docker://"):
            assert DOCKER_DIGEST.match(ref), f"{path.name}: docker action not digest-pinned: {ref}"
            continue
        assert SHA_PIN.match(ref), f"{path.name}: action not pinned to a 40-hex SHA: {ref}"


@pytest.mark.parametrize("path", WORKFLOWS, ids=ids)
def test_sha_pins_carry_a_version_comment(path: Path) -> None:
    for n, line in enumerate(path.read_text().splitlines(), 1):
        if re.search(r"\buses:\s*[^.\s]\S*@[0-9a-f]{40}", line):
            assert VERSION_COMMENT.search(line), f"{path.name}:{n}: add `# vX.Y.Z` after the SHA"


@pytest.mark.parametrize("path", WORKFLOWS, ids=ids)
def test_least_privilege_permissions(path: Path) -> None:
    doc = _load(path)
    assert "permissions" in doc, f"{path.name}: top-level permissions must be explicit"
    top = _write_scopes(doc["permissions"])
    assert not top, f"{path.name}: top-level permissions grant write ({top}); elevate per job"
    for name, job in _jobs(doc).items():
        granted = _write_scopes(job.get("permissions"))
        assert "*" not in granted, f"{path.name}:{name}: write-all is forbidden"
        allowed = ALLOWED_WRITES.get((path.name, name), set())
        assert granted <= allowed, (
            f"{path.name}:{name}: unexpected write scopes {granted - allowed}"
        )


@pytest.mark.parametrize("path", WORKFLOWS, ids=ids)
def test_no_pull_request_target(path: Path) -> None:
    assert "pull_request_target" not in _triggers(_load(path))
    assert "pull_request_target" not in _code(path), f"{path.name}: uses pull_request_target"


@pytest.mark.parametrize("path", WORKFLOWS, ids=ids)
def test_self_hosted_only_in_dispatch_only_workflows(path: Path) -> None:
    doc = _load(path)
    self_hosted = [n for n, j in _jobs(doc).items() if _is_self_hosted(j.get("runs-on"))]
    if self_hosted:
        assert _triggers(doc) == {"workflow_dispatch"}, (
            f"{path.name}: self-hosted jobs {self_hosted} need a workflow_dispatch-only trigger"
        )
        for name in self_hosted:
            assert _jobs(doc)[name].get("environment"), (
                f"{path.name}:{name}: self-hosted job must use a protected environment"
            )


def test_lab_runner_label_is_used_only_by_live_lab() -> None:
    for path in WORKFLOWS:
        if path.name != "live-lab.yml":
            assert "netops360-lab" not in _code(path), f"{path.name} targets the lab runner"


@pytest.mark.parametrize("path", WORKFLOWS, ids=ids)
def test_jobs_have_timeouts(path: Path) -> None:
    for name, job in _jobs(_load(path)).items():
        if "uses" in job:
            continue  # reusable-workflow calls cannot set timeout-minutes
        timeout = job.get("timeout-minutes")
        assert isinstance(timeout, int) and 0 < timeout <= 120, (
            f"{path.name}:{name}: set timeout-minutes (1-120)"
        )


@pytest.mark.parametrize("path", WORKFLOWS, ids=ids)
def test_checkout_does_not_persist_credentials(path: Path) -> None:
    for name, job in _jobs(_load(path)).items():
        for step in job.get("steps", []):
            if str(step.get("uses", "")).startswith("actions/checkout@"):
                assert step.get("with", {}).get("persist-credentials") is False, (
                    f"{path.name}:{name}: checkout must set persist-credentials: false"
                )


@pytest.mark.parametrize(
    "path", [p for p in WORKFLOWS if p.name in PR_WORKFLOWS], ids=lambda p: p.name
)
def test_pr_workflows_use_no_secrets(path: Path) -> None:
    text = _code(path)
    assert "secrets." not in text, f"{path.name}: PR CI must not reference secrets"
    assert "secrets: inherit" not in text


def test_live_lab_inputs_are_allowlisted_and_sha_bound() -> None:
    doc = _load(WORKFLOW_DIR / "live-lab.yml")
    inputs = (doc.get("on", doc.get(True)) or {})["workflow_dispatch"]["inputs"]
    assert inputs["target"]["type"] == "choice"
    assert set(inputs["target"]["options"]) == {"minimal", "full", "full-gnmi"}
    assert inputs["sha"]["required"] is True
    text = (WORKFLOW_DIR / "live-lab.yml").read_text()
    assert '"$INPUT_SHA" == "$GITHUB_SHA"' in text


def test_linked_secrets_symlink_keeps_checkout_clean(tmp_path: Path) -> None:
    """live-lab.yml links secrets -> host dir; evidence must not record git dirty=True.

    Regression: `secrets/` (trailing slash) matches directories only, so the symlink
    showed up as untracked in the first live-lab run (46293664522).
    """
    import shutil
    import subprocess

    git_bin = shutil.which("git")
    if git_bin is None:
        pytest.skip("git not installed")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".gitignore").write_text((REPO_ROOT / ".gitignore").read_text())
    host_dir = tmp_path / "host-secrets"
    host_dir.mkdir()
    (repo / "secrets").symlink_to(host_dir)

    def git(*args: str) -> str:
        return subprocess.run(  # noqa: S603 - fixed argv, test-owned temp repo
            [git_bin, "-C", str(repo), *args], check=True, capture_output=True, text=True
        ).stdout

    git("init", "-q")
    assert git("status", "--porcelain", "--untracked-files=all", "--", "secrets") == ""


def test_lab_runner_cleanup_trap_uses_a_global_run_dir() -> None:
    """The EXIT trap fires after cmd_run_once returns, so a `local` run dir is gone
    by then (set -u: 'unbound variable', exit 1, dir left behind; seen on runs
    46293664522 and 46315211567)."""
    text = (REPO_ROOT / "scripts" / "ci" / "lab-runner.sh").read_text()
    assert re.search(r"^RUN_DIR=\"\"$", text, re.MULTILINE), "RUN_DIR must be global"
    assert "local run_dir" not in text and "local RUN_DIR" not in text
    assert "trap cleanup EXIT" in text


def test_image_fetch_script_pins_match_the_documented_tested_build() -> None:
    """scripts/fetch-sonic-images.sh must pin the same build the docs and intent record."""
    script = (REPO_ROOT / "scripts" / "fetch-sonic-images.sh").read_text()
    matrix = (REPO_ROOT / "docs" / "compatibility_matrix.md").read_text()
    fabric = yaml.safe_load((REPO_ROOT / "intent" / "fabric.yml").read_text())["platform"]
    vs_sha = re.search(r'^VS_SHA256="([0-9a-f]{64})"$', script, re.MULTILINE)
    vs_id = re.search(r'^VS_IMAGE_ID="(sha256:[0-9a-f]{64})"$', script, re.MULTILINE)
    assert vs_sha and vs_id
    assert f"`{vs_sha.group(1)[:8]}…{vs_sha.group(1)[-5:]}`" in matrix
    assert vs_id.group(1) in matrix
    assert 'VS_TAG="docker-sonic-vs:${BRANCH}"' in script
    assert fabric["switch_image"] == "docker-sonic-vs:202511"
    assert 'VM_TAG="vrnetlab/sonic_sonic-vs:${BRANCH}-${BUILD}"' in script
    assert fabric["switch_vm_image"] == "vrnetlab/sonic_sonic-vs:202511-1290417"
    assert "--https-only" in script  # downloads never fall back to plain HTTP
