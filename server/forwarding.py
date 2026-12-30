"""The authoritative owned-rule snapshot for each node."""

import hashlib
import json


def node_rule_rows(c, node):
    """Rules as the node gets them: a tunnel rule carries its current user."""
    import tunnels

    if node["deleting"]:
        return []
    rows = [
        dict(r)
        for r in c.execute(
            """SELECT r.*,c.name AS configuration_name
        FROM rules r JOIN configurations c ON c.id=r.configuration_id WHERE r.node_id=? ORDER BY r.id""",
            (node["id"],),
        )
    ]
    tunnel = tunnels.row(c, node["id"]) if any(r["kind"] == "tunnel" for r in rows) else None
    for r in rows:
        if r["kind"] == "tunnel" and tunnel:
            r["spec"] = tunnels.wire_spec(tunnel, r)
    return rows


def rule_line(r):
    if r["kind"] == "tunnel":
        return f"{r['id']} tunnel {r['port']} {r['host']} {r['tport']} {r['spec']}"
    return f"{r['id']} both {r['port']} {r['host']} {r['tport']}" + (" " + r["route"] if r["route"] else "")


def node_rules(c, node):
    """The hashed snapshot: rule lines, then the node's tunnel spec if it has one."""
    import tunnels

    lines = [rule_line(r) for r in node_rule_rows(c, node)]
    spec = tunnels.node_spec(c, node)
    return lines + ["tunnel " + spec] if spec else lines


def rules_version(lines):
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()[:12]


def reserved(c, nid, exclude_configuration=None, *, allow_owned_retired=False, include_relay=True):
    """Only exempt this configuration's ingress, never another owner's port.

    Tunnel rules hold no port; the node's tunnel port is reserved instead."""
    import tunnels

    ingress_ids = set()
    jobs = list(c.execute("SELECT configuration_id,payload FROM jobs"))
    if exclude_configuration is not None:
        row = c.execute(
            "SELECT applied FROM configurations WHERE id=?", (exclude_configuration,)
        ).fetchone()
        if row and row[0]:
            ingress_ids.add(json.loads(row[0])["rules"][0]["id"])
        for job in jobs:
            if job["configuration_id"] == exclude_configuration:
                ingress_ids.add(json.loads(job["payload"])["new"][0]["id"])
    result = {
        r["port"]
        for r in c.execute("SELECT * FROM rules WHERE node_id=? AND kind='kernel'", (nid,))
        if r["configuration_id"] != exclude_configuration or r["id"] not in ingress_ids
    }
    if include_relay:
        result.update(r[0] for r in c.execute("SELECT port FROM node_relays WHERE node_id=?", (nid,)))
    tunnel = tunnels.port(c, nid)
    if tunnel:
        result.add(tunnel)
    for row in c.execute("SELECT port FROM retired_ports WHERE node_id=?", (nid,)):
        owners = {
            r[0]
            for r in c.execute(
                "SELECT configuration_id FROM retirements WHERE node_id=? AND port=?",
                (nid, row[0]),
            )
        }
        if not (allow_owned_retired and owners == {exclude_configuration}):
            result.add(row[0])

    for row in c.execute(
        "SELECT f.id,f.desired FROM configurations f JOIN topologies t ON t.id=f.topology_id "
        "WHERE f.deleted=0 AND t.suspended=0 AND f.desired IS NOT NULL"
    ):
        plan = json.loads(row["desired"])
        if row["id"] != exclude_configuration and plan["entry"] == nid and plan.get("port"):
            result.add(plan["port"])
    for row in jobs:
        rules = json.loads(row["payload"])["new"]
        if row["configuration_id"] == exclude_configuration:
            rules = rules[1:]
        result.update(x["port"] for x in rules if x["node_id"] == nid and x.get("kind", "kernel") == "kernel")
    return result
