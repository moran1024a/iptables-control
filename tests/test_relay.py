"""Management relay bindings, source authorization and WSS delivery."""
import asyncio
import base64
import hashlib
import hmac
import json
import time
import unittest
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer
from test_server import Fixture
import agent_v3
import api
import database
import errors
import forwarding
import migrations
import relays
import security
import settings
import transport


class RelayTests(Fixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.r = self.node("relay")
        self.p = self.node("client")
        self.ready(self.r)
        self.ready(self.p, mode="passive")
        self.call("api_node_edit", {"relay": {"port": 10008}}, self.r)

    def bind(self, rid):
        self.call("api_node_edit", {"relay_id": rid}, self.p)

    def test_upgrade_nat_rearms_only_expired_migration_once(self):
        r, p = self.r, self.p
        with self.db:
            self.db.execute("UPDATE nodes SET wake_enabled=1,wake_port=9999 WHERE id=?", (p,))
        self.bind(r)
        with self.db:
            self.db.execute("UPDATE wake_jobs SET state='timeout' WHERE node_id=?", (p,))
            self.db.execute("ALTER TABLE node_relays DROP COLUMN bound_ip")
            self.db.execute("ALTER TABLE relay_clients DROP COLUMN detached")
            self.db.execute("UPDATE node_relays SET listen=host,state='error',error='bind failed'")
            self.db.execute("PRAGMA user_version=613")
        self.db.close()
        self.db = migrations.init_db()
        plan = relays.setup(self.db, database.get_node(self.db, r))
        self.assertTrue(plan["auto_listen"])
        self.assertEqual(plan["port"], 10008)
        route = relays.route(self.db, relays.binding(self.db, p))
        self.assertTrue(route.endswith(f"@{plan['listen']}:10008"))
        with self.db:
            relays.record_result(self.db, plan, {"bound_ip": "10.2.0.3"})
            self.assertEqual(relays.listener(self.db, r)["bound_ip"], "10.2.0.3")
            self.assertEqual(self.db.execute("SELECT state FROM wake_jobs").fetchone()[0], "waiting")
            self.db.execute("UPDATE wake_jobs SET state='timeout'")
            relays.record_result(self.db, plan, {"bound_ip": "10.2.0.3"})
            self.assertEqual(self.db.execute("SELECT state FROM wake_jobs").fetchone()[0], "timeout")
        self.assertEqual(relays.route(self.db, relays.binding(self.db, p)), route)
        self.assertEqual(self.call("api_node_get", {}, r)["node"]["relay_clients"][0]["id"], p)

    def test_listen_override_and_order_do_not_change_public_route(self):
        r = self.r
        self.bind(r)
        before = database.get_node(self.db, r)
        addresses = [dict(id="lan", host="10.2.0.3", primary=False),
                     dict(id="main", host=before["addr"], primary=True)]
        self.call("api_node_edit", dict(addresses=addresses, relay=dict(listen="10.2.0.3")), r)
        node = self.call("api_node_get", {}, r)["node"]
        self.assertEqual([a["id"] for a in node["addresses"]], ["lan", "main"])
        self.assertEqual(node["addr"], before["addr"])
        self.assertEqual(database.get_node(self.db, r)["desired_generation"], before["desired_generation"])
        plan = relays.setup(self.db, before)
        self.assertEqual(plan["listen"], "10.2.0.3")
        self.assertFalse(plan["auto_listen"])
        self.assertEqual(node["relay"]["host"], before["addr"])
        with self.assertRaises(errors.UserError):
            self.call("api_node_edit", dict(relay=dict(listen="0.0.0.0")), r)
        with self.db:
            self.assertTrue(relays.record_result(self.db, plan, {"bound_ip": "10.2.0.4"}))
            self.assertFalse(relays.record_result(self.db, plan, {}))
        self.call("api_node_edit", dict(relay=dict(listen="")), r)
        self.assertTrue(relays.setup(self.db, before)["auto_listen"])

    def test_recovery_does_not_wake_manual_confirmed_or_already_waiting_clients(self):
        r, manual = self.r, self.p
        confirmed, waiting = self.node(), self.node()
        self.ready(confirmed, waiting, mode="passive")
        for nid in [confirmed, waiting]:
            self.call("api_node_edit", dict(wake_enabled=True, wake_port=9999, relay_id=r), nid)
        self.bind(r)
        with self.db:
            relays.record_route(self.db, confirmed, r)
            self.db.execute("UPDATE wake_jobs SET state='timeout' WHERE node_id=?", (confirmed,))
            before = list(self.db.execute("SELECT * FROM wake_jobs ORDER BY node_id"))
            plan = relays.setup(self.db, database.get_node(self.db, r))
            relays.record_result(self.db, plan, {"error": "bind failed"})
            relays.record_result(self.db, plan, {"bound_ip": "10.1.0.2"})
            self.assertEqual(list(self.db.execute("SELECT * FROM wake_jobs ORDER BY node_id")), before)
            self.assertFalse(self.db.execute("SELECT 1 FROM wake_jobs WHERE node_id=?", (manual,)).fetchone())

    def test_ports_addresses_and_admin_only(self):
        r = self.r
        node = database.get_node(self.db, r)
        self.assertIn(10008, forwarding.reserved(self.db, r))
        self.assertNotIn("relay", self.h.shared_node(self.db, node, int(time.time()), {}, set()))
        for patch in ({"quality_port": 10008}, {"ports": "10001-10005"}, {"relay": {"port": 99}},
                      {"relay": {"egress": "unknown"}}, {"relay_id": self.p}):
            with self.subTest(patch=patch), self.assertRaises(errors.UserError):
                self.call("api_node_edit", patch, r)
        self.call("api_node_edit", dict(addresses=[
            dict(id="main", host=node["addr"], primary=True),
            dict(id="lan", host="10.12.0.1", local="10.12.0.2")],
            relay=dict(ingress="lan", egress="main")), r)
        plan = relays.setup(self.db, node)
        self.assertFalse(plan["auto_listen"])
        self.assertEqual((plan["source"],plan["listen"],plan["port"]),(node["addr"],"10.12.0.2",10008))
        self.bind(r)
        self.assertEqual(self.call("api_node_get", {}, self.p)["node"]["relay_route"],
                         f"{self.p}:{r}@10.12.0.1:10008")
        with self.assertRaises(errors.UserError):
            self.call("api_node_edit", dict(relay=dict(ingress="main")), r)

    def test_shared_listener_and_migration(self):
        r, p = self.r, self.p
        other = self.node("another")
        self.ready(other, mode="passive")
        self.bind(r)
        client = database.get_node(self.db, p)
        self.call("api_node_edit", {"relay_id":r, "addr":client["addr"]},other)
        setup = relays.setup(self.db,database.get_node(self.db,r))
        self.assertEqual(len(setup["clients"]),2)
        self.assertNotIn(client["key"],json.dumps(setup))
        a,b = setup["clients"]
        self.assertNotEqual(a["secret"],b["secret"])
        self.assertEqual(a["secret"],hmac.new(bytes.fromhex(client["key"]),
                         f"ictl-relay-v1:{p}:{r}".encode(),hashlib.sha256).hexdigest())
        fields = dict(manage="relay-confirm",route=relays.route(self.db,relays.binding(self.db,p)))
        with self.db:
            relays.confirm(self.db,client,fields,r)
        self.bind(None)
        self.call("api_node_edit", {"relay_id":None},other)
        self.assertEqual([x["id"] for x in relays.members(self.db,r)],[p])
        for patch in ({"relay":None},{"relay":{"port":10009}},{"desired_mode":"passive"},{"addr":"192.0.2.239"}):
            with self.assertRaises(errors.UserError):
                self.call("api_node_edit",patch,r)
        with self.assertRaises(errors.UserError):
            self.call("api_node_del",{},r)
        with self.assertRaises(errors.UserError), self.db:
            relays.confirm(self.db,client,fields,r)
        with self.db:
            relays.confirm(self.db,client,dict(manage="relay-confirm",route="direct"),None)
        self.call("api_node_edit",{"relay":None},r)
        self.assertNotIn(10008, forwarding.reserved(self.db,r))
        with self.assertRaises(errors.UserError):
            self.bind(r)

    def test_bootstrap_only_releases_the_previous_relay_on_commit(self):
        self.bind(self.r)
        other = self.node("replacement")
        self.ready(other)
        self.call("api_node_edit", {"relay": {}}, other)
        with self.db:
            relays.record_route(self.db, self.p, self.r)
        self.bind(other)

        def manage(action, **options):
            client = database.get_node(self.db, self.p)
            request = dict(t=str(int(time.time())), manage=action, arch="amd64", target="passive",
                           relay_v="1", asset_ranges="1", **options)
            return agent_v3.fields(agent_v3.manage(self.db, client, request, via=other))

        with patch.object(agent_v3, "artifact", return_value=(None, "a" * 64)), self.db:
            asset = manage("relay-asset")
            self.assertEqual(asset["relay_artifact"], "ictl-relay-linux-amd64")
            self.assertEqual(asset["asset_ranges"], "1")
            info = manage("info")
            self.assertEqual(info["relay_pending"], "1")
            self.assertEqual(manage("relay-test", route=info["relay_route"])["result"], "ok")
            op = manage("prepare")["op"]
            self.assertEqual(relays.binding(self.db, self.p)["applied_id"], self.r)
            self.assertEqual(manage("commit", op=op, agent=settings.VERSION)["result"], "confirmed")
            self.assertEqual(relays.binding(self.db, self.p)["applied_id"], other)
            self.assertEqual(list(relays.members(self.db, self.r)), [])

    def test_authenticated_management_request_checks_both_nodes_and_source(self):
        self.bind(self.r)
        a,p = (database.get_node(self.db,n) for n in (self.r,self.p))
        url = database.setting(self.db,"sync_path")
        ek,mk = security.derive(p["key"])
        data = security.aes(ek,f"t={int(time.time())}\nmanage=relay-confirm\nroute={relays.route(self.db,relays.binding(self.db,self.p))}\n".encode())[8:]
        body = base64.b64encode(data+security.mac(mk,data))
        def submit(key,node,source):
            headers=[("Content-Length",str(len(body))),("Authorization","Bearer "+key),
                     ("X-Ictl-Relay",f"{self.r},{node},{source}")]
            req=api.Request("POST",url,headers,body,"198.51.100.1",sync_path=url)
            req.route("POST")
            return req.response[0]
        self.assertEqual(submit(p["key"],self.p,p["addr"]),404)
        self.assertEqual(submit(a["key"],self.r,p["addr"]),404)
        self.assertEqual(submit(a["key"],self.p,"192.0.2.233"),404)
        self.assertIsNone(relays.binding(self.db,self.p)["applied_id"])
        self.assertEqual(submit(a["key"],self.p,p["addr"]),200)
        self.assertEqual(relays.binding(self.db,self.p)["applied_id"],self.r)
        self.assertEqual(database.get_node(self.db,self.p)["desired_generation"],p["desired_generation"])


class RelayWebsocketTests(Fixture,unittest.IsolatedAsyncioTestCase):
    async def test_live_setup_revoke_and_result(self):
        a,p=self.node("a"),self.node("p")
        self.ready(a)
        self.ready(p,mode="passive")
        self.call("api_node_edit",{"relay":{}},a)
        node=database.get_node(self.db,a)
        app=transport.create_app()
        async with TestClient(TestServer(app)) as client:
            ws=await client.ws_connect(database.setting(self.db,"sync_path")+"/v3/ws",
                                       headers={"Authorization":"Bearer "+node["key"]})
            await ws.send_json(dict(type="hello",protocol=3,version=settings.VERSION,generation=0,hash="",
                                    capabilities=["management_relay"]))
            session=(await ws.receive_json(timeout=3))["session"]

            async def next_setup():
                while True:
                    reply=await ws.receive_json(timeout=3)
                    if reply["type"]=="relay_setup":
                        return reply["relay"]

            first=await next_setup()
            self.assertEqual(first["clients"],[])
            self.call("api_node_edit",{"relay_id":a},p)
            app["hub"].notify()
            changed=await next_setup()
            self.assertEqual(changed["port"],first["port"])
            self.assertEqual(changed["clients"][0]["id"],p)
            await ws.send_json(dict(type="relay_result",session=session,revision=changed["revision"],error="端口冲突"))
            await ws.send_json(dict(type="heartbeat",session=session))
            for _ in range(150):
                if relays.listener(self.db, a)["state"] == "error":
                    break
                await asyncio.sleep(.02)
            self.assertEqual(relays.listener(self.db, a)["error"], "端口冲突")
            self.call("api_node_edit", {"relay": {"listen": "10.1.0.2"}}, a)
            app["hub"].notify()
            corrected = await next_setup()
            self.assertFalse(corrected["auto_listen"])
            await ws.send_json(dict(type="relay_result", session=session, revision=corrected["revision"],
                                    bound_ip="10.1.0.2"))
            await ws.send_json(dict(type="relay_result", session=session, revision=changed["revision"], error="旧回执"))
            for _ in range(150):
                if relays.listener(self.db, a)["state"] == "ready":
                    break
                await asyncio.sleep(.02)
            view = self.call("api_node_get", {}, a)["node"]["relay"]
            self.assertEqual((view["bound_ip"], view["state"], view["host"]), ("10.1.0.2", "ready", node["addr"]))
            self.call("api_node_edit",{"relay_id":None},p)
            self.call("api_node_edit",{"relay":None},a)
            app["hub"].notify()
            self.assertIsNone(await next_setup())
            await ws.close()
