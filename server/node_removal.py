"""Administrator-confirmed removal of a lost node and its dependent routes."""

import hashlib
import json

import configurations
import database
import errors
import execution
import lifecycle
import relays
import topology


def prune(graph, nid, weights):
    removed = {v["id"] for v in graph["vertices"] if v.get("node_id") == nid}
    if not removed:
        return None
    # A direct modifier belongs to one wire. Never splice its endpoints together.
    direct = {v["id"] for v in graph["vertices"] if v["kind"] == "direct"}
    removed |= {v for edge in graph["edges"] if removed.intersection(edge) for v in edge if v in direct}
    graph["vertices"] = [v for v in graph["vertices"] if v["id"] not in removed]
    for v in graph["vertices"]:
        if v.get("node_id") in weights:
            v["weight"] = weights[v["node_id"]]
    graph["edges"] = [e for e in graph["edges"] if not removed.intersection(e)]
    graph["bindings"] = {"/".join(e): graph["bindings"]["/".join(e)] for e in graph["edges"]}
    for vid in removed:
        graph["address_book"].pop(vid, None)
    paths = topology.pairs(graph)
    graph["ports"] = {k: p for k, p in graph["ports"].items() if tuple(k.split("/")) in paths}
    return paths


def review(c, nid):
    node = database.get_node(c, nid)
    weights = dict(c.execute("SELECT id,weight FROM nodes"))
    accounts = [dict(r) for r in c.execute(
        "SELECT a.id,a.username FROM accounts a JOIN account_nodes n ON n.account_id=a.id "
        "WHERE n.node_id=? ORDER BY a.id", (nid,))]
    clients = [dict(id=m["id"], name=m["name"], applied_id=m["applied_id"], relay_id=m["relay_id"])
               for m in relays.members(c, nid)]
    impact = dict(id=nid, name=node["name"], accounts=accounts, clients=clients, links=[],
                  tunnel=bool(c.execute("SELECT 1 FROM node_tunnels WHERE node_id=?", (nid,)).fetchone()))
    graphs, changes = [], []
    touched = {r[0] for r in c.execute("SELECT configuration_id FROM rules WHERE node_id=?", (nid,))}
    jobs = {r["configuration_id"]: r for r in c.execute("SELECT * FROM jobs")}
    for cid, job in jobs.items():
        payload = json.loads(job["payload"])
        if nid in payload["wait"] or any(r["node_id"] == nid for r in payload["old"] + payload["new"]):
            touched.add(cid)
    for t in c.execute(
        "SELECT t.*,a.username FROM topologies t JOIN item_groups g ON g.id=t.group_id "
        "LEFT JOIN accounts a ON a.id=g.account_id ORDER BY t.id"
    ):
        graph = json.loads(t["graph"])
        paths = prune(graph, nid, weights)
        configs = configurations.members(c, t["id"])
        # A saved draft with no reachable pairs can still be edited if both endpoints remain.
        remove = bool(t["deleted"] or paths == {} and (
            any(not cfg["deleted"] for cfg in configs) or not all(topology.endpoints(graph))))
        affected = []
        for cfg in configs:
            cid = cfg["id"]
            pair = cfg["entry"], cfg["target"]
            drop = remove or cfg["deleted"] or (paths is not None and pair not in paths)
            replace = not drop and nid in execution.plan_nodes(cfg["desired"])
            applied = execution.runtime_plan(cfg)
            old_lost = bool(applied and any(v.get("node_id") == nid for v in applied["graph"]["vertices"]))
            if not (cid in touched or old_lost or replace or (drop and not cfg["deleted"])):
                continue
            plan = None
            if replace:
                plan = topology.compile_plan(graph, paths[pair], json.loads(cfg["desired"])["port"])
            action = "remove" if drop else "reroute" if replace else "cleanup"
            subscriptions = []
            if drop:
                subscriptions = [r[0] for r in c.execute(
                    "SELECT subscription_id FROM subscription_configurations WHERE configuration_id=? "
                    "ORDER BY subscription_id", (cid,))]
            affected.append(dict(id=cid, name=cfg["name"], action=action, revision=cfg["revision"],
                                 subscriptions=subscriptions))
            # Unrelated jobs follow their normal superseded-intent handling.
            changes.append((cid, action, plan, old_lost, jobs.get(cid) if drop or cid in touched else None))
        if paths is not None or affected:
            impact["links"].append(dict(id=t["id"], name=t["name"], owner=t["username"],
                                        remove=remove, revision=t["revision"], configurations=affected))
            if paths is not None:
                graphs.append((t["id"], graph, remove))
    # Recompute under the write transaction. A changed selection needs a new confirmation.
    stamp = execution.dump([impact, graphs, [(cid, plan, lost, job["phase"] if job else None)
                                            for cid, _, plan, lost, job in changes]])
    impact["confirm"] = hashlib.sha256(stamp.encode()).hexdigest()
    return impact, graphs, changes


def remove(c, nid, confirm):
    impact, graphs, changes = review(c, nid)
    if confirm != impact["confirm"]:
        raise errors.UserError("节点依赖已变化，请重新确认删除范围", status=409)
    for tid, graph, deleted in graphs:
        c.execute("UPDATE topologies SET graph=?,deleted=?,revision=revision+1 WHERE id=?",
                  (execution.dump(graph if deleted else topology.arrange(graph)), deleted, tid))
        if deleted:
            c.execute("DELETE FROM probe_bindings WHERE scope='topologies' AND owner_id=?", (tid,))
    for ident, action, plan, old_lost, job in changes:
        if action == "remove":
            c.execute("UPDATE configurations SET deleted=1,desired=NULL WHERE id=?", (ident,))
            c.execute("DELETE FROM subscription_configurations WHERE configuration_id=?", (ident,))
        elif plan:
            c.execute("UPDATE configurations SET desired=?,state='pending',error='',failover='{}',"
                      "revision=revision+1 WHERE id=?", (execution.dump(plan), ident))
        if action != "remove" and not old_lost and job and job["phase"] == "prepare":
            # The old ingress has not changed yet. Only the staged hops need cleanup.
            execution.retire(c, ident, json.loads(job["payload"])["new"][1:])
            c.execute("DELETE FROM jobs WHERE configuration_id=?", (ident,))
            c.execute("UPDATE configurations SET state='pending',error='' WHERE id=?", (ident,))
        elif action in ("remove", "cleanup") or old_lost or job:
            execution.withdraw(c, ident, execution.possibly_live_rules(c, ident, job))
    relays.detach(c, nid)
    c.execute("UPDATE accounts SET revision=revision+1 WHERE id IN "
              "(SELECT account_id FROM account_nodes WHERE node_id=?)", (nid,))
    c.execute("DELETE FROM quality_pairs WHERE source=? OR target=?", (nid, nid))
    lifecycle.delete_node(c, nid)
    return {"deleted": True}
