#!/usr/bin/python
"""Ansible module: controller-side NetOps360 host operation (ADR-0005 option 2).

Runs on the controller (inventory sets ansible_connection: local) with the
interpreter that runs ansible-playbook, i.e. the project's uv environment, and
calls the netops360 package. It never connects to the device itself and never
writes to it: deploy only queues an approved per-host plan for the worker.
"""

from __future__ import annotations

DOCUMENTATION = r"""
module: netops360
short_description: NetOps360 controller-side host operations (no device-side Ansible)
options:
  action:
    choices: [precheck, backup, plan, deploy, postcheck, rollback, recovery]
    required: true
    type: str
  device: {type: str, required: true}
  env: {type: str, default: full}
  repo: {type: path, required: true}
  profile: {type: str}
  actor: {type: str, default: ansible}
  plan_id: {type: str}
  job_id: {type: str}
  wait: {type: bool, default: true}
  timeout: {type: int, default: 1800}
  resolve: {type: bool, default: false}
  note: {type: str, default: ""}
supports_check_mode: true
"""

from pathlib import Path

from ansible.module_utils.basic import AnsibleModule


def main() -> None:
    module = AnsibleModule(
        argument_spec={
            "action": {"type": "str", "required": True,
                       "choices": ["precheck", "backup", "plan", "deploy", "postcheck",
                                   "rollback", "recovery"]},
            "device": {"type": "str", "required": True},
            "env": {"type": "str", "default": "full"},
            "repo": {"type": "path", "required": True},
            "profile": {"type": "str", "default": None},
            "actor": {"type": "str", "default": "ansible"},
            "plan_id": {"type": "str", "default": None},
            "job_id": {"type": "str", "default": None},
            "wait": {"type": "bool", "default": True},
            "timeout": {"type": "int", "default": 1800},
            "resolve": {"type": "bool", "default": False},
            "note": {"type": "str", "default": ""},
        },
        supports_check_mode=True,
    )
    p = module.params
    try:
        from netops360.errors import NetOps360Error  # noqa: PLC0415
        from netops360.orchestration import HostOps  # noqa: PLC0415
    except ImportError as exc:
        module.fail_json(msg=f"netops360 not importable by {module._name}: {exc}; run "
                             "ansible-playbook via 'uv run' so the project interpreter is used")
        return
    check = module.check_mode
    try:
        ops = HostOps(Path(p["repo"]), p["env"], p["profile"])
        action = p["action"]
        if action == "precheck":
            res = ops.precheck(p["device"])
        elif action == "postcheck":
            res = ops.postcheck(p["device"])
        elif action == "backup":
            res = ops.backup(p["device"], check)
        elif action == "plan":
            res = ops.plan(p["device"], p["actor"], check)
        elif action == "deploy":
            res = ops.deploy(p["device"], p["actor"], plan_id=p["plan_id"], check_mode=check,
                             wait=p["wait"], timeout_s=p["timeout"])
        elif action == "rollback":
            if not p["job_id"]:
                module.fail_json(msg="rollback needs job_id")
            res = ops.rollback(p["job_id"], p["actor"], check, p["timeout"])
        else:
            if not p["job_id"]:
                module.fail_json(msg="recovery needs job_id")
            res = ops.recovery(p["job_id"], p["actor"], resolve=p["resolve"], note=p["note"],
                               check_mode=check)
    except NetOps360Error as exc:
        module.fail_json(msg=f"{type(exc).__name__}: {exc}", changed=False)
        return
    failed = bool(res.pop("failed", False))
    if failed:
        module.fail_json(**res)
    module.exit_json(**res)


if __name__ == "__main__":
    main()
