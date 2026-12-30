from email.message import Message
import io
import ipaddress
import json
import logging
from urllib.parse import parse_qs
import re
import accounts
import authentication
import database
import errors
import passive_sync
import resources
import settings
import static_files
import subscriptions
import target_addresses


def source_address(peer, forwarded=None):
    """Use the last proxy hop under the same trust rule for HTTP and WebSocket."""
    try:
        ip = ipaddress.ip_address(peer)
        if forwarded and (ip.is_private or ip.is_loopback):
            return str(ipaddress.ip_address(forwarded.split(',')[-1].strip()))
    except ValueError:
        pass
    return peer


class Request:
    """Framework-independent HTTP request/response adapter; business actions live in Resources."""

    panel_path = "/"
    sync_path = "/"

    def __init__(self, method, path, headers, body, peer, *, panel_path=None, sync_path=None, failover_engine=None):
        self.command, self.path = method, path
        self.peer = peer
        self.headers = Message()
        for key, value in headers:
            self.headers[key] = value
        self.rfile = io.BytesIO(body)
        self.cookies = []
        self.response = (500, b"", [])
        self.resources = resources.Resources(failover_engine=failover_engine)
        if panel_path is not None:
            self.panel_path = panel_path
        if sync_path is not None:
            self.sync_path = sync_path

    def reply(self, code, data, ctype="text/plain; charset=utf-8", headers=()):
        self.response = (
            code,
            data if isinstance(data, bytes) else data.encode(),
            [("Content-Type", ctype), *headers],
        )

    def not_found(self):
        self.reply(404, settings.NOT_FOUND)

    def send_json(self, code, obj):
        headers = [("Cache-Control", "no-store")] + [("Set-Cookie", c) for c in self.cookies]
        self.reply(code, json.dumps(obj, ensure_ascii=False), "application/json; charset=utf-8", headers)

    def route(self, method):
        self.cookies = []
        try:
            path, _, query = self.path.partition("?")
            if path == self.sync_path:
                return passive_sync.handle(self) if method == "POST" else self.not_found()
            if method == "GET" and re.fullmatch("/sub/[0-9a-f]{64}", path):
                fmt = parse_qs(query).get("format", ["v2ray"])
                if len(fmt) != 1 or fmt[0] not in ("clash", "v2ray"):
                    return self.not_found()
                conn = database.db()
                try:
                    conn.execute("BEGIN")
                    result = subscriptions.export(conn, path.rsplit("/", 1)[1], fmt[0])
                finally:
                    conn.close()
                if result is None:
                    return self.not_found()
                return self.reply(
                    200,
                    result[0],
                    result[1],
                    [("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff")],
                )
            if path == self.panel_path and method == "GET":
                return self.reply(302, "", headers=[("Location", self.panel_path + "/")])
            prefix = self.panel_path + "/"
            if path.startswith(prefix):
                sub = path[len(prefix) :]
                if sub.startswith("api/"):
                    return self.api(method, sub[4:], parse_qs(query))
                if method == "GET":
                    return self.static(sub or "index.html")
            self.not_found()
        except Exception:
            # Unexpected failures keep the neutral 404 for scanners, but leave a traceback.
            # The sync path, panel path and subscription tokens are secrets and stay out of the log.
            path = self.path.partition("?")[0]
            where = ("sync" if path == self.sync_path else "subscription" if path.startswith("/sub/") else
                     "panel " + path[len(self.panel_path):] if path.startswith(self.panel_path + "/") else "other")
            logging.exception("%s %s failed", method, where)
            try:
                self.not_found()
            except Exception:
                pass

    def source_ip(self):
        """真实来源 IP。直连来源为本机或内网（反向代理、Docker 网桥）时才信任 X-Forwarded-For，
        公网客户端直连时自带的该请求头会被忽略，无法伪造。"""
        return source_address(self.peer, self.headers.get("X-Forwarded-For"))

    def static(self, name):
        found = static_files.response(name, self.headers.get("Accept-Encoding", ""))
        if found is None:
            return self.not_found()
        data, ctype, headers = found
        self.reply(200, data, ctype, headers)

    def api(self, method, route, query):
        conn = database.db()
        try:
            if method != "GET" and (not self.headers.get("Content-Type", "").startswith("application/json")):
                return self.send_json(400, {"error": "请求格式错误"})
            limit = 1024 * 1024 if route == "topology-preview" or route == "topologies" or re.fullmatch(r"topologies/\d+", route) else settings.MAX_API_BODY
            body = self.read_json(limit) if method != "GET" else {}
            if route == "login" and method == "POST":
                return authentication.api_login(self, conn, body)
            target = re.fullmatch(r"targets(?:/([0-9]{1,19}))?", route)
            if target and ((method == "POST" and not target[1]) or (method == "PATCH" and target[1])):
                conn.execute("BEGIN")
                with conn:
                    caller = authentication.auth(self, conn)
                    hosts = self.resources.target_lookup(conn, body, int(target[1]) if target[1] else None,
                                                         caller.account_id) if caller and not caller.admin else None
                if hosts is not None:
                    # DNS may block. Resolve outside the SQLite write transaction and
                    # check the actual saved endpoints against this result again.
                    self.resources.resolved_targets = target_addresses.resolve_hosts(hosts)
            # Authorization and writes share one transaction with grants and revocation.
            conn.execute("BEGIN" if method == "GET" else "BEGIN IMMEDIATE")
            with conn:
                session = authentication.auth(self, conn)
                if not session:
                    return self.send_json(401, {"error": "未登录"})
                if route == "logout" and method == "POST":
                    conn.execute("DELETE FROM sessions WHERE token_hash=?", (session.token_hash,))
                    self.cookies.append(authentication.session_cookie(self, "", 0))
                    return self.send_json(200, {})
                if route == "me" and method == "GET":
                    result = dict(username=session.username, version=settings.VERSION,
                                  must_change=session.must_change, admin=session.admin,
                                  **accounts.term(conn, session.account_id))
                elif route == "account" and method == "POST":
                    return authentication.api_account(self, conn, body, session)
                else:
                    if session.must_change:
                        return self.send_json(403, {"error": "请先修改默认账号和密码", "must_change": True})
                    result = self.panel(conn, method, route, query, body, session)
            authentication.renew(self, conn, session)
            self.send_json(200, result)
        except errors.UserError as e:
            self.send_json(e.status, {"error": str(e), "field": e.field})
        finally:
            conn.close()

    @staticmethod
    def require_admin(session):
        if not session.admin:
            raise errors.UserError("仅管理员可操作", status=403)

    def panel(self, conn, method, route, query, body, session):
        for pattern, methods in ROUTES:
            match = pattern.fullmatch(route)
            if match:
                break
        else:
            raise errors.UserError("接口不存在", status=404)
        name = methods.get(method)
        if name is None:
            raise errors.UserError("接口不存在", status=404)
        args = []
        for value in match.groups():
            if value.isdigit():
                if len(value) > 19 or int(value) >= 2**63:
                    raise errors.UserError("无效的对象 ID", status=404)
                value = int(value)
            args.append(value)
        if not session.admin and name not in CHILD_ALLOWED:
            self.require_admin(session)
        self.resources.account_id = session.account_id
        self.resources.query = query
        if name == "login_as_child":
            return authentication.login_as_child(self, session, conn, body, *args)
        return getattr(self.resources, name)(conn, body, *args)

    def body_length(self, limit):
        lengths = self.headers.get_all("Content-Length", [])
        value = lengths[0].strip() if lengths else "0"
        try:
            if (
                len(lengths) > 1
                or self.headers.get("Transfer-Encoding") is not None
                or (not re.fullmatch("[0-9]+", value))
            ):
                raise ValueError
            length = int(value)
        except ValueError:
            raise errors.UserError("请求格式错误")
        if length > limit:
            raise errors.UserError("请求过大")
        return length

    def read_json(self, limit=settings.MAX_API_BODY):
        length = self.body_length(limit)
        if length == 0:
            return {}
        try:
            body = json.loads(self.rfile.read(length))
        except ValueError:
            raise errors.UserError("请求格式错误")
        if not isinstance(body, dict):
            raise errors.UserError("请求格式错误")
        return body


def _routes(table):
    return [(re.compile(pattern.replace("{id}", "([0-9]+)")), methods) for pattern, methods in table]


# Panel API under {panel}/api/: path -> {method: Resources method}. One table for routing
# and permissions: sub-accounts may call only CHILD_ALLOWED, everything else is admin-only.
ROUTES = _routes([
    ("accounts", {"GET": "api_accounts", "POST": "api_account_save"}),
    ("accounts/{id}", {"PATCH": "api_account_save", "DELETE": "api_account_delete"}),
    ("accounts/{id}/login", {"POST": "login_as_child"}),
    ("nodes", {"GET": "api_nodes", "POST": "api_node_add"}),
    ("nodes/{id}", {"GET": "api_node_get", "PATCH": "api_node_edit", "DELETE": "api_node_del"}),
    ("nodes/{id}/removal", {"GET": "api_node_removal", "POST": "api_node_force_delete"}),
    ("nodes/{id}/rekey", {"POST": "api_node_rekey"}),
    ("nodes/{id}/sync", {"POST": "api_node_sync"}),
    ("nodes/{id}/tunnel", {"POST": "api_node_tunnel_save", "DELETE": "api_node_tunnel_delete"}),
    ("nodes/{id}/tunnel/rotate", {"POST": "api_node_tunnel_rotate"}),
    ("configs", {"GET": "api_configs"}),
    ("configs/order", {"POST": "api_config_order"}),
    ("configs/{id}/name", {"PATCH": "api_config_rename"}),
    ("external-config-preview", {"POST": "api_external_preview"}),
    ("external-configs", {"POST": "api_external_save"}),
    ("external-configs/{id}", {"PATCH": "api_external_save", "DELETE": "api_external_delete"}),
    ("topologies", {"GET": "api_topologies", "POST": "api_topology_save"}),
    ("topologies/{id}", {"GET": "api_topology_get", "POST": "api_topology_save", "DELETE": "api_topology_delete"}),
    ("topologies/{id}/action", {"POST": "api_topology_action"}),
    ("topologies/{id}/failover-preview", {"GET": "api_failover_preview"}),
    ("topology-preview", {"POST": "api_topology_preview"}),
    ("targets", {"GET": "api_targets", "POST": "api_target_save"}),
    ("targets/{id}", {"PATCH": "api_target_save", "DELETE": "api_target_del"}),
    ("subscriptions", {"GET": "api_subscriptions", "POST": "api_subscription_save"}),
    ("subscriptions/{id}", {"PATCH": "api_subscription_save", "DELETE": "api_subscription_delete"}),
    ("(" + "|".join(settings.KINDS) + ")/order", {"POST": "api_order"}),
    ("groups", {"POST": "api_group_add"}),
    ("groups/{id}", {"PATCH": "api_group_edit", "DELETE": "api_group_del"}),
    ("tags", {"GET": "api_tags", "POST": "api_tag_save"}),
    ("tags/order", {"POST": "api_tag_order"}),
    ("tags/{id}", {"PATCH": "api_tag_save", "DELETE": "api_tag_delete"}),
    ("settings", {"GET": "api_settings", "PATCH": "api_settings_save"}),
])

CHILD_ALLOWED = {
    "api_nodes", "api_node_get", "api_tags", "api_configs", "api_config_rename", "api_config_order",
    "api_external_preview", "api_external_save", "api_external_delete",
    "api_topologies", "api_topology_get", "api_topology_preview", "api_topology_save",
    "api_topology_delete", "api_topology_action", "api_failover_preview",
    "api_targets", "api_target_save", "api_target_del",
    "api_subscriptions", "api_subscription_save", "api_subscription_delete",
    "api_order", "api_group_add", "api_group_edit", "api_group_del",
}
