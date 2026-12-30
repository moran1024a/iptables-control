import json
import re
import time
import accounts
import agent_v3
import database
import errors
import forwarding
import lifecycle
import network_quality
import node_state
import node_addresses
import node_removal
import node_visibility
import node_tags
import node_sync
import quotas
import relays
import configurations
import external_configurations
import execution
import failover
import topology
import security
import settings
import subscriptions
import target_config
import target_addresses
import tunnels
import validation
import wake


def check_node_kind(kind):
    # nodes.kind is fixed to 'forward' by the schema.
    if kind != "forward":
        raise errors.UserError("只支持转发节点", "kind")


class Resources:
    """Resource use cases; no HTTP transport or authentication dependency."""

    def __init__(self, query=None, failover_engine=None, account_id=None):
        self.query = query or {}
        self.failover_engine = failover_engine
        self.account_id = account_id
        self.resolved_targets = None

    def shared_node(self, conn, n, now, traffic, hidden):
        private = n["id"] in hidden
        return dict(
            id=n["id"], name=n["name"], note="", weight=n["weight"], addr="" if private else n["addr"],
            addresses_hidden=private,
            addresses=[] if private else [{k: a[k] for k in ("id", "name", "host", "primary")}
                                          for a in node_addresses.listing(conn, n)],
            group_id=n["group_id"], tags=node_tags.listing(conn, n["id"]),
            status=node_state.node_status(conn, n, now), desired_mode=n["desired_mode"],
            last_seen=n["last_seen"], bar=node_state.node_bar(conn, n, now),
            traffic_quota=traffic.get(n["id"], dict(limit_gb=None, used="0", remaining=None, exhausted=False))
                          if n["desired_mode"] == "active" else None,
        )

    def api_accounts(self, conn, body):
        return accounts.listing(conn)

    def api_account_save(self, conn, body, ident=None):
        return accounts.save(conn, body, ident)

    def api_account_delete(self, conn, body, ident):
        return accounts.delete(conn, body, ident)

    def node_brief(self, conn, n, now):
        route = relays.view(conn, n)
        if "relay" in route and n["connection_state"] == "connected" and (
                "management_relay" not in (agent_v3.node_capabilities(n) or ())):
            route["relay"].update(state="error", error="请升级主动 Agent 以启用中继")
        return {
            "id": n["id"],
            "kind": n["kind"],
            "name": n["name"],
            "note": n["note"],
            "weight": n["weight"],
            "tags": node_tags.listing(conn, n["id"]),
            "addr": n["addr"],
            "addresses": node_addresses.listing(conn, n),
            "ports": n["ports"],
            "group_id": n["group_id"],
            "status": node_state.node_status(conn, n, now),
            "last_seen": n["last_seen"],
            "desired_mode": n["desired_mode"],
            "reported_mode": n["reported_mode"],
            "manual_required": bool(n["manual_required"]),
            "protocol_version": n["protocol_version"],
            "desired_generation": n["desired_generation"],
            "applied_generation": n["applied_generation"],
            "err": n["err"] or node_state.runtime_error(n, now),
            "installed_agent": n["installed_agent"],
            "backend": n["backend"],
            "connection_state": n["connection_state"],
            "quality_port": n["quality_port"],
            **route,
            "wake_enabled": bool(n["wake_enabled"]),
            "wake_port": n["wake_port"],
            "wake": wake.summary(conn, n),
        }

    def api_nodes(self, conn, body):
        now = int(time.time())
        kind = self.query.get("kind", ["forward"])[0]
        check_node_kind(kind)
        allowed = database.allowed_nodes(conn, self.account_id)
        hidden = database.hidden_nodes(conn, self.account_id)
        traffic = quotas.node_view(conn, self.account_id) if allowed is not None else {}
        nodes = []
        for n in conn.execute(database.ordered("nodes")):
            if allowed is None:
                nodes.append({**self.node_brief(conn, n, now), "bar": node_state.node_bar(conn, n, now)})
            elif n["id"] in allowed:
                nodes.append(self.shared_node(conn, n, now, traffic, hidden))
        group_ids = {n["group_id"] for n in nodes}
        return {
            "now": now,
            "kind": kind,
            "groups": [g for g in database.get_groups(conn, "nodes") if allowed is None or g["id"] in group_ids],
            "nodes": nodes,
            "tags": self.api_tags(conn, body)["tags"],
        }

    @node_sync.track_mutation
    def api_node_add(self, conn, body):
        name = validation.check_remark(body.get("name"), "name", "名称")
        note = validation.check_note(body.get("note"))
        addr = validation.check_host(body.get("addr"), "addr")
        ports = validation.format_ports(validation.parse_ports(body.get("ports", "10000-65535")))
        kind = body.get("kind", "forward")
        check_node_kind(kind)
        group_id = database.check_group(conn, "nodes", body.get("group_id"))
        node_id = int(database.setting(conn, "next_node_id"))
        database.set_setting(conn, "next_node_id", str(node_id + 1))
        cur = conn.execute(
            "INSERT INTO nodes (id, name, note, addr, key, ports, group_id, kind, sort)\n               VALUES (?, ?, ?, ?, ?, ?, ?, ?, (SELECT COALESCE(MAX(sort), 0) + 1 FROM nodes))",
            (node_id, name, note, addr, security.new_key(), ports, group_id, kind),
        )
        lifecycle.add_event(conn, cur.lastrowid, f"创建节点，入站地址 {addr}")
        mode = body.get("desired_mode", "active")
        if mode not in ("active", "passive"):
            raise errors.UserError("模式必须为主动或被动", "desired_mode")
        if mode == "passive":
            conn.execute(
                "UPDATE nodes SET desired_mode='passive',manual_required=1 WHERE id=?",
                (cur.lastrowid,),
            )
        quality_port = (
            validation.check_port(body.get("quality_port", network_quality.PORT), "quality_port")
            if body.get("quality_port", network_quality.PORT) != 0
            else 0
        )
        conn.execute("UPDATE nodes SET quality_port=? WHERE id=?", (quality_port, cur.lastrowid))
        node_addresses.save(
            conn, database.get_node(conn, cur.lastrowid), body.get("addresses", []), addr=addr
        )
        conn.execute("UPDATE nodes SET weight=? WHERE id=?", (validation.check_weight(body.get("weight", 0)), node_id))
        node_tags.assign(conn, node_id, body.get("tag_ids", []))
        self.set_wake(conn, body, database.get_node(conn, cur.lastrowid), mode)
        relays.save(conn, database.get_node(conn, node_id), body)
        return {"id": cur.lastrowid}

    def set_wake(self, conn, body, node, mode):
        enabled = body.get("wake_enabled", bool(node["wake_enabled"]))
        if type(enabled) is not bool:
            raise errors.UserError("远程唤醒开关无效", "wake_enabled")
        port = body.get("wake_port", node["wake_port"])
        port = validation.check_port(port, "wake_port") if port != 0 else 0
        if mode != "passive":
            enabled = False
        if enabled:
            if not port:
                raise errors.UserError("启用远程唤醒需要填写端口", "wake_port")
            if port in forwarding.reserved(conn, node["id"]):
                raise errors.UserError("唤醒端口已被链路占用或等待清理", "wake_port")
            if conn.execute(
                "SELECT 1 FROM rules WHERE node_id=? AND port=? UNION ALL SELECT 1 FROM retired_ports WHERE node_id=? AND port=?",
                (node["id"], port, node["id"], port),
            ).fetchone():
                raise errors.UserError("唤醒端口已被转发配置占用或正在等待释放", "wake_port")
        conn.execute(
            "UPDATE nodes SET wake_enabled=?,wake_port=? WHERE id=?",
            (int(enabled), port, node["id"]),
        )

    def api_node_get(self, conn, body, node_id):
        now = int(time.time())
        allowed = database.allowed_nodes(conn, self.account_id)
        if allowed is not None:
            if node_id not in allowed:
                raise errors.UserError("节点不存在", status=404)
            return dict(now=now, node=self.shared_node(conn, database.get_node(conn, node_id), now,
                                                      quotas.node_view(conn, self.account_id),
                                                      database.hidden_nodes(conn, self.account_id)))
        n = database.get_node(conn, node_id)
        version = settings.COMPONENTS[n["desired_mode"] + "_agent"]
        if n["installed_agent"] == "unknown":
            update = "uninstalled"
        elif n["manual_required"] or n["installed_agent"] != n["desired_mode"]:
            update = "switch"
        elif agent_v3.newer(version, n["agent"]):
            update = ("manual" if n["desired_mode"] == "passive" else
                      "pending" if n["auto_update"] else "disabled")
        else:
            update = "newer" if agent_v3.newer(n["agent"], version) else "same"
        rules = forwarding.node_rule_rows(conn, n)
        group = conn.execute(
            "SELECT name FROM item_groups WHERE id = ?", (n["group_id"],)
        ).fetchone()
        events = conn.execute(
            "SELECT ts, text FROM events WHERE node_id = ? ORDER BY ts DESC, id DESC LIMIT ?",
            (node_id, settings.EVENTS_SHOWN),
        ).fetchall()
        return {
            "now": now,
            "sync_path": database.setting(conn, "sync_path"),
            "public_url": database.setting(conn, "public_url", ""),
            "version": settings.VERSION,
            "forward_version": version,
            "installer_url": f"https://github.com/{settings.REPO}/releases/download/v{settings.VERSION}/install-agent.sh",
            "telemetry": agent_v3.telemetry(conn, node_id),
            "node": {
                **self.node_brief(conn, n, now),
                **({"relay_clients": relays.clients(conn, node_id)} if relays.listener(conn, node_id) else {}),
                "network": node_addresses.network(conn, node_id),
                "bar": node_state.node_bar(conn, n, now),
                "key": n["key"],
                "first_seen": n["first_seen"],
                "src_ip": n["src_ip"],
                "skew": n["skew"],
                "agent": n["agent"],
                "reported_v": n["reported_v"],
                "want_v": forwarding.rules_version(forwarding.node_rules(conn, n)),
                "state": n["state"],
                "err": n["err"] or node_state.runtime_error(n, now),
                "group": group["name"],
                "agent_update": update,
            },
            "rules": [{k: v for k, v in r.items() if k != "spec"} for r in rules],
            "tunnel": tunnels.view(conn, n),
            # Keep the wire rules in rule ID order, sort only the panel's references.
            "configs": [dict(r) for r in conn.execute(
                "SELECT f.id,f.name FROM configurations f JOIN topologies t ON t.id=f.topology_id "
                "JOIN item_groups g ON g.id=t.group_id "
                "WHERE f.id IN (SELECT configuration_id FROM rules WHERE node_id=?) "
                "ORDER BY g.sort,g.id,f.sort,f.id", (node_id,)
            )] if rules else [],
            "events": [dict(e) for e in events],
        }

    @node_sync.track_mutation
    def api_node_edit(self, conn, body, node_id):
        n = database.get_node(conn, node_id)
        if "weight" in body:
            conn.execute("UPDATE nodes SET weight=? WHERE id=?", (validation.check_weight(body["weight"]), node_id))
        if "tag_ids" in body:
            node_tags.assign(conn, node_id, body["tag_ids"])
        if "kind" in body and body["kind"] != n["kind"]:
            raise errors.UserError("节点类型不能修改", "kind")
        name = (
            validation.check_remark(body["name"], "name", "名称") if "name" in body else n["name"]
        )
        note = validation.check_note(body["note"]) if "note" in body else n["note"]
        addr = validation.check_host(body["addr"], "addr") if "addr" in body else n["addr"]
        if "addresses" in body:
            addr = node_addresses.save(
                conn, n, body["addresses"], addr=addr if "addr" in body else None
            )
        elif addr != n["addr"]:
            addresses = node_addresses.listing(conn, n)
            if not addresses:
                addresses = node_addresses.primary_values([], addr)
            else:
                primary = next(a for a in addresses if a.get("primary"))
                primary.update(host=addr, local="", device="", gateway="")
            addr = node_addresses.save(conn, n, addresses, addr=addr)
        ranges = (
            validation.parse_ports(body["ports"])
            if "ports" in body
            else validation.parse_ports(n["ports"])
        )
        group_id = (
            database.check_group(conn, "nodes", body["group_id"])
            if "group_id" in body
            else n["group_id"]
        )
        outside = [
            r
            for r in conn.execute(
                "SELECT c.name AS remark, r.port FROM rules r JOIN configurations c ON c.id=r.configuration_id "
                "WHERE r.node_id=? AND r.kind='kernel' ORDER BY r.port",
                (node_id,),
            )
            if not validation.in_ports(r["port"], ranges)
        ]
        for r in conn.execute(
            "SELECT '等待移除' AS remark, port FROM retired_ports WHERE node_id = ?", (node_id,)
        ):
            if not validation.in_ports(r["port"], ranges):
                outside.append(r)
        if outside:
            used = "、".join((f"「{r['remark']}」{r['port']}" for r in outside))
            raise errors.UserError(
                f"以下转发使用的端口不在新的允许范围内：{used}。请先修改这些转发。", "ports"
            )
        mode = body.get("desired_mode", n["desired_mode"])
        tunnel_port = tunnels.port(conn, node_id)
        if tunnel_port and not validation.in_ports(tunnel_port, ranges):
            raise errors.UserError(f"隧道转发端口 {tunnel_port} 不在新的允许范围内，请先修改隧道端口", "ports")
        if tunnel_port and mode != "active":
            raise errors.UserError("节点启用了隧道转发，请先停用后再切换为被动模式", "desired_mode")
        extra_ports = [
            p for p in forwarding.reserved(conn, node_id, include_relay=False) if not validation.in_ports(p, ranges)
        ]
        if extra_ports:
            raise errors.UserError(
                "链路使用或待清理的端口不在新范围内：" + ",".join(map(str, extra_ports)), "ports"
            )
        if mode not in ("active", "passive"):
            raise errors.UserError("模式必须为主动或被动", "desired_mode")
        quality_port = body.get("quality_port", n["quality_port"])
        quality_port = (
            validation.check_port(quality_port, "quality_port") if quality_port != 0 else 0
        )
        if (
            quality_port
            and quality_port != n["quality_port"]
            and (quality_port in forwarding.reserved(conn, node_id))
        ):
            raise errors.UserError("探测端口已被链路占用或等待清理", "quality_port")
        conn.execute("UPDATE nodes SET quality_port=? WHERE id=?", (quality_port, node_id))
        self.set_wake(conn, body, n, mode)
        if mode != n["desired_mode"]:
            conn.execute(
                "UPDATE nodes SET desired_mode=?,manual_required=1 WHERE id=?", (mode, node_id)
            )
            lifecycle.add_event(conn, node_id, "同步模式已修改，等待本机手动同步确认")
        conn.execute(
            "UPDATE nodes SET name = ?, note = ?, addr = ?, ports = ? WHERE id = ?",
            (name, note, addr, validation.format_ports(ranges), node_id),
        )
        relays.save(conn, database.get_node(conn, node_id), body)
        if group_id != n["group_id"]:
            database.move_group(conn, "nodes", node_id, group_id)
        if addr != n["addr"]:
            lifecycle.add_event(conn, node_id, f"主地址 {n['addr']} → {addr}")
        return {
            "upstream": node_state.upstream_nodes(conn, node_id) if addr != n["addr"] else [],
        }

    @node_sync.track_mutation
    def api_node_tunnel_save(self, conn, body, node_id):
        return tunnels.save(conn, database.get_node(conn, node_id), body)

    @node_sync.track_mutation
    def api_node_tunnel_rotate(self, conn, body, node_id):
        n = database.get_node(conn, node_id)
        result = tunnels.rotate(conn, n)
        lifecycle.add_event(conn, node_id, "重置隧道转发的连接凭据")
        return result

    @node_sync.track_mutation
    def api_node_tunnel_delete(self, conn, body, node_id):
        tunnels.disable(conn, database.get_node(conn, node_id))
        lifecycle.add_event(conn, node_id, "停用隧道转发")
        return {"enabled": False}

    @node_sync.track_mutation
    def api_node_rekey(self, conn, body, node_id):
        database.get_node(conn, node_id)
        key = security.new_key()
        conn.execute("UPDATE nodes SET key = ? WHERE id = ?", (key, node_id))
        lifecycle.add_event(conn, node_id, "重置密钥")
        return {"key": key}

    @node_sync.track_mutation
    def api_node_sync(self, conn, body, node_id):
        """Wake a passive node now to confirm the current configuration, as a change would."""
        n = database.get_node(conn, node_id)
        if n["deleting"] or n["manual_required"] or not wake.eligible(n):
            raise errors.UserError("只有已开启远程唤醒的被动节点可以立即同步")
        now = int(time.time())
        job = wake.summary(conn, n)
        if (job and job["state"] == "waiting" and job["generation"] == n["desired_generation"]
                and now < job["started"] + wake.TIMEOUT):
            return {"wake": job}
        if conn.execute("SELECT 1 FROM sync_ops WHERE node_id=? AND source='manual' AND result IS NULL AND expires>=?",
                        (node_id, now)).fetchone():
            raise errors.UserError("节点正在手动同步，请等待确认", status=409)
        lifecycle.add_event(conn, node_id, "发起立即同步")
        node_sync.retry_nodes(conn, [node_id])
        return {"wake": wake.summary(conn, database.get_node(conn, node_id))}

    def api_node_removal(self, conn, body, node_id):
        return node_removal.review(conn, node_id)[0]

    @node_sync.track_mutation
    def api_node_force_delete(self, conn, body, node_id):
        return node_removal.remove(conn, node_id, body.get("confirm"))

    @node_sync.track_mutation
    def api_node_del(self, conn, body, node_id):
        n = database.get_node(conn, node_id)
        relays.ensure_unused(conn, node_id)
        force = self.query.get("force") == ["1"]
        if force:
            # A node lost for good can never confirm its cleanup. Abandon that
            # work; links that still use the node keep blocking the delete.
            execution.forget_node(conn, node_id)
        used = topology.references(conn, node_id, live_only=force)
        # field="force" tells the panel that only pending cleanup blocks the delete.
        forceable = None if force or topology.references(conn, node_id, live_only=True) else "force"
        if used:
            raise errors.UserError("节点仍被引用：" + "、".join(used), forceable, status=409)
        if conn.execute(
            "SELECT 1 FROM rules WHERE node_id=? UNION SELECT 1 FROM retirements WHERE node_id=?",
            (node_id, node_id),
        ).fetchone():
            raise errors.UserError("节点仍有待清理的转发，请完成同步后删除", forceable, status=409)
        if force or not n["first_seen"]:
            lifecycle.delete_node(conn, node_id)
            return {"deleted": True}
        if not n["deleting"]:
            conn.execute("UPDATE nodes SET deleting = 1 WHERE id = ?", (node_id,))
            lifecycle.add_event(conn, node_id, "开始删除，等待节点清空规则")
        return {"deleted": False}

    def api_subscriptions(self, conn, body):
        return subscriptions.listing(conn, self.account_id)

    def api_subscription_save(self, conn, body, ident=None):
        return subscriptions.save(conn, body, ident, self.account_id)

    def api_subscription_delete(self, conn, body, ident):
        subscriptions.get(conn, ident, self.account_id)
        conn.execute("DELETE FROM subscriptions WHERE id=?", (ident,))
        return {"deleted": True}

    def api_order(self, conn, body, kind):
        """保存顺序：groups 为分组顺序，ids 为全部对象按显示顺序排列（只能在组内调整，不改变所属分组）。"""
        groups, ids = (body.get("groups"), body.get("ids"))
        self.check_group_kind(kind)
        existing_groups = {r["id"] for r in database.get_groups(conn, kind, self.account_id)}
        existing = {r["id"] for r in database.owned_rows(conn, kind, self.account_id)}
        if (
            not isinstance(groups, list)
            or not isinstance(ids, list)
            or any((type(x) is not int for x in groups + ids))
            or (len(groups) != len(existing_groups))
            or (set(groups) != existing_groups)
            or (len(ids) != len(existing))
            or (set(ids) != existing)
        ):
            raise errors.UserError("列表已变化或排序范围不匹配，请刷新后重试")
        for i, gid in enumerate(groups):
            conn.execute("UPDATE item_groups SET sort = ? WHERE id = ?", (i + 1, gid))
        for i, item_id in enumerate(ids):
            conn.execute(f"UPDATE {kind} SET sort = ? WHERE id = ?", (i + 1, item_id))
        return {}

    def get_group(self, conn, group_id):
        g = conn.execute("SELECT * FROM item_groups WHERE id=? AND account_id IS ?",
                         (group_id, self.account_id)).fetchone()
        if not g:
            raise errors.UserError("分组不存在", status=404)
        return g

    def check_group_kind(self, kind):
        if kind not in settings.KINDS:
            raise errors.UserError("请求格式错误")
        if kind == "nodes" and self.account_id is not None:
            raise errors.UserError("仅管理员可操作节点分组", status=403)

    def api_group_add(self, conn, body):
        kind = body.get("kind")
        self.check_group_kind(kind)
        name = validation.check_remark(body.get("name"), "name", "分组名称")
        cur = conn.execute(
            "INSERT INTO item_groups(kind,name,account_id,sort) VALUES (?,?,?,"
            "(SELECT COALESCE(MAX(sort),0)+1 FROM item_groups WHERE kind=? AND account_id IS ?))",
            (kind, name, self.account_id, kind, self.account_id),
        )
        return {"id": cur.lastrowid}

    def api_group_edit(self, conn, body, group_id):
        self.get_group(conn, group_id)
        name = validation.check_remark(body.get("name"), "name", "分组名称")
        conn.execute("UPDATE item_groups SET name = ? WHERE id = ?", (name, group_id))
        return {}

    def api_group_del(self, conn, body, group_id):
        """删除分组，组内对象按原顺序移到默认分组末尾。"""
        g = self.get_group(conn, group_id)
        if g["builtin"]:
            raise errors.UserError("默认分组不能删除")
        kind = g["kind"]
        default = database.default_group(conn, kind, self.account_id)
        if kind == "topologies":
            moved = [r[0] for r in conn.execute(
                "SELECT f.id FROM configurations f JOIN topologies t ON t.id=f.topology_id "
                "WHERE t.group_id=? AND f.deleted=0 ORDER BY f.sort,f.id", (group_id,)
            )]
            configurations.append_to_group(conn, default, moved)
        base = conn.execute(f"SELECT COALESCE(MAX(sort),0) FROM {kind} WHERE group_id=?", (default,)).fetchone()[0]
        conn.execute(
            f"UPDATE {kind} SET group_id = ?, sort = sort + ? WHERE group_id = ?",
            (default, base, group_id),
        )
        conn.execute("DELETE FROM item_groups WHERE id = ?", (group_id,))
        return {}

    def api_targets(self, conn, body):
        users = {}
        for r in conn.execute(
            "SELECT f.id,f.name,f.desired,f.applied FROM configurations f "
            "JOIN topologies t ON t.id=f.topology_id JOIN item_groups g ON g.id=t.group_id "
            "WHERE g.account_id IS ? ORDER BY g.sort,g.id,f.sort,f.id", (self.account_id,)
        ):
            docs = [json.loads(r[k]) for k in ("desired", "applied") if r[k]]
            for target_id in dict.fromkeys(d.get("plan", d).get("target") for d in docs):
                users.setdefault(target_id, []).append(dict(id=r["id"], remark=r["name"]))
        targets = []
        for t in database.owned_rows(conn, "targets", self.account_id):
            refs = users.get(t["id"], [])
            targets.append(
                {
                    **dict(t),
                    "params": json.loads(t["params"]),
                    "addresses": target_addresses.listing(t),
                    "configs": refs,
                    "uri": target_config.connection(t, t["host"], t["port"], t["name"])["uri"],
                }
            )
        return {"targets": targets, "groups": database.get_groups(conn, "targets", self.account_id)}

    def target_values(self, body, old):
        if "uri" in body:
            try:
                parsed = target_config.import_uri(body["uri"])
            except ValueError as e:
                raise errors.UserError(str(e), "uri") from None
            host = validation.check_host(parsed["host"], "uri")
            kind, port, params = (
                parsed["protocol"],
                parsed["port"],
                target_config.canonical(parsed["params"]),
            )
            fallback = old["name"] if old else parsed["name"][:64]
        elif old and old["type"] != "endpoint":
            if any((k in body for k in ("host", "port", "type", "params"))):
                raise errors.UserError("SS／VLESS 的连接参数请通过分享链接修改", "uri")
            host, port, kind, params, fallback = (
                old["host"],
                old["port"],
                old["type"],
                old["params"],
                old["name"],
            )
        else:
            if body.get("type", "endpoint") != "endpoint" or "params" in body:
                raise errors.UserError("SS／VLESS 请导入分享链接", "uri")
            host = validation.check_host(body.get("host", old["host"] if old else None), "host")
            port = validation.check_port(body.get("port", old["port"] if old else None), "port")
            kind, params, fallback = ("endpoint", "{}", old["name"] if old else host)
        return host, port, kind, params, fallback

    def target_lookup(self, conn, body, target_id, account_id):
        if target_id is not None:
            database.require_owner(conn, "targets", target_id, account_id)
        old = database.get_target(conn, target_id) if target_id is not None else None
        host = self.target_values(body, old)[0]
        addresses = body.get("addresses", json.loads(old["addresses"]) if old else [])
        if not isinstance(addresses, list) or len(addresses) > 32 or any(not isinstance(a, dict) for a in addresses):
            raise errors.UserError("目标地址格式无效", "addresses")
        hosts = {host, *(validation.check_host(a.get("host"), "addresses") for a in addresses)}
        hosts.update(target_addresses.protected_hosts(conn))
        return hosts

    @node_sync.track_mutation
    def api_target_save(self, conn, body, target_id=None):
        if target_id is not None:
            database.require_owner(conn, "targets", target_id, self.account_id)
        old = database.get_target(conn, target_id) if target_id is not None else None
        host, port, kind, params, fallback = self.target_values(body, old)
        name = validation.check_remark(body.get("name") or fallback, "name", "名称")
        group_id = database.check_group(
            conn, "targets", body.get("group_id", old["group_id"] if old else None), self.account_id,
        )
        if old:
            conn.execute(
                "UPDATE targets SET name=?,host=?,port=?,type=?,params=? WHERE id=?",
                (name, host, port, kind, params, target_id),
            )
            if group_id != old["group_id"]:
                database.move_group(conn, "targets", target_id, group_id)
        else:
            target_id = conn.execute(
                "INSERT INTO targets(name,host,port,type,params,group_id,sort)\n                VALUES (?,?,?,?,?,?,(SELECT COALESCE(MAX(sort),0)+1 FROM targets))",
                (name, host, port, kind, params, group_id),
            ).lastrowid
        target = database.get_target(conn, target_id)
        resolved = self.resolved_targets
        if self.account_id is not None and resolved is None:
            raise errors.UserError("目标地址未经校验，请刷新后重试", "host")
        target_addresses.save(conn, target, body.get("addresses", json.loads(target["addresses"])), resolved)
        if old:
            target_addresses.refresh(conn, old, database.get_target(conn, target_id))
        return {"id": target_id}

    def api_tags(self, conn, body):
        allowed = database.allowed_nodes(conn, self.account_id)
        if allowed is None:
            return {"tags": node_tags.catalog(conn)}
        used = {tag["id"] for nid in allowed for tag in node_tags.listing(conn, nid)}
        return {"tags": [tag for tag in node_tags.catalog(conn) if tag["id"] in used]}

    def api_tag_save(self, conn, body, ident=None):
        return node_tags.save(conn, body, ident)

    def api_tag_order(self, conn, body):
        node_tags.order(conn, body.get("ids"))
        return {}

    def api_tag_delete(self, conn, body, ident):
        conn.execute("DELETE FROM tags WHERE id=?", (ident,))
        return {"deleted": True}

    @node_sync.track_mutation
    def api_target_del(self, conn, body, target_id):
        database.require_owner(conn, "targets", target_id, self.account_id)
        for name, doc in topology.documents(conn):
            if doc.get("target") == target_id or any(
                v.get("target_id") == target_id for v in doc.get("graph", {}).get("vertices", [])
            ):
                raise errors.UserError(f"目标仍被链路「{name}」引用，请先解除引用")
        conn.execute("DELETE FROM targets WHERE id=?", (target_id,))
        return {"deleted": True}

    def api_settings(self, conn, body):
        return {
            "failover_offline_seconds": failover.offline_timeout(conn),
            "public_url": database.setting(conn, "public_url", ""),
            "sync_path": database.setting(conn, "sync_path"),
            "panel_path": database.setting(conn, "panel_path"),
            "username": database.setting(conn, "admin_user"),
            "version": settings.VERSION,
            "components": settings.COMPONENTS,
        }

    def api_settings_save(self, conn, body):
        timeout = body.get("failover_offline_seconds", failover.offline_timeout(conn))
        if type(timeout) is not int or not 30 <= timeout <= 3600:
            raise errors.UserError("失联等待时间应为 30～3600 秒的整数", "failover_offline_seconds")
        url = (
            str(body.get("public_url", database.setting(conn, "public_url", "")))
            .strip()
            .rstrip("/")
        )
        if url and (
            not re.fullmatch("https?://(?:[A-Za-z0-9.-]+|\\[[0-9a-fA-F:]+\\])(?::[0-9]{1,5})?", url)
        ):
            raise errors.UserError("格式应为 http(s)://域名或IP[:端口]，不带路径", "public_url")
        database.set_setting(conn, "public_url", url)
        database.set_setting(conn, "failover_offline_seconds", str(timeout))
        return {"public_url": url, "failover_offline_seconds": timeout}

    def api_failover_preview(self, conn, body, ident):
        database.require_owner(conn, "topologies", ident, self.account_id)
        vertices, revisions = self.query.get("vertex", []), self.query.get("revision", [])
        if (len(vertices) != 1 or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", vertices[0])
                or len(revisions) != 1 or not re.fullmatch(r"[0-9]{1,15}", revisions[0])):
            raise errors.UserError("灾备预览参数无效")
        if self.failover_engine is None:
            raise errors.UserError("灾备监测尚未就绪", status=503)
        if not conn.in_transaction:
            conn.execute("BEGIN")
        result = self.failover_engine.preview(conn, ident, vertices[0], int(revisions[0]))
        visible = database.visible_address_nodes(conn, self.account_id)
        result["graph"] = node_visibility.graph(result["graph"], visible)
        if visible is not None:
            for path in result["paths"]:
                if path["state"] == "unavailable":
                    path["message"] = "无可用备用路径"
        return result

    def api_topologies(self, conn, body):
        return configurations.listing(conn, self.account_id)

    def api_topology_get(self, conn, body, ident):
        return dict(configurations.resources(conn, self.account_id), link=configurations.detail(conn, ident, self.account_id))

    def api_topology_save(self, conn, body, ident=None):
        return configurations.save_topology(conn, body, ident, account_id=self.account_id)

    def api_topology_preview(self, conn, body):
        return configurations.preview(conn, body, self.account_id)

    def api_topology_delete(self, conn, body, ident):
        return configurations.delete(conn, ident, self.account_id)

    def api_topology_action(self, conn, body, ident):
        return configurations.action(conn, body, ident, self.account_id)

    def api_config_order(self, conn, body):
        configurations.save_order(conn, body.get("groups"), self.account_id)
        return {}

    def api_configs(self, conn, body):
        return configurations.configs(conn, self.account_id)

    def api_external_preview(self, conn, body):
        return external_configurations.preview(body)

    def api_external_save(self, conn, body, ident=None):
        return external_configurations.save(conn, body, ident, self.account_id)

    def api_external_delete(self, conn, body, ident):
        return external_configurations.delete(conn, ident, self.account_id)

    def api_config_rename(self, conn, body, ident):
        config = execution.get(conn, ident)
        database.require_owner(conn, "topologies", config["topology_id"], self.account_id)
        if config["deleted"]:
            raise errors.UserError("配置正在删除", status=409)
        name = validation.check_remark(body.get("name"), "name", "配置名称")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
            raise errors.UserError("配置名称不能包含控制字符", "name")
        if body.get("previous_name") != config["name"]:
            raise errors.UserError("配置名称已变化，请重新打开", status=409)
        conn.execute("UPDATE configurations SET name=? WHERE id=?", (name, ident))
        return dict(id=ident, name=name)
