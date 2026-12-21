"""One probe task per physical measurement, independently bound to each view."""

import asyncio
import json
import time
import types
import unittest
from test_server import Fixture
import configurations, database, link_quality, network_quality as q, probe_store, probes


class QualityTests(Fixture, unittest.TestCase):
    def test_link_and_quality_picker_follow_display_order_and_keep_explicit_selection(self):
        entry, relay = self.node(), self.node("relay")
        self.ready(entry, relay)
        graph = self.graph([entry, relay])
        other = self.target("example.org")
        graph["vertices"].append(dict(id=f"t{other}", kind="target", target_id=other))
        graph["edges"].append([f"v{relay}", f"t{other}"])
        ident = self.save(graph)
        self.settle()
        monitor = self.monitor()
        before = configurations.detail(self.db, ident)
        ids = [item["id"] for item in before["configurations"]]
        self.call("api_config_order", dict(groups=[dict(id=before["group_id"], previous=ids, ids=ids[::-1])]))
        after = configurations.detail(self.db, ident)
        self.assertEqual([r["id"] for r in after["configurations"]], ids[::-1])
        self.assertEqual(before["view_graph"], after["view_graph"])
        self.assertEqual(before["revision"], after["revision"])
        result = asyncio.run(link_quality.view(monitor, dict(id=ident), 1100))
        self.assertEqual([r["id"] for r in result["configurations"]], ids[::-1])
        self.assertEqual(result["configuration"], ids[-1])
        explicit = asyncio.run(link_quality.view(monitor, dict(id=ident, configuration=ids[0]), 1100))
        self.assertEqual(explicit["configuration"], ids[0])

    def test_seven_day_unknown_history_is_bounded_and_keeps_measurements(self):
        start, now = 1001, 1001 + q.RETENTION
        spec = dict(scope='topologies', owner_id=1, topology_id=1, section='x', protocol='icmp-echo-v1',
                    path_key='path', path_label='test', reason=('unknown', 'offline'))
        probe_store.bind(self.db, [spec], start)
        rows = list(probe_store.link_rows(self.db, spec, start, now, bucket=q.HISTORY_STEPS[q.RETENTION]))
        self.assertLess(len(rows), 340)
        self.assertEqual(sum(r['count'] for r in rows), q.RETENTION // q.INTERVAL + 1)
        history = q.summarize(rows, q.RETENTION, now)
        self.assertEqual(history['latest']['slot'], now)
        self.assertTrue(all(p['gap'] and p['status']=='unknown' for p in history['points']))
        self.assertEqual(history['summary']['samples'], 0)
        # A real measurement after the unknown period must not connect across it.
        history = q.summarize(rows + [dict(slot=now+10, status='ok', rtt=23, error='', resolved_ip='192.0.2.1', path_key='path')], q.RETENTION, now+10)
        self.assertFalse(history['points'][-1]['connect'])
        self.assertEqual(history['points'][-1]['mean'], 23)

    def test_week_reuses_closed_buckets_without_sharing_redactions_or_losing_the_moving_edges(self):
        import node_visibility
        from unittest.mock import patch
        a, b = self.node("入口"), self.node("中转")
        self.ready(a, b)
        self.save(self.graph([a, b]))
        self.settle()
        monitor = self.monitor()
        _, tasks = monitor.bind(self.db, 0)
        key, specs = next(iter(tasks.items()))
        spec = specs[0]
        now = q.RETENTION + 1795
        with self.db:
            for slot in (1790, 1800, 1810, 3590, 3600, 3610, 7000, now):
                probe_store.record(self.db, key, slot, "ok", 10, resolved_ip="192.0.2.7")
        original = q.link_history(self.db, monitor, spec, q.RETENTION, now)
        node_visibility.history(original)
        with self.db:
            probe_store.record(self.db, key, now + 10, "ok", 20, resolved_ip="192.0.2.7")
        with patch.object(probe_store, "link_rows", wraps=probe_store.link_rows) as read:
            hot = q.link_history(self.db, monitor, spec, q.RETENTION, now + 10)
        self.assertLess(sum(call.args[3] - call.args[2] for call in read.call_args_list), 3 * 1800)
        cold = q.link_history(self.db, self.monitor(), spec, q.RETENTION, now + 10)
        self.assertEqual(hot, cold)
        self.assertEqual(hot["latest"]["rtt"], 20)
        self.assertEqual(hot["summary"]["mean"], 15)
        self.assertEqual(sum(p["samples"] for p in hot["points"]), 7)

    def test_quality_labels_show_current_tags_and_effective_target_address(self):
        a, b = self.node('入口'), self.node('中转')
        self.ready(a, b)
        tag = self.call('api_tag_save', dict(name='区域 A'))['id']
        self.call('api_node_edit', dict(tag_ids=[tag]), b)
        t = self.target()
        endpoint = dict(id='extra', name='备用接入', host='10.0.0.5', port=8443)
        self.call('api_target_save', dict(addresses=[endpoint]), t)
        graph = self.graph([a, b], t)
        graph['bindings'] = {f'v{b}/t{t}': {'to': {f't{t}': 'extra'}}}
        ident = self.save(graph)
        self.settle()
        monitor = self.monitor()
        before = asyncio.run(link_quality.view(monitor, dict(id=ident), 1000))
        self.assertEqual(before['sections'][0]['labels'][0]['tags'][0]['name'], '区域 A')
        self.assertEqual(before['sections'][0]['labels'][-1]['address'], endpoint)
        self.call('api_tag_save', dict(name='区域 B'), tag)
        self.call('api_target_save', dict(addresses=[dict(endpoint, host='10.0.0.6', name='新接入')]), t)
        after = asyncio.run(link_quality.view(monitor, dict(id=ident), 1001))
        self.assertEqual(after['sections'][0]['labels'][0]['tags'][0]['name'], '区域 B')
        self.assertEqual(after['sections'][0]['labels'][-1]['address'], endpoint)
        self.assertEqual([s['path_key'] for s in before['sections'][0]['series']],
                         [s['path_key'] for s in after['sections'][0]['series']])

    def monitor(self):
        sessions = {
            n["id"]: dict(
                quality_capable=True,
                quality_setup_id="ready",
                quality_listener=dict(port=n["quality_port"], id="ready"),
                paused=False,
            )
            for n in self.db.execute("SELECT * FROM nodes")
        }

        async def db(fn, *, readonly=False):
            with self.db:
                return fn(self.db)

        return probes.Monitor(types.SimpleNamespace(sessions=sessions, database=db))

    def test_shared_topologies_deduplicate_and_keep_full_and_subsegments(self):
        a, b, c = [self.node(x) for x in "ABC"]
        self.ready(a, b, c)
        t = self.target()
        one = self.save(self.graph([a, b, c], t))
        two = self.save(self.graph([a, b, c], t))
        self.settle()
        monitor = self.monitor()
        nodes, demands = monitor.plan(self.db, 1000)
        self.assertEqual(len(demands), 18)
        with self.db:
            _, tasks = monitor.bind(self.db, 1000)
        # B->target TCP, B->C UDP/ICMP, C->target TCP/ICMP.
        self.assertEqual(len(tasks), 5)
        self.assertTrue(all(len(consumers) >= 2 for consumers in tasks.values()))
        sections = link_quality.sections(self.db, configurations.get_topology(self.db, one), nodes)
        self.assertEqual(len(sections), 3)
        self.assertEqual([s["kind"] for s in sections], ["全段", "子段", "子段"])
        ids = set(tasks)
        with self.db:
            for key in ids:
                probe_store.record(
                    self.db, key, 1001, "ok", 21, resolved_ip="192.0.2.1", epoch="test"
                )
        spec = next(s for s in demands if s["protocol"] == "tcp-connect-v1" and s["source"] == b)
        history = list(probe_store.link_rows(self.db, spec, 900, 1100))
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["rtt"], 21)
        _, again = monitor.bind(self.db, 1100)
        self.assertEqual(set(again), ids)

    def test_unapplied_topology_has_unknown_charts_without_probe(self):
        a, b = self.node(), self.node()
        ident = self.save(self.graph([a, b]))
        monitor = self.monitor()
        _, tasks = monitor.bind(self.db, 1000)
        self.assertEqual(tasks, {})
        result = asyncio.run(link_quality.view(monitor, dict(id=ident, range=900), 1100))
        self.assertEqual(len(result["sections"]), 2)
        self.assertTrue(
            all(
                s["state"] == "waiting" for section in result["sections"] for s in section["series"]
            )
        )

    def test_retention_and_path_bindings_do_not_mix(self):
        a, b = self.node(), self.node()
        self.ready(a, b)
        ident = self.save(self.graph([a, b]))
        self.settle()
        monitor = self.monitor()
        _, tasks = monitor.bind(self.db, 1)
        key = next(iter(tasks))
        spec = tasks[key][0]
        with self.db:
            probe_store.record(self.db, key, 2, "ok", 10)
            probe_store.record(self.db, key, q.RETENTION + 3, "ok", 20)
            probe_store.cleanup(self.db, 3)
        rows = list(probe_store.link_rows(self.db, spec, 0, q.RETENTION + 4))
        self.assertEqual([r["rtt"] for r in rows], [20])
