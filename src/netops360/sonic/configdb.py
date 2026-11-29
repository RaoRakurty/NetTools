"""CONFIG_DB managed-scope view and RFC 6902 patch computation for GCU.

Managed scope (Slice B):
  * LOOPBACK_INTERFACE and INTERFACE -- whole tables (netops360 owns them)
  * PORT/<port>/admin_status -- only for ports the candidate uses

Nothing else in CONFIG_DB is read into the diff or written. Patches are in
CONFIG_DB JSON format as accepted by ``config apply-patch`` (observed on the
pinned image): keys containing ``/`` are escaped per RFC 6901 (``~1``), and a
table that does not exist yet is created with ``add /TABLE`` plus a value.
"""

from __future__ import annotations

from typing import Any

WHOLE_TABLES = ("LOOPBACK_INTERFACE", "INTERFACE")
PORT_FIELDS = ("admin_status",)

JsonObj = dict[str, Any]
PatchOp = dict[str, Any]


def escape_pointer_token(token: str) -> str:
    """RFC 6901: ``~`` -> ``~0``, ``/`` -> ``~1``."""
    return token.replace("~", "~0").replace("/", "~1")


def used_ports(candidate: JsonObj) -> list[str]:
    return sorted(candidate.get("PORT", {}))


def managed_view(config: JsonObj, ports: list[str]) -> JsonObj:
    """Project a full CONFIG_DB dump onto the managed scope (deterministic)."""
    view: JsonObj = {}
    for table in WHOLE_TABLES:
        view[table] = {k: dict(v) for k, v in sorted(config.get(table, {}).items())}
    port_view: JsonObj = {}
    for port in ports:
        fields = config.get("PORT", {}).get(port)
        if fields is None:
            port_view[port] = None  # port missing entirely
            continue
        port_view[port] = {f: fields[f] for f in PORT_FIELDS if f in fields}
    view["PORT"] = port_view
    return view


def _table_key_order(key: str) -> tuple[int, str]:
    # base entries ("Ethernet0") before address entries ("Ethernet0|10.0.0.1/31")
    return (1 if "|" in key else 0, key)


def compute_patch(running: JsonObj, candidate: JsonObj) -> list[PatchOp]:
    """RFC 6902 patch turning running's managed scope into candidate's.

    ``running`` is the full running CONFIG_DB (``sonic-cfggen -d --print-data``);
    ``candidate`` is ``config_db.base.json``. Empty list means no-op.
    Raises ValueError if a used port does not exist in running CONFIG_DB.
    """
    ports = used_ports(candidate)
    run = managed_view(running, ports)
    cand = managed_view(candidate, ports)
    ops: list[PatchOp] = []

    for table in WHOLE_TABLES:
        have: JsonObj = run[table]
        want: JsonObj = cand[table]
        if not have and want:
            ops.append({"op": "add", "path": f"/{table}", "value": want})
            continue
        if have and not want:
            ops.append({"op": "remove", "path": f"/{table}"})
            continue
        for key in sorted(set(have) - set(want), key=_table_key_order, reverse=True):
            ops.append({"op": "remove", "path": f"/{table}/{escape_pointer_token(key)}"})
        for key in sorted(want, key=_table_key_order):
            if key not in have:
                ops.append(
                    {
                        "op": "add",
                        "path": f"/{table}/{escape_pointer_token(key)}",
                        "value": want[key],
                    }
                )
            elif have[key] != want[key]:
                ops.append(
                    {
                        "op": "replace",
                        "path": f"/{table}/{escape_pointer_token(key)}",
                        "value": want[key],
                    }
                )

    for port in ports:
        have_fields = run["PORT"][port]
        if have_fields is None:
            raise ValueError(f"port {port} is not present in running CONFIG_DB PORT table")
        for fld, value in sorted(cand["PORT"][port].items()):
            path = f"/PORT/{escape_pointer_token(port)}/{fld}"
            if fld not in have_fields:
                ops.append({"op": "add", "path": path, "value": value})
            elif have_fields[fld] != value:
                ops.append({"op": "replace", "path": path, "value": value})
    return ops
