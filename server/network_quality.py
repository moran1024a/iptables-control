from itertools import chain
import json
import math
import time
import database
import errors
import link_quality
import node_visibility
import probe_store
import agent_v3

INTERVAL = 10
RETENTION = 7 * 86400
HISTORY_STEPS = {900: 10, 3600: 60, 86400: 300, RETENTION: 1800}
CACHE_POINTS = 24000  # Bound memory even when outages split every bucket.
PORT = 33445
PROTOCOLS = ("udp-echo-v1", "icmp-echo-v1")


def paths(conn):
    result = {}
    for r in conn.execute("SELECT id,graph FROM topologies WHERE deleted=0 AND suspended=0"):
        result["topologies", r["id"]] = list(
            dict.fromkeys(
                v["node_id"] for v in json.loads(r["graph"])["vertices"] if v.get("node_id")
            )
        )
    return result


def ensure_pair(conn, nodes, a, b, protocol="udp-echo-v1"):
    key = (
        a,
        b,
        nodes[a]["addr"],
        nodes[b]["addr"],
        nodes[b]["quality_port"] if protocol == "udp-echo-v1" else 0,
        protocol,
    )
    conn.execute(
        "INSERT OR IGNORE INTO quality_pairs(source,target,source_addr,target_addr,port,protocol) VALUES (?,?,?,?,?,?)",
        key,
    )
    return dict(
        conn.execute(
            "SELECT * FROM quality_pairs WHERE source=? AND target=? AND source_addr=? AND target_addr=? AND port=? AND protocol=?",
            key,
        ).fetchone()
    )


def stopped(nodes, pair):
    for nid in (pair["source"], pair["target"]):
        n = nodes.get(nid)
        if not n or n["deleting"]:
            return ("stopped", "节点已删除或正在删除")
        if (
            n["desired_mode"] != "active"
            or n["installed_agent"] == "passive"
            or n["manual_required"]
        ):
            return ("stopped", "仅已确认的主动节点参与探测")
        if n["installed_agent"] != "active" or "network_quality" not in (agent_v3.node_capabilities(n) or ()):
            return ("unsupported", "请升级两端主动 Agent")
        if not n["quality_port"]:
            return ("disabled", "节点已关闭质量探测")
    if pair["protocol"] == "icmp-echo-v1" and "network_quality_icmp" not in (agent_v3.node_capabilities(nodes[pair["source"]]) or ()):
        return ("unsupported", "请升级发起节点的主动 Agent 以支持 ICMP")
    return None


def continuous(a, b):
    return (a["status"] == b["status"] == "ok"
            and a.get("resolved_ip", "") == b.get("resolved_ip", "")
            and consecutive(a, b))


def consecutive(a, b):
    if a.get("path_key") != b.get("path_key"):
        return False
    if a.get("epoch") or b.get("epoch"):
        return bool(a.get("epoch") == b.get("epoch") and b.get("previous_slot") == a["slot"])
    return 0 < b["slot"] - a["slot"] <= INTERVAL * 2


def aggregate(rows):
    good = [r["rtt"] for r in rows if r["status"] == "ok" and r["rtt"] is not None]
    lost = sum((r["status"] == "timeout" for r in rows))
    sent = len(good) + lost
    changes = [abs(b["rtt"] - a["rtt"]) for a, b in zip(rows, rows[1:]) if continuous(a, b)]
    ordered = sorted(good)
    return dict(
        samples=sent,
        lost=lost,
        loss=lost * 100 / sent if sent else None,
        mean=sum(good) / len(good) if good else None,
        peak=max(good) if good else None,
        p95=ordered[math.ceil(len(ordered) * 0.95) - 1] if ordered else None,
        jitter=sum(changes) / len(changes) if changes else None,
    )


def history(conn, pair_id, seconds, now):
    pair = conn.execute("SELECT * FROM quality_pairs WHERE id=?", (pair_id,)).fetchone()
    rows = probe_store.pair_rows(conn, pair, now - max(seconds, 300) - 300) if pair else []
    return summarize_sorted(rows, seconds, now)


def summarize(rows, seconds, now):
    ordered = sorted((r for r in rows if r["slot"] <= now), key=lambda r: r["slot"])
    return summarize_sorted(ordered, seconds, now)


def link_history(c, monitor, spec, seconds, now):
    """Reuse closed buckets. The moving left edge and the last five minutes are always fresh."""
    step = HISTORY_STEPS[seconds]
    start = now - seconds

    def read(lo, hi):
        return probe_store.link_rows(c, spec, lo, hi, bucket=step)

    key = (spec["topology_id"], spec["section"], spec["protocol"], seconds)
    cache = monitor.history_cache
    closed = {}
    if seconds >= 86400:
        lower = (start // step + 1) * step
        upper = (now - 300) // step * step
        _, old = cache.pop(key, (0, {}))
        closed = {t: data for t, data in old.items() if lower <= t < upper}
    if closed:
        rows = chain(read(start, min(closed) - 1), read(max(closed) + step, now))
    else:
        rows = read(start, now)
    history = summarize_sorted(rows, seconds, now, closed, spec["path_key"])
    if seconds >= 86400:
        cache[key] = sum(len(points) for points, _, _ in closed.values()), closed
        while sum(size for size, _ in cache.values()) > CACHE_POINTS:
            cache.popitem(last=False)
    return history


def isolated_timeout(samples, index):
    if index <= 0 or index + 1 >= len(samples):
        return False
    before, lost, after = samples[index - 1:index + 2]
    return (lost["status"] == "timeout" and before["status"] == after["status"] == "ok"
            and before["resolved_ip"] == after["resolved_ip"]
            and consecutive(before, lost) and consecutive(lost, after))


def bucket_points(samples, slot, step, start):
    groups, group = [], []
    weekly = step == HISTORY_STEPS[RETENTION]
    for i, row in enumerate(samples):
        if group and not continuous(group[-1], row):
            # One lost probe inside a continuous run is visible in the loss marker
            # and totals. Never bridge a real outage, a route change or a restart.
            j = i if row["status"] == "timeout" else i - 1
            if not (weekly and isolated_timeout(samples, j)):
                groups.append(group)
                group = []
        group.append(row)
    groups.append(group)
    collapsed = len(groups) > (4 if weekly else 16)
    for batch in ([samples] if collapsed else groups):
        failures = [r for r in batch if r["status"] != "ok"]
        state = (failures or batch)[-1] if batch else None
        endpoints = {(r.get("path_key"), r["resolved_ip"]) for r in batch if r["status"] == "ok"}
        last = batch[-1] if batch else None
        last_slot = last.get("last_slot", last["slot"]) if last else None
        yield dict(
            time=batch[0]["slot"] if batch else max(start, slot),
            end=last_slot + INTERVAL * 2 if last else slot + step,
            **aggregate(batch),
            status=state["status"] if state else "missing",
            error=state["error"] if state else "",
            failures=sum(r.get("count", 1) for r in failures),
            resolved_ip=next((r["resolved_ip"] for r in reversed(batch) if r["resolved_ip"]), ""),
            first_slot=batch[0]["slot"] if batch else None, last_slot=last_slot,
            gap=collapsed or bool(failures and len(failures) == len(batch)),
            endpoint_change=len(endpoints) > 1, connect=False,
            path_key=last.get("path_key") if last else None,
            path_label=last.get("path_label", "") if last else "",
            interval=last["slot"] - last["previous_slot"] if last and last.get("previous_slot") is not None else None,
        )


def summarize_sorted(rows, seconds, now, closed=None, current_path=None):
    step, start = HISTORY_STEPS[seconds], now - seconds
    points, recent = [], []
    latest = previous_sample = previous = None
    rows = iter(rows)
    row = next(rows, None)
    while row and row["slot"] < start:
        latest, row = row, next(rows, None)
    for slot in range(start // step * step, now // step * step + 1, step):
        if closed is not None and slot in closed:
            bucket, first, last = closed[slot]
        else:
            samples = []
            while row and row["slot"] < slot + step and row["slot"] <= now:
                if row["slot"] >= now - 300 and (current_path is None or row.get("path_key") == current_path):
                    recent.append(row)
                samples.append(row)
                row = next(rows, None)
            bucket = list(bucket_points(samples, slot, step, start))
            first, last = (samples[0], samples[-1]) if samples else (None, None)
            if closed is not None and seconds >= 86400 and start < slot and slot + step <= now - 300:
                closed[slot] = bucket, first, last
        for index, point in enumerate(bucket):
            # Copies isolate cached aggregates from clipping and sub-account redaction.
            point = dict(point, end=min(point["end"], now + 1))
            if point["first_slot"] is not None:
                if not index and previous_sample:
                    point["connect"] = continuous(previous_sample, first)
                if previous is not None:
                    previous["end"] = min(previous["end"], point["time"])
                previous = point
            points.append(point)
        if last:
            previous_sample = latest = last
    if latest:
        latest = dict(latest, slot=latest.get("last_slot", latest["slot"]))
    return dict(points=points, step=step, summary=aggregate(recent), latest=latest)


async def view(monitor, body, authorize=None):
    scope, ident = (body.get("scope"), body.get("id"))
    seconds = body.get("range", 900)
    if (
        scope != "topologies"
        or type(ident) is not int
        or not 0 < ident < 2**63
        or type(seconds) is not int
        or (seconds not in HISTORY_STEPS)
    ):
        raise errors.UserError("无效的链路或时间范围")
    now = int(time.time())
    if scope == "topologies" and "source" not in body and ("target" not in body):
        return await link_quality.view(monitor, body, now, authorize)

    def read(conn):
        visible = authorize(conn, ident) if authorize else None
        ids = paths(conn).get((scope, ident))
        if ids is None:
            raise errors.UserError("链路不存在", status=404)
        nodes = {r["id"]: dict(r) for r in conn.execute(database.ordered("nodes"))}
        ids = list(dict.fromkeys(ids))
        options = [
            dict(id=n["id"], name=n["name"], mode=n["desired_mode"])
            for n in nodes.values()
            if n["id"] in ids
        ]
        if len(ids) < 2:
            return dict(nodes=options, pair=None, now=now)
        a, b = (body.get("source", ids[0]), body.get("target", ids[1]))
        if type(a) is not int or type(b) is not int or a not in ids or (b not in ids) or (a == b):
            raise errors.UserError("请选择当前链路内的两个不同节点")
        series = []
        for protocol in PROTOCOLS:
            pair = ensure_pair(conn, nodes, a, b, protocol)
            why = monitor.unavailable(nodes, pair)
            metrics = history(conn, pair["id"], seconds, now)
            if visible is not None:
                metrics = node_visibility.history(metrics)
            if visible is not None and (a not in visible or b not in visible):
                pair = dict(pair, port=0, source_addr="" if a not in visible else pair["source_addr"],
                            target_addr="" if b not in visible else pair["target_addr"])
            series.append(
                dict(
                    protocol=protocol,
                    pair=pair,
                    state=why[0] if why else "collecting",
                    note=("探测异常" if visible is not None and why[0] == "error" else why[1]) if why else "",
                    **metrics,
                )
            )
        return dict(
            nodes=options,
            pair=series[0]["pair"],
            now=now,
            interval=INTERVAL,
            adjacent=(a, b) in set(zip(ids, ids[1:])),
            series=series,
        )

    result = await monitor.hub.database(read)
    if result["pair"]:
        p = result["pair"]
        # Replace, never mutate: database threads may be iterating the current dict.
        monitor.extra = {**monitor.extra, (scope, ident, p["source"], p["target"]): now + 60}
    return result
