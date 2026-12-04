"""Upgrade and behaviour snapshot of real release databases.

Each fixture in tests/fixtures/<release>.sql was written by that release's own code
(accounts, grants, quotas, nodes, links, configurations, subscriptions, traffic and
quality history). The test upgrades it with the current server and compares:

* every table row after the upgrade,
* the panel API as the admin and as a sub-account, subscription output,
* what each node is served over the wire (passive envelope and active WebSocket),

against tests/fixtures/<release>.golden.json, which was produced by 0.6.5 on the same
fixture. Set ICTL_UPDATE_GOLDEN=1 to rewrite the golden files after an intended change.
"""

import asyncio
import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

ROOT = Path(__file__).resolve().parents[1]
import sys  # noqa: E402

sys.path.insert(0, str(ROOT / "server"))
import database  # noqa: E402
import migrations  # noqa: E402
import settings  # noqa: E402
import transport  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures"
RELEASES = ("0.6.3", "0.6.5")
VOLATILE = {"session", "op"}


def load(sql_path, db_path):
    text = sql_path.read_text()
    generated = int(re.search(r"^-- generated_at=(\d+)$", text, re.M)[1])
    c = sqlite3.connect(db_path)
    c.executescript(text)
    c.close()
    return generated


def tables(c):
    out = {}
    names = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    for name in names:
        rows = [list(r) for r in c.execute(f'SELECT * FROM "{name}"')]
        out[name] = sorted(rows, key=lambda r: json.dumps(r, ensure_ascii=False))
    out["user_version"] = c.execute("PRAGMA user_version").fetchone()[0]
    return out


def scrub(value):
    if isinstance(value, dict):
        return {k: "<volatile>" if k in VOLATILE else scrub(v) for k, v in value.items()}
    if isinstance(value, list):
        return [scrub(v) for v in value]
    return value


def derive(key):
    k = bytes.fromhex(key)
    return hmac.new(k, b"ictl-enc", hashlib.sha256).hexdigest(), hmac.new(k, b"ictl-mac", hashlib.sha256).digest()


def openssl(ek, data, decrypt=False):
    args = ["openssl", "enc", "-aes-256-ctr", "-pbkdf2", "-iter", "1", "-md", "sha256", "-pass", "env:ICTL_EK"]
    return subprocess.run(args + (["-d"] if decrypt else []), input=data, stdout=subprocess.PIPE,
                          check=True, env={**os.environ, "ICTL_EK": ek}).stdout


def envelope(key, text):
    """Client side of the passive v2 envelope, written independently of server/security.py."""
    ek, mk = derive(key)
    msg = openssl(ek, text.encode())[8:]
    tag = hmac.new(mk, msg, hashlib.sha256).digest()
    return base64.b64encode(msg + tag).decode(), (ek, mk, tag)


def open_reply(secret, body):
    ek, mk, tag = secret
    raw = base64.b64decode(body)
    msg, mac = raw[:-32], raw[-32:]
    assert hmac.compare_digest(mac, hmac.new(mk, tag + msg, hashlib.sha256).digest())
    return openssl(ek, b"Salted__" + msg, decrypt=True).decode()


async def capture(db_path, now):
    c = database.db()
    snap = {"tables": tables(c)}
    panel, sync = database.setting(c, "panel_path"), database.setting(c, "sync_path")
    with c:
        database.set_setting(c, "must_change", "0")
        c.execute("INSERT INTO sessions(token_hash,expires) VALUES (?,?)",
                  (hashlib.sha256(b"golden-admin").hexdigest(), now + 3600))
        child = c.execute("SELECT id FROM accounts WHERE username='alice'").fetchone()
        if child:
            c.execute("INSERT INTO sessions(token_hash,expires,account_id) VALUES (?,?,?)",
                      (hashlib.sha256(b"golden-child").hexdigest(), now + 3600, child[0]))
    nodes = [dict(r) for r in c.execute("SELECT * FROM nodes ORDER BY id")]
    topologies = [dict(r) for r in c.execute("SELECT * FROM topologies WHERE deleted=0 ORDER BY id")]
    tokens = [r[0] for r in c.execute("SELECT token FROM subscriptions WHERE enabled=1 ORDER BY id")]
    allowed = {r[0] for r in c.execute("SELECT node_id FROM account_nodes WHERE account_id=?", (child[0],))} if child else set()
    own = {r[0] for r in c.execute(
        "SELECT t.id FROM topologies t JOIN item_groups g ON g.id=t.group_id WHERE g.account_id=? AND t.deleted=0",
        (child[0],))} if child else set()
    c.close()

    app = transport.create_app()
    app.on_startup.clear()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        async def call(who, method, path, body=None):
            cookie = {settings.SESSION_COOKIE: "golden-" + who}
            async with client.request(method, panel + "/api/" + path, json=body if method != "GET" else None,
                                      cookies=cookie) as r:
                text = await r.text()
                try:
                    data = json.loads(text)
                except ValueError:
                    data = text
                return [r.status, scrub(data)]

        api = {}
        admin_paths = ["me", "nodes", "targets", "topologies", "configs", "subscriptions", "settings", "tags"]
        admin_paths += [f"nodes/{n['id']}" for n in nodes] + [f"topologies/{t['id']}" for t in topologies]
        if child:
            admin_paths.append("accounts")
        for path in admin_paths:
            api["admin GET " + path] = await call("admin", "GET", path)
        for t in topologies:
            graph = json.loads(t["graph"])
            api[f"admin preview layout {t['id']}"] = await call(
                "admin", "POST", "topology-preview", dict(graph=graph, layout_only=True))
            api[f"admin preview plan {t['id']}"] = await call("admin", "POST", "topology-preview",
                                                              dict(id=t["id"], graph=graph))
        if child:
            child_paths = ["me", "nodes", "targets", "topologies", "configs", "subscriptions", "tags"]
            child_paths += [f"nodes/{n}" for n in sorted(allowed)] + [f"topologies/{t}" for t in sorted(own)]
            child_paths += ["settings", "accounts", f"nodes/{min(n['id'] for n in nodes if n['id'] not in allowed)}"]
            for path in child_paths:
                api["child GET " + path] = await call("child", "GET", path)
        snap["api"] = api

        subs = {}
        for token in tokens:
            for fmt in ("clash", "v2ray"):
                async with client.get(f"/sub/{token}?format={fmt}") as r:
                    subs[f"{tokens.index(token)} {fmt}"] = [r.status, r.headers.get("Content-Type"), await r.text()]
        snap["subscriptions"] = subs

        wire = {}
        for n in nodes:
            if n["desired_mode"] != "active" or n["installed_agent"] != "active":
                continue
            ws = await client.ws_connect(sync + "/v3/ws", headers={"Authorization": "Bearer " + n["key"]})
            await ws.send_json(dict(type="hello", protocol=3, version=settings.COMPONENTS["active_agent"],
                                    auto_update=False, generation=0, hash="", installation_id="i" * 32,
                                    boot_id="b" * 32, capabilities=["nftables", "traffic"]))
            got = []
            while len(got) < 3:
                try:
                    got.append(scrub(await ws.receive_json(timeout=1)))
                except asyncio.TimeoutError:
                    break
            await ws.close()
            wire[f"active {n['id']}"] = got
        for n in nodes:
            fields = dict(t=str(now), proto="2", source="manual", phase="begin", op="0" * 32, agent="0.6.3",
                          mode=n["desired_mode"], state="ok", au="0", v="", generation="0")
            body, secret = envelope(n["key"], "\n".join(f"{k}={v}" for k, v in fields.items()) + "\n")
            async with client.post(sync, data=body) as r:
                text = await r.text()
                wire[f"passive {n['id']}"] = [r.status, open_reply(secret, text) if r.status == 200 else text]
        snap["wire"] = wire
    finally:
        await client.close()
    return snap


class UpgradeSnapshotTests(unittest.IsolatedAsyncioTestCase):
    async def check(self, release):
        with tempfile.TemporaryDirectory() as root:
            db_path = Path(root) / "ictl.db"
            generated = load(FIXTURES / f"{release}.sql", db_path)
            now = generated + 600
            with patch.object(settings, "DB_PATH", str(db_path)), patch("time.time", return_value=float(now)):
                migrations.init_db().close()
                snap = json.loads(json.dumps(await capture(db_path, now), ensure_ascii=False))
        golden = FIXTURES / f"{release}.golden.json"
        if os.environ.get("ICTL_UPDATE_GOLDEN") == "1":
            golden.write_text(json.dumps(snap, ensure_ascii=False, indent=1, sort_keys=True) + "\n")
        expected = json.loads(golden.read_text())
        self.maxDiff = None
        for part in ("tables", "api", "subscriptions", "wire"):
            for key in sorted(set(expected[part]) | set(snap[part])):
                with self.subTest(release=release, part=part, key=key):
                    self.assertEqual(expected[part].get(key), snap[part].get(key))

    async def test_upgrade_from_0_6_3(self):
        await self.check("0.6.3")

    async def test_upgrade_from_0_6_5(self):
        await self.check("0.6.5")


if __name__ == "__main__":
    unittest.main()
