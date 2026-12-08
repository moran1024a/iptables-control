"""One-off TCP latency test along a configuration's installed path (the admin "诊断").

Every node on the path opens TCP connections to the next hop of its own forwarding
rule. The connection is forwarded all the way to the target, so each node measures
its remaining latency and neighbouring values give each segment. Active agents use
their existing one-shot probe. Passive agents are woken with a single-use token and
answer without synchronizing configuration. Nothing is stored.
"""

import asyncio
import json
import math
import secrets
import statistics
import threading
import time

import agent_v3
import configurations
import errors
import execution
import tunnels
import wake

SAMPLES = 3
# An active agent runs at most two probes at once and silently drops more, so a
# diagnosis keeps one in flight. A dropped probe is given up after this long.
PROBE_TIMEOUT = 7
DEADLINE = 15  # seconds for the whole diagnosis
RESEND = (0, 3, 6)  # wake-up packets until the passive node answers
PASSIVE_SINCE = "0.7.0-rc.4"
MAX_RTT = 4000
# Allowed disagreement between neighbouring measurements: 1 ms or 5% of the whole path.
SLACK_MS, SLACK_SHARE = 1.0, 0.05

# Passive diagnoses in flight, keyed by wake token. The sync handler runs in a
# worker thread and answers them; the event loop awaits their futures.
_lock = threading.Lock()
_passive = {}
# Running diagnoses by (topology, configuration). Closing the dialog does not stop
# one on the server, so asking again joins it instead of probing twice.
_running = {}


def plan(c, ident, configuration):
    link = configurations.get_topology(c, ident)
    if link["deleted"]:
        raise errors.UserError("链路正在删除", status=409)
    if link["suspended"]:
        raise errors.UserError("链路已停用", status=409)
    config = next((m for m in configurations.members(c, ident)
                   if m["id"] == configuration and not m["deleted"]), None)
    if config is None:
        raise errors.UserError("请选择此链路中的配置", "configuration", status=404)
    if config["state"] != "active" or not config["applied"]:
        raise errors.UserError("配置尚未生效，暂时无法诊断", status=409)
    applied = json.loads(config["applied"])
    current = applied["plan"]
    rules = applied["rules"]
    nodes = {n["id"]: dict(n) for n in c.execute("SELECT * FROM nodes")}
    by = {v["id"]: v for v in current["graph"]["vertices"]}
    expected = [current["entry"]] + [by[i]["node_id"] for i in current["graph_path"][1:-1]
                                     if by[i]["kind"] == "node"]
    if not rules or [r["node_id"] for r in rules] != expected:
        raise errors.UserError("配置尚未生效，暂时无法诊断", status=409)
    target = execution.applied_target(c, config)
    explicit = bool(current.get("routing"))
    hops = []
    for rule in rules:
        n = nodes.get(rule["node_id"])
        hop = dict(node_id=rule["node_id"], name=n["name"] if n else "已删除的节点",
                   mode=n["desired_mode"] if n else "active", samples=[], error="", method=None)
        hops.append(hop)
        source_route = tunnels.rule_source_route(c, rule)
        if not n or n["deleting"]:
            hop["error"] = "节点已删除"
        elif n["desired_mode"] == "active":
            if n["installed_agent"] != "active" or n["manual_required"]:
                hop["error"] = "节点尚未完成主动 Agent 同步"
            elif "network_quality_tcp" not in (agent_v3.node_capabilities(n) or ()):
                hop["error"] = "请升级主动 Agent"
            else:
                probe = dict(type="quality_probe", protocol="tcp-connect-v1", host=rule["host"],
                             port=rule["tport"], rule_id=rule["id"], key="")
                # A tunnel's egress is its own setting, not the link's routing.
                if (explicit or rule.get("kind") == "tunnel") and source_route:
                    probe["source_route"] = source_route
                hop["method"] = ("active", probe)
        elif n["installed_agent"] != "passive" or n["manual_required"]:
            hop["error"] = "节点尚未完成被动 Agent 同步"
        elif agent_v3.newer(PASSIVE_SINCE, n["agent"] or "0.0.0"):
            hop["error"] = "被动 Agent 需更新到 0.7.0"
        elif not wake.eligible(n):
            hop["error"] = "未开启远程唤醒"
        elif source_route:
            hop["error"] = "指定出口的被动节点暂不支持诊断"
        else:
            hop["method"] = ("passive", dict(rule_id=rule["id"], host=n["addr"],
                                             port=n["wake_port"], key=n["key"]))
    return dict(configuration=config["id"], name=config["name"], hops=hops,
                target=dict(name=target["name"] if target and target.get("name") else "目标"))


def valid_rtt(value):
    return type(value) in (int, float) and math.isfinite(value) and 0 <= value <= MAX_RTT


async def measure_active(hub, hop, probe, deadline):
    loop = asyncio.get_running_loop()
    nid = hop["node_id"]
    failures = []
    for _ in range(SAMPLES):
        remaining = deadline - loop.time()
        session = hub.sessions.get(nid)
        if not session or session.get("paused"):
            failures.append("主动 Agent 未连接")
            break
        if remaining <= 0:
            failures.append("探测结果未返回")
            break
        op = secrets.token_hex(16)
        future = loop.create_future()
        hub.diagnostics[nid, op] = (session["id"], future)
        try:
            await asyncio.wait_for(session["send"](dict(probe, id=op)), 2)
            data = await asyncio.wait_for(future, min(PROBE_TIMEOUT, remaining))
        except asyncio.TimeoutError:
            failures.append("探测结果未返回")
            continue
        except ConnectionError:
            failures.append("主动 Agent 连接已断开")
            continue
        finally:
            hub.diagnostics.pop((nid, op), None)
            if future.done() and not future.cancelled():
                future.exception()  # A disconnect may fail it while the send was still waiting.
        if data.get("status") == "ok" and valid_rtt(data.get("rtt")):
            hop["samples"].append(float(data["rtt"]))
        else:
            failures.append(str(data.get("error") or ("TCP 建连超时" if data.get("status") == "timeout"
                                                     else "TCP 建连失败"))[:200])
    if not hop["samples"]:
        hop["error"] = failures[0] if failures else "TCP 建连失败"


async def measure_passive(hub, hop, target, deadline):
    loop = asyncio.get_running_loop()
    token = secrets.token_hex(16)
    job = dict(node_id=hop["node_id"], rule_id=target["rule_id"], loop=loop,
               future=loop.create_future(), seen=False)
    with _lock:
        _passive[token] = job
    failure = ""

    async def wake_up():
        nonlocal failure
        start = loop.time()
        for at in RESEND:
            await asyncio.sleep(max(0, start + at - loop.time()))
            if job["seen"] or job["future"].done():
                return
            try:
                await wake.send_packet(target["host"], target["port"], wake.packet(target["key"], token))
                failure = ""
            except (OSError, asyncio.TimeoutError) as exc:
                failure = "唤醒发送失败：" + str(exc)[:160]

    sender = asyncio.create_task(wake_up())
    try:
        result = await asyncio.wait_for(job["future"], max(0.1, deadline - loop.time()))
    except asyncio.TimeoutError:
        hop["error"] = failure or ("节点未返回结果" if job["seen"] else "唤醒未响应")
        return
    finally:
        sender.cancel()
        with _lock:
            _passive.pop(token, None)
    hop["samples"] = result["samples"]
    if not hop["samples"]:
        hop["error"] = result["error"] or "TCP 建连失败"


def passive_request(node, fields):
    """Answer a passive node woken for a diagnosis; None when the request is not one."""
    if fields.get("source") != "wake" or fields.get("agent_kind") != "passive":
        return None
    token = fields.get("wake_id", "")
    with _lock:
        job = _passive.get(token)
        if not job or job["node_id"] != node["id"]:
            return None
        if fields.get("phase") != "diagnose":
            job["seen"] = True
            return f"proto=2\naction=diagnose\nrule={job['rule_id']}\n"
        _passive.pop(token)
    samples = []
    for text in fields.get("samples", "").split(",")[:SAMPLES]:
        try:
            value = float(text)
        except ValueError:
            continue
        if valid_rtt(value):
            samples.append(value)
    result = dict(samples=samples, error=fields.get("error", "")[:200])
    job["loop"].call_soon_threadsafe(_deliver, job["future"], result)
    return "proto=2\nresult=ok\n"


def _deliver(future, result):
    if not future.done():
        future.set_result(result)


def summarize(planned):
    nodes = []
    for hop in planned["hops"]:
        rtt = round(statistics.median(hop["samples"]), 3) if hop["samples"] else None
        nodes.append(dict(node_id=hop["node_id"], name=hop["name"], mode=hop["mode"], rtt=rtt,
                          error="" if rtt is not None else hop["error"] or "TCP 建连失败"))

    def failed(node):
        return dict(rtt=None, error=f"{node['name']} 测量失败：{node['error']}")

    segments = []
    total_rtt = nodes[0]["rtt"]
    for i, node in enumerate(nodes):
        after = nodes[i + 1] if i + 1 < len(nodes) else None
        if node["rtt"] is None:
            segments.append(failed(node))
        elif after is not None and after["rtt"] is None:
            segments.append(failed(after))
        else:
            # Separate medians jitter: a small inconsistency is clamped, a larger one cannot be split.
            rtt = node["rtt"] - (after["rtt"] if after else 0)
            limit = total_rtt if total_rtt is not None else node["rtt"]
            slack = max(SLACK_MS, SLACK_SHARE * limit)
            if -slack <= rtt <= limit + slack:
                segments.append(dict(rtt=round(min(max(rtt, 0.0), limit), 3), error=""))
            else:
                segments.append(dict(rtt=None, error="测量结果波动，无法估算此段延迟"))
    total = dict(rtt=total_rtt, error="") if total_rtt is not None else failed(nodes[0])
    return dict(configuration=planned["configuration"], name=planned["name"], at=int(time.time()),
                nodes=nodes, target=planned["target"], segments=segments, total=total)


async def run(hub, ident, configuration):
    key = (ident, configuration)
    task = _running.get(key)
    if task is None or task.done():
        task = _running[key] = asyncio.ensure_future(diagnose(hub, ident, configuration))
        task.add_done_callback(lambda done: _finished(key, done))
    # A caller that goes away must not cancel the diagnosis others may be waiting on.
    return await asyncio.shield(task)


def _finished(key, task):
    if _running.get(key) is task:
        del _running[key]
    if not task.cancelled():
        task.exception()  # Retrieved here as well, in case every caller has gone.


async def diagnose(hub, ident, configuration):
    planned = await hub.database(lambda c: plan(c, ident, configuration), readonly=True)
    deadline = asyncio.get_running_loop().time() + DEADLINE
    work = []
    for hop in planned["hops"]:
        if hop["method"]:
            kind, target = hop["method"]
            work.append(measure_active(hub, hop, target, deadline) if kind == "active"
                        else measure_passive(hub, hop, target, deadline))
    await asyncio.gather(*work)
    return summarize(planned)
