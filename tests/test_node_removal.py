import json
import unittest

from test_server import Fixture
import configurations
import database
import errors
import relays
import topology


class NodeRemovalTests(Fixture, unittest.TestCase):
    def preview(self, nid):
        return self.call("api_node_removal", {}, nid)

    def remove(self, nid):
        preview = self.preview(nid)
        self.assertTrue(self.call("api_node_force_delete", {"confirm": preview["confirm"]}, nid)["deleted"])
        self.assertFalse(self.db.execute("PRAGMA foreign_key_check").fetchall())
        self.assertFalse(topology.references(self.db, nid))
        self.assertFalse(self.db.execute("SELECT 1 FROM nodes WHERE id=?", (nid,)).fetchone())
        return preview

    def test_confirmation_invalidated_by_new_dependency(self):
        a, b = self.node(), self.node()
        before = self.preview(b)
        self.save(self.graph([a, b]))
        for body in ({}, before):
            with self.assertRaises(errors.UserError):
                self.call("api_node_force_delete", body, b)
        self.assertTrue(database.get_node(self.db, b))
        self.assertEqual(len(self.preview(b)["links"]), 1)

    def test_reroute_one_pair_remove_another_keep_independent_pair(self):
        a, b, c, d = [self.node(n) for n in "abcd"]
        self.ready(a, b, c, d)
        x, y = self.target(), self.target()
        graph = self.graph([a, b], x)
        graph["vertices"].extend([dict(id="c", kind="node", node_id=c), dict(id="d", kind="entry", node_id=d),
                                  dict(id="y", kind="target", target_id=y), dict(id="wire", kind="direct", weight=90)])
        graph["edges"] = [[f"v{a}", "wire"], ["wire", f"v{b}"], [f"v{b}", f"t{x}"], [f"v{b}", "y"],
                          [f"v{a}", "c"], ["c", f"t{x}"], ["d", "y"]]
        tid = self.save(graph)
        self.settle()
        def by_pair():
            return {(r["entry"], r["target"]): r for r in configurations.members(self.db, tid)}
        before = by_pair()
        cfg = before[(f"v{a}", f"t{x}")]
        self.assertIn("wire", json.loads(cfg["desired"])["graph_path"])
        stale = self.preview(b)
        with self.db:
            self.db.execute("INSERT INTO subscriptions(name,token) VALUES('test','test')")
            self.db.execute("INSERT INTO subscription_configurations SELECT 1,id FROM configurations")
        with self.assertRaises(errors.UserError):
            self.call("api_node_force_delete", stale, b)
        impact = self.remove(b)["links"][0]
        self.assertFalse(impact["remove"])
        self.assertCountEqual([i["action"] for i in impact["configurations"]], ["reroute", "remove"])
        self.settle()
        after = by_pair()
        self.assertEqual(len(after), 2)
        updated = after[(f"v{a}", f"t{x}")]
        self.assertEqual(updated["id"], cfg["id"])
        self.assertEqual(json.loads(updated["desired"])["port"], json.loads(cfg["desired"])["port"])
        self.assertIn("c", json.loads(updated["desired"])["graph_path"])
        self.assertEqual(after[("d", "y")]["applied"], before[("d", "y")]["applied"])
        self.assertEqual({r[0] for r in self.db.execute("SELECT configuration_id FROM subscription_configurations")},
                         {r["id"] for r in after.values()})
        graph = json.loads(configurations.get_topology(self.db, tid)["graph"])
        self.assertNotIn("wire", [v["id"] for v in graph["vertices"]])
        topology.validate(self.db, graph)

    def test_removing_staged_hop_leaves_confirmed_ingress_running(self):
        a, b, c = self.node(), self.node(), self.node()
        self.ready(a, b, c)
        target = self.target()
        graph = self.graph([a, b], target)
        graph["vertices"].append(dict(id="backup", kind="node", node_id=c))
        path = [f"v{a}", "backup", f"t{target}"]
        graph["edges"].extend([path[:2], path[1:]])
        tid = self.save(graph, paths=[[f"v{a}", f"v{b}", f"t{target}"]])
        self.settle()
        entry = database.get_node(self.db, a)["desired_generation"]
        current = configurations.members(self.db, tid)[0]["applied"]
        self.save(graph, tid, paths=[path])
        self.tick()
        self.assertEqual(self.db.execute("SELECT phase FROM jobs").fetchone()[0], "prepare")
        self.remove(c)
        self.assertEqual(configurations.members(self.db, tid)[0]["applied"], current)
        self.settle()
        self.assertEqual(database.get_node(self.db, a)["desired_generation"], entry)

    def test_unconnected_draft_keeps_remaining_vertices(self):
        a, b = self.node(), self.node()
        graph = self.graph([a, b])
        graph["edges"] = []
        tid = self.save(graph)
        self.assertFalse(self.remove(b)["links"][0]["remove"])
        self.tick()
        self.assertEqual(len(json.loads(configurations.get_topology(self.db, tid)["graph"])["vertices"]), 2)

    def test_drop_last_entry_with_pending_job_and_grant(self):
        a, b = self.node(), self.node()
        self.ready(a, b)
        self.save(self.graph([a, b]))
        self.tick()
        self.assertTrue(self.db.execute("SELECT 1 FROM jobs").fetchone())
        with self.db:
            self.db.execute("INSERT INTO accounts(username,password_hash) VALUES('user','hash')")
            self.db.execute("INSERT INTO account_nodes(account_id,node_id) VALUES(1,?)", (a,))
        result = self.remove(a)
        self.assertTrue(result["links"][0]["remove"])
        self.assertEqual(result["accounts"][0]["username"], "user")
        self.assertTrue(database.get_node(self.db, b))
        self.settle()
        for table in ("account_nodes", "jobs", "configurations", "rules", "topologies"):
            self.assertFalse(self.db.execute(f"SELECT 1 FROM {table}").fetchone(), table)
        self.assertTrue(self.db.execute("SELECT 1 FROM targets").fetchone())

    def test_old_applied_route_only_and_suspended_link(self):
        a, b, c = self.node(), self.node(), self.node()
        self.ready(a, b, c)
        target = self.target()
        tid = self.save(self.graph([a, b], target))
        self.settle()
        self.save(self.graph([a, c], target), tid)
        other = self.graph([a, b])
        other["edges"].append([other["vertices"][0]["id"], other["vertices"][-1]["id"]])
        suspended = self.save(other)
        with self.db:
            self.db.execute("UPDATE topologies SET suspended=1 WHERE id=?", (suspended,))
        self.remove(b)
        self.assertTrue(configurations.get_topology(self.db, suspended)["suspended"])
        for _ in range(10):
            self.tick()
            for n in [a, c]:
                self.ack(n)
        self.assertEqual(configurations.members(self.db, tid)[0]["state"], "active")
        self.assertIsNone(configurations.members(self.db, suspended)[0]["applied"])

    def test_lost_relay_does_not_claim_direct_or_discard_planned_replacement(self):
        r, other, p, q, s = [self.node(n) for n in "ropqs"]
        self.ready(r, other)
        self.ready(p, q, s, mode="passive")
        for nid in (r, other):
            self.call("api_node_edit", {"relay": {}}, nid)
        for nid in (p, q, s):
            self.call("api_node_edit", {"relay_id": r}, nid)
        with self.db:
            relays.record_route(self.db, p, r)
            relays.record_route(self.db, q, r)
        self.call("api_node_edit", {"relay_id": other}, q)
        self.assertEqual(len(self.remove(r)["clients"]), 3)
        for nid in (p, q):
            view = self.call("api_node_get", {}, nid)["node"]
            self.assertTrue(view["relay_detached"])
            self.assertTrue(view["relay_pending"])
        self.assertEqual(relays.binding(self.db, q)["relay_id"], other)
        self.assertIsNone(relays.binding(self.db, s))
        with self.db:
            relays.record_route(self.db, p, None)
            relays.record_route(self.db, q, other)
        self.assertIsNone(relays.binding(self.db, p))
        self.assertFalse(relays.pending(relays.binding(self.db, q)))
