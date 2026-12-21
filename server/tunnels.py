"""Xray tunnel entries on active nodes, for CDN origin pull. Administrators only.

A node has at most one tunnel: one inbound (VMess, VLESS or Trojan over WS, HTTPUpgrade or
gRPC, or VLESS over XHTTP) that a CDN pulls from. A configuration whose entry uses the tunnel is one Xray user,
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
from urllib.parse import parse_qs, quote, urlencode
import base64
import database
import errors
import forwarding
import node_addresses
import proxy_formats
import settings
import validation

PROTOCOLS = ("vmess", "vless", "trojan")
TRANSPORTS = ("ws", "httpupgrade", "grpc", "xhttp")
CAPABILITY = "xray_tunnel"
XHTTP_CAPABILITY = "xray_xhttp"
FIELDS = ("protocol", "transport", "listen", "port", "path", "origin", "cert", "cert_pem", "key_pem",
          "egress", "domain", "client_port", "client_tls", "sni", "host", "xhttp")
XHTTP_MODES = ("auto", "packet-up", "stream-up", "stream-one")
PLACEMENTS = ("path", "cookie", "header", "query")
# The xhttpSettings a tunnel may set, by Xray's names: the kind of value, and who reads it.
# "both" goes to the node and into the link's extra, "node" to the node only, "client" into the link only.
XHTTP_FIELDS = {
    "xPaddingBytes": ("range", "both"),
    "xPaddingObfsMode": ("bool", "both"),
    "xPaddingKey": ("name", "both"),
    "xPaddingHeader": ("name", "both"),
    "xPaddingPlacement": (("queryInHeader", "header", "cookie", "query"), "both"),
    "xPaddingMethod": (("repeat-x", "tokenish"), "both"),
    "uplinkHTTPMethod": (("POST", "PUT", "PATCH", "GET"), "both"),
    "sessionIDPlacement": (PLACEMENTS, "both"),
    "sessionIDKey": ("name", "both"),
    "sessionIDTable": ("table", "both"),
    "sessionIDLength": ("range", "both"),
    "seqPlacement": (PLACEMENTS, "both"),
    "seqKey": ("name", "both"),
    "uplinkDataPlacement": (("auto", "body", "cookie", "header"), "both"),
    "uplinkDataKey": ("name", "both"),
    "uplinkChunkSize": ("range", "both"),
    "scMaxEachPostBytes": ("range", "both"),
    "scMaxBufferedPosts": ("int", "node"),
    "scStreamUpServerSecs": ("range", "node"),
    "noSSEHeader": ("bool", "node"),
    "serverMaxHeaderBytes": ("int", "node"),
    "scMinPostsIntervalMs": ("range", "client"),
    "noGRPCHeader": ("bool", "client"),
    "headers": ("headers", "client"),
}
XMUX_FIELDS = ("maxConcurrency", "maxConnections", "cMaxReuseTimes", "hMaxRequestTimes", "hMaxReusableSecs",
               "hKeepAlivePeriod")
# Xray uses these only while xmux is empty, so a partly set xmux carries them itself.
XMUX_DEFAULTS = {"maxConnections": 3, "hMaxRequestTimes": "600-900", "hMaxReusableSecs": "1800-3000"}
# Xray's named session ID tables and their sizes.
SESSION_TABLES = {"ALPHABET": 26, "Alphabet": 52, "BASE36": 36, "Base62": 62, "HEX": 16, "alphabet": 26,
                  "base36": 36, "hex": 16, "number": 10}
SESSION_LENGTH = 16  # When a table is set without a length; Xray has no default for it.
# Xray sends a whole upload batch in headers or cookies there, so its 1 MB default batch would
# never fit its own 8 KiB header limit (tighter still over HTTP/2): batches default to a size that does.
HEADER_POST_BYTES = 4000
INT32 = 2**31 - 1
SESSION_LENGTH_MAX = 64  # Xray sums table**k over the range when it loads: a wide range never loads.
HEADER_LIMIT = 8192  # Xray's serverMaxHeaderBytes
HEADER_SLACK = 1024  # the request line and the other headers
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


def supported(node, capability=CAPABILITY):
    import agent_v3

    return capability in (agent_v3.node_capabilities(node) or ())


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


def xhttp_range(value, field, least=1, most=INT32):
    """A count or a range, as Xray reads it: 100, "100" or "100-1000"."""
    m = re.fullmatch(r"(\d{1,10})(?:-(\d{1,10}))?", str(value).strip()) if type(value) in (int, str) else None
    low, high = sorted((int(m[1]), int(m[2] or m[1]))) if m else (-1, -1)
    if not least <= low <= high <= most:
        hint = "0 表示不限" if least == 0 else f"最大 {most}" if most < INT32 else "例如 100-1000"
        raise errors.UserError(f"请填写{'正' if least else ''}整数或范围，{hint}", field)
    return low if low == high else f"{low}-{high}"


def upper(value, default):
    """The top of a stored count or range."""
    return int(str(value).split("-")[-1]) if value not in (None, "") else default


def xhttp_value(kind, value, field):
    if kind == "range":
        return xhttp_range(value, field)
    if kind == "int":
        if type(value) not in (int, str) or not re.fullmatch(r"\d{1,10}", str(value).strip()) \
                or not 1 <= int(value) <= INT32:
            raise errors.UserError("请填写正整数", field)
        return int(value)
    if kind == "bool":
        if value is not True:
            raise errors.UserError("开关无效", field)
        return True
    if isinstance(kind, tuple):
        if value not in kind:
            raise errors.UserError("只能是 " + "、".join(kind), field)
        return value
    if kind == "name":
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value.strip()):
            raise errors.UserError("只能包含字母、数字、下划线和连字符", field)
        return value.strip()
    if kind == "table":
        if not isinstance(value, str) or not (value.strip() in SESSION_TABLES
                                              or re.fullmatch(r"[A-Za-z0-9_.~-]{2,64}", value.strip())):
            raise errors.UserError("填写预设名（如 hex、Base62）或 2 个以上的字母、数字和 _ . ~ -", field)
        return value.strip()
    # headers: one value per name; Host is the tunnel's own setting.
    if not isinstance(value, dict) or len(value) > 16:
        raise errors.UserError("请求头无效，最多 16 个", field)
    for name, text in value.items():
        if not re.fullmatch(r"[A-Za-z0-9-]{1,64}", name) or name.lower() == "host":
            raise errors.UserError(f"请求头名称 {name} 无效；Host 请在上方设置", field)
        if not isinstance(text, str) or not text.strip() or len(text) > 1024 or not text.isprintable():
            raise errors.UserError(f"请求头 {name} 的值无效", field)
    return {name: text.strip() for name, text in value.items()}


def xhttp_check(raw):
    """XHTTP settings as stored: the client mode and the parameters set away from Xray's defaults."""
    if not isinstance(raw, dict):
        raise errors.UserError("XHTTP 设置无效", "xhttp")
    unknown = sorted(set(raw) - set(XHTTP_FIELDS) - {"mode", "xmux"})
    if unknown:
        raise errors.UserError("不支持的 XHTTP 参数：" + "、".join(unknown), "xhttp")
    mode = raw.get("mode") or "auto"
    if mode not in XHTTP_MODES:
        raise errors.UserError("XHTTP 模式只能是 " + "、".join(XHTTP_MODES), "xhttp.mode")
    out = dict(mode=mode)
    for key, (kind, _) in XHTTP_FIELDS.items():
        if raw.get(key) not in (None, "", False):  # blank, or a switch left off: Xray's default
            out[key] = (xhttp_range(raw[key], "xhttp." + key, most=SESSION_LENGTH_MAX) if key == "sessionIDLength"
                        else xhttp_value(kind, raw[key], "xhttp." + key))
    xmux = raw.get("xmux") or {}
    if not isinstance(xmux, dict) or set(xmux) - set(XMUX_FIELDS):
        raise errors.UserError("连接复用设置无效", "xhttp")
    mux = {}
    for key in XMUX_FIELDS:
        value = xmux.get(key)
        if value in (None, ""):
            continue
        if key != "hKeepAlivePeriod":
            mux[key] = xhttp_range(value, "xhttp." + key, least=0)  # 0: no limit
        elif type(value) in (int, str) and re.fullmatch(r"-1|\d{1,5}", str(value).strip()) and int(value):
            mux[key] = int(value)
        else:
            raise errors.UserError("请填写秒数，-1 表示关闭保活", "xhttp." + key)
    if upper(mux.get("maxConcurrency"), 0) and upper(mux.get("maxConnections"), 0):
        raise errors.UserError("最大并发和最大连接数只能设置一个", "xhttp.maxConnections")
    if mux:
        out["xmux"] = mux
    # Settings that take effect only with another one are dropped without it, as the form hides them.
    if not out.get("xPaddingObfsMode"):
        for key in ("xPaddingKey", "xPaddingHeader", "xPaddingPlacement", "xPaddingMethod"):
            out.pop(key, None)
    for placement, key in (("sessionIDPlacement", "sessionIDKey"), ("seqPlacement", "seqKey")):
        if out.get(placement, "path") == "path":
            out.pop(key, None)
    if out.get("uplinkDataPlacement") == "body":
        out.pop("uplinkDataKey", None)
    if "sessionIDTable" in out:
        table = out["sessionIDTable"]
        if table not in SESSION_TABLES and len(set(table)) != len(table):
            raise errors.UserError("自定义字符集不能有重复的字符", "xhttp.sessionIDTable")
        size = SESSION_TABLES.get(table, len(table))
        bounds = str(out.get("sessionIDLength", SESSION_LENGTH)).split("-")
        low, high = int(bounds[0]), int(bounds[-1])
        if sum(size ** k for k in range(low, high + 1)) < 2**31:
            raise errors.UserError("会话 ID 的字符集或长度太小，组合数需要至少 2^31", "xhttp.sessionIDLength")
    else:
        out.pop("sessionIDLength", None)
    # Xray refuses these outside packet-up.
    if out.get("uplinkHTTPMethod") == "GET" and mode != "packet-up":
        raise errors.UserError("上行请求方法 GET 只能用于 packet-up 模式", "xhttp.uplinkHTTPMethod")
    if out.get("uplinkDataPlacement") in ("cookie", "header") and mode != "packet-up":
        raise errors.UserError("上行数据放在 Cookie 或请求头时只能用 packet-up 模式", "xhttp.uplinkDataPlacement")
    # Padding, and uploads placed in headers or cookies (base64), must fit the node's header limit,
    # or requests fail without a word.
    limit = out.get("serverMaxHeaderBytes", HEADER_LIMIT)
    headers = out.get("uplinkDataPlacement") in ("cookie", "header")
    batch = upper(out.get("scMaxEachPostBytes"), HEADER_POST_BYTES) if headers else 0
    custom = sum(len(name) + len(text.encode("utf-8")) + 32 for name, text in out.get("headers", {}).items())
    if -(-batch * 4 // 3) + upper(out.get("xPaddingBytes"), 1000) + HEADER_SLACK + custom > limit:
        if custom:
            field = "headers"
        elif headers and "scMaxEachPostBytes" in out:
            field = "scMaxEachPostBytes"
        elif "xPaddingBytes" in out:
            field = "xPaddingBytes"
        else:
            field = "serverMaxHeaderBytes"
        raise errors.UserError(f"请求头会超过节点的最大请求头字节（{limit}）："
                               + ("请调小单次上行最大字节或填充长度，" if headers else "请调小填充长度，")
                               + "或调大最大请求头字节", "xhttp." + field)
    return out


def xhttp_parts(x):
    """The node's xhttpSettings and the link's extra, from the stored XHTTP settings."""
    x = dict(x)
    if "sessionIDTable" in x:
        x.setdefault("sessionIDLength", SESSION_LENGTH)
    if x.get("uplinkDataPlacement") in ("cookie", "header"):
        x.setdefault("scMaxEachPostBytes", HEADER_POST_BYTES)
    node, extra = {}, {}
    for key, value in x.items():
        if key in XHTTP_FIELDS:
            side = XHTTP_FIELDS[key][1]
            if side != "client":
                node[key] = value
            if side != "node":
                extra[key] = value
    if x.get("xmux"):
        mux = dict(XMUX_DEFAULTS, **x["xmux"])
        if upper(x["xmux"].get("maxConcurrency"), 0) and "maxConnections" not in x["xmux"]:
            del mux["maxConnections"]
        extra["xmux"] = mux
    # The node accepts every mode, except where a setting holds only in packet-up.
    if x.get("uplinkHTTPMethod") == "GET" or x.get("uplinkDataPlacement") in ("cookie", "header"):
        node["mode"] = "packet-up"
    return node, extra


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
        raise errors.UserError("传输方式只支持 WS、HTTPUpgrade、gRPC 和 XHTTP", "transport")
    if transport == "xhttp" and protocol != "vless":
        raise errors.UserError("XHTTP 只支持 VLESS 协议", "transport")
    xhttp = xhttp_check(value("xhttp") or {}) if transport == "xhttp" else {}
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
                client_port=client_port, client_tls=client_tls, xhttp=xhttp, **names)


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
    if values["transport"] == "xhttp" and not supported(node, XHTTP_CAPABILITY):
        raise errors.UserError("请先把节点 Agent 更新到支持 XHTTP 的版本", "transport")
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
    xhttp = supported(node, XHTTP_CAPABILITY)
    if not r:
        return dict(enabled=False, supported=supported(node), xhttp=xhttp)
    s = dict(r["settings"])
    s["key_pem"] = ""
    s["has_key"] = bool(r["settings"]["key_pem"])
    s.setdefault("xhttp", {})
    status = r["status"]
    current = status.get("spec") == digest(agent_spec(r["settings"], node_addresses.listing(c, node)))
    return dict(enabled=True, supported=supported(node), xhttp=xhttp, settings=s, warnings=warnings(s),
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
    spec = dict(
        xray=dict(version=xray["version"], assets=xray["assets"]),
        protocol=s["protocol"], transport=s["transport"], listen=s["listen"], port=s["port"], path=s["path"],
        tls=tls, egress=egress_profile(s, addresses),
    )
    if s["transport"] == "xhttp":  # Only then, so other tunnels keep their spec and digest.
        spec["xhttp"] = xhttp_parts(s.get("xhttp") or {})[0]
    return canonical(spec)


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
    q = dict(params.get("share_query", []))
    pins = []
    try:
        if kind == "vless-enc" and q.get("security") == "tls" and q.get("pcs"):
            # Xray accepts the entire list. Do not apply Mihomo's single-pin restriction here.
            pins = proxy_formats.certificate_pins(q.pop("pcs"))
            node["params"] = dict(params, share_query=list(q.items()))
        m = proxy_formats.mihomo(node, "target")
    except ValueError as exc:
        raise errors.UserError("隧道转发无法使用此目标：" + str(exc)) from None
    if kind == "shadowsocks":
        if m.get("plugin"):
            raise errors.UserError("隧道转发不支持带插件的 SS 目标")
        if m.get("udp-over-tcp"):
            raise errors.UserError("隧道转发的 Xray 不支持 SS UOT，请使用内核转发")
        if m["cipher"] not in SS_METHODS:
            raise errors.UserError(f"隧道转发的 Xray 不支持 SS 加密方式 {m['cipher']}")
        return dict(protocol="shadowsocks", settings=dict(method=m["cipher"], password=m["password"]))
    account = dict(id=m["uuid"], encryption=m["encryption"])
    if m.get("flow"):
        account["flow"] = m["flow"]
    stream = {}
    network = m.get("network", "tcp")
    if network == "ws":
        opts = m["ws-opts"]
        upgrade = opts.get("v2ray-http-upgrade")
        stream["network"] = "httpupgrade" if upgrade else "ws"
        path = opts["path"]
        if q.get("ed") not in (None, "", "0"):
            if not re.fullmatch(r"[0-9]{1,6}", q["ed"]):
                raise errors.UserError("隧道转发的 Early Data 长度无效")
            if (q.get("eh") or "Sec-WebSocket-Protocol").lower() != "sec-websocket-protocol":
                raise errors.UserError("隧道转发的 Xray 不支持自定义 Early Data 请求头")
            # Xray reads ed from the transport path query, including HTTPUpgrade.
            base, _, fragment = path.partition("#")
            existing = parse_qs(base.partition("?")[2], keep_blank_values=True).get("ed")
            if existing is None:
                path = base + ("&" if "?" in base else "?") + "ed=" + q["ed"] + ("#" + fragment if fragment else "")
            elif existing != [q["ed"]]:
                raise errors.UserError("目标路径与链接的 Early Data 长度冲突")
        stream["httpupgradeSettings" if upgrade else "wsSettings"] = dict(
            path=path, host=opts.get("headers", {}).get("Host", ""))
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
        if pins:
            tls["pinnedPeerCertSha256"] = ",".join(pins)
        elif m.get("skip-cert-verify"):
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
        if s["transport"] == "xhttp":
            x = s.get("xhttp") or {}
            q["mode"] = x.get("mode", "auto")
            extra = xhttp_parts(x)[1]
            if extra:
                q["extra"] = canonical(extra)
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
