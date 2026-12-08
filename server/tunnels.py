"""Xray tunnel entries on active nodes, for CDN origin pull. Administrators only.

A node has at most one tunnel: one inbound (VMess, VLESS or Trojan over WS, HTTPUpgrade or
gRPC) that a CDN pulls from. A configuration whose entry uses the tunnel is one Xray user,
whose outbound speaks the target's protocol to the next hop. Its rule holds no port.
"""

import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import ssl
import tempfile
import time
import uuid
from urllib.parse import quote, urlencode
import base64
import database
import errors
import forwarding
import node_addresses
import proxy_formats
import settings
import validation

PROTOCOLS = ("vmess", "vless", "trojan")
TRANSPORTS = ("ws", "httpupgrade", "grpc")
CAPABILITY = "xray_tunnel"
FIELDS = ("protocol", "transport", "listen", "port", "path", "origin", "cert", "cert_pem", "key_pem",
          "egress", "domain", "client_port", "client_tls", "sni", "host")
MAX_PEM = 16384
# Xray's Shadowsocks ciphers: no aes-192-gcm.
SS_METHODS = {"aes-128-gcm", "aes-256-gcm", "chacha20-ietf-poly1305", "xchacha20-ietf-poly1305",
              "2022-blake3-aes-128-gcm", "2022-blake3-aes-256-gcm", "2022-blake3-chacha20-poly1305"}


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def row(c, nid):
    r = c.execute("SELECT * FROM node_tunnels WHERE node_id=?", (nid,)).fetchone()
    return dict(r, settings=json.loads(r["settings"]), status=json.loads(r["status"])) if r else None


def port(c, nid):
    r = c.execute("SELECT settings FROM node_tunnels WHERE node_id=?", (nid,)).fetchone()
    return json.loads(r[0])["port"] if r else None


def supported(node):
    import agent_v3

    return CAPABILITY in (agent_v3.node_capabilities(node) or ())


def pem(value, kind, field):
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_PEM or not value.isascii():
        raise errors.UserError(f"请粘贴 PEM 格式的{'证书' if kind == 'cert' else '私钥'}内容", field)
    value = value.strip().replace("\r\n", "\n") + "\n"
    if kind == "cert":
        ok = re.fullmatch(r"(-----BEGIN CERTIFICATE-----\n[A-Za-z0-9+/=\n]+-----END CERTIFICATE-----\n\s*)+", value)
    else:
        ok = re.fullmatch(r"-----BEGIN ((?:RSA |EC )?PRIVATE KEY)-----\n[A-Za-z0-9+/=\n]+-----END \1-----\n", value)
    if not ok:
        raise errors.UserError(f"{'证书' if kind == 'cert' else '私钥'}不是有效的 PEM 内容", field)
    return value


def key_pair(cert_pem, key_pem):
    """The pasted certificate must load with its key, as Xray will load them."""
    with tempfile.TemporaryDirectory() as tmp:
        files = [os.path.join(tmp, name) for name in ("cert.pem", "key.pem")]
        for name, text in zip(files, (cert_pem, key_pem)):
            with open(name, "w", encoding="ascii") as f:
                f.write(text)
        try:
            ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(*files)
        except ssl.SSLError:
            raise errors.UserError("证书无法解析，或与私钥不匹配", "cert_pem") from None


def listen_address(value):
    if value in ("", None):
        return ""
    try:
        ip = ipaddress.ip_address(str(value).strip())
    except ValueError:
        raise errors.UserError("监听地址需要是本机的 IPv4 或 IPv6 地址，留空表示全部地址", "listen") from None
    if ip.is_unspecified:
        return ""
    if ip.is_multicast or ip.is_link_local:
        raise errors.UserError("监听地址不能是组播或链路本地地址", "listen")
    return str(ip)


def check(c, node, body, old=None):
    """Validate a tunnel's settings; blank optional fields are generated."""
    if not isinstance(body, dict):
        raise errors.UserError("隧道设置无效")
    prior = old or {}

    def value(key, default=None):
        return body[key] if key in body else prior.get(key, default)

    protocol, transport = value("protocol", "vmess"), value("transport", "ws")
    if protocol not in PROTOCOLS:
        raise errors.UserError("协议只支持 VMess、VLESS 和 Trojan", "protocol")
    if transport not in TRANSPORTS:
        raise errors.UserError("传输方式只支持 WS、HTTPUpgrade 和 gRPC", "transport")
    path = value("path", "")
    if not isinstance(path, str):
        raise errors.UserError("路径无效", "path")
    path = path.strip()
    if transport != prior.get("transport", transport) and "path" not in body:
        path = ""  # A WS path is no gRPC service name, and the reverse.
    if transport == "grpc":
        path = path or secrets.token_hex(6)
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", path):
            raise errors.UserError("gRPC serviceName 只能包含字母、数字、点、下划线和连字符", "path")
    else:
        path = path or "/" + secrets.token_hex(6)
        if not re.fullmatch(r"/[A-Za-z0-9._~/-]{0,127}", path):
            raise errors.UserError("路径需要以 / 开头，只能包含字母、数字和 . _ ~ / -", "path")
    origin = value("origin", "http")
    if origin not in ("http", "https"):
        raise errors.UserError("回源方式只能是 HTTP 或 HTTPS", "origin")
    cert = value("cert", "self") if origin == "https" else ""
    cert_pem = key_pem = ""
    if origin == "https":
        if cert not in ("self", "pem"):
            raise errors.UserError("证书只能是自签证书或粘贴的证书", "cert")
        if cert == "pem":
            cert_pem = pem(value("cert_pem", ""), "cert", "cert_pem")
            # The key is write-only: an edit without it keeps the stored one.
            key_pem = pem(body.get("key_pem") or prior.get("key_pem", ""), "key", "key_pem")
            key_pair(cert_pem, key_pem)
    snapshot = node_addresses.network(c, node["id"])
    listen = listen_address(value("listen", ""))
    # The inventory lists IPv4 only; an IPv6 listen address is checked by the agent.
    if (listen and snapshot["complete"] and ipaddress.ip_address(listen).version == 4
            and not any(a["local"] == listen for a in snapshot["addresses"])):
        raise errors.UserError(f"最近采集未发现本机 IP {listen}；监听地址需要是节点上的 IP", "listen")
    ranges = validation.parse_ports(node["ports"])
    used = forwarding.reserved(c, node["id"])
    used.discard(prior.get("port"))
    if node["quality_port"]:
        used.add(node["quality_port"])
    if node["wake_enabled"]:
        used.add(node["wake_port"])
    wanted = value("port")
    if wanted in (None, ""):
        wanted = validation.pick_port(ranges, used)
        if wanted is None:
            raise errors.UserError(f"{node['name']} 没有空闲的可用端口", "port")
    wanted = validation.check_port(wanted, "port")
    if not validation.in_ports(wanted, ranges):
        raise errors.UserError("监听端口需要在节点允许的端口范围内；如需 443 等端口，请先把它加入节点的端口范围", "port")
    if wanted in used:
        raise errors.UserError("监听端口已被其他转发或节点功能占用", "port")
    egress = value("egress", node_addresses.AUTO)
    if egress != node_addresses.AUTO:
        address = next((a for a in node_addresses.listing(c, node) if a["id"] == egress), None)
        if address is None:
            raise errors.UserError("请选择节点已有的出口 IP，或使用自动出口", "egress")
        resolved = dict(address)
        node_addresses.resolve(resolved, snapshot["addresses"])
        reason = node_addresses.egress_problem(resolved, snapshot)
        if reason:
            raise errors.UserError(reason, "egress")
    domain = value("domain", "") or node["addr"]
    try:
        domain = proxy_formats.host_value(str(domain).strip())
    except ValueError:
        raise errors.UserError("连接地址需要是域名或 IP", "domain") from None
    client_port = validation.check_port(value("client_port", 443), "client_port")
    client_tls = value("client_tls", True)
    if type(client_tls) is not bool:
        raise errors.UserError("客户端 TLS 开关无效", "client_tls")
    names = {}
    for key in ("sni", "host"):
        text = str(value(key, "") or "").strip()
        if text:
            try:
                text = proxy_formats.host_value(text)
            except ValueError:
                raise errors.UserError("SNI 和 Host 需要是域名", key) from None
        names[key] = text
    return dict(protocol=protocol, transport=transport, listen=listen, port=wanted, path=path, origin=origin,
                cert=cert, cert_pem=cert_pem, key_pem=key_pem, egress=egress, domain=domain,
                client_port=client_port, client_tls=client_tls, **names)


def warnings(s):
    out = []
    if s["origin"] == "http" and s["protocol"] in ("vless", "trojan"):
        out.append("VLESS 和 Trojan 本身不加密，HTTP 回源时 CDN 到节点这一段是明文")
    if s["transport"] == "grpc":
        out.append("gRPC 需要 CDN 支持 gRPC 回源" + ("，通常要用 HTTPS 回源" if s["origin"] == "http" else ""))
    try:
        ipaddress.ip_address(s["domain"])
        out.append("连接地址是 IP：客户端会直接连这个地址，不经过 CDN；经 CDN 使用时请填写 CDN 上的域名")
    except ValueError:
        pass
    if s["protocol"] == "trojan" and not s["client_tls"]:
        out.append("Mihomo 不支持关闭 TLS 的 Trojan，订阅中只能导出 v2rayN 链接")
    return out


def users(c, nid):
    """Names of links that use this node's tunnel: saved, in flight or applied."""
    def uses(graph):
        return any(v.get("node_id") == nid and v.get("forward") == "tunnel" for v in graph.get("vertices", []))

    names = []
    for r in c.execute("SELECT t.name,t.graph,f.desired,f.applied FROM topologies t LEFT JOIN configurations f "
                       "ON f.topology_id=t.id AND f.deleted=0 WHERE t.deleted=0"):
        plans = [json.loads(r[k]).get("graph", {}) for k in ("desired", "applied") if r[k]]
        if any(uses(g) for g in [json.loads(r["graph"])] + plans):
            names.append(r["name"])
    names += [r[0] for r in c.execute(
        "SELECT t.name FROM rules r JOIN configurations f ON f.id=r.configuration_id "
        "JOIN topologies t ON t.id=f.topology_id WHERE r.node_id=? AND r.kind='tunnel'", (nid,))]
    return list(dict.fromkeys(names))


def save(c, node, body):
    if node["desired_mode"] != "active":
        raise errors.UserError("隧道转发只支持主动节点")
    if node["deleting"]:
        raise errors.UserError("节点正在删除")
    old = row(c, node["id"])
    if not old and not supported(node):
        raise errors.UserError("请先把节点 Agent 更新到支持隧道转发的版本")
    values = check(c, node, body, old["settings"] if old else None)
    if values["egress"] != node_addresses.AUTO:
        # The agent gets the stored address: keep the device the check resolved.
        listing = node_addresses.listing(c, node)
        candidates = node_addresses.network(c, node["id"])["addresses"]
        for a in listing:
            if a["id"] == values["egress"]:
                node_addresses.resolve(a, candidates)
        node_addresses.write(c, node["id"], listing)
    if old:
        c.execute("UPDATE node_tunnels SET settings=? WHERE node_id=?", (canonical(values), node["id"]))
    else:
        c.execute("INSERT INTO node_tunnels(node_id,settings,secret) VALUES (?,?,?)",
                  (node["id"], canonical(values), secrets.token_hex(32)))
    return view(c, node)


def rotate(c, node):
    """New credentials for every link through this tunnel; clients need new subscriptions."""
    if not row(c, node["id"]):
        raise errors.UserError("节点未启用隧道转发", status=404)
    c.execute("UPDATE node_tunnels SET secret=? WHERE node_id=?", (secrets.token_hex(32), node["id"]))
    return view(c, node)


def disable(c, node):
    if not row(c, node["id"]):
        raise errors.UserError("节点未启用隧道转发", status=404)
    names = users(c, node["id"])
    if names:
        raise errors.UserError("以下链路仍在使用隧道转发：" + "、".join(names) + "。请先把它们改为内核转发", status=409)
    c.execute("DELETE FROM node_tunnels WHERE node_id=?", (node["id"],))


def view(c, node):
    r = row(c, node["id"])
    if not r:
        return dict(enabled=False, supported=supported(node))
    s = dict(r["settings"])
    s["key_pem"] = ""
    s["has_key"] = bool(r["settings"]["key_pem"])
    status = r["status"]
    current = status.get("spec") == digest(agent_spec(r["settings"], node_addresses.listing(c, node)))
    return dict(enabled=True, supported=supported(node), settings=s, warnings=warnings(s),
                users=users(c, node["id"]),
                status=dict(status, current=current, at=r["status_at"]),
                xray=settings.COMPONENTS["xray"]["version"])


def summary(c, node):
    """What the link editor needs: whether the entry toggle applies, and the locked settings."""
    r = row(c, node["id"])
    if not r:
        return None
    s = r["settings"]
    return dict(protocol=s["protocol"], transport=s["transport"], listen=s["listen"] or "全部地址",
                port=s["port"], egress=s["egress"], domain=s["domain"])


def egress_profile(s, addresses):
    if s["egress"] == node_addresses.AUTO:
        return None
    a = next((a for a in addresses if a["id"] == s["egress"]), None)
    if a is None:
        return None
    return dict(local=a.get("local") or "", device=a.get("device") or "", gateway=a.get("gateway") or "")


def rule_source_route(c, rule):
    """A rule's egress as a probe's source route."""
    if rule.get("kind") == "tunnel":
        return source_route(c, rule["node_id"])
    return node_addresses.source_route(rule.get("route", ""))


def source_route(c, nid):
    """The egress as a probe's source route, as node_addresses.source_route gives it."""
    r = row(c, nid)
    profile = egress_profile(r["settings"], node_addresses.listing(c, dict(id=nid))) if r else None
    return ",".join(profile[k] or "-" for k in ("local", "device", "gateway")) if profile else ""


def agent_spec(s, addresses):
    """What the node runs, as canonical text: it is hashed into the node's snapshot."""
    tls = None
    if s["origin"] == "https":
        tls = (dict(cert=s["cert_pem"], key=s["key_pem"]) if s["cert"] == "pem"
               else dict(self=s["sni"] or s["domain"]))
    xray = settings.COMPONENTS["xray"]
    return canonical(dict(
        xray=dict(version=xray["version"], assets=xray["assets"]),
        protocol=s["protocol"], transport=s["transport"], listen=s["listen"], port=s["port"], path=s["path"],
        tls=tls, egress=egress_profile(s, addresses),
    ))


def digest(spec):
    return hashlib.sha256(spec.encode()).hexdigest()[:12]


def node_spec(c, node):
    if node["deleting"]:
        return ""
    r = c.execute("SELECT settings FROM node_tunnels WHERE node_id=?", (node["id"],)).fetchone()
    return agent_spec(json.loads(r[0]), node_addresses.listing(c, node)) if r else ""


def specs(c):
    """Every node's tunnel spec and secret in one query, for the per-second mutation snapshot."""
    return {
        r[0]: (agent_spec(json.loads(r[1]), json.loads(r[2]) if r[2] else []), r[3])
        for r in c.execute("SELECT t.node_id,t.settings,a.addresses,t.secret FROM node_tunnels t "
                           "LEFT JOIN node_addresses a ON a.node_id=t.node_id")
    }


def user(secret, protocol, configuration_id):
    """Stable per configuration, so a path switch keeps the client's credential."""
    raw = hmac.new(bytes.fromhex(secret), f"configuration:{configuration_id}".encode(), hashlib.sha256).digest()[:16]
    return raw.hex() if protocol == "trojan" else str(uuid.UUID(bytes=raw, version=4))


def outbound(target):
    """The target's protocol as an Xray outbound. The agent adds the next hop's address."""
    kind = target["type"]
    if kind not in ("shadowsocks", "vless-enc"):
        raise errors.UserError("隧道转发的目标需要是 SS、SS2022 或 VLESS ENC")
    params = json.loads(target["params"])
    node = dict(protocol="vless" if kind == "vless-enc" else kind, host=target["host"],
                port=target["port"], params=params)
    try:
        m = proxy_formats.mihomo(node, "target")
    except ValueError as exc:
        raise errors.UserError("隧道转发无法使用此目标：" + str(exc)) from None
    if kind == "shadowsocks":
        if m.get("plugin"):
            raise errors.UserError("隧道转发不支持带插件的 SS 目标")
        if m["cipher"] not in SS_METHODS:
            raise errors.UserError(f"隧道转发的 Xray 不支持 SS 加密方式 {m['cipher']}")
        return dict(protocol="shadowsocks", settings=dict(method=m["cipher"], password=m["password"]))
    q = dict(params.get("share_query", []))
    account = dict(id=m["uuid"], encryption=m["encryption"])
    if m.get("flow"):
        account["flow"] = m["flow"]
    stream = {}
    network = m.get("network", "tcp")
    if network == "ws":
        opts = m["ws-opts"]
        upgrade = opts.get("v2ray-http-upgrade")
        stream["network"] = "httpupgrade" if upgrade else "ws"
        stream["httpupgradeSettings" if upgrade else "wsSettings"] = dict(
            path=opts["path"], host=opts.get("headers", {}).get("Host", ""))
    elif network == "grpc":
        stream.update(network="grpc", grpcSettings=dict(serviceName=m["grpc-opts"]["grpc-service-name"]))
    elif network != "tcp":
        raise errors.UserError("隧道转发不支持此目标的传输方式")
    if m.get("tls"):
        tls = dict(serverName=m["servername"])
        if m.get("alpn"):
            tls["alpn"] = m["alpn"]
        if m.get("client-fingerprint"):
            tls["fingerprint"] = m["client-fingerprint"]
        if m.get("skip-cert-verify"):
            raise errors.UserError("隧道转发不支持跳过证书校验的 VLESS 目标")
        stream.update(security="tls", tlsSettings=tls)
    elif q.get("security") not in (None, "", "none"):
        raise errors.UserError("隧道转发不支持此目标的安全模式")
    out = dict(protocol="vless", settings=account)
    if stream:
        out["streamSettings"] = stream
    return out


def rule_spec(c, node, target):
    """The tunnel rule's outbound; a change re-applies the configuration."""
    if not row(c, node["id"]):
        raise errors.UserError(f"{node['name']} 未启用隧道转发")
    return canonical(dict(outbound=outbound(target)))


def wire_spec(tunnel, rule):
    """What the agent gets: the outbound and the user of the tunnel's current
    secret, so a new secret replaces every credential at once."""
    return canonical(dict(json.loads(rule["spec"]),
                          user=user(tunnel["secret"], tunnel["settings"]["protocol"], rule["configuration_id"])))


def ready(c, node):
    """Raise unless the node runs the current tunnel spec."""
    r = row(c, node["id"])
    if not r:
        raise errors.UserError(f"{node['name']} 未启用隧道转发")
    if not supported(node):
        raise errors.WaitingError(f"{node['name']} 等待 Agent 升级以支持隧道转发")
    status = r["status"]
    if status.get("spec") != digest(agent_spec(r["settings"], node_addresses.listing(c, node))):
        raise errors.WaitingError(f"{node['name']} 的隧道转发正在部署")
    if status.get("state") != "running":
        raise errors.WaitingError(f"{node['name']} 的隧道转发未运行：{status.get('error') or '等待 Xray 启动'}")


def connection(c, node_id, configuration_id, name):
    """The client's share link, built from the tunnel's connection settings."""
    r = row(c, node_id)
    if not r:
        return None
    s = r["settings"]
    credential = user(r["secret"], s["protocol"], configuration_id)
    host_header = s["host"] or s["domain"]
    sni = s["sni"] or s["domain"]
    if s["protocol"] == "vmess":
        raw = dict(v="2", ps=name, add=s["domain"], port=str(s["client_port"]), id=credential, aid="0",
                   scy="aes-128-gcm", net=s["transport"], type="none", path=s["path"],
                   tls="tls" if s["client_tls"] else "")
        if s["transport"] != "grpc":
            raw["host"] = host_header
        if s["client_tls"]:
            raw["sni"] = sni
        uri = "vmess://" + base64.b64encode(proxy_formats.canonical(raw).encode()).decode()
    else:
        q = dict(type=s["transport"])
        if s["protocol"] == "vless":
            q["encryption"] = "none"
        if s["transport"] == "grpc":
            q["serviceName"] = s["path"]
        else:
            q.update(host=host_header, path=s["path"])
        q["security"] = "tls" if s["client_tls"] else "none"
        if s["client_tls"]:
            q["sni"] = sni
        uri = (f"{s['protocol']}://{credential}@{proxy_formats.endpoint(s['domain'], s['client_port'])}"
               f"?{urlencode(q)}#{quote(name, safe='')}")
    return dict(protocol=s["protocol"], host=s["domain"], port=s["client_port"], uri=uri, tunnel=True)


def record_status(c, nid, status):
    """The agent's report on the spec it runs."""
    if not isinstance(status, dict):
        return
    state = status.get("state")
    if state not in ("installing", "running", "error", "stopped"):
        return
    value = dict(state=state, spec=str(status.get("spec", ""))[:12], error=str(status.get("error", ""))[:500],
                 version=str(status.get("version", ""))[:32])
    for key in ("cert_domain", "cert_expires"):
        if key in status:
            value[key] = str(status[key])[:253]
    # status_at is when the state last changed; repeated reports write nothing.
    c.execute("UPDATE node_tunnels SET status=?,status_at=? WHERE node_id=? AND status<>?",
              (canonical(value), int(time.time()), nid, canonical(value)))
