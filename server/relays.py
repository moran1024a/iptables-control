"""Management relays for passive nodes. Forwarding and UDP wake destinations are independent."""
import hashlib
import hmac
import ipaddress
import json
import time

import errors
import forwarding
import node_addresses
import validation
import wake


def listener(c, nid):
    return c.execute("SELECT * FROM node_relays WHERE node_id=?", (nid,)).fetchone()


def binding(c, nid):
    return c.execute("SELECT * FROM relay_clients WHERE node_id=?", (nid,)).fetchone()


def members(c, nid):
    return c.execute(
        "SELECT n.id,n.name,n.addr,n.key,n.last_seen,r.relay_id,r.applied_id FROM nodes n JOIN relay_clients r ON r.node_id=n.id "
        "WHERE r.relay_id=? OR r.applied_id=? ORDER BY n.id", (nid, nid)
    )


def ensure_unused(c, nid):
    if next(members(c, nid), None):
        raise errors.UserError("中继仍有绑定或等待迁移的被动节点，请先切换并完成同步", "relay", status=409)


def route(c, link):
    if not link or not link["relay_id"]:
        return "direct"
    r = listener(c, link["relay_id"])
    return f"{link['node_id']}:{r['node_id']}@{r['host']}:{r['port']}"


def pending(link):
    return bool(link and (link["detached"] or link["relay_id"] != link["applied_id"]))


def clients(c, nid):
    return [dict(id=m["id"], name=m["name"], last_seen=m["last_seen"],
                 applied=m["applied_id"] == nid, selected=m["relay_id"] == nid) for m in members(c, nid)]


def detach(c, rid):
    # A missing applied hop cannot receive a route change. Keep that distinction
    # until a fresh installation or a manual sync confirms the replacement.
    c.execute("UPDATE relay_clients SET applied_id=NULL,detached=1 WHERE applied_id=?", (rid,))
    c.execute("UPDATE relay_clients SET relay_id=applied_id WHERE relay_id=?", (rid,))
    c.execute("DELETE FROM relay_clients WHERE relay_id IS NULL AND applied_id IS NULL AND detached=0")


def view(c, node):
    """Only used in administrator responses. Never expose a member's credential."""
    nid = node["id"]
    r = listener(c, nid)
    if r:
        info = {k: r[k] for k in ("ingress", "egress", "host", "port", "listen", "bound_ip", "state", "error")}
        info["members"] = [m["id"] for m in members(c, nid)]
        if node["connection_state"] != "connected":
            info.update(state="offline", error="")
        if info["state"] != "ready":
            info["bound_ip"] = ""
        if info["state"] != "error":
            info["error"] = ""
        return {"relay": info}
    link = binding(c, nid)
    if link:
        names = dict(c.execute("SELECT id,name FROM nodes WHERE id IN (?,?)", (link["relay_id"], link["applied_id"])))
        return dict(relay_id=link["relay_id"], relay_route=route(c, link), relay_name=names.get(link["relay_id"], ""),
                    relay_applied_id=link["applied_id"], relay_applied_name=names.get(link["applied_id"], ""),
                    relay_detached=bool(link["detached"]), relay_pending=pending(link))
    return {}


def ipv4(value, field):
    try:
        ip = ipaddress.IPv4Address(value)
        if not ip.is_unspecified and not ip.is_loopback and not ip.is_multicast:
            return str(ip)
    except (ValueError, TypeError):
        pass
    raise errors.UserError("中继需要可用的 IPv4 地址", field)


def save(c, node, body):
    nid = node["id"]
    old = listener(c, nid)
    link = binding(c, nid)
    if node["desired_mode"] == "active":
        if link:
            raise errors.UserError("请先将管理中继改为直连，并在被动节点同步确认", "desired_mode")
        if body.get("relay_id") is not None:
            raise errors.UserError("只有被动节点可以选择中继", "relay_id")
        value = body.get("relay", dict(old) if old else None)
        if value is None:
            if old:
                ensure_unused(c, nid)
                c.execute("DELETE FROM node_relays WHERE node_id=?", (nid,))
            return
        if not isinstance(value, dict) or node["deleting"]:
            raise errors.UserError("无法启用中继，请检查节点状态和配置", "relay")
        addresses = node_addresses.listing(c, node)
        by_id = {a["id"]: a for a in addresses}
        ingress = value.get("ingress") or next((a["id"] for a in addresses if a["primary"]), "")
        egress = value.get("egress", node_addresses.AUTO)
        if not isinstance(ingress, str) or ingress not in by_id or not isinstance(egress, str):
            raise errors.UserError("请选择中继入口 IP", "relay")
        a = by_id[ingress]
        host = ipv4(a["host"], "relay")
        listen = value.get("listen", old["listen"] if old and ingress == old["ingress"] else "")
        if listen != "":
            if not isinstance(listen, str):
                raise errors.UserError("请选择本机监听 IP", "relay")
            listen = ipv4(listen, "relay")
        source = ""
        if egress != node_addresses.AUTO:
            if egress not in by_id:
                raise errors.UserError("请选择中继出口 IP", "relay")
            a = by_id[egress]
            source = ipv4(a["local"] or a["host"], "relay")
        ranges = validation.parse_ports(node["ports"])
        used = forwarding.reserved(c, nid, include_relay=False)
        used.add(node["quality_port"])
        port = value.get("port")
        if port in (None, ""):
            port = old["port"] if old else validation.pick_port(ranges, used)
        if port is None:
            raise errors.UserError("中继没有可用端口", "relay")
        port = validation.check_port(port, "relay")
        if not validation.in_ports(port, ranges) or port in used:
            raise errors.UserError("中继端口超出允许范围或已被其他功能占用", "relay")
        values = dict(ingress=ingress, host=host, listen=listen, port=port, egress=egress, source=source)
        if old:
            if all(old[k] == v for k, v in values.items()):
                return
            if any(old[k] != values[k] for k in ("ingress", "host", "port")):
                ensure_unused(c, nid)
        c.execute("""INSERT INTO node_relays(node_id,ingress,host,listen,port,egress,source)
                     VALUES(:nid,:ingress,:host,:listen,:port,:egress,:source)
                     ON CONFLICT(node_id) DO UPDATE SET ingress=:ingress,host=:host,listen=:listen,
                     port=:port,egress=:egress,source=:source,state='pending',bound_ip=''""", dict(nid=nid, **values))
        return

    if old or body.get("relay") is not None:
        raise errors.UserError("请先关闭主动节点的中继功能", "desired_mode")
    desired = body.get("relay_id", link["relay_id"] if link else None)
    if desired is not None:
        if type(desired) is not int or not 0 < desired < 2**63 or desired == nid or not c.execute(
            "SELECT 1 FROM node_relays r JOIN nodes n ON n.id=r.node_id "
            "WHERE n.id=? AND n.desired_mode='active' AND n.deleting=0", (desired,)
        ).fetchone():
            raise errors.UserError("请选择已开启中继的主动节点", "relay_id")
    applied = link["applied_id"] if link else None
    if desired or applied:
        ipv4(node["addr"], "relay_id")
    if desired == (link["relay_id"] if link else None):
        return
    if node["deleting"]:
        raise errors.UserError("删除中的节点不能更换中继", "relay_id")
    if not desired and not applied and not (link and link["detached"]):
        c.execute("DELETE FROM relay_clients WHERE node_id=?", (nid,))
    else:
        c.execute("""INSERT INTO relay_clients(node_id,relay_id) VALUES(?,?)
                     ON CONFLICT(node_id) DO UPDATE SET relay_id=excluded.relay_id""", (nid, desired))
    wake.queue(c, node)


def setup(c, node):
    """The listener receives a separate credential, never a passive node key."""
    rid = node["id"]
    r = listener(c, rid)
    if not r or node["deleting"]:
        return None
    clients = []
    for m in members(c, rid):
        label = f"ictl-relay-v1:{m['id']}:{rid}".encode()
        secret = hmac.digest(bytes.fromhex(m["key"]), label, "sha256").hex()
        clients.append(dict(id=m["id"], ip=m["addr"], secret=secret))
    mapped = next((a["local"] for a in node_addresses.listing(c, node) if a["id"] == r["ingress"]), "")
    listen = r["listen"] or mapped or r["host"]
    payload = dict(id=rid, listen=listen, auto_listen=not r["listen"] and listen == r["host"],
                   source=r["source"], port=r["port"], clients=clients)
    payload["revision"] = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    return payload


def record_result(c, plan, data):
    rid = plan["id"]
    previous = listener(c, rid)
    error = str(data.get("error", ""))[:200]
    bound = ""
    if not error:
        try:
            # rc.2 only supported binding exactly the address in the plan.
            bound = ipv4(data.get("bound_ip", plan["listen"]), "relay")
            if not plan["auto_listen"] and bound != plan["listen"]:
                error = "实际监听 IP 与指定地址不符"
        except errors.UserError:
            error = "Agent 返回的中继监听 IP 无效"
    c.execute("UPDATE node_relays SET state=?,error=?,bound_ip=? WHERE node_id=?",
              ("error" if error else "ready", error, "" if error else bound, rid))
    if previous["error"] and not error:
        # Re-arm expired migrations once on recovery, never on ordinary reconnects.
        now = int(time.time())
        clients = c.execute(
            "SELECT n.* FROM relay_clients r JOIN nodes n ON n.id=r.node_id JOIN wake_jobs w ON w.node_id=n.id "
            "WHERE r.relay_id=? AND r.applied_id IS NOT r.relay_id AND r.detached=0 "
            "AND n.deleting=0 AND w.generation=n.desired_generation "
            "AND (w.state='timeout' OR (w.state='waiting' AND w.started<=?))", (rid, now - wake.TIMEOUT)
        ).fetchall()
        for node in clients:
            if wake.eligible(node):
                wake.queue(c, node, now)
    return error


def origin(c, node, headers):
    """Authorize the fixed HTTPS hop against both identities, including during migration."""
    header = headers.get("X-Ictl-Relay")
    if header is None:
        return None, None
    fields = header.split(",")
    if len(fields) != 3 or fields[1] != str(node["id"]):
        raise ValueError()
    link = binding(c, node["id"])
    rid = int(fields[0])
    if not link or rid not in (link["relay_id"], link["applied_id"]) or fields[2] != node["addr"]:
        raise ValueError()
    active = c.execute("SELECT key FROM nodes WHERE id=? AND desired_mode='active' AND deleting=0", (rid,)).fetchone()
    if not active or not hmac.compare_digest(headers.get("Authorization", "").encode(), ("Bearer " + active["key"]).encode()):
        raise ValueError()
    return rid, fields[2]


def confirm(c, node, fields, via):
    """Probe before replacing the local route. Release the previous binding only after saving it."""
    link = binding(c, node["id"])
    if (node["desired_mode"] != "passive" or via != (link["relay_id"] if link else None)
            or fields.get("route") != route(c, link)):
        raise errors.UserError("中继路径已变化")
    if fields["manage"] == "relay-confirm":
        record_route(c, node["id"], via)
    return "proto=2\nresult=ok\n"


def record_route(c, nid, via):
    # A concurrent administrator edit cannot be confirmed by a stale receipt.
    if via is None:
        c.execute("DELETE FROM relay_clients WHERE node_id=? AND relay_id IS NULL", (nid,))
    else:
        c.execute("UPDATE relay_clients SET applied_id=relay_id,detached=0 WHERE node_id=? AND relay_id=?", (nid, via))
