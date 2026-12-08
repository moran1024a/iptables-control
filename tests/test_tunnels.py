"""Xray tunnel entries: settings, link compilation, node snapshots and client links."""

import base64
import json
import unittest

from test_server import Fixture
import database
import errors
import forwarding
import proxy_formats
import tunnels


# A self-signed pair, and a key that belongs to no certificate here.
CERT = (
    "-----BEGIN CERTIFICATE-----\n"
    "MIIBkTCCATegAwIBAgIUDnvgnUjHRJPVCbXHgWkjh0zNw0AwCgYIKoZIzj0EAwIw\n"
    "HTEbMBkGA1UEAwwSb3JpZ2luLmV4YW1wbGUuY29tMCAXDTI2MTIwODE3MzQzOVoY\n"
    "DzIxMjYxMTE0MTczNDM5WjAdMRswGQYDVQQDDBJvcmlnaW4uZXhhbXBsZS5jb20w\n"
    "WTATBgcqhkjOPQIBBggqhkjOPQMBBwNCAASRvmb0l9w8JGvwyFgTi9KciGKvTjHG\n"
    "iDzBFhj9LDklh5j1/bRyS+ailZckf+rXgZgkvc4kSGgQFpKi+ZZNRgZNo1MwUTAd\n"
    "BgNVHQ4EFgQUNEYYMq9J5w/QUQEtf5dICFyHioQwHwYDVR0jBBgwFoAUNEYYMq9J\n"
    "5w/QUQEtf5dICFyHioQwDwYDVR0TAQH/BAUwAwEB/zAKBggqhkjOPQQDAgNIADBF\n"
    "AiEApqAny3Jt6Fc3mjiyv/ymNn6eXo6XVxRaNr3OQ7GTF8ECIGcAoD8T+wRf2tL+\n"
    "z6anLcjUkEHqkd0fdOmr2votrqxM\n"
    "-----END CERTIFICATE-----\n"
)
KEY = (
    "-----BEGIN PRIVATE KEY-----\n"
    "MIGHAgEAMBMGByqGSM49AgEGCCqGSM49AwEHBG0wawIBAQQgGEACdM66LSIizJm4\n"
    "ZW6WSZMoJqVVWZEdJOZ9qpoWDIKhRANCAASRvmb0l9w8JGvwyFgTi9KciGKvTjHG\n"
    "iDzBFhj9LDklh5j1/bRyS+ailZckf+rXgZgkvc4kSGgQFpKi+ZZNRgZN\n"
    "-----END PRIVATE KEY-----\n"
)
OTHER_KEY = (
    "-----BEGIN PRIVATE KEY-----\n"
    "MIGHAgEAMBMGByqGSM49AgEGCCqGSM49AwEHBG0wawIBAQQgDkANcZVlswS7Jc5u\n"
    "lc2DJatC35AsWS2JerCWRejRbqihRANCAARL37YZCdZubp/4IvcdcktTBD5AwFSL\n"
    "zAeVGYoaWknwd+K4L+hwxCVrhDDDqIKaR0Ur9/n25qCjA5x+iIvY7A9B\n"
    "-----END PRIVATE KEY-----\n"
)


def ss_uri(password="secret-1", host="198.51.100.7", port=8388, method="aes-128-gcm"):
    auth = base64.urlsafe_b64encode(f"{method}:{password}".encode()).decode().rstrip("=")
    return f"ss://{auth}@{host}:{port}#upstream"


class TunnelTests(Fixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.a, self.b = self.node("A"), self.node("B")
        self.ready(self.a, self.b)
        self.capable(self.a)

    def capable(self, nid):
        with self.db:
            caps = json.loads(database.get_node(self.db, nid)["capabilities"]) + [tunnels.CAPABILITY]
            self.db.execute("UPDATE nodes SET capabilities=? WHERE id=?", (json.dumps(caps), nid))

    def enable(self, nid=None, **body):
        return self.call("api_node_tunnel_save", body, nid or self.a)

    def running(self, nid=None):
        """The agent reports the spec it runs."""
        nid = nid or self.a
        node = database.get_node(self.db, nid)
        with self.db:
            tunnels.record_status(self.db, nid, dict(state="running", version="26.11.9",
                                                     spec=tunnels.digest(tunnels.node_spec(self.db, node))))

    def ss_target(self, password="secret-1"):
        return self.call("api_target_save", dict(uri=ss_uri(password)))["id"]

    def tunnel_graph(self, target, forward="tunnel"):
        graph = self.graph([self.a, self.b], target)
        graph["vertices"][0]["forward"] = forward
        return graph

    def config(self):
        return dict(self.db.execute("SELECT * FROM configurations").fetchone())

    def entry_rule(self):
        return dict(self.db.execute("SELECT * FROM rules WHERE node_id=?", (self.a,)).fetchone())

    def wire_user(self):
        """The user of the entry's tunnel rule, as the node gets it."""
        line = forwarding.node_rules(self.db, database.get_node(self.db, self.a))[0]
        return json.loads(line.split(" ", 5)[5])["user"]

    def inventory(self, nid, *addresses):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO node_snapshots(node_id,inventory,inventory_at) VALUES (?,?,1)",
                            (nid, json.dumps(dict(interfaces=[dict(name="eth0", addresses=[a + "/24" for a in addresses])]))))

    def test_enable_fills_defaults_and_reserves_the_port(self):
        view = self.enable()
        s = view["settings"]
        self.assertEqual((s["protocol"], s["transport"], s["origin"], s["egress"], s["listen"]),
                         ("vmess", "ws", "http", "@auto", ""))
        self.assertEqual((s["domain"], s["client_port"], s["client_tls"]),
                         (database.get_node(self.db, self.a)["addr"], 443, True))
        self.assertTrue(10000 <= s["port"] <= 10100)
        self.assertRegex(s["path"], r"^/[0-9a-f]{12}$")
        self.assertIn(s["port"], forwarding.reserved(self.db, self.a))
        # The tunnel spec is part of the node's hashed snapshot and bumps its generation.
        node = database.get_node(self.db, self.a)
        self.assertTrue(forwarding.node_rules(self.db, node)[-1].startswith("tunnel {"))
        self.assertNotEqual(node["desired_generation"], node["applied_generation"])
        spec = json.loads(tunnels.node_spec(self.db, node))
        self.assertEqual((spec["port"], spec["tls"], spec["egress"]), (s["port"], None, None))
        self.assertEqual(spec["xray"]["version"], "26.11.9")

    def test_enable_checks_agent_mode_port_range_and_pem(self):
        with self.assertRaisesRegex(errors.UserError, "更新到支持隧道转发"):
            self.enable(self.b)
        with self.assertRaisesRegex(errors.UserError, "端口范围"):
            self.enable(port=443)
        with self.assertRaisesRegex(errors.UserError, "PEM"):
            self.enable(origin="https", cert="pem", cert_pem="x", key_pem="y")
        view = self.enable(port=10050, protocol="trojan", transport="grpc", origin="https",
                           listen="2001:db8::1", domain="cdn.example.com")
        s = view["settings"]
        self.assertEqual((s["port"], s["listen"], s["cert"]), (10050, "2001:db8::1", "self"))
        self.assertRegex(s["path"], r"^[0-9a-f]{12}$")
        self.assertEqual(view["warnings"], ["gRPC 需要 CDN 支持 gRPC 回源"])
        with self.assertRaisesRegex(errors.UserError, "隧道转发端口 10050"):
            self.call("api_node_edit", dict(ports="20000-20100"), self.a)
        with self.assertRaisesRegex(errors.UserError, "停用"):
            self.call("api_node_edit", dict(desired_mode="passive"), self.a)
        # A kernel entry never takes the tunnel's port.
        with self.assertRaisesRegex(errors.UserError, "入口端口不可用"):
            graph = self.graph([self.a], self.target())
            graph["ports"] = {f"v{self.a}/t{graph['vertices'][-1]['target_id']}": 10050}
            self.save(graph)

    def test_pasted_key_is_write_only_and_must_match(self):
        with self.assertRaisesRegex(errors.UserError, "不匹配"):
            self.enable(origin="https", cert="pem", cert_pem=CERT, key_pem=OTHER_KEY)
        view = self.enable(origin="https", cert="pem", cert_pem=CERT, key_pem=KEY)
        self.assertEqual((view["settings"]["key_pem"], view["settings"]["has_key"]), ("", True))
        self.assertIn("连接地址是 IP", " ".join(view["warnings"]))
        view = self.enable(domain="cdn.example.com")
        self.assertTrue(view["settings"]["has_key"])
        self.assertEqual(view["warnings"], [])
        spec = json.loads(tunnels.node_spec(self.db, database.get_node(self.db, self.a)))
        self.assertEqual(spec["tls"], dict(cert=CERT, key=KEY))

    def test_tunnel_entry_waits_for_the_agent_then_carries_one_user(self):
        self.enable(domain="cdn.example.com", protocol="vless")
        self.ack(self.a)
        target = self.ss_target()
        graph = self.tunnel_graph(target)
        self.save(graph)
        plan = json.loads(self.config()["desired"])
        self.assertIsNone(plan["port"])
        self.tick()
        self.assertIn("隧道转发正在部署", self.config()["error"])
        self.running()
        self.settle()
        rule = self.entry_rule()
        self.assertEqual((rule["kind"], rule["port"], rule["route"]), ("tunnel", 0, ""))
        downstream = self.db.execute("SELECT * FROM rules WHERE node_id=?", (self.b,)).fetchone()
        self.assertEqual((rule["tport"], downstream["host"], downstream["tport"]),
                         (downstream["port"], "198.51.100.7", 8388))
        # The stored rule holds the outbound; the node gets it with the user of the current secret.
        outbound = dict(protocol="shadowsocks", settings=dict(method="aes-128-gcm", password="secret-1"))
        self.assertEqual(json.loads(rule["spec"]), dict(outbound=outbound))
        line = forwarding.node_rules(self.db, database.get_node(self.db, self.a))[0]
        user = self.wire_user()
        self.assertEqual(line, f"{rule['id']} tunnel 0 {rule['host']} {rule['tport']} "
                               + tunnels.canonical(dict(outbound=outbound, user=user)))
        # The client link is built from the connection settings and the stable credential.
        view = self.call("api_configs")["configs"][0]
        self.assertTrue(view["tunnel"])
        node = proxy_formats.parse(view["connection"]["uri"])
        self.assertEqual((node["protocol"], node["host"], node["port"], node["params"]["uuid"]),
                         ("vless", "cdn.example.com", 443, user))
        clash = proxy_formats.mihomo(node, "x")
        self.assertEqual((clash["network"], clash["tls"], clash["servername"]), ("ws", True, "cdn.example.com"))
        # Switching the downstream path keeps the user; the old user is replaced, not added.
        old_id = rule["id"]
        c = self.node("C")
        self.ready(c)
        graph = self.graph([self.a, c], target)
        graph["vertices"][0]["forward"] = "tunnel"
        ident = self.config()["topology_id"]
        self.save(graph, ident)
        self.settle()
        rule = self.entry_rule()
        self.assertNotEqual(rule["id"], old_id)
        self.assertEqual(self.wire_user(), user)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM rules WHERE node_id=?", (self.a,)).fetchone()[0], 1)

    def test_disable_waits_for_links_and_rotate_reissues_credentials(self):
        self.enable()
        self.running()
        target = self.ss_target()
        ident = self.save(self.tunnel_graph(target))
        self.settle()
        user, rule = self.wire_user(), self.entry_rule()
        with self.assertRaisesRegex(errors.UserError, "仍在使用隧道转发：network。"):
            self.call("api_node_tunnel_delete", {}, self.a)
        # A new secret reaches the node at once, even for a configuration that stopped in error.
        with self.db:
            self.db.execute("UPDATE configurations SET state='error'")
        generation = database.get_node(self.db, self.a)["desired_generation"]
        self.call("api_node_tunnel_rotate", {}, self.a)
        self.assertNotEqual(self.wire_user(), user)
        self.assertEqual(self.entry_rule(), rule)
        self.assertGreater(database.get_node(self.db, self.a)["desired_generation"], generation)
        with self.db:
            self.db.execute("UPDATE configurations SET state='active'")
        # A target's new password reaches the tunnel's outbound too.
        self.call("api_target_save", dict(uri=ss_uri("secret-2")), target)
        self.settle()
        self.assertEqual(json.loads(self.entry_rule()["spec"])["outbound"]["settings"]["password"], "secret-2")
        # Back to the kernel: the entry gets a port and the tunnel can go.
        self.save(self.tunnel_graph(target, "kernel"), ident)
        self.settle()
        rule = self.entry_rule()
        self.assertEqual(rule["kind"], "kernel")
        self.assertTrue(10000 <= rule["port"] <= 10100)
        self.assertEqual(self.call("api_node_tunnel_delete", {}, self.a), {"enabled": False})
        node = database.get_node(self.db, self.a)
        self.assertFalse(any(line.startswith("tunnel ") for line in forwarding.node_rules(self.db, node)))

    def test_endpoint_target_and_sub_accounts_are_refused(self):
        self.enable()
        self.ack(self.a)
        self.running()
        self.save(self.tunnel_graph(self.target()))
        self.tick()
        self.assertEqual(self.config()["state"], "error")
        self.assertIn("SS、SS2022 或 VLESS ENC", self.config()["error"])
        with self.assertRaisesRegex(errors.UserError, "未启用隧道转发"):
            graph = self.graph([self.b], self.target())
            graph["vertices"][0]["forward"] = "tunnel"
            self.save(graph)

    def test_target_cipher_must_be_one_xray_has(self):
        self.enable()
        self.ack(self.a)
        self.running()
        self.save(self.tunnel_graph(self.call("api_target_save", dict(uri=ss_uri(method="aes-192-gcm")))["id"]))
        self.tick()
        self.assertIn("aes-192-gcm", self.config()["error"])

    def test_egress_address_is_protected(self):
        main = database.get_node(self.db, self.a)["addr"]
        addresses = [dict(id="main", host=main, primary=True),
                     dict(id="second", host="192.0.2.200", local="192.0.2.200")]
        self.call("api_node_edit", dict(addresses=addresses), self.a)
        # The device comes from the inventory; the agent gets it with the spec.
        self.inventory(self.a, main, "192.0.2.200")
        self.enable(egress="second")
        spec = json.loads(tunnels.node_spec(self.db, database.get_node(self.db, self.a)))
        self.assertEqual(spec["egress"], dict(local="192.0.2.200", device="eth0", gateway=""))
        self.assertEqual(tunnels.source_route(self.db, self.a), "192.0.2.200,eth0,-")
        with self.assertRaisesRegex(errors.UserError, "隧道转发用作出口"):
            self.call("api_node_edit", dict(addresses=addresses[:1]), self.a)
        moved = [addresses[0], dict(addresses[1], local="203.0.113.9", device="eth0")]
        with self.assertRaisesRegex(errors.UserError, "隧道转发用作出口：指定出口 203.0.113.9 不在本机"):
            self.call("api_node_edit", dict(addresses=moved), self.a)
        # A listen address must be on the node too.
        with self.assertRaisesRegex(errors.UserError, "最近采集未发现本机 IP 192.0.2.201"):
            self.enable(listen="192.0.2.201")
        self.assertEqual(self.enable(listen="192.0.2.200")["settings"]["listen"], "192.0.2.200")


if __name__ == "__main__":
    unittest.main()
