"""Per-configuration two-phase execution. Saving topology never runs this code."""

import asyncio
import collections
import copy
import json
import logging
import time
import agent_v3
import database
import errors
import forwarding
import node_addresses
import node_sync
import quotas
import accounts
import settings
import topology
import target_addresses
import tunnels
import validation

ACTIVE_SYNC_TIMEOUT = 300
ACTIVE_OFFLINE_TIMEOUT = 60


def dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def get(c, ident):
    row = c.execute("SELECT * FROM configurations WHERE id=?", (ident,)).fetchone()
    if row is None:
        raise errors.UserError("配置不存在", status=404)
    return dict(row)


def runtime_plan(config):
    return json.loads(config["applied"])["plan"] if config["applied"] else None


def applied_rules_present(c, config):
    if not config["applied"]:
        return False
    fields = ("id", "node_id", "port", "host", "tport", "route", "kind", "spec")
    actual = {
        tuple(r[k] for k in fields)
        for r in c.execute("SELECT * FROM rules WHERE configuration_id=?", (config["id"],))
    }
    return all(
        tuple(r.get(k, "kernel" if k == "kind" else "") for k in fields) in actual
        for r in json.loads(config["applied"])["rules"]
    )


def applied_target(c, config):
    target = json.loads(config["applied"])["target"]
    current = target_addresses.resolve(c, runtime_plan(config), current=True)
    return (
        dict(current)
        if current and (current["host"], current["port"]) == (target["host"], target["port"])
        else target
    )


def event(c, ident, message):
    c.execute(
        "INSERT INTO configuration_events(configuration_id,ts,message) VALUES (?,?,?)",
        (ident, int(time.time()), message),
    )


def operational(plan):
    if not plan:
        return None
    g, path = topology.wire_graph(plan["graph"], plan["graph_path"])
    by = {v["id"]: v for v in g["vertices"]}
    result = []
    for i, vid in enumerate(path[:-1]):
        v = by[vid]
        if i == 0 and v.get("forward") == "tunnel":
            # The tunnel's own listen and egress settings travel in the node's spec.
            result.append((v["node_id"], "tunnel", None))
            continue
        incoming = (
            v.get("address") if i == 0 else g["bindings"][path[i - 1] + "/" + vid]["to"][vid]
        )
        outgoing = g["bindings"][vid + "/" + path[i + 1]]["from"][vid]
        book = g["address_book"][vid]
        result.append(
            (
                v["node_id"],
                book[incoming]["host"],
                None if outgoing == "@auto" else node_addresses.routing(book[outgoing]),
            )
        )
    return result, plan["target"], plan.get("port"), target_addresses.selected(plan)


def confirmed(c, nodes):
    for nid in nodes:
        n = database.get_node(c, nid)
        if (
            n["manual_required"]
            or n["state"] != "ok"
            or n["applied_generation"] != n["desired_generation"]
            or n["reported_v"] != forwarding.rules_version(forwarding.node_rules(c, n))
        ):
            return False
    return True


def ready(c, nid, now, *, shared=False, settled=None):
    """settled: the nodes in step at the start of this tick. Work started in the tick then
    goes to a node together, while a change from an earlier tick still blocks it."""
    n = database.get_node(c, nid)
    if n["deleting"] or n["manual_required"]:
        raise errors.WaitingError(f"{n['name']} 等待本机确认")
    kind = n["desired_mode"]
    if n["installed_agent"] != kind or agent_v3.newer(
        settings.MINIMUM_AGENT[kind + "_agent"], n["agent"] or "0.0.0"
    ):
        raise errors.WaitingError(f"{n['name']} 等待 Agent 升级")
    if c.execute("SELECT 1 FROM migration_nodes WHERE node_id=?", (nid,)).fetchone():
        raise errors.WaitingError(f"{n['name']} 等待清理旧配置")
    if kind == "active" and (n["last_seen"] is None or now - n["last_seen"] >= 30):
        raise errors.WaitingError(f"{n['name']} 离线，等待连接")
    if nid not in settled if settled is not None else n["applied_generation"] != n["desired_generation"]:
        raise errors.WaitingError(f"{n['name']} 正在同步其他配置")
    if n["state"] == "error":
        detail = "节点异常" if shared else n["err"] or "节点异常"
        raise errors.WaitingError(f"{n['name']}：{detail}")
    return n


def put_rule(c, ident, r, phase):
    c.execute("DELETE FROM retired_traffic_rules WHERE rule_id=?", (r["id"],))
    c.execute(
        "INSERT INTO rules(id,configuration_id,phase,node_id,port,host,tport,route,kind,spec) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            r["id"],
            ident,
            phase,
            r["node_id"],
            r["port"],
            r["host"],
            r["tport"],
            r.get("route", ""),
            r.get("kind", "kernel"),
            r.get("spec", ""),
        ),
    )


def remove_rule(c, rule):
    c.execute("INSERT OR IGNORE INTO retired_traffic_rules(rule_id,node_id) VALUES (?,?)",
              (rule["id"], rule["node_id"]))
    c.execute("DELETE FROM rules WHERE id=?", (rule["id"],))


def retire(c, ident, rules):
    for r in rules:
        remove_rule(c, r)
        if r.get("kind") == "tunnel":
            # No port to hold back; deletion still waits for the node to confirm removal.
            c.execute("INSERT OR IGNORE INTO retirements VALUES (?,?,0)", (ident, r["node_id"]))
            continue
        # A reused ingress port still belongs to the replacement rule.
        if c.execute(
            "SELECT 1 FROM rules WHERE node_id=? AND port=?", (r["node_id"], r["port"])
        ).fetchone():
            continue
        c.execute("INSERT OR IGNORE INTO retired_ports VALUES (?,?)", (r["node_id"], r["port"]))
        c.execute(
            "INSERT OR IGNORE INTO retirements VALUES (?,?,?)", (ident, r["node_id"], r["port"])
        )


def possibly_live_rules(c, ident, job=None):
    rules = {r["id"]: dict(r) for r in c.execute("SELECT * FROM rules WHERE configuration_id=?", (ident,))}
    if job:
        payload = json.loads(job["payload"])
        # A rollback can have removed the ingress from the ledger before the agent
        # acknowledged it. In prepare, the new ingress has not been sent yet.
        staged = payload["new"][1:] if job["phase"] == "prepare" else payload["new"]
        rules.update({r["id"]: r for r in payload["old"] + staged})
    return list(rules.values())


def withdraw(c, ident, rules, *, state="pending", error=""):
    retire(c, ident, rules)
    c.execute("DELETE FROM jobs WHERE configuration_id=?", (ident,))
    c.execute(
        "UPDATE configurations SET applied=NULL,error=?,failover='{}',revision=revision+1,"
        "state=CASE WHEN deleted=1 THEN 'deleting' ELSE ? END WHERE id=?",
        (error, state, ident),
    )


def plan_nodes(plan):
    if not plan:
        return set()
    doc = json.loads(plan)
    chosen = set(doc["graph_path"])
    return {v["node_id"] for v in doc["graph"]["vertices"] if v["id"] in chosen and v.get("node_id")}


GATED = ("quota", "paused")
RESUMING = "等待节点确认清理后恢复"


def quota_gate(c, config, job, exhausted, now, paused=""):
    """Withdraw rules on exhausted nodes, keeping desired so the entry port stays reserved.

    paused is the reason an inactive account is paused: every node then counts as exhausted.
    """
    if config["suspended"] or (not exhausted and not paused and config["state"] not in GATED):
        return False
    ident = config["id"]
    desired_nodes = plan_nodes(config["desired"])
    if exhausted or paused:
        live = possibly_live_rules(c, ident, job)
        used = {r["node_id"] for r in live}
        payload = json.loads(job["payload"]) if job else None
        if payload:
            used.update(r["node_id"] for r in payload["new"])
        if paused:
            exhausted = used | desired_nodes
        blocked = desired_nodes & exhausted
        unsafe = used & exhausted
        if unsafe or blocked:
            state = "paused" if paused else "quota"
            if paused:
                error = paused
            else:
                names = "、".join(database.get_node(c, nid)["name"] for nid in sorted(unsafe or blocked))
                error = f"{names} 的流量额度已用完"
            old_is_safe = payload and payload["old"] and not config["deleted"] and not any(
                r["node_id"] in exhausted for r in payload["old"]
            )
            if unsafe and old_is_safe:
                if job["phase"] == "commit":
                    payload["quota_rollback"] = True
                    start_rollback(c, ident, payload, now)
                    return True
                if job["phase"] == "rollback":
                    return False  # Let progress wait for the restored ingress receipt.
                # During prepare the old ingress still serves the confirmed path.
                retire(c, ident, payload["new"][1:])
                c.execute("DELETE FROM jobs WHERE configuration_id=?", (ident,))
                c.execute("UPDATE configurations SET state=?,error=? WHERE id=?",
                          (state if blocked else "pending", error if blocked else "", ident))
            elif unsafe or paused and config["applied"]:
                withdraw(c, ident, live, state=state, error=error)
            elif job:
                return False  # A safe in-flight job must finish or cancel its superseded intent.
            elif config["state"] != state or config["error"] != error:
                # A pending choice can be over quota while the already applied
                # path stays within quota. Keep that applied path online.
                c.execute("UPDATE configurations SET state=?,error=? WHERE id=?", (state, error, ident))
            return True
    if config["state"] in GATED:
        if config["deleted"]:
            return False
        if c.execute("SELECT 1 FROM retirements WHERE configuration_id=?", (ident,)).fetchone():
            if config["state"] == "paused" and not paused and config["error"] != RESUMING:
                # The account is usable again; only the removal of the old rules is outstanding.
                c.execute("UPDATE configurations SET error=? WHERE id=?", (RESUMING, ident))
            return True
        allowed = database.allowed_nodes(c, config["account_id"])
        if allowed is None or not desired_nodes <= allowed:
            return True
        c.execute("UPDATE configurations SET state='pending',error='' WHERE id=?", (ident,))
        config.update(state="pending", error="")
    return False


def forget_node(c, nid):
    """Drop cleanup work that only a permanently lost node could confirm."""
    for row in c.execute(
        "SELECT j.configuration_id,j.payload FROM jobs j JOIN configurations g "
        "ON g.id=j.configuration_id WHERE g.deleted=1"
    ).fetchall():
        job = json.loads(row["payload"])
        if nid in job["wait"] or any(r["node_id"] == nid for r in job["new"] + job["old"]):
            retire(c, row["configuration_id"], job["new"])
            c.execute("DELETE FROM jobs WHERE configuration_id=?", (row["configuration_id"],))
    c.execute(
        "DELETE FROM rules WHERE node_id=? AND configuration_id IN "
        "(SELECT id FROM configurations WHERE deleted=1)",
        (nid,),
    )
    c.execute("DELETE FROM retirements WHERE node_id=?", (nid,))


def entry_spec(c, plan, target):
    """The outbound the entry rule should carry; "" for a kernel entry."""
    if not plan or not topology.tunnel_entry(plan):
        return ""
    try:
        return tunnels.rule_spec(c, database.get_node(c, plan["entry"]), target)
    except errors.UserError:
        return "!"  # Re-apply, so the configuration reports the problem.


def make_rules(c, config, plan, now, settled=None):
    plan = copy.deepcopy(plan)
    g, path = topology.wire_graph(plan["graph"], plan["graph_path"])
    by = {v["id"]: v for v in g["vertices"]}
    tunnel = topology.tunnel_entry(plan)
    wanted = {by[i]["node_id"] for i in path[:-1]}
    applied = json.loads(config["applied"]) if config["applied"] else None
    if applied:
        wanted.update(r["node_id"] for r in applied["rules"])
    # Jobs sharing a node sync together, except one retried alone after a merged sync failed.
    solo = bool(config.get("solo"))
    for row in c.execute("SELECT payload FROM jobs"):
        other = json.loads(row[0])
        if (solo or other.get("solo")) and wanted & {r["node_id"] for r in other["new"] + other["old"]}:
            raise errors.WaitingError("合并同步失败，等待共享节点空闲后单独重试" if solo else "共享节点正在单独重试其他配置")
    target = target_addresses.resolve(c, plan)
    shared = database.group_owner(c, target["group_id"]) is not None
    if shared and target["host"] in target_addresses.protected_hosts(c):
        raise errors.UserError("目标 IP 已用于节点或服务端，请重新保存目标", "host")
    nodes = [ready(c, by[i]["node_id"], now, shared=shared, settled=settled) for i in path[:-1]]
    if tunnel:
        tunnels.ready(c, nodes[0])
        spec = tunnels.rule_spec(c, nodes[0], target)
    for vid in path[:-1]:
        out = g["bindings"][vid + "/" + path[path.index(vid) + 1]]["from"][vid]
        if out == "@auto" or tunnel and vid == path[0]:
            continue
        n = by[vid]["node_id"]
        snapshot = node_addresses.network(c, n)
        address = g["address_book"][vid][out]
        # Resolve a selected source from the latest inventory only during execution.
        resolved = copy.deepcopy(address)
        node_addresses.resolve(resolved, snapshot["addresses"])
        reason = node_addresses.egress_problem(resolved, snapshot)
        if reason:
            error = errors.WaitingError if not snapshot["complete"] else errors.UserError
            raise error(f"{database.get_node(c,n)['name']}：{reason}")
        g["address_book"][vid][out] = resolved
    plan["graph"]["address_book"] = g["address_book"]
    plan.update(topology.compile_routing(g, path))
    applied = json.loads(config["applied"]) if config["applied"] else None
    old = applied["rules"] if applied else []
    rules = []
    for i, n in enumerate(nodes):
        if i == 0 and tunnel:
            rid = int(database.setting(c, "next_hop_id"))
            database.set_setting(c, "next_hop_id", str(rid + 1))
            rules.append(dict(id=rid, node_id=n["id"], port=0, route="", kind="tunnel", spec=spec))
            continue
        existing = (old[0] if i == 0 and old and old[0]["node_id"] == n["id"]
                    and old[0].get("kind", "kernel") == "kernel" else None)
        port = (
            (plan.get("port") or (existing["port"] if existing else None)) if i == 0 else None
        )
        used = forwarding.reserved(c, n["id"], config["id"] if i == 0 else None)
        if n["quality_port"]:
            used.add(n["quality_port"])
        if n["wake_enabled"]:
            used.add(n["wake_port"])
        ranges = validation.parse_ports(n["ports"])
        if port is None:
            port = validation.pick_port(ranges, used)
        if (
            port in used
            and c.execute(
                "SELECT 1 FROM retired_ports WHERE node_id=? AND port=?", (n["id"], port)
            ).fetchone()
        ):
            raise errors.WaitingError(f"{n['name']} 的入口端口等待旧规则或连接清理")
        if port is None or not validation.in_ports(port, ranges) or port in used:
            raise errors.UserError(
                f"{n['name']} 没有可用端口，或入口端口已占用", f"capacity:{n['id']}"
            )
        rid = int(database.setting(c, "next_hop_id"))
        database.set_setting(c, "next_hop_id", str(rid + 1))
        rules.append(dict(id=rid, node_id=n["id"], port=port, route=plan["routing"][i]))
    for i, r in enumerate(rules):
        r.update(
            host=plan["hop_addresses"][i + 1] if i + 1 < len(rules) else target["host"],
            tport=rules[i + 1]["port"] if i + 1 < len(rules) else target["port"],
        )
    plan["port"] = None if tunnel else rules[0]["port"]
    return plan, target, old, rules


def queue(c, config, now, settled=None):
    if config["deleted"]:
        old = [
            dict(r)
            for r in c.execute("SELECT * FROM rules WHERE configuration_id=?", (config["id"],))
        ]
        retire(c, config["id"], old)
        c.execute("UPDATE configurations SET state='deleting' WHERE id=?", (config["id"],))
        return
    if config.get("suspended") or not config["desired"] or config["state"] == "error":
        return
    if config["applied"] and not applied_rules_present(c, config):
        # A restored design may refer to a snapshot already removed from the ledger.
        retire(
            c,
            config["id"],
            [
                dict(r)
                for r in c.execute(
                    "SELECT * FROM rules WHERE configuration_id=?", (config["id"],)
                )
            ],
        )
        c.execute("UPDATE configurations SET applied=NULL WHERE id=?", (config["id"],))
        config = dict(config, applied=None)
    plan = json.loads(config["desired"])
    current = runtime_plan(config)
    comparison = copy.deepcopy(plan)
    if current and comparison.get("port") is None:
        comparison["port"] = current.get("port")
    target = target_addresses.resolve(c, plan)
    previous_intent = json.loads(config["applied"]).get("intent", current) if current else None
    if (
        current
        and operational(comparison) in (operational(current), operational(previous_intent))
        and (target["host"], target["port"])
        == (applied_target(c, config)["host"], applied_target(c, config)["port"])
        and entry_spec(c, plan, target)
        == json.loads(config["applied"])["rules"][0].get("spec", "")
    ):
        applied = json.loads(config["applied"])
        # Reflect presentation/vertex changes while preserving the confirmed wire settings.
        projected = copy.deepcopy(plan)
        for key in ("port", "routing", "hop_addresses", "ingress_host"):
            projected[key] = current[key]
        projected_wire, projected_path = topology.wire_graph(projected["graph"], projected["graph_path"])
        current_wire, current_path = topology.wire_graph(current["graph"], current["graph_path"])
        for index, vid in enumerate(projected_path[:-1]):
            old_vid = current_path[index]
            old_next = current_path[index + 1]
            next_vid = projected_path[index + 1]
            source = projected_wire["bindings"][vid + "/" + next_vid]["from"][vid]
            old_source = current_wire["bindings"][old_vid + "/" + old_next]["from"][old_vid]
            if source != "@auto" and old_source != "@auto":
                actual = current["graph"]["address_book"][old_vid][old_source]
                for key in ("local", "device", "gateway"):
                    projected["graph"]["address_book"][vid][source][key] = actual[key]
        applied.update(plan=projected, intent=plan)
        if config["state"] != "active" or config["error"] or dump(applied) != config["applied"]:
            c.execute(
                "UPDATE configurations SET applied=?,state='active',error='' WHERE id=?",
                (dump(applied), config["id"]),
            )
        return
    try:
        with database.atomic(c):
            actual, target, old, new = make_rules(c, config, plan, now, settled)
            quotas.register_rules(c, config.get("account_id"), new)
            for r in new[1:]:
                put_rule(c, config["id"], r, "stage")
            job = dict(
                plan=actual,
                target=target,
                old=old,
                new=new,
                desired=config["desired"],
                wait=sorted({r["node_id"] for r in new[1:]}),
            )
            if config.get("solo"):
                job["solo"] = True
            c.execute(
                "INSERT INTO jobs VALUES (?,?,?,?)", (config["id"], "prepare", dump(job), now)
            )
            c.execute(
                "UPDATE configurations SET state='preparing',error='',solo=0 WHERE id=?",
                (config["id"],),
            )
            event(c, config["id"], "准备下游规则")
    except errors.UserError as exc:
        # Availability is a resumable wait. Allocation and invalid source settings need correction.
        waiting = isinstance(exc, errors.WaitingError)
        c.execute(
            "UPDATE configurations SET state=?,error=? WHERE id=?",
            ("waiting" if waiting else "error", str(exc), config["id"]),
        )


def failed(c, nodes):
    return any(
        c.execute(
            "SELECT 1 FROM sync_ops o JOIN nodes n ON n.id=o.node_id WHERE n.id=? AND o.generation=n.desired_generation AND o.result='failed'",
            (nid,),
        ).fetchone()
        for nid in nodes
    )


def sync_timed_out(c, nodes, started, now, acked):
    """Only active, unconfirmed work expires; passive/manual waits stay explicit."""
    for nid in nodes:
        n = database.get_node(c, nid)
        if n["desired_mode"] != "active" or n["manual_required"] or nid in acked:
            continue
        if now - started >= ACTIVE_SYNC_TIMEOUT:
            return True
        if (now - started >= ACTIVE_OFFLINE_TIMEOUT
                and (n["last_seen"] is None or now - n["last_seen"] >= ACTIVE_OFFLINE_TIMEOUT)):
            return True
    return False


def start_rollback(c, ident, job, now):
    # Keep both downstream paths until the old ingress is confirmed again.
    for r in job["new"][:1]:
        remove_rule(c, r)
    for r in job["old"][:1]:
        if not c.execute("SELECT 1 FROM rules WHERE id=?", (r["id"],)).fetchone():
            put_rule(c, ident, r, "live")
    job["wait"] = sorted({r["node_id"] for r in job["new"][:1] + job["old"][:1]})
    c.execute("UPDATE jobs SET phase='rollback',payload=?,started=? WHERE configuration_id=?",
              (dump(job), now, ident))
    c.execute("UPDATE configurations SET state='waiting',error='等待入口回退确认' WHERE id=?", (ident,))


def solo_retry(c, ident):
    """After a merged sync failed, retry this configuration alone to find the one at fault."""
    c.execute("UPDATE configurations SET state='pending',error='',solo=1 WHERE id=?", (ident,))
    event(c, ident, "与其他配置合并同步失败，单独重试")


def progress(c, config, row, now, acked, failing, waiters):
    """acked, failing, waiters: the nodes confirmed and failed at the start of the tick, and
    how many jobs waited on each, so one job's change in this tick does not hold up another."""
    ident = config["id"]
    phase = row["phase"]
    job = json.loads(row["payload"])
    desired = json.loads(config["desired"]) if config["desired"] else None
    target = target_addresses.resolve(c, desired) if desired else None
    superseded = bool(
        config["deleted"]
        or operational(desired) != operational(json.loads(job["desired"]))
        or target
        and ((target["host"], target["port"]) != (job["target"]["host"], job["target"]["port"])
             or entry_spec(c, desired, target) != job["new"][0].get("spec", ""))
    )
    timed_out = sync_timed_out(c, job["wait"], row["started"], now, acked)
    broken = failing.intersection(job["wait"])
    # A failure is only worth a retry alone if other jobs went out in the same sync.
    merged = not job.get("solo") and any(waiters[nid] > 1 for nid in broken)
    if phase == "prepare" and (superseded or broken or timed_out):
        retire(c, ident, job["new"][1:])
        c.execute("DELETE FROM jobs WHERE configuration_id=?", (ident,))
        if merged and not superseded:
            solo_retry(c, ident)
            return
        c.execute(
            "UPDATE configurations SET state=?,error=? WHERE id=?",
            (
                "pending" if superseded else "error",
                "" if superseded else "下游准备超时，保留原路径" if timed_out else "下游准备失败，保留原路径",
                ident,
            ),
        )
        return
    if not all(nid in acked for nid in job["wait"]):
        if phase == "commit" and (broken or timed_out):
            if merged:
                job["solo_retry"] = True
            start_rollback(c, ident, job, now)
            return
        if now - row["started"] >= 30:
            c.execute(
                "UPDATE configurations SET state='waiting',error=? WHERE id=?",
                ("等待入口回退确认" if phase == "rollback" else "等待节点同步确认", ident),
            )
        return
    if phase == "rollback":
        retire(c, ident, job["new"])
        c.execute("DELETE FROM jobs WHERE configuration_id=?", (ident,))
        retry = superseded or job.get("quota_rollback")
        if job.get("solo_retry") and not retry:
            solo_retry(c, ident)
            return
        c.execute(
            "UPDATE configurations SET state=?,error=? WHERE id=?",
            ("pending" if retry else "error", "" if retry else
             "入口更新失败，原路径已恢复" if job["old"] else "入口更新失败，新配置已撤销", ident),
        )
        return
    if phase == "prepare":
        entry = job["new"][0]
        for old in job["old"]:
            if (old["node_id"], old["port"]) == (entry["node_id"], entry["port"]):
                remove_rule(c, old)
        put_rule(c, ident, entry, "stage")
        job["wait"] = [entry["node_id"]]
        c.execute(
            "UPDATE jobs SET phase=?,payload=?,started=? WHERE configuration_id=?",
            ("commit", dump(job), now, ident),
        )
        c.execute("UPDATE configurations SET state='switching',error='' WHERE id=?", (ident,))
        return
    new_ids = {r["id"] for r in job["new"]}
    retire(c, ident, [r for r in job["old"] if r["id"] not in new_ids])
    c.execute("UPDATE rules SET phase='live' WHERE configuration_id=?", (ident,))
    c.execute(
        "UPDATE configurations SET applied=?,state=?,error='' WHERE id=?",
        (
            dump(
                dict(
                    plan=job["plan"],
                    target=job["target"],
                    rules=job["new"],
                    intent=json.loads(job["desired"]),
                )
            ),
            "pending" if superseded else "active",
            ident,
        ),
    )
    c.execute("DELETE FROM jobs WHERE configuration_id=?", (ident,))
    event(c, ident, "路径已确认生效")


def tick(c, now=None):
    now = int(time.time()) if now is None else now
    # Nodes as they stood at the start of the tick; see ready() and progress().
    settled = {r[0] for r in c.execute("SELECT id FROM nodes WHERE applied_generation=desired_generation")}
    waiters = collections.Counter(nid for (payload,) in c.execute("SELECT payload FROM jobs")
                                  for nid in json.loads(payload)["wait"])
    acked = {nid for nid in waiters if confirmed(c, [nid])}
    failing = {nid for nid in waiters if failed(c, [nid])}
    changed = quotas.reset_cycles(c, now)
    for r in c.execute("SELECT * FROM retirements").fetchall():
        if (
            confirmed(c, [r["node_id"]])
            and not c.execute(
                "SELECT 1 FROM retired_ports WHERE node_id=? AND port=?",
                (r["node_id"], r["port"]),
            ).fetchone()
        ):
            c.execute(
                "DELETE FROM retirements WHERE configuration_id=? AND node_id=? AND port=?",
                tuple(r),
            )
    exhausted = quotas.exhausted_nodes(c)
    paused = accounts.paused(c, now)
    for config in [
        dict(r) for r in c.execute(
            "SELECT f.*,t.suspended,g.account_id FROM configurations f "
            # A configuration due to retry alone goes first, before others take its nodes again.
            "JOIN topologies t ON t.id=f.topology_id JOIN item_groups g ON g.id=t.group_id ORDER BY f.solo DESC,f.id"
        ).fetchall()
    ]:
        before = node_sync.mutation_snapshot(c)
        job = c.execute(
            "SELECT * FROM jobs WHERE configuration_id=?", (config["id"],)
        ).fetchone()
        if quota_gate(c, config, job, exhausted.get(config["account_id"], set()), now,
                      paused.get(config["account_id"], "")):
            changed = node_sync.finish_mutation(c, before) or changed
            continue
        if job:
            progress(c, config, job, now, acked, failing, waiters)
        else:
            queue(c, config, now, settled)
        changed = node_sync.finish_mutation(c, before) or changed
        if (
            config["deleted"]
            and not c.execute(
                "SELECT 1 FROM jobs WHERE configuration_id=?", (config["id"],)
            ).fetchone()
            and not c.execute(
                "SELECT 1 FROM rules WHERE configuration_id=?", (config["id"],)
            ).fetchone()
            and not c.execute(
                "SELECT 1 FROM retirements WHERE configuration_id=?", (config["id"],)
            ).fetchone()
        ):
            c.execute("DELETE FROM configurations WHERE id=?", (config["id"],))
    c.execute(
        "DELETE FROM topologies WHERE deleted=1 AND id NOT IN (SELECT topology_id FROM configurations)"
    )
    accounts.finish_deletions(c)
    return changed


def retry(c, ident):
    config = get(c, ident)
    row = c.execute("SELECT * FROM jobs WHERE configuration_id=?", (ident,)).fetchone()
    if row:
        job = json.loads(row["payload"])
        node_sync.retry_nodes(c, job["wait"])
        c.execute(
            "UPDATE jobs SET started=? WHERE configuration_id=?", (int(time.time()), ident)
        )
    else:
        plan = json.loads(config["desired"]) if config["desired"] else None
        nodes = (
            [v["node_id"] for v in plan["graph"]["vertices"] if v.get("node_id")]
            if plan
            else []
        )
        nodes.extend(
            r[0]
            for r in c.execute(
                "SELECT DISTINCT node_id FROM retirements WHERE configuration_id=?", (ident,)
            )
        )
        node_sync.retry_nodes(
            c, [nid for nid in nodes if database.get_node(c, nid)["state"] == "error"]
        )
        c.execute(
            "UPDATE configurations SET state=?,error='' WHERE id=?",
            ("deleting" if config["deleted"] else "pending", ident),
        )


class Monitor:
    def __init__(self, hub, failover_engine):
        self.failover = failover_engine
        self.hub = hub
        self.task = None
        self.event = asyncio.Event()

    async def run(self):
        while True:
            self.event.clear()
            try:
                def cycle(c):
                    self.failover.tick(c)
                    return tick(c)
                if await self.hub.database(cycle):
                    self.hub.notify()
            except asyncio.CancelledError:
                raise
            except Exception:
                logging.exception("configuration execution")
            try:
                await asyncio.wait_for(self.event.wait(), 1)
            except asyncio.TimeoutError:
                pass
