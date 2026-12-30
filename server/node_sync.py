import re
import time
import database
import errors
import forwarding
import lifecycle
import node_state
import settings
import relays
import wake

OP_TTL = 600


def mutation_snapshot(conn):
    """Each node's identity row, owned rule keys, retired ports and tunnel, in four queries.

    The execution loop compares two snapshots per tick, regardless of configuration count."""
    import tunnels

    rules, retired = {}, {}
    for r in conn.execute("SELECT node_id,id,port,host,tport,route,kind,spec FROM rules ORDER BY id"):
        rules.setdefault(r[0], []).append(tuple(r)[1:])
    for nid, port in conn.execute("SELECT node_id,port FROM retired_ports"):
        retired.setdefault(nid, set()).add(port)
    specs = tunnels.specs(conn)
    return {
        n["id"]: (dict(n), [] if n["deleting"] else rules.get(n["id"], []) + ([specs[n["id"]]] if n["id"] in specs else []),
                  retired.get(n["id"], set()))
        for n in conn.execute("SELECT * FROM nodes")
    }


def track_mutation(method):
    """Keep generation changes and all affected configuration waits in the same transaction."""

    def wrapped(self, conn, *args, **kwargs):
        with database.atomic(conn):
            before = mutation_snapshot(conn)
            result = method(self, conn, *args, **kwargs)
            finish_mutation(conn, before)
            return result

    return wrapped


def finish_mutation(conn, before):
    notified = False
    for nid, (n, rows, retired) in mutation_snapshot(conn).items():
        old, old_rows, old_retired = before.get(nid, ({}, [], set()))
        changed = (
            rows != old_rows
            or retired != old_retired
            or any((n[k] != old.get(k, n[k]) for k in ("key", "desired_mode", "deleting")))
        )
        if changed:
            conn.execute(
                "UPDATE nodes SET desired_generation=desired_generation+1 WHERE id=?", (nid,)
            )
            notified = True
        if changed or any((n[k] != old.get(k, n[k]) for k in ("wake_enabled", "wake_port"))):
            wake.queue(conn, database.get_node(conn, nid))
    return notified


def clear_pending(conn, node):
    conn.execute("DELETE FROM retired_ports WHERE node_id=?", (node["id"],))
    conn.execute("DELETE FROM migration_nodes WHERE node_id=?", (node["id"],))


def retry_nodes(conn, node_ids):
    """Request fresh receipts without changing forwarding rules or selected paths."""
    for nid in sorted(set(node_ids)):
        conn.execute("UPDATE nodes SET desired_generation=desired_generation+1 WHERE id=?", (nid,))
        wake.queue(conn, database.get_node(conn, nid))


def sync_report(conn, node, fields, source_ip, now=None, *, observe=True, observe_only=False):
    """The passive v2 plaintext reply. Network IO is handled outside the DB transaction."""
    return render(sync(conn, node, fields, source_ip, now, observe=observe, observe_only=observe_only))


def render(reply):
    """`key=value` lines; an apply reply carries its rule lines after them."""
    text = "".join(f"{k}={v}\n" for k, v in reply.items() if k != "rules")
    return text if "rules" not in reply else text + "\n".join(reply["rules"]) + "\n"


def sync(conn, node, fields, source_ip, now=None, *, observe=True, observe_only=False):
    """One sync step of a node: a passive request, or an active agent's state (agent_v3).

    Returns the reply as a dict of string values in wire order."""
    now = int(time.time()) if now is None else now
    state = fields.get("state")
    if state not in ("init", "ok", "error") or not re.fullmatch("[0-9]{1,12}", fields.get("t", "")):
        raise errors.UserError("无效上报")
    skew = int(fields["t"]) - now
    err, agent = (fields.get("err", "")[:500], fields.get("agent", "")[:32])
    health = "skew" if abs(skew) > settings.MAX_SKEW else "error" if state == "error" else "ok"
    if health == "skew":
        conn.execute("UPDATE nodes SET skew=?,health=? WHERE id=?", (skew, health, node["id"]))
        return {"time": str(now)}
    proto = fields.get("proto") == "2"
    source, phase = (fields.get("source"), fields.get("phase"))
    if fields.get("agent_kind") == "passive" and node["desired_mode"] == "active":
        return {"proto": "2", "action": "switch", "mode": "active"}
    if proto and phase in ("poll", "begin") and node["state"] == "error" and node_state.port_error(node["err"]):
        health, err = ("error", node["err"])
    if proto and (source not in ("manual", "auto", "wake") or phase not in ("begin", "poll", "ack", "asset")):
        raise errors.UserError("无效同步阶段")
    if source == "wake" and phase != "ack" and not wake.authorized(conn, node, fields, now):
        return {"proto": "2", "action": "pause", "mode": "passive"}
    if phase == "begin" and fields.get("relay_v") == "1" and node["desired_mode"] == "passive":
        link = relays.binding(conn, node["id"])
        if link and link["relay_id"] != link["applied_id"]:
            return {"proto": "2", "action": "relay"}
    if observe:
        observe_report(conn, node, fields, source_ip, now, health, err, skew, agent, proto)
    if observe_only:
        return {"proto": "2"}
    lines = forwarding.node_rules(conn, node)
    want = forwarding.rules_version(lines)
    if not proto:
        raise errors.UserError("请安装当前主动或被动 Agent")
    if source == "auto" and (node["desired_mode"] == "passive" or node["manual_required"]):
        return {"proto": "2", "action": "pause", "mode": "passive"}
    opid = fields.get("op", "")
    if not re.fullmatch("[a-f0-9]{32}", opid):
        raise errors.UserError("无效操作编号")
    op = conn.execute("SELECT * FROM sync_ops WHERE node_id=?", (node["id"],)).fetchone()
    if phase == "ack":
        return receipt(conn, node, fields, op, want, now)
    return offer(conn, node, fields, op, lines, want, now)


def observe_report(conn, node, fields, source_ip, now, health, err, skew, agent, proto):
    import node_addresses

    node_addresses.receive_network(conn, node["id"], fields)
    node_state.record_report(conn, node, now, health, err, skew)
    conn.execute(
        "UPDATE nodes SET first_seen=COALESCE(first_seen,?),last_seen=?,src_ip=COALESCE(NULLIF(?,''),src_ip),"
        "agent=?,skew=?,health=?,auto_update=?,protocol_version=MAX(protocol_version,?) WHERE id=?",
        (now, now, source_ip, agent, skew, health, {"0": 0, "1": 1}.get(fields.get("au")), 2 if proto else 1,
         node["id"]),
    )
    if proto and fields.get("mode") in ("active", "passive"):
        conn.execute("UPDATE nodes SET reported_mode=? WHERE id=?", (fields["mode"], node["id"]))


def count_manual_window(conn, node_id, now):
    conn.execute(
        "INSERT INTO windows(node_id,win,level,manual_count,last_activity) VALUES (?,?,2,1,?) "
        "ON CONFLICT(node_id,win) DO UPDATE SET manual_count=manual_count+1,last_activity=excluded.last_activity",
        (node_id, now // settings.WINDOW, now),
    )


def receipt(conn, node, fields, op, want, now):
    """phase=ack: the node reports how applying an offered snapshot went."""
    source, opid, state, err = fields["source"], fields["op"], fields["state"], fields.get("err", "")[:500]
    if (
        not op
        or op["op"] != opid
        or op["source"] != source
        or op["expires"] < now
        or fields.get("generation") != str(op["generation"])
        or fields.get("mode") != op["mode"]
        or fields.get("v") != op["hash"]
    ):
        return {"proto": "2", "result": "expired"}
    if op["result"]:
        return {"proto": "2", "result": op["result"]}
    current = op["generation"] == node["desired_generation"] and op["mode"] == node["desired_mode"] and op["hash"] == want
    result = "failed" if state != "ok" else "confirmed" if current else "changed"
    conn.execute("UPDATE sync_ops SET result=? WHERE node_id=?", (result, node["id"]))
    if result != "changed" or not node_state.port_error(node["err"]):
        conn.execute("UPDATE nodes SET state=?,err=? WHERE id=?", (state, err, node["id"]))
    if state == "ok":
        conn.execute(
            "UPDATE nodes SET reported_v=?,reported_mode=?,applied_generation=?,last_success=?,"
            "runtime_state='unknown',runtime_error='',runtime_at=0 WHERE id=?",
            (op["hash"], op["mode"], op["generation"], now, node["id"]),
        )
    timing = ""
    if source == "wake":
        # Where a slow wake-up spends its time: reaching the node, or applying the rules.
        # A newer change re-arms the wake-up and loses when this one was sent.
        begun = op["expires"] - OP_TTL
        job = conn.execute("SELECT started,generation FROM wake_jobs WHERE node_id=?", (node["id"],)).fetchone()
        start = (f"唤醒后 {max(0, begun - job['started'])} 秒开始，"
                 if job and job["generation"] == op["generation"] else "")
        timing = f"（{start}应用 {max(0, now - begun)} 秒）"
    lifecycle.add_event(
        conn,
        node["id"],
        {"manual": "手动", "auto": "自动", "wake": "远程唤醒"}[source] + "同步："
        + {"confirmed": "确认成功", "changed": "已应用旧快照，仍有新变更", "failed": "失败：" + err}[result] + timing,
        now,
    )
    wake.receipt(conn, node, op["generation"], result, err)
    if source == "wake" and result == "confirmed":
        count_manual_window(conn, node["id"], now)
    if result == "confirmed":
        if source == "manual":
            conn.execute("UPDATE nodes SET manual_required=0 WHERE id=?", (node["id"],))
        clear_pending(conn, node)
        if node["deleting"]:
            conn.execute(
                "INSERT OR REPLACE INTO deleted_receipts VALUES (?,?,?,?,?,?)",
                (node["key"], opid, op["generation"], op["mode"], op["hash"], now + 600),
            )
            lifecycle.delete_node(conn, node["id"])
            return {"proto": "2", "result": "deleted"}
    return {"proto": "2", "result": result}


def offer(conn, node, fields, op, lines, want, now):
    """phase=begin/poll: hand out the node's current snapshot under an operation id."""
    source, phase, opid, state = fields["source"], fields["phase"], fields["op"], fields["state"]
    if (
        phase not in ("begin", "poll")
        or (source in ("manual", "wake") and phase != "begin")
        or (source == "auto" and phase != "poll")
    ):
        raise errors.UserError("无效同步阶段")
    if source in ("auto", "wake") and op and op["source"] == "manual" and not op["result"] and op["expires"] >= now:
        return {"proto": "2", "action": "busy"}
    if (
        source == "auto"
        and op
        and op["result"] == "failed"
        and node_state.port_error(node["err"])
        and op["generation"] == node["desired_generation"]
        and op["mode"] == node["desired_mode"]
        and op["hash"] == want
    ):
        return {"proto": "2", "action": "blocked", "generation": str(op["generation"]), "err": node["err"]}
    if op and op["op"] == opid:
        if op["expires"] < now or op["source"] != source:
            return {"proto": "2", "result": "expired"}
    else:
        if source == "auto" and (
            node["applied_generation"] == node["desired_generation"]
            and fields.get("generation") == str(node["desired_generation"])
            and fields.get("v") == want
            and state == "ok"
            and not node_state.port_error(node["err"])
        ):
            conn.execute("UPDATE nodes SET state='ok',err='' WHERE id=?", (node["id"],))
            return {"proto": "2", "action": "same"}
        op = {
            "op": opid,
            "source": source,
            "generation": node["desired_generation"],
            "mode": node["desired_mode"],
            "hash": want,
            "rules": "\n".join(lines),
            "expires": now + OP_TTL,
        }
        conn.execute(
            "INSERT OR REPLACE INTO sync_ops(node_id,op,source,generation,mode,hash,rules,expires) VALUES (?,?,?,?,?,?,?,?)",
            (node["id"], opid, source, op["generation"], op["mode"], want, op["rules"], op["expires"]),
        )
        if source == "manual":
            count_manual_window(conn, node["id"], now)
            conn.execute(
                "UPDATE nodes SET last_manual=?,state=CASE WHEN state='error' THEN state ELSE 'init' END WHERE id=?",
                (now, node["id"]),
            )
            lifecycle.add_event(conn, node["id"], "手动同步开始", now)
    reply = {"proto": "2", "action": "apply", "op": opid, "generation": str(op["generation"]), "mode": op["mode"]}
    if source == "wake":
        job = conn.execute("SELECT started FROM wake_jobs WHERE node_id=?", (node["id"],)).fetchone()
        reply["apply_budget"] = str(max(0, job["started"] + wake.TIMEOUT - now))
    reply["v"] = op["hash"]
    reply["rules"] = op["rules"].split("\n") if op["rules"] else []
    return reply
