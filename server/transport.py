from aiohttp import web, WSMsgType
import asyncio
import json
import logging
import re
import secrets
import time
import agent_v3
import api
import authentication
import relays
import configurations
import diagnosis
import lifecycle
import database
import errors
import probes
import execution
import failover
import settings
import wake


# After an update notice: time left for the updater to stop the agent, and how
# long an agent that is still running keeps being served before being asked again.
UPDATE_GRACE = 60
UPDATE_RETRY = 600


class Hub:
    def __init__(self):
        self.sessions = {}
        self.queries = {}
        # Path diagnosis probes awaiting their quality_result: (node, op) -> (session id, future).
        self.diagnostics = {}
        self.quality = probes.Monitor(self)
        self.passive_wake = wake.Monitor(self)
        self.execution = execution.Monitor(self, failover.Engine())

    async def database(self, fn, *, readonly=False):

        def run():
            conn = database.db()
            try:
                with conn:
                    conn.execute("BEGIN" if readonly else "BEGIN IMMEDIATE")
                    return fn(conn)
            finally:
                conn.close()

        return await asyncio.to_thread(run)

    async def authenticate(self, request):
        auth = request.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            raise web.HTTPNotFound()
        key = auth[7:]
        row = await self.database(
            lambda c: c.execute("SELECT * FROM nodes WHERE key=?", (key,)).fetchone()
        )
        if row is None:
            raise web.HTTPNotFound()
        return dict(row)

    def notify(self):
        self.execution.event.set()
        self.passive_wake.event.set()
        for session in self.sessions.values():
            session["wake"].set()

    async def query(self, nid, body):
        kind = body.get("kind")
        if kind not in (
            "inventory",
            "ports",
            "port_detail",
            "connections",
            "rules",
            "network",
            "logs",
            "diagnose",
        ):
            raise web.HTTPBadRequest(text="无效查询类型")
        session = self.sessions.get(nid)
        if not session or session.get("paused"):
            return web.json_response({"error": "主动 Agent 未连接"}, status=409)
        if sum((key[0] == nid for key in self.queries)) >= 2:
            return web.json_response({"error": "节点已有查询正在执行"}, status=429)
        op = secrets.token_hex(16)
        future = asyncio.get_running_loop().create_future()
        self.queries[nid, op] = (session["id"], future)
        try:
            await session["send"]({"type": "query", "id": op, "query": body})
            result = await asyncio.wait_for(future, 32 if kind == "diagnose" else 12)
            if (
                kind == "inventory"
                and isinstance(result.get("data"), dict)
                and "interfaces" in result["data"]
            ):
                await self.database(
                    lambda c: agent_v3.save_snapshot(c, nid, "inventory", result["data"])
                )
            return web.json_response(result)
        except asyncio.TimeoutError:
            return web.json_response({"error": "查询超时，请重试"}, status=504)
        except ConnectionResetError:
            return web.json_response({"error": "节点连接已断开"}, status=409)
        except errors.UserError as exc:
            return web.json_response({"error": "节点返回无效采集信息：" + str(exc)}, status=502)
        finally:
            self.queries.pop((nid, op), None)
            if not future.done():
                future.cancel()
            elif not future.cancelled():
                future.exception()

    async def websocket(self, request):
        node = await self.authenticate(request)
        ws = web.WebSocketResponse(heartbeat=10, max_msg_size=1024 * 1024)
        await ws.prepare(request)
        try:
            hello = await asyncio.wait_for(ws.receive_json(), 10)
        except (ValueError, asyncio.TimeoutError, TypeError):
            await ws.close(code=1008)
            return ws
        if not isinstance(hello, dict) or hello.get("type") != "hello" or hello.get("protocol") != 3:
            await ws.close(code=1008)
            return ws
        try:
            capabilities = agent_v3.validate_capabilities(hello.get("capabilities", []))
        except errors.UserError:
            await ws.close(code=1008, message=b"invalid capabilities")
            return ws
        peer = api.source_address(request.remote or "", request.headers.get("X-Forwarded-For"))
        await AgentSession(self, node, ws, hello, capabilities, peer).run()
        return ws


class AgentSession:
    """One active agent connection (protocol 3), from its hello until it closes.

    `state` is the dict other parts of the server see in Hub.sessions (send, paused,
    quality listener ...); a newer connection of the same node replaces it there."""

    def __init__(self, hub, node, ws, hello, capabilities, peer):
        self.hub, self.node, self.nid, self.ws, self.hello = hub, node, node["id"], ws, hello
        self.capabilities = capabilities
        self.lock = asyncio.Lock()
        self.state = {
            "id": secrets.token_hex(16),
            "wake": asyncio.Event(),
            "ws": ws,
            "paused": False,
            "quality_capable": "network_quality" in capabilities,
            "send": self.send,
        }
        self.status = {
            "version": str(hello.get("version", ""))[:40],
            "auto_update": bool(hello.get("auto_update", node["auto_update"])),
            "generation": hello.get("generation", 0),
            "hash": hello.get("hash", ""),
            "source_ip": peer,
            "state": "ok",
        }
        self.inflight = None
        self.relay_revision = None
        self.relay_retry = None
        self.update_sent = None
        self.latest_applied = self.status["generation"] if type(self.status["generation"]) is int else 0

    async def send(self, message):
        async with self.lock:
            await self.ws.send_json({**message, "session": self.state["id"]})

    def current(self):
        return self.hub.sessions.get(self.nid) is self.state

    async def reconcile(self, received=False):
        nid = self.nid
        relay = None

        def prepare(c):
            nonlocal relay
            if not self.current():
                return {"action": "replaced"}
            n = c.execute("SELECT * FROM nodes WHERE id=?", (nid,)).fetchone()
            if n is None or n["key"] != self.node["key"]:
                return {"action": "revoked"}
            if received:
                agent_v3.packet(c, n, status=self.status, observe_only=True)
            if n["desired_mode"] != "active" or n["manual_required"] or n["installed_agent"] != "active":
                return {"action": "pause"}
            if "management_relay" in self.capabilities:
                relay = relays.setup(c, n)
            if self.inflight is not None:
                return {"action": "waiting"}
            if self.status.get("auto_update") and agent_v3.newer(
                settings.COMPONENTS["active_agent"], self.status["version"]
            ):
                # Give a started update time to take over, then keep serving
                # the old agent and ask again later if it is still running.
                elapsed = None if self.update_sent is None else time.monotonic() - self.update_sent
                if elapsed is None or elapsed >= UPDATE_RETRY:
                    return {"action": "update"}
                if elapsed < UPDATE_GRACE:
                    return {"action": "waiting"}
            if "held_ports" in self.status:
                agent_v3.refresh_held_ports(c, n, self.status)
            return agent_v3.packet(c, n, status=self.status, observe=False)

        result = await self.hub.database(prepare)
        revision = relay["revision"] if relay else None
        if revision != self.relay_revision or (self.relay_retry and time.monotonic() >= self.relay_retry):
            self.relay_revision = revision
            self.relay_retry = None
            await self.send({"type": "relay_setup", "relay": relay})
        action = result.get("action")
        if action == "update":
            self.update_sent = time.monotonic()
            await self.send({"type": "update", "version": settings.COMPONENTS["active_agent"]})
        elif action == "apply":
            self.inflight = {k: result[k] for k in ("op", "generation", "hash")}
            self.inflight["deadline"] = time.monotonic() + 600
            await self.send({"type": "config", **result})
        elif action in ("pause", "revoked"):
            self.state["paused"] = True
            await self.send({"type": "quiesce", "reason": action})
        elif action == "blocked":
            await self.send({"type": "blocked", "error": result.get("err", "")})
        elif action == "same":
            await self.send({"type": "ready"})

    def connected(self, c):
        if not self.current():
            return
        c.execute("UPDATE node_relays SET state='pending',error='' WHERE node_id=?", (self.nid,))
        c.execute(
            "UPDATE nodes SET installation_id=?,boot_id=?,capabilities=?,connection_state='connected',"
            "runtime_state='unknown',runtime_error='',runtime_at=0 WHERE id=?",
            (
                str(self.hello.get("installation_id", ""))[:64],
                str(self.hello.get("boot_id", ""))[:64],
                json.dumps(self.capabilities),
                self.nid,
            ),
        )

    def disconnected(self, c):
        # Check again under the database write lock: a replacement
        # may have connected while this cleanup awaited its turn.
        if self.nid in self.hub.sessions:
            return
        c.execute(
            "UPDATE nodes SET connection_state=CASE WHEN connection_state='paused' THEN 'paused' "
            "ELSE 'disconnected' END WHERE id=?",
            (self.nid,),
        )

    async def run(self):
        hub, nid, ws = self.hub, self.nid, self.ws
        old = hub.sessions.get(nid)
        hub.sessions[nid] = self.state
        receive = wake = None
        try:
            if old:
                await old["ws"].close(code=1000, message=b"replaced")
            if not self.current():
                return
            await self.send({"type": "welcome", "heartbeat": 10, "timeout": 30})
            await hub.database(self.connected)
            if not self.current():
                return
            await self.reconcile(received=True)
            receive = asyncio.create_task(ws.receive())
            wake = asyncio.create_task(self.state["wake"].wait())
            while not ws.closed and self.current():
                timeout = max(0, self.inflight["deadline"] - time.monotonic()) if self.inflight else None
                done, _ = await asyncio.wait((receive, wake), timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
                if self.inflight and time.monotonic() >= self.inflight["deadline"]:
                    await ws.close(code=1011, message=b"configuration receipt timeout")
                    break
                if not self.current():
                    break
                if wake in done:
                    self.state["wake"].clear()
                    await self.reconcile()
                    wake = asyncio.create_task(self.state["wake"].wait())
                if receive not in done:
                    continue
                message = receive.result()
                if message.type != WSMsgType.TEXT:
                    break
                data = json.loads(message.data)
                if not isinstance(data, dict) or data.get("session") != self.state["id"]:
                    raise ValueError("invalid session")
                if await self.handle(data) is STOP:
                    break
                receive = asyncio.create_task(ws.receive())
        except (ValueError, TypeError, errors.UserError) as exc:
            if not ws.closed:
                await self.send({"type": "error", "error": str(exc)[:500]})
        except ConnectionResetError:
            pass
        except Exception:
            logging.exception("active agent session for node %s failed", nid)
        finally:
            for task in (receive, wake):
                if task:
                    task.cancel()
            for pending in (hub.queries, hub.diagnostics):
                for (node_id, _), (session_id, future) in list(pending.items()):
                    if node_id == nid and session_id == self.state["id"] and not future.done():
                        future.set_exception(ConnectionResetError("Agent disconnected"))
            if self.current():
                hub.sessions.pop(nid, None)
                await hub.database(self.disconnected)
            await ws.close()

    async def handle(self, data):
        kind = data.get("type")
        if kind == "quiesced":
            await self.hub.database(
                lambda c: c.execute("UPDATE nodes SET connection_state='paused' WHERE id=?", (self.nid,))
            )
            return STOP
        if self.state["paused"]:
            return None
        if kind in ("metrics", "inventory", "ports"):
            await self.hub.database(lambda c: agent_v3.save_snapshot(c, self.nid, kind, data.get("data")))
            if kind == "inventory":
                self.hub.execution.event.set()
            return None
        handler = {
            "heartbeat": self.on_heartbeat,
            "relay_result": self.on_relay_result,
            "status": self.on_status,
            "apply_result": self.on_apply_result,
            "traffic": self.on_traffic,
            "quality_listener": self.on_quality_listener,
            "quality_result": self.on_quality_result,
            "query_result": self.on_query_result,
        }.get(kind)
        if handler:
            await handler(data)
        return None

    async def on_relay_result(self, data):
        def record(c):
            if not self.current() or not self.relay_revision or data.get("revision") != self.relay_revision:
                return
            current = relays.setup(c, self.node)
            if current and current["revision"] == self.relay_revision:
                error = str(data.get("error", ""))[:200]
                self.relay_retry = time.monotonic() + 30 if error else None
                c.execute("UPDATE node_relays SET state=?,error=? WHERE node_id=?",
                          ("error" if error else "ready", error, self.nid))
        await self.hub.database(record)

    async def on_heartbeat(self, data):
        await self.hub.database(lambda c: c.execute(
            "UPDATE nodes SET last_seen=? WHERE id=? AND key=? AND desired_mode='active' AND manual_required=0",
            (int(time.time()), self.nid, self.node["key"]),
        ))
        await self.reconcile()

    async def on_status(self, data):
        # A slow telemetry frame may follow the higher-priority
        # receipt for a newer configuration. Never regress it.
        generation = data.get("generation")
        if type(generation) is int and generation < self.latest_applied:
            return
        self.status.update({
            k: data[k]
            for k in ("generation", "hash", "state", "error", "auto_update", "held_ports", "forwarding", "tunnel")
            if k in data
        })
        await self.reconcile(received=True)
        self.hub.execution.event.set()

    async def on_apply_result(self, data):
        inflight = self.inflight
        if not inflight or any(data.get(k) != inflight[k] for k in ("op", "generation", "hash")):
            await self.send({"type": "apply_ack", "id": data.get("op"), "result": "expired"})
            return

        def ack(c):
            n = c.execute("SELECT * FROM nodes WHERE id=?", (self.nid,)).fetchone()
            return agent_v3.acknowledge(c, n, data) if n else {"result": "deleted"}

        result = await self.hub.database(ack)
        await self.send({"type": "apply_ack", "id": data.get("op"), **result})
        self.inflight = None
        if data.get("ok") and result.get("result") in ("confirmed", "changed", "deleted"):
            self.latest_applied = data["generation"]
        self.hub.execution.event.set()
        if "tunnel" in data and result.get("result") in ("confirmed", "failed"):
            self.status["tunnel"] = data["tunnel"]
        self.status.update(
            generation=data.get("generation", 0),
            hash=data.get("hash", ""),
            state="ok" if data.get("ok") else "error",
            error=data.get("error", ""),
            held_ports=data.get("held_ports", []),
        )
        if result.get("result") == "deleted":
            await self.send({"type": "quiesce", "reason": "deleted"})
            self.state["paused"] = True
        elif result.get("result") != "failed":
            await self.reconcile()

    async def on_traffic(self, data):
        result = await self.hub.database(lambda c: agent_v3.accept_traffic(c, self.nid, data.get("data")))
        await self.send({"type": "traffic_ack", "id": data.get("id"), "data": result})

    async def on_quality_listener(self, data):
        if data.get("id") == self.state.get("quality_setup_id"):
            self.state["quality_listener"] = data

    async def on_quality_result(self, data):
        pending = self.hub.diagnostics.get((self.nid, data.get("id")))
        if pending:
            if pending[0] == self.state["id"] and not pending[1].done():
                pending[1].set_result(data)
            return
        await self.hub.quality.result(self.nid, self.state, data)

    async def on_query_result(self, data):
        pending = self.hub.queries.get((self.nid, data.get("id")))
        if pending and pending[0] == self.state["id"] and not pending[1].done():
            pending[1].set_result(data)


STOP = object()


def create_app():
    conn = database.db()
    try:
        panel_path, sync_path = database.setting(conn, "panel_path"), database.setting(
            conn, "sync_path"
        )
    finally:
        conn.close()
    hub = Hub()
    app = web.Application(client_max_size=1024 * 1024)
    app["hub"] = hub
    prefix = sync_path + "/v3"

    async def asset(request):
        await hub.authenticate(request)
        try:
            # Hashing a binary takes a while: keep it off the event loop.
            path, digest = await asyncio.to_thread(agent_v3.artifact, request.match_info["name"])
        except errors.UserError as exc:
            raise web.HTTPNotFound(text=str(exc)) from exc
        return web.FileResponse(
            path, headers={"X-Content-SHA256": digest, "Cache-Control": "no-store"}
        )

    async def final_traffic(request):
        node = await hub.authenticate(request)
        try:
            data = await request.json()
        except ValueError:
            return web.json_response({"error": "无效的 JSON"}, status=400)
        try:
            result = await hub.database(lambda c: agent_v3.accept_traffic(c, node["id"], data))
        except errors.UserError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        return web.json_response({"ack": result})

    async def panel_session(h):
        session = await hub.database(lambda c: authentication.auth(h, c), readonly=True)
        return session if session and not session.must_change else None

    async def renewed(h, session, response):
        if session and authentication.needs_renewal(session):
            await hub.database(lambda c: authentication.renew(h, c, session))
        for cookie in h.cookies:
            response.headers.add("Set-Cookie", cookie)
        return response

    def json_body(request, body):
        if request.method != "POST" or request.content_type != "application/json":
            raise web.HTTPBadRequest()
        try:
            data = json.loads(body)
        except ValueError as exc:
            raise web.HTTPBadRequest() from exc
        if not isinstance(data, dict):
            raise web.HTTPBadRequest()
        return data

    async def quality(request, h, body):
        """Quality views wait on probes, so they run here instead of in api.Request."""
        if request.method != "POST" or request.content_type != "application/json":
            raise web.HTTPBadRequest()
        if not await panel_session(h):
            return web.json_response({"error": "未登录或需要修改默认密码"}, status=401)
        caller = None

        def authorize(c, ident):
            nonlocal caller
            session = authentication.auth(h, c)
            if not session or session.must_change:
                raise errors.UserError("未登录或需要修改默认密码", status=401)
            database.require_owner(c, "topologies", ident, session.account_id)
            if configurations.get_topology(c, ident)["suspended"]:
                raise errors.UserError("链路已停用", status=409)
            caller = session
            return database.visible_address_nodes(c, session.account_id)

        try:
            query = json_body(request, body)
            result = await hub.quality.view(query, authorize)
            if query.get("range", 900) >= 86400:
                data = await asyncio.to_thread(json.dumps, result, ensure_ascii=False, separators=(",", ":"))
                response = web.Response(text=data, content_type="application/json", zlib_executor_size=65536)
                response.enable_compression()
            else:
                response = web.json_response(result)
        except errors.UserError as exc:
            return web.json_response({"error": str(exc), "field": exc.field}, status=exc.status)
        except (ValueError, TypeError):
            raise web.HTTPBadRequest()
        response.headers["Cache-Control"] = "no-store"
        return await renewed(h, caller, response)

    async def node_query(request, h, body, nid):
        """Diagnostics wait on the agent's reply, so they run here instead of in api.Request."""
        session = await panel_session(h)
        if not session:
            return web.json_response({"error": "未登录或需要修改默认密码"}, status=401)
        if not session.admin:
            return web.json_response({"error": "仅管理员可操作"}, status=403)
        response = await hub.query(nid, json_body(request, body))
        return await renewed(h, session, response)

    async def topology_diagnose(request, h, body, ident):
        """A path diagnosis waits on several nodes, so it runs here instead of in api.Request."""
        session = await panel_session(h)
        if not session:
            return web.json_response({"error": "未登录或需要修改默认密码"}, status=401)
        if not session.admin:
            return web.json_response({"error": "仅管理员可操作"}, status=403)
        configuration = json_body(request, body).get("configuration")
        if type(configuration) is not int:
            return web.json_response({"error": "请选择此链路中的配置", "field": "configuration"}, status=400)
        try:
            response = web.json_response(await diagnosis.run(hub, ident, configuration))
        except errors.UserError as exc:
            return web.json_response({"error": str(exc), "field": exc.field}, status=exc.status)
        response.headers["Cache-Control"] = "no-store"
        return await renewed(h, session, response)

    async def dispatch(request):
        body = await request.read()
        h = api.Request(
            request.method,
            request.raw_path,
            request.headers.items(),
            body,
            request.remote or "",
            panel_path=panel_path,
            sync_path=sync_path,
            failover_engine=hub.execution.failover,
        )
        route = request.path.removeprefix(panel_path + "/api/") if request.path.startswith(panel_path + "/api/") else None
        if route == "quality":
            return await quality(request, h, body)
        query = re.fullmatch(r"nodes/([0-9]{1,19})/query", route or "")
        if query and 0 < int(query[1]) < 2**63:
            return await node_query(request, h, body, int(query[1]))
        diagnose = re.fullmatch(r"topologies/([0-9]{1,19})/diagnose", route or "")
        if diagnose and 0 < int(diagnose[1]) < 2**63:
            return await topology_diagnose(request, h, body, int(diagnose[1]))
        await asyncio.to_thread(h.route, request.method)
        code, data, headers = h.response
        response = web.Response(status=code, body=data)
        for key, value in headers:
            if key == "Set-Cookie":
                response.headers.add(key, value)
            else:
                response.headers[key] = value
        if request.method != "GET" and code < 400:
            hub.notify()
        return response

    async def start(_app):
        hub.quality.task = asyncio.create_task(hub.quality.run())
        hub.passive_wake.task = asyncio.create_task(hub.passive_wake.run())
        hub.execution.task = asyncio.create_task(hub.execution.run())

    async def shutdown(_app):
        if hub.execution.task:
            hub.execution.task.cancel()
            await asyncio.gather(hub.execution.task, return_exceptions=True)
        if hub.passive_wake.task:
            hub.passive_wake.task.cancel()
            await asyncio.gather(hub.passive_wake.task, return_exceptions=True)
        if hub.quality.task:
            hub.quality.task.cancel()
            await asyncio.gather(hub.quality.task, return_exceptions=True)
        await asyncio.gather(
            *(
                x["ws"].close(code=1001, message=b"server shutdown")
                for x in list(hub.sessions.values())
            )
        )

    app.router.add_get(prefix + "/ws", hub.websocket)
    app.router.add_get(prefix + "/artifacts/{name}", asset)
    app.router.add_post(prefix + "/traffic", final_traffic)
    app.router.add_route("*", "/{path:.*}", dispatch)
    app.on_startup.append(start)
    app.on_shutdown.append(shutdown)
    return app


def serve(host, port):
    import threading

    threading.Thread(target=lifecycle.cleanup_loop, daemon=True).start()
    app = create_app()
    web.run_app(app, host=host, port=port, print=None)
