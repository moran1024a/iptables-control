"""Single-node share formats. Pure parsing/serialization; never fetch a URL."""

import base64
import ipaddress
import json
import re
import uuid
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit

PROTOCOLS = {"ss": "shadowsocks", "vmess": "vmess", "vless": "vless",
             "trojan": "trojan", "hy2": "hysteria2", "hysteria2": "hysteria2",
             "tuic": "tuic", "anytls": "anytls", "socks": "socks5", "socks5": "socks5",
             "http": "http", "https": "http"}
SS_METHODS = {"aes-128-gcm", "aes-192-gcm", "aes-256-gcm", "chacha20-ietf-poly1305",
              "xchacha20-ietf-poly1305", "2022-blake3-aes-128-gcm",
              "2022-blake3-aes-256-gcm", "2022-blake3-chacha20-poly1305"}


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def decode64(value):
    try:
        return base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
    except ValueError:
        # binascii's English message is not something to show in the panel.
        raise ValueError("分享链接中的 Base64 内容无效") from None


def clean(value):
    if not isinstance(value, str) or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError("链接含有无效字符")
    return value


def host_value(value):
    clean(value)
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        host = value.rstrip(".").encode("idna").decode("ascii")
        if len(host) > 253 or not host or any(not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", s) for s in host.split(".")):
            raise ValueError("无效的服务器地址")
        return host.lower()


def number(value, lo=1, hi=65535):
    if isinstance(value, bool) or not re.fullmatch(r"[0-9]{1,10}", str(value)) or not lo <= int(value) <= hi:
        raise ValueError("无效的数值或端口")
    return int(value)


def flag(value):
    value = str(value).lower()
    if value not in ("true", "false", "1", "0"):
        raise ValueError("无效的开关参数")
    return value in ("true", "1")


def encryption(value):
    if value == "none":
        return value
    parts = value.split(".")
    if len(parts) < 4 or parts[0] != "mlkem768x25519plus" or parts[1] not in ("native", "xorpub", "random") or parts[2] not in ("0rtt", "1rtt"):
        raise ValueError("无效的 VLESS ENC encryption 参数")
    keys = False
    for p in parts[3:]:
        if not keys and re.fullmatch(r"[0-9]+-[0-9]+-[0-9]+", p):
            chance, low, high = map(int, p.split("-"))
            if not 0 <= chance <= 100 or not 0 <= low <= high <= 65535:
                raise ValueError("无效的 ENC padding")
        else:
            if not re.fullmatch(r"[A-Za-z0-9_-]+", p) or len(decode64(p)) not in (32, 1184):
                raise ValueError("无效的 ENC 公钥")
            keys = True
    if not keys:
        raise ValueError("ENC 缺少公钥")
    return value


def unique_pairs(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise ValueError("链接含有重复字段")
        out[k] = v
    return out


def parse(uri, *, generated=False):
    # Internal links can contain percent-encoded XHTTP headers and a new display name.
    limit = 262144 if generated else 8192
    if not isinstance(uri, str) or not 1 <= len(uri.strip()) <= limit:
        raise ValueError(f"请粘贴一条节点分享链接（最多 {limit} 字符）")
    uri = uri.strip()
    clean(uri)
    if re.search(r"%(?![0-9a-fA-F]{2})", uri):
        raise ValueError("无效的百分号编码")
    # SIP002 userinfo may be standard Base64; a "/" there would end the authority.
    m = re.match(r"(?i)(ss://)([A-Za-z0-9+/_=-]*/[A-Za-z0-9+/_=-]*)(@.*)", uri, re.S)
    if m:
        uri = m[1] + m[2].replace("/", "_").replace("+", "-") + m[3]
    try:
        u = urlsplit(uri)
        uri = u.scheme + uri[uri.index(":"):]
        protocol = PROTOCOLS.get(u.scheme)
        if not protocol:
            raise ValueError("不支持此分享协议")
        if u.scheme == "vmess" and "@" not in u.netloc:
            raw = json.loads(decode64(uri.split("://", 1)[1].split("#", 1)[0]).decode(), object_pairs_hook=unique_pairs)
            if not isinstance(raw, dict) or any(v is not None and not isinstance(v, (str, int)) for v in raw.values()):
                raise ValueError("无效的 VMess JSON")
            for k, v in raw.items():
                clean(k); clean(str(v))
            ident = str(uuid.UUID(clean(raw["id"])))
            number(raw.get("aid", 0), 0)
            return dict(name=clean(unquote(u.fragment, errors="strict")) or str(raw.get("ps") or raw["add"]),
                        host=host_value(raw["add"]), port=number(raw["port"]), protocol=protocol,
                        params=dict(uuid=ident, vmess=raw), uri=uri)
        # Legacy whole-authority Base64 links, including passwords containing @.
        if u.scheme in ("ss", "socks", "socks5") and "@" not in u.netloc:
            payload = uri.split("://", 1)[1].split("#", 1)[0].split("?", 1)[0]
            if ":" not in u.netloc and not u.netloc.startswith("["):
                decoded = clean(decode64(payload).decode())
                auth, endpoint = decoded.rsplit("@", 1)
                user, password = auth.split(":", 1)
                u = urlsplit(f"{u.scheme}://{quote(user, safe='')}:{quote(password, safe='')}@{endpoint}"
                             + ("?" + u.query if u.query else "") + ("#" + u.fragment if u.fragment else ""))
        if u.path not in ("", "/") or not u.hostname or any(c.isspace() for c in u.netloc):
            raise ValueError("请填写单个代理地址，不支持订阅 URL")
        host = host_value(u.hostname)
        port = number(u.port if u.port is not None else {"hy2":443, "hysteria2":443, "http":80, "https":443}.get(u.scheme))
        pairs = parse_qsl(u.query, keep_blank_values=True, max_num_fields=64, errors="strict")
        q = unique_pairs(pairs)
        for k, v in pairs:
            clean(k); clean(v)
        raw_auth, sep, _ = u.netloc.rpartition("@")
        auth = clean(unquote(raw_auth, errors="strict")) if sep else ""
        p = dict(share_query=pairs)
        if protocol in ("shadowsocks", "socks5", "http"):
            if auth and ":" not in auth and protocol != "http":
                auth = clean(decode64(auth).decode())
            user, separator, password = auth.partition(":")
            if ":" in raw_auth:
                raw_user, _, raw_password = raw_auth.partition(":")
                user, password = unquote(raw_user, errors="strict"), unquote(raw_password, errors="strict")
            if protocol == "shadowsocks":
                if user not in SS_METHODS or not separator or not password:
                    raise ValueError("无效的 SS 加密方式或密码")
                if user.startswith("2022-"):
                    size = 16 if user == "2022-blake3-aes-128-gcm" else 32
                    if any(len(decode64(k)) != size for k in password.split(":")):
                        raise ValueError("无效的 SS2022 密钥")
                p.update(method=user, password=password)
            else:
                if auth and not separator:
                    raise ValueError("认证信息应为 用户名:密码")
                p.update(username=user, password=password, tls=u.scheme == "https")
        elif protocol in ("vless", "vmess"):
            p["uuid"] = str(uuid.UUID(auth))
            if protocol == "vless":
                encryption(q.get("encryption") or "none")
                if q.get("security", "none") not in ("", "none", "tls", "reality"):
                    raise ValueError("无效的 VLESS security 参数")
                if q.get("security") == "reality":
                    if (not q.get("sni") or not re.fullmatch(r"[A-Za-z0-9_-]{43}=?", q.get("pbk", ""))
                            or len(decode64(q["pbk"])) != 32
                            or not re.fullmatch(r"(?:[0-9a-fA-F]{2}){0,8}", q.get("sid", ""))):
                        raise ValueError("Reality 需要 sni、有效 pbk 和 sid")
        elif protocol == "tuic":
            ident, separator, password = auth.partition(":")
            if not separator or not password:
                raise ValueError("TUIC v5 需要 UUID 和密码")
            p.update(uuid=str(uuid.UUID(ident)), password=password)
        else:
            if not auth and protocol != "hysteria2":
                raise ValueError("缺少代理密码")
            p["password"] = auth
        for key in ("insecure", "allowInsecure", "allow_insecure", "skip-cert-verify", "disable_sni", "reduce_rtt"):
            if key in q:
                flag(q[key])
        return dict(name=clean(unquote(u.fragment, errors="strict")) or host, host=host, port=port,
                    protocol=protocol, params=p, uri=uri)
    except (KeyError, IndexError, TypeError, UnicodeError, OverflowError, RecursionError) as exc:
        raise ValueError("分享链接无效：请检查地址、端口和认证信息") from None


def endpoint(host, port):
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def share(node, name, host=None, port=None):
    """Preserve original fields. Only VMess JSON requires decoding to rename."""
    p = node["params"]
    host, port = host or node["host"], port or node["port"]
    if "vmess" in p:
        raw = dict(p["vmess"], ps=name, add=host, port=port)
        return "vmess://" + base64.b64encode(canonical(raw).encode()).decode()
    if node.get("uri") and (host, port) == (node["host"], node["port"]):
        return node["uri"].split("#", 1)[0] + "#" + quote(name, safe="")
    q = dict(p.get("share_query", []))
    if node["protocol"] == "shadowsocks":
        auth = (quote(p["method"], safe="") + ":" + quote(p["password"], safe="")
                if p["method"].startswith("2022-") else
                base64.urlsafe_b64encode((p["method"] + ":" + p["password"]).encode()).decode().rstrip("="))
        scheme = "ss"
    elif node["protocol"] == "vless":
        auth, scheme = p["uuid"], "vless"
        if q.get("security") in ("tls", "reality") and not q.get("sni"):
            q["sni"] = node["host"]
    else:
        raise ValueError("此协议不支持替换转发入口")
    return f"{scheme}://{auth}@{endpoint(host, port)}" + ("?" + urlencode(q) if q else "") + "#" + quote(name, safe="")


def link_error(node):
    if node["protocol"] == "http":
        return "v2rayN 不支持 HTTP/HTTPS 分享链接；可用 Mihomo"
    return ""


# Like Mihomo's own link import, the conversion reads what Mihomo can use and ignores the rest,
# including settings that do nothing here (TLS settings without TLS, a Host on plain TCP).
# It refuses only what Mihomo would turn into a different proxy, and malformed values.


def pin(value):
    """A certificate SHA-256 as Mihomo reads it; colons, as OpenSSL prints it, are allowed."""
    value = value.strip().replace(":", "")
    if not re.fullmatch(r"[0-9a-fA-F]{64}", value):
        raise ValueError("无效的证书 SHA256")
    return value


def certificate_pins(value):
    pins = list(dict.fromkeys(pin(v) for v in value.split(",") if v.strip()))
    if not pins:
        raise ValueError("无效的证书 SHA256")
    return pins


def tls_options(out, q, node, enabled, fingerprint=True):
    if not enabled:
        return
    key = "servername" if out["type"] in ("vless", "vmess") else "sni"
    out[key] = q.get("sni") or q.get("peer") or node["host"]
    values = [flag(q[k]) for k in ("insecure", "allowInsecure", "allow_insecure", "skip-cert-verify") if k in q]
    if values:
        if len(set(values)) != 1:
            raise ValueError("证书校验参数冲突")
        out["skip-cert-verify"] = values[0]
    if q.get("alpn"):
        out["alpn"] = q["alpn"].split(",")
    if q.get("fp") and fingerprint:
        out["client-fingerprint"] = q["fp"]


XHTTP_MODES = ("auto", "packet-up", "stream-up", "stream-one")
# Xray's xhttp "extra" as Mihomo reads it from a share link (v1.19.22 and later). Like Mihomo,
# ignore other keys; they only matter to the server. Sizes may be ranges such as "500000-1000000".
XHTTP_EXTRA = {
    "headers": "headers", "noGRPCHeader": "no-grpc-header", "xPaddingObfsMode": "x-padding-obfs-mode",
    "xPaddingBytes": "x-padding-bytes", "xPaddingKey": "x-padding-key", "xPaddingHeader": "x-padding-header",
    "xPaddingPlacement": "x-padding-placement", "xPaddingMethod": "x-padding-method",
    "uplinkHTTPMethod": "uplink-http-method", "sessionIDPlacement": "session-placement",
    "sessionPlacement": "session-placement", "sessionIDKey": "session-key", "sessionKey": "session-key",
    "sessionIDTable": "session-table", "sessionIDLength": "session-length", "seqPlacement": "seq-placement",
    "seqKey": "seq-key", "uplinkDataPlacement": "uplink-data-placement", "uplinkDataKey": "uplink-data-key",
    "uplinkChunkSize": "uplink-chunk-size", "scMaxEachPostBytes": "sc-max-each-post-bytes",
    "scMinPostsIntervalMs": "sc-min-posts-interval-ms",
}
XMUX = {"maxConnections": "max-connections", "maxConcurrency": "max-concurrency", "cMaxReuseTimes": "c-max-reuse-times",
        "hMaxRequestTimes": "h-max-request-times", "hMaxReusableSecs": "h-max-reusable-secs",
        "hKeepAlivePeriod": "h-keep-alive-period"}


def xhttp_value(key, value):
    """An extra value in Mihomo's type, or None to leave it unset."""
    if key in ("noGRPCHeader", "xPaddingObfsMode"):
        return value if isinstance(value, bool) and (value or key == "xPaddingObfsMode") else None
    if key in ("headers",):
        return value if isinstance(value, dict) and value and all(isinstance(v, str) for v in value.values()) else None
    if key == "hKeepAlivePeriod":
        return value if type(value) is int else None
    return str(value) if type(value) is int or isinstance(value, str) and value else None


def xhttp_settings(source, mapping):
    out = {}
    for key, name in mapping.items():
        value = xhttp_value(key, source.get(key))
        if value is not None:
            out.setdefault(name, value)
    return out


def xhttp_options(q):
    try:
        extra = json.loads(q.get("extra") or "{}")
    except ValueError:
        extra = None
    if not isinstance(extra, dict):
        raise ValueError("无效的 xhttp extra 参数")
    opts = {k: q[k] for k in ("path", "host") if q.get(k)}
    mode = q.get("mode") or extra.get("mode")
    if mode:
        if mode not in XHTTP_MODES:
            raise ValueError("Mihomo 暂不支持此 xhttp 模式")
        opts["mode"] = mode
    opts.update(xhttp_settings(extra, XHTTP_EXTRA))
    if isinstance(extra.get("xmux"), dict) and xhttp_settings(extra["xmux"], XMUX):
        opts["reuse-settings"] = xhttp_settings(extra["xmux"], XMUX)
    d = extra.get("downloadSettings")
    if isinstance(d, dict):
        # A separate downlink, which may use another address, port and TLS identity.
        ds = {}
        if isinstance(d.get("address"), str) and d["address"]:
            ds["server"] = d["address"]
        if type(d.get("port")) is int:
            ds["port"] = d["port"]
        security = str(d.get("security") or "").lower()
        if security in ("tls", "reality"):
            ds["tls"] = True
            t = d.get("tlsSettings") if isinstance(d.get("tlsSettings"), dict) else {}
            for key, name in (("serverName", "servername"), ("fingerprint", "client-fingerprint")):
                if isinstance(t.get(key), str) and t[key]:
                    ds[name] = t[key]
            if isinstance(t.get("alpn"), list) and [a for a in t["alpn"] if isinstance(a, str)]:
                ds["alpn"] = [a for a in t["alpn"] if isinstance(a, str)]
            if t.get("allowInsecure") is True:
                ds["skip-cert-verify"] = True
            r = d.get("realitySettings") if security == "reality" and isinstance(d.get("realitySettings"), dict) else {}
            reality = {name: r[key] for key, name in (("publicKey", "public-key"), ("shortId", "short-id"))
                       if isinstance(r.get(key), str) and r[key]}
            if reality:
                ds["reality-opts"] = reality
        x = d.get("xhttpSettings") if isinstance(d.get("xhttpSettings"), dict) else {}
        ds.update({k: x[k] for k in ("path", "host") if isinstance(x.get(k), str) and x[k]})
        ds.update(xhttp_settings(x, {"headers": "headers"}))
        xmux = x["extra"].get("xmux") if isinstance(x.get("extra"), dict) else None
        if isinstance(xmux, dict) and xhttp_settings(xmux, XMUX):
            ds["reuse-settings"] = xhttp_settings(xmux, XMUX)
        if ds:
            opts["download-settings"] = ds
    return opts


def stream_options(out, q):
    network, header = q.get("type") or "tcp", q.get("headerType") or "none"
    # Header camouflage exists on TCP only.
    if network in ("tcp", "raw") and header not in ("none", "http"):
        raise ValueError("Mihomo 暂不支持转换此传输方式")
    # In Xray share links type=http is HTTP/2; headerType=http is HTTP/1.1 camouflage over TCP.
    network = "http" if network in ("tcp", "raw") and header == "http" else {"raw": "tcp", "http": "h2"}.get(network, network)
    if network not in ("tcp", "ws", "grpc", "httpupgrade") + (() if out["type"] == "trojan" else ("http", "h2")) + (
            ("xhttp",) if out["type"] == "vless" else ()):
        raise ValueError("Mihomo 暂不支持转换此传输方式")
    # gRPC multi mode is a client-side choice; servers also accept Mihomo's gun mode.
    if network == "grpc" and q.get("mode") not in (None, "", "gun", "multi"):
        raise ValueError("Mihomo 暂不支持转换此传输方式")
    if network == "h2" and not out["tls"]:
        raise ValueError("HTTP/2 传输需要 TLS")
    hosts = [h for h in q.get("host", "").split(",") if h]
    if network in ("ws", "httpupgrade"):
        out["network"] = "ws"
        opts = {"path": q.get("path") or "/"}
        if q.get("host"):
            opts["headers"] = {"Host": q["host"]}
        if network == "httpupgrade":
            opts["v2ray-http-upgrade"] = True
        if re.fullmatch(r"[0-9]{1,6}", q.get("ed", "")) and int(q["ed"]):  # early data
            if network == "httpupgrade":
                opts["v2ray-http-upgrade-fast-open"] = True
            else:
                opts.update({"max-early-data": int(q["ed"]),
                             "early-data-header-name": q.get("eh") or "Sec-WebSocket-Protocol"})
        out["ws-opts"] = opts
    elif network == "grpc":
        out.update(network="grpc", **{"grpc-opts": {"grpc-service-name": q.get("serviceName", "")}})
    elif network == "http":
        opts = {"path": [q.get("path") or "/"]}
        if hosts:
            opts["headers"] = {"Host": hosts}
        out.update(network="http", **{"http-opts": opts})
    elif network == "h2":
        opts = {"path": q.get("path") or "/"}
        if hosts:
            opts["host"] = hosts
        out.update(network="h2", **{"h2-opts": opts})
    elif network == "xhttp":
        out.update(network="xhttp", **{"xhttp-opts": xhttp_options(q)})


def mihomo(node, name):
    p, protocol = node["params"], node["protocol"]
    q = dict(p.get("share_query", []))
    out = dict(name=name, type="ss" if protocol == "shadowsocks" else protocol,
               server=node["host"], port=node["port"], udp=protocol != "http")
    if protocol == "shadowsocks":
        # Xray can carry SS over another transport or TLS; Mihomo's SS cannot.
        if (q.get("type") or "tcp") not in ("tcp", "raw") or q.get("security") not in (None, "", "none") \
                or q.get("headerType") not in (None, "", "none"):
            raise ValueError("Mihomo 暂不支持转换此传输方式")
        out.update(cipher=p["method"], password=p["password"])
        if q.get("uot") in ("1", "true") or q.get("udp-over-tcp") in ("1", "true"):
            out["udp-over-tcp"] = True
        if q.get("plugin"):
            plugin, *parts = q["plugin"].split(";")
            opts = unique_pairs([s.split("=", 1) if "=" in s else (s, True) for s in parts if s])
            if plugin in ("obfs-local", "simple-obfs") and set(opts) <= {"obfs", "obfs-host"}:
                if opts.get("obfs") not in ("http", "tls"):
                    raise ValueError("无效的 obfs 模式")
                out.update(plugin="obfs", **{"plugin-opts": {"mode":opts["obfs"], "host":opts.get("obfs-host", "")}})
            elif plugin == "v2ray-plugin" and set(opts) <= {"mode", "tls", "host", "path", "mux"}:
                if opts.get("mode", "websocket") != "websocket":
                    raise ValueError("Mihomo 仅支持 v2ray-plugin websocket 模式")
                out.update(plugin=plugin, **{"plugin-opts": dict(mode="websocket", tls=flag(opts.get("tls", False)),
                           host=opts.get("host", ""), path=opts.get("path", "/"), mux=flag(opts.get("mux", False)))})
            else:
                raise ValueError("Mihomo 暂不支持转换此 SS 插件")
        return out
    if protocol == "vmess" and "vmess" in p:
        v = p["vmess"]
        q = {"type":v.get("net") or "tcp", "security":v.get("tls") or "none"}
        q.update({k:str(v[k]) for k in ("sni", "alpn", "fp", "insecure", "allowInsecure", "host", "path", "pcs")
                  if v.get(k) not in ("", None) and k in v})
        if q["type"] == "grpc":
            q["serviceName"] = q.pop("path", "")
        # v2rayN keeps the TCP camouflage, or the gRPC mode, in "type".
        if v.get("type") not in (None, "", "none"):
            q["mode" if q["type"] == "grpc" else "headerType"] = v["type"]
        out.update(alterId=number(v.get("aid", 0), 0), cipher=v.get("scy") or "auto")
        if out['cipher'] not in ('auto','aes-128-gcm','chacha20-poly1305','none','zero'):
            raise ValueError('Mihomo 暂不支持此 VMess 加密方式')
    if protocol in ("vless", "vmess", "trojan"):
        security = q.get("security") or ("tls" if protocol == "trojan" else "none")
        if security not in ("none", "tls", "reality") or security == "reality" and protocol != "vless":
            raise ValueError("不支持此安全模式")
        if protocol == "trojan":
            if security != "tls":
                raise ValueError("Trojan 导出需要 TLS")
            out["password"] = p["password"]
        else:
            out.update(uuid=p["uuid"], tls=security != "none")
            if protocol == "vmess":
                out.setdefault("alterId", 0); out.setdefault("cipher", "auto")
            else:
                out["encryption"] = encryption(q.get("encryption") or "none")
                if q.get("flow"):
                    # The udp443 variant only stops the Xray client from blocking QUIC; the server sees vision.
                    if q["flow"] not in ("xtls-rprx-vision", "xtls-rprx-vision-udp443"):
                        raise ValueError("不支持此 VLESS flow")
                    out["flow"] = "xtls-rprx-vision"
        tls_options(out, q, node, security != "none")
        if security == "reality":
            out["reality-opts"] = {"public-key":q["pbk"], "short-id":q.get("sid", "")}
            # spiderX only shapes what the client fetches after a failed Reality check; Mihomo has none.
            out.setdefault("client-fingerprint", "chrome")
        elif security == "tls" and q.get("pcs"):
            pins = certificate_pins(q["pcs"])
            if len(pins) != 1:
                raise ValueError("Mihomo 仅支持一个证书指纹，无法保留多个指纹")
            out["fingerprint"] = pins[0]
            # Do not combine a pinned certificate with a bypass flag.
            out.pop("skip-cert-verify", None)
        stream_options(out, q)
        return out
    if protocol in ("socks5", "http"):
        out.update(username=p["username"], password=p["password"], tls=p["tls"])
        tls_options(out, q, node, p["tls"])
        return out
    out["password"] = p["password"]
    tls_options(out, q, node, True, fingerprint=False)
    if protocol == "hysteria2":
        for direction in ('up','down'):
            if q.get(direction):
                if not re.fullmatch(r'[0-9]+(?:\.[0-9]+)?(?:\s*[KMGT]?bps)?', q[direction], re.I):
                    raise ValueError('无效的 Hysteria2 带宽参数')
                out[direction] = q[direction]
        if q.get("obfs") not in (None, "", "none"):
            if q["obfs"] != "salamander" or not q.get("obfs-password"):
                raise ValueError("Hysteria2 仅支持带密码的 salamander 混淆")
            out.update(obfs=q["obfs"], **{"obfs-password":q["obfs-password"]})
        if q.get("pinSHA256"):
            out["fingerprint"] = pin(q["pinSHA256"])
        if q.get("mport"):
            for part in q["mport"].split(","):
                nums = part.split("-")
                if len(nums) > 2 or number(nums[0]) > number(nums[-1]):
                    raise ValueError("无效的跳跃端口")
            out["ports"] = q["mport"]
    elif protocol == "tuic":
        out["uuid"] = p["uuid"]
        for key, dest, choices in (("congestion_control", "congestion-controller", ("cubic", "new_reno", "bbr")),
                                    ("udp_relay_mode", "udp-relay-mode", ("native", "quic"))):
            if key in q:
                if q[key] not in choices:
                    raise ValueError("无效的 TUIC 参数")
                out[dest] = q[key]
        for key in ("disable_sni", "reduce_rtt"):
            if key in q:
                out[key.replace("_", "-")] = flag(q[key])
    return out
